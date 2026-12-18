"""数仓只读访问（mcp_query_server）。

四个能力的实现：catalog / describe / query / freshness。
连接参数来自 config.Settings（ro_codex）；SSH 隧道由 tunnel.SshTunnel 管理。
所有返回都是 JSON 安全的 dict，密码永远不出现在任何返回或错误信息里。

工程注意（AGENTS.md 踩过的坑）：psycopg 参数占位符是 %s，SQL 文本里
写字面量 % 必须用 %%；本模块因此全部改用 pg_catalog + oid 的写法，
不用 format('%s.%s')::regclass（中文视图名含 ASCII 字母会被 regclass
按大小写折叠，导致查不到）。
"""
from __future__ import annotations

import threading
from typing import Any

import psycopg
from psycopg import sql

from config import ALLOWED_SCHEMAS, BARE_NAME_PRIORITY, Settings
from sql_guard import (
    fetch_capped_rows,
    render_rows,
    validate_readonly_sql,
)
from tunnel import SshTunnel

_TIMEOUT_MARKER = "canceling statement due to statement timeout"


class QueryError(RuntimeError):
    """查询执行失败（连接、超时、权限等）。message 面向 AI 会话。"""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


def _scrub(text: str, settings: Settings) -> str:
    """兜底：任何返回给 AI 的文本里都不允许出现密码。"""
    if settings.password and settings.password in text:
        text = text.replace(settings.password, "***")
    return text


