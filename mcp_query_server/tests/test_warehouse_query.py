"""Warehouse.query() 的截断与参数校验测试（mcp_query_server）。

不连数据库：用假连接/假游标复现 `fetch_capped_rows` 的“取 cap+1 行”行为，
验证截断事实会被合入返回并写进 notice（P1-3）。
"""
from __future__ import annotations

import contextlib
import unittest
from types import SimpleNamespace

from warehouse import QueryError, Warehouse


class _FakeCursor:
    def __init__(self, rows: list[tuple], columns: list[str]) -> None:
        self._rows = list(rows)
        self.description = [SimpleNamespace(name=name) for name in columns]

    def fetchmany(self, size: int) -> list[tuple]:
        taken = self._rows[:size]
        self._rows = self._rows[size:]
        return taken


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor
        self.read_only = False

    def __enter__(self) -> "_FakeConnection":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def pipeline(self):
        return contextlib.nullcontext()

    def execute(self, statement: object, params: object = None) -> _FakeCursor:
        return self._cursor


def _warehouse(
    rows: list[tuple], columns: list[str] = ("n",), row_cap: int = 500
) -> Warehouse:
    settings = SimpleNamespace(
        row_cap=row_cap,
        statement_timeout_ms=60_000,
        password="test-only-password",
    )
    warehouse = Warehouse(settings, tunnel=None)
    warehouse._connect = lambda: _FakeConnection(_FakeCursor(rows, columns))  # type: ignore[method-assign]
    return warehouse


class QueryTruncationTestCase(unittest.TestCase):
    def test_600_rows_reports_truncation_and_notice(self) -> None:
        warehouse = _warehouse([(i,) for i in range(600)])
        result = warehouse.query("select generate_series(1, 600)")
        self.assertEqual(result["row_count"], 500)
        self.assertTrue(result["truncated"])
        self.assertIn("500", result["notice"])
        self.assertIn("行上限", result["notice"])

    def test_lower_max_rows_reports_truncation(self) -> None:
        warehouse = _warehouse([(i,) for i in range(10)])
        result = warehouse.query("select generate_series(1, 10)", max_rows=3)
        self.assertEqual(result["row_count"], 3)
        self.assertTrue(result["truncated"])
        self.assertIn("3", result["notice"])

    def test_exact_cap_rows_not_marked_truncated(self) -> None:
        warehouse = _warehouse([(i,) for i in range(500)])
        result = warehouse.query("select generate_series(1, 500)")
        self.assertEqual(result["row_count"], 500)
        self.assertFalse(result["truncated"])
        self.assertNotIn("notice", result)

    def test_invalid_max_rows_is_clear_parameter_error(self) -> None:
        warehouse = _warehouse([(1,)])
        with self.assertRaises(QueryError) as ctx:
            warehouse.query("select 1", max_rows="not-a-number")
        self.assertIn("max_rows", str(ctx.exception))
        self.assertIn("整数", str(ctx.exception))

    def test_numeric_string_max_rows_is_accepted(self) -> None:
        warehouse = _warehouse([(i,) for i in range(10)])
        result = warehouse.query("select generate_series(1, 10)", max_rows="4")
        self.assertEqual(result["row_count"], 4)
        self.assertTrue(result["truncated"])


if __name__ == "__main__":
    unittest.main()
