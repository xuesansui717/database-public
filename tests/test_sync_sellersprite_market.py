from __future__ import annotations

import argparse
import sys
import unittest
from datetime import date
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import sync_sellersprite_market as module  # noqa: E402


class _Cursor:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class _BudgetConnection:
    def __init__(self, used: int):
        self.used = used
        self.insert_params = None
        self.commits = 0
        self.rollbacks = 0

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if "SELECT count(*)" in normalized:
            return _Cursor((self.used,))
        if normalized.startswith("INSERT INTO meta.sellersprite_call_log"):
            self.insert_params = params
            return _Cursor((101,))
        return _Cursor()

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class SellerSpriteParsingTest(unittest.TestCase):
    def test_parse_successful_mcp_response(self) -> None:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": '{"code":"OK","message":"成功","data":{"items":[{"asin":"B001"}]}}',
                    }
                ]
            },
        }
        code, data = module._parse_mcp_response(payload)
        self.assertEqual(code, "OK")
        self.assertEqual(module._items(data), [{"asin": "B001"}])
        self.assertEqual(module._response_row_count(data), 1)

    def test_parse_application_error(self) -> None:
        payload = {
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": '{"code":"ERROR_PARAM","message":"参数错误","data":null}',
                    }
                ]
            }
        }
        with self.assertRaises(module.SellerSpriteError):
            module._parse_mcp_response(payload)

    def test_market_scope_does_not_include_own_sales_or_keywords(self) -> None:
        self.assertNotIn("asin_prediction", module.MARKET_METRICS)
        self.assertNotIn("traffic_keyword", module.MARKET_METRICS)
        self.assertNotIn("keyword_research", module.MARKET_METRICS)
        self.assertEqual(len(module.MARKET_METRICS), 12)

    def test_request_fingerprint_is_stable(self) -> None:
        first = module._request_fingerprint(
            "market_research", {"request": {"marketplace": "US", "month": "202610"}}
        )
        second = module._request_fingerprint(
            "market_research", {"request": {"month": "202610", "marketplace": "US"}}
        )
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)

    def test_review_payload_removes_personal_identity(self) -> None:
        safe = module._safe_review(
            {
                "author": "Customer Name",
                "reviewerName": "Customer Name",
                "profileUrl": "https://example.test/u/1",
                "title": "Bad seam",
                "content": "It ripped",
                "star": 1,
            }
        )
        self.assertNotIn("author", safe)
        self.assertNotIn("reviewerName", safe)
        self.assertNotIn("profileUrl", safe)
        self.assertEqual(safe["content"], "It ripped")

    def test_date_parser_accepts_milliseconds(self) -> None:
        self.assertEqual(module._date_from_value(1761955200000), date(2025, 11, 1))

    def test_date_parser_handles_fractional_whitespace_and_negative(self) -> None:
        ms = 1761955200000
        self.assertEqual(module._date_from_value(str(ms)), date(2025, 11, 1))
        self.assertEqual(module._date_from_value(f" {ms} "), date(2025, 11, 1))
        self.assertEqual(module._date_from_value(f"{ms}.0"), date(2025, 11, 1))
        self.assertEqual(module._date_from_value(f"{ms}.000"), date(2025, 11, 1))
        self.assertEqual(module._date_from_value("1795449600123.0"), date(2026, 11, 23))
        self.assertEqual(module._date_from_value("-1"), date(1969, 12, 31))
        self.assertEqual(module._date_from_value(f"{ms // 1000}"), date(2025, 11, 1))
        self.assertEqual(module._date_from_value("2025-11-01"), date(2025, 11, 1))
        self.assertEqual(module._date_from_value(" 2025-11-01T12:00:00Z "), date(2025, 11, 1))
        self.assertIsNone(module._date_from_value("not-a-date"))
        self.assertIsNone(module._date_from_value(None))
        self.assertIsNone(module._date_from_value(""))

    def test_python310_compatible_timezone_import(self) -> None:
        # 生产 venv 是 Python 3.10；datetime.UTC 是 3.11+，一旦写回去会在 ECS 上 ImportError。
        source = (SCRIPTS / "sync_sellersprite_market.py").read_text(encoding="utf-8")
        self.assertNotIn("from datetime import UTC", source)
        self.assertIn("UTC = timezone.utc", source)

    def test_month_defaults_and_explicit_value(self) -> None:
        self.assertEqual(module._month_start("202610"), date(2026, 10, 1))
        self.assertEqual(module._next_month(date(2026, 12, 1)), date(2027, 1, 1))

    def test_argument_guard_keeps_40_per_minute_limit(self) -> None:
        args = argparse.Namespace(
            top_parents=200,
            max_nodes=30,
            direct_parents=200,
            deep_competitors=300,
            monthly_budget=4000,
            protected_reserve=200,
            interval_seconds=1.49,
        )
        with self.assertRaises(SystemExit):
            module.validate_args(args)

    def test_budget_reserves_before_http_and_keeps_manual_buffer(self) -> None:
        client = module.SellerSpriteClient(
            secret_key="not-a-real-secret",
            monthly_budget=4000,
            protected_reserve=200,
            max_requests=10,
        )
        connection = _BudgetConnection(used=3799)
        call_id = client._reserve_call(
            connection,
            run_id=7,
            report_month=date(2026, 10, 1),
            tool_name="market_research",
            arguments={"request": {"marketplace": "US"}},
        )
        self.assertEqual(call_id, 101)
        self.assertEqual(connection.commits, 1)
        self.assertEqual(client.run_requests, 1)
        self.assertNotIn("not-a-real-secret", str(connection.insert_params))

        blocked = _BudgetConnection(used=3800)
        with self.assertRaises(module.BudgetExhausted):
            client._reserve_call(
                blocked,
                run_id=7,
                report_month=date(2026, 10, 1),
                tool_name="market_research",
                arguments={"request": {"marketplace": "US"}},
            )
        self.assertEqual(blocked.rollbacks, 1)

    def test_competitor_field_aliases(self) -> None:
        values = module._competitor_values(
            {
                "parent": "PARENT",
                "title": "Competitor",
                "brand": "External",
                "sellerName": "Seller",
                "price": 19.99,
                "currency": "USD",
                "units": 1200,
                "revenue": 23988,
                "totalUnitsGrowth": 0.25,
                "totalAmountGrowth": 0.3,
                "bsrRank": 123,
                "rating": 4.4,
                "ratings": 500,
                "reviewsIncreasement": 30,
                "availableDate": 1761955200000,
                "fulfillment": "FBA",
                "lqs": 91,
            }
        )
        self.assertEqual(values[0], "PARENT")
        self.assertEqual(values[6], 1200)
        self.assertEqual(values[7], module.Decimal("23988"))
        self.assertEqual(values[14], date(2025, 11, 1))


if __name__ == "__main__":
    unittest.main()
