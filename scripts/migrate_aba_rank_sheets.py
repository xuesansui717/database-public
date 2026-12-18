#!/usr/bin/env python3
"""一次性把旧“排名表”按词根拆到多个子表，历史周列原样迁移（不重新抓取）。

用法：
    ABA_RANK_SHEET_GROUPS='{"排名表-swim": ["swim"], ...}' \
    python3 scripts/migrate_aba_rank_sheets.py \
        --spreadsheet-token <aba搜索词 token> \
        --exclude-week 2026年第43周 --apply

迁移后旧“排名表”改名为“排名表-旧备份”，由运维确认后手动删除。
子表按 ABA_RANK_SHEET_GROUPS 分组创建（+sheet-create 最多 5 万行，超出由
_grow_sheet 自动扩容；真实上限是飞书单表 500 万单元格）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_feishu_aba_search_terms import (  # noqa: E402
    CELL_LIMIT,
    MAX_COLUMNS,
    RANK_SHEET,
    SHEET_GROUPS_ENV,
    SPREADSHEET_TOKEN_ENV,
    AbaSyncError,
    _column_name,
    _grow_sheet,
    _read_column,
    _read_csv,
    _sheet_groups,
    _sheet_meta,
    normalize_term,
    read_roots,
    run_lark,
)

WEEK_LABEL_RE = re.compile(r"^(\d{4})年第(\d+)周$")
READ_BLOCK_ROWS = 2_000
WRITE_BLOCK_ROWS = 500
DEFAULT_COL_COUNT = 60
DEFAULT_BACKUP_TITLE = "排名表-旧备份"
# +sheet-create 的行数上限；超出后由 _grow_sheet 自动扩行
SHEET_CREATE_ROWS = 50_000


class MigrationError(RuntimeError):
    pass


def _workbook_sheets(token: str, *, identity: str) -> dict[str, dict[str, Any]]:
    result = run_lark(
        ["sheets", "+workbook-info", "--spreadsheet-token", token],
        identity=identity,
    )
    sheets = (result.get("data") or {}).get("sheets") or []
    return {str(sheet.get("sheet_name")): sheet for sheet in sheets}


def _read_header(
    token: str,
    sheet: str,
    *,
    identity: str,
) -> tuple[list[str], int, int]:
    grid_rows, grid_columns = _sheet_meta(token, sheet, identity=identity)
    last_column = _column_name(min(grid_columns, MAX_COLUMNS))
    rows = _read_csv(token, sheet, f"A1:{last_column}1", identity=identity)
    header = rows[0][1] if rows else []
    return header, grid_rows, grid_columns


def _week_columns(header: list[str], exclude: set[str]) -> list[int]:
    """返回要迁移的列下标：A..C + 周列（按表头顺序，排除 exclude 中的标签）。"""
    last = max(
        (index for index, value in enumerate(header) if str(value).strip()),
        default=len(header) - 1,
    )
    kept = [0, 1, 2]
    previous: tuple[int, int] | None = None
    for index in range(3, last + 1):
        label = str(header[index]).strip()
        if not label:
            raise MigrationError(
                f"表头第 {_column_name(index + 1)} 列为空，无法确定周列顺序"
            )
        if label in exclude:
            continue
        match = WEEK_LABEL_RE.match(label)
        if match is None:
            raise MigrationError(f"无法识别的周列标签: {label}")
        key = (int(match.group(1)), int(match.group(2)))
        if previous is not None and key <= previous:
            raise MigrationError(
                f"周列顺序不是从早到晚（{label} 在 {previous} 之后），"
                "请用 --exclude-week 排除错位的列后重试"
            )
        previous = key
        kept.append(index)
    if len(kept) <= 3:
        raise MigrationError(f"{RANK_SHEET} 没有可迁移的周列")
    return kept


def _rank_value(text: str) -> int | str:
    value = (text or "").strip().replace(",", "")
    if not value:
        return ""
    if value.isdigit():
        return int(value)
    return value


def _iter_source_rows(
    token: str,
    sheet: str,
    *,
    identity: str,
    grid_rows: int,
    last_column_index: int,
):
    last_column = _column_name(last_column_index + 1)
    for start in range(2, grid_rows + 1, READ_BLOCK_ROWS):
        end = min(start + READ_BLOCK_ROWS - 1, grid_rows)
        for row_number, fields in _read_csv(
            token, sheet, f"A{start}:{last_column}{end}", identity=identity
        ):
            yield row_number, fields


def _build_plan(
    rows,
    roots: list,
    groups: list[tuple[str, list[int]]],
    kept: list[int],
) -> tuple[dict[str, list[list[Any]]], int]:
    by_key = {root.key: index for index, root in enumerate(roots)}
    sheet_of_root: dict[int, str] = {}
    for sheet, indices in groups:
        for index in indices:
            sheet_of_root[index] = sheet
    default_sheet = next(
        (sheet for sheet, _ in groups if "其他" in sheet), groups[0][0]
    )
    plan: dict[str, list[list[Any]]] = {sheet: [] for sheet, _ in groups}
    unknown = 0
    width = kept[-1] + 1
    for _row_number, fields in rows:
        padded = list(fields) + [""] * max(width - len(fields), 0)
        root_text = padded[0].strip()
        category = padded[1].strip()
        term = padded[2].strip()
        if not term:
            continue
        index = by_key.get(normalize_term(root_text))
        sheet = sheet_of_root.get(index) if index is not None else None
        if sheet is None:
            unknown += 1
            sheet = default_sheet
        ranks = [
            _rank_value(padded[column]) if column < len(padded) else ""
            for column in kept[3:]
        ]
        plan[sheet].append([root_text, category, term, *ranks])
    return plan, unknown


def _scan_last_row(
    token: str,
    sheet: str,
    grid_rows: int,
    *,
    identity: str,
) -> int:
    values = _read_column(token, 2, grid_rows, identity=identity, sheet=sheet)
    return max(
        (row for row, value in values.items() if value.strip()),
        default=1,
    )


def _write_matrix(
    token: str,
    sheet: str,
    start_row: int,
    rows: list[list[Any]],
    *,
    columns: int,
    identity: str,
) -> None:
    last_column = _column_name(columns)
    for offset in range(0, len(rows), WRITE_BLOCK_ROWS):
        chunk = rows[offset:offset + WRITE_BLOCK_ROWS]
        first_row = start_row + offset
        last_row = first_row + len(chunk) - 1
        cells = [
            [{"value": value} if value != "" else {} for value in row]
            for row in chunk
        ]
        run_lark(
            [
                "sheets", "+cells-set",
                "--spreadsheet-token", token,
                "--sheet-name", sheet,
                "--range", f"A{first_row}:{last_column}{last_row}",
                "--cells", "-",
            ],
            cells,
            identity=identity,
        )
        print(
            f"  {sheet}: 已写入 {offset + len(chunk)}/{len(rows)} 行",
            flush=True,
        )


def _ensure_sheets(
    token: str,
    names: list[str],
    *,
    col_count: int,
    identity: str,
) -> None:
    sheets = _workbook_sheets(token, identity=identity)
    for name in names:
        if name in sheets:
            print(f"子表 {name} 已存在，跳过创建", flush=True)
            continue
        run_lark(
            [
                "sheets", "+sheet-create",
                "--spreadsheet-token", token,
                "--title", name,
                "--row-count", str(SHEET_CREATE_ROWS),
                "--col-count", str(col_count),
            ],
            identity=identity,
        )
        run_lark(
            [
                "sheets", "+dim-freeze",
                "--spreadsheet-token", token,
                "--sheet-name", name,
                "--dimension", "row",
                "--count", "1",
            ],
            identity=identity,
        )
        print(f"已创建子表 {name}: {SHEET_CREATE_ROWS} 行 × {col_count} 列", flush=True)


def _write_sheet(
    token: str,
    sheet: str,
    header: list[str],
    rows: list[list[Any]],
    *,
    grid_rows: int,
    identity: str,
) -> int:
    """写入一个子表；已存在同名表头时从断点续写。返回最终数据行数。

    断点续写用的 grid_rows 是源表尺寸，仅用于 _scan_last_row 的读取窗口；
    目标表行数超出建表上限时由 _grow_sheet 自动扩容。
    """
    existing_header, _, _ = _read_header(token, sheet, identity=identity)
    existing = [str(value).strip() for value in existing_header]
    expected = [str(value).strip() for value in header]
    extra = [value for value in existing[len(expected):] if value]
    if extra:
        raise MigrationError(
            f"子表 {sheet} 表头超出预期 {len(expected)} 列，请手动检查: {extra[:3]}"
        )
    existing = existing[:len(expected)] + [""] * (len(expected) - len(existing))
    if any(existing):
        if existing != expected:
            raise MigrationError(
                f"子表 {sheet} 已有不同的表头，请确认是否迁移过或手动清理后重试"
            )
        last_row = _scan_last_row(token, sheet, grid_rows, identity=identity)
        if last_row >= len(rows) + 1:
            print(f"子表 {sheet} 已完整迁移（{len(rows)} 行），跳过", flush=True)
            return len(rows)
        start_row = last_row + 1
        resume_index = start_row - 2
        print(
            f"子表 {sheet} 从第 {start_row} 行续写（已完成 {resume_index} 行）",
            flush=True,
        )
    else:
        _write_matrix(
            token, sheet, 1, [header], columns=len(header), identity=identity
        )
        start_row = 2
        resume_index = 0

    _grow_sheet(
        token,
        sheet,
        need_rows=len(rows) + 1,
        need_columns=len(header),
        identity=identity,
    )
    _write_matrix(
        token,
        sheet,
        start_row,
        rows[resume_index:],
        columns=len(header),
        identity=identity,
    )
    scan_rows = max(grid_rows, len(rows) + 1)
    written = _scan_last_row(token, sheet, scan_rows, identity=identity) - 1
    if written != len(rows):
        raise MigrationError(
            f"子表 {sheet} 写入后数据行数 {written} != 预期 {len(rows)}"
        )
    return written


def _spot_check(
    token: str,
    sheet: str,
    header: list[str],
    rows: list[list[Any]],
    *,
    identity: str,
) -> None:
    last_column = _column_name(len(header))
    records = _read_csv(
        token, sheet, f"A2:{last_column}2", identity=identity
    )
    if not records:
        raise MigrationError(f"子表 {sheet} 抽查失败：读不到第 2 行")
    expected = [str(value) for value in rows[0]]
    first = [value.strip() for value in records[0][1]]
    first = (first + [""] * len(expected))[:len(expected)]
    if first != expected:
        raise MigrationError(
            f"子表 {sheet} 抽查不一致：表内 {first[:5]} != 预期 {expected[:5]}"
        )


def migrate(
    *,
    spreadsheet_token: str,
    source_sheet: str = RANK_SHEET,
    exclude_weeks: set[str] | None = None,
    col_count: int = DEFAULT_COL_COUNT,
    identity: str = "user",
    dry_run: bool = False,
    rename_source: bool = True,
    backup_title: str = DEFAULT_BACKUP_TITLE,
) -> dict[str, Any]:
    exclude = {value.strip() for value in (exclude_weeks or set()) if value.strip()}
    roots = read_roots(spreadsheet_token, identity=identity)
    groups = _sheet_groups(roots)
    if len(groups) == 1 and groups[0][0] == source_sheet:
        raise MigrationError(
            f"{SHEET_GROUPS_ENV} 未配置拆分分组，迁移会把数据写回原表"
        )

    header, grid_rows, _grid_columns = _read_header(
        spreadsheet_token, source_sheet, identity=identity
    )
    kept = _week_columns(header, exclude)
    expected_header = header[:3] + [header[index] for index in kept[3:]]
    sheet_names = [sheet for sheet, _ in groups]
    if len(expected_header) > col_count:
        raise MigrationError(
            f"需要 {len(expected_header)} 列，超过 --col-count {col_count}"
        )

    plan, unknown = _build_plan(
        _iter_source_rows(
            spreadsheet_token,
            source_sheet,
            identity=identity,
            grid_rows=grid_rows,
            last_column_index=kept[-1],
        ),
        roots,
        groups,
        kept,
    )
    total = sum(len(rows) for rows in plan.values())
    for sheet, rows in plan.items():
        if (len(rows) + 1) * len(expected_header) > CELL_LIMIT:
            raise MigrationError(
                f"子表 {sheet} 有 {len(rows)} 行 × {len(expected_header)} 列，"
                f"超过飞书单表 {CELL_LIMIT} 单元格上限"
            )
    summary = {
        "source": source_sheet,
        "weeks": [str(expected_header[index]).strip() for index in range(3, len(expected_header))],
        "sheets": {sheet: len(rows) for sheet, rows in plan.items()},
        "total_rows": total,
        "unknown_roots": unknown,
    }
    print(
        f"迁移计划: {total} 行，周列 {len(expected_header) - 3} 个（"
        + ", ".join(summary["weeks"][:2])
        + " ... "
        + ", ".join(summary["weeks"][-2:])
        + "）；"
        + ", ".join(f"{sheet}={len(rows)}" for sheet, rows in plan.items()),
        flush=True,
    )
    if unknown:
        print(
            f"[提示] {unknown} 行的词根不在“搜索词”子表中，已归入默认子表",
            flush=True,
        )
    if dry_run:
        summary["dry_run"] = True
        return summary

    _ensure_sheets(
        spreadsheet_token, sheet_names, col_count=col_count, identity=identity
    )
    for sheet, _indices in groups:
        rows = plan[sheet]
        if not rows:
            continue
        written = _write_sheet(
            spreadsheet_token,
            sheet,
            expected_header,
            rows,
            grid_rows=grid_rows,
            identity=identity,
        )
        _spot_check(
            spreadsheet_token, sheet, expected_header, rows, identity=identity
        )
        print(f"子表 {sheet} 迁移完成: {written} 行", flush=True)

    if rename_source:
        sheets = _workbook_sheets(spreadsheet_token, identity=identity)
        if backup_title in sheets:
            print(f"备份表 {backup_title} 已存在，保持原名 {source_sheet}", flush=True)
        elif source_sheet not in sheets:
            print(f"找不到源表 {source_sheet}，跳过改名", flush=True)
        else:
            run_lark(
                [
                    "sheets", "+sheet-rename",
                    "--spreadsheet-token", spreadsheet_token,
                    "--sheet-name", source_sheet,
                    "--title", backup_title,
                ],
                identity=identity,
            )
            print(f"源表已改名为 {backup_title}", flush=True)
    summary["apply"] = True
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="迁移 ABA 排名表到多个子表")
    parser.add_argument(
        "--spreadsheet-token",
        default=os.getenv(SPREADSHEET_TOKEN_ENV),
    )
    parser.add_argument("--source-sheet", default=RANK_SHEET)
    parser.add_argument(
        "--exclude-week",
        action="append",
        default=[],
        help="不迁移的周列标签（可重复），如 --exclude-week 2026年第43周",
    )
    parser.add_argument("--col-count", type=int, default=DEFAULT_COL_COUNT)
    parser.add_argument("--identity", default="user", choices=("user", "bot"))
    parser.add_argument("--backup-title", default=DEFAULT_BACKUP_TITLE)
    parser.add_argument(
        "--keep-source-name",
        action="store_true",
        help="迁移后不改名旧表",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.spreadsheet_token:
        print(f"缺少 --spreadsheet-token 或 {SPREADSHEET_TOKEN_ENV}", file=sys.stderr)
        return 2
    try:
        summary = migrate(
            spreadsheet_token=args.spreadsheet_token,
            source_sheet=args.source_sheet,
            exclude_weeks=set(args.exclude_week),
            col_count=args.col_count,
            identity=args.identity,
            dry_run=args.dry_run,
            rename_source=not args.keep_source_name,
            backup_title=args.backup_title,
        )
    except (AbaSyncError, MigrationError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
