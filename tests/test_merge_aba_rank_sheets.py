from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import merge_aba_rank_sheets as merge_mod  # noqa: E402
from merge_aba_rank_sheets import (  # noqa: E402
    _check_headers,
    _rank_value,
    _week_key,
    merge,
)
from migrate_aba_rank_sheets import MigrationError  # noqa: E402


class WeekKeyTest(unittest.TestCase):
    def test_parses_week_label(self) -> None:
        self.assertEqual(_week_key("2026年第1周"), (2026, 1))
        self.assertEqual(_week_key(" 2026年第43周 "), (2026, 43))

    def test_rejects_unknown_label(self) -> None:
        with self.assertRaises(MigrationError):
            _week_key("2026.10.18-10.24")


class RankValueTest(unittest.TestCase):
    def test_converts_numbers(self) -> None:
        self.assertEqual(_rank_value("1,234"), 1234)
        self.assertEqual(_rank_value(""), "")
        self.assertEqual(_rank_value(" — "), "—")


class CheckHeadersTest(unittest.TestCase):
    HEADER = ["词根", "品类", "搜索词", "2026年第1周", "2026年第2周"]

    def test_identical_headers_union(self) -> None:
        header, maps, widths = _check_headers(
            {"排名表-swim": list(self.HEADER), "排名表-其他": list(self.HEADER)}
        )
        self.assertEqual(header, self.HEADER)
        self.assertEqual(maps["排名表-swim"], [3, 4])
        self.assertEqual(widths["排名表-swim"], 5)

    def test_shorter_header_is_allowed_with_none_mapping(self) -> None:
        header, maps, widths = _check_headers(
            {"排名表-swim": list(self.HEADER), "排名表-其他": self.HEADER[:4]}
        )
        self.assertEqual(header, self.HEADER)
        self.assertEqual(maps["排名表-其他"], [3, None])
        self.assertEqual(widths["排名表-其他"], 4)

    def test_missing_key_columns_raise(self) -> None:
        with self.assertRaises(MigrationError):
            _check_headers({"ranking": ["root", "category", "term", "2026年第1周"]})

    def test_disordered_weeks_raise(self) -> None:
        with self.assertRaises(MigrationError):
            _check_headers(
                {
                    "排名表-swim": [
                        "词根", "品类", "搜索词", "2026年第2周", "2026年第1周",
                    ]
                }
            )

    def test_gap_in_week_columns_raises(self) -> None:
        with self.assertRaises(MigrationError):
            _check_headers(
                {
                    "排名表-swim": [
                        "词根", "品类", "搜索词", "2026年第1周", "", "2026年第3周",
                    ]
                }
            )


class MergeFlowTest(unittest.TestCase):
    HEADER = ["词根", "品类", "搜索词", "2026年第1周"]

    def _workbook(self, _token, *, identity="bot"):
        return {
            "排名表-swim": {"sheet_name": "排名表-swim"},
            "排名表-其他": {"sheet_name": "排名表-其他"},
        }

    def test_dry_run_reports_plan_without_writes(self) -> None:
        def fake_read_sheet_rows(_token, sheet, *, identity, source_width, column_map):
            self.assertEqual(source_width, 4)
            self.assertEqual(column_map, [3])
            if sheet == "排名表-swim":
                return [["swim", "泳衣", "swimsuit", 10]]
            return [["bikini", "泳衣", "bikini for women", 20]]

        with patch.object(
            merge_mod, "_workbook_sheets", side_effect=self._workbook
        ), patch.object(
            merge_mod,
            "_read_header",
            side_effect=lambda _token, sheet, *, identity: (
                list(self.HEADER), 50_000, 60
            ),
        ), patch.object(
            merge_mod,
            "_read_sheet_rows",
            side_effect=fake_read_sheet_rows,
        ), patch.object(
            merge_mod,
            "run_lark",
            side_effect=AssertionError("dry-run 不应写飞书"),
        ):
            summary = merge(
                spreadsheet_token="token",
                sheets=["排名表-swim", "排名表-其他"],
                dry_run=True,
            )

        self.assertEqual(summary["total_rows"], 2)
        self.assertEqual(summary["columns"], 4)
        self.assertEqual(
            summary["sheets"], {"排名表-swim": 1, "排名表-其他": 1}
        )
        self.assertTrue(summary["dry_run"])

    def test_existing_target_sheet_raises(self) -> None:
        with patch.object(
            merge_mod,
            "_workbook_sheets",
            return_value={"排名表": {"sheet_name": "排名表"}},
        ):
            with self.assertRaises(MigrationError):
                merge(spreadsheet_token="token", sheets=["排名表-swim"])

    def test_missing_source_sheet_raises(self) -> None:
        with patch.object(
            merge_mod,
            "_workbook_sheets",
            side_effect=self._workbook,
        ):
            with self.assertRaises(MigrationError):
                merge(spreadsheet_token="token", sheets=["排名表-bikini"])


if __name__ == "__main__":
    unittest.main()