class Warehouse:
    """每个工具调用建一条短连接（ro_codex 只读角色 + 应用层双保险）。"""

    def __init__(self, settings: Settings, tunnel: SshTunnel) -> None:
        self.settings = settings
        self.tunnel = tunnel

    # -- 连接 ---------------------------------------------------------------
    def _connect(self) -> psycopg.Connection:
        s = self.settings
        host, port = self.tunnel.ensure()
        try:
            conn = psycopg.connect(
                host=host,
                port=port,
                dbname=s.database,
                user=s.user,
                password=s.password,
                sslmode="prefer",
                connect_timeout=s.connect_timeout_s,
                options=(
                    f"-c statement_timeout={s.statement_timeout_ms} "
                    "-c default_transaction_read_only=on "
                    "-c idle_in_transaction_session_timeout=60000"
                ),
            )
        except (psycopg.OperationalError, TimeoutError, OSError) as error:
            raise QueryError(
                "连接数据库失败（下次调用会自动探测并重建隧道）。"
                f"原因：{_scrub(str(error), s)}"
            ) from error
        conn.read_only = True
        return conn

    def _execute(
        self, statement: Any, params: tuple | None = None
    ) -> tuple[list[str], list[tuple]]:
        """在一条新短连接上执行语句，返回 (列名, 行)。

        行数上限按 10_000 保护（catalog/describe 的元数据查询远小于此）。
        调用方负责 statement 已经过校验或由本模块按白名单构造。
        """
        s = self.settings
        try:
            with self._connect() as conn:
                cursor = conn.execute(statement, params)
                columns = [item.name for item in cursor.description or ()]
                rows, _ = fetch_capped_rows(cursor, 10_000)
                return columns, rows
        except psycopg.errors.QueryCanceled as error:
            raise QueryError(
                "查询超时被取消（超过单条语句的超时上限）。",
                hint="缩小日期 / 店铺 / SKU 范围，或先 count(*) 看规模，不要靠调大超时。",
            ) from error
        except psycopg.errors.InsufficientPrivilege as error:
            raise QueryError(
                "权限不足（permission denied），本工具不会也不能自行提权。",
                hint=(
                    "ro_codex 只能读 ads / ads_cn / 业务；不能读 serving、"
                    "dwd、dws、stg、ods、meta 等内部层，也不能读含客户原话的 "
                    "ads.return_analysis_detail。如确需内部层数据，"
                    "请向用户说明原因，由用户走授权流程。"
                ),
            ) from error
        except psycopg.Error as error:
            raise QueryError(f"数据库返回错误：{_scrub(str(error), s)}") from error

    # -- 名称解析 ------------------------------------------------------------
    def _resolve_bare_name(self, name: str) -> str | None:
        """裸表名按 ads_cn > 业务 > ads 优先级解析成 schema。"""
        statement = sql.SQL(
            """
            select distinct n.nspname
            from pg_class c
            join pg_namespace n on n.oid = c.relnamespace
            where c.relname = %s
              and n.nspname in ({schemas})
              and pg_catalog.has_table_privilege(current_user, c.oid, 'SELECT')
            """
        ).format(
            schemas=sql.SQL(", ").join(sql.Literal(item) for item in ALLOWED_SCHEMAS)
        )
        _, rows = self._execute(statement, (name,))
        found = {row[0] for row in rows}
        for schema in BARE_NAME_PRIORITY:
            if schema in found:
                return schema
        return None

    def _resolve_identifier(self, raw: str) -> tuple[str, str]:
        """把用户给的表名解析成 (schema, name)，必须落在白名单 schema 内。"""
        schema, name = parse_table_name(raw)
        if schema is None:
            schema = self._resolve_bare_name(name)
            if schema is None:
                raise QueryError(
                    f"未找到表或视图 {raw!r}（在 ads_cn / 业务 / ads 里按当前账号"
                    "可见权限查找）。",
                    hint="先用 catalog 列出可读业务入口；中文表名要加双引号。",
                )
        elif schema not in ALLOWED_SCHEMAS:
            raise QueryError(
                f"schema {schema!r} 不在本工具允许范围"
                f"（{' / '.join(ALLOWED_SCHEMAS)}）。",
                hint=(
                    "内部层 meta/ods/stg/mdm/dwd/dws/serving 对当前账号无权限，"
                    "请只查业务入口。"
                ),
            )
        return schema, name

    # -- 四个工具的实现 -------------------------------------------------------
    def catalog(self, include_ads: bool) -> dict[str, Any]:
        schemas = _catalog_schemas(include_ads)
        statement = sql.SQL(
            """
            select n.nspname          as schema_name,
                   c.relname          as object_name,
                   case c.relkind
                        when 'r' then 'TABLE'
                        when 'v' then 'VIEW'
                        when 'm' then 'MATERIALIZED VIEW'
                        else c.relkind::text
                   end                as object_type,
                   (select count(*) from pg_attribute a
                     where a.attrelid = c.oid
                       and a.attnum > 0 and not a.attisdropped) as column_count,
                   coalesce(obj_description(c.oid, 'pg_class'), '') as db_comment
            from pg_class c
            join pg_namespace n on n.oid = c.relnamespace
            where n.nspname in ({schemas})
              and c.relkind in ('r', 'v', 'm', 'p', 'f')
              and c.relispartition = false
              and pg_catalog.has_table_privilege(current_user, c.oid, 'SELECT')
            order by n.nspname, c.relname
            """
        ).format(
            schemas=sql.SQL(", ").join(sql.Literal(item) for item in schemas)
        )
        _, rows = self._execute(statement)
        from descriptions import describe_entry

        entries = [
            {
                "schema": row[0],
                "name": row[1],
                "type": row[2],
                "columns": row[3],
                "description": describe_entry(row[0], row[1], row[4] or ""),
            }
            for row in rows
        ]
        return {
            "status": "ok",
            "total": len(entries),
            "schemas": sorted({entry["schema"] for entry in entries}),
            "hint": (
                "先用 describe 看某张表的列与示例行，再 query。"
                '中文表名/列名必须加双引号，如 ads_cn."销售日报"。'
                "查数前建议先调 freshness 看数据截至日期；明细查询必带 LIMIT；"
                "金额保留原币种，不要跨币种相加。"
            ),
            "entries": entries,
        }

    def describe(self, raw_name: str) -> dict[str, Any]:
        s = self.settings
        schema, name = self._resolve_identifier(raw_name)
        statement = sql.SQL(
            """
            select a.attname          as column_name,
                   format_type(a.atttypid, a.atttypmod) as data_type,
                   a.attnotnull       as not_null,
                   coalesce(col_description(a.attrelid, a.attnum), '') as comment
            from pg_attribute a
            join pg_class c on c.oid = a.attrelid
            join pg_namespace n on n.oid = c.relnamespace
            where n.nspname = %s
              and c.relname = %s
              and a.attnum > 0
              and not a.attisdropped
            order by a.attnum
            """
        )
        try:
            with self._connect() as conn:
                cursor = conn.execute(statement, (schema, name))
                meta_rows, _ = fetch_capped_rows(cursor, 500)
                if not meta_rows:
                    raise QueryError(
                        f"表或视图不存在（或当前账号不可见）：{schema}.{name}。",
                        hint="先用 catalog 列出可读对象；中文表名要加双引号。",
                    )
                sample = conn.execute(
                    sql.SQL("select * from {ident} limit 5").format(
                        ident=sql.Identifier(schema, name)
                    )
                )
                sample_columns = [item.name for item in sample.description or ()]
                sample_rows, _ = fetch_capped_rows(sample, 5)
        except psycopg.errors.UndefinedTable as error:
            raise QueryError(
                f"表或视图不存在：{schema}.{name}。",
                hint="先用 catalog 列出可读对象；中文表名要加双引号。",
            ) from error
        except psycopg.Error as error:
            raise QueryError(f"数据库返回错误：{_scrub(str(error), s)}") from error

        column_defs = [
            {
                "name": row[0],
                "type": row[1],
                "nullable": not row[2],
                "comment": _scrub(row[3] or "", s),
            }
            for row in meta_rows
        ]
        return {
            "status": "ok",
            "table": f"{schema}.{name}",
            "columns": column_defs,
            "sample_rows": render_rows(
                sample_columns, sample_rows, row_cap=5, max_chars=100_000
            ),
            "hint": "示例行最多 5 行；明细查询请务必带 LIMIT。",
        }

    def query(self, statement_text: str, max_rows: int | None = None) -> dict[str, Any]:
        s = self.settings
        # 应用层第一道防线：单条 SELECT/WITH/EXPLAIN，拒绝写关键字
        validate_readonly_sql(statement_text)
        if max_rows is None:
            row_cap = s.row_cap
        else:
            try:
                requested = int(max_rows)
            except (TypeError, ValueError):
                raise QueryError(
                    f"max_rows 必须是整数，收到 {max_rows!r}。",
                    hint="示例：max_rows=100；不传则使用默认行上限。",
                ) from None
            row_cap = max(1, min(requested, s.row_cap))
        try:
            # 数据库层第二道防线：ro_codex 角色 + 会话级 read_only。
            # 同时用 pipeline 强制走扩展协议（send_query_params）：扩展协议
            # 一次只接受一条语句，任何多语句在数据库侧直接报
            # "cannot insert multiple commands into a prepared statement"，
            # 与应用层校验互为冗余（P1-1 第二道防线）。
            with self._connect() as conn:
                with conn.pipeline():
                    cursor = conn.execute(sql.SQL(statement_text))
                    rows, truncated = fetch_capped_rows(cursor, row_cap)
                    # pipeline 下 description 要等结果取回后才可用
                    columns = [item.name for item in cursor.description or ()]
        except psycopg.Error as error:
            raise self._translate_query_error(error) from error
        result = render_rows(
            columns, rows, row_cap=row_cap, rows_truncated=truncated
        )
        result["sql"] = statement_text.strip()
        return result

    def freshness(self) -> dict[str, Any]:
        statement = sql.SQL('select * from {ident} order by 1').format(
            ident=sql.Identifier("业务", "数据更新状态")
        )
        columns, rows = self._execute(statement)
        result = render_rows(columns, rows, row_cap=100, max_chars=100_000)
        result["table"] = '业务."数据更新状态"'
        result["hint"] = (
            "该表列出各数据模块最近运行/成功时间与数据截至日期。"
            "查『最近数据』前先看这里，不要假设数据是实时的。"
        )
        return result

    # -- 错误翻译 -------------------------------------------------------------
    def _translate_query_error(self, error: psycopg.Error) -> QueryError:
        s = self.settings
        message = _scrub(str(error), s)
        lowered = message.lower()
        if _TIMEOUT_MARKER in message:
            return QueryError(
                "查询超时被取消（超过单条语句的超时上限）。",
                hint="缩小日期 / 店铺 / SKU 范围，或先 count(*) 看规模，不要靠调大超时。",
            )
        if "permission denied" in lowered:
            return QueryError(
                "权限不足（permission denied），本工具不会也不能自行提权。",
                hint=(
                    "ro_codex 只能读 ads / ads_cn / 业务；不能读 serving、dwd、"
                    "dws、stg、ods、meta 等内部层，也不能读含客户原话的 "
                    "ads.return_analysis_detail。如确需内部层数据，"
                    "请向用户说明原因，由用户走授权流程。"
                ),
            )
        return QueryError(f"数据库返回错误：{message}")


