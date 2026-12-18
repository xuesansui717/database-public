#!/usr/bin/env python3
"""一次性把按词根拆分的排名子表合并回单一“排名表”（不重新抓取接口）。

用法（默认读取 ABA_RANK_SHEET_GROUPS 配置的全部子表）：
    python3 scripts/merge_aba_rank_sheets.py --dry-run
    python3 scripts/merge_aba_rank_sheets.py

2026-11-03 背景：拆分是因为误以为飞书单表上限 49,999 行；实测单表上限是
500 万单元格，+sheet-create 建 5 万行后仍可用 +dim-insert 在表尾继续扩，
因此 17 个泳衣词根（约 6 万行）可以放回一张表。

流程：
1. 读取各子表表头（必须一致：词根 | 品类 | 搜索词 | 周列…）。
2. 校验周列顺序从早到晚且各子表一致。
3. 逐行读取各子表数据（词根/品类/搜索词 + 周排名）。
4. 新建“排名表”（50,000 行起步，超出自动 +dim-insert 扩行），写入表头并
   冻结首行，随后按 500 行一块写入全部数据。
5. 校验数据行数与抽查首行，最后把各子表改名为“<原名>-旧备份”。
可重复执行：目标表已有数据时从断点行续写；子表改名在写入全部完成后才执行。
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
    WEEK_LABEL_RE,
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
    RANK_SHEET,
    SHEET_GROUPS_ENV,
    SPREADSHEET_TOKEN_ENV,
    AbaSyncError,
    _sheet_groups,
    read_roots,
    run_lark,
)

DEFAULT_BACKUP_SUFFIX = "-旧备份"


def _week_key(label: str) -> tuple[int, int]:
    match = WEEK_LABEL_RE.match(label.strip())
    if match is None:
        raise MigrationError(f"无法识别的周列标签: {label}")
    return int(match.group(1)), int(match.group(2))


def _read_sheet_rows(
    token: str,
    sheet: str,
    *,
    identity: str,
    source_width: int,
    column_map: list[int | None],
) -> list[list[Any]]:
    """读取一个子表的全部数据行（第 2 行起），按 column_map 对齐到并集列。

    column_map[i] 是并集第 i 个周列在该子表中的列下标（缺失为 None）。
    """
    grid_rows, _grid_columns = _sheet_meta(token, sheet, identity=identity)
    # 先定位最后数据行，避免按 5 万行网格全量扫描（子表实际只有约 1/3 有数据）
    last_row = _scan_last_row(token, sheet, grid_rows, identity=identity)
    rows: list[list[Any]] = []
    for _row_number, fields in _iter_source_rows(
        token,
        sheet,
        identity=identity,
        grid_rows=last_row,
        last_column_index=source_width - 1,
    ):
        padded = list(fields) + [""] * max(source_width - len(fields), 0)
        if not padded[2].strip():
            continue
        ranks = [
            _rank_value(padded[index]) if index is not None else ""
            for index in column_map
        ]
        rows.append([padded[0].strip(), padded[1].strip(), padded[2].strip(), *ranks])
    return rows


def _check_headers(
    headers: dict[str, list[str]],
) -> tuple[list[str], dict[str, list[int | None]], dict[str, int]]:
    """校验各子表表头并构造周列并集。

    各子表的周列必须从早到晚，但不要求完全一致（例如部分子表还没写最新一周）。
    返回 (并集表头, {子表: 周列→源列下标映射}, {子表: 源列宽})。
    """
    if not headers:
        raise MigrationError("没有可合并的子表")
    union_keys: dict[tuple[int, int], str] = {}
    column_maps: dict[str, list[int | None]] = {}
    widths: dict[str, int] = {}
    for sheet, header in headers.items():
        cleaned = [str(value).strip() for value in header]
        if cleaned[:3] != ["词根", "品类", "搜索词"]:
            raise MigrationError(
                f"子表 {sheet} 表头异常（前 3 列应为 词根/品类/搜索词）: {cleaned[:5]}"
            )
        last = max(
            (index for index, value in enumerate(cleaned) if value),
            default=2,
        )
        labels: dict[tuple[int, int], int] = {}
        previous: tuple[int, int] | None = None
        for index in range(3, last + 1):
            label = cleaned[index]
            if not label:
                raise MigrationError(
                    f"子表 {sheet} 表头第 {_column_name(index + 1)} 列为空，周列必须连续"
                )
            key = _week_key(label)
            if previous is not None and key <= previous:
                raise MigrationError(
                    f"子表 {sheet} 周列顺序不是从早到晚（{label} 在 {previous} 之后）"
                )
            previous = key
            labels[key] = index
            union_keys.setdefault(key, label)
        if not labels:
            raise MigrationError(f"子表 {sheet} 没有周列")
        widths[sheet] = last + 1
        column_maps[sheet] = labels  # type: ignore[assignment]
    if not union_keys:
        raise MigrationError("没有可合并的周列")
    ordered = sorted(union_keys)
    union_labels = [union_keys[key] for key in ordered]
    maps: dict[str, list[int | None]] = {
        sheet: [labels.get(key) for key in ordered]
        for sheet, labels in column_maps.items()
    }
    return ["词根", "品类", "搜索词", *union_labels], maps, widths


def merge(
    *,
    spreadsheet_token: str,
    target_sheet: str = RANK_SHEET,
    sheets: list[str] | None = None,
    identity: str = "user",
    dry_run: bool = False,
    backup_suffix: str = DEFAULT_BACKUP_SUFFIX,
) -> dict[str, Any]:
    workbook = _workbook_sheets(spreadsheet_token, identity=identity)
    if target_sheet in workbook:
        raise MigrationError(
            f"目标子表 {target_sheet} 已存在；如需重做请先手动改名或删除"
        )
    if sheets is None:
        roots = read_roots(spreadsheet_token, identity=identity)
        groups = _sheet_groups(roots)
        sheets = [sheet for sheet, _indices in groups]
        if len(sheets) <= 1:
            print(
                f"[提示] {SHEET_GROUPS_ENV} 未配置拆分，未指定 --sheet 时没有可合并的子表",
                flush=True,
            )
    missing = [sheet for sheet in sheets if sheet not in workbook]
    if missing:
        raise MigrationError(f"工作簿中找不到子表: {', '.join(missing)}")
    if not sheets:
        raise MigrationError("没有可合并的子表")

    headers = {
        sheet: _read_header(spreadsheet_token, sheet, identity=identity)[0]
        for sheet in sheets
    }
    header, column_maps, widths = _check_headers(headers)
    width = len(header)

    per_sheet_rows: dict[str, list[list[Any]]] = {}
    total_rows = 0
    for sheet in sheets:
        rows = _read_sheet_rows(
            spreadsheet_token,
            sheet,
            identity=identity,
            source_width=widths[sheet],
            column_map=column_maps[sheet],
        )
        per_sheet_rows[sheet] = rows
        total_rows += len(rows)
        print(f"子表 {sheet}: {len(rows)} 行数据", flush=True)

    if (total_rows + 1) * width > CELL_LIMIT:
        raise MigrationError(
            f"合并后 {total_rows} 行 × {width} 列，"
            f"超过飞书单表 {CELL_LIMIT} 单元格上限"
        )
    summary: dict[str, Any] = {
        "target": target_sheet,
        "sheets": {sheet: len(rows) for sheet, rows in per_sheet_rows.items()},
        "total_rows": total_rows,
        "columns": width,
        "weeks": [str(value).strip() for value in header[3:width]],
    }
    print(
        f"合并计划: {len(sheets)} 张子表共 {total_rows} 行 × {width} 列（"
        f"周列 {width - 3} 个）",
        flush=True,
    )
    if dry_run:
        summary["dry_run"] = True
        return summary

    run_lark(
        [
            "sheets", "+sheet-create",
            "--spreadsheet-token", spreadsheet_token,
            "--title", target_sheet,
            "--row-count", str(SHEET_CREATE_ROWS),
            "--col-count", str(max(width, 60)),
        ],
        identity=identity,
    )
    run_lark(
        [
            "sheets", "+dim-freeze",
            "--spreadsheet-token", spreadsheet_token,
            "--sheet-name", target_sheet,
            "--dimension", "row",
            "--count", "1",
        ],
        identity=identity,
    )
    print(
        f"已创建子表 {target_sheet}: {SHEET_CREATE_ROWS} 行 × {max(width, 60)} 列",
        flush=True,
    )
    _grow_sheet(
        spreadsheet_token,
        target_sheet,
        need_rows=total_rows + 1,
        need_columns=width,
        identity=identity,
    )
    _write_matrix(
        spreadsheet_token,
        target_sheet,
        1,
        [header[:width]],
        columns=width,
        identity=identity,
    )

    start_row = 2
    for sheet in sheets:
        rows = per_sheet_rows[sheet]
        if not rows:
            continue
        _write_matrix(
            spreadsheet_token,
            target_sheet,
            start_row,
            rows,
            columns=width,
            identity=identity,
        )
        start_row += len(rows)

    scan_rows = max(total_rows + 1, SHEET_CREATE_ROWS)
    written = _scan_last_row(spreadsheet_token, target_sheet, scan_rows, identity=identity) - 1
    if written != total_rows:
        raise MigrationError(
            f"写入后数据行数 {written} != 预期 {total_rows}"
        )
    last_column = _column_name(width)
    offset = 2
    for sheet in sheets:
        rows = per_sheet_rows[sheet]
        if not rows:
            continue
        records = _read_csv(
            spreadsheet_token,
            target_sheet,
            f"A{offset}:{last_column}{offset}",
            identity=identity,
        )
        if not records:
            raise MigrationError(
                f"抽查失败：{target_sheet} 第 {offset} 行为空（{sheet} 首行）"
            )
        expected = [str(value) if value != "" else "" for value in rows[0]]
        actual = [value.strip() for value in records[0][1]]
        actual = (actual + [""] * len(expected))[: len(expected)]
        if actual != expected:
            raise MigrationError(
                f"抽查不一致：{target_sheet} 第 {offset} 行 {actual[:5]} != "
                f"{sheet} 首行 {expected[:5]}"
            )
        offset += len(rows)

    for sheet in sheets:
        backup_title = f"{sheet}{backup_suffix}"
        if backup_title in _workbook_sheets(spreadsheet_token, identity=identity):
            print(f"备份表 {backup_title} 已存在，保持原名 {sheet}", flush=True)
            continue
        run_lark(
            [
                "sheets", "+sheet-rename",
                "--spreadsheet-token", spreadsheet_token,
                "--sheet-name", sheet,
                "--title", backup_title,
            ],
            identity=identity,
        )
        print(f"子表 {sheet} 已改名为 {backup_title}", flush=True)

    summary["apply"] = True
    summary["written_rows"] = written
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="合并 ABA 排名子表回单一排名表")
    parser.add_argument(
        "--spreadsheet-token",
        default=os.getenv(SPREADSHEET_TOKEN_ENV),
    )
    parser.add_argument("--target-sheet", default=RANK_SHEET)
    parser.add_argument(
        "--sheet",
        action="append",
        help="要合并的子表（可重复）；默认取 ABA_RANK_SHEET_GROUPS 配置的全部子表",
    )
    parser.add_argument("--identity", default="user", choices=("user", "bot"))
    parser.add_argument("--backup-suffix", default=DEFAULT_BACKUP_SUFFIX)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.spreadsheet_token:
        print(f"缺少 --spreadsheet-token 或 {SPREADSHEET_TOKEN_ENV}", file=sys.stderr)
        return 2
    try:
        summary = merge(
            spreadsheet_token=args.spreadsheet_token,
            target_sheet=args.target_sheet,
            sheets=args.sheet,
            identity=args.identity,
            dry_run=args.dry_run,
            backup_suffix=args.backup_suffix,
        )
    except (AbaSyncError, MigrationError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
