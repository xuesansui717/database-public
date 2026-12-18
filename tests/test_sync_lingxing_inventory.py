from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_lingxing_inventory import (  # noqa: E402
    FBA_DECIMAL_COLUMNS,
    FBA_INTEGER_COLUMNS,
    FBA_STG_COLUMNS,
    PAGE_CONCURRENCY_ENV,
    _build_fba_stg_row,
    _inventory_balance_hash,
    _iter_pages,
    _should_commit_page,
    page_concurrency,
)


class FbaInventoryPageSizeTest(unittest.TestCase):
    """2026-11-09: 一页一个 INSERT，必须低于 PostgreSQL 65535 参数上限。"""

    def test_page_size_stays_within_pg_parameter_limit(self) -> None:
        from sync_lingxing_inventory import FBA_PAGE_SIZE

        self.assertLessEqual(FBA_PAGE_SIZE * len(FBA_STG_COLUMNS), 65535)


class FbaInventoryMappingTest(unittest.TestCase):
    def test_inventory_commits_first_periodic_and_short_pages(self) -> None:
        self.assertTrue(_should_commit_page(1, 1000, 1000))
        self.assertFalse(_should_commit_page(2, 1000, 1000))
        self.assertTrue(_should_commit_page(10, 1000, 1000))
        self.assertTrue(_should_commit_page(11, 728, 1000))

    def test_stg_columns_match_insert_order(self) -> None:
        expected = (
            "source_account_id", "source_record_id", "sid", "msku", "fnsku", "asin", "sku",
            "wname", "name", "product_name", "product_image", "brand_id", "brand_name",
            "category_id", "category_name", "share_type", "fulfillment_channel_name",
            "stock_cost_total", "cost", *FBA_INTEGER_COLUMNS[4:], *FBA_DECIMAL_COLUMNS[2:],
            "fba_inventory_level_health_status", "low_inventory_level_fee_applied",
            "recommended_action", "shared_inventory", "balance_hash", "state_hash",
            "raw_id", "sync_run_id",
        )
        self.assertEqual(FBA_STG_COLUMNS, expected)

    def test_explicit_mapping_keeps_inventory_fields_in_source_order(self) -> None:
        record = {
            "sid": 4424,
            "msku": "20-YSS009-01_M",
            "fnsku": "X004GSZPRV",
            "asin": "B0DMZ6TNFD",
            "sku": "20-YSS009-01_M",
            "afn_fulfillable_quantity": 82,
            "reserved_fc_transfers": 45,
            "reserved_fc_processing": 6,
            "reserved_customerorders": 4,
            "total_fulfillable_quantity": 133,
            "afn_reserved_quantity": 10,
            "afn_unsellable_quantity": 2,
            "afn_inbound_working_quantity": 89,
            "afn_inbound_shipped_quantity": 155,
            "afn_inbound_receiving_quantity": 0,
            "afn_erp_real_shipped_quantity": 193,
            "afn_researching_quantity": 1,
        }
        row = dict(
            zip(
                FBA_STG_COLUMNS,
                _build_fba_stg_row(1, "4424:20-YSS009-01_M", record, "hash", 123, 660),
            )
        )
        self.assertEqual(row["afn_fulfillable_quantity"], 82)
        self.assertEqual(row["reserved_fc_processing"], 6)
        self.assertEqual(row["reserved_customerorders"], 4)
        self.assertEqual(row["afn_reserved_quantity"], 10)
        self.assertEqual(row["afn_inbound_working_quantity"], 89)
        self.assertEqual(row["afn_inbound_shipped_quantity"], 155)
        self.assertEqual(row["afn_erp_real_shipped_quantity"], 193)
        self.assertEqual(row["afn_inbound_receiving_quantity"], 0)

    def test_balance_hash_ignores_volatile_analytics_fields(self) -> None:
        record = {
            "afn_fulfillable_quantity": 82,
            "reserved_fc_transfers": 45,
            "reserved_fc_processing": 6,
            "reserved_customerorders": 4,
            "total_fulfillable_quantity": 133,
            "afn_reserved_quantity": 10,
            "afn_unsellable_quantity": 2,
            "afn_inbound_working_quantity": 89,
            "afn_inbound_shipped_quantity": 155,
            "afn_inbound_receiving_quantity": 0,
            "afn_erp_real_shipped_quantity": 193,
            "afn_researching_quantity": 1,
            "stock_cost_total": "10.00",
            "cost": "2.50",
            "sell_through": "0.77",
        }
        changed = dict(record, sell_through="0.67")
        moved = dict(record, afn_fulfillable_quantity=83)
        self.assertEqual(
            _inventory_balance_hash(record, fba=True),
            _inventory_balance_hash(changed, fba=True),
        )
        self.assertNotEqual(
            _inventory_balance_hash(record, fba=True),
            _inventory_balance_hash(moved, fba=True),
        )


