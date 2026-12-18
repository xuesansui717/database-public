#!/usr/bin/env python3
"""Complete the Excel-compatible operator summary tabs in Feishu.

The detail tab remains the operator-maintained fact table.  The two summary
tabs use formulas against that detail tab, so changes to detail quantities flow
through inside the same Feishu workbook.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_connection import database_connection  # noqa: E402
from publish_feishu_operator_workbooks import (  # noqa: E402
    FBA_FIELDS,
    SALES_FIELDS,
    ColorAgg,
    fetch_rows,
    make_color_aggs,
    mode,
    first_nonempty,
)


SALES_COLUMNS = [
    "花色图片", "型号", "花色", "分类", "品牌", "销售员", "平均日销",
    "今日销量", "近3天销量", "近7天销量", "近14天销量", "近30天销量", "历史销量",
    "未质检", "次品量", "广州仓总库存", "可用锁定量", "国内在途库存", "可售", "调仓中",
    "入库接收数量", "FBA预留", "标发在途", "入库处理数量", "FBA总数量", "总库存",
    "0-90天", "91-180天", "181-270天", "271-365天", "365天+",
    "0-15天", "16-30天", "31-90天", "91天+",
    "7月-1", "8月-1", "9月-1", "10月-1", "11月-1", "12月-2",
    "预留列", "FBA库存天数", "总库存天数", "退货系数", "国内备货天数",
    "国内备货起始时间1", "国内备货终止时间2", "国内预估销量", "国内预估销量-考虑退货率", "国内备货量",
    "运营提交补货量", "FBA备货天数", "FBA备货起始时间1", "FBA备货终止时间2", "FBA预估销量",
    "FBA预估销量-考虑退货率", "FBA备货量", "清库存操作", "清库存目标",
    "6月清库存目标", "7月清库存目标", "8月清库存目标", "9月清库存目标",
    "历史12月-1", "历史1月-1", "历史2月-1", "历史3月-1", "历史4月", "历史5月", "历史6月", "历史7月", "历史8月", "历史9月",
    "历史10月", "历史11月", "历史12月-2", "历史1月-2", "历史2月-2", "历史3月-2",
]

PRODUCT_COLUMNS = [
    "型号", "父ASIN", "图片", "成本价", "分类", "产品状态", "状态", "开发员",
    "销售员", "品牌", "日均销量", "总库存", "总库存天数", "总库存结余",
    "国内库存", "国内在途", "FBA库存", "FBA可售库存", "FBA中转", "FBA在途",
    "FBA库存天数", "FBA库存结余", "90-180天", "91-180天", "181-270天", "271-365天",
    "365天+", "退款率", "库存成本", "0-15天", "16-30天", "31-90天", "91天+", "运营处理", "处理备注",
]

SALES_NUMERIC = {
    column for column in SALES_COLUMNS[6:] if column not in {"分类", "品牌", "销售员", "", "清库存操作", "清库存目标"}
}
SALES_DECIMAL = {"平均日销", "FBA库存天数", "总库存天数", "退货系数", "预估销量", "预估销量-考虑退货率"}
PRODUCT_NUMERIC = {
    "日均销量", "总库存", "总库存天数", "国内库存", "国内在途", "FBA库存", "FBA可售库存",
    "FBA中转", "FBA在途", "FBA库存天数", "90-180天", "91-180天", "181-270天",
    "271-365天", "365天+", "0-15天", "16-30天", "31-90天", "91天+",
}
PRODUCT_DECIMAL = {"日均销量", "总库存天数", "FBA库存天数", "成本价", "退款率"}


def col_letter(number: int) -> str:
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def dtypes(columns: list[str], numeric: set[str], decimal: set[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for index, column in enumerate(columns):
        key = column or f"列{index + 1}"
        result[key] = "float64" if column in decimal else "int64" if column in numeric else "object"
    return result


def formats(columns: list[str], decimal: set[str]) -> dict[str, str]:
    result = {}
    for column in decimal:
        if column in columns and column == "退货系数":
            result[column] = "0.00"
        elif column in columns:
            result[column] = "0.00"
    return result


def query_history(operators: set[str]) -> dict[tuple[str, str], int]:
    result: dict[tuple[str, str], int] = defaultdict(int)
    with database_connection("metabase") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT operator_name, sku, COALESCE(SUM(units_sold), 0)
                FROM ads.sales_daily
                WHERE operator_name = ANY(%s)
                GROUP BY operator_name, sku
                """,
                (list(operators),),
            )
            for operator, sku, units in cursor.fetchall():
                result[(str(operator), str(sku))] = int(units or 0)
    return result


