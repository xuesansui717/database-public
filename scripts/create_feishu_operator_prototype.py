#!/usr/bin/env python3
"""Create a drill-down prototype workbook from one operator's real data."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_connection import database_connection  # noqa: E402
from publish_feishu_operator_workbooks import ColorAgg, fetch_rows, make_color_aggs, mode, first_nonempty  # noqa: E402


OWNER = "区丽欢"
FOLDER = "YOURd7359ad532b739fe6176aa9"


def n(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return int(float(v or 0))


def history_by_sku() -> dict[str, int]:
    result: dict[str, int] = defaultdict(int)
    with database_connection("metabase") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT sku, COALESCE(SUM(units_sold), 0)
                FROM ads.sales_daily
                WHERE operator_name = %s
                GROUP BY sku
                """,
                (OWNER,),
            )
            for sku, units in cursor.fetchall():
                result[str(sku)] = int(units or 0)
    return result


def color_rows(aggs: list[ColorAgg], history: dict[str, int]) -> list[list[Any]]:
    rows = []
    for item in aggs:
        daily = item.sales["近3天销量"] / 3 * 0.3 + item.sales["近7天销量"] / 7 * 0.3 + item.sales["近14天销量"] / 14 * 0.2 + item.sales["近30天销量"] / 30 * 0.2
        fba = item.fba_total()
        total = item.total_stock()
        days = total / daily if daily > 0 else (999.0 if total > 0 else 0.0)
        if daily == 0 and total > 0:
            risk = "无销量积压"
        elif days < 30:
            risk = "高风险"
        elif days < 60:
            risk = "关注"
        elif days > 180:
            risk = "库存偏高"
        else:
            risk = "正常"
        suggested = max(round(daily * 60 - total), 0)
        rows.append([
            item.style, item.color, first_nonempty(item.images), OWNER, round(daily, 2),
            item.sales["今天销量"], item.sales["近3天销量"], item.sales["近7天销量"],
            item.sales["近14天销量"], item.sales["近30天销量"], history_sum(item, history),
            item.domestic("国内库存"), item.domestic("在途库存"), fba, item.fba["FBA可售"],
            item.fba["FBA调仓中"], item.fba["FBA计划入库"], item.fba["FBA预留"],
            item.fba["FBA标发在途"], item.fba["FBA实际在途"], item.fba["FBA入库中"],
            total, round(days, 2), risk, suggested, "待运营确认", "",
        ])
    return rows


def history_sum(item: ColorAgg, history: dict[str, int]) -> int:
    return sum(history.get(sku, 0) for sku in item.sku_domestic)


def product_rows(aggs: list[ColorAgg], history: dict[str, int]) -> list[list[Any]]:
    grouped: dict[str, list[ColorAgg]] = defaultdict(list)
    for item in aggs:
        grouped[item.style].append(item)
    rows = []
    for style in sorted(grouped):
        items = grouped[style]
        daily = sum(item.sales["近3天销量"] for item in items) / 3 * 0.3 + sum(item.sales["近7天销量"] for item in items) / 7 * 0.3 + sum(item.sales["近14天销量"] for item in items) / 14 * 0.2 + sum(item.sales["近30天销量"] for item in items) / 30 * 0.2
        total = sum(item.total_stock() for item in items)
        days = total / daily if daily > 0 else (999.0 if total > 0 else 0.0)
        rows.append([
            style, mode([p for item in items for p in item.parents]), first_nonempty([i for item in items for i in item.images]), OWNER,
            round(daily, 2), total, round(days, 2), sum(item.domestic("国内库存") for item in items),
            sum(item.domestic("在途库存") for item in items), sum(item.fba_total() for item in items),
            sum(item.fba["FBA可售"] for item in items), sum(history_sum(item, history) for item in items),
            "待运营确认", "",
        ])
    return rows


def detail_rows(raw_rows: list[dict[str, Any]], history: dict[str, int]) -> list[list[Any]]:
    rows = []
    for row in raw_rows:
        rows.append([
            row["店铺"], row["SKU"], row["子ASIN"], row["父ASIN"], row["款号"], row["花色"], row["图片"],
            n(row["今天销量"]), n(row["近3天销量"]), n(row["近7天销量"]), n(row["近14天销量"]), n(row["近30天销量"]),
            history.get(str(row["SKU"]), 0), n(row["国内库存"]), n(row["可用锁定量"]), n(row["在途库存"]),
            n(row["FBA可售"]), n(row["FBA调仓中"]), n(row["FBA计划入库"]), n(row["FBA预留"]), n(row["FBA标发在途"]), n(row["FBA实际在途"]), n(row["FBA入库中"]),
            n(row["FBA0-30天库龄"]), n(row["FBA31-60天库龄"]), n(row["FBA61-90天库龄"]), n(row["FBA91-180天库龄"]), n(row["FBA181-270天库龄"]), n(row["FBA271-330天库龄"]), n(row["FBA331-365天库龄"]), n(row["FBA365天以上库龄"]),
        ])
    return rows


