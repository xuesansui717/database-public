#!/usr/bin/env python3
"""Publish the first online version of the three operator workbook tabs.

The source of truth is the published business inventory table.  The Excel file
is used as a logic reference only; its external workbook links are deliberately
not copied into Feishu.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_connection import database_connection  # noqa: E402


SOURCE_FIELDS = [
    "店铺", "SKU", "款号", "花色", "运营（创建人）", "图片", "父ASIN", "子ASIN",
    "今天销量", "近3天销量", "近7天销量", "近14天销量", "近30天销量",
    "未质检", "次品量", "国内库存", "可用锁定量", "在途库存",
    "国内0-15天库龄", "国内16-30天库龄", "国内31-90天库龄", "国内91天以上库龄",
    "FBA可售", "FBA调仓中", "FBA计划入库", "FBA预留", "FBA标发在途",
    "FBA实际在途", "FBA入库中", "FBA0-30天库龄", "FBA31-60天库龄",
    "FBA61-90天库龄", "FBA91-180天库龄", "FBA181-270天库龄",
    "FBA271-330天库龄", "FBA331-365天库龄", "FBA365天以上库龄",
]

SALES_FIELDS = ["今天销量", "近3天销量", "近7天销量", "近14天销量", "近30天销量"]
DOMESTIC_FIELDS = [
    "未质检", "次品量", "国内库存", "可用锁定量", "在途库存",
    "国内0-15天库龄", "国内16-30天库龄", "国内31-90天库龄", "国内91天以上库龄",
]
FBA_FIELDS = [
    "FBA可售", "FBA调仓中", "FBA计划入库", "FBA预留", "FBA标发在途",
    "FBA实际在途", "FBA入库中", "FBA0-30天库龄", "FBA31-60天库龄",
    "FBA61-90天库龄", "FBA91-180天库龄", "FBA181-270天库龄",
    "FBA271-330天库龄", "FBA331-365天库龄", "FBA365天以上库龄",
]

SALES_COLUMNS = [
    "图片", "款号", "花色", "本表运营", "日均销量", *SALES_FIELDS,
    *DOMESTIC_FIELDS[:5], *FBA_FIELDS[:7], "FBA总数量", "总库存",
    *DOMESTIC_FIELDS[5:], *FBA_FIELDS[7:],
    "国内备货量", "FBA备货量", "运营提交补货量", "运营处理", "处理备注",
]

PRODUCT_COLUMNS = [
    "款号", "父ASIN", "图片", "成本价", "分类", "产品状态", "状态", "开发员",
    "销售员", "品牌", "日均销量", "总库存", "总库存天数", "总库存结余",
    "国内库存", "国内在途", "FBA库存", "FBA可售库存", "FBA中转", "FBA在途",
    "FBA库存天数", "FBA库存结余", "90-180天", "181-270天", "271-365天", "365天+",
    "退款率", "库存成本", "0-15天", "16-30天", "31-90天", "91天+", "运营处理", "处理备注",
]


def n(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(float(value))


def first_nonempty(values: list[Any]) -> str:
    for value in values:
        if value not in (None, ""):
            return str(value)
    return ""


def mode(values: list[Any]) -> str:
    values = [str(v) for v in values if v not in (None, "")]
    return Counter(values).most_common(1)[0][0] if values else ""


@dataclass
class ColorAgg:
    style: str
    color: str
    operator: str
    images: list[Any] = field(default_factory=list)
    parents: list[Any] = field(default_factory=list)
    sales: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    fba: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    sku_domestic: dict[str, dict[str, int]] = field(default_factory=dict)

    def add(self, row: dict[str, Any]) -> None:
        self.images.append(row["图片"])
        self.parents.append(row["父ASIN"])
        for field_name in SALES_FIELDS:
            self.sales[field_name] += n(row[field_name])
        for field_name in FBA_FIELDS:
            self.fba[field_name] += n(row[field_name])
        sku_key = str(row["SKU"] or "__missing_sku__")
        current = self.sku_domestic.setdefault(sku_key, {})
        for field_name in DOMESTIC_FIELDS:
            current[field_name] = max(current.get(field_name, 0), n(row[field_name]))

    def domestic(self, field_name: str) -> int:
        return sum(values.get(field_name, 0) for values in self.sku_domestic.values())

    def fba_total(self) -> int:
        return sum(self.fba[field_name] for field_name in FBA_FIELDS[:7])

    def total_stock(self) -> int:
        return (
            self.domestic("未质检") + self.domestic("次品量") + self.domestic("国内库存")
            + self.domestic("可用锁定量") + self.domestic("在途库存") + self.fba_total()
        )

    def row(self) -> list[Any]:
        values: list[Any] = [
            first_nonempty(self.images), self.style, self.color, self.operator, 0.0,
        ]
        values.extend(self.sales[field_name] for field_name in SALES_FIELDS)
        values.extend(self.domestic(field_name) for field_name in DOMESTIC_FIELDS[:5])
        values.extend(self.fba[field_name] for field_name in FBA_FIELDS[:7])
        values.extend([self.fba_total(), self.total_stock()])
        values.extend(self.domestic(field_name) for field_name in DOMESTIC_FIELDS[5:])
        values.extend(self.fba[field_name] for field_name in FBA_FIELDS[7:])
        values.extend([None, None, None, "", ""])
        return values


def make_color_aggs(rows: list[dict[str, Any]], operator: str) -> list[ColorAgg]:
    grouped: dict[tuple[str, str], ColorAgg] = {}
    for row in rows:
        style = str(row["款号"] or "").strip()
        color = str(row["花色"] or "").strip()
        if not style:
            continue
        key = (style, color)
        grouped.setdefault(key, ColorAgg(style, color, operator)).add(row)
    return sorted(grouped.values(), key=lambda item: (item.style, item.color))


def make_product_rows(color_aggs: list[ColorAgg]) -> list[list[Any]]:
    grouped: dict[str, list[ColorAgg]] = defaultdict(list)
    for item in color_aggs:
        grouped[item.style].append(item)

    rows: list[list[Any]] = []
    for style in sorted(grouped):
        items = grouped[style]
        parent = mode([parent for item in items for parent in item.parents])
        image = first_nonempty([image for item in items for image in item.images])
        operator = items[0].operator
        sales = {name: sum(item.sales[name] for item in items) for name in SALES_FIELDS}
        domestic = {name: sum(item.domestic(name) for item in items) for name in DOMESTIC_FIELDS}
        fba = {name: sum(item.fba[name] for item in items) for name in FBA_FIELDS}
        fba_total = sum(item.fba_total() for item in items)
        total_stock = sum(item.total_stock() for item in items)
        daily = (sales["近3天销量"] / 3 * 0.3 + sales["近7天销量"] / 7 * 0.3
                 + sales["近14天销量"] / 14 * 0.2 + sales["近30天销量"] / 30 * 0.2)
        fba_in_transit = fba["FBA计划入库"] + fba["FBA标发在途"] + fba["FBA实际在途"] + fba["FBA入库中"]
        rows.append([
            style, parent, image, None, "", "", "", "", operator, "", round(daily, 6),
            total_stock, 0.0, None, domestic["国内库存"], domestic["在途库存"], fba_total,
            fba["FBA可售"], fba["FBA调仓中"], fba_in_transit, 0.0, None,
            fba["FBA91-180天库龄"], fba["FBA181-270天库龄"],
            fba["FBA271-330天库龄"] + fba["FBA331-365天库龄"], fba["FBA365天以上库龄"],
            None, None, domestic["国内0-15天库龄"], domestic["国内16-30天库龄"],
            domestic["国内31-90天库龄"], domestic["国内91天以上库龄"], "", "",
        ])
    return rows


def dtype_map(columns: list[str], numeric: set[str], decimal: set[str] | None = None) -> dict[str, str]:
    decimal = decimal or set()
    return {column: ("float64" if column in decimal else "int64" if column in numeric else "object") for column in columns}


def upload(token: str, sheets: list[dict[str, Any]]) -> None:
    payload = {"sheets": sheets}
    command = ["lark-cli", "sheets", "+table-put", "--as", "bot", "--spreadsheet-token", token, "--sheets", "-", "--format", "json"]
    result = subprocess.run(command, input=json.dumps(payload, ensure_ascii=False), text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError(f"table-put failed: {result.stderr[-2000:]}")


def apply_formulas(token: str, sales_count: int, product_count: int) -> None:
    operations: list[dict[str, Any]] = []
    if sales_count:
        last = sales_count + 1
        for cell, formula in [
            ("E2", "=IFERROR((G2/3*0.3+H2/7*0.3+I2/14*0.2+J2/30*0.2),0)"),
            ("W2", "=SUM(P2:V2)"),
            ("X2", "=SUM(K2:O2,W2)"),
        ]:
            operations.append({"shortcut": "+cells-set", "input": {
                "sheet_name": "销量预估", "range": cell,
                "cells": [[{"formula": formula}]], "copy_to_range": f"{cell[0]}2:{cell[0]}{last}",
            }})
    if product_count:
        last = product_count + 1
        for cell, formula in [
            ("M2", "=IFERROR(L2/K2,0)"),
            ("U2", "=IFERROR(Q2/K2,0)"),
            ("AB2", '=IF(D2="","",D2*L2)'),
        ]:
            col = "M" if cell == "M2" else "U" if cell == "U2" else "AB"
            operations.append({"shortcut": "+cells-set", "input": {
                "sheet_name": "产品登记", "range": cell,
                "cells": [[{"formula": formula}]], "copy_to_range": f"{col}2:{col}{last}",
            }})
    if not operations:
        return
    command = ["lark-cli", "sheets", "+batch-update", "--as", "bot", "--spreadsheet-token", token, "--operations", "-", "--yes", "--format", "json"]
    result = subprocess.run(command, input=json.dumps(operations, ensure_ascii=False), text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError(f"formula update failed: {result.stderr[-2000:]}")


def build_payloads(rows: list[dict[str, Any]], operator: str) -> tuple[dict[str, Any], dict[str, Any], int, int]:
    color_aggs = make_color_aggs(rows, operator)
    product_rows = make_product_rows(color_aggs)
    sales_numeric = set(SALES_COLUMNS[5:]) - {"运营处理", "处理备注"}
    sales_numeric -= {"国内备货量", "FBA备货量", "运营提交补货量"}
    sales_sheet = {
        "name": "销量预估", "mode": "overwrite", "header": True,
        "allow_overwrite": True, "columns": SALES_COLUMNS,
        "data": [item.row() for item in color_aggs],
        "dtypes": dtype_map(SALES_COLUMNS, sales_numeric, {"日均销量"}),
        "formats": {"日均销量": "0.00", "国内备货量": "0", "FBA备货量": "0", "运营提交补货量": "0"},
    }
    product_numeric = {"日均销量", "总库存", "总库存天数", "国内库存", "国内在途", "FBA库存", "FBA可售库存", "FBA中转", "FBA在途", "FBA库存天数", "90-180天", "181-270天", "271-365天", "365天+", "0-15天", "16-30天", "31-90天", "91天+"}
    product_sheet = {
        "name": "产品登记", "mode": "overwrite", "header": True,
        "allow_overwrite": True, "columns": PRODUCT_COLUMNS, "data": product_rows,
        "dtypes": dtype_map(PRODUCT_COLUMNS, product_numeric, {"日均销量", "总库存天数", "FBA库存天数", "成本价", "退款率"}),
        "formats": {"日均销量": "0.00", "总库存天数": "0.00", "FBA库存天数": "0.00", "成本价": "0.00", "退款率": "0.00%"},
    }
    return sales_sheet, product_sheet, len(color_aggs), len(product_rows)


def fetch_rows(operators: set[str]) -> dict[str, list[dict[str, Any]]]:
    quoted = ", ".join('"%s"' % field.replace('"', '""') for field in SOURCE_FIELDS)
    sql = f'''SELECT {quoted} FROM "业务"."商品销售库存总览" WHERE "运营（创建人）" IS NOT NULL'''
    result: dict[str, list[dict[str, Any]]] = defaultdict(list)
    with database_connection("metabase") as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql)
            for values in cursor.fetchall():
                row = dict(zip(SOURCE_FIELDS, values))
                operator = str(row["运营（创建人）"] or "")
                if operator in operators:
                    result[operator].append(row)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tokens-file", required=True)
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    tokens = json.loads(Path(args.tokens_file).read_text())
    operators = set(args.only or tokens.keys())
    rows_by_operator = fetch_rows(operators)
    for operator, token in tokens.items():
        if operator not in operators:
            continue
        rows = rows_by_operator.get(operator, [])
        sales_sheet, product_sheet, sales_count, product_count = build_payloads(rows, operator)
        print(f"{operator}: source={len(rows)} colors={sales_count} styles={product_count}", flush=True)
        if args.dry_run:
            continue
        upload(token, [sales_sheet, product_sheet])
        apply_formulas(token, sales_count, product_count)
        print(f"{operator}: published", flush=True)
        time.sleep(0.35)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
