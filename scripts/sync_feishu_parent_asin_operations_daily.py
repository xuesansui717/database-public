#!/usr/bin/env python3
"""将美国站父 ASIN 业务日报同步到运营五部飞书工作簿。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_connection import database_connection  # noqa: E402
from lark_cli_runner import (  # noqa: E402
    LARK_RETRY_DELAYS,
    is_retryable_lark_error,
    run_lark_cli,
)
from publish_parent_asin_operations_daily import BUSINESS_TABLE, COLUMNS  # noqa: E402


TARGETS_ENV = "FEISHU_BUSINESS_INVENTORY_TARGETS_FILE"
FIFTH_DEPARTMENT = "运营中心-运营五部（女装3部）"
TARGET_STORES = ("Arolina-US", "Mojituo-US", "HOZIY-US")
TARGET_SITE = "US"
SHEET_NAME = "业务报告（父ASIN）"
CHUNK_ROWS = 2000
EXCEL_EPOCH = datetime(1899, 12, 30)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

TEXT_COLUMNS = {"店铺", "站点", "父ASIN", "标题"}
DATE_COLUMNS = {"日期"}
TIMESTAMP_COLUMNS = {"数据更新时间", "业务表发布时间"}
MONEY_COLUMNS = {"已订购商品销售额", "已订购商品销售额 - B2B"}
RATIO_COLUMNS = {
    column for column in COLUMNS
    if "百分比" in column
}


def _is_retryable_lark_error(message: str) -> bool:
    return is_retryable_lark_error(message)


def run_lark(args: list[str], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    # 默认 bot 身份（生产 cli_YOURe59c1b6b32300 已授 full_access）。
    # 本地人工补跑时可用 LARK_CLI_AS=user 改用当前登录用户身份（如本机 lark-cli
    # 配的是其他应用、未获工作簿授权时的临时替代，见 FBA发货飞书表同步.md）。
    identity = os.getenv("LARK_CLI_AS", "bot").strip() or "bot"
    return run_lark_cli(args, payload=payload, identity=identity, protocol="cli")


def _column_name(column_number: int) -> str:
    if column_number < 1:
        raise ValueError("column_number must be positive")
    name = ""
    current = column_number
    while current:
        current, remainder = divmod(current - 1, 26)
        name = chr(ord("A") + remainder) + name
    return name


def _json_value(value: Any, column: str) -> Any:
    # Feishu table-put does not reliably clear an existing cell when the
    # payload contains JSON null.  Emit an explicit empty text value so a
    # title that disappeared upstream cannot leave stale text in the sheet.
    if value is None and column in TEXT_COLUMNS:
        return ""
    if isinstance(value, datetime):
        if column in TIMESTAMP_COLUMNS:
            local_value = value.astimezone(SHANGHAI_TZ).replace(tzinfo=None)
            return (local_value - EXCEL_EPOCH).total_seconds() / 86400
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _dtypes() -> dict[str, str]:
    return {
        column: (
            "datetime64[ns]" if column in DATE_COLUMNS
            else "object" if column in TEXT_COLUMNS
            else "float64" if column in TIMESTAMP_COLUMNS or column in MONEY_COLUMNS or column in RATIO_COLUMNS
            else "int64"
        )
        for column in COLUMNS
    }


def _formats() -> dict[str, str]:
    formats: dict[str, str] = {"日期": "yyyy-mm-dd"}
    formats.update({column: "0.00%" for column in RATIO_COLUMNS})
    formats.update({column: "#,##0.00" for column in MONEY_COLUMNS})
    formats.update({column: "yyyy-mm-dd hh:mm:ss" for column in TIMESTAMP_COLUMNS})
    return formats


def _typed_sheet(rows: list[list[Any]], *, header: bool, start_cell: str | None = None) -> dict[str, Any]:
    sheet: dict[str, Any] = {
        "name": SHEET_NAME,
        "mode": "overwrite",
        "header": header,
        "allow_overwrite": True,
        "columns": list(COLUMNS),
        "data": rows,
        "dtypes": _dtypes(),
        "formats": _formats(),
    }
    if start_cell:
        sheet["start_cell"] = start_cell
    return sheet


def _fetch_rows() -> list[list[Any]]:
    quoted = ", ".join(f'"{column}"' for column in COLUMNS)
    placeholders = ", ".join(["%s"] * len(TARGET_STORES))
    query = f'''
        SELECT {quoted}
        FROM {BUSINESS_TABLE}
        WHERE "店铺" IN ({placeholders})
          AND "站点" = %s
        ORDER BY "店铺", "日期", "父ASIN"
    '''
    with database_connection(profile="sync") as connection:
        rows = connection.execute(query, (*TARGET_STORES, TARGET_SITE)).fetchall()
    if not rows:
        raise RuntimeError("运营五部美国站父ASIN日报没有可同步数据")
    return [
        [_json_value(value, column) for column, value in zip(COLUMNS, row)]
        for row in rows
    ]


def _target_sheet_info(token: str) -> dict[str, Any] | None:
    result = run_lark([
        "sheets", "+workbook-info", "--spreadsheet-token", token,
    ])
    sheets = result.get("data", {}).get("sheets", [])
    return next(
        (sheet for sheet in sheets if sheet.get("sheet_name") == SHEET_NAME),
        None,
    )


def _write_rows(token: str, rows: list[list[Any]]) -> None:
    for start in range(0, len(rows), CHUNK_ROWS):
        chunk = rows[start : start + CHUNK_ROWS]
        run_lark(
            ["sheets", "+table-put", "--spreadsheet-token", token, "--sheets", "-"],
            {"sheets": [_typed_sheet(chunk, header=start == 0, start_cell=None if start == 0 else f"A{start + 2}")]},
        )
        time.sleep(0.35)


def _cell_matrix(token: str, cell_range: str) -> list[list[Any]]:
    result = run_lark([
        "sheets", "+cells-get", "--spreadsheet-token", token,
        "--sheet-name", SHEET_NAME, "--range", cell_range, "--include", "value",
    ])
    ranges = result.get("data", {}).get("ranges", [])
    cells = ranges[0].get("cells", []) if ranges else []
    return [
        [cell.get("value") if isinstance(cell, dict) else None for cell in row]
        for row in cells
    ]


def _same_value(expected: Any, actual: Any, column: str) -> bool:
    if column in TEXT_COLUMNS:
        return str(expected or "") == str(actual or "")
    if column in DATE_COLUMNS:
        return str(expected or "")[:10] == str(actual or "")[:10]
    try:
        expected_text = str(expected or 0).replace(",", "").strip()
        actual_text = str(actual or 0).replace(",", "").strip()
        expected_ratio = expected_text.endswith("%")
        actual_ratio = actual_text.endswith("%")
        if expected_ratio:
            expected_text = expected_text[:-1].strip()
        if actual_ratio:
            actual_text = actual_text[:-1].strip()
        expected_number = Decimal(expected_text or 0)
        actual_number = Decimal(actual_text or 0)
        if expected_ratio:
            expected_number /= 100
        if actual_ratio:
            actual_number /= 100
        return expected_number == actual_number
    except (InvalidOperation, ValueError):
        return False


def _validate(token: str, rows: list[list[Any]]) -> None:
    header = _cell_matrix(token, f"A1:{_column_name(len(COLUMNS))}1")
    actual_header = header[0] if header else []
    if [str(value or "") for value in actual_header] != list(COLUMNS):
        raise RuntimeError("飞书运营日报表头回读不一致")

    indexes = sorted({0, len(rows) // 2, len(rows) - 1})
    for index in indexes:
        row_number = index + 2
        width = max(
            COLUMNS.index("会话次数 – 移动应用") + 1,
            COLUMNS.index("已订购商品销售额") + 1,
        )
        actual_rows = _cell_matrix(token, f"A{row_number}:{_column_name(width)}{row_number}")
        actual = actual_rows[0] if actual_rows else []
        if len(actual) < width:
            raise RuntimeError(f"飞书运营日报抽样回读列数不足: row={row_number}")
        for column_index in (0, 1, 2, 3, 4, 5, COLUMNS.index("已订购商品销售额")):
            column = COLUMNS[column_index]
            if not _same_value(rows[index][column_index], actual[column_index], column):
                raise RuntimeError(
                    f"飞书运营日报抽样对账失败: row={row_number}, column={column}, "
                    f"expected={rows[index][column_index]!r}, actual={actual[column_index]!r}"
                )
    print(f"飞书运营日报抽样对账通过: samples={len(indexes)}", flush=True)


def _clear_stale_rows(token: str, old_row_count: int, new_row_count: int, old_column_count: int) -> None:
    new_last_row = new_row_count + 1
    if old_row_count <= new_last_row:
        return
    run_lark([
        "sheets", "+cells-clear", "--spreadsheet-token", token,
        "--sheet-name", SHEET_NAME,
        "--range", f"A{new_last_row + 1}:{_column_name(max(old_column_count, len(COLUMNS)))}{old_row_count}",
        "--scope", "content", "--yes",
    ])


def sync_feishu_parent_asin_operations_daily(
    targets: dict[str, dict[str, Any]], *, dry_run: bool = False
) -> dict[str, Any]:
    target = targets.get(FIFTH_DEPARTMENT)
    if not isinstance(target, dict) or not str(target.get("token", "")):
        raise RuntimeError(f"飞书目标配置缺少部门或 token: {FIFTH_DEPARTMENT}")
    rows = _fetch_rows()
    print(f"运营五部美国站父ASIN日报 rows={len(rows)} stores={','.join(TARGET_STORES)}")
    if dry_run:
        return {"department": FIFTH_DEPARTMENT, "rows": len(rows), "published_rows": 0, "dry_run": True}

    token = str(target["token"])
    info = _target_sheet_info(token)
    old_row_count = int((info or {}).get("row_count", 0) or 0)
    old_column_count = int((info or {}).get("column_count", 0) or 0)
    _write_rows(token, rows)
    _validate(token, rows)
    _clear_stale_rows(token, old_row_count, len(rows), old_column_count)
    return {
        "department": FIFTH_DEPARTMENT,
        "rows": len(rows),
        "published_rows": len(rows),
        "dry_run": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="同步运营五部美国站父ASIN业务日报到飞书")
    parser.add_argument("--targets-file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    targets_file = args.targets_file or (
        Path(os.environ[TARGETS_ENV]) if os.getenv(TARGETS_ENV) else None
    )
    if targets_file is None:
        parser.error(f"必须提供 --targets-file 或 {TARGETS_ENV}")
    targets = json.loads(targets_file.read_text(encoding="utf-8"))
    result = sync_feishu_parent_asin_operations_daily(targets, dry_run=args.dry_run)
    print(
        f"运营五部父ASIN日报飞书同步完成: rows={result['published_rows']}, "
        f"dry_run={result['dry_run']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
