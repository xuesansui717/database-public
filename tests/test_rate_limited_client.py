from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_lingxing_catalog import RateLimitedLingxingClient  # noqa: E402


class _FakeResponse:
    ok = True
    data: object = None
    total = None
    code = 200
    message = ""


class _FakeClient:
    """记录每次真实请求的起发时间，并模拟响应时延。"""

    def __init__(self, latency: float = 0.02) -> None:
        self.latency = latency
        self.starts: list[float] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def request(self, method, path, body=None, headers=None):
        self.starts.append(time.monotonic())
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.latency)
            return _FakeResponse()
        finally:
            self.in_flight -= 1


class RateLimitedClientTests(unittest.TestCase):
    """2026-11-09: 并发调用不能突发出请求，起点必须仍按间隔单调递增。"""

    def test_concurrent_calls_keep_minimum_interval_between_starts(self) -> None:
        interval = 0.05
        client = _FakeClient(latency=0.06)
        limiter = RateLimitedLingxingClient(client, minimum_interval=interval)

        async def burst() -> None:
            await asyncio.gather(
                *[
                    limiter.request("POST", "/erp/sc/fake", body={"offset": index})
                    for index in range(5)
                ]
            )

        asyncio.run(burst())
        starts = sorted(client.starts)
        self.assertEqual(len(starts), 5)
        gaps = [round(later - earlier, 4) for earlier, later in zip(starts, starts[1:])]
        for gap in gaps:
            self.assertGreaterEqual(gap, interval - 0.01, gaps)
        # 允许重叠等待，但绝不接受 3 个请求同一时刻发出（旧实现的突发故障）
        self.assertGreater(client.max_in_flight, 1)

    def test_serial_calls_do_not_wait_more_than_interval(self) -> None:
        interval = 0.03
        client = _FakeClient(latency=0.0)
        limiter = RateLimitedLingxingClient(client, minimum_interval=interval)

        async def serial() -> float:
            started = time.monotonic()
            for _ in range(3):
                await limiter.request("POST", "/erp/sc/fake", body={})
            return time.monotonic() - started

        elapsed = asyncio.run(serial())
        self.assertGreaterEqual(elapsed, interval * 2 - 0.01)
        self.assertEqual(client.max_in_flight, 1)


if __name__ == "__main__":
    unittest.main()
