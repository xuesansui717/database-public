#!/usr/bin/env python3
"""用飞书导出的最新工作簿刷新 `aba搜索词.xlsx`。

`搜索词` 和 `泳衣` 子表直接用导出结果覆盖；`连衣裙` 子表以现有 Excel
历史为底表，把导出里新出现的周列插到最前面（新→旧），并补上新增搜索词。
这样在线子表只保留最近几周，Excel 仍能持续累积完整历史。

用法：
    python3 scripts/update_aba_excel_workbook.py \
        --previous tmp/aba搜索词.xlsx \
        --exported tmp/aba-workbook.xlsx \
        --output tmp/aba搜索词-new.xlsx
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))

from merge_aba_week_sheets import _normalize_workbook  # noqa: E402
from sync_feishu_aba_search_terms import KEY_COLUMNS, _week_key  # noqa: E402

DRESS_SHEET = "连衣裙"
SUMMARY_SHEET = "搜索词"
REQUIRED_SHEETS = (SUMMARY_SHEET, "泳衣", DRESS_SHEET)


class UpdateError(RuntimeError):
    pass


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _trim_row(row: tuple) -> list:
    values = list(row)
    while values and (values[-1] is None or str(values[-1]).strip() == ""):
        values.pop()
    return values


def _copy_sheet(target, source) -> int:
    rows = 0
    for row in source.iter_rows(values_only=True):
        values = _trim_row(row)
        if not values:
            continue
        target.append(values)
        rows += 1
    return rows


def _header(sheet) -> list[str]:
    row = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
    return [_cell_text(value) for value in row]


def _week_columns(header: list[str], *, sheet_name: str) -> dict[tuple[int, int, int], int]:
    if header[: len(KEY_COLUMNS)] != list(KEY_COLUMNS):
        raise UpdateError(
            f"子表 {sheet_name} 表头异常（前 3 列应为 {'/'.join(KEY_COLUMNS)}）"
            f": {header[:5]}"
        )
    columns: dict[tuple[int, int, int], int] = {}
    for index in range(len(KEY_COLUMNS), len(header)):
        label = header[index]
        if not label:
            continue
        key = _week_key(label)
        if key is None:
            raise UpdateError(f"子表 {sheet_name} 无法识别的周列标签: {label!r}")
        if key in columns:
            raise UpdateError(f"子表 {sheet_name} 周列重复: {label}")
        columns[key] = index
    if not columns:
        raise UpdateError(f"子表 {sheet_name} 没有周列")
    return columns


def _read_exported_dress(sheet) -> tuple[list[str], dict[tuple[int, int, int], int], dict[str, dict]]:
    header = _header(sheet)
    columns = _week_columns(header, sheet_name=DRESS_SHEET)
    terms: dict[str, dict] = {}
    for row in sheet.iter_rows(min_row=2, values_only=True):
        if not row:
            continue
        term = _cell_text(row[2] if len(row) > 2 else "")
        if not term:
            continue
        values: dict[tuple[int, int, int], Any] = {}
        for key, index in columns.items():
            if index >= len(row):
                continue
            value = row[index]
            if value is None or _cell_text(value) == "":
                continue
            values[key] = value
        terms[term] = {
            "root": _cell_text(row[0] if len(row) > 0 else ""),
            "category": _cell_text(row[1] if len(row) > 1 else ""),
            "values": values,
        }
    return header, columns, terms


def _merge_dress_sheet(target, previous, exported) -> dict[str, Any]:
    prev_header = _header(previous)
    prev_columns = _week_columns(prev_header, sheet_name=f"{DRESS_SHEET}（现有 Excel）")
    exp_header, exp_columns, exp_terms = _read_exported_dress(exported)

    all_keys = sorted(set(prev_columns) | set(exp_columns), reverse=True)
    labels: dict[tuple[int, int, int], str] = {}
    for key in all_keys:
        if key in exp_columns:
            labels[key] = exp_header[exp_columns[key]]
        else:
            labels[key] = prev_header[prev_columns[key]]
    new_keys = [key for key in all_keys if key not in prev_columns]

    header = [*KEY_COLUMNS, *(labels[key] for key in all_keys)]
    target.append(header)

    written: set[str] = set()
    duplicate_rows = 0
    rows = 0
    for row in previous.iter_rows(min_row=2, values_only=True):
        if not row:
            continue
        term = _cell_text(row[2] if len(row) > 2 else "")
        if not term:
            continue
        if term in written:
            duplicate_rows += 1
            continue
        written.add(term)
        rows += 1
        exported_term = exp_terms.get(term)
        values: list[Any] = []
        for key in all_keys:
            index = prev_columns.get(key)
            value = row[index] if index is not None and index < len(row) else None
            if (value is None or _cell_text(value) == "") and exported_term is not None:
                value = exported_term["values"].get(key)
            values.append(value)
        root = _cell_text(row[0] if len(row) > 0 else "")
        category = _cell_text(row[1] if len(row) > 1 else "")
        if exported_term is not None:
            root = exported_term["root"] or root
            category = exported_term["category"] or category
        target.append([root, category, term, *values])

    new_terms = 0
    for term, entry in exp_terms.items():
        if term in written:
            continue
        written.add(term)
        new_terms += 1
        rows += 1
        values = [entry["values"].get(key) for key in all_keys]
        target.append([entry["root"], entry["category"], term, *values])

    return {
        "rows": rows,
        "weeks": len(all_keys),
        "weeks_added": len(new_keys),
        "new_terms": new_terms,
        "duplicate_rows": duplicate_rows,
        "added_week_labels": [labels[key] for key in new_keys],
    }


def update_workbook(
    previous_path: Path,
    exported_path: Path,
    output_path: Path,
) -> dict[str, Any]:
    if not previous_path.is_file():
        raise UpdateError(f"现有 Excel 不存在: {previous_path}")
    if not exported_path.is_file():
        raise UpdateError(f"导出的工作簿不存在: {exported_path}")
    previous_file, previous_temp = _normalize_workbook(previous_path)
    exported_file, exported_temp = _normalize_workbook(exported_path)
    previous = load_workbook(previous_file, read_only=True, data_only=True)
    exported = load_workbook(exported_file, read_only=True, data_only=True)
    try:
        missing = [name for name in REQUIRED_SHEETS if name not in exported.sheetnames]
        if missing:
            raise UpdateError(f"导出的工作簿缺少子表: {missing}")
        if DRESS_SHEET not in previous.sheetnames:
            raise UpdateError(f"现有 Excel 缺少子表 {DRESS_SHEET}")

        output = Workbook(write_only=True)
        sheet_rows: dict[str, int] = {}
        dress_summary: dict[str, Any] = {}
        for name in exported.sheetnames:
            target = output.create_sheet(title=name)
            if name == DRESS_SHEET:
                dress_summary = _merge_dress_sheet(
                    target, previous[DRESS_SHEET], exported[DRESS_SHEET]
                )
                sheet_rows[name] = dress_summary["rows"]
            else:
                sheet_rows[name] = _copy_sheet(target, exported[name])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output.save(output_path)
    finally:
        previous.close()
        exported.close()
        if previous_temp:
            previous_file.unlink(missing_ok=True)
        if exported_temp:
            exported_file.unlink(missing_ok=True)

    return {
        "output": str(output_path),
        "size_bytes": output_path.stat().st_size,
        "sheets": sheet_rows,
        "dress": dress_summary,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="用最新导出刷新 aba搜索词 Excel")
    parser.add_argument("--previous", required=True, help="现有 aba搜索词.xlsx")
    parser.add_argument("--exported", required=True, help="飞书导出的最新工作簿 xlsx")
    parser.add_argument("--output", required=True, help="输出的新 Excel")
    args = parser.parse_args()
    summary = update_workbook(
        Path(args.previous), Path(args.exported), Path(args.output)
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
