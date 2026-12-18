from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from sync_feishu_parent_asin_operations_weekly import (  # noqa: E402
    COLUMNS,
    SHEET_NAME,
    _dtypes,
    _formats,
    _json_value,
    _same_value,
    _typed_sheet,
    _week_start,
    _week_range_label,
    _weekly_query,
    _write_rows,
)


class FeishuParentAsinOperationsWeeklyTest(unittest.TestCase):
    def test_missing_text_values_are_explicitly_cleared(self) -> None:
        self.assertEqual(_json_value(None, "标题"), "")
        self.assertIsNone(_json_value(None, "已订购商品数量"))

    def test_weekly_report_uses_saturday_to_friday_week_and_recomputed_ratios(self) -> None:
        query = _weekly_query()
        self.assertIn(
            "date_trunc('week', (\"日期\" + interval '2 days')) - interval '2 days'",
            query,
        )
        self.assertIn("interval '4 days'", query)
        self.assertIn('AND "日期" >= %s', query)
        self.assertIn('AND "日期" < %s', query)
        self.assertIn('count(DISTINCT "日期")::bigint', query)
        self.assertIn(
            "sessions_total::numeric / NULLIF(all_sessions_total, 0)", query
        )
        self.assertIn(
            "units_ordered::numeric / NULLIF(sessions_total, 0)", query
        )
        self.assertIn(
            'sum("推荐报价（购买按钮）百分比" * "页面浏览量 – 总计")',
            query,
        )

    def test_weekly_typed_sheet_keeps_dates_numbers_and_percentages(self) -> None:
        self.assertEqual(SHEET_NAME, "业务报告（父ASIN）周")
        self.assertEqual(COLUMNS[:2], ("周区间", "统计天数"))
        self.assertEqual(_dtypes()["周区间"], "object")
        self.assertEqual(_dtypes()["统计天数"], "int64")
        self.assertEqual(_dtypes()["商品会话百分比"], "float64")
        self.assertEqual(_formats()["商品会话百分比"], "0.00%")
        self.assertEqual(_formats()["已订购商品销售额"], "#,##0.00")

    def test_week_range_label_format(self) -> None:
        self.assertEqual(
            _week_range_label(date(2026, 9, 5), date(2026, 9, 11)),
            "2026.9.5-9.11",
        )
        self.assertEqual(
            _week_range_label(date(2026, 7, 11), date(2026, 7, 17)),
            "2026.7.11-7.17",
        )
        self.assertEqual(
            _week_range_label(date(2026, 12, 28), date(2027, 1, 3)),
            "2026.12.28-2027.1.3",
        )

    def test_reporting_week_starts_on_saturday(self) -> None:
        self.assertEqual(_week_start(date(2026, 9, 5)), date(2026, 9, 5))
        self.assertEqual(_week_start(date(2026, 9, 11)), date(2026, 9, 5))
        self.assertEqual(_week_start(date(2026, 9, 12)), date(2026, 9, 12))

    @patch("sync_feishu_parent_asin_operations_weekly.run_lark")
    @patch("sync_feishu_parent_asin_operations_weekly.CHUNK_ROWS", 2)
    def test_weekly_write_is_chunked_and_row_count_is_complete(self, run_lark) -> None:
        run_lark.return_value = {"ok": True, "data": {}}
        rows = [[None] * len(COLUMNS) for _ in range(5)]
        _write_rows("spreadsheet-token", rows)
        self.assertEqual(run_lark.call_count, 3)
        payloads = [call.args[1]["sheets"][0] for call in run_lark.call_args_list]
        self.assertTrue(payloads[0]["header"])
        self.assertEqual(payloads[1]["start_cell"], "A4")
        self.assertEqual(payloads[2]["start_cell"], "A6")
        self.assertEqual(sum(len(payload["data"]) for payload in payloads), 5)

    def test_typed_sheet_targets_weekly_tab(self) -> None:
        sheet = _typed_sheet([[None] * len(COLUMNS)], header=True)
        self.assertEqual(sheet["name"], SHEET_NAME)
        self.assertEqual(sheet["columns"], list(COLUMNS))

    def test_ratio_validation_accepts_feishu_display_rounding(self) -> None:
        self.assertTrue(_same_value(0.0010530113198716886, "0.11%", "会话百分比 – 总计"))
        self.assertFalse(_same_value(0.0016, "0.11%", "会话百分比 – 总计"))


if __name__ == "__main__":
    unittest.main()
