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
from sync_lingxing_purchase import (  # noqa: E402
    RECEIPT_PAGE_SIZE,
    INBOUND_PAGE_SIZE,
    QC_PAGE_SIZE,
    _api_window_bounds,
    _document_item_keys,
    _inbound_source_record_id,
    _page_total,
    _qc_source_record_id,
    _receipt_source_record_id,
    _records,
    _string_list,
    default_daily_windows,
    default_initial_window,
)


class PurchaseDocumentHelpersTest(unittest.TestCase):
    def test_records_extracts_receipt_data_list(self) -> None:
        # 收货单接口 data 为 {total, list} 形状。
        response = ApiResponse(
            {
                "code": 0,
                "data": {
                    "total": 2,
                    "list": [{"order_sn": "R1"}, "skip", {"order_sn": "R2"}],
                },
            }
        )
        self.assertEqual(
            _records(response, "receipt"),
            [{"order_sn": "R1"}, {"order_sn": "R2"}],
        )

    def test_records_extracts_inbound_direct_array(self) -> None:
        # 入库单接口 data 为顶层数组、total 在外层。
        response = ApiResponse(
            {
                "code": 0,
                "total": 2,
                "data": [{"order_sn": "IB1"}, {"order_sn": "IB2"}],
            }
        )
        self.assertEqual(
            _records(response, "inbound"),
            [{"order_sn": "IB1"}, {"order_sn": "IB2"}],
        )

    def test_page_total_prefers_top_level_then_data(self) -> None:
        receipt = ApiResponse(
            {"code": 0, "data": {"total": 7, "list": []}}
        )
        self.assertEqual(_page_total(receipt), 7)
        inbound = ApiResponse({"code": 0, "total": 9, "data": []})
        self.assertEqual(_page_total(inbound), 9)
        self.assertIsNone(_page_total(ApiResponse({"code": 0, "data": None})))

    def test_page_total_ignores_zero_top_level_for_dict_data(self) -> None:
        # 收货单实测：顶层 total 恒为 0，真实总数在 data.total，优先取 data 内值。
        receipt = ApiResponse(
            {"code": 0, "total": 0, "data": {"total": 12345, "list": []}}
        )
        self.assertEqual(_page_total(receipt), 12345)

    def test_receipt_source_record_id_uses_order_sn(self) -> None:
        self.assertEqual(
            _receipt_source_record_id({"order_sn": "CR260910017"}),
            "CR260910017",
        )
        fallback = _receipt_source_record_id({})
        self.assertTrue(fallback.startswith("payload:"))
        self.assertEqual(fallback, _receipt_source_record_id({}))

    def test_inbound_source_record_id_uses_order_sn(self) -> None:
        self.assertEqual(
            _inbound_source_record_id({"order_sn": "IB260910018"}),
            "IB260910018",
        )
        fallback = _inbound_source_record_id({})
        self.assertTrue(fallback.startswith("payload:"))
        self.assertEqual(fallback, _inbound_source_record_id({}))

    def test_document_item_keys_use_source_ids(self) -> None:
        receipt_items = _document_item_keys(
            [{"item_id": 11, "sku": "A"}],
            id_field="item_id",
            key_prefix="ri",
            identity_fields=("sku", "order_item_id", "fnsku"),
        )
        self.assertEqual(receipt_items[0][0], "ri:11")
        inbound_items = _document_item_keys(
            [{"purchase_item_id": 407, "sku": "B"}],
            id_field="purchase_item_id",
            key_prefix="poi",
            identity_fields=("sku", "fnsku"),
        )
        self.assertEqual(inbound_items[0][0], "poi:407")

    def test_document_item_keys_fallback_hash_and_duplicates(self) -> None:
        item = {"sku": "A", "fnsku": "F1"}
        keyed = _document_item_keys(
            [item, dict(item)],
            id_field="item_id",
            key_prefix="ri",
            identity_fields=("sku", "order_item_id", "fnsku"),
        )
        self.assertEqual(len(keyed), 2)
        for key, _ in keyed:
            self.assertTrue(key.startswith("business:"))
        self.assertNotEqual(keyed[0][0], keyed[1][0])
        self.assertTrue(keyed[1][0].endswith(":2"))

    def test_api_window_bounds_date_only_and_with_time(self) -> None:
        self.assertEqual(
            _api_window_bounds(date(2026, 8, 11), date(2026, 9, 9), with_time=False),
            ("2026-08-11", "2026-09-09"),
        )
        self.assertEqual(
            _api_window_bounds(date(2026, 8, 11), date(2026, 9, 9), with_time=True),
            ("2026-08-11 00:00:00", "2026-09-09 23:59:59"),
        )

    def test_initial_window_is_365_days_double_closed(self) -> None:
        start, end = default_initial_window(date(2026, 9, 9))
        self.assertEqual(end, date(2026, 9, 9))
        self.assertEqual((end - start).days, 365)

    def test_daily_windows_update_lookback_30(self) -> None:
        created_start, end, updated_start, updated_end = default_daily_windows(
            date(2026, 9, 9)
        )
        self.assertEqual((end - created_start).days, 365)
        self.assertEqual((updated_end - updated_start).days, 30)
        self.assertEqual(updated_end, end)

    def test_daily_windows_accepts_custom_update_lookback(self) -> None:
        """高频 timer 用短窗口：请求数近似与窗口天数线性。"""
        _created, end, updated_start, updated_end = default_daily_windows(
            date(2026, 9, 9), update_lookback_days=3
        )
        self.assertEqual((updated_end - updated_start).days, 3)
        self.assertEqual(updated_end, end)
        with self.assertRaises(ValueError):
            default_daily_windows(date(2026, 9, 9), update_lookback_days=0)

    def test_document_page_sizes(self) -> None:
        # 收货单上限500取200；入库单上限200取100留明细余量。
        self.assertEqual(RECEIPT_PAGE_SIZE, 200)
        self.assertEqual(INBOUND_PAGE_SIZE, 100)

    def test_string_list_dedupes_for_document_arrays(self) -> None:
        self.assertEqual(
            _string_list(["IB1", "IB1", 2, None, "", "IB2"]),
            ["IB1", "2", "IB2"],
        )

    def test_qc_source_record_id_uses_qc_sn(self) -> None:
        self.assertEqual(
            _qc_source_record_id({"qc_sn": "QC260914017"}),
            "QC260914017",
        )
        fallback = _qc_source_record_id({})
        self.assertTrue(fallback.startswith("payload:"))
        self.assertEqual(fallback, _qc_source_record_id({}))

    def test_page_total_reads_data_total_for_qc_shape(self) -> None:
        # 质检单接口 data 为 {total, list}，顶层 total 语义同收货单。
        response = ApiResponse(
            {"code": 0, "total": 0, "data": {"total": 1292, "list": []}}
        )
        self.assertEqual(_page_total(response), 1292)

    def test_qc_page_size(self) -> None:
        # 2026-11-13 生产探测：质检单 500 页正常（扁平行，1.1s），取满接口上限。
        self.assertEqual(QC_PAGE_SIZE, 500)


if __name__ == "__main__":
    unittest.main()
