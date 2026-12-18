"""ABA 部门 Excel 单文件模式的读写约束（2026-11-20 / 2026-12-14）。

锁住这些不能退让的边界：
1. 「搜索词」页只读——脚本绝不改写业务填的词根；
2. 品类页周列是**周结束日日期**（如 `2026年12月5日`），从早到晚，
   最新一期在最右；
3. 上一轮「第1期…第N期」+「期号对照」文件会被自动还原成日期并删除该页，
   旧日期文件（“最新在最左”）会被重排为升序；
4. 重抓同一周时，抓取缺失的搜索词不会被清空成空值（保留已有排名）；
5. 回补更早/中间周时，按日期插入，后面的数据列整体右移，不会串列；
6. 幂等、不猜无法解析的表头，重复周直接拒绝。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import sync_aba_excel_workbook as module  # noqa: E402


def _build_sample(path: Path, *, week_header: str = "2026年11月7日") -> None:
    workbook = Workbook()
    roots = workbook.active
    roots.title = "搜索词"
    roots.append(["词根", "品类"])
    roots.append(["bathing suit", "泳衣"])
    roots.append(["dress", "连衣裙"])
    swim = workbook.create_sheet("泳衣")
    swim.append(["词根", "品类", "搜索词", week_header])
    swim.append(["bathing suit", "泳衣", "swim cap", 10])
    swim.append(["bathing suit", "泳衣", "old term", 99])
    workbook.save(path)


def _build_date_sample(
    path: Path,
    *,
    weeks: tuple[str, ...] = ("2026年11月7日", "2026年11月14日"),
) -> None:
    """目标格式：日期表头，从早到晚（最新在最右）。"""
    workbook = Workbook()
    roots = workbook.active
    roots.title = "搜索词"
    roots.append(["词根", "品类"])
    roots.append(["bathing suit", "泳衣"])
    roots.append(["dress", "连衣裙"])

    swim = workbook.create_sheet("泳衣")
    swim.append(["词根", "品类", "搜索词", *weeks])
    swim.append(["bathing suit", "泳衣", "swim cap", 10, 11][: 3 + len(weeks)])
    swim.append(["bathing suit", "泳衣", "old term", 99, None][: 3 + len(weeks)])

    dress = workbook.create_sheet("连衣裙")
    dress.append(["词根", "品类", "搜索词", *weeks])
    dress.append(["dress", "连衣裙", "$10 dress", 7, 8][: 3 + len(weeks)])
    workbook.save(path)


def _build_period_sample(
    path: Path,
    *,
    weeks: tuple[str, ...] = ("2026-11-21", "2026-11-28"),
    hidden: bool = True,
) -> None:
    """上一轮格式：「第N期」表头 + 隐藏「期号对照」页。"""
    workbook = Workbook()
    roots = workbook.active
    roots.title = "搜索词"
    roots.append(["词根", "品类"])
    roots.append(["bathing suit", "泳衣"])
    roots.append(["dress", "连衣裙"])
    labels = [f"第{index}期" for index in range(1, len(weeks) + 1)]

    swim = workbook.create_sheet("泳衣")
    swim.append(["词根", "品类", "搜索词", *labels])
    swim.append(["bathing suit", "泳衣", "swim cap", 10, 11])
    swim.append(["bathing suit", "泳衣", "old term", 99, None])

    dress = workbook.create_sheet("连衣裙")
    dress.append(["词根", "品类", "搜索词", *labels])
    dress.append(["dress", "连衣裙", "$10 dress", 7, 8])

    mapping = workbook.create_sheet("期号对照")
    mapping.append(["期号", "周结束日"])
    for label, week in zip(labels, weeks):
        mapping.append([label, week])
    mapping.sheet_state = "hidden" if hidden else "visible"
    workbook.save(path)


def _build_legacy_descending(path: Path) -> None:
    """迁移前的旧日期表头：最新在最左（降序）。"""
    workbook = Workbook()
    roots = workbook.active
    roots.title = "搜索词"
    roots.append(["词根", "品类"])
    roots.append(["bathing suit", "泳衣"])
    roots.append(["dress", "连衣裙"])

    swim = workbook.create_sheet("泳衣")
    swim.append([
        "词根", "品类", "搜索词",
        "2026年11月28日", "2026年11月21日",
    ])
    swim.append(["bathing suit", "泳衣", "swim cap", 20, 10])
    swim.append(["bathing suit", "泳衣", "old term", 29, 19])

    dress = workbook.create_sheet("连衣裙")
    dress.append([
        "词根", "品类", "搜索词",
        "2026年11月28日", "2026年11月21日",
    ])
    dress.append(["dress", "连衣裙", "$10 dress", 8, 7])
    workbook.save(path)


def _header(path: Path, sheet: str) -> list[str]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        return [
            value
            for value in next(
                workbook[sheet].iter_rows(max_row=1, values_only=True), ()
            )
        ]
    finally:
        workbook.close()


def _rows(path: Path, sheet: str) -> list[tuple]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        return [tuple(row) for row in workbook[sheet].iter_rows(values_only=True)]
    finally:
        workbook.close()


def _tail(row: tuple, start: int, count: int) -> tuple:
    """读取行尾固定数量列；openpyxl 会省略行尾空单元格，这里补 None。"""
    values = list(row[start:start + count])
    values += [None] * (count - len(values))
    return tuple(values)


class ReadRootsTest(unittest.TestCase):
    def test_reads_roots_and_categories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            _build_sample(path)
            roots = module.read_roots_from_excel(path)
            self.assertEqual([r.text for r in roots], ["bathing suit", "dress"])
            self.assertEqual([r.category for r in roots], ["泳衣", "连衣裙"])

    def test_category_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            _build_sample(path)
            roots = module.read_roots_from_excel(path, category="泳衣")
            self.assertEqual([r.text for r in roots], ["bathing suit"])


class AlreadyCompleteTest(unittest.TestCase):
    """`_already_complete` 按第 1 列「词根」判定，而不是第 3 列「搜索词」。

    调用方传入的是词根归一化 key，词根不一定进入搜索词榜（只有长尾词命中），
    因此必须对每个词根看它自己的行有没有该周的值。周列按**日期**定位。
    """

    LABEL = "2026年11月7日"

    def _build(
        self,
        path: Path,
        rows: list[list],
        *,
        header: list[str] | None = None,
    ) -> None:
        workbook = Workbook()
        roots = workbook.active
        roots.title = "搜索词"
        roots.append(["词根", "品类"])
        roots.append(["bathing suit", "泳衣"])
        roots.append(["dress", "连衣裙"])
        swim = workbook.create_sheet("泳衣")
        swim.append(header or ["词根", "品类", "搜索词", self.LABEL])
        for row in rows:
            swim.append(row)
        workbook.save(path)

    def _complete(self, path: Path, keys: list[str], label: str | None = None) -> bool:
        return module._already_complete(
            path, "泳衣", label or self.LABEL, keys
        )

    def test_root_with_value_wins_over_empty_rows(self) -> None:
        """同一词根多行，只要任一行该周有值即为有值。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            self._build(
                path,
                [
                    ["bathing suit", "泳衣", "swim cap", None],
                    ["bathing suit", "泳衣", "old term", 12],
                ],
            )
            self.assertTrue(self._complete(path, ["bathing suit"]))

    def test_root_all_rows_empty_is_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            self._build(
                path,
                [
                    ["dress", "连衣裙", "$10 dress", None],
                    ["dress", "连衣裙", "old term", None],
                ],
            )
            self.assertFalse(self._complete(path, ["dress"]))

    def test_short_row_counts_as_no_value(self) -> None:
        """行长度不足周列时按无值处理。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            self._build(path, [["dress", "连衣裙"]])
            self.assertFalse(self._complete(path, ["dress"]))

    def test_root_only_present_as_search_term_is_incomplete(self) -> None:
        """词根只作为搜索词出现、没有对应词根行 → False。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            self._build(path, [["bathing suit", "泳衣", "dress", 5]])
            self.assertFalse(self._complete(path, ["dress"]))

    def test_missing_week_column_is_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            self._build(
                path,
                [["bathing suit", "泳衣", "swim cap", 5]],
                header=["词根", "品类", "搜索词", "2026年10月31日"],
            )
            self.assertFalse(self._complete(path, ["bathing suit"]))

    def test_complete_table_returns_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            self._build(
                path,
                [
                    ["bathing suit", "泳衣", "swim cap", 10],
                    ["bathing suit", "泳衣", "old term", None],
                    ["dress", "连衣裙", "$10 dress", 42],
                ],
            )
            self.assertTrue(self._complete(path, ["bathing suit", "dress"]))

    def test_iso_label_matches_chinese_date_column(self) -> None:
        """调用方传 ISO 周结束日也能匹配中文日期表头。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            _build_date_sample(path)
            self.assertTrue(
                module._already_complete(path, "泳衣", "2026-11-14", ["bathing suit"])
            )
            self.assertFalse(
                module._already_complete(path, "泳衣", "2026-12-05", ["bathing suit"])
            )

    def test_period_format_maps_week_end_to_column(self) -> None:
        """上一轮「第N期」文件：周结束日先映射到期号，再查对应列。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.xlsx"
            _build_period_sample(path)
            self.assertTrue(
                module._already_complete(
                    path, "泳衣", "2026-11-21", ["bathing suit"]
                )
            )
            self.assertFalse(
                module._already_complete(
                    path, "泳衣", "2026-12-05", ["bathing suit"]
                )
            )
            self.assertFalse(
                module._already_complete(path, "泳衣", "2026-11-21", ["dress"])
            )


