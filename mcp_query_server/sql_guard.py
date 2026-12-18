"""只读 SQL 校验与结果截断（mcp_query_server）。

把 `docs/runbooks/codex-数据库只读访问提示词.md` 的查询纪律固化成代码：
应用层只接受单条 SELECT / WITH / EXPLAIN，其余一律拒绝；
数据库层（ro_codex 角色 `default_transaction_read_only=on`）是最终防线，
本模块是第一道防线，两者互为冗余。

安全说明：关键字扫描在剥离字符串字面量、引号标识符、注释、dollar 引号之后进行，
所以 `where 品类 = 'UPDATE'` 这类字面量不会误伤。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Iterable
import json
import uuid

# 默认行上限（可用环境变量 MCP_ROW_CAP 覆盖，单次调用还可临时调低）
DEFAULT_ROW_CAP = 500
# 结果文本总量上限（字符数），防止超宽行撑爆模型上下文
DEFAULT_MAX_CHARS = 200_000
# 单个单元格长度上限（字符数）。单行 30 万字符这类值会绕过总字符上限
# （第一行无条件放行），所以在单元格层面再兜一刀并就地标注。
DEFAULT_MAX_CELL_CHARS = 8_000

# 允许的语句起始关键字（大写）
ALLOWED_LEADING = frozenset({"SELECT", "WITH", "EXPLAIN"})

# 全文禁止出现的关键字（大写）。它们要么是写操作 / DDL / 维护操作，
# 要么是会话控制；只读事务里本就会被数据库拒绝，这里提前拦截并给出清晰原因。
# 刻意不包含 ANALYZE：EXPLAIN ANALYZE 属于合法只读探测，
# 单独的 ANALYZE 语句会被"起始关键字"检查拒绝。
FORBIDDEN_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "MERGE",
        "TRUNCATE",
        "DROP",
        "ALTER",
        "CREATE",
        "COMMENT",
        "GRANT",
        "REVOKE",
        "COPY",
        "VACUUM",
        "REINDEX",
        "CLUSTER",
        "CALL",
        "DO",
        "SET",
        "RESET",
        "LISTEN",
        "NOTIFY",
        "UNLISTEN",
        "DISCARD",
        "PREPARE",
        "EXECUTE",
        "DEALLOCATE",
        "IMPORT",
        "REFRESH",
        "SECURITY",
        "LOCK",
        # SELECT ... INTO 会建表（只读事务同样会拦，这里提前拒绝）
        "INTO",
        # 游标操作不暴露
        "FETCH",
        "MOVE",
    }
)


class SqlRejected(Exception):
    """应用层拒绝执行一条 SQL。message 面向 AI 会话，说明原因和允许的形式。"""


@dataclass(frozen=True)
class _Token:
    kind: str  # "word"（裸标识符/关键字）| "quoted"（双引号标识符内容）| "other"
    text: str


def _is_word_char(ch: str) -> bool:
    """标识符字符：ASCII 字母数字下划线 $，以及一切非 ASCII（中文表名等）。"""
    return ch.isalnum() and ord(ch) < 0x80 or ch in "_$" or ord(ch) >= 0x80


def _tokenize(sql: str) -> list[_Token]:
    """把 SQL 切成 word / other 序列。

    剥离：-- 行注释、/* */ 块注释（PG 允许嵌套）、单引号字符串（'' 转义）、
    E'' 转义字符串（\\ 转义）、dollar 引号（$tag$...$tag$）、双引号标识符（"" 转义）。
    字符串/引号内容整体丢弃，不参与关键字扫描。

    PostgreSQL 的 `--` 行注释在 `\\n` **或 `\\r`** 处结束（词法规则是 [^\\n\\r]），
    而 Python 的 find("\\n") 只认 `\\n`。若不归一化，`select 1 -- x\\r; set ...`
    里的第二条语句对扫描器不可见、却被 PostgreSQL 执行。因此在切词前把
    CRLF / CR 统一成 LF。
    """
    sql = sql.replace("\r\n", "\n").replace("\r", "\n")
    tokens: list[_Token] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        # 行注释
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            i = n if j == -1 else j + 1
            continue
        # 块注释（可嵌套）
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue
        # 转义字符串 E'...' / e'...'
        if ch in "Ee" and i + 1 < n and sql[i + 1] == "'":
            i = _skip_escape_string(sql, i + 1)
            continue
        # 普通字符串 '...'（'' 转义）
        if ch == "'":
            i = _skip_simple_string(sql, i)
            continue
        # dollar 引号 $tag$...$tag$ 或 $$...$$
        if ch == "$":
            end = _dollar_tag_end(sql, i)
            if end != -1:
                tag = sql[i:end]
                closing = sql.find(tag, end)
                if closing == -1:
                    # 未闭合：丢弃剩余全部（后续会因语句不完整被数据库拒绝）
                    i = n
                else:
                    i = closing + len(tag)
                continue
        # 双引号标识符（"" 转义）——内容保留为 word（表名可能含中文），
        # 但其中的内容不可能是关键字误伤来源吗？可能是："select" as 列名。
        # 引号标识符是名字不是关键字，PG 里 "select" 永远是标识符，
        # 所以这里必须整体跳过、不参与关键字扫描。
        if ch == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        buf.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(sql[i])
                i += 1
            if buf:
                # 引号标识符是"名字"不是关键字（PG 里 "select" 永远是标识符），
                # 单独记 kind，关键字扫描与起始关键字判定都跳过它。
                tokens.append(_Token("quoted", "".join(buf)))
            continue
        # 裸标识符 / 关键字
        if _is_word_char(ch):
            j = i
            while j < n and _is_word_char(sql[j]):
                j += 1
            tokens.append(_Token("word", sql[i:j]))
            i = j
            continue
        tokens.append(_Token("other", ch))
        i += 1
    return tokens


def _skip_simple_string(sql: str, i: int) -> int:
    """跳过 '...' 字符串，i 指向起始引号。返回结束后的下标。"""
    i += 1
    n = len(sql)
    while i < n:
        if sql[i] == "'":
            if i + 1 < n and sql[i + 1] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return n


def _skip_escape_string(sql: str, quote_idx: int) -> int:
    """跳过 E'...' 转义字符串，quote_idx 指向起始引号。"""
    i = quote_idx + 1
    n = len(sql)
    while i < n:
        if sql[i] == "\\":
            i += 2
            continue
        if sql[i] == "'":
            if i + 1 < n and sql[i + 1] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return n


def _dollar_tag_end(sql: str, i: int) -> int:
    """若 sql[i:] 以 $tag$ 或 $$ 开头，返回 tag 结束下标（含第二个 $）；否则 -1。"""
    n = len(sql)
    if sql[i] != "$":
        return -1
    j = i + 1
    while j < n and (sql[j].isalnum() or sql[j] == "_"):
        j += 1
    if j < n and sql[j] == "$":
        return j + 1
    return -1


def _split_statements(tokens: list[_Token]) -> list[list[_Token]]:
    """按顶层分号切分语句。分号只可能出现在 other 记号里（字符串已被剥离）。"""
    statements: list[list[_Token]] = [[]]
    for token in tokens:
        if token.kind == "other" and token.text == ";":
            statements.append([])
        else:
            statements[-1].append(token)
    return statements


def _leading_keyword(tokens: list[_Token]) -> str | None:
    """语句首个关键字；跳过开头的括号（(select ...) 形式）。

    只认裸字（word）；引号标识符不是关键字，出现在句首即拒绝。
    """
    for token in tokens:
        if token.kind == "other" and token.text == "(":
            continue
        if token.kind == "word":
            return token.text.upper()
        return None
    return None


def validate_readonly_sql(sql: str) -> None:
    """校验一条 SQL 是否为单条只读查询；不合法抛 SqlRejected。

    规则：
    1. 必须恰好一条语句（多余分号/第二条语句拒绝）；
    2. 起始关键字必须是 SELECT / WITH / EXPLAIN（允许先写若干个左括号）；
    3. 全文（剥离字面量与注释后）不得出现任何写操作 / DDL / 会话控制关键字。
    """
    if sql is None or not sql.strip():
        raise SqlRejected("SQL 为空。请提供一条 SELECT / WITH / EXPLAIN 查询。")
    tokens = _tokenize(sql)
    statements = _split_statements(tokens)
    non_empty = [s for s in statements if s]
    if len(non_empty) > 1:
        raise SqlRejected(
            "拒绝了多条语句：本工具每条请求只允许一条 SELECT / WITH / EXPLAIN 查询。"
            "请拆开分多次调用。"
        )
    if not non_empty:
        raise SqlRejected("SQL 为空（只有注释或空白）。请提供一条查询。")
    statement = non_empty[0]
    leading = _leading_keyword(statement)
    if leading not in ALLOWED_LEADING:
        allowed = "、".join(sorted(ALLOWED_LEADING))
        raise SqlRejected(
            f"拒绝了该语句：起始关键字 {leading!r} 不在允许范围内。"
            f"本工具只读，仅允许 {allowed} 开头的单条查询。"
            "任何 INSERT / UPDATE / DELETE / DDL / 维护命令都不会被执行。"
        )
    for token in statement:
        if token.kind != "word":
            continue
        upper = token.text.upper()
        if upper in FORBIDDEN_KEYWORDS:
            raise SqlRejected(
                f"拒绝了该语句：包含只读环境不允许的关键字 {upper}。"
                "本工具只能查询（SELECT / WITH / EXPLAIN），"
                "写操作、DDL、会话控制一律禁止。"
            )


def json_safe(value: Any) -> Any:
    """把 psycopg 返回值转成 JSON 安全类型。

    Decimal -> str（保精度，金额不丢）、日期时间 -> ISO 字符串、
    二进制 -> `<binary N bytes>` 占位、UUID -> str、其他未知类型 -> str()。
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, memoryview):
        return f"<binary {len(value)} bytes>"
    if isinstance(value, (bytes, bytearray)):
        return f"<binary {len(value)} bytes>"
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    return str(value)


