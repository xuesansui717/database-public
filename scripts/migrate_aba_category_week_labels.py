#!/usr/bin/env python3
"""一次性迁移：排名表改为按品类子表，周列名改为周结束日期。

2026-11-04 的两个需求：
1. 每个品类一张子表，子表名即品类名（当前数据全部是泳衣 → 排名表改名“泳衣”）；
2. 周列名从“2026年第N周”改为该周结束日（周六），如“2026年6月20日”。

迁移是幂等的：子表已改名则跳过；表头已是日期格式则不改写。支持 --dry-run。

用法：
  python3 scripts/migrate_aba_category_week_labels.py --dry-run
  python3 scripts/migrate_aba_category_week_labels.py
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sync_feishu_aba_search_terms as aba  # noqa: E402

TOKEN_ENV = "FEISHU_ABA_SEARCH_TERMS_TOKEN"
SOURCE_SHEET = "排名表"
KEY_COLUMN_COUNT = len(aba.KEY_COLUMNS)


class MigrationError(RuntimeError):
    pass


def build_week_labels(headers: list[str]) -> dict[int, str]:
    """把周列表头换算成周结束日标签，返回 {列下标: 新标签}。

    无法解析的列（如历史上被数字格式损坏的 D1=7/25/2026）按相邻周列
    前后相差 7 天推断；推断结果必须构成连续 7 天的递减序列，否则报错。
    """
    last = max(
        (index for index, value in enumerate(headers) if str(value).strip()),
        default=KEY_COLUMN_COUNT - 1,
    )
    if last < KEY_COLUMN_COUNT:
        return {}
    known: dict[int, date] = {}
    for index in range(KEY_COLUMN_COUNT, last + 1):
        key = aba._week_key(headers[index])
        if key:
            known[index] = date(*key)
    if not known:
        raise MigrationError("表头里没有可解析的周列名，无法推断日期")
    origin = dict(known)
    for index in range(KEY_COLUMN_COUNT, last + 1):
        if index in known:
            continue
        nearest = min(origin, key=lambda item: (abs(item - index), item))
        known[index] = origin[nearest] + timedelta(days=(nearest - index) * 7)
    for index in range(KEY_COLUMN_COUNT + 1, last + 1):
        if (known[index - 1] - known[index]).days != 7:
            raise MigrationError(
                "周列不是连续的 7 天序列: "
                f"{headers[index - 1]!r} -> {headers[index]!r}，已中止"
            )
    return {
        index: f"{known[index].year}年{known[index].month}月{known[index].day}日"
        for index in range(KEY_COLUMN_COUNT, last + 1)
    }


def _sheet_names(token: str, *, identity: str) -> list[str]:
    result = aba.run_lark(
        ["sheets", "+workbook-info", "--spreadsheet-token", token],
        identity=identity,
    )
    return [
        str(sheet.get("sheet_name"))
        for sheet in (result.get("data") or {}).get("sheets") or []
    ]


def _single_category(token: str, sheet: str, *, identity: str) -> str:
    grid_rows, _grid_columns = aba._sheet_meta(token, sheet, identity=identity)
    values = aba._read_column(
        token, 1, grid_rows, identity=identity, sheet=sheet
    )
    categories = sorted(
        {
            str(value).strip()
            for row_number, value in values.items()
            if row_number > 1 and str(value).strip()
        }
    )
    if len(categories) != 1:
        raise SystemExit(
            f"{sheet} 的品类列不是单一品类（{categories}），"
            "请先用旧逻辑拆分后再迁移"
        )
    return categories[0]


def migrate(
    spreadsheet_token: str,
    *,
    identity: str = "bot",
    dry_run: bool = False,
) -> dict[str, Any]:
    names = _sheet_names(spreadsheet_token, identity=identity)
    if SOURCE_SHEET in names:
        source = SOURCE_SHEET
        target = _single_category(spreadsheet_token, source, identity=identity)
    else:
        candidates = [name for name in names if name != aba.ROOT_SHEET]
        if len(candidates) != 1:
            raise SystemExit(
                f"没有找到 {SOURCE_SHEET}，且非搜索词子表不唯一: {candidates}"
            )
        source = target = candidates[0]
    summary: dict[str, Any] = {"source": source, "target": target}

    if source != target:
        if target in names:
            raise SystemExit(f"子表“{target}”已存在，无法从“{source}”改名")
        summary["renamed"] = True
        print(f"{source} -> {target}")
        if not dry_run:
            aba.run_lark(
                [
                    "sheets", "+sheet-rename",
                    "--spreadsheet-token", spreadsheet_token,
                    "--sheet-name", source,
                    "--title", target,
                ],
                identity=identity,
            )

    read_sheet = source if dry_run and source != target else target
    header_rows = aba._read_csv(
        spreadsheet_token,
        read_sheet,
        f"A1:{aba._column_name(aba.MAX_COLUMNS)}1",
        identity=identity,
    )
    headers = header_rows[0][1] if header_rows else []
    labels = build_week_labels(headers)
    if not labels:
        raise SystemExit(f"{target} 没有可迁移的周列")
    first_index = min(labels)
    last_index = max(labels)
    changed = any(
        index >= len(headers) or str(headers[index]).strip() != labels[index]
        for index in labels
    )
    summary["columns"] = len(labels)
    summary["first"] = labels[first_index]
    summary["last"] = labels[last_index]
    summary["changed"] = changed
    print(
        f"周列 {len(labels)} 个: {headers[first_index]!r}..{headers[last_index]!r} -> "
        f"{summary['first']!r}..{summary['last']!r}"
    )
    if dry_run or not changed:
        return summary

    payload = [[{"value": labels[index]} for index in range(first_index, last_index + 1)]]
    aba.run_lark(
        [
            "sheets", "+cells-set",
            "--spreadsheet-token", spreadsheet_token,
            "--sheet-name", target,
            "--range", f"D1:{aba._column_name(last_index + 1)}1",
            "--cells", "-",
        ],
        payload,
        identity=identity,
    )

    verify_rows = aba._read_csv(
        spreadsheet_token,
        target,
        f"A1:{aba._column_name(last_index + 1)}1",
        identity=identity,
    )
    verify_headers = verify_rows[0][1] if verify_rows else []
    mismatched = [
        index
        for index, label in labels.items()
        if index >= len(verify_headers) or verify_headers[index] != label
    ]
    if mismatched:
        raise SystemExit(f"回读校验失败，列下标: {mismatched}")
    summary["verified"] = True
    print("回读校验通过")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="迁移 ABA 品类子表与周列日期表头")
    parser.add_argument(
        "--spreadsheet-token", default=os.getenv(TOKEN_ENV)
    )
    parser.add_argument("--identity", default="bot", choices=("bot", "user"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.spreadsheet_token:
        print(f"缺少 --spreadsheet-token 或 {TOKEN_ENV}", file=sys.stderr)
        return 2
    summary = migrate(
        args.spreadsheet_token,
        identity=args.identity,
        dry_run=args.dry_run,
    )
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