def add_history(aggs: list[ColorAgg], history: dict[tuple[str, str], int]) -> dict[tuple[str, str], int]:
    result: dict[tuple[str, str], int] = {}
    for item in aggs:
        total = sum(history.get((item.operator, sku), 0) for sku in item.sku_domestic)
        result[(item.style, item.color)] = total
    return result


def sales_row(item: ColorAgg, history: dict[tuple[str, str], int]) -> list[Any]:
    values: dict[str, Any] = {
        "花色图片": first_nonempty(item.images), "型号": item.style, "花色": item.color,
        "分类": "", "品牌": "", "销售员": item.operator, "平均日销": 0.0,
        "历史销量": history.get((item.style, item.color), 0), "退货系数": 0.9,
        "清库存操作": "", "清库存目标": "",
    }
    return [values.get(column, None) for column in SALES_COLUMNS]


def product_rows(aggs: list[ColorAgg]) -> list[list[Any]]:
    grouped: dict[str, list[ColorAgg]] = defaultdict(list)
    for item in aggs:
        grouped[item.style].append(item)
    rows = []
    for style in sorted(grouped):
        items = grouped[style]
        values: dict[str, Any] = {
            "型号": style,
            "父ASIN": mode([parent for item in items for parent in item.parents]),
            "图片": first_nonempty([image for item in items for image in item.images]),
            "成本价": None, "分类": "", "产品状态": "", "状态": "", "开发员": "",
            "销售员": items[0].operator, "品牌": "", "退款率": None,
            "运营处理": "", "处理备注": "",
        }
        rows.append([values.get(column, None) for column in PRODUCT_COLUMNS])
    return rows


def typed_sheet(name: str, columns: list[str], data: list[list[Any]], numeric: set[str], decimal: set[str]) -> dict[str, Any]:
    # The Excel source contains a blank column at AP. Feishu needs a unique
    # column key in typed payloads, so use a visible placeholder while keeping
    # the position and blank header.
    unique_columns = [column if column else f"空列{index + 1}" for index, column in enumerate(columns)]
    return {
        "name": name, "mode": "overwrite", "header": True, "allow_overwrite": True,
        "columns": unique_columns, "data": data,
        "dtypes": dtypes(columns, numeric, decimal), "formats": formats(columns, decimal),
    }


def upload(token: str, sheets: list[dict[str, Any]]) -> None:
    for sheet_name, clear_range in (("销量预估", "A1:CB1000"), ("产品登记", "A1:AI1000")):
        clear_command = [
            "lark-cli", "sheets", "+cells-clear", "--as", "bot",
            "--spreadsheet-token", token, "--sheet-name", sheet_name,
            "--range", clear_range, "--scope", "content", "--yes", "--format", "json",
        ]
        clear_result = subprocess.run(clear_command, capture_output=True, text=True)
        if clear_result.returncode:
            raise RuntimeError(clear_result.stderr[-2000:])
    command = ["lark-cli", "sheets", "+table-put", "--as", "bot", "--spreadsheet-token", token, "--sheets", "-", "--format", "json"]
    result = subprocess.run(command, input=json.dumps({"sheets": sheets}, ensure_ascii=False), text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr[-2000:])


