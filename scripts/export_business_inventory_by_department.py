#!/usr/bin/env python3
"""Export the current business inventory table into one workbook per department."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from check_connection import database_connection
from publish_business_data import BUSINESS_TABLE, COLUMNS


def excel_value(value):
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.replace(tzinfo=None)
    return value


def make_workbook() -> tuple[Workbook, object]:
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("商品销售库存总览")
    sheet.freeze_panes = "A2"
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)
    header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    header = []
    for column in COLUMNS:
        cell = WriteOnlyCell(sheet, value=column)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_alignment
        header.append(cell)
    sheet.append(header)
    return workbook, sheet


def export_by_department(
    output_dir: Path,
    mapping_path: Path,
    store_overrides_path: Path | None = None,
) -> dict[str, int]:
    mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
    store_overrides = (
        json.loads(store_overrides_path.read_text(encoding="utf-8"))
        if store_overrides_path
        else {}
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    department_names = sorted(
        set(mapping.values()) | set(store_overrides.values()) | {"已离职", "未分配部门"}
    )
    workbooks = {name: make_workbook() for name in department_names}
    counts = {name: 0 for name in department_names}
    quoted_columns = ", ".join('"' + column + '"' for column in COLUMNS)
    query = (
        f'SELECT {quoted_columns} FROM {BUSINESS_TABLE} '
        'ORDER BY "店铺", "SKU", "子ASIN"'
    )
    store_index = COLUMNS.index("店铺")
    operator_index = COLUMNS.index("运营（创建人）")
    with database_connection(profile="metabase") as connection:
        with connection.cursor(name="business_inventory_department_export") as cursor:
            cursor.execute(query)
            while rows := cursor.fetchmany(2000):
                for row in rows:
                    operator_value = row[operator_index]
                    names = [part.strip() for part in str(operator_value or "").split("、") if part.strip()]
                    if not names:
                        departments = {"未分配部门"}
                    else:
                        departments = {mapping.get(name, "已离职") for name in names}
                    store_override = store_overrides.get(str(row[store_index] or ""))
                    if store_override:
                        departments = {store_override}
                    values = [excel_value(value) for value in row]
                    for department in departments:
                        workbooks[department][1].append(values)
                        counts[department] += 1

    for department, (workbook, _) in workbooks.items():
        workbook.save(output_dir / f"{department}-商品销售库存总览表.xlsx")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--mapping-json", required=True, type=Path)
    parser.add_argument("--store-overrides-json", type=Path)
    args = parser.parse_args()
    counts = export_by_department(
        args.output_dir,
        args.mapping_json,
        args.store_overrides_json,
    )
    for department, count in counts.items():
        print(f"{department}\t{count}")


if __name__ == "__main__":
    main()
