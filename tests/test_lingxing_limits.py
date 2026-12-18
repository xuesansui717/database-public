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

from lingxing_limits import (  # noqa: E402
    BASE_INTERVAL,
    CAPACITY_BY_PATH,
    MIN_INTERVAL,
    RequestBudget,
    capacity_for,
    default_interval,
    interval_for,
)
from lingxing_sdk import ApiResponse  # noqa: E402
from sync_lingxing_advertising import AdvertisingApi  # noqa: E402
from sync_lingxing_catalog import RateLimitedLingxingClient  # noqa: E402


class CapacityTableTest(unittest.TestCase):
    """容量表必须与领星文档口径一致，且间隔推导关系单调。"""

    def test_known_capacities(self) -> None:
        self.assertEqual(capacity_for("/erp/sc/data/mws/listing"), 1)
        self.assertEqual(
            capacity_for("/erp/sc/routing/fba/fbaStock/fbaList"), 3
        )
        self.assertEqual(capacity_for("/erp/sc/data/sales_report/sales"), 5)
        self.assertEqual(
            capacity_for("/pb/openapi/newad/spCampaignReports"), 10
        )
        self.assertEqual(
            capacity_for("/bd/profit/statistics/open/msku/list"), 10
        )

    def test_unknown_path_is_conservative(self) -> None:
        self.assertEqual(capacity_for("/erp/sc/not/in/table"), 1)
        self.assertAlmostEqual(interval_for("/erp/sc/not/in/table"), BASE_INTERVAL)

    def test_capacity_one_keeps_legacy_interval(self) -> None:
        # 容量 1 的接口必须保持 AGENTS.md §10.12 的 1.05 秒，不许被"优化"掉。
        self.assertAlmostEqual(
            interval_for("/erp/sc/routing/data/local_inventory/inventoryDetails"),
            BASE_INTERVAL,
        )

    def test_higher_capacity_is_faster(self) -> None:
        self.assertAlmostEqual(
            interval_for("/erp/sc/routing/fba/fbaStock/fbaList"), 0.35, places=2
        )
        self.assertAlmostEqual(
            interval_for("/pb/openapi/newad/spCampaignReports"), MIN_INTERVAL, places=2
        )
        self.assertAlmostEqual(
            interval_for("/bd/profit/statistics/open/msku/list"), MIN_INTERVAL, places=2
        )

    def test_floor_only_slows_down(self) -> None:
        # 父ASIN 报告硬性 60 秒：调用方 floor 必须生效。
        self.assertAlmostEqual(
            interval_for("/basicOpen/report/query/reportExportTask", floor=60.0), 60.0
        )
        # 传一个比容量推出来的更小的 floor，不得加速。
        self.assertAlmostEqual(
            interval_for("/erp/sc/data/mws/listing", floor=0.01), BASE_INTERVAL
        )

    def test_unknown_path_keeps_caller_interval(self) -> None:
        # 测试和临时接口依赖这个旧行为：表外 path 直接使用调用方给的值。
        self.assertAlmostEqual(interval_for("/erp/sc/fake", floor=0.05), 0.05)

    def test_factor_env_slows_everything(self) -> None:
        with patch.dict(os.environ, {"LINGXING_MIN_INTERVAL_FACTOR": "2"}):
            self.assertAlmostEqual(default_interval(), BASE_INTERVAL * 2)
            self.assertAlmostEqual(
                interval_for("/erp/sc/data/mws/listing"), BASE_INTERVAL * 2
            )

    def test_never_faster_than_min_interval(self) -> None:
        for path in CAPACITY_BY_PATH:
            self.assertGreaterEqual(interval_for(path), MIN_INTERVAL, path)


