import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import create_feishu_aba_search_terms_workbook as create  # noqa: E402


class CreateWorkbookTest(unittest.TestCase):
    def _run(self, **kwargs):
        calls: list[tuple[list[str], object]] = []

        def fake_lark(args, payload=None, *, identity="user", retry=True):
            calls.append((args, payload))
            if "+workbook-create" in args:
                return {
                    "data": {
                        "spreadsheet": {
                            "spreadsheet_token": "tok-new",
                            "url": "https://example/sheets/tok-new",
                        }
                    }
                }
            return {"ok": True}

        with (
            patch.object(create, "_list_folder", return_value=[]),
            patch.object(create, "run_lark", side_effect=fake_lark),
        ):
            result = create.create_workbook(
                folder_token="folder", identity="user", **kwargs
            )
        return result, calls

    def test_empty_workbook_has_headers_only_and_no_rank_sheet(self) -> None:
        result, calls = self._run(title="aba搜索词-运营一部", empty=True)
        self.assertEqual(result["spreadsheet_token"], "tok-new")
        created = next(
            payload for args, payload in calls if "+workbook-create" in args
        )
        sheet = created["sheets"][0]
        self.assertEqual(sheet["columns"], ["词根", "品类"])
        self.assertNotIn("data", sheet)
        self.assertFalse(
            any("+sheet-create" in args for args, _payload in calls)
        )
        self.assertTrue(
            any("+member-add" in args for args, _payload in calls)
        )

    def test_default_workbook_seeds_roots_and_rank_sheet(self) -> None:
        _result, calls = self._run(title="aba搜索词")
        created = next(
            payload for args, payload in calls if "+workbook-create" in args
        )
        sheet = created["sheets"][0]
        self.assertEqual(len(sheet["data"]), len(create.SEED_ROOTS))
        self.assertTrue(any("+sheet-create" in args for args, _payload in calls))
        self.assertTrue(any("+cells-set" in args for args, _payload in calls))


if __name__ == "__main__":
    unittest.main()
