#!/usr/bin/env python3
"""直接在各部门 `aba搜索词.xlsx` 上读写 ABA 排名（Excel 单文件模式）。

背景（2026-11-20 业务确认）：每个部门自己维护一份 `aba搜索词.xlsx`，
在「搜索词」页填 `词根`/`品类`，脚本把每周 ABA 排名写回同一个文件的
品类页，不再需要任何飞书在线电子表格。

每个部门一次同步的流程：
1. `drive +download` 拉当前 xlsx（file_token 不变 → 链接/位置不变）；
2. 读「搜索词」页的词根与品类；
3. 抓领星 ABA 网页接口的该周排名（复用 `sync_feishu_aba_search_terms`）；
4. 在对应品类页写该周排名：周列固定为**周结束日日期**（如 `2026年12月5日`），
   从早到晚、最新一期在最右；新周追加到最右、缺失的旧周按日期插入并右移
   后续列；「搜索词」页永不改写；
5. `drive +upload --file-token` 原位覆盖，可选回读校验 md5。

命令：`data_platform.py sync-aba-excel`（默认 dry-run 关闭，见 --dry-run）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lingxing_ads_web import (  # noqa: E402
    latest_completed_week,
    AbaAuthError,
    AbaSessionError,
    candidate_weeks,
    normalize_term,
    resolve_week,
    week_end_label,
)
from sync_feishu_aba_search_terms import (  # noqa: E402
    DEFAULT_ACCURATE,
    DEFAULT_PAGE_SIZE,
    KEY_COLUMNS,
    ROOT_SHEET,
    AbaSyncError,
    FetchCache,
    Root,
    _fetch_week,
    _load_session_for_run,
    _partition_merged,
    _pick_week,
    _sheet_groups,
)

ENV_TARGETS_FILE = "ABA_EXCEL_TARGETS_FILE"
DEFAULT_TARGETS_PATH = Path("/opt/shujuku/shared/aba-excel-targets.json")
EXCEL_FILE_NAME = "aba搜索词.xlsx"
LARK_TIMEOUT_SECONDS = 1800

# 2026-12-14 第二轮业务要求（当前口径）：品类页周列改回**日期表头**
# （格式同迁移前，如 `2026年12月5日`），从早到晚、最新一期在最右。
# 下面三个常量只为识别并转换上一轮的「第1期…第N期」+「期号对照」文件，
# 新格式不再创建、也不再依赖该页。
PERIOD_SHEET = "期号对照"
PERIOD_HEADER = ("期号", "周结束日")
PERIOD_LABEL_RE = re.compile(r"^第(\d+)期$")
WEEK_DATE_RE = re.compile(
    r"^(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?$"
)


class ExcelSyncError(RuntimeError):
    pass


# ------------------------------------------------------------------ 飞书文件


def _run_lark(arguments: Sequence[str], *, cwd: Path) -> dict[str, Any]:
    command = ["lark-cli", *arguments, "--format", "json"]
    result = subprocess.run(
        command, cwd=cwd, text=True, capture_output=True, timeout=LARK_TIMEOUT_SECONDS
    )
    output = result.stdout or result.stderr
    if result.returncode != 0:
        raise ExcelSyncError(f"lark-cli 失败: {' '.join(arguments)}: {output[-1000:]}")
    start = output.find("{")
    try:
        return json.loads(output[start:])
    except json.JSONDecodeError as error:
        raise ExcelSyncError(f"lark-cli 返回非 JSON: {error}: {output[-800:]}") from None


def download_excel_retry(
    file_token: str, path: Path, *, cwd: Path, attempts: int = 4
) -> Path:
    """下载 Excel 带重试。

    2026-11-26 教训：回补跑到第 42/47 周时飞书返回 HTTP 502，
    `download_excel` 的重试耗尽后抛异常，**整个回补进程退出**，
    后面 5 周全部没跑。这里再加一层（更长的退避），仍失败才向上抛。
    """
    delays = (10, 30, 60, 120)
    last: Exception | None = None
    for index in range(attempts):
        try:
            return download_excel(file_token, path, cwd=cwd)
        except Exception as error:  # noqa: BLE001 - 飞书 5xx/网络抖动都可重试
            last = error
            if index >= attempts - 1:
                break
            wait = delays[min(index, len(delays) - 1)]
            print(
                f"    [重试 {index + 1}/{attempts - 1}] 下载 Excel 失败，"
                f"{wait}s 后重试: {str(error)[:100]}",
                flush=True,
            )
            time.sleep(wait)
    assert last is not None
    raise last


def download_excel(file_token: str, path: Path, *, cwd: Path) -> Path:
    result = _run_lark(
        [
            "drive", "+download", "--file-token", file_token,
            "--output", f"./{path.name}", "--overwrite", "--as", "bot",
        ],
        cwd=cwd,
    )
    saved = (result.get("data") or {}).get("saved_path")
    if not saved:
        raise ExcelSyncError(f"下载未返回 saved_path: {result}")
    saved_path = Path(saved)
    return saved_path if saved_path.is_absolute() else cwd / saved_path


def upload_excel(file_token: str, path: Path, *, cwd: Path) -> dict[str, Any]:
    return _run_lark(
        [
            "drive", "+upload", "--file", f"./{path.name}",
            "--file-token", file_token, "--name", EXCEL_FILE_NAME, "--as", "bot",
        ],
        cwd=cwd,
    )


def _md5(path: Path) -> str:
    import hashlib

    digest = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


# ------------------------------------------------------------------ Excel 读写


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def read_roots_from_excel(path: Path, *, category: str | None = None) -> list[Root]:
    """从「搜索词」页读词根；口径与在线表一致（前两列 词根/品类）。"""
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if ROOT_SHEET not in workbook.sheetnames:
            raise ExcelSyncError(f"{path.name} 缺少「{ROOT_SHEET}」子表")
        sheet = workbook[ROOT_SHEET]
        rows = sheet.iter_rows(values_only=True)
        header = [_text(value) for value in next(rows, ())]
        if "词根" not in header:
            raise ExcelSyncError(f"「{ROOT_SHEET}」缺少“词根”列，表头为: {header}")
        root_index = header.index("词根")
        category_index = header.index("品类") if "品类" in header else None
        wanted = {part.strip() for part in (category or "").split(",") if part.strip()}

        roots: list[Root] = []
        seen: set[str] = set()
        for row in rows:
            values = list(row)
            text = _text(values[root_index]) if root_index < len(values) else ""
            if not text:
                continue
            row_category = (
                _text(values[category_index])
                if category_index is not None and category_index < len(values)
                else ""
            )
            if wanted and row_category not in wanted:
                continue
            key = normalize_term(text)
            if not key or key in seen:
                continue
            seen.add(key)
            roots.append(Root(text=text, category=row_category))
        return roots
    finally:
        workbook.close()


def parse_week_date(value: Any) -> date:
    """周结束日 → date。

    接受 ISO `2026-12-05`、中文 `2026年12月5日`、`2026/12/5` 和真实
    datetime/date 单元格。解析不了直接报错，绝不猜。
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value)
    match = WEEK_DATE_RE.match(text)
    if not match:
        raise ExcelSyncError(f"无法解析周结束日: {value!r}")
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError as error:
        raise ExcelSyncError(f"周结束日不是合法日期: {value!r}（{error}）") from None