class ApplyWeekTest(unittest.TestCase):
    def _updates(self, label: str = "2026年11月14日") -> dict:
        return {
            "泳衣": {
                "label": label,
                "values": {"swim cap": 5, "brand new term": 77},
                "terms": {
                    "swim cap": ("bathing suit", "泳衣", "swim cap"),
                    "brand new term": ("bathing suit", "泳衣", "brand new term"),
                },
            },
            "连衣裙": {
                "label": label,
                "values": {"$10 dress": 42},
                "terms": {"$10 dress": ("dress", "连衣裙", "$10 dress")},
            },
        }

    def test_legacy_converted_and_new_week_is_rightmost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_sample(source)
            summary = module.apply_week(source, target, self._updates())

            self.assertEqual(
                _header(target, "泳衣"),
                ["词根", "品类", "搜索词", "2026年11月7日", "2026年11月14日"],
            )
            self.assertEqual(summary["weeks"], ["2026-11-07", "2026-11-14"])
            rows = _rows(target, "泳衣")
            by_term = {row[2]: row for row in rows[1:]}
            self.assertEqual(_tail(by_term["swim cap"], 3, 2), (10, 5))
            self.assertEqual(_tail(by_term["old term"], 3, 2), (99, None))
            self.assertEqual(_tail(by_term["brand new term"], 3, 2), (None, 77))
            self.assertTrue(module.is_date_format(target))
            self.assertEqual(
                module.workbook_weeks(target),
                [date(2026, 11, 7), date(2026, 11, 14)],
            )

    def test_new_week_appends_at_rightmost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_date_sample(source)
            summary = module.apply_week(
                source,
                target,
                {
                    "泳衣": {
                        "week_end": "2026-12-05",
                        "values": {"brand new term": 77},
                        "terms": {
                            "brand new term": ("bathing suit", "泳衣", "brand new term")
                        },
                    }
                },
            )
            self.assertFalse(summary["inserted_middle"])
            expected = [
                "词根", "品类", "搜索词",
                "2026年11月7日", "2026年11月14日", "2026年12月5日",
            ]
            self.assertEqual(_header(target, "泳衣"), expected)
            self.assertEqual(_header(target, "连衣裙"), expected)
            by_term = {row[2]: row for row in _rows(target, "泳衣")[1:]}
            self.assertEqual(_tail(by_term["swim cap"], 3, 3), (10, 11, None))
            self.assertEqual(_tail(by_term["brand new term"], 3, 3), (None, None, 77))
            self.assertEqual(module.workbook_weeks(target)[-1], date(2026, 12, 5))

    def test_middle_backfill_inserts_and_moves_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_date_sample(
                source, weeks=("2026年11月21日", "2026年11月28日")
            )
            summary = module.apply_week(
                source,
                target,
                {
                    "泳衣": {
                        "week_end": "2026-11-14",
                        "values": {"swim cap": 5},
                        "terms": {"swim cap": ("bathing suit", "泳衣", "swim cap")},
                    }
                },
            )
            self.assertTrue(summary["inserted_middle"])
            expected = [
                "词根", "品类", "搜索词",
                "2026年11月14日", "2026年11月21日", "2026年11月28日",
            ]
            self.assertEqual(_header(target, "泳衣"), expected)
            self.assertEqual(_header(target, "连衣裙"), expected)
            self.assertEqual(
                module.workbook_weeks(target),
                [date(2026, 11, 14), date(2026, 11, 21), date(2026, 11, 28)],
            )
            swim = {row[2]: row for row in _rows(target, "泳衣")[1:]}
            self.assertEqual(_tail(swim["swim cap"], 3, 3), (5, 10, 11))
            self.assertEqual(_tail(swim["old term"], 3, 3), (None, 99, None))
            dress = {row[2]: row for row in _rows(target, "连衣裙")[1:]}
            self.assertEqual(_tail(dress["$10 dress"], 3, 3), (None, 7, 8))

    def test_period_format_is_converted_to_dates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_period_sample(source)
            summary = module.apply_week(
                source,
                target,
                {
                    "泳衣": {
                        "week_end": "2026-12-05",
                        "values": {"brand new term": 77},
                        "terms": {
                            "brand new term": ("bathing suit", "泳衣", "brand new term")
                        },
                    }
                },
            )
            self.assertTrue(summary["converted"])
            self.assertFalse(summary["inserted_middle"])
            expected = [
                "词根", "品类", "搜索词",
                "2026年11月21日", "2026年11月28日", "2026年12月5日",
            ]
            self.assertEqual(_header(target, "泳衣"), expected)
            self.assertNotIn("期号对照", load_workbook(target, read_only=True).sheetnames)
            by_term = {row[2]: row for row in _rows(target, "泳衣")[1:]}
            self.assertEqual(_tail(by_term["swim cap"], 3, 3), (10, 11, None))
            self.assertEqual(_tail(by_term["brand new term"], 3, 3), (None, None, 77))

    def test_legacy_descending_is_reordered_to_ascending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_legacy_descending(source)
            summary = module.apply_week(
                source,
                target,
                {
                    "泳衣": {
                        "week_end": "2026-12-05",
                        "values": {"swim cap": 30},
                        "terms": {"swim cap": ("bathing suit", "泳衣", "swim cap")},
                    }
                },
            )
            self.assertTrue(summary["reordered"])
            expected = [
                "词根", "品类", "搜索词",
                "2026年11月21日", "2026年11月28日", "2026年12月5日",
            ]
            self.assertEqual(_header(target, "泳衣"), expected)
            swim = {row[2]: row for row in _rows(target, "泳衣")[1:]}
            self.assertEqual(_tail(swim["swim cap"], 3, 3), (10, 20, 30))
            self.assertEqual(_tail(swim["old term"], 3, 3), (19, 29, None))
            dress = {row[2]: row for row in _rows(target, "连衣裙")[1:]}
            self.assertEqual(_tail(dress["$10 dress"], 3, 3), (7, 8, None))

    def test_missing_category_sheet_is_created_with_full_date_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_sample(source)
            module.apply_week(source, target, self._updates())
            self.assertEqual(
                _header(target, "连衣裙"),
                ["词根", "品类", "搜索词", "2026年11月7日", "2026年11月14日"],
            )
            rows = _rows(target, "连衣裙")
            self.assertEqual(rows[1][2:], ("$10 dress", None, 42))

    def test_roots_sheet_is_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_sample(source)
            module.apply_week(source, target, self._updates())
            self.assertEqual(
                [list(row) for row in _rows(target, "搜索词")],
                [["词根", "品类"], ["bathing suit", "泳衣"], ["dress", "连衣裙"]],
            )

    def test_rerun_same_week_keeps_existing_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_sample(source)
            # 只抓到 swim cap，old term 本轮缺失
            updates = {
                "泳衣": {
                    "label": "2026年11月7日",
                    "values": {"swim cap": 5},
                    "terms": {"swim cap": ("bathing suit", "泳衣", "swim cap")},
                }
            }
            summary = module.apply_week(source, target, updates)
            self.assertEqual(summary["weeks_replaced"], ["泳衣:2026-11-07"])
            by_term = {row[2]: row for row in _rows(target, "泳衣")[1:]}
            self.assertEqual(by_term["swim cap"][3], 5)
            self.assertEqual(by_term["old term"][3], 99)

    def test_rerun_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            first = Path(tmp) / "out1.xlsx"
            second = Path(tmp) / "out2.xlsx"
            _build_sample(source)
            updates = self._updates()
            module.apply_week(source, first, updates)
            module.apply_week(first, second, updates)
            self.assertEqual(len(_rows(second, "泳衣")), 4)  # 表头 + 2 原有 + 1 新增
            self.assertEqual(_header(first, "泳衣"), _header(second, "泳衣"))
            self.assertEqual(_rows(first, "泳衣"), _rows(second, "泳衣"))

    def test_backfill_survives_single_week_failure(self) -> None:
        """单周飞书 5xx 只能跳过该周，不能让整轮回补退出（2026-11-26 事故）。"""
        source = (SCRIPTS / "sync_aba_excel_workbook.py").read_text(encoding="utf-8")
        self.assertIn("def download_excel_retry(", source)
        self.assertIn("写入失败，跳过本周", source)
        self.assertIn('failed.append({"week": label, "error": str(error)[:200]})', source)

    def test_download_retry_has_backoff(self) -> None:
        source = (SCRIPTS / "sync_aba_excel_workbook.py").read_text(encoding="utf-8")
        self.assertIn("delays = (10, 30, 60, 120)", source)


