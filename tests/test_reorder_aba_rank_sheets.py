from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import reorder_aba_rank_sheets as reorder_mod  # noqa: E402
from migrate_aba_rank_sheets import MigrationError  # noqa: E402


class LayoutTest(unittest.TestCase):
    def test_valid_header(self) -> None:
        labels, keys, last = reorder_mod._layout(
            ["词根", "品类", "搜索词", "2026年第1周", "2026年第2周", ""]
        )
        self.assertEqual(labels, ["2026年第1周", "2026年第2周"])
        self.assertEqual(keys, [(2026, 1), (2026, 2)])
        self.assertEqual(last, 4)

    def test_bad_key_columns_raise(self) -> None:
        with self.assertRaises(MigrationError):
            reorder_mod._layout(["词", "品类", "搜索词", "2026年第1周"])

    def test_gap_raises(self) -> None:
        with self.assertRaises(MigrationError):
            reorder_mod._layout(
                ["词根", "品类", "搜索词", "2026年第1周", "", "2026年第3周"]
            )

    def test_unordered_raises(self) -> None:
        with self.assertRaises(MigrationError):
            reorder_mod._layout(
                ["词根", "品类", "搜索词", "2026年第2周", "2026年第1周"]
            )

    def test_no_week_columns_raises(self) -> None:
        with self.assertRaises(MigrationError):
            reorder_mod._layout(["词根", "品类", "搜索词"])


class ReorderRowsTest(unittest.TestCase):
    ROWS = [
        ["swim", "泳衣", "swimsuit", 40, 30, 20],
        ["swim", "泳衣", "swim dress", "", "", ""],
        ["swim", "泳衣", "tankini", 8, "", 5],
    ]

    def test_reverses_week_values(self) -> None:
        rows, dropped = reorder_mod._reorder_rows(
            self.ROWS, 3, [2, 1, 0], drop_empty=False
        )
        self.assertEqual(dropped, 0)
        self.assertEqual(rows[0], ["swim", "泳衣", "swimsuit", 20, 30, 40])
        self.assertEqual(rows[2], ["swim", "泳衣", "tankini", 5, "", 8])

    def test_drop_empty_rows(self) -> None:
        rows, dropped = reorder_mod._reorder_rows(
            self.ROWS, 3, [2, 1, 0], drop_empty=True
        )
        self.assertEqual(dropped, 1)
        self.assertEqual([row[2] for row in rows], ["swimsuit", "tankini"])

    def test_short_rows_are_padded(self) -> None:
        rows, _dropped = reorder_mod._reorder_rows(
            [["swim", "泳衣", "swimsuit", 40]], 3, [2, 1, 0], drop_empty=False
        )
        self.assertEqual(rows[0], ["swim", "泳衣", "swimsuit", "", "", 40])


class ReorderFlowTest(unittest.TestCase):
    def _run(self, *, dry_run: bool = True, drop_empty_rows: bool = False):
        patches = (
            patch.object(
                reorder_mod,
                "_workbook_sheets",
                return_value={"排名表": {}, "搜索词": {}},
            ),
            patch.object(
                reorder_mod,
                "_read_source",
                return_value=(
                    ["2026年第1周", "2026年第2周"],
                    [
                        ["swim", "泳衣", "swimsuit", 40, 30],
                        ["swim", "泳衣", "tankini", "", ""],
                    ],
                ),
            ),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return reorder_mod.reorder(
            spreadsheet_token="token",
            dry_run=dry_run,
            drop_empty_rows=drop_empty_rows,
        )

    def test_dry_run_plan(self) -> None:
        summary = self._run(drop_empty_rows=True)
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["rows_read"], 2)
        self.assertEqual(summary["rows_written"], 1)
        self.assertEqual(summary["dropped_empty_rows"], 1)
        self.assertEqual(summary["weeks"], {
            "newest": "2026年第2周",
            "oldest": "2026年第1周",
        })
        self.assertEqual(summary["columns"], 5)

    def test_existing_rebuild_sheet_raises(self) -> None:
        with patch.object(
            reorder_mod,
            "_workbook_sheets",
            return_value={"排名表": {}, "排名表-重建": {}},
        ):
            with self.assertRaises(MigrationError) as raised:
                reorder_mod.reorder(spreadsheet_token="token", dry_run=True)
        self.assertIn("已存在", str(raised.exception))

    def test_missing_source_raises(self) -> None:
        with patch.object(
            reorder_mod, "_workbook_sheets", return_value={"搜索词": {}}
        ):
            with self.assertRaises(MigrationError):
                reorder_mod.reorder(spreadsheet_token="token", dry_run=True)


if __name__ == "__main__":
    unittest.main()
