#!/usr/bin/env python3
"""将美国站父 ASIN 业务日报按周六至周五汇总后同步到运营五部飞书工作簿。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_connection import database_connection  # noqa: E402
from publish_parent_asin_operations_daily import BUSINESS_TABLE  # noqa: E402
from sync_feishu_parent_asin_operations_daily import (  # noqa: E402
    CHUNK_ROWS,
    FIFTH_DEPARTMENT,
    TARGET_SITE,
    TARGET_STORES,
    TARGETS_ENV,
    SHANGHAI_TZ,
    _column_name,
    _json_value,
    run_lark,
)


SHEET_NAME = "业务报告（父ASIN）周"
COLUMNS = (
    "周区间", "统计天数", "店铺", "站点", "父ASIN", "标题",
    "会话次数 – 移动应用", "会话次数 – 移动应用 – B2B", "会话次数 – 浏览器",
    "会话次数 – 浏览器 – B2B", "会话次数 – 总计", "会话次数 – 总计 – B2B",
    "会话百分比 – 移动应用 – B2B", "会话百分比 – 移动应用", "会话百分比 – 浏览器",
    "会话百分比 – 浏览器 – B2B", "会话百分比 – 总计", "会话百分比 – 总计 – B2B",
    "页面浏览量 – 移动应用", "页面浏览量 – 移动应用 – B2B", "页面浏览量 – 浏览器",
    "页面浏览量 – 浏览器 – B2B", "页面浏览量 – 总计", "页面浏览量 – 总计 – B2B",
    "页面浏览量百分比 – 移动应用", "页面浏览量百分比 – 移动应用 – B2B",
    "页面浏览量百分比 – 浏览器", "页面浏览量百分比 – 浏览器 – B2B",
    "页面浏览量百分比 – 总计", "页面浏览量百分比 – 总计 – B2B",
    "推荐报价（购买按钮）百分比", "推荐报价（购买按钮）百分比 – B2B",
    "已订购商品数量", "已订购商品数量 - B2B", "商品会话百分比", "商品会话百分比 - B2B",
    "已订购商品销售额", "已订购商品销售额 - B2B", "订单商品总数", "订单商品总数 - B2B",
    "数据更新时间", "业务表发布时间",
)

TEXT_COLUMNS = {"周区间", "店铺", "站点", "父ASIN", "标题"}
DATE_COLUMNS: set[str] = set()
TIMESTAMP_COLUMNS = {"数据更新时间", "业务表发布时间"}
MONEY_COLUMNS = {"已订购商品销售额", "已订购商品销售额 - B2B"}
RATIO_COLUMNS = {column for column in COLUMNS if "百分比" in column}
# 周表保留窗口：近3个月（按完整周六至周五对齐，约13周）
WEEKLY_RETENTION_DAYS = 90
WEEK_START_WEEKDAY = 5  # Saturday; Python Monday=0


def _week_start(value: date) -> date:
    """Return the Saturday starting the reporting week containing ``value``."""
    return value - timedelta(days=(value.weekday() - WEEK_START_WEEKDAY) % 7)


def _week_range_label(week_start: date, week_end: date) -> str:
    """周时间以周六至周五区间文本表示，如 2026.9.5-9.11。"""
    start_text = f"{week_start.year}.{week_start.month}.{week_start.day}"
    if week_end.year != week_start.year:
        end_text = f"{week_end.year}.{week_end.month}.{week_end.day}"
    else:
        end_text = f"{week_end.month}.{week_end.day}"
    return f"{start_text}-{end_text}"


def _weekly_query() -> str:
    placeholders = ", ".join(["%s"] * len(TARGET_STORES))
    return f'''
    WITH weekly AS (
        SELECT
            (date_trunc('week', ("日期" + interval '2 days')) - interval '2 days')::date AS week_start,
            (date_trunc('week', ("日期" + interval '2 days')) + interval '4 days')::date AS week_end,
            "店铺" AS store_name,
            "站点" AS site_code,
            "父ASIN" AS parent_asin,
            (array_agg("标题" ORDER BY "日期" DESC)
                FILTER (WHERE "标题" IS NOT NULL AND "标题" <> ''))[1] AS title,
            count(DISTINCT "日期")::bigint AS statistical_days,
            sum("会话次数 – 移动应用")::bigint AS sessions_mobile_app,
            sum("会话次数 – 移动应用 – B2B")::bigint AS sessions_mobile_app_b2b,
            sum("会话次数 – 浏览器")::bigint AS sessions_browser,
            sum("会话次数 – 浏览器 – B2B")::bigint AS sessions_browser_b2b,
            sum("会话次数 – 总计")::bigint AS sessions_total,
            sum("会话次数 – 总计 – B2B")::bigint AS sessions_total_b2b,
            sum("页面浏览量 – 移动应用")::bigint AS page_views_mobile_app,
            sum("页面浏览量 – 移动应用 – B2B")::bigint AS page_views_mobile_app_b2b,
            sum("页面浏览量 – 浏览器")::bigint AS page_views_browser,
            sum("页面浏览量 – 浏览器 – B2B")::bigint AS page_views_browser_b2b,
            sum("页面浏览量 – 总计")::bigint AS page_views_total,
            sum("页面浏览量 – 总计 – B2B")::bigint AS page_views_total_b2b,
            sum("推荐报价（购买按钮）百分比" * "页面浏览量 – 总计") AS buy_box_weighted,
            sum("推荐报价（购买按钮）百分比 – B2B" * "页面浏览量 – 总计 – B2B")
                AS buy_box_b2b_weighted,
            sum("已订购商品数量")::bigint AS units_ordered,
            sum("已订购商品数量 - B2B")::bigint AS units_ordered_b2b,
            sum("已订购商品销售额") AS ordered_product_sales,
            sum("已订购商品销售额 - B2B") AS ordered_product_sales_b2b,
            sum("订单商品总数")::bigint AS total_order_items,
            sum("订单商品总数 - B2B")::bigint AS total_order_items_b2b,
            max("数据更新时间") AS data_updated_at,
            max("业务表发布时间") AS business_published_at
        FROM {BUSINESS_TABLE}
        WHERE "店铺" IN ({placeholders})
          AND "站点" = %s
          AND "日期" >= %s
          AND "日期" < %s
        GROUP BY 1, 2, 3, 4, 5
    ), totals AS (
        SELECT
            w.*,
            sum(sessions_mobile_app) OVER store_week AS all_sessions_mobile_app,
            sum(sessions_mobile_app_b2b) OVER store_week AS all_sessions_mobile_app_b2b,
            sum(sessions_browser) OVER store_week AS all_sessions_browser,
            sum(sessions_browser_b2b) OVER store_week AS all_sessions_browser_b2b,
            sum(sessions_total) OVER store_week AS all_sessions_total,
            sum(sessions_total_b2b) OVER store_week AS all_sessions_total_b2b,
            sum(page_views_mobile_app) OVER store_week AS all_page_views_mobile_app,
            sum(page_views_mobile_app_b2b) OVER store_week AS all_page_views_mobile_app_b2b,
            sum(page_views_browser) OVER store_week AS all_page_views_browser,
            sum(page_views_browser_b2b) OVER store_week AS all_page_views_browser_b2b,
            sum(page_views_total) OVER store_week AS all_page_views_total,
            sum(page_views_total_b2b) OVER store_week AS all_page_views_total_b2b
        FROM weekly AS w
        WINDOW store_week AS (PARTITION BY week_start, store_name, site_code)
    )
    SELECT
        week_start,
        week_end,
        statistical_days,
        store_name,
        site_code,
        parent_asin,
        title,
        sessions_mobile_app,
        sessions_mobile_app_b2b,
        sessions_browser,
        sessions_browser_b2b,
        sessions_total,
        sessions_total_b2b,
        COALESCE(sessions_mobile_app_b2b::numeric / NULLIF(all_sessions_mobile_app_b2b, 0), 0),
        COALESCE(sessions_mobile_app::numeric / NULLIF(all_sessions_mobile_app, 0), 0),
        COALESCE(sessions_browser::numeric / NULLIF(all_sessions_browser, 0), 0),
        COALESCE(sessions_browser_b2b::numeric / NULLIF(all_sessions_browser_b2b, 0), 0),
        COALESCE(sessions_total::numeric / NULLIF(all_sessions_total, 0), 0),
        COALESCE(sessions_total_b2b::numeric / NULLIF(all_sessions_total_b2b, 0), 0),
        page_views_mobile_app,
        page_views_mobile_app_b2b,
        page_views_browser,
        page_views_browser_b2b,
        page_views_total,
        page_views_total_b2b,
        COALESCE(page_views_mobile_app::numeric / NULLIF(all_page_views_mobile_app, 0), 0),
        COALESCE(page_views_mobile_app_b2b::numeric / NULLIF(all_page_views_mobile_app_b2b, 0), 0),
        COALESCE(page_views_browser::numeric / NULLIF(all_page_views_browser, 0), 0),
        COALESCE(page_views_browser_b2b::numeric / NULLIF(all_page_views_browser_b2b, 0), 0),
        COALESCE(page_views_total::numeric / NULLIF(all_page_views_total, 0), 0),
        COALESCE(page_views_total_b2b::numeric / NULLIF(all_page_views_total_b2b, 0), 0),
        COALESCE(buy_box_weighted / NULLIF(page_views_total, 0), 0),
        COALESCE(buy_box_b2b_weighted / NULLIF(page_views_total_b2b, 0), 0),
        units_ordered,
        units_ordered_b2b,
        COALESCE(units_ordered::numeric / NULLIF(sessions_total, 0), 0),
        COALESCE(units_ordered_b2b::numeric / NULLIF(sessions_total_b2b, 0), 0),
        ordered_product_sales,
        ordered_product_sales_b2b,
        total_order_items,
        total_order_items_b2b,
        data_updated_at,
        business_published_at
    FROM totals
    ORDER BY store_name, week_start, parent_asin
    '''


def _fetch_rows() -> list[list[Any]]:
    today = datetime.now(SHANGHAI_TZ).date()
    current_week_start = _week_start(today)
    # 保留近3个月的完整周六至周五：窗口从90天前所在周的周六起，到上一周为止。
    floor_day = today - timedelta(days=WEEKLY_RETENTION_DAYS)
    floor_week_start = _week_start(floor_day)
    oldest_week_start = current_week_start - timedelta(days=7)
    while oldest_week_start - timedelta(days=7) >= floor_week_start:
        oldest_week_start -= timedelta(days=7)
    window_end = current_week_start
    with database_connection(profile="sync") as connection:
        rows = connection.execute(
            _weekly_query(),
            (*TARGET_STORES, TARGET_SITE, oldest_week_start, window_end),
        ).fetchall()
    if not rows:
        raise RuntimeError("运营五部美国站父ASIN周报没有可同步数据")
    # SQL 返回 week_start/week_end 两列，展示层合并为"周区间"一个文本列。
    if any(len(row) != len(COLUMNS) + 1 for row in rows):
        raise RuntimeError("运营五部美国站父ASIN周报列数与表头不一致")
    transformed: list[list[Any]] = []
    for row in rows:
        label = _week_range_label(row[0], row[1])
        values = [label, *row[2:]]
        transformed.append(
            [_json_value(value, column) for column, value in zip(COLUMNS, values)]
        )
    return transformed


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
    formats = {column: "yyyy-mm-dd" for column in DATE_COLUMNS}
    formats.update({column: "0.00%" for column in RATIO_COLUMNS})
    formats.update({column: "#,##0.00" for column in MONEY_COLUMNS})
    formats.update({column: "yyyy-mm-dd hh:mm:ss" for column in TIMESTAMP_COLUMNS})
    return formats


def _typed_sheet(
    rows: list[list[Any]], *, header: bool, start_cell: str | None = None
) -> dict[str, Any]:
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


def _target_sheet_info(token: str) -> dict[str, Any] | None:
    result = run_lark(["sheets", "+workbook-info", "--spreadsheet-token", token])
    return next(
        (
            sheet for sheet in result.get("data", {}).get("sheets", [])
            if sheet.get("sheet_name") == SHEET_NAME
        ),
        None,
    )


def _write_rows(token: str, rows: list[list[Any]]) -> None:
    expected_rows = len(rows)
    written_rows = 0
    for start in range(0, expected_rows, CHUNK_ROWS):
        chunk = rows[start : start + CHUNK_ROWS]
        run_lark(
            ["sheets", "+table-put", "--spreadsheet-token", token, "--sheets", "-"],
            {"sheets": [_typed_sheet(
                chunk,
                header=start == 0,
                start_cell=None if start == 0 else f"A{start + 2}",
            )]},
        )
        written_rows += len(chunk)
        time.sleep(0.35)
    if written_rows != expected_rows:
        raise RuntimeError(
            f"运营五部父ASIN周报写入行数不一致: expected={expected_rows}, actual={written_rows}"
        )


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
        if column in RATIO_COLUMNS:
            # 飞书 cells-get 会按 0.00% 返回显示值，允许半个最小显示单位的舍入差。
            return abs(expected_number - actual_number) <= Decimal("0.00005")
        return expected_number == actual_number
    except (InvalidOperation, ValueError):
        return False


def _validate(token: str, rows: list[list[Any]]) -> None:
    header = _cell_matrix(token, f"A1:{_column_name(len(COLUMNS))}1")
    actual_header = header[0] if header else []
    if [str(value or "") for value in actual_header] != list(COLUMNS):
        raise RuntimeError("飞书运营周报表头回读不一致")

    indexes = sorted({0, len(rows) // 2, len(rows) - 1})
    sample_columns = (
        0, 1, 2, 3, 4, 5,
        COLUMNS.index("会话次数 – 总计"),
        COLUMNS.index("会话百分比 – 总计"),
        COLUMNS.index("已订购商品销售额"),
    )
    width = max(sample_columns) + 1
    for index in indexes:
        row_number = index + 2
        actual_rows = _cell_matrix(
            token, f"A{row_number}:{_column_name(width)}{row_number}"
        )
        actual = actual_rows[0] if actual_rows else []
        if len(actual) < width:
            raise RuntimeError(f"飞书运营周报抽样回读列数不足: row={row_number}")
        for column_index in sample_columns:
            column = COLUMNS[column_index]
            if not _same_value(rows[index][column_index], actual[column_index], column):
                raise RuntimeError(
                    f"飞书运营周报抽样对账失败: row={row_number}, column={column}, "
                    f"expected={rows[index][column_index]!r}, actual={actual[column_index]!r}"
                )
    print(f"飞书运营周报抽样对账通过: samples={len(indexes)}", flush=True)


def _clear_stale_rows(
    token: str, old_row_count: int, new_row_count: int, old_column_count: int
) -> None:
    new_last_row = new_row_count + 1
    if old_row_count <= new_last_row:
        return
    run_lark([
        "sheets", "+cells-clear", "--spreadsheet-token", token,
        "--sheet-name", SHEET_NAME,
        "--range", f"A{new_last_row + 1}:{_column_name(max(old_column_count, len(COLUMNS)))}{old_row_count}",
        "--scope", "content", "--yes",
    ])


def sync_feishu_parent_asin_operations_weekly(
    targets: dict[str, dict[str, Any]], *, dry_run: bool = False
) -> dict[str, Any]:
    target = targets.get(FIFTH_DEPARTMENT)
    if not isinstance(target, dict) or not str(target.get("token", "")):
        raise RuntimeError(f"飞书目标配置缺少部门或 token: {FIFTH_DEPARTMENT}")
    rows = _fetch_rows()
    first_week = rows[0][0]
    last_week = rows[-1][0]
    print(
        f"运营五部美国站父ASIN周报 rows={len(rows)} "
        f"weeks={first_week}..{last_week} stores={','.join(TARGET_STORES)}"
    )
    if dry_run:
        return {
            "department": FIFTH_DEPARTMENT,
            "rows": len(rows),
            "published_rows": 0,
            "dry_run": True,
        }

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
    parser = argparse.ArgumentParser(description="同步运营五部美国站父ASIN业务周报到飞书")
    parser.add_argument("--targets-file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    targets_file = args.targets_file or (
        Path(os.environ[TARGETS_ENV]) if os.getenv(TARGETS_ENV) else None
    )
    if targets_file is None:
        parser.error(f"必须提供 --targets-file 或 {TARGETS_ENV}")
    targets = json.loads(targets_file.read_text(encoding="utf-8"))
    result = sync_feishu_parent_asin_operations_weekly(targets, dry_run=args.dry_run)
    print(
        f"运营五部父ASIN周报飞书同步完成: rows={result['published_rows']}, "
        f"dry_run={result['dry_run']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
