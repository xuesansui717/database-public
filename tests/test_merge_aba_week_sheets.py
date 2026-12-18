import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook

from scripts.merge_aba_week_sheets import _patch_dimension, merge_workbook


def _write_source(path: Path) -> None:
    workbook = Workbook()
    main = workbook.active
    main.title = "连衣裙"
    main.append(["词根", "品类", "搜索词", "2026年1月10日", "2026年1月3日"])
    main.append(["dress", "连衣裙", "red dress", 10, 5])
    main.append(["dress", "连衣裙", "blue dress", 7, ""])
    main.append(["outfit", "连衣裙", "summer outfit", "", 3])

    history = workbook.create_sheet("连衣裙-历史1")
    history.append(
        ["词根", "品类", "搜索词", "2025年12月27日", "2025年12月20日"]
    )
    history.append(["dresses", "旧品类", "red dress", 9, 4])
    history.append(["dress", "连衣裙", "green dress", 2, ""])

    other = workbook.create_sheet("泳衣")
    other.append(["词根", "品类", "搜索词", "2026年1月10日"])
    other.append(["swim", "泳衣", "bathing suit", 1])

    workbook.save(path)


class PatchDimensionTest(unittest.TestCase):
    def test_rewrites_collapsed_dimension(self) -> None:
        xml = (
            b'<worksheet><dimension ref="A1"/>'
            b'<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c>'
            b'<c r="B1"><v>1</v></c></row>'
            b'<row r="5"><c r="C5"><v>2</v></c></row></sheetData></worksheet>'
        )
        patched = _patch_dimension(xml)
        self.assertIn(b'<dimension ref="A1:C5"/>', patched)

    def test_keeps_correct_dimension(self) -> None:
        xml = b'<worksheet><dimension ref="A1:B3"/></worksheet>'
        self.assertEqual(_patch_dimension(xml), xml)


class MergeAbaWeekSheetsTest(unittest.TestCase):
    def test_merges_week_ranges_and_prefers_latest_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "aba.xlsx"
            output = Path(tmp) / "merged.xlsx"
            _write_source(source)

            summary = merge_workbook(source, output)

            self.assertEqual(summary["rows"], 4)
            self.assertEqual(summary["weeks"], 4)
            self.assertEqual(summary["columns"], 7)
            self.assertEqual(
                summary["sources"],
                {"连衣裙": 3, "连衣裙-历史1": 2},
            )

            workbook = load_workbook(output, read_only=True)
            rows = list(workbook["连衣裙"].iter_rows(values_only=True))
            self.assertEqual(
                rows[0],
                (
                    "词根",
                    "品类",
                    "搜索词",
                    "2026年1月10日",
                    "2026年1月3日",
                    "2025年12月27日",
                    "2025年12月20日",
                ),
            )
            by_term = {row[2]: row for row in rows[1:]}
            self.assertEqual(
                by_term["red dress"],
                ("dress", "连衣裙", "red dress", 10, 5, 9, 4),
            )
            self.assertEqual(
                by_term["blue dress"],
                ("dress", "连衣裙", "blue dress", 7, None, None, None),
            )
            self.assertEqual(
                by_term["summer outfit"],
                ("outfit", "连衣裙", "summer outfit", None, 3, None, None),
            )
            self.assertEqual(
                by_term["green dress"],
                ("dress", "连衣裙", "green dress", None, None, 2, None),
            )
            workbook.close()

    def test_supports_legacy_week_number_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "aba.xlsx"
            output = Path(tmp) / "merged.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "连衣裙"
            sheet.append(["词根", "品类", "搜索词", "2026年第2周", "2026年第1周"])
            sheet.append(["dress", "连衣裙", "red dress", 10, 5])
            workbook.save(source)

            summary = merge_workbook(source, output)

            self.assertEqual(summary["weeks"], 2)
            workbook_out = load_workbook(output, read_only=True)
            rows = list(workbook_out["连衣裙"].iter_rows(values_only=True))
            self.assertEqual(rows[0][3:], ("2026年第2周", "2026年第1周"))
            workbook_out.close()

    def test_cell_budget_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "aba.xlsx"
            output = Path(tmp) / "merged.xlsx"
            _write_source(source)
            summary = merge_workbook(source, output)
            self.assertTrue(summary["fits_feishu_sheet"])


if __name__ == "__main__":
    unittest.main()