def fetch_capped_rows(cursor: Any, row_cap: int) -> tuple[list[tuple], bool]:
    """取最多 row_cap 行；若实际还有更多则截断并返回 truncated=True。

    通过 fetchmany(row_cap + 1) 判断是否存在第 cap+1 行。
    """
    rows = cursor.fetchmany(row_cap + 1)
    truncated = len(rows) > row_cap
    return rows[:row_cap], truncated


def _cap_cell(value: Any, max_cell_chars: int) -> tuple[Any, bool]:
    """把单个单元格限制在 max_cell_chars 内，返回 (值, 是否截断)。

    字符串超限时保留前 max_cell_chars 个字符并就地标注原长度；
    嵌套结构（list/dict）按序列化长度判断，超限时整体换成占位符。
    """
    safe = json_safe(value)
    if isinstance(safe, str):
        if len(safe) > max_cell_chars:
            return (
                safe[:max_cell_chars] + f"…[单元格已截断：原长 {len(safe)} 字符]",
                True,
            )
        return safe, False
    if isinstance(safe, (list, dict)):
        encoded = json.dumps(safe, ensure_ascii=False)
        if len(encoded) > max_cell_chars:
            return f"<单元格内容过长已截断：原长 {len(encoded)} 字符>", True
    return safe, False


