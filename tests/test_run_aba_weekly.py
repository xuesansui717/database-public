from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import run_aba_weekly  # noqa: E402
from lingxing_ads_web import AbaAuthError  # noqa: E402


TARGET = "2026年11月7日"


class OutcomeTest(unittest.TestCase):
    def test_single_week_result(self) -> None:
        ok, message = run_aba_weekly._outcome({"week": TARGET}, TARGET)
        self.assertTrue(ok)
        self.assertIn("已写入", message)

    def test_empty_result(self) -> None:
        ok, message = run_aba_weekly._outcome({"empty": True}, TARGET)
        self.assertFalse(ok)
        self.assertIn("暂无数据", message)

    def test_partial_sheets_block_success(self) -> None:
        result = {
            "week": TARGET,
            "new_terms": 10,
            "sheets": [
                {"sheet": "泳衣", "new_terms": 10},
                {"sheet": "连衣裙", "empty": True},
            ],
        }
        ok, message = run_aba_weekly._outcome(result, TARGET)
        self.assertFalse(ok)
        self.assertIn("连衣裙", message)

    def test_all_sheets_written_succeeds(self) -> None:
        result = {
            "week": TARGET,
            "new_terms": 10,
            "sheets": [
                {"sheet": "泳衣", "new_terms": 3},
                {"sheet": "连衣裙", "new_terms": 7},
            ],
        }
        ok, _ = run_aba_weekly._outcome(result, TARGET)
        self.assertTrue(ok)

    def test_multi_week_result_uses_latest(self) -> None:
        result = {"weeks": [{"week": "2026年10月31日"}, {"week": TARGET}]}
        ok, _ = run_aba_weekly._outcome(result, TARGET)
        self.assertTrue(ok)

    def test_multi_week_result_without_target(self) -> None:
        result = {"weeks": [{"week": "2026年10月31日"}]}
        ok, message = run_aba_weekly._outcome(result, TARGET)
        self.assertFalse(ok)
        self.assertIn("2026年10月31日", message)

    def test_failed_week(self) -> None:
        result = {"week": TARGET, "failed_weeks": [{"week": TARGET}]}
        ok, message = run_aba_weekly._outcome(result, TARGET)
        self.assertFalse(ok)
        self.assertIn("抓取失败", message)


class RunWorkbookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tempdir.name) / "state.json"

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _run(self, state: dict, **overrides):
        params = dict(
            token="tok",
            name="主工作簿",
            category=None,
            state=state,
            state_path=self.state_path,
            target_week=TARGET,
            force=False,
            dry_run=False,
            skip_if_no_roots=False,
            notify=False,
            refresh_excel=True,
        )
        params.update(overrides)
        return run_aba_weekly._run_workbook(**params)

    def test_marker_skips_sync_and_excel(self) -> None:
        state = {
            "workbooks": {
                "tok": {"sync_week": TARGET, "excel_week": TARGET},
            }
        }
        with patch.object(run_aba_weekly, "sync_feishu_aba_search_terms") as sync, \
             patch.object(run_aba_weekly, "refresh_aba_excel_workbook") as refresh, \
             patch.dict("os.environ", {"FEISHU_ABA_EXCEL_FILE_TOKEN": "excel"}):
            code = self._run(state)
        self.assertEqual(code, 0)
        sync.assert_not_called()
        refresh.assert_not_called()

    def test_marker_skips_sync_but_retries_excel(self) -> None:
        state = {"workbooks": {"tok": {"sync_week": TARGET}}}
        with patch.object(run_aba_weekly, "sync_feishu_aba_search_terms") as sync, \
             patch.object(
                 run_aba_weekly,
                 "refresh_aba_excel_workbook",
                 return_value={"size_bytes": 10, "md5": "abc"},
             ) as refresh, \
             patch.dict("os.environ", {"FEISHU_ABA_EXCEL_FILE_TOKEN": "excel"}):
            code = self._run(state)
        self.assertEqual(code, 0)
        sync.assert_not_called()
        refresh.assert_called_once()
        marker = state["workbooks"]["tok"]
        self.assertEqual(marker["excel_week"], TARGET)
        self.assertEqual(marker["excel"]["md5"], "abc")

    def test_success_writes_marker_and_refreshes_excel(self) -> None:
        state: dict = {}
        with patch.object(
            run_aba_weekly,
            "sync_feishu_aba_search_terms",
            return_value={"week": TARGET, "new_terms": 3, "updated_terms": 5},
        ) as sync, \
             patch.object(
                 run_aba_weekly,
                 "refresh_aba_excel_workbook",
                 return_value={"size_bytes": 20, "md5": "def"},
             ) as refresh, \
             patch.dict("os.environ", {"FEISHU_ABA_EXCEL_FILE_TOKEN": "excel"}):
            code = self._run(state)
        self.assertEqual(code, 0)
        sync.assert_called_once()
        refresh.assert_called_once()
        marker = state["workbooks"]["tok"]
        self.assertEqual(marker["sync_week"], TARGET)
        self.assertEqual(marker["result"]["new_terms"], 3)
        self.assertEqual(marker["excel_week"], TARGET)

    def test_empty_week_does_not_mark_or_refresh(self) -> None:
        state: dict = {}
        with patch.object(
            run_aba_weekly,
            "sync_feishu_aba_search_terms",
            return_value={"empty": True},
        ), patch.object(run_aba_weekly, "refresh_aba_excel_workbook") as refresh, \
             patch.dict("os.environ", {"FEISHU_ABA_EXCEL_FILE_TOKEN": "excel"}):
            code = self._run(state)
        self.assertEqual(code, 0)
        refresh.assert_not_called()
        self.assertNotIn("sync_week", state.get("workbooks", {}).get("tok", {}))

    def test_empty_roots_are_checked_once_per_day(self) -> None:
        state: dict = {}
        with patch.object(
            run_aba_weekly,
            "sync_feishu_aba_search_terms",
            return_value={"skipped": True, "reason": "no_roots"},
        ) as sync:
            first = self._run(
                state,
                name="运营一部",
                skip_if_no_roots=True,
                refresh_excel=False,
            )
            second = self._run(
                state,
                name="运营一部",
                skip_if_no_roots=True,
                refresh_excel=False,
            )
        self.assertEqual((first, second), (0, 0))
        sync.assert_called_once()
        marker = state["workbooks"]["tok"]
        self.assertTrue(marker[run_aba_weekly.ROOTS_EMPTY_KEY])
        self.assertIn(run_aba_weekly.ROOTS_CHECKED_AT_KEY, marker)

    def test_force_rechecks_empty_roots(self) -> None:
        state = {
            "workbooks": {
                "tok": {
                    run_aba_weekly.ROOTS_EMPTY_KEY: True,
                    run_aba_weekly.ROOTS_CHECKED_AT_KEY: run_aba_weekly._now_text(),
                }
            }
        }
        with patch.object(
            run_aba_weekly,
            "sync_feishu_aba_search_terms",
            return_value={"skipped": True, "reason": "no_roots"},
        ) as sync:
            self._run(
                state,
                name="运营一部",
                skip_if_no_roots=True,
                refresh_excel=False,
                force=True,
            )
        sync.assert_called_once()

    def test_auth_error_notifies_once_per_day(self) -> None:
        state: dict = {}
        with patch.object(
            run_aba_weekly,
            "sync_feishu_aba_search_terms",
            side_effect=AbaAuthError("expired"),
        ), patch.object(run_aba_weekly, "send_ops_notification") as notify:
            first = self._run(state, notify=True)
            second = self._run(state, notify=True)
        self.assertEqual(first, 1)
        self.assertEqual(second, 1)
        notify.assert_called_once()

    def test_force_ignores_marker(self) -> None:
        state = {"workbooks": {"tok": {"sync_week": TARGET, "excel_week": TARGET}}}
        with patch.object(
            run_aba_weekly,
            "sync_feishu_aba_search_terms",
            return_value={"week": TARGET},
        ) as sync, patch.object(
            run_aba_weekly,
            "refresh_aba_excel_workbook",
            return_value={"size_bytes": 1, "md5": "x"},
        ) as refresh, patch.dict("os.environ", {"FEISHU_ABA_EXCEL_FILE_TOKEN": "excel"}):
            code = self._run(state, force=True)
        self.assertEqual(code, 0)
        sync.assert_called_once()
        refresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()
