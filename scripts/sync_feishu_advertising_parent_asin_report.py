#!/usr/bin/env python3
"""将运营五部美国站父ASIN广告报告同步到飞书。"""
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

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_connection import database_connection  # noqa: E402
from lark_cli_runner import run_lark_cli  # noqa: E402
from publish_advertising_parent_asin_report import (  # noqa: E402
    BUSINESS_TABLE,
    COLUMNS,
)
from sync_feishu_parent_asin_operations_daily import (  # noqa: E402
    EXCEL_EPOCH,
    FIFTH_DEPARTMENT,
    LARK_RETRY_DELAYS,
    SHANGHAI_TZ,
    TARGETS_ENV,
    _column_name,
    _is_retryable_lark_error,
)


TARGET_STORES = ("Arolina-US", "Mojituo-US", "HOZIY-US")
TARGET_SITE = "US"
SHEET_NAME = "广告报告（父ASIN）"
CHUNK_ROWS = 2000
TEXT_COLUMNS = {
    "父ASIN", "店铺", "站点", "广告组合ID", "广告类型", "货币", "广告活动ID",
    "广告活动名称", "国家/地区", "广告组ID", "广告组名称", "零售商", "投放", "匹配类型",
}
DATE_COLUMNS = {"日期"}
TIMESTAMP_COLUMNS = {"数据更新时间", "业务表发布时间"}
MONEY_COLUMNS = {"花费", "7天总销售额", "7天内广告SKU销售额", "7天内其他SKU销售额"}
RATIO_COLUMNS = {
    "搜索结果首页首位展示量份额", "点击率(CTR)", "广告投入产出比 (ACOS) 总计", "7天的转化率",
}


def run_lark(args: list[str], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return run_lark_cli(args, payload=payload, identity="bot", protocol="cli")


def _json_value(value: Any, column: str) -> Any:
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
            "datetime64[ns]" if column in DATE_COLUMNS else
            "object" if column in TEXT_COLUMNS else
            "float64" if column in TIMESTAMP_COLUMNS or column in MONEY_COLUMNS or column in RATIO_COLUMNS
            or column == "总广告投资回报率 (ROAS)" else "int64"
        )
        for column in COLUMNS
    }


def _formats() -> dict[str, str]:
    formats = {"日期": "yyyy-mm-dd", "数据更新时间": "yyyy-mm-dd hh:mm:ss", "业务表发布时间": "yyyy-mm-dd hh:mm:ss"}
    formats.update({column: "0.00%" for column in RATIO_COLUMNS})
    formats["总广告投资回报率 (ROAS)"] = "0.00"
    formats.update({column: "#,##0.00" for column in MONEY_COLUMNS})
    return formats