class ConversionTest(unittest.TestCase):
    def test_period_conversion_removes_mapping_and_keeps_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_period_sample(source)
            result = module.convert_to_date_format(source, target)
            self.assertTrue(result["changed"])
            self.assertTrue(result["converted"])
            self.assertEqual(result["weeks"], 2)
            self.assertEqual(result["first"], "2026-11-21")
            self.assertEqual(result["last"], "2026-11-28")
            self.assertEqual(
                _header(target, "泳衣"),
                ["词根", "品类", "搜索词", "2026年11月21日", "2026年11月28日"],
            )
            self.assertIsNone(module.read_period_map(target))
            self.assertTrue(module.is_date_format(target))
            module.validate_date_workbook(target)
            module.compare_roots_sheet(source, target)
            module.compare_category_values(source, target)

    def test_legacy_descending_conversion_ascending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_legacy_descending(source)
            result = module.convert_to_date_format(source, target)
            self.assertTrue(result["changed"])
            self.assertTrue(result["reordered"])
            self.assertEqual(
                _header(target, "泳衣"),
                ["词根", "品类", "搜索词", "2026年11月21日", "2026年11月28日"],
            )
            swim = {row[2]: row for row in _rows(target, "泳衣")[1:]}
            self.assertEqual(_tail(swim["swim cap"], 3, 2), (10, 20))
            module.compare_category_values(source, target)

    def test_conversion_is_idempotent_and_does_not_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            first = Path(tmp) / "out1.xlsx"
            second = Path(tmp) / "out2.xlsx"
            _build_period_sample(source)
            module.convert_to_date_format(source, first)
            result = module.convert_to_date_format(first, second)
            self.assertFalse(result["changed"])
            self.assertFalse(second.exists())

    def test_visible_mapping_is_converted_and_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_period_sample(source, hidden=False)
            self.assertFalse(module.is_date_format(source))
            result = module.convert_to_date_format(source, target)
            self.assertTrue(result["changed"])
            self.assertIsNone(module.read_period_map(target))

    def test_unparseable_header_raises_without_guessing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_sample(source, week_header="第45周")
            with self.assertRaises(module.ExcelSyncError):
                module.convert_to_date_format(source, target)

    def test_duplicate_week_columns_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            workbook = Workbook()
            workbook.active.title = "搜索词"
            workbook.active.append(["词根", "品类"])
            sheet = workbook.create_sheet("泳衣")
            sheet.append([
                "词根", "品类", "搜索词", "2026年11月21日", "2026年11月21日",
            ])
            workbook.save(source)
            with self.assertRaises(module.ExcelSyncError):
                module.convert_to_date_format(source, target)

    def test_broken_period_mapping_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "in.xlsx"
            workbook = Workbook()
            workbook.active.title = "搜索词"
            workbook.active.append(["词根", "品类"])
            sheet = workbook.create_sheet("泳衣")
            sheet.append(["词根", "品类", "搜索词", "第1期", "第3期"])
            mapping = workbook.create_sheet("期号对照")
            mapping.append(["期号", "周结束日"])
            mapping.append(["第1期", "2026-11-21"])
            mapping.append(["第3期", "2026-11-28"])
            mapping.sheet_state = "hidden"
            workbook.save(path)
            with self.assertRaises(module.ExcelSyncError):
                module.read_period_map(path)

    def test_reorder_keeps_date_order_and_drops_mapping_sheet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in.xlsx"
            target = Path(tmp) / "out.xlsx"
            _build_period_sample(source)
            result = module.reorder_week_columns(source, target)
            self.assertTrue(result["changed"])
            self.assertEqual(
                _header(target, "泳衣"),
                ["词根", "品类", "搜索词", "2026年11月21日", "2026年11月28日"],
            )
            self.assertIsNone(module.read_period_map(target))


