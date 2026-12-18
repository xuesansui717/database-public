from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import migrate_aba_rank_sheets as migrate  # noqa: E402
from sync_feishu_aba_search_terms import Root  # noqa: E402


class WeekColumnsTest(unittest.TestCase):
    HEADER = [
        "词根", "品类", "搜索词",
        "2026年第43周",
        "2026年第1周", "2026年第2周", "2026年第3周",
    ]

    def test_excludes_disordered_week(self) -> None:
        self.assertEqual(
            migrate._week_columns(self.HEADER, {"2026年第43周"}),
            [0, 1, 2, 4, 5, 6],
        )

    def test_disordered_week_without_exclude_raises(self) -> None:
        with self.assertRaises(migrate.MigrationError):
            migrate._week_columns(self.HEADER, set())

    def test_unknown_label_raises(self) -> None:
        header = ["词根", "品类", "搜索词", "第1周"]
        with self.assertRaises(migrate.MigrationError):
            migrate._week_columns(header, set())

    def test_no_week_columns_raises(self) -> None:
        with self.assertRaises(migrate.MigrationError):
            migrate._week_columns(["词根", "品类", "搜索词"], set())


class RankValueTest(unittest.TestCase):
    def test_parses_int_and_blank(self) -> None:
        self.assertEqual(migrate._rank_value(" 1,234 "), 1234)
        self.assertEqual(migrate._rank_value(""), "")
        self.assertEqual(migrate._rank_value("n/a"), "n/a")


class BuildPlanTest(unittest.TestCase):
    ROOTS = (Root("swim", "泳衣"), Root("bikini", "泳衣"))
    GROUPS = [("排名表-swim", [0]), ("排名表-其他", [1])]
    KEPT = [0, 1, 2, 4, 5]

    def test_routes_rows_and_keeps_ranks(self) -> None:
        rows = [
            # 第 4 列（下标 3）是待排除的错位周，不参与迁移
            (2, ["swim", "泳衣", "swimsuit", "999", "40", "41"]),
            (3, ["bikini", "泳衣", "bikini for women", "999", "8", ""]),
            (4, ["legacy root", "泳衣", "legacy term", "999", "9", "10"]),
            (5, ["swim", "泳衣", ""]),
        ]
        plan, unknown = migrate._build_plan(
            iter(rows), list(self.ROOTS), self.GROUPS, self.KEPT
        )
        self.assertEqual(unknown, 1)
        self.assertEqual(
            plan["排名表-swim"],
            [["swim", "泳衣", "swimsuit", 40, 41]],
        )
        self.assertEqual(
            plan["排名表-其他"],
            [
                ["bikini", "泳衣", "bikini for women", 8, ""],
                ["legacy root", "泳衣", "legacy term", 9, 10],
            ],
        )

    def test_short_rows_are_padded(self) -> None:
        rows = [(2, ["swim", "泳衣", "swimsuit"])]
        plan, _unknown = migrate._build_plan(
            iter(rows), list(self.ROOTS), self.GROUPS, self.KEPT
        )
        self.assertEqual(plan["排名表-swim"][0], ["swim", "泳衣", "swimsuit", "", ""])


if __name__ == "__main__":
    unittest.main()
