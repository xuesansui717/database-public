from __future__ import annotations

import asyncio
import contextlib
import re
import sys
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import data_platform  # noqa: E402
import sync_lingxing_profit as profit  # noqa: E402
from data_quality import (  # noqa: E402
    METRIC_QUERIES,
    _profit_currency_cny_rate,
    _profit_fact_count,
    _profit_gross_profit_not_null_rate,
)
from lingxing_limits import capacity_for, interval_for  # noqa: E402
from lingxing_sdk import ApiResponse  # noqa: E402
from lingxing_usage_report import ENDPOINTS  # noqa: E402
from sync_freshness_guard import (  # noqa: E402
    DATA_AGE_QUERIES,
    GUARD_EXPECTATIONS,
)
from sync_lingxing_catalog import SourceContext  # noqa: E402


def _record(
    day: str = "2026-12-16",
    *,
    sid: int = 100,
    msku: str = "MSKU-1",
    asin: str = "B001",
    **overrides,
) -> dict:
    record = {
        "dataDate": day,
        "sid": sid,
        "msku": msku,
        "asin": asin,
        "localSku": "SKU-1",
        "currencyCode": "CNY",
        "totalSalesQuantity": "0",
        "totalSalesAmount": "0.00",
        "totalCost": "12.50",
        "cgPrice": "2.50",
        "totalAdsCost": "1.20",
        "totalSalesRefunds": "0.00",
        "refundsQuantity": "0",
        "totalStorageFee": "0.10",
        "grossProfit": "-3.60",
        "grossProfitWithTax": "-3.10",
        "grossRate": "-0.12",
    }
    record.update(overrides)
    return record


def _response(records: list[dict], total: int | None = None, *, raw_data=None) -> ApiResponse:
    if raw_data is not None:
        data = raw_data
    else:
        data = {"records": records, "total": len(records) if total is None else total}
    return ApiResponse({"code": 0, "data": data})


class _Cursor:
    def __init__(self, row=()):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        return []

    def close(self):
        pass


class _FakeConnection:
    def __init__(self):
        self.calls = []
        self.commits = 0
        self.rollbacks = 0

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return _Cursor()

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _DBContext:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *args):
        return False


class _RawClient:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _FakeProfitApi:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def request(self, method, path, *, body=None):
        self.calls.append((method, path, dict(body or {})))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class ProfitResponseParsingTest(unittest.TestCase):
    def test_response_data_is_dict_with_records_and_total(self) -> None:
        records, total = profit._records_and_total(
            _response([_record()], 123)
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(total, 123)

    def test_response_rejects_list_data_instead_of_dict(self) -> None:
        with self.assertRaisesRegex(ValueError, "must be a dict"):
            profit._records_and_total(_response([], raw_data=[_record()]))

    def test_response_rejects_non_list_records(self) -> None:
        with self.assertRaisesRegex(ValueError, "records must be a list"):
            profit._records_and_total(_response([], raw_data={"records": "bad"}))

    def test_negative_total_is_ignored(self) -> None:
        records, total = profit._records_and_total(
            _response([_record()], raw_data={"records": [_record()], "total": -1})
        )
        self.assertEqual(len(records), 1)
        self.assertIsNone(total)

    def test_fact_row_keeps_zero_negative_and_trace_fields(self) -> None:
        row = profit._fact_row(
            _record(
                totalSalesQuantity="0",
                grossProfit="-3.60",
                grossProfitWithTax="-3.10",
                grossRate="-0.12",
                currencyCode="",
            ),
            date(2026, 12, 16),
            SourceContext(1, 9),
            77,
        )
        self.assertEqual(row[0], date(2026, 12, 16))
        self.assertEqual(row[1], 100)
        self.assertEqual(row[2], "MSKU-1")
        self.assertEqual(row[3], "B001")
        self.assertEqual(row[4], "SKU-1")
        self.assertEqual(row[5], 9)
        self.assertEqual(row[6], "CNY")
        self.assertEqual(row[7], Decimal("0"))
        self.assertEqual(row[15], Decimal("-3.60"))
        self.assertEqual(row[16], Decimal("-3.10"))
        self.assertEqual(row[17], Decimal("-0.12"))
        self.assertEqual(row[18], 77)

    def test_fact_row_validates_date_sid_and_msku(self) -> None:
        with self.assertRaisesRegex(ValueError, "dataDate"):
            profit._fact_row(
                _record("2026-12-15"), date(2026, 12, 16), SourceContext(1, 9), 1
            )
        with self.assertRaisesRegex(ValueError, "missing sid"):
            profit._fact_row(
                _record(sid=None), date(2026, 12, 16), SourceContext(1, 9), 1
            )
        with self.assertRaisesRegex(ValueError, "missing msku"):
            profit._fact_row(
                _record(msku=" "), date(2026, 12, 16), SourceContext(1, 9), 1
            )

    def test_dedupe_keeps_last_row_for_same_primary_key(self) -> None:
        day = date(2026, 12, 16)
        first = profit._fact_row(_record(grossProfit="1.00"), day, SourceContext(1, 9), 1)
        last = profit._fact_row(_record(grossProfit="2.00"), day, SourceContext(1, 9), 1)
        other_asin = profit._fact_row(
            _record(asin="B002", grossProfit="3.00"), day, SourceContext(1, 9), 1
        )
        rows = profit._dedupe_rows([first, last, other_asin])
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            {row[3]: row[15] for row in rows},
            {"B001": Decimal("2.00"), "B002": Decimal("3.00")},
        )

    def test_upsert_sql_conflicts_on_daily_msku_key_without_raw_payload(self) -> None:
        sql = profit._UPSERT_SQL
        self.assertIn("ON CONFLICT (data_date, sid, msku, asin) DO UPDATE", sql)
        self.assertIn("gross_profit = EXCLUDED.gross_profit", sql)
        self.assertNotIn("payload", sql.lower())

    def test_upsert_batches_rows_and_closes_cursor(self) -> None:
        cursor = MagicMock()
        connection = MagicMock()
        connection.cursor.return_value = cursor
        rows = [tuple(range(19)) for _ in range(501)]
        profit._upsert_rows(connection, rows)
        self.assertEqual(cursor.executemany.call_count, 2)
        self.assertEqual(len(cursor.executemany.call_args_list[0].args[1]), 500)
        self.assertEqual(len(cursor.executemany.call_args_list[1].args[1]), 1)
        cursor.close.assert_called_once()