def formula_cells_sales(row_count: int) -> list[dict[str, Any]]:
    last = row_count + 1
    formulas: dict[str, str] = {
        "G": '=IFERROR((I2/3*0.3+J2/7*0.3+K2/14*0.2+L2/30*0.2),0)',
        "H": "=SUMIFS('FBA+国内备货'!J:J,'FBA+国内备货'!G:G,C2)",
        "I": "=SUMIFS('FBA+国内备货'!K:K,'FBA+国内备货'!G:G,C2)",
        "J": "=SUMIFS('FBA+国内备货'!L:L,'FBA+国内备货'!G:G,C2)",
        "K": "=SUMIFS('FBA+国内备货'!M:M,'FBA+国内备货'!G:G,C2)",
        "L": "=SUMIFS('FBA+国内备货'!N:N,'FBA+国内备货'!G:G,C2)",
        "N": "=SUMIFS('FBA+国内备货'!P:P,'FBA+国内备货'!G:G,C2)",
        "O": "=SUMIFS('FBA+国内备货'!Q:Q,'FBA+国内备货'!G:G,C2)",
        "P": "=SUMIFS('FBA+国内备货'!R:R,'FBA+国内备货'!G:G,C2)",
        "Q": "=SUMIFS('FBA+国内备货'!S:S,'FBA+国内备货'!G:G,C2)",
        "R": "=SUMIFS('FBA+国内备货'!T:T,'FBA+国内备货'!G:G,C2)",
        "S": "=SUMIFS('FBA+国内备货'!Y:Y,'FBA+国内备货'!G:G,C2)",
        "T": "=SUMIFS('FBA+国内备货'!Z:Z,'FBA+国内备货'!G:G,C2)",
        "U": "=SUMIFS('FBA+国内备货'!AA:AA,'FBA+国内备货'!G:G,C2)",
        "V": "=SUMIFS('FBA+国内备货'!AB:AB,'FBA+国内备货'!G:G,C2)",
        "W": "=SUMIFS('FBA+国内备货'!AC:AC,'FBA+国内备货'!G:G,C2)",
        "X": "=SUMIFS('FBA+国内备货'!AE:AE,'FBA+国内备货'!G:G,C2)",
        "Y": "=SUM(S2:X2)",
        "Z": "=P2+R2+Y2+N2+O2+Q2",
        "AA": "=SUMIFS('FBA+国内备货'!AF:AF,'FBA+国内备货'!G:G,C2)+SUMIFS('FBA+国内备货'!AG:AG,'FBA+国内备货'!G:G,C2)+SUMIFS('FBA+国内备货'!AH:AH,'FBA+国内备货'!G:G,C2)",
        "AB": "=SUMIFS('FBA+国内备货'!AI:AI,'FBA+国内备货'!G:G,C2)",
        "AC": "=SUMIFS('FBA+国内备货'!AJ:AJ,'FBA+国内备货'!G:G,C2)",
        "AD": "=SUMIFS('FBA+国内备货'!AK:AK,'FBA+国内备货'!G:G,C2)+SUMIFS('FBA+国内备货'!AL:AL,'FBA+国内备货'!G:G,C2)",
        "AE": "=SUMIFS('FBA+国内备货'!AM:AM,'FBA+国内备货'!G:G,C2)",
        "AF": "=SUMIFS('FBA+国内备货'!U:U,'FBA+国内备货'!G:G,C2)",
        "AG": "=SUMIFS('FBA+国内备货'!V:V,'FBA+国内备货'!G:G,C2)",
        "AH": "=SUMIFS('FBA+国内备货'!W:W,'FBA+国内备货'!G:G,C2)",
        "AI": "=SUMIFS('FBA+国内备货'!X:X,'FBA+国内备货'!G:G,C2)",
        "AQ": "=IFERROR(Y2/G2,0)",
        "AR": "=IFERROR(Z2/G2,0)",
        "AT": '=IFERROR(DATEDIF(AU2,AV2,"d"),0)',
        "AW": '=IFERROR((AK2/31*(31-DAY(AU2)+1)+AL2+AM2+(AN2/30*DAY(AV2))),0)',
        "AX": "=AS2*AW2",
        "AY": "=AX2-Z2",
        "BA": '=IFERROR(DATEDIF(BB2,BC2,"d"),0)',
        "BD": '=IFERROR((AK2/31*(31-DAY(BB2)+1)+AL2+(AM2/31*DAY(BC2))),0)',
        "BE": "=AS2*BD2",
        "BF": "=BE2-Y2",
    }
    cells = []
    for column_number in range(7, 59):  # G:BF
        column = col_letter(column_number)
        cells.append({"formula": formulas[column]} if column in formulas else {})
    return [{"shortcut": "+cells-set", "input": {
        "sheet_name": "销量预估", "range": "G2:BF2", "cells": [cells],
        "copy_to_range": f"G2:BF{last}",
    }}]