class LegacyReorderTest(unittest.TestCase):
    def test_reorder_sorts_oldest_first_and_moves_data(self) -> None:
        """旧格式周列按日期升序重排，数据整行跟随；搜索词页不动。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.xlsx"
            out = Path(tmp) / "out.xlsx"
            workbook = Workbook()
            roots = workbook.active
            roots.title = "搜索词"
            roots.append(["词根", "品类"])
            roots.append(["dress", "连衣裙"])
            sheet = workbook.create_sheet("连衣裙")
            sheet.append([
                "词根", "品类", "搜索词",
                "2026年11月1日", "2026年10月4日", "2026年11月22日",
            ])
            sheet.append(["dress", "连衣裙", "$10 dress", 11, 10, 22])
            sheet.append(["dress", "连衣裙", "old term", 1, 4, 2])
            workbook.save(src)

            module.reorder_week_columns(src, out)
            result = load_workbook(out, read_only=True)
            try:
                rows = list(result["连衣裙"].iter_rows(values_only=True))
                self.assertEqual(
                    list(rows[0]),
                    ["词根", "品类", "搜索词",
                     "2026年10月4日", "2026年11月1日", "2026年11月22日"],
                )
                self.assertEqual(list(rows[1])[3:], [10, 11, 22])
                self.assertEqual(list(rows[2])[3:], [4, 1, 2])
                self.assertEqual(
                    [list(r) for r in result["搜索词"].iter_rows(values_only=True)],
                    [["词根", "品类"], ["dress", "连衣裙"]],
                )
            finally:
                result.close()

    def test_reorder_rejects_bad_label(self) -> None:
        """解析不出日期的列必须报错，不能猜顺序。"""
        self.assertEqual(module._week_sort_key("2026年11月22日"), (2026, 11, 22))
        with self.assertRaises(module.ExcelSyncError):
            module._week_sort_key("第45周")


if __name__ == "__main__":
    unittest.main()