def period_label(number: int) -> str:
    return f"第{int(number)}期"


def period_number(label: Any) -> int | None:
    match = PERIOD_LABEL_RE.match(_text(label))
    return int(match.group(1)) if match else None


def read_period_map(path: Path) -> list[date] | None:
    """读隐藏的「期号对照」页，返回从早到晚的周结束日；没有该页返回 None。

    期号必须是从 1 开始的连续整数、日期严格递增，否则视为文件损坏并报错。
    """
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if PERIOD_SHEET not in workbook.sheetnames:
            return None
        rows = workbook[PERIOD_SHEET].iter_rows(values_only=True)
        header = [_text(value) for value in next(rows, ())]
        while header and not header[-1]:
            header.pop()
        if tuple(header) != PERIOD_HEADER:
            raise ExcelSyncError(
                f"「{PERIOD_SHEET}」表头应为 {'/'.join(PERIOD_HEADER)}，实际: {header}"
            )
        weeks: list[date] = []
        for row in rows:
            cells = list(row)
            label = _text(cells[0]) if cells else ""
            end_text = cells[1] if len(cells) > 1 else None
            if not label and not _text(end_text):
                continue
            number = period_number(label)
            if number is None:
                raise ExcelSyncError(f"「{PERIOD_SHEET}」期号无法解析: {label!r}")
            if number != len(weeks) + 1:
                raise ExcelSyncError(
                    f"「{PERIOD_SHEET}」期号不连续: 期望 {period_label(len(weeks) + 1)}，"
                    f"实际 {label!r}"
                )
            weeks.append(parse_week_date(end_text))
        for index in range(1, len(weeks)):
            if weeks[index - 1] >= weeks[index]:
                raise ExcelSyncError(
                    f"「{PERIOD_SHEET}」周结束日未按从早到晚排列: "
                    f"{weeks[index - 1]} -> {weeks[index]}"
                )
        return weeks
    finally:
        workbook.close()


def _category_sheet_names(workbook) -> list[str]:
    return [
        name for name in workbook.sheetnames
        if name not in (ROOT_SHEET, PERIOD_SHEET)
    ]


def has_category_sheets(path: Path) -> bool:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        return bool(_category_sheet_names(workbook))
    finally:
        workbook.close()


def _trimmed_labels(header: Sequence[Any]) -> list[str]:
    """表头文本，去掉行尾空单元格（openpyxl 会读到最后有格式的列）。"""
    labels = [_text(value) for value in header]
    while labels and not labels[-1]:
        labels.pop()
    return labels


def _read_legacy_weeks(path: Path) -> list[date]:
    """旧日期表头（无「期号对照」）下所有品类页周列的并集，从早到晚。

    这里不要求表头顺序，迁移前的文件是“最新在最左”的降序。
    """
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        dates: set[date] = set()
        for name in _category_sheet_names(workbook):
            header = next(
                workbook[name].iter_rows(max_row=1, values_only=True), ()
            )
            for _, week in _header_week_columns(header, None):
                dates.add(week)
        return sorted(dates)
    finally:
        workbook.close()


def workbook_weeks(path: Path) -> list[date]:
    """工作簿所有品类页周列的并集，从早到晚。

    - 「第N期」文件（上一轮格式）：用隐藏「期号对照」页还原日期；
    - 日期表头文件：直接解析表头（无论升序还是旧的降序）。
    """
    mapped = read_period_map(path)
    if mapped is not None:
        return list(mapped)
    return _read_legacy_weeks(path)


def is_date_format(path: Path) -> bool:
    """是否已是目标格式：无「期号对照」页，所有品类页表头为日期、严格升序。"""
    if read_period_map(path) is not None:
        return False
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        expected: list[date] | None = None
        for name in _category_sheet_names(workbook):
            header = next(
                workbook[name].iter_rows(max_row=1, values_only=True), ()
            )
            labels = _trimmed_labels(header)
            if tuple(labels[: len(KEY_COLUMNS)]) != KEY_COLUMNS:
                return False
            tail = labels[len(KEY_COLUMNS):]
            if any(not label for label in tail):
                return False
            try:
                weeks = [parse_week_date(label) for label in tail]
            except ExcelSyncError:
                return False
            if any(weeks[index - 1] >= weeks[index] for index in range(1, len(weeks))):
                return False
            if expected is None:
                expected = weeks
            elif weeks != expected:
                return False
        return True
    finally:
        workbook.close()


def read_week_labels(path: Path, sheet_name: str) -> list[str]:
    """品类页 KEY_COLUMNS 之后的原始表头文本（日期或「第N期」）。"""
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet_name not in workbook.sheetnames:
            return []
        header = next(workbook[sheet_name].iter_rows(max_row=1, values_only=True), ())
        return [
            _text(value)
            for value in list(header)[len(KEY_COLUMNS):]
            if _text(value)
        ]
    finally:
        workbook.close()