class RequestBudgetTest(unittest.TestCase):
    def test_unlimited_by_default(self) -> None:
        budget = RequestBudget(limit=0)
        budget.add(10_000)
        self.assertEqual(budget.count, 10_000)

    def test_limit_raises(self) -> None:
        budget = RequestBudget(limit=3)
        budget.add(2)
        with self.assertRaises(RuntimeError) as context:
            budget.add(2, path="/erp/sc/data/mws/listing")
        self.assertIn("请求预算超限", str(context.exception))

    def test_env_limit_is_parsed(self) -> None:
        with patch.dict(os.environ, {"LINGXING_MAX_REQUESTS_PER_RUN": "5"}):
            self.assertEqual(RequestBudget().limit, 5)

    def test_invalid_env_limit_is_ignored(self) -> None:
        with patch.dict(os.environ, {"LINGXING_MAX_REQUESTS_PER_RUN": "abc"}):
            self.assertEqual(RequestBudget().limit, 0)


class _ScriptedClient:
    """按脚本顺序返回响应，并记录每次请求。"""

    def __init__(self, responses: list[ApiResponse]) -> None:
        self.responses = list(responses)
        self.paths: list[str] = []

    async def request(self, method, path, body=None, headers=None):
        self.paths.append(path)
        return self.responses.pop(0)


def _response(code: int, message: str = "") -> ApiResponse:
    return ApiResponse({"code": code, "message": message, "data": {}})


class RateLimitedClientCapacityTest(unittest.IsolatedAsyncioTestCase):
    def test_per_path_interval_uses_capacity_table(self) -> None:
        limiter = RateLimitedLingxingClient(_ScriptedClient([_response(0)]))
        self.assertAlmostEqual(limiter.interval("/erp/sc/data/mws/listing"), 1.05)
        self.assertAlmostEqual(
            limiter.interval("/erp/sc/routing/fba/fbaStock/fbaList"), 0.35, places=2
        )
        # 调用方下限（父ASIN 报告 60 秒）仍然生效
        strict = RateLimitedLingxingClient(_ScriptedClient([_response(0)]), 60.0)
        self.assertAlmostEqual(
            strict.interval("/basicOpen/report/query/reportExportTask"), 60.0
        )

    def test_request_budget_is_enforced_per_run(self) -> None:
        client = _ScriptedClient([_response(0), _response(0)])
        limiter = RateLimitedLingxingClient(client, budget_label="unit-test")
        limiter.budget.limit = 1
        asyncio.get_event_loop()

        async def run() -> None:
            await limiter.request("POST", "/erp/sc/fake")
            with self.assertRaises(RuntimeError):
                await limiter.request("POST", "/erp/sc/fake")

        asyncio.run(run())
        self.assertEqual(limiter.request_count, 1)


class AdvertisingRetryTest(unittest.IsolatedAsyncioTestCase):
    """限流码必须退避重试——旧实现命中 3001008 会直接让整个广告步骤失败。"""

    async def test_retries_rate_limited_response(self) -> None:
        client = _ScriptedClient(
            [_response(3001008, "new requests too frequently"), _response(0)]
        )
        api = AdvertisingApi(client)
        with patch("sync_lingxing_advertising.AD_RETRY_DELAYS", (0.0,) * 4):
            response = await api.post(
                "/pb/openapi/newad/spCampaignReports", {"sid": 1}
            )
        self.assertTrue(response.ok)
        self.assertEqual(len(client.paths), 2)

    async def test_non_retryable_code_raises_immediately(self) -> None:
        client = _ScriptedClient([_response(2001013, "app authentication failed")])
        api = AdvertisingApi(client)
        with self.assertRaises(RuntimeError):
            await api.post("/pb/openapi/newad/spCampaignReports", {"sid": 1})
        self.assertEqual(len(client.paths), 1)

    async def test_budget_counts_requests(self) -> None:
        client = _ScriptedClient([_response(0), _response(0)])
        api = AdvertisingApi(client)
        await api.post("/pb/openapi/newad/spCampaignReports", {"sid": 1})
        await api.post("/pb/openapi/newad/spCampaignReports", {"sid": 1})
        self.assertEqual(api.request_count, 2)


if __name__ == "__main__":
    unittest.main()
