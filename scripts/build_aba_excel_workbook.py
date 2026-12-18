#!/usr/bin/env python3
"""把 aba搜索词 工作簿组装成一个 Excel 文件（保持原子表结构）。

第一个子表是填写用的 `搜索词`（词根/品类），后面的子表是各品类排名。
与在线工作簿的区别：`连衣裙` 子表用完整年度合并表替换（在线子表受
500 万单元格限制，只保留最近几周）。

用法：
    python3 scripts/build_aba_excel_workbook.py \
        --exported tmp/aba-workbook.xlsx \
        --dress-yearly tmp/连衣裙-总表.xlsx \
        --output tmp/aba搜索词.xlsx
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))

from merge_aba_week_sheets import _normalize_workbook  # noqa: E402

DRESS_SHEET = "连衣裙"
SUMMARY_SHEET = "搜索词"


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


def build_workbook(
    exported_path: Path,
    dress_path: Path,
    output_path: Path,
) -> dict:
    export_file, export_temp = _normalize_workbook(exported_path)
    dress_file, dress_temp = _normalize_workbook(dress_path)
    exported = load_workbook(export_file, read_only=True, data_only=True)
    dress = load_workbook(dress_file, read_only=True, data_only=True)
    try:
        output = Workbook(write_only=True)
        sheet_rows: dict[str, int] = {}
        for name in exported.sheetnames:
            source = exported[name]
            if name == DRESS_SHEET and DRESS_SHEET in dress.sheetnames:
                source = dress[DRESS_SHEET]
            target = output.create_sheet(title=name)
            sheet_rows[name] = _copy_sheet(target, source)
        missing = [
            name
            for name in exported.sheetnames
            if sheet_rows.get(name) == 0
        ]
        if missing:
            raise RuntimeError(f"以下子表没有数据: {missing}")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output.save(output_path)
    finally:
        exported.close()
        dress.close()
        if export_temp:
            export_file.unlink(missing_ok=True)
        if dress_temp:
            dress_file.unlink(missing_ok=True)

    return {
        "output": str(output_path),
        "size_bytes": output_path.stat().st_size,
        "sheets": sheet_rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="组装 aba搜索词 Excel 工作簿")
    parser.add_argument("--exported", required=True, help="飞书导出的工作簿 xlsx")
    parser.add_argument(
        "--dress-yearly", required=True, help="连衣裙完整年度合并表 xlsx"
    )
    parser.add_argument("--output", required=True, help="输出的 Excel 文件")
    args = parser.parse_args()
    summary = build_workbook(
        Path(args.exported), Path(args.dress_yearly), Path(args.output)
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