def _header_week_columns(
    header: Sequence[Any], mapped_weeks: list[date] | None
) -> list[tuple[int, date]]:
    """品类页表头 → [(列下标, 周结束日)]，保持表头中的列顺序。

    `mapped_weeks` 不为 None 表示上一轮的「第N期」文件，通过「期号对照」
    还原日期；否则要求表头本身是日期（新旧日期文件都可以，含降序）。
    """
    labels = _trimmed_labels(header)
    if tuple(labels[: len(KEY_COLUMNS)]) != KEY_COLUMNS:
        raise ExcelSyncError(
            f"品类页表头异常（前 {len(KEY_COLUMNS)} 列应为 "
            f"{'/'.join(KEY_COLUMNS)}）: {labels[:5]}"
        )
    tail = labels[len(KEY_COLUMNS):]
    if any(not label for label in tail):
        raise ExcelSyncError("品类页周列存在空表头，拒绝猜测列位置")
    columns: list[tuple[int, date]] = []
    for offset, label in enumerate(tail):
        if mapped_weeks is not None:
            number = period_number(label)
            if number is None:
                raise ExcelSyncError(
                    f"「第N期」文件出现非期号列 {label!r}，拒绝混合表头"
                )
            if number < 1 or number > len(mapped_weeks):
                raise ExcelSyncError(
                    f"期号 {label!r} 超出「{PERIOD_SHEET}」范围 "
                    f"(1..{len(mapped_weeks)})"
                )
            week = mapped_weeks[number - 1]
        else:
            week = parse_week_date(label)
        columns.append((len(KEY_COLUMNS) + offset, week))
    dates = [item[1] for item in columns]
    if len(dates) != len(set(dates)):
        raise ExcelSyncError("品类页有重复的周结束日，拒绝猜测顺序")
    return columns


