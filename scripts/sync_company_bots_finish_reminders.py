"""Mirror bot purchase finish-reminder tasks into company_data.

源表是 company_bots.purchase_finish_reminders（供应商机器人仓库 migration 0095，
0097/0098 扩展）：采购单「预计全部送出日期」的 T-7 / T-3 / ND / OVERDUE 提醒任务，
记录群卡 / 跟单卡 / 主管卡的发送进度、供应商点按、跟单处理与闭环原因。

同步策略：
  · **全量按 id upsert**。任务表很小（每个采购单每个节点一条），只增不删；
    上游会把 open 任务闭环（status/close_reason 变化），所以必须更新已有行；
  · 不做删除：源侧任务不物理删除，数仓保留历史任务；
  · 源连接沿用送货单同步的 COMPANY_BOTS_SOURCE_DB_* 只读导出账号；
  · 失败以非 0 退出并打印原因（错误里不含任何密钥值）。

注意：源表启用了 FORCE ROW LEVEL SECURITY（migration 0095），导出角色若既不是
表 owner、也没有 BYPASSRLS、又没被补 policy，`SELECT` 会静默返回 0 行。
部署前必须按 runbook 验证行数，不能把“0 行”当成“没有提醒任务”。
"""
from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

import psycopg

from check_connection import database_connection
from source_db import company_bots_source_connection, company_bots_source_settings


DEFAULT_BATCH_SIZE = 500

# 与 sql/146_purchase_finish_reminders_sync.sql 一一对应的业务列。
# synced_at 是数仓本地列，插入时由 now() 生成，不从源表取。
_DWD_COLUMNS: tuple[str, ...] = (
    "id", "org_id", "service_id", "milestone", "purchase_order_sn",
    "supplier_id", "supplier_name", "chat_id", "ledger_url",
    "owner_name", "owner_open_id", "expected_finish_date", "baseline_date",
    "baseline_note", "stage", "status",
    "group_sent_at", "group_attempts", "owner_sent_at", "owner_confirm_sent_at",
    "supervisor_sent_at", "owner_renudge_count", "owner_renudged_at",
    "next_action_at", "supplier_ack_at", "supplier_ack_by", "supplier_ack_date",
    "owner_decision", "owner_decided_at", "owner_decided_by",
    "close_reason", "closed_at", "created_at", "updated_at", "group_message_id",
)

_INSERT_SQL = f"""
    INSERT INTO dwd.fact_purchase_finish_reminders (
        {', '.join(_DWD_COLUMNS)}, synced_at
    )
    VALUES (
        {', '.join(f'%({column})s' for column in _DWD_COLUMNS)}, now()
    )
    ON CONFLICT (id) DO UPDATE SET
        {', '.join(
            f'{column} = EXCLUDED.{column}'
            for column in _DWD_COLUMNS
            if column != 'id'
        )},
        synced_at = now()
"""

_SELECT_SQL = (
    f"SELECT {', '.join(_DWD_COLUMNS)} "
    "FROM company_bots.purchase_finish_reminders ORDER BY id"
)


SOURCE_APPLICATION_NAME = "company-data-finish-reminder-sync"


def _source_settings(environ: dict[str, str] | None = None) -> dict[str, object]:
    return company_bots_source_settings(SOURCE_APPLICATION_NAME, environ)


@contextmanager
def source_connection() -> Iterator[psycopg.Connection]:
    with company_bots_source_connection(SOURCE_APPLICATION_NAME) as connection:
        yield connection


def _map_row(row: dict[str, Any]) -> dict[str, Any]:
    """把一条源表行映射成 DWD upsert 参数（同名直映）。

    这里刻意不做空串→NULL 清洗：源表的 '' 默认值是任务状态机的一部分
    （如 supplier_name/chat_id 默认空串），改变它会让门户区分不出“未设置”。
    """
    return {column: row.get(column) for column in _DWD_COLUMNS}


def _fetch_rows(source) -> list[dict[str, Any]]:
    return [dict(row) for row in source.execute(_SELECT_SQL).fetchall()]


def _upsert(target, rows: list[dict[str, Any]], batch_size: int) -> int:
    """分批 executemany upsert；调用方负责提交。"""
    if not rows:
        return 0
    size = max(1, int(batch_size))
    with target.cursor() as cursor:
        for start in range(0, len(rows), size):
            cursor.executemany(
                _INSERT_SQL,
                [_map_row(row) for row in rows[start:start + size]],
            )
    return len(rows)


def _max_updated_at(rows: list[dict[str, Any]]) -> str | None:
    values = [
        row.get("updated_at")
        for row in rows
        if row.get("updated_at") is not None
    ]
    if not values:
        return None
    latest = max(values)
    if isinstance(latest, datetime):
        return latest.isoformat()
    return str(latest)


def _summarize(rows: list[dict[str, Any]], written: int) -> dict[str, Any]:
    closed = sum(1 for row in rows if str(row.get("status") or "") == "closed")
    opened = sum(1 for row in rows if str(row.get("status") or "") == "open")
    return {
        "source_rows": len(rows),
        "written": written,
        "closed": closed,
        "open": opened,
        "max_updated_at": _max_updated_at(rows),
    }


def _run_sync(source, target, *, batch_size: int) -> dict[str, Any]:
    rows = _fetch_rows(source)
    written = _upsert(target, rows, batch_size)
    if written:
        target.commit()
    return _summarize(rows, written)


def sync_finish_reminders(
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    source=None,
    target=None,
) -> dict[str, Any]:
    """把 company_bots.purchase_finish_reminders 全量镜像进 dwd。

    `source` / `target` 仅供测试注入假连接；生产不传，按 sync 配置打开真连接。
    """
    if source is not None and target is not None:
        return _run_sync(source, target, batch_size=batch_size)
    with database_connection(profile="sync") as real_target, \
            source_connection() as real_source:
        return _run_sync(real_source, real_target, batch_size=batch_size)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"executemany 每批行数（默认 {DEFAULT_BATCH_SIZE}）",
    )
    args = parser.parse_args()
    try:
        result = sync_finish_reminders(batch_size=args.batch_size)
    except Exception as error:  # noqa: BLE001 - CLI 必须非 0 退出且不打印密钥
        print(
            f"sync-finish-reminders failed: {type(error).__name__}: {error}",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1) from error
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