def _typed_sheet(rows: list[list[Any]], *, header: bool, start_cell: str | None = None) -> dict[str, Any]:
    sheet: dict[str, Any] = {
        "name": SHEET_NAME, "mode": "overwrite", "header": header,
        "allow_overwrite": True, "columns": list(COLUMNS), "data": rows,
        "dtypes": _dtypes(), "formats": _formats(),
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
        ORDER BY "店铺", "日期", "父ASIN", "广告组合ID", "广告活动ID", "广告组ID"
    '''
    with database_connection(profile="sync") as connection:
        rows = connection.execute(query, (*TARGET_STORES, TARGET_SITE)).fetchall()
    if not rows:
        raise RuntimeError("运营五部美国站父ASIN广告报告没有可同步数据")
    return [[_json_value(value, column) for column, value in zip(COLUMNS, row)] for row in rows]


def _target_sheet_info(token: str) -> dict[str, Any] | None:
    result = run_lark(["sheets", "+workbook-info", "--spreadsheet-token", token])
    sheets = result.get("data", {}).get("sheets", [])
    return next((sheet for sheet in sheets if sheet.get("sheet_name") == SHEET_NAME), None)


def _ensure_sheet(token: str) -> dict[str, Any]:
    info = _target_sheet_info(token)
    if info:
        return info
    run_lark([
        "sheets", "+sheet-create", "--spreadsheet-token", token,
        "--title", SHEET_NAME, "--row-count", "50000", "--col-count", str(len(COLUMNS)),
    ])
    info = _target_sheet_info(token)
    if not info:
        raise RuntimeError(f"飞书工作簿创建工作表后仍无法找到: {SHEET_NAME}")
    return info


def _write_rows(token: str, rows: list[list[Any]]) -> None:
    for start in range(0, len(rows), CHUNK_ROWS):
        chunk = rows[start:start + CHUNK_ROWS]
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
    return [[cell.get("value") if isinstance(cell, dict) else None for cell in row] for row in cells]


def _same_value(expected: Any, actual: Any, column: str) -> bool:
    if column in TEXT_COLUMNS:
        return str(expected or "") == str(actual or "")
    if column in DATE_COLUMNS:
        return str(expected or "")[:10] == str(actual or "")[:10]
    try:
        return Decimal(str(expected or 0)) == Decimal(str(actual or 0))
    except (InvalidOperation, ValueError):
        return False


def _validate(token: str, rows: list[list[Any]]) -> None:
    header = _cell_matrix(token, f"A1:{_column_name(len(COLUMNS))}1")
    if [str(value or "") for value in (header[0] if header else [])] != list(COLUMNS):
        raise RuntimeError("飞书广告报告表头回读不一致")
    indexes = sorted({0, len(rows) // 2, len(rows) - 1})
    check_columns = (0, 1, 2, 3, 4, 8, 15, 20, 23, 30)
    for index in indexes:
        row_number = index + 2
        actual_rows = _cell_matrix(token, f"A{row_number}:{_column_name(len(COLUMNS))}{row_number}")
        actual = actual_rows[0] if actual_rows else []
        if len(actual) < len(COLUMNS):
            raise RuntimeError(f"飞书广告报告抽样回读列数不足: row={row_number}")
        for column_index in check_columns:
            column = COLUMNS[column_index]
            if not _same_value(rows[index][column_index], actual[column_index], column):
                raise RuntimeError(
                    f"飞书广告报告抽样对账失败: row={row_number}, column={column}, "
                    f"expected={rows[index][column_index]!r}, actual={actual[column_index]!r}"
                )
    print(f"飞书广告报告抽样对账通过: samples={len(indexes)}", flush=True)


def _clear_stale_rows(token: str, old_row_count: int, new_row_count: int, old_column_count: int) -> None:
    new_last_row = new_row_count + 1
    if old_row_count <= new_last_row:
        return
    run_lark([
        "sheets", "+cells-clear", "--spreadsheet-token", token,
        "--sheet-name", SHEET_NAME, "--range",
        f"A{new_last_row + 1}:{_column_name(max(old_column_count, len(COLUMNS)))}{old_row_count}",
        "--scope", "content", "--yes",
    ])


def sync_feishu_advertising_parent_asin_report(
    targets: dict[str, dict[str, Any]], *, dry_run: bool = False
) -> dict[str, Any]:
    target = targets.get(FIFTH_DEPARTMENT)
    if not isinstance(target, dict) or not str(target.get("token", "")):
        raise RuntimeError(f"飞书目标配置缺少部门或 token: {FIFTH_DEPARTMENT}")
    rows = _fetch_rows()
    print(f"运营五部美国站父ASIN广告报告 rows={len(rows)} stores={','.join(TARGET_STORES)}")
    if dry_run:
        return {"department": FIFTH_DEPARTMENT, "rows": len(rows), "published_rows": 0, "dry_run": True}
    token = str(target["token"])
    info = _ensure_sheet(token)
    old_row_count = int(info.get("row_count", 0) or 0)
    old_column_count = int(info.get("column_count", 0) or 0)
    _write_rows(token, rows)
    _validate(token, rows)
    _clear_stale_rows(token, old_row_count, len(rows), old_column_count)
    return {"department": FIFTH_DEPARTMENT, "rows": len(rows), "published_rows": len(rows), "dry_run": False}


def main() -> int:
    parser = argparse.ArgumentParser(description="同步运营五部美国站父ASIN广告报告到飞书")
    parser.add_argument("--targets-file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    targets_file = args.targets_file or (Path(os.environ[TARGETS_ENV]) if os.getenv(TARGETS_ENV) else None)
    if targets_file is None:
        parser.error(f"必须提供 --targets-files 或 {TARGETS_ENV}")
    targets = json.loads(targets_file.read_text(encoding="utf-8"))
    result = sync_feishu_advertising_parent_asin_report(targets, dry_run=args.dry_run)
    print(f"运营五部父ASIN广告报告飞书同步完成: rows={result['published_rows']}, dry_run={result['dry_run']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