def sheet(name: str, columns: list[str], data: list[list[Any]], numeric: set[str], decimals: set[str] = set()) -> dict[str, Any]:
    return {
        "name": name, "header": True, "mode": "overwrite", "allow_overwrite": True,
        "columns": columns, "data": data,
        "dtypes": {column: "float64" if column in decimals else "int64" if column in numeric else "object" for column in columns},
        "formats": {column: "0.00" for column in decimals},
    }


def main() -> int:
    raw = fetch_rows({OWNER})[OWNER]
    aggs = make_color_aggs(raw, OWNER)
    history = history_by_sku()
    payload = {
        "sheets": [
            sheet("产品汇总", ["款号", "父ASIN", "图片", "本表运营", "日均销量", "总库存", "总库存天数", "国内库存", "国内在途", "FBA库存", "FBA可售", "历史销量", "处理状态", "处理备注"], product_rows(aggs, history), {"日均销量", "总库存", "总库存天数", "国内库存", "国内在途", "FBA库存", "FBA可售", "历史销量"}, {"日均销量", "总库存天数"}),
            sheet("花色备货", ["款号", "花色", "图片", "本表运营", "日均销量", "今天销量", "近3天销量", "近7天销量", "近14天销量", "近30天销量", "历史销量", "国内库存", "国内在途", "FBA库存", "FBA可售", "FBA调仓中", "FBA计划入库", "FBA预留", "FBA标发在途", "FBA实际在途", "FBA入库中", "总库存", "库存天数", "风险等级", "模拟建议补货量", "运营处理", "处理备注"], color_rows(aggs, history), {"日均销量", "今天销量", "近3天销量", "近7天销量", "近14天销量", "近30天销量", "历史销量", "国内库存", "国内在途", "FBA库存", "FBA可售", "FBA调仓中", "FBA计划入库", "FBA预留", "FBA标发在途", "FBA实际在途", "FBA入库中", "总库存", "库存天数", "模拟建议补货量"}, {"日均销量", "库存天数"}),
            sheet("SKU明细", ["店铺", "SKU", "子ASIN", "父ASIN", "款号", "花色", "图片", "今天销量", "近3天销量", "近7天销量", "近14天销量", "近30天销量", "历史销量", "国内库存", "可用锁定量", "在途库存", "FBA可售", "FBA调仓中", "FBA计划入库", "FBA预留", "FBA标发在途", "FBA实际在途", "FBA入库中", "FBA0-30天", "FBA31-60天", "FBA61-90天", "FBA91-180天", "FBA181-270天", "FBA271-330天", "FBA331-365天", "FBA365天+"], detail_rows(raw, history), {"今天销量", "近3天销量", "近7天销量", "近14天销量", "近30天销量", "历史销量", "国内库存", "可用锁定量", "在途库存", "FBA可售", "FBA调仓中", "FBA计划入库", "FBA预留", "FBA标发在途", "FBA实际在途", "FBA入库中", "FBA0-30天", "FBA31-60天", "FBA61-90天", "FBA91-180天", "FBA181-270天", "FBA271-330天", "FBA331-365天", "FBA365天+"}),
            sheet("运营处理", ["款号", "花色", "风险等级", "模拟建议补货量", "运营最终补货量", "处理状态", "处理备注", "更新时间"], [[r[0], r[1], r[23], r[24], None, "待运营确认", "", None] for r in color_rows(aggs, history)], {"模拟建议补货量", "运营最终补货量"}),
        ]
    }
    command = ["lark-cli", "sheets", "+workbook-create", "--as", "bot", "--title", "运营库存补货台-原型（区丽欢）", "--folder-token", FOLDER, "--sheets", "-", "--format", "json"]
    result = subprocess.run(command, input=json.dumps(payload, ensure_ascii=False), text=True, capture_output=True)
    if result.returncode:
        print(result.stderr, file=sys.stderr)
        return result.returncode
    print(result.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
