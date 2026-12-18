from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from lingxing_sdk import ApiResponse  # noqa: E402
from sync_lingxing_fba_shipments import (  # noqa: E402
    _fba_records,
    _item_keys,
    _shipment_plan_numbers,
    _tracking_number,
    default_daily_windows,
    default_initial_window,
)


class FbaShipmentHelpersTest(unittest.TestCase):
    def test_extracts_data_list_response(self) -> None:
        response = ApiResponse(
            {
                "code": 0,
                "data": {"list": [{"id": 1}, "skip", {"id": 2}]},
                "total": 2,
            }
        )
        self.assertEqual(_fba_records(response), [{"id": 1}, {"id": 2}])

    def test_accepts_documented_tracking_typo(self) -> None:
        record = {"tractracking_numberkingNumber": "TRACK-001"}
        self.assertEqual(_tracking_number(record), "TRACK-001")

    def test_item_keys_keep_duplicate_fallback_rows(self) -> None:
        item = {"msku": "MSKU-1", "sku": "SKU-1"}
        keyed = _item_keys([item, dict(item)])
        self.assertEqual(len(keyed), 2)
        self.assertNotEqual(keyed[0][0], keyed[1][0])

    def test_extracts_unique_plan_numbers(self) -> None:
        record = {
            "shipment_plan_list": [
                {"shipment_plan_sn": "P1"},
                {"shipment_plan_sn": "P1"},
                {"shipment_plan_sn": "P2"},
            ]
        }
        self.assertEqual(_shipment_plan_numbers(record), ["P1", "P2"])

    def test_initial_window_is_365_days_and_end_exclusive(self) -> None:
        start, end = default_initial_window(date(2026, 7, 31))
        self.assertEqual(end, date(2026, 8, 1))
        self.assertEqual((end - start).days, 365)

    def test_daily_window_uses_30_day_update_filter(self) -> None:
        created_start, end, updated_start, updated_end = (
            default_daily_windows(date(2026, 7, 31))
        )
        self.assertEqual((end - created_start).days, 365)
        self.assertEqual((updated_end - updated_start).days, 30)
        self.assertEqual(updated_end, end)


if __name__ == "__main__":
    unittest.main()
