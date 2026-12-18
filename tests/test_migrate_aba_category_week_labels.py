from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import migrate_aba_category_week_labels as migrate  # noqa: E402


class BuildWeekLabelsTest(unittest.TestCase):
    def test_converts_legacy_week_labels(self) -> None:
        headers = [
            "词根", "品类", "搜索词",
            "2026年第44周", "2026年第43周", "2026年第42周",
        ]
        self.assertEqual(
            migrate.build_week_labels(headers),
            {
                3: "2026年10月31日",
                4: "2026年10月24日",
                5: "2026年10月17日",
            },
        )

    def test_infers_corrupted_label_from_neighbor(self) -> None:
        headers = ["词根", "品类", "搜索词", "7/25/2026", "2026年第43周"]
        self.assertEqual(
            migrate.build_week_labels(headers),
            {3: "2026年10月31日", 4: "2026年10月24日"},
        )

    def test_keeps_date_labels(self) -> None:
        headers = ["词根", "品类", "搜索词", "2026年10月31日", "2026年10月24日"]
        self.assertEqual(
            migrate.build_week_labels(headers),
            {3: "2026年10月31日", 4: "2026年10月24日"},
        )

    def test_gap_in_middle_is_inferred(self) -> None:
        headers = [
            "词根", "品类", "搜索词",
            "2026年第45周", "损坏", "2026年第43周",
        ]
        self.assertEqual(
            migrate.build_week_labels(headers),
            {
                3: "2026年11月7日",
                4: "2026年10月31日",
                5: "2026年10月24日",
            },
        )

    def test_no_week_columns_returns_empty(self) -> None:
        self.assertEqual(
            migrate.build_week_labels(["词根", "品类", "搜索词"]), {}
        )

    def test_non_contiguous_weeks_raise(self) -> None:
        headers = ["词根", "品类", "搜索词", "2026年第45周", "2026年第43周"]
        with self.assertRaises(migrate.MigrationError):
            migrate.build_week_labels(headers)

    def test_all_unparseable_raises(self) -> None:
        headers = ["词根", "品类", "搜索词", "a", "b"]
        with self.assertRaises(migrate.MigrationError):
            migrate.build_week_labels(headers)


class MigrateTest(unittest.TestCase):
    HEADERS = ["词根", "品类", "搜索词", "7/25/2026", "2026年第43周"]

    def _patch_common(self):
        return (
            mock.patch.object(
                migrate, "_sheet_names", return_value=["搜索词", "排名表"]
            ),
            mock.patch.object(migrate, "_single_category", return_value="泳衣"),
        )

    def test_dry_run_reports_without_writing(self) -> None:
        names_patch, category_patch = self._patch_common()
        with names_patch, category_patch, mock.patch.object(
            migrate.aba, "_read_csv", return_value=[(1, self.HEADERS)]
        ) as read_csv, mock.patch.object(migrate.aba, "run_lark") as run_lark:
            summary = migrate.migrate("tok", dry_run=True)
        self.assertEqual(
            summary,
            {
                "source": "排名表",
                "target": "泳衣",
                "renamed": True,
                "columns": 2,
                "first": "2026年10月31日",
                "last": "2026年10月24日",
                "changed": True,
            },
        )
        run_lark.assert_not_called()
        self.assertEqual(read_csv.call_args.args[1], "排名表")

    def test_rename_and_rewrite_with_verification(self) -> None:
        new_headers = ["词根", "品类", "搜索词", "2026年10月31日", "2026年10月24日"]
        names_patch, category_patch = self._patch_common()
        with names_patch, category_patch, mock.patch.object(
            migrate.aba,
            "_read_csv",
            side_effect=[[(1, self.HEADERS)], [(1, new_headers)]],
        ), mock.patch.object(migrate.aba, "run_lark") as run_lark:
            summary = migrate.migrate("tok")
        self.assertTrue(summary["verified"])
        commands = [call.args[0] for call in run_lark.call_args_list]
        self.assertEqual(commands[0][1], "+sheet-rename")
        self.assertIn("--title", commands[0])
        self.assertEqual(commands[1][1], "+cells-set")
        payload = run_lark.call_args_list[1].args[1]
        self.assertEqual(
            payload,
            [[{"value": "2026年10月31日"}, {"value": "2026年10月24日"}]],
        )

    def test_already_migrated_sheet_is_noop(self) -> None:
        new_headers = ["词根", "品类", "搜索词", "2026年10月31日", "2026年10月24日"]
        with mock.patch.object(
            migrate, "_sheet_names", return_value=["搜索词", "泳衣"]
        ), mock.patch.object(
            migrate.aba, "_read_csv", return_value=[(1, new_headers)]
        ), mock.patch.object(migrate.aba, "run_lark") as run_lark:
            summary = migrate.migrate("tok")
        self.assertFalse(summary["changed"])
        self.assertNotIn("verified", summary)
        run_lark.assert_not_called()


if __name__ == "__main__":
    unittest.main()
