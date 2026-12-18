#!/usr/bin/env python3
"""Export the current Chinese business inventory table as an Excel sheet snapshot."""

from __future__ import annotations

import argparse
from datetime import date, datetime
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


def export_snapshot(output: Path, part: int | None = None, parts: int = 1) -> tuple[int, str | None, int]:
    output.parent.mkdir(parents=True, exist_ok=True)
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

    quoted_columns = ", ".join('"' + column + '"' for column in COLUMNS)
    count_query = f"SELECT count(*) FROM {BUSINESS_TABLE}"
    query = (
        f'SELECT {quoted_columns} FROM {BUSINESS_TABLE} '
        'ORDER BY "店铺", "SKU", "子ASIN"'
    )
    row_count = 0
    total_count = 0
    published_at = None
    with database_connection(profile="metabase") as connection:
        total_count = int(connection.execute(count_query).fetchone()[0])
        start_row = 0
        end_row = total_count
        if part is not None:
            if parts < 2 or part < 1 or part > parts:
                raise ValueError("part must be between 1 and parts, with parts >= 2")
            start_row = (total_count * (part - 1)) // parts
            end_row = (total_count * part) // parts
        with connection.cursor(name="business_inventory_export") as cursor:
            cursor.execute(query)
            seen = 0
            while rows := cursor.fetchmany(2000):
                for row in rows:
                    if seen < start_row:
                        seen += 1
                        continue
                    if seen >= end_row:
                        break
                    seen += 1
                    values = [excel_value(value) for value in row]
                    sheet.append(values)
                    row_count += 1
                    if len(values) >= len(COLUMNS) and values[-1] is not None:
                        published_at = str(values[-1])
                if seen >= end_row:
                    break

    workbook.save(output)
    return row_count, published_at, total_count


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--part", type=int)
    parser.add_argument("--parts", type=int, default=1)
    args = parser.parse_args()
    rows, published_at, total = export_snapshot(args.output, args.part, args.parts)
    print(f"rows={rows}")
    print(f"total_rows={total}")
    print(f"published_at={published_at}")
    print(f"output={args.output}")


if __name__ == "__main__":
    main()
