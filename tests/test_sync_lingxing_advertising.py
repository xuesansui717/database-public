from __future__ import annotations

import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from lingxing_sdk import ApiResponse  # noqa: E402
from sync_lingxing_advertising import (  # noqa: E402
    AdvertisingApi,
    METRIC_COLUMNS,
    _fetch_pages,
    _metric_values,
    _product_source_id,
    _record_run_window,
)
from sync_lingxing_catalog import SyncStats  # noqa: E402


class AdvertisingHelpersTest(unittest.IsolatedAsyncioTestCase):
    def test_product_identity_is_stable_and_separates_ad_types(self) -> None:
        record = {
            "campaign_id": 1,
            "ad_group_id": 2,
            "ad_id": 3,
            "sku": "MSKU-1",
            "asin": "B000000001",
        }
        first = _product_source_id(10, date(2026, 8, 13), "SP", record)
        second = _product_source_id(10, date(2026, 8, 13), "SP", dict(record))
        sd = _product_source_id(10, date(2026, 8, 13), "SD", record)
        self.assertEqual(first, second)
        self.assertNotEqual(first, sd)

    def test_sd_new_to_brand_aliases_are_preserved(self) -> None:
        record = {
            "attributed_orders_new_to_brand_14d": "2",
            "attributed_sales_new_to_brand_14d": "19.95",
            "attributed_units_ordered_new_to_brand_14d": "3",
        }
        values = dict(zip(METRIC_COLUMNS, _metric_values(record)))
        self.assertEqual(values["new_to_brand_orders"], Decimal("2"))
        self.assertEqual(values["new_to_brand_sales"], Decimal("19.95"))
        self.assertEqual(values["new_to_brand_units"], Decimal("3"))

    def test_seven_day_same_sku_metrics_are_preserved(self) -> None:
        record = {
            "same_orders_7d": "2",
            "same_sales_7d": "19.95",
            "same_units_7d": "3",
        }
        values = dict(zip(METRIC_COLUMNS, _metric_values(record)))
        self.assertEqual(values["same_orders_7d"], Decimal("2"))
        self.assertEqual(values["same_sales_7d"], Decimal("19.95"))
        self.assertEqual(values["same_units_7d"], Decimal("3"))

    def test_records_left_closed_right_open_run_window(self) -> None:
        connection = MagicMock()
        _record_run_window(
            connection,
            365,
            date(2026, 8, 1),
            date(2026, 8, 14),
        )
        sql, params = connection.execute.call_args.args
        self.assertIn("window_start", sql)
        self.assertEqual(params[0:2], (date(2026, 8, 1), date(2026, 8, 14)))
        self.assertIn("left_closed_right_open", params[2])
        self.assertEqual(params[3], 365)

    async def test_pagination_uses_row_offset_and_api_version_2(self) -> None:
        first = ApiResponse({"code": 0, "total": 3, "data": [{"id": 1}, {"id": 2}]})
        second = ApiResponse({"code": 0, "total": 3, "data": [{"id": 3}]})
        api = AsyncMock(spec=AdvertisingApi)
        api.post.side_effect = [first, second]
        stats = SyncStats()
        pages = await _fetch_pages(
            api, "/report", {"sid": 1}, stats, page_size=2
        )
        self.assertEqual([len(page) for page in pages], [2, 1])
        self.assertEqual(api.post.call_args_list[0].args[1]["offset"], 0)
        self.assertEqual(api.post.call_args_list[1].args[1]["offset"], 2)
        self.assertTrue(api.post.call_args_list[0].kwargs["versioned"])
        self.assertEqual(stats.request_count, 2)
        self.assertEqual(stats.rows_read, 3)

    async def test_pagination_honors_next_token(self) -> None:
        first = ApiResponse({"code": 0, "total": 2, "data": [{"id": 1}], "next_token": "next-1"})
        second = ApiResponse({"code": 0, "total": 2, "data": [{"id": 2}]})
        api = AsyncMock(spec=AdvertisingApi)
        api.post.side_effect = [first, second]
        stats = SyncStats()
        pages = await _fetch_pages(api, "/ad-groups", {"sid": 1}, stats, page_size=1)
        self.assertEqual([len(page) for page in pages], [1, 1])
        self.assertEqual(api.post.call_args_list[1].args[1]["next_token"], "next-1")
        self.assertEqual(api.post.call_args_list[1].args[1]["offset"], 0)


if __name__ == "__main__":
    unittest.main()
