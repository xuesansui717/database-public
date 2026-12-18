#!/usr/bin/env python3
"""一次性把“排名表”的周列改成从新到旧（最新一周在 D 列）。

背景：历史回填按时间从早到晚追加列，表内是“最旧在左、最新在右”。
2026-11-03 用户要求改成“最近的周排在前面”，且不要保留整行为空的孤儿数据。
本脚本不重新抓取接口，只把现有数据重排后重建一张表：

1. 读取源表表头与全部数据行（词根 | 品类 | 搜索词 | 周列…）。
2. 周列按周号倒序（新→旧）；``--drop-empty-rows`` 时丢弃所有周都为空的
   孤儿行（没有任何排名的行没有保留价值，后续若再出现会作为新词重新追加）。
3. 新建 ``<目标表>-重建``，写入新表头与数据，校验行数并抽查首/中/末行。
4. 校验通过后：源表改名为 ``<源表>-正序-旧备份``，重建表改名为目标表。
   任何一步失败都不会动源表；已存在的备份表不会被覆盖。

用法：
    python3 scripts/reorder_aba_rank_sheets.py --dry-run
    python3 scripts/reorder_aba_rank_sheets.py --drop-empty-rows
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from migrate_aba_rank_sheets import (  # noqa: E402
    SHEET_CREATE_ROWS,
    MigrationError,
    _column_name,
    _grow_sheet,
    _iter_source_rows,
    _rank_value,
    _read_csv,
    _read_header,
    _scan_last_row,
    _sheet_meta,
    _workbook_sheets,
    _write_matrix,
)
from sync_feishu_aba_search_terms import (  # noqa: E402
    CELL_LIMIT,
    KEY_COLUMNS,
    RANK_SHEET,
    SPREADSHEET_TOKEN_ENV,
    WEEK_LABEL_RE,
    AbaSyncError,
    run_lark,
)

DEFAULT_BACKUP_SUFFIX = "-正序-旧备份"
REBUILD_SUFFIX = "-重建"


def _week_key(label: str) -> tuple[int, int]:
    match = WEEK_LABEL_RE.match(label.strip())
    if match is None:
        raise MigrationError(f"无法识别的周列标签: {label}")
    return int(match.group(1)), int(match.group(2))


def _layout(header: list[str]) -> tuple[list[str], list[tuple[int, int]], int]:
    """校验表头，返回 (周列标签, 周列排序键, 最后一条周列下标)。

    源表必须是“从早到晚”：本脚本只负责倒序重排，遇到其它顺序直接报错，
    避免在错位数据上再做一次猜测。
    """
    cleaned = [str(value).strip() for value in header]
    if cleaned[: len(KEY_COLUMNS)] != list(KEY_COLUMNS):
        raise MigrationError(
            f"表头异常（前 3 列应为 词根/品类/搜索词）: {cleaned[:5]}"
        )
    last = max(
        (index for index, value in enumerate(cleaned) if value),
        default=len(KEY_COLUMNS) - 1,
    )
    labels: list[str] = []
    keys: list[tuple[int, int]] = []
    previous: tuple[int, int] | None = None
    for index in range(len(KEY_COLUMNS), last + 1):
        label = cleaned[index]
        if not label:
            raise MigrationError(
                f"表头第 {_column_name(index + 1)} 列为空，周列必须连续"
            )
        key = _week_key(label)
        if previous is not None and key <= previous:
            raise MigrationError(
                f"周列顺序不是从早到晚（{label} 在 {previous} 之后），"
                "无法安全倒序重排"
            )
        previous = key
        labels.append(label)
        keys.append(key)
    if not labels:
        raise MigrationError("排名表没有周列")
    return labels, keys, last


def _reorder_rows(
    rows: list[list[Any]],
    week_count: int,
    order: list[int],
    *,
    drop_empty: bool,
) -> tuple[list[list[Any]], int]:
    """把每行第 3 列起的周值按 order 重排；可选丢弃整行为空的行。"""
    result: list[list[Any]] = []
    dropped = 0
    for row in rows:
        ranks = list(row[len(KEY_COLUMNS):])
        if len(ranks) < week_count:
            ranks.extend([""] * (week_count - len(ranks)))
        if drop_empty and not any(str(value).strip() for value in ranks):
            dropped += 1
            continue
        result.append([*row[: len(KEY_COLUMNS)], *(ranks[index] for index in order)])
    return result, dropped


def _read_source(
    token: str, sheet: str, *, identity: str
) -> tuple[list[str], list[list[Any]]]:
    """返回 (周列标签（旧→新）, 数据行（词根/品类/搜索词 + 周值）)。"""
    header_row, grid_rows, _grid_columns = _read_header(token, sheet, identity=identity)
    labels, _keys, last = _layout(header_row)
    last_data_row = _scan_last_row(token, sheet, grid_rows, identity=identity)
    rows: list[list[Any]] = []
    for _row_number, fields in _iter_source_rows(
        token,
        sheet,
        identity=identity,
        grid_rows=last_data_row,
        last_column_index=last,
    ):
        padded = list(fields) + [""] * max((last + 1) - len(fields), 0)
        if not padded[len(KEY_COLUMNS) - 1].strip():
            continue
        rows.append(
            [
                padded[0].strip(),
                padded[1].strip(),
                padded[2].strip(),
                *(_rank_value(padded[index]) for index in range(3, last + 1)),
            ]
        )
    return labels, rows


def reorder(
    *,
    spreadsheet_token: str,
    sheet: str = RANK_SHEET,
    identity: str = "user",
    dry_run: bool = False,
    drop_empty_rows: bool = False,
    backup_suffix: str = DEFAULT_BACKUP_SUFFIX,
) -> dict[str, Any]:
    workbook = _workbook_sheets(spreadsheet_token, identity=identity)
    if sheet not in workbook:
        raise MigrationError(f"工作簿中找不到子表: {sheet}")
    rebuild_sheet = f"{sheet}{REBUILD_SUFFIX}"
    backup_sheet = f"{sheet}{backup_suffix}"
    for title in (rebuild_sheet, backup_sheet):
        if title in workbook:
            raise MigrationError(
                f"子表 {title} 已存在；请先确认上一轮结果并手动改名/删除"
            )

    labels, rows = _read_source(spreadsheet_token, sheet, identity=identity)
    keys = [_week_key(label) for label in labels]
    order = sorted(range(len(labels)), key=lambda index: keys[index], reverse=True)
    new_labels = [labels[index] for index in order]
    new_rows, dropped = _reorder_rows(
        rows, len(labels), order, drop_empty=drop_empty_rows
    )
    width = len(KEY_COLUMNS) + len(new_labels)
    total_rows = len(new_rows)
    if (total_rows + 1) * width > CELL_LIMIT:
        raise MigrationError(
            f"重建后 {total_rows} 行 × {width} 列，"
            f"超过飞书单表 {CELL_LIMIT} 单元格上限"
        )
    summary: dict[str, Any] = {
        "sheet": sheet,
        "rows_read": len(rows),
        "rows_written": total_rows,
        "dropped_empty_rows": dropped,
        "columns": width,
        "weeks": {"newest": new_labels[0], "oldest": new_labels[-1]},
    }
    print(
        f"重排计划: {len(rows)} 行 -> {total_rows} 行 × {width} 列；"
        f"周列 {new_labels[-1]} … {new_labels[0]}（新→旧）"
        + (f"；丢弃整行为空 {dropped} 行" if drop_empty_rows else ""),
        flush=True,
    )
    if dry_run:
        summary["dry_run"] = True
        return summary

    new_header = [*KEY_COLUMNS, *new_labels]
    run_lark(
        [
            "sheets", "+sheet-create",
            "--spreadsheet-token", spreadsheet_token,
            "--title", rebuild_sheet,
            "--row-count", str(SHEET_CREATE_ROWS),
            # 只建实际需要的列数，避免空白列占用 500 万单元格预算
            "--col-count", str(width),
        ],
        identity=identity,
    )
    run_lark(
        [
            "sheets", "+dim-freeze",
            "--spreadsheet-token", spreadsheet_token,
            "--sheet-name", rebuild_sheet,
            "--dimension", "row",
            "--count", "1",
        ],
        identity=identity,
    )
    print(
        f"已创建子表 {rebuild_sheet}: {SHEET_CREATE_ROWS} 行 × {width} 列",
        flush=True,
    )
    _grow_sheet(
        spreadsheet_token,
        rebuild_sheet,
        need_rows=total_rows + 1,
        need_columns=width,
        identity=identity,
    )
    _write_matrix(
        spreadsheet_token,
        rebuild_sheet,
        1,
        [new_header],
        columns=width,
        identity=identity,
    )
    if new_rows:
        _write_matrix(
            spreadsheet_token,
            rebuild_sheet,
            2,
            new_rows,
            columns=width,
            identity=identity,
        )

    scan_rows = max(total_rows + 1, SHEET_CREATE_ROWS)
    written = (
        _scan_last_row(spreadsheet_token, rebuild_sheet, scan_rows, identity=identity)
        - 1
    )
    if written != total_rows:
        raise MigrationError(f"写入后数据行数 {written} != 预期 {total_rows}")

    last_column = _column_name(width)
    checks = sorted({2, 2 + total_rows // 2, total_rows + 1})
    for row_number in checks:
        if row_number < 2 or row_number > total_rows + 1:
            continue
        records = _read_csv(
            spreadsheet_token,
            rebuild_sheet,
            f"A{row_number}:{last_column}{row_number}",
            identity=identity,
        )
        if not records:
            raise MigrationError(f"抽查失败：{rebuild_sheet} 第 {row_number} 行为空")
        expected = [str(value) if value != "" else "" for value in new_rows[row_number - 2]]
        actual = [value.strip() for value in records[0][1]]
        actual = (actual + [""] * len(expected))[: len(expected)]
        if actual != expected:
            raise MigrationError(
                f"抽查不一致：第 {row_number} 行 {actual[:5]} != 预期 {expected[:5]}"
            )
    print(f"校验通过：{rebuild_sheet} 共 {written} 行数据", flush=True)

    run_lark(
        [
            "sheets", "+sheet-rename",
            "--spreadsheet-token", spreadsheet_token,
            "--sheet-name", sheet,
            "--title", backup_sheet,
        ],
        identity=identity,
    )
    run_lark(
        [
            "sheets", "+sheet-rename",
            "--spreadsheet-token", spreadsheet_token,
            "--sheet-name", rebuild_sheet,
            "--title", sheet,
        ],
        identity=identity,
    )
    print(f"{sheet} 已改为新→旧排序；原表保留为 {backup_sheet}", flush=True)

    summary["apply"] = True
    summary["backup_sheet"] = backup_sheet
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="把 ABA 排名表周列改为从新到旧")
    parser.add_argument(
        "--spreadsheet-token",
        default=os.getenv(SPREADSHEET_TOKEN_ENV),
    )
    parser.add_argument("--sheet", default=RANK_SHEET)
    parser.add_argument("--identity", default="user", choices=("user", "bot"))
    parser.add_argument("--backup-suffix", default=DEFAULT_BACKUP_SUFFIX)
    parser.add_argument(
        "--drop-empty-rows",
        action="store_true",
        help="丢弃所有周都为空的孤儿行（默认保留）",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.spreadsheet_token:
        print(f"缺少 --spreadsheet-token 或 {SPREADSHEET_TOKEN_ENV}", file=sys.stderr)
        return 2
    try:
        summary = reorder(
            spreadsheet_token=args.spreadsheet_token,
            sheet=args.sheet,
            identity=args.identity,
            dry_run=args.dry_run,
            drop_empty_rows=args.drop_empty_rows,
            backup_suffix=args.backup_suffix,
        )
    except (AbaSyncError, MigrationError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
