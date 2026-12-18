from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

from lingxing_sdk import LingxingClient


class _FakeResponse:
    def __init__(self, status: int, body: dict | None = None) -> None:
        self.status = status
        self.body = body or {"code": 0, "data": {}}

    async def text(self) -> str:
        return "temporary failure"

    async def json(self) -> dict:
        return self.body


class _ResponseContext:
    def __init__(self, response: _FakeResponse | Exception) -> None:
        self.response = response

    async def __aenter__(self) -> _FakeResponse:
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    async def __aexit__(self, *_args) -> None:
        return None


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse | Exception]) -> None:
        self.responses = responses
        self.calls = 0
        self.closed = False

    def request(self, **_kwargs) -> _ResponseContext:
        response = self.responses[self.calls]
        self.calls += 1
        return _ResponseContext(response)


class LingxingSdkRetryTest(unittest.IsolatedAsyncioTestCase):
    async def test_retries_transient_http_status(self) -> None:
        session = _FakeSession([
            _FakeResponse(503),
            _FakeResponse(200, {"code": 0, "data": {"ok": True}}),
        ])
        client = LingxingClient(default_timeout=1)
        client._session = session  # type: ignore[assignment]
        client.http_retries = 1
        with patch("lingxing_sdk.asyncio.sleep", new_callable=AsyncMock) as sleep:
            response = await client._raw_request("GET", "https://example.test")
        self.assertTrue(response.ok)
        self.assertEqual(session.calls, 2)
        sleep.assert_awaited_once()

    async def test_retries_transient_transport_error(self) -> None:
        session = _FakeSession([
            aiohttp.ClientError("temporary"),
            _FakeResponse(200, {"code": 0, "data": {"ok": True}}),
        ])
        client = LingxingClient(default_timeout=1)
        client._session = session  # type: ignore[assignment]
        client.http_retries = 1
        with patch("lingxing_sdk.asyncio.sleep", new_callable=AsyncMock):
            response = await client._raw_request("GET", "https://example.test")
        self.assertTrue(response.ok)
        self.assertEqual(session.calls, 2)

    async def test_does_not_retry_permanent_http_status(self) -> None:
        session = _FakeSession([_FakeResponse(400)])
        client = LingxingClient(default_timeout=1)
        client._session = session  # type: ignore[assignment]
        client.http_retries = 3
        with self.assertRaisesRegex(RuntimeError, "HTTP 400"):
            await client._raw_request("GET", "https://example.test")
        self.assertEqual(session.calls, 1)


if __name__ == "__main__":
    unittest.main()
