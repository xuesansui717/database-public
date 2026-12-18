#!/usr/bin/env python3
"""按飞书“搜索词”子表的词根抓取 ABA 排名，增量写入排名周度宽表。

数据源：scripts/lingxing_ads_web.py（领星广告网页接口，非 OpenAPI）。
写入：每个品类一张子表，子表名即品类名（如“泳衣”；不存在的子表自动创建；
ABA_RANK_SHEET_GROUPS 可覆盖为自定义分组），绝不修改运营维护的“搜索词”子表；
每周每表只新增一列，插在 D 列（周列从新到旧，越靠右越早），列名为该周结束日
（周六），如“2026年6月20日”。
单表真实上限是飞书 500 万单元格（行 × 列）：数据超出建表网格时自动
+dim-insert 扩行/扩列；超过单元格预算时中止并提示归档旧周列或拆分子表。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lark_cli_runner import (  # noqa: E402
    LARK_RETRY_DELAYS,
    is_retryable_lark_error,
    run_lark_cli,
)
from lingxing_ads_web import (  # noqa: E402
    AbaAuthError,
    AbaSession,
    AbaSessionError,
    candidate_weeks,
    fetch_page,
    fetch_term_ranks,
    iso_year_weeks,
    latest_completed_week,
    load_session,
    normalize_term,
    resolve_session_path,
    resolve_week,
    week_end_label,
    week_label,
    week_number_label,
)

SPREADSHEET_TOKEN_ENV = "FEISHU_ABA_SEARCH_TERMS_TOKEN"
ROOT_SHEET = "搜索词"
RANK_SHEET = "排名表"
KEY_COLUMNS = ("词根", "品类", "搜索词")
# 飞书单表真实上限是 500 万单元格（行 × 列）；+sheet-create 最多建 5 万行，
# 但已存在的表可用 +dim-insert 在表尾继续扩行，因此按单元格预算校验。
CELL_LIMIT = 5_000_000
MAX_COLUMNS = 100
GROW_ROWS_CHUNK = 10_000
GROW_COLUMNS_CHUNK = 20
WRITE_CHUNK_ROWS = 2000
READ_WINDOW_ROWS = 20_000
CSV_MAX_CHARS = 10_000_000
DEFAULT_PAGE_SIZE = 200
DEFAULT_ACCURATE = 3
# 跨部门复用同一词根抓取结果时的内存词条上限（仅 Excel 单文件模式启用）
FETCH_CACHE_MAX_TERMS_ENV = "ABA_FETCH_CACHE_MAX_TERMS"
DEFAULT_FETCH_CACHE_MAX_TERMS = 400_000
# 自定义多子表分组（JSON：{子表名: [词根...]}）；不配置时按品类自动分组
SHEET_GROUPS_ENV = "ABA_RANK_SHEET_GROUPS"
# 领星 ERP 自动登录凭证文件（JSON：username/password，权限 600）；
# 配置后会话文件缺失或过期时会自动用无头浏览器重新登录。
LOGIN_CREDENTIALS_ENV = "LINGXING_ERP_CREDENTIALS_FILE"
AUTO_LOGIN_TIMEOUT = 300.0
ABA_SMS_RELAY_ENV = "ABA_SMS_RELAY_FILE"
ROW_PREFIX = re.compile(r"^\[row=(\d+)\]\s?")


class AbaSyncError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# 飞书 CLI
# ---------------------------------------------------------------------------


ABA_RETRYABLE_MARKERS = ("deadline exceeded", "context deadline")


def _is_retryable_lark_error(message: str) -> bool:
    return is_retryable_lark_error(message, ABA_RETRYABLE_MARKERS)


def run_lark(
    args: list[str],
    payload: dict[str, Any] | None = None,
    *,
    identity: str = "bot",
    retry: bool = True,
) -> dict[str, Any]:
    return run_lark_cli(
        args,
        payload=payload,
        identity=identity,
        retry=retry,
        protocol="cli",
        retryable_markers=ABA_RETRYABLE_MARKERS,
    )


def _column_name(column_number: int) -> str:
    if column_number < 1:
        raise ValueError("column_number must be positive")
    name = ""
    current = column_number
    while current:
        current, remainder = divmod(current - 1, 26)
        name = chr(ord("A") + remainder) + name
    return name


def _sheet_meta(token: str, sheet_name: str, *, identity: str) -> tuple[int, int]:
    result = run_lark(
        ["sheets", "+workbook-info", "--spreadsheet-token", token],
        identity=identity,
    )
    for sheet in (result.get("data") or {}).get("sheets") or []:
        if sheet.get("sheet_name") == sheet_name:
            return int(sheet.get("row_count") or 0), int(sheet.get("column_count") or 0)
    raise AbaSyncError(f"工作簿中找不到子表: {sheet_name}")


def _ensure_sheet_meta(token: str, sheet_name: str, *, identity: str) -> tuple[int, int]:
    """返回子表网格尺寸；品类子表不存在时自动创建。"""
    try:
        return _sheet_meta(token, sheet_name, identity=identity)
    except AbaSyncError as error:
        if "找不到子表" not in str(error):
            raise
    run_lark(
        [
            "sheets", "+sheet-create",
            "--spreadsheet-token", token,
            "--title", sheet_name,
            "--row-count", "50000",
            "--col-count", "20",
        ],
        identity=identity,
    )
    run_lark(
        [
            "sheets", "+cells-set",
            "--spreadsheet-token", token,
            "--sheet-name", sheet_name,
            "--range", f"A1:{_column_name(len(KEY_COLUMNS))}1",
            "--cells", "-",
        ],
        [[{"value": name} for name in KEY_COLUMNS]],
        identity=identity,
    )
    print(f"已创建品类子表: {sheet_name}", flush=True)
    return _sheet_meta(token, sheet_name, identity=identity)


def parse_annotated_csv(text: str) -> list[tuple[int, list[str]]]:
    """解析 +csv-get 的 annotated_csv，返回 [(真实行号, 字段列表)]。"""
    records: list[tuple[int, list[str]]] = []
    reader = csv.reader(io.StringIO(text))
    for fields in reader:
        if not fields:
            continue
        match = ROW_PREFIX.match(fields[0])
        if match is None:
            continue
        fields[0] = fields[0][match.end():]
        records.append((int(match.group(1)), fields))
    return records


def _read_csv(
    token: str,
    sheet_name: str,
    range_: str,
    *,
    identity: str,
) -> list[tuple[int, list[str]]]:
    result = run_lark(
        [
            "sheets", "+csv-get",
            "--spreadsheet-token", token,
            "--sheet-name", sheet_name,
            "--range", range_,
            "--max-chars", str(CSV_MAX_CHARS),
        ],
        identity=identity,
    )
    data = result.get("data") or {}
    text = data.get("annotated_csv") or ""
    if data.get("has_more"):
        raise AbaSyncError(
            f"读取 {sheet_name}!{range_} 仍未读完（has_more=true），"
            "请缩小读取窗口"
        )
    return parse_annotated_csv(text)


def _read_rows(
    token: str,
    sheet_name: str,
    first_row: int,
    last_row: int,
    last_column: str,
    *,
    identity: str,
) -> dict[int, list[str]]:
    """按行窗口读取 A..last_column，返回 {真实行号: 字段}。"""
    rows: dict[int, list[str]] = {}
    start = first_row
    while start <= last_row:
        end = min(start + READ_WINDOW_ROWS - 1, last_row)
        for row_number, fields in _read_csv(
            token,
            sheet_name,
            f"A{start}:{last_column}{end}",
            identity=identity,
        ):
            rows[row_number] = fields
        start = end + 1
    return rows


def _write_column_run(
    token: str,
    sheet_name: str,
    column_number: int,
    start_row: int,
    values: list[Any],
    *,
    identity: str,
) -> None:
    column = _column_name(column_number)
    for offset in range(0, len(values), WRITE_CHUNK_ROWS):
        chunk = values[offset:offset + WRITE_CHUNK_ROWS]
        first_row = start_row + offset
        last_row = first_row + len(chunk) - 1
        cells = [[{"value": value} if value is not None else {}] for value in chunk]
        run_lark(
            [
                "sheets", "+cells-set",
                "--spreadsheet-token", token,
                "--sheet-name", sheet_name,
                "--range", f"{column}{first_row}:{column}{last_row}",
                "--cells", "-",
            ],
            cells,
            identity=identity,
        )


def _write_row_block(
    token: str,
    sheet_name: str,
    start_row: int,
    rows: list[list[Any]],
    *,
    identity: str,
) -> None:
    for offset in range(0, len(rows), WRITE_CHUNK_ROWS):
        chunk = rows[offset:offset + WRITE_CHUNK_ROWS]
        first_row = start_row + offset
        last_row = first_row + len(chunk) - 1
        cells = [
            [({"value": value} if value is not None else {}) for value in row]
            for row in chunk
        ]
        run_lark(
            [
                "sheets", "+cells-set",
                "--spreadsheet-token", token,
                "--sheet-name", sheet_name,
                "--range", f"A{first_row}:C{last_row}",
                "--cells", "-",
            ],
            cells,
            identity=identity,
        )


def _grown_dimensions(
    grid_rows: int, grid_columns: int, need_rows: int, need_columns: int
) -> tuple[int, int]:
    """返回扩容后的网格尺寸（按整块扩，不实际调用飞书）。"""
    target_rows = grid_rows
    if need_rows > grid_rows:
        target_rows = grid_rows + -(-(need_rows - grid_rows) // GROW_ROWS_CHUNK) * GROW_ROWS_CHUNK
    target_columns = grid_columns
    if need_columns > grid_columns:
        target_columns = (
            grid_columns
            + -(-(need_columns - grid_columns) // GROW_COLUMNS_CHUNK) * GROW_COLUMNS_CHUNK
        )
    return target_rows, target_columns


def _grow_sheet(
    token: str,
    sheet_name: str,
    *,
    need_rows: int,
    need_columns: int,
    identity: str,
) -> tuple[int, int]:
    """确保子表网格至少有 need_rows 行、need_columns 列；返回扩容后的网格尺寸。

    +sheet-create 最多建 5 万行；已存在的表可用 +dim-insert 在表尾继续扩
    （--position 取当前行数/列字母，新空行/列落在该位置之前，即表尾）。
    """
    grid_rows, grid_columns = _sheet_meta(token, sheet_name, identity=identity)
    target_rows, target_columns = _grown_dimensions(
        grid_rows, grid_columns, need_rows, need_columns
    )
    if target_rows * target_columns > CELL_LIMIT:
        raise AbaSyncError(
            f"{sheet_name} 扩容后为 {target_rows} 行 × {target_columns} 列，"
            f"超过飞书单表 {CELL_LIMIT} 单元格上限；请归档旧周列或拆分子表"
        )
    if target_rows > grid_rows:
        grow = target_rows - grid_rows
        run_lark(
            [
                "sheets", "+dim-insert",
                "--spreadsheet-token", token,
                "--sheet-name", sheet_name,
                "--position", str(grid_rows),
                "--count", str(grow),
            ],
            identity=identity,
        )
        print(f"{sheet_name} 扩容: {grid_rows} 行 -> {target_rows} 行", flush=True)
        grid_rows = target_rows
    if target_columns > grid_columns:
        grow = target_columns - grid_columns
        run_lark(
            [
                "sheets", "+dim-insert",
                "--spreadsheet-token", token,
                "--sheet-name", sheet_name,
                "--position", _column_name(grid_columns),
                "--count", str(grow),
            ],
            identity=identity,
        )
        print(f"{sheet_name} 扩容: {grid_columns} 列 -> {target_columns} 列", flush=True)
        grid_columns = target_columns
    return grid_rows, grid_columns


def _insert_column(
    token: str,
    sheet_name: str,
    *,
    position: int,
    identity: str,
    count: int = 1,
) -> None:
    """在 position 列之前插入空列（1 起），原有列整体右移，网格列数 +count。"""
    run_lark(
        [
            "sheets", "+dim-insert",
            "--spreadsheet-token", token,
            "--sheet-name", sheet_name,
            "--position", _column_name(position),
            "--count", str(count),
        ],
        identity=identity,
    )
    print(
        f"{sheet_name} 插入周列: 在第 {position} 列（{_column_name(position)}）前",
        flush=True,
    )


def _write_week_column(
    token: str,
    column_number: int,
    values: list[Any],
    *,
    first_data_row: int,
    identity: str,
    sheet: str = RANK_SHEET,
) -> None:
    """整列覆盖写入（空格写成空字符串），保证重跑时不残留旧值。"""
    for offset in range(0, len(values), WRITE_CHUNK_ROWS):
        chunk = values[offset:offset + WRITE_CHUNK_ROWS]
        _write_column_run(
            token,
            sheet,
            column_number,
            first_data_row + offset,
            chunk,
            identity=identity,
        )


# ---------------------------------------------------------------------------
# 业务逻辑
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Root:
    text: str
    category: str

    @property
    def key(self) -> str:
        return normalize_term(self.text)


def _locate_column(headers: list[str], name: str) -> int | None:
    for index, value in enumerate(headers):
        if isinstance(value, str) and value.strip() == name:
            return index
    return None


def read_roots(
    token: str,
    *,
    identity: str,
    category: str | None = None,
    allow_empty: bool = False,
) -> list[Root]:
    """读取“搜索词”子表的词根；category 非空时只保留该品类。

    category 支持逗号分隔多个品类（如“泳衣,连衣裙”），每个品类会自动
    写入同名子表。allow_empty=True 时词根为空不报错（部门工作簿尚未填词根）。
    """
    row_count, column_count = _sheet_meta(token, ROOT_SHEET, identity=identity)
    rows = _read_rows(token, ROOT_SHEET, 1, max(row_count, 2), _column_name(max(column_count, 2)),
                      identity=identity)
    if 1 not in rows:
        raise AbaSyncError(f"{ROOT_SHEET} 子表为空")
    headers = rows[1]
    root_index = _locate_column(headers, "词根")
    category_index = _locate_column(headers, "品类")
    if root_index is None:
        raise AbaSyncError(f"{ROOT_SHEET} 子表缺少“词根”列，表头为: {headers}")
    wanted = {
        part.strip() for part in (category or "").split(",") if part.strip()
    }
    if wanted and category_index is None:
        raise AbaSyncError(f"{ROOT_SHEET} 子表缺少“品类”列，无法按品类筛选")
    roots: list[Root] = []
    seen: set[str] = set()
    for row_number in sorted(rows):
        if row_number == 1:
            continue
        fields = rows[row_number]
        value = fields[root_index] if root_index < len(fields) else ""
        if not isinstance(value, str) or not value.strip():
            continue
        row_category = ""
        if category_index is not None and category_index < len(fields):
            row_category = str(fields[category_index]).strip()
        if wanted and row_category not in wanted:
            continue
        text = value.strip()
        key = normalize_term(text)
        if not key or key in seen:
            continue
        seen.add(key)
        roots.append(Root(text=text, category=row_category))
    if not roots:
        if allow_empty:
            return []
        if wanted:
            raise AbaSyncError(
                f"{ROOT_SHEET} 子表没有品类为“{','.join(sorted(wanted))}”的词根"
            )
        raise AbaSyncError(f"{ROOT_SHEET} 子表没有可用的词根")
    return roots


def match_root(term: str, roots: list[Root]) -> int | None:
    """返回命中的最长词根下标（并列取靠前者）；未命中返回 None。"""
    normalized = normalize_term(term)
    best: int | None = None
    for index, root in enumerate(roots):
        if root.key and root.key in normalized:
            if best is None or len(root.key) > len(roots[best].key):
                best = index
    return best


def merge_terms(
    fetched: dict[str, dict[str, tuple[int, str]]],
    roots: list[Root],
) -> dict[str, tuple[int, int, str]]:
    """合并各词根抓取结果：{搜索词key: (排名, 词根下标, 展示词)}。"""
    merged: dict[str, tuple[int, int, str]] = {}
    for query_index, root in enumerate(roots):
        for key, (rank, display) in fetched.get(root.key, {}).items():
            matched = match_root(key, roots)
            root_index = matched if matched is not None else query_index
            previous = merged.get(key)
            if previous is None:
                merged[key] = (rank, root_index, display)
                continue
            previous_rank, previous_root, previous_display = previous
            best_root = (
                root_index
                if len(roots[root_index].key) > len(roots[previous_root].key)
                else previous_root
            )
            if rank < previous_rank:
                merged[key] = (rank, best_root, display)
            else:
                merged[key] = (previous_rank, best_root, previous_display)
    return merged


def _pick_week(
    session: AbaSession,
    roots: list[Root],
    *,
    report_week: str | None,
    accurate: int,
    page_size: int,
) -> tuple[date, date]:
    today = date.today()
    if report_week:
        return resolve_week(today, report_week)
    last_error: Exception | None = None
    for week in candidate_weeks(today):
        try:
            rows, total = fetch_page(
                session,
                roots[0].text,
                week[0],
                week[1],
                accurate=accurate,
                page=1,
                page_size=page_size,
            )
        except AbaAuthError:
            raise
        except RuntimeError as error:
            last_error = error
            print(
                f"周 {week_label(*week)} 查询失败（{error}），尝试更早一周",
                flush=True,
            )
            continue
        if rows or (total or 0) > 0:
            return week
        print(f"周 {week_label(*week)} 暂无数据，尝试更早一周", flush=True)
    if last_error is not None:
        raise last_error
    raise AbaSyncError("最近 4 周 ABA 接口都没有数据，请稍后重试")


def _read_rank_sheet(
    token: str,
    *,
    identity: str,
    sheet: str = RANK_SHEET,
) -> tuple[dict[int, list[str]], list[str], int, int]:
    grid_rows, grid_columns = _ensure_sheet_meta(token, sheet, identity=identity)
    last_column = _column_name(max(grid_columns, len(KEY_COLUMNS)))
    header_rows = _read_csv(
        token, sheet, f"A1:{last_column}1", identity=identity
    )
    headers = header_rows[0][1] if header_rows else []
    rows = _read_rows(
        token,
        sheet,
        1,
        max(grid_rows, 2),
        "C",
        identity=identity,
    )
    return rows, headers, grid_rows, grid_columns


def _read_column(
    token: str,
    column_index: int,
    grid_rows: int,
    *,
    identity: str,
    sheet: str = RANK_SHEET,
) -> dict[int, str]:
    column = _column_name(column_index + 1)
    result: dict[int, str] = {}
    start = 1
    while start <= grid_rows:
        end = min(start + READ_WINDOW_ROWS - 1, grid_rows)
        for row_number, fields in _read_csv(
            token,
            sheet,
            f"{column}{start}:{column}{end}",
            identity=identity,
        ):
            result[row_number] = fields[0] if fields else ""
        start = end + 1
    return result


@dataclass
class RankSheetState:
    rows: dict[int, list[str]]
    headers: list[str]
    grid_rows: int
    grid_columns: int
    row_by_key: dict[str, int]
    last_data_row: int
    sheet_name: str = RANK_SHEET

    def column_for(self, label: str) -> int | None:
        """按归一化周结束日找列，兼容历史标签格式与单元格空格。"""
        wanted = _week_key(label)
        matches = [
            index
            for index, value in enumerate(self.headers[len(KEY_COLUMNS):], len(KEY_COLUMNS))
            if (
                _week_key(value) == wanted
                if wanted is not None
                else isinstance(value, str) and value.strip() == str(label).strip()
            )
        ]
        if len(matches) > 1:
            columns = ", ".join(_column_name(index + 1) for index in matches)
            raise AbaSyncError(
                f"{self.sheet_name} 周列重复: {label} 出现在 {columns}；"
                "请先合并并删除重复列，脚本不会继续写入以免历史列再次错位"
            )
        return matches[0] if matches else None

    def last_header_index(self) -> int:
        return max(
            (
                index
                for index, value in enumerate(self.headers)
                if isinstance(value, str) and value.strip()
            ),
            default=len(KEY_COLUMNS) - 1,
        )

    def remember(
        self,
        week_column: int,
        label: str,
        roots: list[Root],
        merged: dict[str, tuple[int, int, str]],
        new_keys: list[str],
    ) -> None:
        if week_column >= len(self.headers):
            self.headers.extend([""] * (week_column + 1 - len(self.headers)))
        self.headers[week_column] = label
        next_row = self.last_data_row + 1
        for key in new_keys:
            _rank, root_index, display = merged[key]
            self.rows[next_row] = [
                roots[root_index].text,
                roots[root_index].category,
                display,
            ]
            self.row_by_key[key] = next_row
            next_row += 1
        self.last_data_row = next_row - 1


def _repair_week_headers(
    token: str,
    sheet: str,
    headers: list[str],
    *,
    identity: str,
    write: bool,
) -> list[tuple[int, str]]:
    """把损坏的周列表头按相邻周推断改回日期格式。

    典型场景：D1 被误存成 `7/25/2026`，而 E1 是 `2026年10月24日`；若不修复，
    同步会认为最新周缺列并插入新列，导致整行历史错位。返回 [(列号, 新标签)]。
    """
    last = max(
        (
            index
            for index, value in enumerate(headers)
            if str(value).strip()
        ),
        default=len(KEY_COLUMNS) - 1,
    )
    known: dict[int, date] = {}
    for index in range(len(KEY_COLUMNS), last + 1):
        key = _week_key(headers[index])
        if key:
            known[index] = date(*key)
    if not known:
        return []
    repairs: list[tuple[int, str]] = []
    for index in range(len(KEY_COLUMNS), last + 1):
        label = str(headers[index]).strip()
        if not label or index in known or not BROKEN_WEEK_LABEL_RE.match(label):
            continue
        nearest = min(known, key=lambda item: (abs(item - index), item))
        inferred = known[nearest] + timedelta(days=(nearest - index) * 7)
        new_label = week_end_label(inferred, inferred)
        headers[index] = new_label
        repairs.append((index + 1, new_label))
    if write:
        for column_number, label in repairs:
            _write_header(
                token,
                column_number,
                label,
                identity=identity,
                sheet=sheet,
            )
    if repairs:
        print(
            f"{sheet} 修复周列表头 {len(repairs)} 个: "
            + ", ".join(f"{_column_name(column)}={label}" for column, label in repairs),
            flush=True,
        )
    return repairs


def _load_rank_state(
    token: str,
    *,
    identity: str,
    sheet: str = RANK_SHEET,
    dry_run: bool = False,
) -> RankSheetState:
    rows, headers, grid_rows, grid_columns = _read_rank_sheet(
        token, identity=identity, sheet=sheet
    )
    _repair_week_headers(
        token, sheet, headers, identity=identity, write=not dry_run
    )
    # 周列表头必须唯一。重复周会让下一次“插在 D 列前”把整段历史继续右移，
    # 并让 Excel 导出带两列同名周；这里在任何 API 抓取和写入前直接阻断。
    seen_week_columns: dict[tuple[int, int, int], int] = {}
    for index, header in enumerate(headers[len(KEY_COLUMNS):], len(KEY_COLUMNS)):
        key = _week_key(header)
        if key is None:
            continue
        previous = seen_week_columns.get(key)
        if previous is not None:
            label = week_end_label(date(*key), date(*key))
            raise AbaSyncError(
                f"{sheet} 周列重复: {label} 出现在 "
                f"{_column_name(previous + 1)}、{_column_name(index + 1)}；"
                "停止同步，请先合并并删除重复列"
            )
        seen_week_columns[key] = index
    row_by_key: dict[str, int] = {}
    last_data_row = 1
    for row_number in sorted(rows):
        if row_number == 1:
            continue
        fields = rows[row_number]
        term = fields[2] if len(fields) > 2 else ""
        if not term.strip():
            continue
        row_by_key.setdefault(normalize_term(term), row_number)
        last_data_row = max(last_data_row, row_number)
    return RankSheetState(
        rows=rows,
        headers=headers,
        grid_rows=grid_rows,
        grid_columns=grid_columns,
        row_by_key=row_by_key,
        last_data_row=last_data_row,
        sheet_name=sheet,
    )


UNCATEGORIZED_SHEET = "未分类"


def _sheet_groups(roots: list[Root]) -> list[tuple[str, list[int]]]:
    """返回 [(子表名, 词根下标列表)]。

    默认每个品类一张子表，子表名即品类名（如“泳衣”）。设置
    ``ABA_RANK_SHEET_GROUPS`` 后按其 JSON 自定义分组，未配置的词根归入
    名称含“其他”的子表（没有则归入第一个子表）。
    """
    raw = (os.getenv(SHEET_GROUPS_ENV) or "").strip()
    if not raw:
        order: list[str] = []
        by_category: dict[str, list[int]] = {}
        for index, root in enumerate(roots):
            sheet = (root.category or "").strip() or UNCATEGORIZED_SHEET
            if sheet not in by_category:
                by_category[sheet] = []
                order.append(sheet)
            by_category[sheet].append(index)
        return [(sheet, by_category[sheet]) for sheet in order]
    try:
        config = json.loads(raw)
    except json.JSONDecodeError as error:
        raise AbaSyncError(f"{SHEET_GROUPS_ENV} 不是合法 JSON: {error}") from None
    if not isinstance(config, dict) or not config:
        raise AbaSyncError(
            f"{SHEET_GROUPS_ENV} 必须是非空对象，如 "
            '{"排名表-swim": ["swim"], "排名表-其他": ["bikini"]}'
        )
    by_key = {root.key: index for index, root in enumerate(roots)}
    assigned: dict[int, str] = {}
    groups: list[tuple[str, list[int]]] = []
    for sheet, names in config.items():
        if not isinstance(names, list):
            raise AbaSyncError(f"{SHEET_GROUPS_ENV} 中 {sheet} 的值必须是词根数组")
        indices: list[int] = []
        for name in names:
            key = normalize_term(str(name))
            index = by_key.get(key)
            if index is None:
                print(
                    f"[提示] 子表“{sheet}”配置的词根 {name} 不在“搜索词”中，已忽略",
                    flush=True,
                )
                continue
            if index in assigned:
                raise AbaSyncError(
                    f"词根 {name} 同时配置在“{assigned[index]}”和“{sheet}”"
                )
            assigned[index] = str(sheet)
            indices.append(index)
        groups.append((str(sheet), indices))
    default_sheet = next(
        (sheet for sheet, _ in groups if "其他" in sheet), groups[0][0]
    )
    for index, root in enumerate(roots):
        if index in assigned:
            continue
        print(
            f"[提示] 词根 {root.text} 未配置子表，写入“{default_sheet}”",
            flush=True,
        )
        for sheet, indices in groups:
            if sheet == default_sheet:
                indices.append(index)
                break
    return [item for item in groups if item[1]]


def _cache_terms_limit() -> int:
    """缓存词条上限：`ABA_FETCH_CACHE_MAX_TERMS` 覆盖，非法值回退默认。

    0 表示关闭跨部门缓存（本部门内重复词根仍只抓一次）；负数按 0 处理。
    """
    raw = (os.getenv(FETCH_CACHE_MAX_TERMS_ENV) or "").strip()
    if not raw:
        return DEFAULT_FETCH_CACHE_MAX_TERMS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_FETCH_CACHE_MAX_TERMS
    return max(value, 0)


class FetchCache:
    """跨部门复用同一词根抓取结果的**进程内**缓存（不落盘）。

    不同部门的「搜索词」页经常填同一个词根（如 `bathing suit` / ` bathing suit `），
    此前每个部门都完整重抓一遍。缓存键包含周区间与抓取参数，只有完全同参才复用：

        (week_start, week_end, accurate, page_size, root.key)

    因此不同周天然不共享；同一轮同步内同一词根只请求领星一次。
    `fetch_term_ranks` 的返回值只读使用，这里存引用、不复制（省内存）。

    前提假设：单进程、单会话。所有复用者必须是同一领星账号、同一站点
    （`session.country` / `profile_id` 相同）——缓存实例只在一次同步轮次内
    创建并传递，不跨进程、不跨账号共享。若将来在同一进程里对多个
    站点/账号抓取，必须把站点折进缓存键或各建一个实例。

    只缓存**完整**的抓取结果：分页可能被截断时（见
    `fetch_term_ranks_with_meta` 的完整性判据）照常使用本次数据写入，
    但不进缓存——否则一个部门的截断结果会被其它部门复用，而本轮又会
    记为「本周已同步」、次日不再重试。
    """

    def __init__(self, max_terms: int | None = None) -> None:
        self.max_terms = _cache_terms_limit() if max_terms is None else int(max_terms)
        self._entries: dict[tuple[date, date, int, int, str], dict[str, tuple[int, str]]] = {}
        self._roots: set[str] = set()
        self.term_count = 0
        self.hits = 0
        # 未入缓存的两种情况，分别计数供汇总行展示
        self.limit_skips = 0
        self.incomplete_skips = 0
        self._warned = False

    @staticmethod
    def make_key(
        week: tuple[date, date],
        accurate: int,
        page_size: int,
        root_key: str,
    ) -> tuple[date, date, int, int, str]:
        return (week[0], week[1], int(accurate), int(page_size), root_key)

    def get(
        self,
        week: tuple[date, date],
        accurate: int,
        page_size: int,
        root_key: str,
    ) -> dict[str, tuple[int, str]] | None:
        """命中返回缓存的抓取结果并计一次复用；未命中返回 None。"""
        self._roots.add(root_key)
        entry = self._entries.get(self.make_key(week, accurate, page_size, root_key))
        if entry is None:
            return None
        self.hits += 1
        return entry

    def store(
        self,
        week: tuple[date, date],
        accurate: int,
        page_size: int,
        root_key: str,
        terms: dict[str, tuple[int, str]],
    ) -> bool:
        """写入抓取结果；超出词条上限时只提示一次、不再新增存储。"""
        self._roots.add(root_key)
        key = self.make_key(week, accurate, page_size, root_key)
        if key in self._entries:
            return False
        if self.max_terms <= 0:
            # 上限 <= 0 视为关闭跨部门缓存
            self.limit_skips += 1
            return False
        if self.term_count + len(terms) > self.max_terms:
            self.limit_skips += 1
            if not self._warned:
                self._warned = True
                print(
                    f"抓取缓存词条已达上限 {self.max_terms} 条，"
                    "后续词根只复用已有结果、不再新增缓存",
                    flush=True,
                )
            return False
        self._entries[key] = terms
        self.term_count += len(terms)
        return True

    def mark_incomplete(self) -> None:
        """记录一次「抓取可能被截断、因此没有入缓存」。"""
        self.incomplete_skips += 1

    @property
    def root_count(self) -> int:
        """本轮出现过的唯一词根数（归一化后）。"""
        return len(self._roots)

    def summary(self) -> str:
        return (
            f"唯一词根 {self.root_count} 个 / 复用命中 {self.hits} 次 / "
            f"缓存词条 {self.term_count} 条（上限 {self.max_terms}）/ "
            f"因上限未缓存 {self.limit_skips} 个 / "
            f"因可能截断未缓存 {self.incomplete_skips} 个"
        )


def _fetch_week(
    session: AbaSession,
    roots: list[Root],
    week: tuple[date, date],
    *,
    accurate: int,
    page_size: int,
    cache: FetchCache | None = None,
) -> dict[str, tuple[int, int, str]]:
    fetched: dict[str, dict[str, tuple[int, str]]] = {}
    for index, root in enumerate(roots, start=1):
        if cache is not None:
            cached = cache.get(week, accurate, page_size, root.key)
            if cached is None and root.key in fetched:
                # 同一部门内重复填写的同一词根：直接用本部门已抓到的结果
                cached = fetched[root.key]
            if cached is not None:
                fetched[root.key] = cached
                print(f"  复用缓存: {root.text} ({len(cached)} 词)", flush=True)
                continue
        terms = fetch_term_ranks(
            session,
            root.text,
            week[0],
            week[1],
            accurate=accurate,
            page_size=page_size,
        )
        fetched[root.key] = terms
        if cache is not None:
            # 分页可能被截断的结果照常用于本部门写入，但不共享给其它部门
            complete = getattr(terms, "complete", True)
            reason = getattr(terms, "reason", "")
            if complete:
                cache.store(week, accurate, page_size, root.key, terms)
            else:
                cache.mark_incomplete()
                print(f"  未缓存（抓取可能截断: {reason}）", flush=True)
        print(f"  [{index}/{len(roots)}] {root.text}: {len(terms)} 个匹配词", flush=True)
    return merge_terms(fetched, roots)


def _partition_merged(
    merged: dict[str, tuple[int, int, str]],
    groups: list[tuple[str, list[int]]],
) -> dict[str, dict[str, tuple[int, int, str]]]:
    """按词根归属把合并结果拆到各子表。"""
    root_sheet: dict[int, str] = {}
    for sheet, indices in groups:
        for index in indices:
            root_sheet[index] = sheet
    partitioned: dict[str, dict[str, tuple[int, int, str]]] = {}
    for key, entry in merged.items():
        sheet = root_sheet.get(entry[1])
        if sheet is None:
            raise AbaSyncError(f"搜索词 {key} 的词根未分配子表")
        partitioned.setdefault(sheet, {})[key] = entry
    return partitioned


WEEK_LABEL_RE = re.compile(r"^(\d{4})年第(\d+)周$")
WEEK_DATE_LABEL_RE = re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日$")
# 被飞书按日期/数字格式损坏的周列（如 7/25/2026、46243）；只在看起来像
# 日期/数字时才按相邻周推断修复，避免误改自定义文本表头
BROKEN_WEEK_LABEL_RE = re.compile(
    r"^(?:\d{1,2}/\d{1,2}/\d{4}|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{5}(?:\.\d+)?)$"
)


def _week_key(label: str) -> tuple[int, int, int] | None:
    """把周列名归一成可排序的 (年, 月, 日)。

    新格式是周结束日“2026年6月20日”；兼容旧的“2026年第N周”
    （按该周周六所在 ISO 周换算）。
    """
    text = str(label).strip()
    match = WEEK_DATE_LABEL_RE.match(text)
    if match:
        return (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    match = WEEK_LABEL_RE.match(text)
    if not match:
        return None
    year, week = int(match.group(1)), int(match.group(2))
    try:
        end = date.fromisocalendar(year, week, 6)
    except ValueError:
        return None
    return (end.year, end.month, end.day)


def _week_insert_index(headers: list[str], label: str) -> int:
    """返回周列应插入的下标（0 起），保持周列从新到旧排列。

    周列按周标签排序：新周插在第一个比它旧的周列之前（最新周因此总在 D 列），
    比所有已有周都旧时排在最后一条周列右侧。
    """
    key = _week_key(label)
    last_week = len(KEY_COLUMNS) - 1
    for index in range(len(KEY_COLUMNS), len(headers)):
        value = headers[index]
        existing = _week_key(value) if isinstance(value, str) else None
        if existing is None:
            continue
        last_week = index
        if key is not None and existing < key:
            return index
    return last_week + 1


def _write_sheet_week(
    token: str,
    roots: list[Root],
    merged: dict[str, tuple[int, int, str]],
    state: RankSheetState,
    label: str,
    *,
    skip_if_complete: bool,
    force: bool,
    dry_run: bool,
    identity: str,
) -> dict[str, Any]:
    sheet = state.sheet_name

    if not merged:
        return {
            "sheet": sheet,
            "fetched_terms": 0,
            "new_terms": 0,
            "updated_terms": 0,
            "empty": True,
        }

    week_column = state.column_for(label)

    if week_column is not None and skip_if_complete and not force:
        column_values = _read_column(
            token, week_column, state.grid_rows, identity=identity, sheet=sheet
        )
        complete = all(
            state.row_by_key.get(key) is not None
            and column_values.get(state.row_by_key[key], "").strip() != ""
            for key in merged
        )
        if complete:
            print(
                f"{label} {sheet} 已完整写入，跳过（--force 可强制重跑）",
                flush=True,
            )
            return {
                "sheet": sheet,
                "fetched_terms": len(merged),
                "new_terms": 0,
                "updated_terms": len(merged),
                "skipped": True,
            }

    new_column = week_column is None
    insert_index = week_column
    insert_before_existing = False
    if new_column:
        # 周列从新到旧排列：新周插在第一个更旧的周列之前
        insert_index = _week_insert_index(state.headers, label)
        insert_before_existing = insert_index <= state.last_header_index()
        week_column = insert_index

    new_keys = [key for key in merged if key not in state.row_by_key]
    new_keys.sort(key=lambda key: (merged[key][1], merged[key][0], key))
    total_rows = state.last_data_row - 1 + len(new_keys)
    target_rows, target_columns = _grown_dimensions(
        state.grid_rows, state.grid_columns, total_rows + 1, state.grid_columns
    )
    if new_column:
        if insert_before_existing:
            target_columns += 1
        else:
            _, target_columns = _grown_dimensions(
                state.grid_rows,
                state.grid_columns,
                total_rows + 1,
                insert_index + 1,
            )
    if target_rows * target_columns > CELL_LIMIT:
        raise AbaSyncError(
            f"{sheet} 扩容后为 {target_rows} 行 × {target_columns} 列，"
            f"超过飞书单表 {CELL_LIMIT} 单元格上限；"
            f"请用 {SHEET_GROUPS_ENV} 拆分子表或归档旧周列"
        )

    summary = {
        "sheet": sheet,
        "fetched_terms": len(merged),
        "new_terms": len(new_keys),
        "updated_terms": len(merged) - len(new_keys),
        "column": _column_name(week_column + 1),
        "last_row": total_rows + 1,
    }
    if dry_run:
        # dry-run 也要推进内存状态，否则多周回填的 new_terms 会重复计数
        if new_column:
            if insert_before_existing:
                state.headers.insert(insert_index, label)
                state.grid_columns += 1
            else:
                if insert_index >= len(state.headers):
                    state.headers.extend(
                        [""] * (insert_index + 1 - len(state.headers))
                    )
                state.headers[insert_index] = label
                state.grid_columns = max(state.grid_columns, target_columns)
        state.remember(week_column, label, roots, merged, new_keys)
        return summary

    # 数据行可能超出建表时的 5 万行网格，先自动扩行（必要时补列）再写入
    need_columns = (
        insert_index + 1
        if new_column and not insert_before_existing
        else state.grid_columns
    )
    state.grid_rows, state.grid_columns = _grow_sheet(
        token,
        sheet,
        need_rows=total_rows + 1,
        need_columns=need_columns,
        identity=identity,
    )

    if new_column and insert_before_existing:
        _insert_column(token, sheet, position=insert_index + 1, identity=identity)
        state.grid_columns += 1
        state.headers.insert(insert_index, label)
    elif new_column:
        if insert_index >= len(state.headers):
            state.headers.extend([""] * (insert_index + 1 - len(state.headers)))
        state.headers[insert_index] = label
    if new_column or state.headers[week_column] != label:
        _write_header(token, week_column + 1, label, identity=identity, sheet=sheet)

    if new_keys:
        new_rows = [
            [
                roots[merged[key][1]].text,
                roots[merged[key][1]].category,
                merged[key][2],
            ]
            for key in new_keys
        ]
        _write_row_block(
            token,
            sheet,
            state.last_data_row + 1,
            new_rows,
            identity=identity,
        )

    values: list[Any] = [""] * total_rows
    for key, (rank, _root_index, _display) in merged.items():
        row_number = state.row_by_key.get(key)
        if row_number is not None:
            values[row_number - 2] = rank
    for offset, key in enumerate(new_keys):
        values[state.last_data_row - 1 + offset] = merged[key][0]
    _write_week_column(
        token,
        week_column + 1,
        values,
        first_data_row=2,
        identity=identity,
        sheet=sheet,
    )

    _update_categories(token, state.rows, roots, identity=identity, sheet=sheet)
    state.remember(week_column, label, roots, merged, new_keys)
    print(
        f"{label} {sheet} 写入完成: " + json.dumps(summary, ensure_ascii=False),
        flush=True,
    )
    return summary


def _write_week(
    token: str,
    roots: list[Root],
    merged: dict[str, tuple[int, int, str]],
    states: dict[str, RankSheetState],
    groups: list[tuple[str, list[int]]],
    week: tuple[date, date],
    *,
    skip_if_complete: bool,
    force: bool,
    dry_run: bool,
    identity: str,
) -> dict[str, Any]:
    label = week_end_label(*week)
    if not merged:
        print(f"{label} 接口无匹配词，跳过", flush=True)
        return {
            "week": label,
            "fetched_terms": 0,
            "new_terms": 0,
            "updated_terms": 0,
            "empty": True,
        }

    partitioned = _partition_merged(merged, groups)
    sheet_summaries = [
        _write_sheet_week(
            token,
            roots,
            partitioned.get(sheet, {}),
            states[sheet],
            label,
            skip_if_complete=skip_if_complete,
            force=force,
            dry_run=dry_run,
            identity=identity,
        )
        for sheet, _indices in groups
    ]

    total_new = sum(item["new_terms"] for item in sheet_summaries)
    summary: dict[str, Any] = {
        "week": label,
        "fetched_terms": len(merged),
        "new_terms": total_new,
        "updated_terms": len(merged) - total_new,
    }
    if all(item.get("skipped") for item in sheet_summaries):
        summary["skipped"] = True
    if len(groups) == 1:
        single = sheet_summaries[0]
        for field in ("column", "last_row"):
            if field in single:
                summary[field] = single[field]
    else:
        summary["sheets"] = sheet_summaries
    if dry_run:
        summary["dry_run"] = True
        print("dry-run: " + json.dumps(summary, ensure_ascii=False), flush=True)
    return summary


def _login_credentials_path() -> Path:
    value = (os.getenv(LOGIN_CREDENTIALS_ENV) or "").strip()
    return Path(value).expanduser() if value else Path.home() / ".config" / "lingxing-login.json"


def _auto_login(session_file: Path | str | None, *, accurate: int) -> AbaSession:
    """用 ERP 凭证调用 lingxing_web_login.py 重新登录，返回新会话。

    设置 ABA_SMS_RELAY_FILE 时透传 --sms-relay-file：无人值守登录遇两步
    验证会打印提示并告警失败，人工在同一命令上补 --sms-relay-file 重跑、
    把短信验证码写入该文件即可接力完成。
    """
    credentials = _login_credentials_path()
    target = resolve_session_path(session_file)
    if not credentials.exists():
        raise AbaSessionError(f"领星登录态不可用且未配置自动登录凭证: {credentials}")
    script = Path(__file__).resolve().with_name("lingxing_web_login.py")
    relay_file = (os.getenv(ABA_SMS_RELAY_ENV) or "").strip()
    command = [
        sys.executable,
        str(script),
        "--headless",
        "--credentials-file",
        str(credentials),
        "--path",
        str(target),
        "--accurate",
        str(accurate),
        "--timeout",
        "180",
    ]
    if relay_file:
        command += ["--sms-relay-file", relay_file]
    print(f"领星登录态不可用，尝试自动登录（凭证 {credentials.name}）……", flush=True)
    try:
        completed = subprocess.run(
            command,
            text=True,
            capture_output=True,
            timeout=AUTO_LOGIN_TIMEOUT,
        )
    except subprocess.TimeoutExpired as error:
        raise AbaSessionError(
            "领星自动登录超时（可能被滑块/二次验证阻塞），请人工登录后更新 "
            f"{target}"
        ) from error
    for line in (completed.stdout or "").splitlines():
        print(line, flush=True)
    if completed.returncode != 0:
        detail = ((completed.stderr or "").strip().splitlines() or [""])[-1]
        raise AbaSessionError(
            f"领星自动登录失败（exit {completed.returncode}）：{detail}；"
            f"请人工登录后更新 {target}"
        )
    return load_session(target)


def _load_session_for_run(
    session_file: Path | str | None,
    *,
    accurate: int,
) -> AbaSession:
    """加载会话；文件缺失/过期时自动登录一次，并在正式同步前做轻量校验。"""
    try:
        session = load_session(session_file)
    except AbaSessionError as error:
        print(f"{error}，", end="", flush=True)
        return _auto_login(session_file, accurate=accurate)
    if not isinstance(session, AbaSession):
        return session
    week = latest_completed_week(date.today())
    try:
        fetch_page(
            session,
            "bathing suit",
            week[0],
            week[1],
            accurate=accurate,
            page=1,
            page_size=1,
        )
    except AbaAuthError:
        print("领星登录态已过期，", end="", flush=True)
        return _auto_login(session_file, accurate=accurate)
    except RuntimeError:
        # 网络抖动等非登录问题不触发登录，交给正式抓取报错
        pass
    return session


def sync_feishu_aba_search_terms(
    *,
    spreadsheet_token: str,
    session_file: Path | str | None = None,
    report_week: str | None = None,
    accurate: int = DEFAULT_ACCURATE,
    page_size: int = DEFAULT_PAGE_SIZE,
    force: bool = False,
    skip_if_complete: bool = False,
    dry_run: bool = False,
    identity: str = "bot",
    backfill_year: int | None = None,
    backfill_from: str | None = None,
    backfill_until: str | None = None,
    category: str | None = None,
    target_sheet: str | None = None,
    skip_if_no_roots: bool = False,
    probe_empty: bool = False,
) -> dict[str, Any]:
    roots = read_roots(
        spreadsheet_token,
        identity=identity,
        category=category,
        allow_empty=skip_if_no_roots,
    )
    if not roots:
        print(
            f"{ROOT_SHEET} 子表没有可用的词根，跳过（--skip-if-no-roots）",
            flush=True,
        )
        return {
            "spreadsheet_token": spreadsheet_token,
            "skipped": True,
            "reason": "no_roots",
        }
    if backfill_until and not backfill_year:
        raise AbaSyncError("--backfill-until 只能与 --backfill-year 一起使用")
    session = _load_session_for_run(session_file, accurate=accurate)
    scope = f"（品类={category}）" if category else ""
    print(f"读取词根 {len(roots)} 个{scope}: " + ", ".join(root.text for root in roots), flush=True)
    groups = _sheet_groups(roots)
    if target_sheet:
        # 历史回填专用：把本次所有词根写入指定子表（按季度归档时使用）
        groups = [(target_sheet, list(range(len(roots))))]
    if len(groups) > 1:
        print(
            "排名表分组: "
            + ", ".join(
                f"{sheet}({len(indices)} 个词根)" for sheet, indices in groups
            ),
            flush=True,
        )
    states = {
        sheet: _load_rank_state(
            spreadsheet_token,
            identity=identity,
            sheet=sheet,
            dry_run=dry_run,
        )
        for sheet, _indices in groups
    }

    multi_week = False
    if backfill_year:
        weeks = iso_year_weeks(backfill_year)
        if not weeks:
            raise AbaSyncError(f"{backfill_year} 年没有已结束的 ABA 周")
        if backfill_from:
            resume_week = resolve_week(date.today(), backfill_from)
            weeks = [week for week in weeks if week[0] >= resume_week[0]]
            if not weeks:
                raise AbaSyncError(
                    f"--backfill-from {backfill_from} 不在 {backfill_year} 年已结束的 ABA 周范围内"
                )
            print(
                f"从 {week_number_label(*weeks[0])} 继续回填（--backfill-from={backfill_from}）",
                flush=True,
            )
        if backfill_until:
            until_week = resolve_week(date.today(), backfill_until)
            weeks = [week for week in weeks if week[1] <= until_week[1]]
            if not weeks:
                raise AbaSyncError(
                    f"--backfill-until {backfill_until} 不在 {backfill_year} 年已结束的 ABA 周范围内"
                )
        multi_week = True
        print(
            f"回填 {backfill_year} 年共 {len(weeks)} 周: "
            f"{week_number_label(*weeks[0])} ~ {week_number_label(*weeks[-1])}",
            flush=True,
        )
    elif report_week:
        if backfill_from:
            raise AbaSyncError("--backfill-from 只能与 --backfill-year 一起使用")
        weeks = [resolve_week(date.today(), report_week)]
    else:
        # 自动补最近窗口内尚未建列的周：周一数据偶尔晚发布，避免漏周
        recent = candidate_weeks(date.today())
        missing = [
            week
            for week in recent
            if any(
                rank_state.column_for(week_end_label(*week)) is None
                for rank_state in states.values()
            )
        ]
        if missing:
            weeks = list(reversed(missing))
            multi_week = len(weeks) > 1
            print(
                "最近窗口内缺列: " + ", ".join(week_number_label(*week) for week in weeks),
                flush=True,
            )
        else:
            weeks = [
                _pick_week(
                    session,
                    roots,
                    report_week=None,
                    accurate=accurate,
                    page_size=page_size,
                )
            ]

    details: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    empty: list[str] = []
    for index, week in enumerate(weeks, start=1):
        label = week_end_label(*week)
        print(
            f"=== [{index}/{len(weeks)}] {label}"
            f"（{week_label(*week)}，{week[0]} ~ {week[1]}）===",
            flush=True,
        )
        if probe_empty and not backfill_year:
            # 凌晨任务用：先抓 1~2 个大词根的第一页，判断该周数据是否已发布。
            # 未发布时直接跳过，避免为 21 个词根白跑 45 分钟。
            probe_ready = False
            try:
                for probe_root in roots[:2]:
                    probe_rows, probe_total = fetch_page(
                        session,
                        probe_root.text,
                        week[0],
                        week[1],
                        accurate=accurate,
                        page=1,
                        page_size=1,
                    )
                    if probe_rows or (probe_total or 0) > 0:
                        probe_ready = True
                        break
            except RuntimeError as error:
                print(f"{label} 探测失败，继续正式抓取: {error}", flush=True)
                probe_ready = True
            if not probe_ready:
                print(f"{label} 探测为空，数据尚未发布，跳过", flush=True)
                empty.append(label)
                continue
        try:
            merged = _fetch_week(
                session, roots, week, accurate=accurate, page_size=page_size
            )
        except AbaAuthError:
            raise
        except RuntimeError as error:
            if not multi_week:
                raise
            print(f"{label} 抓取失败，跳过: {error}", flush=True)
            failed.append({"week": label, "error": str(error)})
            continue

        if not merged:
            empty.append(label)
            continue
        details.append(
            _write_week(
                spreadsheet_token,
                roots,
                merged,
                states,
                groups,
                week,
                skip_if_complete=skip_if_complete,
                force=force,
                dry_run=dry_run,
                identity=identity,
            )
        )

    if backfill_year is None:
        if not details:
            return {
                "week": week_end_label(*weeks[-1]),
                "fetched_terms": 0,
                "new_terms": 0,
                "updated_terms": 0,
                "empty": True,
                "failed_weeks": failed,
                "empty_weeks": empty,
            }
        if len(weeks) == 1:
            return details[0]
        return {
            "week": details[-1]["week"],
            "weeks": details,
            "new_terms": sum(item.get("new_terms", 0) for item in details),
            "updated_terms": sum(item.get("updated_terms", 0) for item in details),
            "skipped": all(item.get("skipped") for item in details),
            "failed_weeks": failed,
            "empty_weeks": empty,
        }

    result = {
        "backfill_year": backfill_year,
        "weeks": len(weeks),
        "written_weeks": sum(1 for item in details if not item.get("skipped")),
        "skipped_weeks": sum(1 for item in details if item.get("skipped")),
        "new_terms_total": sum(item.get("new_terms", 0) for item in details),
        "failed_weeks": failed,
        "empty_weeks": empty,
        "details": details,
    }
    print(
        "回填完成: "
        + json.dumps(
            {key: value for key, value in result.items() if key != "details"},
            ensure_ascii=False,
        ),
        flush=True,
    )
    return result


def _write_header(
    token: str,
    column_number: int,
    label: str,
    *,
    identity: str,
    sheet: str = RANK_SHEET,
) -> None:
    column = _column_name(column_number)
    run_lark(
        [
            "sheets", "+cells-set",
            "--spreadsheet-token", token,
            "--sheet-name", sheet,
            "--range", f"{column}1",
            "--cells", "-",
        ],
        [[{"value": label}]],
        identity=identity,
    )


def _update_categories(
    token: str,
    existing_rows: dict[int, list[str]],
    roots: list[Root],
    *,
    identity: str,
    sheet: str = RANK_SHEET,
) -> None:
    updates: list[tuple[int, str]] = []
    for row_number in sorted(existing_rows):
        if row_number == 1:
            continue
        fields = existing_rows[row_number]
        term = fields[2] if len(fields) > 2 else ""
        if not term.strip():
            continue
        root_index = match_root(term, roots)
        if root_index is None:
            continue
        expected = roots[root_index].category
        current = fields[1].strip() if len(fields) > 1 else ""
        if expected and current != expected:
            updates.append((row_number, expected))
    if not updates:
        return
    run_start, run_values = updates[0][0], [updates[0][1]]
    previous_row = updates[0][0]
    for row_number, value in updates[1:]:
        if row_number == previous_row + 1:
            run_values.append(value)
        else:
            _write_column_run(
                token, sheet, 2, run_start, run_values, identity=identity
            )
            run_start, run_values = row_number, [value]
        previous_row = row_number
    _write_column_run(token, sheet, 2, run_start, run_values, identity=identity)


def main() -> int:
    parser = argparse.ArgumentParser(description="同步 ABA 搜索词排名到飞书")
    parser.add_argument("--spreadsheet-token", default=os.getenv(SPREADSHEET_TOKEN_ENV))
    parser.add_argument("--session-file", type=Path)
    parser.add_argument("--report-week", help="YYYY-MM-DD，吸附到所在 ABA 周")
    parser.add_argument(
        "--backfill-year",
        type=int,
        help="回填某年全部已结束的 ABA 周（如 2026），从第 1 周到最近完整周",
    )
    parser.add_argument(
        "--backfill-from",
        help="回填恢复起点（YYYY-MM-DD）；只能与 --backfill-year 一起使用",
    )
    parser.add_argument(
        "--backfill-until",
        help="回填结束周（YYYY-MM-DD，吸附到所在 ABA 周）；只能与 --backfill-year 一起使用",
    )
    parser.add_argument(
        "--target-sheet",
        help="把本次写入指定子表（历史归档用）；默认按品类写入同名子表",
    )
    parser.add_argument(
        "--category",
        default=os.getenv("ABA_SEARCH_TERM_CATEGORY") or None,
        help="只同步“搜索词”子表中该品类的词根（如 泳衣）；默认全部",
    )
    parser.add_argument("--accurate", type=int, default=DEFAULT_ACCURATE)
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
    parser.add_argument("--identity", default="bot", choices=("bot", "user"))
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--skip-if-complete", action="store_true")
    parser.add_argument(
        "--skip-if-no-roots",
        action="store_true",
        help="词根表为空时正常退出（部门工作簿尚未维护词根）",
    )
    parser.add_argument(
        "--probe-empty",
        action="store_true",
        help="先用大词根探测目标周，未发布时跳过全量抓取（凌晨任务用）",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.spreadsheet_token:
        print(f"缺少 --spreadsheet-token 或 {SPREADSHEET_TOKEN_ENV}", file=sys.stderr)
        return 2
    try:
        summary = sync_feishu_aba_search_terms(
            spreadsheet_token=args.spreadsheet_token,
            session_file=args.session_file,
            report_week=args.report_week,
            backfill_year=args.backfill_year,
            backfill_from=args.backfill_from,
            backfill_until=args.backfill_until,
            category=args.category,
            target_sheet=args.target_sheet,
            accurate=args.accurate,
            page_size=args.page_size,
            force=args.force,
            skip_if_complete=args.skip_if_complete,
            skip_if_no_roots=args.skip_if_no_roots,
            probe_empty=args.probe_empty,
            dry_run=args.dry_run,
            identity=args.identity,
        )
    except (AbaSessionError, AbaAuthError, AbaSyncError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