def apply_week(
    source: Path,
    target: Path,
    updates: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """把一周排名写进各品类页，并统一为「日期表头、从早到晚」。

    updates = {子表名: {"label": 中文周结束日 或 "week_end": ISO,
                        "values": {归一化搜索词: 排名},
                        "terms": {归一化搜索词: (词根, 品类, 展示词)}}}

    - 周已存在：按日期找到列重写，抓取缺值不会清空已有排名；
    - 新周更晚：追加到最右；
    - 回补更早/中间周：按日期插入，其后的数据列整体右移，不会串列；
    - 上一轮「第N期」文件用「期号对照」还原日期，并在同一次重写中
      删除该隐藏页；旧日期文件按日期升序重排；已是目标格式则幂等；
    - 「搜索词」页原样保留。
    """
    mapped_weeks = read_period_map(source)
    old_weeks = list(mapped_weeks) if mapped_weeks is not None else _read_legacy_weeks(source)
    old_set = set(old_weeks)

    update_weeks: dict[str, date] = {}
    for sheet, update in updates.items():
        raw = update.get("week_end") if update.get("week_end") else update.get("label")
        update_weeks[sheet] = parse_week_date(raw)

    added = set(update_weeks.values()) - old_set
    new_weeks = sorted(old_set | added)
    labels = [week_end_label(week, week) for week in new_weeks]
    week_index = {week: index for index, week in enumerate(new_weeks)}
    inserted_middle = bool(added) and bool(old_weeks) and any(
        week < max(old_weeks) for week in added
    )

    workbook = load_workbook(source, read_only=True, data_only=True)
    output = Workbook(write_only=True)
    summary: dict[str, Any] = {
        "sheets": {},
        "weeks_added": [],
        "weeks_replaced": [],
        "weeks": [week.isoformat() for week in new_weeks],
        "inserted_middle": inserted_middle,
        "converted": mapped_weeks is not None,
        "reordered": False,
    }
    try:
        for name in workbook.sheetnames:
            sheet = workbook[name]
            rows = sheet.iter_rows(values_only=True)
            header = [_text(value) for value in next(rows, ())]

            if name == PERIOD_SHEET:
                # 上一轮的映射页不再需要，转换时直接丢弃。
                continue
            if name == ROOT_SHEET:
                out = output.create_sheet(title=name)
                if header:
                    out.append(list(header))
                copied = 0
                for row in rows:
                    values = list(row)
                    if any(value is not None and _text(value) for value in values):
                        out.append(values)
                        copied += 1
                summary["sheets"][name] = {"rows": copied, "weeks_added": 0}
                continue

            if header:
                week_columns = _header_week_columns(header, mapped_weeks)
            else:
                week_columns = []
            sheet_order = [week for _, week in week_columns]
            if sheet_order != sorted(sheet_order):
                summary["reordered"] = True
            update = updates.get(name)
            values = update.get("values", {}) if update else {}
            terms = update.get("terms", {}) if update else {}
            update_week = update_weeks.get(name)

            out = output.create_sheet(title=name)
            out.append([*KEY_COLUMNS, *labels])
            written: set[str] = set()
            rows_out = 0
            new_terms = 0
            for row in rows:
                cells = list(row)
                if len(cells) < len(KEY_COLUMNS):
                    cells += [None] * (len(KEY_COLUMNS) - len(cells))
                term = _text(cells[2])
                key = normalize_term(term)
                by_week = {
                    week: (cells[column] if column < len(cells) else None)
                    for column, week in week_columns
                }
                if key and update and key in values:
                    by_week[update_week] = values[key]
                if not key and not any(
                    value is not None and _text(value)
                    for value in cells[: len(KEY_COLUMNS)]
                ) and not any(value is not None and _text(value) for value in by_week.values()):
                    continue
                if key:
                    written.add(key)
                out.append(
                    [*cells[: len(KEY_COLUMNS)], *[by_week.get(week) for week in new_weeks]]
                )
                rows_out += 1

            if update:
                for key, rank in values.items():
                    if key in written:
                        continue
                    root_text, category_text, display = terms.get(key, ("", "", key))
                    tail = [
                        rank if week == update_week else None for week in new_weeks
                    ]
                    out.append([root_text, category_text, display, *tail])
                    written.add(key)
                    rows_out += 1
                    new_terms += 1
                entry = f"{name}:{update_week.isoformat()}"
                if update_week in old_set:
                    summary["weeks_replaced"].append(entry)
                else:
                    summary["weeks_added"].append(entry)
            summary["sheets"][name] = {
                "rows": rows_out,
                "new_terms": new_terms,
                "weeks_total": len(new_weeks),
            }
            if update_week is not None:
                summary["sheets"][name].update(
                    {
                        "column": week_index[update_week],
                        "week_end": update_week.isoformat(),
                    }
                )

        # 新品类（Excel 里还没有同名子表）：按完整日期表头建列。
        for name, update in updates.items():
            if name in workbook.sheetnames:
                continue
            update_week = update_weeks[name]
            values = update.get("values", {})
            terms = update.get("terms", {})
            out = output.create_sheet(title=name)
            out.append([*KEY_COLUMNS, *labels])
            for key, rank in values.items():
                root_text, category_text, display = terms.get(key, ("", "", key))
                tail = [rank if week == update_week else None for week in new_weeks]
                out.append([root_text, category_text, display, *tail])
            summary["weeks_added"].append(f"{name}:{update_week.isoformat()}")
            summary["sheets"][name] = {
                "rows": len(values),
                "new_terms": len(values),
                "column": week_index[update_week],
                "week_end": update_week.isoformat(),
                "weeks_total": len(new_weeks),
                "created": True,
            }

        target.parent.mkdir(parents=True, exist_ok=True)
        output.save(target)
    finally:
        workbook.close()
    return summary


def _already_complete(path: Path, sheet: str, label: str, keys: Iterable[str]) -> bool:
    """该周列是否已存在且所有词根都有值（跳过重复抓取）。

    判定按第 1 列「词根」而不是第 3 列「搜索词」：调用方传入的 `keys` 是
    `_keys_for_group` 归一化后的**词根** key，而词根本身不一定进入搜索词榜
    （可能只有长尾词命中），拿搜索词行去匹配词根会漏判。

    周列一律先按**日期**定位：日期表头直接匹配，上一轮「第N期」文件先
    通过「期号对照」把周结束日映射到期号再定位。

    同一词根在子表里可能对应多行，只要**任意一行**在该周列有非空值即算该词根
    有值；行长度不足该列按无值处理。所有 key 都有值才返回 True。
    """
    try:
        week: date | None = parse_week_date(label)
    except ExcelSyncError:
        week = None
    mapped = read_period_map(path)
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet_obj = workbook[sheet]
        header = next(sheet_obj.iter_rows(max_row=1, values_only=True), ())
        if header:
            columns = _header_week_columns(header, mapped)
        else:
            columns = []
        target_column = next(
            (column for column, column_week in columns if column_week == week), None
        )
        if target_column is None:
            return False
        with_values: set[str] = set()
        for row in sheet_obj.iter_rows(min_row=2, values_only=True):
            cells = list(row)
            if len(cells) <= target_column:
                continue
            root = _text(cells[0])
            if not root:
                continue
            if _text(cells[target_column]):
                with_values.add(normalize_term(root))
        return all(key in with_values for key in keys)
    finally:
        workbook.close()


def _normalized_sheet_rows(path: Path, sheet: str) -> list[tuple[Any, ...]]:
    """按值读取一个子表：去掉整行空白与行尾空单元格，便于逐格比较。"""
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet not in workbook.sheetnames:
            return []
        rows: list[tuple[Any, ...]] = []
        for row in workbook[sheet].iter_rows(values_only=True):
            values = list(row)
            while values and values[-1] is None:
                values.pop()
            if not values:
                continue
            rows.append(tuple(values))
        return rows
    finally:
        workbook.close()


def validate_date_workbook(path: Path) -> dict[str, Any]:
    """校验目标格式：无「期号对照」页；所有品类页日期表头严格升序且一致。"""
    if read_period_map(path) is not None:
        raise ExcelSyncError(f"{path.name}: 不应再有「{PERIOD_SHEET}」页")
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        expected: list[date] | None = None
        sheets: dict[str, Any] = {}
        for name in _category_sheet_names(workbook):
            header = next(
                workbook[name].iter_rows(max_row=1, values_only=True), ()
            )
            labels = _trimmed_labels(header)
            if tuple(labels[: len(KEY_COLUMNS)]) != KEY_COLUMNS:
                raise ExcelSyncError(f"{path.name}: 子表 {name} 前三列表头异常")
            weeks = [parse_week_date(label) for label in labels[len(KEY_COLUMNS):]]
            if any(weeks[index - 1] >= weeks[index] for index in range(1, len(weeks))):
                raise ExcelSyncError(
                    f"{path.name}: 子表 {name} 周列未按从早到晚排列"
                )
            if expected is None:
                expected = weeks
            elif weeks != expected:
                raise ExcelSyncError(
                    f"{path.name}: 子表 {name} 周列与其它品类页不一致"
                )
            rows = 0
            for row in workbook[name].iter_rows(min_row=2, values_only=True):
                if any(value is not None and _text(value) for value in row):
                    rows += 1
            sheets[name] = {"rows": rows, "weeks": len(weeks)}
        weeks = expected or []
        return {
            "format": "date",
            "weeks": len(weeks),
            "first": weeks[0].isoformat() if weeks else "",
            "last": weeks[-1].isoformat() if weeks else "",
            "sheets": sheets,
        }
    finally:
        workbook.close()


def compare_roots_sheet(original: Path, converted: Path) -> None:
    """「搜索词」页必须与迁移前逐格一致（含顺序与类型）。"""
    before = _normalized_sheet_rows(original, ROOT_SHEET)
    after = _normalized_sheet_rows(converted, ROOT_SHEET)
    if before != after:
        raise ExcelSyncError(
            f"「{ROOT_SHEET}」页与备份不一致: "
            f"原始 {len(before)} 行 / 转换后 {len(after)} 行"
        )


def compare_category_values(original: Path, converted: Path) -> None:
    """品类页数据逐格一致：按周结束日对齐，值不变、不串列。

    `original` 可以是「第N期」文件或旧日期文件（含降序），`converted`
    必须是目标日期升序格式。
    """
    old_weeks = workbook_weeks(original)
    if read_period_map(converted) is not None:
        raise ExcelSyncError("转换后的文件不应再有「期号对照」页")
    new_weeks = workbook_weeks(converted)
    if old_weeks != new_weeks:
        raise ExcelSyncError(
            f"转换前后周列不一致: {len(old_weeks)} 周 -> {len(new_weeks)} 周"
        )
    new_map = {week: index for index, week in enumerate(new_weeks)}
    old_mapped = read_period_map(original)
    old_workbook = load_workbook(original, read_only=True, data_only=True)
    try:
        for name in _category_sheet_names(old_workbook):
            old_header = next(
                old_workbook[name].iter_rows(max_row=1, values_only=True), ()
            )
            old_columns = _header_week_columns(old_header, old_mapped)
            old_rows = _normalized_sheet_rows(original, name)[1:]
            new_rows = _normalized_sheet_rows(converted, name)[1:]
            if len(old_rows) != len(new_rows):
                raise ExcelSyncError(
                    f"子表 {name} 行数变化: {len(old_rows)} -> {len(new_rows)}"
                )
            for row_index, (old_row, new_row) in enumerate(
                zip(old_rows, new_rows), start=2
            ):
                for old_column, week in old_columns:
                    old_value = old_row[old_column] if old_column < len(old_row) else None
                    new_column = len(KEY_COLUMNS) + new_map[week]
                    new_value = new_row[new_column] if new_column < len(new_row) else None
                    if old_value != new_value:
                        raise ExcelSyncError(
                            f"子表 {name} 第 {row_index} 行 {week} 值不一致: "
                            f"{old_value!r} -> {new_value!r}"
                        )
    finally:
        old_workbook.close()


def convert_to_date_format(source: Path, target: Path) -> dict[str, Any]:
    """把「第N期」或旧日期（降序）工作簿一次性转成日期表头升序格式。

    幂等：已经是目标格式时返回 `changed=False`，不写 target。转换只重排
    表头/列顺序、删除「期号对照」页，不改任何排名值，「搜索词」页原样保留。
    """
    if is_date_format(source):
        return {"changed": False, **validate_date_workbook(source)}
    summary = apply_week(source, target, {})
    info = validate_date_workbook(target)
    return {
        "changed": True,
        "converted": summary.get("converted", False),
        "reordered": summary.get("reordered", False),
        **info,
    }


def ensure_date_format(path: Path, *, cwd: Path) -> tuple[Path, bool]:
    """同步前确保文件是日期表头格式；旧格式在本地临时文件转换，随写入上传。"""
    if is_date_format(path):
        return path, False
    converted = cwd / "aba搜索词-dates.xlsx"
    convert_to_date_format(path, converted)
    return converted, True


def _backfill_weeks(session, *, start_week: str, accurate: int, page_size: int):
    """从 start_week 起到最近完整周的全部 ABA 周（新→旧以外的自然顺序：旧→新）。"""
    start = resolve_week(date.today(), start_week)
    latest = latest_completed_week(date.today())
    weeks: list[tuple[date, date]] = []
    cursor = start
    while cursor[1] <= latest[1]:
        weeks.append(cursor)
        next_start = cursor[1] + timedelta(days=1)
        weeks_end = next_start + timedelta(days=6)
        cursor = (next_start, weeks_end)
    return weeks


def sync_aba_excel_target(
    target: dict[str, Any],
    *,
    name: str,
    report_week: str | None = None,
    accurate: int = DEFAULT_ACCURATE,
    page_size: int = DEFAULT_PAGE_SIZE,
    force: bool = False,
    dry_run: bool = False,
    verify: bool = False,
    backfill_from: str | None = None,
    fetch_cache: FetchCache | None = None,
) -> dict[str, Any]:
    """同步一个部门的 `aba搜索词.xlsx`。

    `backfill_from`（如 `2026-01-03`）会从该周开始**逐周回补到最近完整周**，
    每周都重新下载/上传一次文件（保持链接不变），已完整的周自动跳过。

    `fetch_cache` 是跨部门复用的进程内抓取缓存（由 run_aba_weekly 的 Excel
    分支创建并逐部门传入）：同一轮内相同词根只请求领星一次；传 None 时
    与旧行为完全一致，回补路径不使用缓存。
    """
    file_token = str(target.get("file_token") or "").strip()
    if not file_token:
        raise ExcelSyncError(f"{name}: 缺少 file_token")
    if backfill_from:
        return _sync_backfill(
            target, name=name, file_token=file_token,
            backfill_from=backfill_from, accurate=accurate,
            page_size=page_size, force=force, dry_run=dry_run, verify=verify,
        )
    with tempfile.TemporaryDirectory(prefix="aba-excel-") as tmp:
        cwd = Path(tmp)
        current = download_excel(file_token, Path(EXCEL_FILE_NAME), cwd=cwd)
        current, converted = ensure_date_format(current, cwd=cwd)
        if converted:
            print(
                f"{name}: 周列已转换为日期表头（从早到晚、最新在最右）"
                + ("（dry-run 不上传）" if dry_run else "（随本次写入上传）"),
                flush=True,
            )
        roots = read_roots_from_excel(current)
        if not roots:
            print(f"{name}: 「{ROOT_SHEET}」没有词根，跳过", flush=True)
            return {
                "name": name, "skipped": True, "reason": "no_roots",
                "converted": converted,
            }

        session = _load_session_for_run(None, accurate=accurate)
        if report_week:
            week = resolve_week(date.today(), report_week)
        else:
            week = _pick_week(
                session, roots, report_week=None,
                accurate=accurate, page_size=page_size,
            )
        label = week_end_label(*week)
        groups = _sheet_groups(roots)
        print(
            f"{name}: 词根 {len(roots)} 个 / 子表 {len(groups)} 张 / 目标周 {label}",
            flush=True,
        )

        pending = [
            (sheet, indices) for sheet, indices in groups
            if force or not _already_complete(
                current, sheet, label, _keys_for_group(roots, indices)
            )
        ]
        if not pending:
            if converted and not dry_run:
                upload_excel(file_token, current, cwd=cwd)
                result = {
                    "name": name,
                    "week": label,
                    "skipped": True,
                    "converted": True,
                    "size_bytes": current.stat().st_size,
                    "md5": _md5(current),
                }
                if verify:
                    check = cwd / "verify.xlsx"
                    download_excel(file_token, check, cwd=cwd)
                    if _md5(check) != result["md5"]:
                        raise ExcelSyncError(f"{name}: 回读 md5 与上传文件不一致")
                    result["verified"] = True
                print(
                    f"{name}: {label} 已完整写入，仅上传新表头格式 "
                    + json.dumps(
                        {k: v for k, v in result.items() if k != "sheets"},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                return result
            print(f"{name}: {label} 已完整写入，跳过抓取", flush=True)
            return {
                "name": name, "week": label, "skipped": True,
                "converted": converted,
            }

        merged = _fetch_week(
            session, roots, week,
            accurate=accurate, page_size=page_size, cache=fetch_cache,
        )
        if not merged:
            if converted and not dry_run:
                # 本周没数据也要把一次性格式转换落到文件里，避免每天重复转换。
                upload_excel(file_token, current, cwd=cwd)
                print(f"{name}: 已上传新表头格式（本周无数据）", flush=True)
            print(f"{name}: {label} 没有抓取到数据", flush=True)
            return {
                "name": name, "week": label, "empty": True,
                "converted": converted,
            }

        partitioned = _partition_merged(merged, pending)
        updates: dict[str, dict[str, Any]] = {}
        for sheet, sheet_merged in partitioned.items():
            if not sheet_merged:
                continue
            updates[sheet] = {
                "label": label,
                "values": {key: value[0] for key, value in sheet_merged.items()},
                "terms": {
                    key: (
                        roots[value[1]].text,
                        roots[value[1]].category,
                        value[2],
                    )
                    for key, value in sheet_merged.items()
                },
            }
        if not updates:
            if converted and not dry_run:
                upload_excel(file_token, current, cwd=cwd)
                print(f"{name}: 已上传新表头格式（无待写子表）", flush=True)
            print(f"{name}: {label} 待写入子表为空，跳过", flush=True)
            return {
                "name": name, "week": label, "empty": True,
                "converted": converted,
            }

        if dry_run:
            print(f"{name}: dry-run 不写文件，将更新 {list(updates)}", flush=True)
            return {
                "name": name, "week": label, "dry_run": True,
                "sheets": list(updates), "converted": converted,
            }

        output_path = cwd / "aba搜索词-new.xlsx"
        summary = apply_week(current, output_path, updates)
        upload_excel(file_token, output_path, cwd=cwd)
        result: dict[str, Any] = {
            "name": name,
            "week": label,
            "sheets": summary["sheets"],
            "weeks_added": summary["weeks_added"],
            "weeks_replaced": summary["weeks_replaced"],
            "weeks": len(summary.get("weeks") or []),
            "inserted_middle": summary.get("inserted_middle", False),
            "converted": converted or summary.get("converted", False),
            "size_bytes": output_path.stat().st_size,
            "md5": _md5(output_path),
        }
        if verify:
            check = cwd / "verify.xlsx"
            download_excel(file_token, check, cwd=cwd)
            if _md5(check) != result["md5"]:
                raise ExcelSyncError(f"{name}: 回读 md5 与上传文件不一致")
            result["verified"] = True
        print(
            f"{name}: 写入完成 " + json.dumps(
                {k: v for k, v in result.items() if k != "sheets"}, ensure_ascii=False
            ),
            flush=True,
        )
        return result


def _sync_backfill(
    target: dict[str, Any],
    *,
    name: str,
    file_token: str,
    backfill_from: str,
    accurate: int,
    page_size: int,
    force: bool,
    dry_run: bool,
    verify: bool,
) -> dict[str, Any]:
    """从指定周开始逐周回补，每周一次下载→抓取→写列→上传。"""
    with tempfile.TemporaryDirectory(prefix="aba-backfill-") as tmp:
        cwd = Path(tmp)
        probe = download_excel(file_token, Path(EXCEL_FILE_NAME), cwd=cwd)
        probe, converted = ensure_date_format(probe, cwd=cwd)
        if converted and not dry_run:
            # 先把表头格式落盘，避免回补循环里每周重复转换。
            upload_excel(file_token, probe, cwd=cwd)
            print(f"{name}: 已转换为日期表头并上传", flush=True)
        roots = read_roots_from_excel(probe)
        if not roots:
            print(f"{name}: 「{ROOT_SHEET}」没有词根，跳过", flush=True)
            return {"name": name, "skipped": True, "reason": "no_roots"}

        session = _load_session_for_run(None, accurate=accurate)
        weeks = _backfill_weeks(
            session, start_week=backfill_from,
            accurate=accurate, page_size=page_size,
        )
        print(
            f"{name}: 回补 {len(weeks)} 周 "
            f"({week_end_label(*weeks[0])} ~ {week_end_label(*weeks[-1])})，"
            f"词根 {len(roots)} 个",
            flush=True,
        )
        groups = _sheet_groups(roots)
        labels = read_week_labels(probe, groups[0][0])
        done: list[str] = []
        skipped: list[str] = []
        empty: list[str] = []
        failed: list[dict[str, str]] = []

        for index, week in enumerate(weeks, start=1):
            label = week_end_label(*week)
            print(f"  === [{index}/{len(weeks)}] {label} ===", flush=True)
            if not force and all(
                _already_complete(probe, sheet, label, _keys_for_group(roots, indices))
                for sheet, indices in groups
            ):
                print(f"    {label} 已完整，跳过", flush=True)
                skipped.append(label)
                continue
            try:
                merged = _fetch_week(
                    session, roots, week, accurate=accurate, page_size=page_size
                )
            except (AbaAuthError, AbaSessionError):
                raise
            except RuntimeError as error:
                print(f"    {label} 抓取失败: {error}", flush=True)
                failed.append({"week": label, "error": str(error)})
                continue
            if not merged:
                print(f"    {label} 无数据", flush=True)
                empty.append(label)
                continue

            partitioned = _partition_merged(merged, groups)
            updates: dict[str, dict[str, Any]] = {}
            for sheet, sheet_merged in partitioned.items():
                if not sheet_merged:
                    continue
                updates[sheet] = {
                    "label": label,
                    "values": {key: value[0] for key, value in sheet_merged.items()},
                    "terms": {
                        key: (
                            roots[value[1]].text,
                            roots[value[1]].category,
                            value[2],
                        )
                        for key, value in sheet_merged.items()
                    },
                }
            if not updates:
                empty.append(label)
                continue
            if dry_run:
                print(f"    {label} dry-run：将更新 {list(updates)}", flush=True)
                done.append(label)
                continue

            # 每周都基于**最新已上传的文件**继续叠加，避免覆盖上一周结果；
            # 单周失败只跳过本周，不中断整轮回补。
            try:
                current = download_excel_retry(
                    file_token, Path(EXCEL_FILE_NAME), cwd=cwd
                )
                output = cwd / "aba搜索词-new.xlsx"
                apply_week(current, output, updates)
                upload_excel(file_token, output, cwd=cwd)
                probe = download_excel_retry(
                    file_token, Path(EXCEL_FILE_NAME), cwd=cwd
                )
            except Exception as error:  # noqa: BLE001
                print(
                    f"    {label} 写入失败，跳过本周: {str(error)[:150]}",
                    flush=True,
                )
                failed.append({"week": label, "error": str(error)[:200]})
                continue
            done.append(label)
            print(f"    {label} 写入完成", flush=True)

        result = {
            "name": name,
            "mode": "backfill",
            "from": backfill_from,
            "weeks": len(weeks),
            "written": len(done),
            "skipped": len(skipped),
            "empty": len(empty),
            "failed": failed[:5],
            "dry_run": dry_run,
        }
        if verify and done and not dry_run:
            check = cwd / "verify.xlsx"
            download_excel(file_token, check, cwd=cwd)
            result["last_labels"] = read_week_labels(check, groups[0][0])[:3]
        print(f"{name}: 回补结束 " + json.dumps(
            {k: v for k, v in result.items() if k != "failed"}, ensure_ascii=False
        ), flush=True)
        return result


def backfill_new_roots(
    target: dict[str, Any],
    *,
    name: str,
    new_root_texts: Sequence[str],
    from_week: str | None = None,
    accurate: int = DEFAULT_ACCURATE,
    page_size: int = DEFAULT_PAGE_SIZE,
    dry_run: bool = False,
) -> dict[str, Any]:
    """新增词根时，把它们从**年初第一周**补到最近完整周。

    业务规则（2026-11-24）：每次新增词都要从年初第一周开始补历史，
    否则新词只有最近一周、和旧词不可比。

    只抓新词、只合并写入对应周列的缺失值——已有词的排名原样保留，
    因此成本是「新词数 × 周数」，而不是「全部词根 × 周数」。
    """
    file_token = str(target.get("file_token") or "").strip()
    if not file_token:
        raise ExcelSyncError(f"{name}: 缺少 file_token")
    wanted = {normalize_term(t) for t in new_root_texts if str(t or "").strip()}
    if not wanted:
        return {"name": name, "skipped": True, "reason": "no_new_roots"}

    with tempfile.TemporaryDirectory(prefix="aba-newroot-") as tmp:
        cwd = Path(tmp)
        current = download_excel(file_token, Path(EXCEL_FILE_NAME), cwd=cwd)
        current, converted = ensure_date_format(current, cwd=cwd)
        if converted and not dry_run:
            upload_excel(file_token, current, cwd=cwd)
            print(f"{name}: 已转换为日期表头并上传", flush=True)
        all_roots = read_roots_from_excel(current)
        new_roots = [r for r in all_roots if r.key in wanted]
        if not new_roots:
            print(f"{name}: 指定词根不在「{ROOT_SHEET}」里，跳过", flush=True)
            return {"name": name, "skipped": True, "reason": "roots_not_found"}

        session = _load_session_for_run(None, accurate=accurate)
        start = from_week or _year_first_week_label()
        weeks = _backfill_weeks(
            session, start_week=start, accurate=accurate, page_size=page_size,
        )
        groups = _sheet_groups(new_roots)
        print(
            f"{name}: 新增词 {len(new_roots)} 个（{', '.join(r.text for r in new_roots)}），"
            f"回补 {len(weeks)} 周（{week_end_label(*weeks[0])} ~ "
            f"{week_end_label(*weeks[-1])}）",
            flush=True,
        )

        written: list[str] = []
        empty: list[str] = []
        failed: list[dict[str, str]] = []
        for index, week in enumerate(weeks, start=1):
            label = week_end_label(*week)
            print(f"  === [{index}/{len(weeks)}] {label} ===", flush=True)
            try:
                merged = _fetch_week(
                    session, new_roots, week, accurate=accurate, page_size=page_size
                )
            except (AbaAuthError, AbaSessionError):
                raise
            except RuntimeError as error:
                print(f"    抓取失败: {error}", flush=True)
                failed.append({"week": label, "error": str(error)})
                continue
            if not merged:
                print("    无数据", flush=True)
                empty.append(label)
                continue
            partitioned = _partition_merged(merged, groups)
            updates: dict[str, dict[str, Any]] = {}
            for sheet, sheet_merged in partitioned.items():
                if not sheet_merged:
                    continue
                updates[sheet] = {
                    "label": label,
                    "values": {key: value[0] for key, value in sheet_merged.items()},
                    "terms": {
                        key: (
                            new_roots[value[1]].text,
                            new_roots[value[1]].category,
                            value[2],
                        )
                        for key, value in sheet_merged.items()
                    },
                }
            if not updates:
                empty.append(label)
                continue
            if dry_run:
                print(f"    dry-run：将更新 {list(updates)}", flush=True)
                written.append(label)
                continue

            # 每周基于最新文件叠加，避免覆盖上一周刚写入的结果。
            # 单周下载/上传失败**只跳过这一周**，不能让整轮回补退出
            # （2026-11-26 第 42 周飞书 502 导致后 5 周全丢）。
            try:
                latest = download_excel_retry(
                    file_token, Path(EXCEL_FILE_NAME), cwd=cwd
                )
                output = cwd / "aba搜索词-new.xlsx"
                summary = apply_week(latest, output, updates)
                upload_excel(file_token, output, cwd=cwd)
            except Exception as error:  # noqa: BLE001
                print(
                    f"    写入失败，跳过本周（可重跑补齐）: {str(error)[:150]}",
                    flush=True,
                )
                failed.append({"week": label, "error": str(error)[:200]})
                continue
            written.append(label)
            print(
                f"    写入完成 新增列={summary['weeks_added']} "
                f"覆盖列={summary['weeks_replaced']}",
                flush=True,
            )

        result = {
            "name": name,
            "mode": "backfill_new_roots",
            "new_roots": [r.text for r in new_roots],
            "from": start,
            "weeks": len(weeks),
            "written": len(written),
            "empty": len(empty),
            "failed": failed[:5],
            "dry_run": dry_run,
        }
        print(
            f"{name}: 新词回补结束 "
            + json.dumps({k: v for k, v in result.items() if k != "failed"},
                         ensure_ascii=False),
            flush=True,
        )
        return result


def _year_first_week_label() -> str:
    """当年第一个 ABA 周的结束日（年初第一周）。"""
    from lingxing_ads_web import iso_year_weeks

    weeks = iso_year_weeks(date.today().year)
    if not weeks:
        raise ExcelSyncError("当年还没有已结束的 ABA 周")
    return week_end_label(*weeks[0])


def _keys_for_group(roots: Sequence[Root], indices: Sequence[int]) -> list[str]:
    return [roots[index].key for index in indices]


def load_targets(path: Path) -> dict[str, dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not payload:
        raise ExcelSyncError(f"{path} 必须是非空对象: 部门 -> {{file_token, name}}")
    return payload


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="按部门 Excel 维护 ABA 搜索词排名")
    parser.add_argument("--targets-file", type=Path)
    parser.add_argument("--department", help="只跑指定部门")
    parser.add_argument("--week", help="指定周标签（默认自动取最近已发布周）")
    parser.add_argument("--accurate", type=int, default=DEFAULT_ACCURATE)
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--backfill-from",
        help="从该周（如 2026-01-03，取所在 ABA 周）开始逐周回补到最近完整周",
    )
    parser.add_argument(
        "--reorder",
        action="store_true",
        help="只把周列统一为日期表头并从早到晚（最新在最右），不抓取数据",
    )
    args = parser.parse_args(argv)

    path = args.targets_file or Path(
        os.getenv(ENV_TARGETS_FILE) or DEFAULT_TARGETS_PATH
    )
    if not path.exists():
        parser.error(f"缺少目标配置: {path}（或设置 {ENV_TARGETS_FILE}）")
    targets = load_targets(path)
    failures = 0
    # 各部门常填相同词根：同一轮内只向领星请求一次（回补路径不共享）
    cache = None if args.backfill_from or args.reorder else FetchCache()
    ran_any = False
    for name, target in targets.items():
        if args.department and args.department not in name:
            continue
        try:
            if args.reorder:
                reorder_target_workbook(target, name=name, verify=args.verify)
                continue
            ran_any = True
            sync_aba_excel_target(
                target, name=name, report_week=args.week,
                accurate=args.accurate, page_size=args.page_size,
                force=args.force, dry_run=args.dry_run, verify=args.verify,
                backfill_from=args.backfill_from, fetch_cache=cache,
            )
        except (AbaAuthError, AbaSessionError) as error:
            print(f"{name}: 领星登录态不可用: {error}", file=sys.stderr, flush=True)
            failures += 1
        except (AbaSyncError, ExcelSyncError, RuntimeError) as error:
            print(f"{name}: 失败 {type(error).__name__}: {error}", file=sys.stderr, flush=True)
            failures += 1
    if cache is not None and ran_any:
        print(f"抓取缓存汇总: {cache.summary()}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())


# ------------------------------------------------------------------ 周列排序


def _week_sort_key(label: str) -> tuple[int, int, int]:
    """周列标签 → (年, 月, 日)，用于按时间排序。"""
    import re as _re

    match = _re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", str(label or ""))
    if not match:
        raise ExcelSyncError(f"无法解析周列标签: {label!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def reorder_week_columns(source: Path, target: Path) -> dict[str, Any]:
    """把所有品类子表统一为「日期表头、从早到晚」，数据整行跟随。

    - `搜索词` 页原样保留（业务手工维护，不能动）；
    - 上一轮「第N期」文件按「期号对照」还原日期，并删除该隐藏页；
    - 旧日期文件（含“最新在最左”的降序）按日期升序重排；
    - 只重排**表头与数据列的顺序**，不改任何单元格的值；
    - 解析不出日期的列直接报错，拒绝猜测顺序。
    """
    summary = apply_week(source, target, {})
    info = validate_date_workbook(target)
    return {
        "changed": bool(summary.get("converted") or summary.get("reordered")),
        "converted": summary.get("converted", False),
        "reordered": summary.get("reordered", False),
        "weeks": info["weeks"],
        "first": info["first"],
        "last": info["last"],
        "sheets": summary["sheets"],
    }


def reorder_target_workbook(
    target: dict[str, Any], *, name: str, verify: bool = False
) -> dict[str, Any]:
    """下载 → 统一为日期升序 → 上传 → 回读校验（已是目标格式则不上传）。"""
    file_token = str(target.get("file_token") or "").strip()
    if not file_token:
        raise ExcelSyncError(f"{name}: 缺少 file_token")
    with tempfile.TemporaryDirectory(prefix="aba-reorder-") as tmp:
        cwd = Path(tmp)
        current = download_excel_retry(file_token, Path(EXCEL_FILE_NAME), cwd=cwd)
        if is_date_format(current):
            info = validate_date_workbook(current)
            print(
                f"{name}: 已是日期表头、从早到晚，无需重排 "
                f"({info['weeks']} 周，{info['first']} ~ {info['last']})",
                flush=True,
            )
            return {"name": name, "changed": False, "skipped": True, **info}
        output = cwd / "aba搜索词-reordered.xlsx"
        summary = reorder_week_columns(current, output)
        upload_excel(file_token, output, cwd=cwd)
        result = {"name": name, **summary, "md5": _md5(output)}
        if verify:
            check = cwd / "verify.xlsx"
            download_excel_retry(file_token, check, cwd=cwd)
            if _md5(check) != result["md5"]:
                raise ExcelSyncError(f"{name}: 回读 md5 与上传文件不一致")
            result["verified"] = True
        print(
            f"{name}: 已统一为日期表头、从早到晚 "
            + json.dumps(
                {
                    "weeks": summary["weeks"],
                    "first": summary["first"],
                    "last": summary["last"],
                    "sheets": summary["sheets"],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return result