class _FakeResponse:
    def __init__(self, data, total=None):
        self.data = data
        self.total = total


class _FakePageApi:
    """按 offset 返回固定页数据，并记录在途请求数。"""

    def __init__(self, pages, *, total=None, fail_offsets=(), latency=0.02):
        self.pages = pages
        self.total = total
        self.fail_offsets = set(fail_offsets)
        self.latency = latency
        self.offsets: list[int] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def request(self, method, path, body=None):
        offset = int(body["offset"])
        page_size = int(body["length"])
        self.offsets.append(offset)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.latency:
                await asyncio.sleep(self.latency)
            if offset in self.fail_offsets:
                raise RuntimeError("boom")
            index = offset // page_size
            rows = self.pages[index] if index < len(self.pages) else []
            return _FakeResponse(rows, self.total)
        finally:
            self.in_flight -= 1


async def _collect(api, page_size, **kwargs):
    seen = []
    async for page, offset, records, _total in _iter_pages(
        api, "/fake", {}, page_size, fba=False, **kwargs
    ):
        seen.append((page, offset, len(records)))
    return seen


class InventoryPageConcurrencyTest(unittest.TestCase):
    """2026-11-09: 分页并发只重逢等待时延，不得改变翻页顺序与终止条件。"""

    PAGE_SIZE = 2

    def _pages(self, full_pages: int, tail: int):
        pages = [[{"id": index * 2 + n} for n in range(2)] for index in range(full_pages)]
        if tail:
            pages.append([{"id": 9000 + n} for n in range(tail)])
        return pages

    def test_serial_and_concurrent_visit_same_pages(self) -> None:
        pages = self._pages(full_pages=4, tail=1)
        serial = asyncio.run(
            _collect(_FakePageApi(pages, latency=0), self.PAGE_SIZE, concurrency=1)
        )
        concurrent = asyncio.run(
            _collect(_FakePageApi(pages, latency=0), self.PAGE_SIZE, concurrency=3)
        )
        self.assertEqual(serial, concurrent)
        self.assertEqual([row[1] for row in serial], [0, 2, 4, 6, 8])
        self.assertEqual([row[2] for row in serial], [2, 2, 2, 2, 1])

    def test_concurrent_pages_are_in_flight_together(self) -> None:
        api = _FakePageApi(self._pages(full_pages=6, tail=0), latency=0.02)
        asyncio.run(_collect(api, self.PAGE_SIZE, concurrency=3))
        self.assertGreater(api.max_in_flight, 1)
        self.assertLessEqual(api.max_in_flight, 3)

    def test_short_page_discards_rest_of_window(self) -> None:
        # 第 3 页是短页（自然耗尽），窗口内第 4 页已发出但必须丢弃
        pages = [[{"id": 0}, {"id": 1}], [{"id": 2}, {"id": 3}], [{"id": 4}]]
        api = _FakePageApi(pages, latency=0)
        seen = asyncio.run(_collect(api, self.PAGE_SIZE, concurrency=4))
        self.assertEqual([row[1] for row in seen], [0, 2, 4])
        self.assertEqual(api.offsets, [0, 2, 4, 6])

    def test_max_pages_caps_window(self) -> None:
        api = _FakePageApi(self._pages(full_pages=6, tail=0), latency=0)
        seen = asyncio.run(
            _collect(api, self.PAGE_SIZE, concurrency=4, max_pages=2)
        )
        self.assertEqual(len(seen), 2)
        self.assertEqual(api.offsets, [0, 2])

    def test_total_stops_pagination(self) -> None:
        api = _FakePageApi(self._pages(full_pages=6, tail=0), total=4, latency=0)
        seen = asyncio.run(_collect(api, self.PAGE_SIZE, concurrency=2))
        self.assertEqual([row[1] for row in seen], [0, 2])

    def test_request_failure_in_window_raises(self) -> None:
        api = _FakePageApi(self._pages(full_pages=4, tail=0), fail_offsets={2}, latency=0)
        with self.assertRaises(RuntimeError):
            asyncio.run(_collect(api, self.PAGE_SIZE, concurrency=3))

    def test_page_concurrency_env_is_clamped(self) -> None:
        for raw, expected in (("1", 1), ("3", 3), ("0", 1), ("99", 8), ("abc", 1)):
            with patch.dict(os.environ, {PAGE_CONCURRENCY_ENV: raw}):
                self.assertEqual(page_concurrency(), expected, raw)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(PAGE_CONCURRENCY_ENV, None)
            self.assertEqual(page_concurrency(), 1)


if __name__ == "__main__":
    unittest.main()