class ProfitWindowTest(unittest.TestCase):
    def test_default_window_is_t_minus_7_to_t_minus_1_in_shanghai(self) -> None:
        class _FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 17, 0, 30, tzinfo=tz)

        with patch.object(profit, "datetime", _FixedDateTime):
            self.assertEqual(
                profit.default_window(),
                (date(2026, 12, 10), date(2026, 12, 16)),
            )

    def test_window_validation(self) -> None:
        today = date(2026, 12, 17)
        profit.validate_window(date(2024, 9, 1), date(2026, 12, 16), today=today)
        with self.assertRaisesRegex(ValueError, ">= cumulative start"):
            profit.validate_window(date(2024, 8, 31), date(2024, 9, 1), today=today)
        with self.assertRaisesRegex(ValueError, "latest complete"):
            profit.validate_window(date(2026, 12, 16), date(2026, 12, 17), today=today)
        with self.assertRaisesRegex(ValueError, "on or after"):
            profit.validate_window(date(2026, 12, 16), date(2026, 12, 15), today=today)


class ProfitSyncFlowTest(unittest.IsolatedAsyncioTestCase):
    def _patched(self, api, connection=None, **extra):
        connection = connection or _FakeConnection()
        raw = _RawClient()
        db = _DBContext(connection)
        patches = [
            patch.object(profit, "LingxingClient", return_value=raw),
            patch.object(profit, "RateLimitedLingxingClient", return_value=api),
            patch.object(profit, "database_connection", return_value=db),
            patch.object(profit, "_source_context", return_value=SourceContext(1, 11)),
        ]
        run_state = {"next": 100, "started": [], "finished": [], "upserted": []}

        def start_run(_conn, _context, job_code, partition_key="default"):
            run_id = run_state["next"]
            run_state["next"] += 1
            run_state["started"].append((run_id, job_code, partition_key))
            return run_id

        def finish_run(_conn, run_id, status, stats, error=None):
            run_state["finished"].append((run_id, status, stats.rows_read, error))

        def upsert(_conn, rows):
            run_state["upserted"].append(list(rows))

        patches.extend([
            patch.object(profit, "_start_run", side_effect=start_run),
            patch.object(profit, "_finish_run", side_effect=finish_run),
            patch.object(profit, "_upsert_rows", side_effect=upsert),
        ])
        for name, value in extra.items():
            patches.append(patch.object(profit, name, value))
        return patches, connection, raw, run_state

    async def test_one_day_per_request_and_no_sids(self) -> None:
        api = _FakeProfitApi([
            _response([_record("2026-12-15", msku="M1")], 1),
            _response([_record("2026-12-16", msku="M2")], 1),
        ])
        patches, connection, raw, state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            result = await profit.sync_profit(
                date(2026, 12, 15), date(2026, 12, 16), today=date(2026, 12, 17)
            )
        self.assertEqual(result["days_succeeded"], 2)
        self.assertEqual(result["requests"], 2)
        self.assertEqual(len(api.calls), 2)
        for call, expected_day in zip(api.calls, ("2026-12-15", "2026-12-16")):
            method, path, body = call
            self.assertEqual(method, "POST")
            self.assertEqual(path, profit.ENDPOINT)
            self.assertEqual(body["startDate"], expected_day)
            self.assertEqual(body["endDate"], expected_day)
            self.assertEqual(body["currencyCode"], "CNY")
            self.assertEqual(body["length"], 10000)
            self.assertEqual(body["offset"], 0)
            self.assertNotIn("sids", body)
        self.assertEqual(
            [item[1:3] for item in state["started"]],
            [
                (profit.JOB_CODE, "2026-12-15"),
                (profit.JOB_CODE, "2026-12-16"),
            ],
        )
        self.assertEqual(
            [item[1] for item in state["finished"]], ["success", "success"]
        )
        self.assertTrue(raw.closed)

    async def test_pagination_uses_offset_and_retains_rows(self) -> None:
        api = _FakeProfitApi([
            _response(
                [_record("2026-12-16", msku="M1"), _record("2026-12-16", msku="M2")],
                3,
            ),
            _response([_record("2026-12-16", msku="M3")], 3),
        ])
        patches, _connection, _raw, state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(patch.object(profit, "PAGE_SIZE", 2))
            result = await profit.sync_profit(
                date(2026, 12, 16), date(2026, 12, 16), today=date(2026, 12, 17)
            )
        self.assertEqual([call[2]["offset"] for call in api.calls], [0, 2])
        self.assertEqual([len(batch) for batch in state["upserted"]], [2, 1])
        self.assertEqual(result["rows_read"], 3)
        self.assertEqual(result["days_succeeded"], 1)

    async def test_replay_same_primary_keys_is_idempotent(self) -> None:
        api = _FakeProfitApi([
            _response([_record("2026-12-16", msku="M1")], 1),
            _response([_record("2026-12-16", msku="M1", grossProfit="8.00")], 1),
        ])
        patches, _connection, _raw, _state = self._patched(api)
        stored: dict[tuple, tuple] = {}

        def upsert(_conn, rows):
            for row in rows:
                stored[(row[0], row[1], row[2], row[3])] = row

        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(patch.object(profit, "_upsert_rows", side_effect=upsert))
            first = await profit.sync_profit(
                date(2026, 12, 16), date(2026, 12, 16), today=date(2026, 12, 17)
            )
            second = await profit.sync_profit(
                date(2026, 12, 16), date(2026, 12, 16), today=date(2026, 12, 17)
            )
        self.assertEqual(first["rows_upserted"], 1)
        self.assertEqual(second["rows_upserted"], 1)
        self.assertEqual(len(stored), 1)
        only = next(iter(stored.values()))
        self.assertEqual(only[15], Decimal("8.00"))
        self.assertEqual(only[18], 101)

    async def test_max_pages_marks_partial_never_success(self) -> None:
        api = _FakeProfitApi([
            _response(
                [_record("2026-12-16", msku="M1"), _record("2026-12-16", msku="M2")],
                5,
            )
        ])
        patches, _connection, _raw, state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(patch.object(profit, "PAGE_SIZE", 2))
            result = await profit.sync_profit(
                date(2026, 12, 16),
                date(2026, 12, 16),
                max_pages=1,
                today=date(2026, 12, 17),
            )
        self.assertEqual(result["days_partial"], 1)
        self.assertEqual(result["days_succeeded"], 0)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(state["finished"][0][1], "partial")

    async def test_empty_t_minus_1_is_partial_not_ready_without_failure(self) -> None:
        api = _FakeProfitApi([_response([], 0)])
        patches, connection, _raw, state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            result = await profit.sync_profit(
                date(2026, 12, 16),
                date(2026, 12, 16),
                today=date(2026, 12, 17),
            )
        self.assertEqual(result["days_succeeded"], 0)
        self.assertEqual(result["days_partial"], 1)
        self.assertEqual(result["not_ready_days"], 1)
        self.assertEqual(state["finished"][0][1], "partial")
        self.assertIn("not ready", state["finished"][0][3])
        self.assertTrue(all(not batch for batch in state["upserted"]))
        self.assertTrue(
            any("not_ready" in str(sql) for sql, _params in connection.calls)
        )

    async def test_empty_historical_day_still_fails(self) -> None:
        api = _FakeProfitApi([_response([], 0)])
        patches, _connection, _raw, state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            with self.assertRaisesRegex(RuntimeError, "historical date 2026-12-15"):
                await profit.sync_profit(
                    date(2026, 12, 15),
                    date(2026, 12, 15),
                    today=date(2026, 12, 17),
                )
        self.assertEqual(state["finished"][0][1], "failed")

    async def test_default_window_keeps_earlier_success_and_marks_t_minus_1_partial(self) -> None:
        api = _FakeProfitApi([
            _response([_record("2026-12-15", msku="M1")], 1),
            _response([], 0),
        ])
        patches, _connection, _raw, state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            result = await profit.sync_profit(
                date(2026, 12, 15),
                date(2026, 12, 16),
                today=date(2026, 12, 17),
            )
        self.assertEqual(result["days_succeeded"], 1)
        self.assertEqual(result["days_partial"], 1)
        self.assertEqual(result["not_ready_days"], 1)
        self.assertEqual([item[1] for item in state["finished"]], ["success", "partial"])
        self.assertEqual(len(api.calls), 2)

    async def test_non_numeric_decimal_values_are_counted_not_silently_dropped(self) -> None:
        api = _FakeProfitApi([
            _response([_record("2026-12-16", grossProfit="1,234.00")], 1)
        ])
        patches, _connection, _raw, _state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            result = await profit.sync_profit(
                date(2026, 12, 16),
                date(2026, 12, 16),
                today=date(2026, 12, 17),
            )
        self.assertEqual(result["days_succeeded"], 1)
        self.assertEqual(result["invalid_numeric_values"], 1)
        self.assertEqual(result["invalid_numeric_fields"], {"grossProfit": 1})

    def test_decimal_rejects_non_finite_and_records_field(self) -> None:
        issues: dict[str, int] = {}
        self.assertIsNone(profit._decimal("NaN", field="grossProfit", issues=issues))
        self.assertIsNone(profit._decimal("abc", field="grossProfit", issues=issues))
        self.assertEqual(issues, {"grossProfit": 2})
        self.assertIsNone(profit._decimal("", field="grossProfit", issues=issues))
        self.assertEqual(issues, {"grossProfit": 2})

    async def test_pagination_hard_cap_prevents_infinite_loop(self) -> None:
        api = _FakeProfitApi([
            _response([_record("2026-12-16", msku="M1")], raw_data={
                "records": [_record("2026-12-16", msku="M1")]
            }),
            _response([_record("2026-12-16", msku="M2")], raw_data={
                "records": [_record("2026-12-16", msku="M2")]
            }),
        ])
        patches, _connection, _raw, state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(patch.object(profit, "PAGE_SIZE", 1))
            stack.enter_context(patch.object(profit, "MAX_PAGES_PER_DAY", 2))
            with self.assertRaisesRegex(RuntimeError, "hard cap 2 pages"):
                await profit.sync_profit(
                    date(2026, 12, 16),
                    date(2026, 12, 16),
                    today=date(2026, 12, 17),
                )
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(state["finished"][0][1], "failed")

    async def test_api_failure_marks_failed_and_stops(self) -> None:
        api = _FakeProfitApi([RuntimeError("api down"), _response([], 1)])
        patches, _connection, raw, state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            with self.assertRaisesRegex(RuntimeError, "api down"):
                await profit.sync_profit(
                    date(2026, 12, 15),
                    date(2026, 12, 16),
                    today=date(2026, 12, 17),
                )
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(state["finished"][0][1], "failed")
        self.assertEqual(state["finished"][0][3], "api down")
        self.assertTrue(raw.closed)

    async def test_jsonb_build_object_parameters_have_explicit_casts(self) -> None:
        """psycopg3 下 jsonb_build_object 变参 any 无法推断无类型 %s：所有占位符必须显式转换。"""
        scenarios = (
            ("success", [_response([_record("2026-12-16", grossProfit="bad")], 1)]),
            ("not_ready_partial", [_response([], 0)]),
        )
        for name, responses in scenarios:
            api = _FakeProfitApi(list(responses))
            patches, connection, _raw, _state = self._patched(api)
            with contextlib.ExitStack() as stack:
                for item in patches:
                    stack.enter_context(item)
                await profit.sync_profit(
                    date(2026, 12, 16),
                    date(2026, 12, 16),
                    today=date(2026, 12, 17),
                )
            blocks = [
                match.group(1)
                for sql, _params in connection.calls
                for match in re.finditer(
                    r"jsonb_build_object\((.*?)\)", sql, re.DOTALL
                )
            ]
            self.assertTrue(blocks, name)
            for block in blocks:
                untyped = re.findall(r"%s(?!\s*::)", block)
                self.assertEqual(
                    untyped,
                    [],
                    f"{name} 存在未显式转换类型的 jsonb_build_object 占位符: {block}",
                )

    async def test_sampled_run_jsonb_parameters_have_explicit_casts(self) -> None:
        api = _FakeProfitApi(
            [_response([_record("2026-12-16", msku="M1")], 5)]
        )
        patches, connection, _raw, state = self._patched(api)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(patch.object(profit, "PAGE_SIZE", 2))
            await profit.sync_profit(
                date(2026, 12, 16),
                date(2026, 12, 16),
                max_pages=1,
                today=date(2026, 12, 17),
            )
        self.assertEqual(state["finished"][0][1], "partial")
        sampled_sql = [
            sql for sql, _params in connection.calls if "max_pages_hit" in sql
        ]
        self.assertEqual(len(sampled_sql), 1)
        block = re.search(
            r"jsonb_build_object\((.*?)\)", sampled_sql[0], re.DOTALL
        ).group(1)
        self.assertEqual(re.findall(r"%s(?!\s*::)", block), [])

    async def test_resume_skips_successful_dates(self) -> None:
        api = _FakeProfitApi([_response([_record("2026-12-16")], 1)])
        patches, _connection, _raw, state = self._patched(
            api, _completed_days=MagicMock(return_value={date(2026, 12, 15)})
        )
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            result = await profit.sync_profit(
                date(2026, 12, 15),
                date(2026, 12, 16),
                resume=True,
                today=date(2026, 12, 17),
            )
        self.assertEqual(result["days_skipped"], 1)
        self.assertEqual(result["days_succeeded"], 1)
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(api.calls[0][2]["startDate"], "2026-12-16")
        self.assertEqual([item[2] for item in state["started"]], ["2026-12-16"])