def render_rows(
    columns: list[str],
    rows: Iterable[tuple],
    *,
    row_cap: int = DEFAULT_ROW_CAP,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_cell_chars: int = DEFAULT_MAX_CELL_CHARS,
    rows_truncated: bool = False,
) -> dict[str, Any]:
    """把列与行渲染成返回给 AI 的 JSON 安全 dict，含截断说明。

    三重上限：行数（row_cap）、单行字符量（max_chars，按序列化后的行累加）、
    单元格（max_cell_chars）。任一上限触发都会在 notice 里说明。

    rows_truncated 供调用方传入“数据库侧还有更多行已主动丢弃”的事实
    （如 fetch_capped_rows 取到第 cap+1 行）；此时 rows 里最多只有 row_cap 行，
    本函数自己判断不出来。
    """
    out_rows: list[list[Any]] = []
    chars = 0
    truncated_by_rows = rows_truncated
    truncated_by_chars = False
    truncated_by_cells = False
    count = 0
    for row in rows:
        safe_row: list[Any] = []
        for cell in row:
            capped, cell_truncated = _cap_cell(cell, max_cell_chars)
            safe_row.append(capped)
            truncated_by_cells = truncated_by_cells or cell_truncated
        row_len = len(json.dumps(safe_row, ensure_ascii=False))
        if count >= row_cap:
            truncated_by_rows = True
            break
        if chars + row_len > max_chars and out_rows:
            truncated_by_chars = True
            break
        out_rows.append(safe_row)
        chars += row_len
        count += 1

    result: dict[str, Any] = {
        "status": "ok",
        "columns": columns,
        "row_count": len(out_rows),
        "rows": out_rows,
    }
    notices: list[str] = []
    if truncated_by_rows:
        notices.append(
            f"结果超过单次 {row_cap} 行上限，已截断。"
            "请加 LIMIT、按日期/店铺/SKU 缩小范围，或先用聚合（count/sum + GROUP BY）看规模。"
        )
    if truncated_by_chars:
        notices.append(
            f"结果超过单次 {max_chars} 字符上限，已截断。"
            "请减少列数或加 LIMIT 分批查询。"
        )
    if truncated_by_cells:
        notices.append(
            f"部分单元格超过 {max_cell_chars} 字符上限，已截断并在单元格内标注原长度。"
            "如需完整内容，请缩小列范围（避免大 JSON/长文本列）或分页查询。"
        )
    if notices:
        result["truncated"] = True
        result["notice"] = " ".join(notices)
    else:
        result["truncated"] = False
    return result