def formula_cells_product(row_count: int) -> list[dict[str, Any]]:
    last = row_count + 1
    formulas = {
        "K": "=SUMIFS('销量预估'!G:G,'销量预估'!B:B,A2)",
        "L": "=SUMIFS('销量预估'!Z:Z,'销量预估'!B:B,A2)",
        "M": "=IFERROR(L2/K2,0)",
        "N": "=SUMIFS('销量预估'!AY:AY,'销量预估'!B:B,A2)",
        "O": "=SUMIFS('销量预估'!P:P,'销量预估'!B:B,A2)",
        "P": "=SUMIFS('销量预估'!R:R,'销量预估'!B:B,A2)",
        "Q": "=SUMIFS('销量预估'!Y:Y,'销量预估'!B:B,A2)",
        "R": "=SUMIFS('销量预估'!S:S,'销量预估'!B:B,A2)",
        "S": "=SUMIFS('销量预估'!T:T,'销量预估'!B:B,A2)+SUMIFS('销量预估'!U:U,'销量预估'!B:B,A2)+SUMIFS('销量预估'!V:V,'销量预估'!B:B,A2)",
        "T": "=SUMIFS('销量预估'!W:W,'销量预估'!B:B,A2)+SUMIFS('销量预估'!X:X,'销量预估'!B:B,A2)",
        "U": "=IFERROR(Q2/K2,0)",
        "V": "=SUMIFS('销量预估'!BF:BF,'销量预估'!B:B,A2)",
        "W": "=SUMIFS('销量预估'!AA:AA,'销量预估'!B:B,A2)",
        "X": "=SUMIFS('销量预估'!AB:AB,'销量预估'!B:B,A2)",
        "Y": "=SUMIFS('销量预估'!AC:AC,'销量预估'!B:B,A2)",
        "Z": "=SUMIFS('销量预估'!AD:AD,'销量预估'!B:B,A2)",
        "AA": "=SUMIFS('销量预估'!AE:AE,'销量预估'!B:B,A2)",
        "AC": '=IF(D2="","",D2*L2)',
        "AD": "=SUMIFS('销量预估'!AF:AF,'销量预估'!B:B,A2)",
        "AE": "=SUMIFS('销量预估'!AG:AG,'销量预估'!B:B,A2)",
        "AF": "=SUMIFS('销量预估'!AH:AH,'销量预估'!B:B,A2)",
        "AG": "=SUMIFS('销量预估'!AI:AI,'销量预估'!B:B,A2)",
    }
    cells = []
    for column_number in range(11, 34):  # K:AG
        column = col_letter(column_number)
        cells.append({"formula": formulas[column]} if column in formulas else {})
    return [{"shortcut": "+cells-set", "input": {
        "sheet_name": "产品登记", "range": "K2:AG2", "cells": [cells],
        "copy_to_range": f"K2:AG{last}",
    }}]


def apply_formulas(token: str, color_count: int, style_count: int) -> None:
    operations = formula_cells_sales(color_count) + formula_cells_product(style_count)
    command = ["lark-cli", "sheets", "+batch-update", "--as", "bot", "--spreadsheet-token", token, "--operations", "-", "--yes", "--format", "json"]
    result = subprocess.run(command, input=json.dumps(operations, ensure_ascii=False), text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr[-3000:])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tokens-file", required=True)
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    tokens = json.loads(Path(args.tokens_file).read_text())
    operators = set(args.only or tokens.keys())
    source_rows = fetch_rows(operators)
    history = query_history(operators)
    for operator, token in tokens.items():
        if operator not in operators:
            continue
        aggs = make_color_aggs(source_rows.get(operator, []), operator)
        hist = add_history(aggs, history)
        sales_data = [sales_row(item, hist) for item in aggs]
        style_data = product_rows(aggs)
        sales_sheet = typed_sheet("销量预估", SALES_COLUMNS, sales_data, SALES_NUMERIC, SALES_DECIMAL)
        product_sheet = typed_sheet("产品登记", PRODUCT_COLUMNS, style_data, PRODUCT_NUMERIC, PRODUCT_DECIMAL)
        print(f"{operator}: colors={len(aggs)} styles={len(style_data)}", flush=True)
        if args.dry_run:
            continue
        upload(token, [sales_sheet, product_sheet])
        apply_formulas(token, len(aggs), len(style_data))
        print(f"{operator}: completed", flush=True)
        time.sleep(0.35)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