class ProfitQualityAndPlatformTest(unittest.TestCase):
    def test_quality_metrics_registered_and_query_sync_run(self) -> None:
        self.assertIs(METRIC_QUERIES["profit_fact_count"], _profit_fact_count)
        self.assertIs(
            METRIC_QUERIES["profit_currency_cny_rate"], _profit_currency_cny_rate
        )
        self.assertIs(
            METRIC_QUERIES["profit_gross_profit_not_null_rate"],
            _profit_gross_profit_not_null_rate,
        )
        connection = MagicMock()
        connection.execute.return_value.fetchone.return_value = (Decimal("12"),)
        self.assertEqual(_profit_fact_count(connection, 99), Decimal("12"))
        sql, params = connection.execute.call_args.args
        self.assertIn("dwd.fact_profit_msku_daily", sql)
        self.assertEqual(params, (99,))
        self.assertEqual(_profit_currency_cny_rate(connection, 99), Decimal("12"))
        sql, params = connection.execute.call_args.args
        self.assertIn("currency_code = 'CNY'", sql)
        self.assertEqual(params, (99,))
        connection.execute.return_value.fetchone.return_value = (Decimal("90.9091"),)
        self.assertEqual(
            _profit_gross_profit_not_null_rate(connection, 99),
            Decimal("90.9091"),
        )
        sql, params = connection.execute.call_args.args
        self.assertIn("gross_profit IS NOT NULL", sql)
        self.assertIn("WHERE sync_run_id = %s", sql)
        self.assertEqual(params, (99,))

    def test_limits_capacity_and_usage_endpoint_registered(self) -> None:
        self.assertEqual(capacity_for(profit.ENDPOINT), 10)
        self.assertAlmostEqual(interval_for(profit.ENDPOINT), 0.12, places=2)
        self.assertIn("lingxing_profit_daily", ENDPOINTS)

    def test_freshness_guard_covers_profit_data_age(self) -> None:
        expectation = GUARD_EXPECTATIONS["lingxing_profit_daily"]
        self.assertEqual(expectation.max_stale_hours, 26)
        self.assertEqual(expectation.max_data_age_days, 3)
        self.assertIn("dwd.fact_profit_msku_daily", DATA_AGE_QUERIES["lingxing_profit_daily"])

    def test_run_profit_checks_quality_only_for_complete_runs(self) -> None:
        async def fake_sync(*_args, **_kwargs):
            return {"days_succeeded": 1}

        with patch.object(data_platform, "task_lock", return_value=contextlib.nullcontext()), \
             patch.object(data_platform, "sync_profit", side_effect=fake_sync), \
             patch.object(data_platform, "record_quality") as quality, \
             patch.object(data_platform, "send_ops_notification"):
            data_platform.run_profit(
                date(2026, 12, 16), date(2026, 12, 16), max_pages=1
            )
        quality.assert_not_called()

        with patch.object(data_platform, "task_lock", return_value=contextlib.nullcontext()), \
             patch.object(data_platform, "sync_profit", side_effect=fake_sync), \
             patch.object(data_platform, "record_quality") as quality, \
             patch.object(data_platform, "send_ops_notification"):
            data_platform.run_profit(date(2026, 12, 16), date(2026, 12, 16))
        quality.assert_called_once_with(("lingxing_profit_daily",))

    def test_run_profit_alerts_and_reraises_on_failure(self) -> None:
        async def fake_sync(*_args, **_kwargs):
            raise RuntimeError("boom")

        with patch.object(data_platform, "task_lock", return_value=contextlib.nullcontext()), \
             patch.object(data_platform, "sync_profit", side_effect=fake_sync), \
             patch.object(data_platform, "record_quality") as quality, \
             patch.object(data_platform, "send_ops_notification") as notify:
            with self.assertRaisesRegex(RuntimeError, "boom"):
                data_platform.run_profit(date(2026, 12, 16), date(2026, 12, 16))
        quality.assert_not_called()
        notify.assert_called_once()
        self.assertIn("MSKU利润统计同步失败", notify.call_args.args[1])

    def test_run_profit_quality_failure_has_separate_alert(self) -> None:
        async def fake_sync(*_args, **_kwargs):
            return {
                "days_succeeded": 1,
                "days_partial": 0,
                "not_ready_days": 0,
                "rows_read": 3,
            }

        with patch.object(data_platform, "task_lock", return_value=contextlib.nullcontext()), \
             patch.object(data_platform, "sync_profit", side_effect=fake_sync), \
             patch.object(data_platform, "record_quality", side_effect=RuntimeError("quality boom")), \
             patch.object(data_platform, "send_ops_notification") as notify:
            with self.assertRaisesRegex(RuntimeError, "quality boom"):
                data_platform.run_profit(date(2026, 12, 16), date(2026, 12, 16))
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "失败")
        self.assertIn("MSKU利润统计质量检查失败", notify.call_args.args[1])
        self.assertIn("数据同步已成功", notify.call_args.args[2])

    def test_run_profit_not_ready_warns_without_failing_or_quality(self) -> None:
        async def fake_sync(*_args, **_kwargs):
            return {
                "days_succeeded": 0,
                "days_partial": 1,
                "not_ready_days": 1,
                "rows_read": 0,
            }

        with patch.object(data_platform, "task_lock", return_value=contextlib.nullcontext()), \
             patch.object(data_platform, "sync_profit", side_effect=fake_sync), \
             patch.object(data_platform, "record_quality") as quality, \
             patch.object(data_platform, "send_ops_notification") as notify, \
             patch.object(data_platform, "failure_diagnostics"):
            data_platform.run_profit(date(2026, 12, 16), date(2026, 12, 16))
        quality.assert_not_called()
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "警告")
        self.assertIn("T-1 尚未就绪", notify.call_args.args[1])

    def test_run_profit_skips_quality_when_all_days_resumed(self) -> None:
        async def fake_sync(*_args, **_kwargs):
            return {
                "days_succeeded": 0,
                "days_partial": 0,
                "days_skipped": 7,
                "not_ready_days": 0,
                "rows_read": 0,
            }

        with patch.object(data_platform, "task_lock", return_value=contextlib.nullcontext()), \
             patch.object(data_platform, "sync_profit", side_effect=fake_sync), \
             patch.object(data_platform, "record_quality") as quality, \
             patch.object(data_platform, "send_ops_notification") as notify:
            data_platform.run_profit(
                date(2026, 12, 10), date(2026, 12, 16), resume=True
            )
        quality.assert_not_called()
        notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
