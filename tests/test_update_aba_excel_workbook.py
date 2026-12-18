import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook, load_workbook

from scripts.update_aba_excel_workbook import UpdateError, update_workbook


def _previous(path: Path) -> None:
    workbook = Workbook()
    summary = workbook.active
    summary.title = "搜索词"
    summary.append(["词根", "品类"])
    summary.append(["dress", "连衣裙"])

    swim = workbook.create_sheet("泳衣")
    swim.append(["词根", "品类", "搜索词", "2026年1月10日", "2026年1月3日"])
    swim.append(["swim", "泳衣", "bathing suit", 1, 2])

    dress = workbook.create_sheet("连衣裙")
    dress.append(["词根", "品类", "搜索词", "2026年1月10日", "2026年1月3日"])
    dress.append(["dress", "连衣裙", "red dress", 10, 5])
    dress.append(["dress", "连衣裙", "green dress", None, 3])
    workbook.save(path)


def _exported(path: Path) -> None:
    workbook = Workbook()
    summary = workbook.active
    summary.title = "搜索词"
    summary.append(["词根", "品类"])
    summary.append(["dress", "连衣裙"])
    summary.append(["outfit", "连衣裙"])

    swim = workbook.create_sheet("泳衣")
    swim.append(
        ["词根", "品类", "搜索词", "2026年1月17日", "2026年1月10日"]
    )
    swim.append(["swim", "泳衣", "bathing suit", 3, 1])

    dress = workbook.create_sheet("连衣裙")
    dress.append(
        ["词根", "品类", "搜索词", "2026年1月17日", "2026年1月10日"]
    )
    dress.append(["dresses", "连衣裙", "red dress", 20, 10])
    dress.append(["dress", "连衣裙", "blue dress", 7, None])
    workbook.save(path)


class UpdateAbaExcelWorkbookTest(unittest.TestCase):
    def test_adds_new_week_and_keeps_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path(tmp) / "previous.xlsx"
            exported = Path(tmp) / "exported.xlsx"
            output = Path(tmp) / "output.xlsx"
            _previous(previous)
            _exported(exported)

            summary = update_workbook(previous, exported, output)

            self.assertEqual(summary["sheets"], {"搜索词": 3, "泳衣": 2, "连衣裙": 3})
            self.assertEqual(summary["dress"]["weeks"], 3)
            self.assertEqual(summary["dress"]["weeks_added"], 1)
            self.assertEqual(summary["dress"]["new_terms"], 1)
            self.assertEqual(
                summary["dress"]["added_week_labels"], ["2026年1月17日"]
            )

            workbook = load_workbook(output, read_only=True)
            self.assertEqual(
                workbook.sheetnames, ["搜索词", "泳衣", "连衣裙"]
            )
            rows = list(workbook["连衣裙"].iter_rows(values_only=True))
            self.assertEqual(
                rows[0],
                ("词根", "品类", "搜索词", "2026年1月17日", "2026年1月10日", "2026年1月3日"),
            )
            width = len(rows[0])

            def padded(row):
                return tuple(row) + (None,) * (width - len(row))

            by_term = {row[2]: padded(row) for row in rows[1:]}
            self.assertEqual(
                by_term["red dress"],
                ("dresses", "连衣裙", "red dress", 20, 10, 5),
            )
            self.assertEqual(
                by_term["green dress"],
                ("dress", "连衣裙", "green dress", None, None, 3),
            )
            self.assertEqual(
                by_term["blue dress"],
                ("dress", "连衣裙", "blue dress", 7, None, None),
            )
            swim_rows = list(workbook["泳衣"].iter_rows(values_only=True))
            self.assertEqual(len(swim_rows), 2)
            self.assertEqual(swim_rows[0][3], "2026年1月17日")
            workbook.close()

    def test_is_idempotent_when_no_new_week(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path(tmp) / "previous.xlsx"
            exported = Path(tmp) / "exported.xlsx"
            output = Path(tmp) / "output.xlsx"
            _previous(previous)
            _exported(exported)
            first = Path(tmp) / "first.xlsx"
            update_workbook(previous, exported, first)

            summary = update_workbook(first, exported, output)

            self.assertEqual(summary["dress"]["weeks_added"], 0)
            self.assertEqual(summary["dress"]["new_terms"], 0)
            self.assertEqual(summary["dress"]["duplicate_rows"], 0)
            workbook = load_workbook(output, read_only=True)
            rows = list(workbook["连衣裙"].iter_rows(values_only=True))
            self.assertEqual(len(rows), 4)
            self.assertEqual(
                rows[0],
                ("词根", "品类", "搜索词", "2026年1月17日", "2026年1月10日", "2026年1月3日"),
            )
            workbook.close()

    def test_missing_required_sheet_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path(tmp) / "previous.xlsx"
            exported = Path(tmp) / "exported.xlsx"
            workbook = Workbook()
            workbook.active.title = "搜索词"
            workbook.active.append(["词根", "品类"])
            workbook.save(exported)

            with self.assertRaises(UpdateError):
                update_workbook(previous, exported, Path(tmp) / "o.xlsx")


if __name__ == "__main__":
    unittest.main()
