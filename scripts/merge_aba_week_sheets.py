#!/usr/bin/env python3
"""把按周范围拆分的 ABA 排名子表合并成一张宽表（本地处理导出的 xlsx）。

背景：连衣裙 44 周的数据超过飞书单表 500 万单元格上限，历史数据按季度
写在 `连衣裙-历史1/2/3`，主表 `连衣裙` 保留最近的 W41-W44。本脚本读取
飞书导出的整个工作簿 xlsx，把各子表按“搜索词”对齐合并，周列统一为
“新→旧”，输出一个可直接查看的单表 xlsx。

用法：
    python3 scripts/merge_aba_week_sheets.py \
        --input tmp/aba.xlsx --output tmp/连衣裙-总表.xlsx

默认只合并名称以“连衣裙”开头、前 3 列为 词根/品类/搜索词 的子表；
可用 --sheet 指定多个子表名。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_feishu_aba_search_terms import KEY_COLUMNS, _week_key  # noqa: E402

DEFAULT_SHEET_PREFIX = "连衣裙"
DEFAULT_OUTPUT_SHEET = "连衣裙"
CELL_LIMIT = 5_000_000


class MergeError(RuntimeError):
    pass


def _column_index(letters: bytes) -> int:
    value = 0
    for char in letters.upper():
        value = value * 26 + (char - ord("A") + 1)
    return value


def _column_letters(index: int) -> str:
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def _patch_dimension(data: bytes) -> bytes:
    """飞书导出的 xlsx 把 dimension 写成 A1，openpyxl 会据此只读第一列。

    这里按实际行/列重写 dimension；无数据时保持 A1。
    """
    match = re.search(rb'<dimension ref="([^"]*)"', data)
    if match is None or match.group(1) not in (b"A1", b"A1:A1"):
        return data
    row_numbers = re.findall(rb'<row[^>]*\br="(\d+)"', data)
    max_row = max((int(value) for value in row_numbers), default=1)
    max_column = 1
    for cell in re.finditer(rb'<c[^>]*\br="([A-Z]+)\d+"', data):
        column = _column_index(cell.group(1))
        if column > max_column:
            max_column = column
    dimension = f"A1:{_column_letters(max_column)}{max_row}".encode()
    return (
        data[: match.start()]
        + b'<dimension ref="'
        + dimension
        + b'"'
        + data[match.end():]
    )


def _normalize_workbook(path: Path) -> tuple[Path, bool]:
    """返回可被 openpyxl 正确读取的 xlsx；必要时生成修补后的临时文件。"""
    with zipfile.ZipFile(path) as source:
        if not any(
            info.filename.startswith("xl/worksheets/")
            and info.filename.endswith(".xml")
            for info in source.infolist()
        ):
            return path, False
        temp = tempfile.NamedTemporaryFile(
            suffix=".xlsx", prefix="aba-merge-", delete=False
        )
        temp.close()
        patched = False
        try:
            with zipfile.ZipFile(temp.name, "w", zipfile.ZIP_DEFLATED) as target:
                for info in source.infolist():
                    data = source.read(info.filename)
                    if (
                        info.filename.startswith("xl/worksheets/")
                        and info.filename.endswith(".xml")
                    ):
                        updated = _patch_dimension(data)
                        patched = patched or updated != data
                        data = updated
                    target.writestr(info, data)
        except BaseException:
            Path(temp.name).unlink(missing_ok=True)
            raise
    if not patched:
        Path(temp.name).unlink(missing_ok=True)
        return path, False
    return Path(temp.name), True


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _sheet_sources(
    workbook,
    *,
    sheets: list[str] | None,
    prefix: str,
) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    for name in workbook.sheetnames:
        if sheets:
            if name not in sheets:
                continue
        elif not name.startswith(prefix) or "旧备份" in name or name.endswith("总表"):
            continue
        sheet = workbook[name]
        first_row = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
        header = [_cell_text(value) for value in first_row]
        while header and not header[-1]:
            header.pop()
        if header[:3] != list(KEY_COLUMNS):
            raise MergeError(
                f"子表 {name} 表头异常（前 3 列应为 {'/'.join(KEY_COLUMNS)}）: {header[:5]}"
            )
        week_columns: dict[tuple[int, int, int], int] = {}
        for index in range(3, len(header)):
            key = _week_key(header[index])
            if key is None:
                raise MergeError(f"子表 {name} 无法识别的周列标签: {header[index]!r}")
            if key in week_columns:
                raise MergeError(f"子表 {name} 周列重复: {header[index]}")
            week_columns[key] = index
        if not week_columns:
            raise MergeError(f"子表 {name} 没有周列")
        sources.append(
            {
                "name": name,
                "header": header,
                "week_columns": week_columns,
                "max_key": max(week_columns),
            }
        )
    if not sources:
        raise MergeError("没有找到可合并的子表")
    # 最新的周范围先处理：同一搜索词在多个子表出现时，词根/品类取最新的归属。
    sources.sort(key=lambda item: item["max_key"], reverse=True)
    return sources


def merge_workbook(
    input_path: Path,
    output_path: Path,
    *,
    sheets: list[str] | None = None,
    prefix: str = DEFAULT_SHEET_PREFIX,
    output_sheet: str = DEFAULT_OUTPUT_SHEET,
) -> dict[str, Any]:
    working_path, temporary = _normalize_workbook(input_path)
    workbook = load_workbook(working_path, read_only=True, data_only=True)
    try:
        sources = _sheet_sources(workbook, sheets=sheets, prefix=prefix)
    except BaseException:
        workbook.close()
        if temporary:
            working_path.unlink(missing_ok=True)
        raise

    week_labels: dict[tuple[int, int, int], str] = {}
    for source in sources:
        for key, index in source["week_columns"].items():
            label = source["header"][index]
            # 同一周在不同子表出现时优先保留日期格式的标签。
            if key not in week_labels or "日" in label:
                week_labels[key] = label
    ordered_keys = sorted(week_labels, reverse=True)

    merged: dict[str, dict[str, Any]] = {}
    source_rows: dict[str, int] = {}
    duplicate_weeks = 0
    for source in sources:
        name = source["name"]
        sheet = workbook[name]
        week_columns = source["week_columns"]
        count = 0
        for row in sheet.iter_rows(min_row=2, values_only=True):
            if not row:
                continue
            term = _cell_text(row[2] if len(row) > 2 else "")
            if not term:
                continue
            count += 1
            entry = merged.get(term)
            if entry is None:
                entry = {"root": "", "category": "", "values": {}}
                merged[term] = entry
            if not entry["root"]:
                entry["root"] = _cell_text(row[0] if len(row) > 0 else "")
            if not entry["category"]:
                entry["category"] = _cell_text(row[1] if len(row) > 1 else "")
            values = entry["values"]
            for key, index in week_columns.items():
                if index >= len(row):
                    continue
                value = row[index]
                if value is None or _cell_text(value) == "":
                    continue
                if key in values and _cell_text(values[key]) != _cell_text(value):
                    duplicate_weeks += 1
                    continue
                values[key] = value
        source_rows[name] = count

    header = [*KEY_COLUMNS, *(week_labels[key] for key in ordered_keys)]
    width = len(header)
    total_rows = len(merged)
    cells = (total_rows + 1) * width

    output = Workbook(write_only=True)
    target = output.create_sheet(title=output_sheet)
    target.append(header)
    for term in sorted(merged, key=lambda text: (merged[text]["root"], text)):
        entry = merged[term]
        target.append(
            [
                entry["root"],
                entry["category"],
                term,
                *(entry["values"].get(key, "") for key in ordered_keys),
            ]
        )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output.save(output_path)
    workbook.close()
    if temporary:
        working_path.unlink(missing_ok=True)

    return {
        "input": str(input_path),
        "output": str(output_path),
        "sources": source_rows,
        "weeks": len(ordered_keys),
        "rows": total_rows,
        "columns": width,
        "cells": cells,
        "fits_feishu_sheet": cells <= CELL_LIMIT,
        "duplicate_week_values": duplicate_weeks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="合并按周拆分的 ABA 排名子表")
    parser.add_argument("--input", required=True, help="飞书导出的工作簿 xlsx")
    parser.add_argument("--output", required=True, help="输出的单表 xlsx")
    parser.add_argument(
        "--sheet",
        action="append",
        help="指定要合并的子表名（可重复）；默认取名称以 --prefix 开头的子表",
    )
    parser.add_argument("--prefix", default=DEFAULT_SHEET_PREFIX)
    parser.add_argument("--output-sheet", default=DEFAULT_OUTPUT_SHEET)
    args = parser.parse_args()
    try:
        summary = merge_workbook(
            Path(args.input),
            Path(args.output),
            sheets=args.sheet,
            prefix=args.prefix,
            output_sheet=args.output_sheet,
        )
    except MergeError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
