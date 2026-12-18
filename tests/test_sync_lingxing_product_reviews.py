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
from sync_lingxing_product_reviews import (  # noqa: E402
    SENSITIVE_FIELDS,
    _local_skus,
    _records,
    _safe_payload,
    _source_record_id,
    _text_list,
    default_initial_window,
    default_update_window,
)


class ProductReviewHelpersTest(unittest.TestCase):
    def test_extracts_review_list(self) -> None:
        response = ApiResponse(
            {"code": 0, "data": [{"review_id": "R1"}, "skip"], "total": 1}
        )
        self.assertEqual(_records(response), [{"review_id": "R1"}])

    def test_review_id_is_stable_across_content_changes(self) -> None:
        first = _source_record_id({"review_id": "R1", "last_star": 1})
        second = _source_record_id({"review_id": "R1", "last_star": 5})
        self.assertEqual(first, second)

    def test_normalizes_multi_value_fields(self) -> None:
        self.assertEqual(_text_list(["M2", "M1", "M1", ""]), ["M1", "M2"])
        self.assertEqual(_text_list("M1"), ["M1"])

    def test_extracts_local_skus(self) -> None:
        record = {
            "local_info": [
                {"local_sku": "SKU2"},
                {"local_sku": "SKU1"},
                {"local_sku": "SKU1"},
            ]
        }
        self.assertEqual(_local_skus(record), ["SKU1", "SKU2"])

    def test_stg_payload_excludes_pii_and_order_fields(self) -> None:
        record = {
            "review_id": "R1",
            "last_content": "public review",
            "author": "buyer",
            "buyer_email": ["user@example.com"],
            "amazon_order_list": [{"amazon_order_id": "1"}],
        }
        safe = _safe_payload(record)
        self.assertEqual(safe["review_id"], "R1")
        self.assertEqual(safe["last_content"], "public review")
        for field in SENSITIVE_FIELDS:
            self.assertNotIn(field, safe)

    def test_default_windows(self) -> None:
        initial = default_initial_window(date(2026, 8, 6))
        update = default_update_window(date(2026, 8, 6))
        self.assertEqual((initial[1] - initial[0]).days, 365)
        self.assertEqual((update[1] - update[0]).days, 7)


if __name__ == "__main__":
    unittest.main()
