from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from run_nightly_pipeline import build_steps, run_pipeline  # noqa: E402
from sync_lingxing_catalog import RateLimitedLingxingClient  # noqa: E402

SHANGHAI = ZoneInfo("Asia/Shanghai")


class _Response:
    def __init__(self, *, ok: bool, code: int, message: str = "", request_id: str = ""):
        self.ok = ok
        self.code = code
        self.message = message
        self.request_id = request_id


class RetryPolicyTest(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_uses_long_backoff(self) -> None:
        client = AsyncMock()
        client.request.side_effect = [
            _Response(ok=False, code=103, message="请求过于频繁", request_id="r1"),
            _Response(ok=True, code=0),
        ]
        api = RateLimitedLingxingClient(client, minimum_interval=0, retry_jitter=0)
        with patch("sync_lingxing_catalog.asyncio.sleep", new_callable=AsyncMock) as sleep:
            response = await api.request(
                "POST",
                "/inbound",
                attempts=2,
                retry_delays=(30,),
            )
        self.assertTrue(response.ok)
        self.assertEqual(client.request.await_count, 2)
        sleep.assert_awaited_once_with(30)

    async def test_business_connection_error_500_uses_long_backoff(self) -> None:
        client = AsyncMock()
        client.request.side_effect = [
            _Response(ok=False, code=500, message="请求连接异常", request_id="r500"),
            _Response(ok=True, code=0),
        ]
        api = RateLimitedLingxingClient(client, minimum_interval=0, retry_jitter=0)
        with patch("sync_lingxing_catalog.asyncio.sleep", new_callable=AsyncMock) as sleep:
            response = await api.request(
                "POST",
                "/bd/productPerformance/openApi/asinList",
                attempts=2,
                retry_delays=(60,),
            )
        self.assertTrue(response.ok)
        self.assertEqual(client.request.await_count, 2)
        sleep.assert_awaited_once_with(60)

    @patch("run_nightly_pipeline.send_ops_notification")
    @patch("run_nightly_pipeline.time.sleep")
    @patch("run_nightly_pipeline.random.uniform", return_value=30.0)
    def test_pipeline_retries_rate_limit_once(self, _random, sleep, notify) -> None:
        calls = []

        def runner(command, **_kwargs):
            calls.append(command)
            if len(calls) == 1:
                return subprocess.CompletedProcess(
                    command, 1, stdout="code=103 请求过于频繁\n"
                )
            return subprocess.CompletedProcess(command, 0, stdout="")

        # 固定早班时间与工作日，避免随真实墙钟（晚班会上空跑步骤）变化；
        # 每个步骤恰好执行一次 + 首个步骤的一次重试。
        now = datetime(2026, 11, 5, 7, 0, tzinfo=SHANGHAI)
        with patch.dict("os.environ", {}):
            results = run_pipeline(now=now, runner=runner)
        self.assertEqual(results[0].status, "success")
        self.assertEqual(len(calls), len(build_steps(now)) + 1)
        sleep.assert_called_once_with(30.0)
        notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
