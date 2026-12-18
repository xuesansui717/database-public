from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from lingxing_sdk import ApiResponse  # noqa: E402
from sync_lingxing_voice_of_buyer import (  # noqa: E402
    _boolean,
    _date,
    _first_value,
    _ratio,
    _records,
    _source_record_id,
)


class VoiceOfBuyerHelpersTest(unittest.TestCase):
    def test_extracts_list_response(self) -> None:
        response = ApiResponse(
            {"code": 0, "data": [{"sid": "1"}, "skip"], "total": 1}
        )
        self.assertEqual(_records(response), [{"sid": "1"}])

    def test_ratio_accepts_decimal_and_percent(self) -> None:
        self.assertEqual(_ratio("0.25"), Decimal("0.25"))
        self.assertEqual(_ratio("25%"), Decimal("0.25"))
        self.assertIsNone(_ratio("-"))

    def test_boolean_accepts_live_and_text_values(self) -> None:
        self.assertTrue(_boolean(True))
        self.assertTrue(_boolean("true"))
        self.assertFalse(_boolean("0"))
        self.assertIsNone(_boolean(None))

    def test_field_alias_preserves_numeric_zero(self) -> None:
        self.assertEqual(_first_value({"return_rate": 0}, "return_rate", "returnRate"), 0)

    def test_date_accepts_documented_placeholder(self) -> None:
        self.assertIsNone(_date("-"))
        self.assertEqual(str(_date("2026-08-04 12:00:00")), "2026-08-04")

    def test_source_identity_is_stable_and_uses_listing_grain(self) -> None:
        record = {
            "sid": "25",
            "msku": "MSKU-1",
            "asin": "B000000001",
            "fnsku": "X001",
            "ncx_count": 3,
        }
        first = _source_record_id(record)
        second = _source_record_id({**record, "ncx_count": 4})
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("25:"))


if __name__ == "__main__":
    unittest.main()