def _catalog_schemas(include_ads: bool) -> tuple[str, ...]:
    if include_ads:
        return ALLOWED_SCHEMAS
    return tuple(item for item in ALLOWED_SCHEMAS if item != "ads")


def parse_table_name(raw: str) -> tuple[str | None, str]:
    """解析 schema.name / "schema"."name" / 裸表名。

    返回 (schema|None, name)。schema 未给时为 None（由调用方按优先级解析）；
    schema 出现但不在允许范围时原样返回，由调用方报错。
    """
    text = (raw or "").strip()
    if not text:
        raise QueryError(
            '表名为空。示例：ads_cn."销售日报" 或 业务."数据更新状态"。'
        )

    in_quotes = False
    split_at = -1
    for index, char in enumerate(text):
        if char == '"':
            in_quotes = not in_quotes
        elif char == "." and not in_quotes:
            split_at = index
            break
    if split_at != -1:
        schema = _unquote(text[:split_at])
        name = _unquote(text[split_at + 1 :])
    else:
        schema = None
        name = _unquote(text)
    if not name:
        raise QueryError(f'表名解析失败：{raw!r}。示例：ads_cn."销售日报"。')
    return schema, name


def _unquote(part: str) -> str:
    text = part.strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        return text[1:-1].replace('""', '"')
    return text


class WarehouseHolder:
    """进程内单例。MCP 工具可能在任意线程触发，用锁保证只建一次。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._warehouse: Warehouse | None = None

    def get(self, settings: Settings | None = None) -> Warehouse:
        with self._lock:
            if self._warehouse is None:
                if settings is None:
                    settings = Settings.from_env()
                self._warehouse = Warehouse(settings, SshTunnel(settings))
            return self._warehouse


HOLDER = WarehouseHolder()
