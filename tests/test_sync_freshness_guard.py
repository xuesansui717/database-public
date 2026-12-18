from __future__ import annotations

import sys
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_freshness_guard import (  # noqa: E402
    DATA_AGE_QUERIES,
    GUARD_EXPECTATIONS,
    REQUEST_BUDGET_DEFAULT,
    FreshnessExpectation,
    JobFreshness,
    RequestUsage,
    collect_data_age,
    collect_freshness,
    collect_request_usage,
    format_guard_report,
    format_request_budget_report,
    request_budget_limit,
    run_freshness_guard,
)
from sync_lingxing_catalog import SHANGHAI  # noqa: E402


def _result(
    job_code: str = "lingxing_purchase_order",
    label: str = "采购单",
    stale_hours: float | None = 5.0,
    failed_since: int = 0,
    max_stale_hours: float = 26,
) -> JobFreshness:
    last_success = (
        None
        if stale_hours is None
        else datetime.now(SHANGHAI).fromtimestamp(
            datetime.now(SHANGHAI).timestamp() - stale_hours * 3600, SHANGHAI
        )
    )
    return JobFreshness(
        job_code=job_code,
        label=label,
        max_stale_hours=max_stale_hours,
        last_success=last_success,
        stale_hours=stale_hours,
        failed_since=failed_since,
    )


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Connection:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((sql, params))
        return _Cursor(self.rows)


class FreshnessEvaluationTest(unittest.TestCase):
    def test_fresh_job_is_not_stale(self) -> None:
        result = _result(stale_hours=5.0)
        self.assertFalse(result.is_stale)
        self.assertIn("上次成功", result.describe())

    def test_stale_job_beyond_threshold(self) -> None:
        result = _result(stale_hours=45.2, failed_since=2)
        self.assertTrue(result.is_stale)
        description = result.describe()
        self.assertIn("[断更]", description)
        self.assertIn("45.2h", description)
        self.assertIn("已失败 2 次", description)

    def test_never_succeeded_is_stale(self) -> None:
        result = _result(stale_hours=None)
        self.assertTrue(result.is_stale)
        self.assertIn("从未成功运行", result.describe())

    def test_stale_at_exact_threshold_boundary(self) -> None:
        self.assertFalse(_result(stale_hours=26.0).is_stale)
        self.assertTrue(_result(stale_hours=26.1).is_stale)


class GuardReportTest(unittest.TestCase):
    def test_report_lists_stale_lines_and_summary(self) -> None:
        report = format_guard_report(
            (
                _result(job_code="a", label="采购单", stale_hours=30.0),
                _result(job_code="b", label="销售日报", stale_hours=5.0),
                _result(job_code="c", label="退货单", stale_hours=None),
            )
        )
        lines = report.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("采购单", lines[0])
        self.assertIn("从未成功运行", lines[1])
        self.assertIn("1/3 在岗，2 个断更", lines[2])

    def test_report_all_healthy(self) -> None:
        report = format_guard_report((_result(stale_hours=1.0),))
        self.assertEqual(report, "同步新鲜度守卫: 1/1 在岗，0 个断更")


class CollectFreshnessTest(unittest.TestCase):
    def test_collect_maps_rows_and_defaults_missing(self) -> None:
        expectations = {
            "lingxing_purchase_order": FreshnessExpectation("采购单", 26),
            "lingxing_purchase_return": FreshnessExpectation("采购退货单", 26),
        }
        last_success = datetime(2026, 9, 29, 8, 19, tzinfo=SHANGHAI)
        connection = _Connection(
            [("lingxing_purchase_order", last_success, 2.5, 0)]
        )
        results = collect_freshness(connection, expectations)
        self.assertEqual(
            [result.job_code for result in results],
            ["lingxing_purchase_order", "lingxing_purchase_return"],
        )
        healthy = results[0]
        self.assertFalse(healthy.is_stale)
        self.assertEqual(healthy.last_success, last_success)
        self.assertEqual(healthy.stale_hours, 2.5)
        missing = results[1]
        self.assertTrue(missing.is_stale)
        self.assertIsNone(missing.last_success)
        self.assertEqual(missing.failed_since, 0)
        # 查询参数应按排序后的 job_code 列表传入
        (sql, params), = connection.calls
        self.assertIn("meta.sync_run", sql)
        self.assertEqual(
            params, (["lingxing_purchase_order", "lingxing_purchase_return"],)
        )

    def test_run_guard_flags_stale_with_fake_connection(self) -> None:
        expectations = {
            "lingxing_purchase_order": FreshnessExpectation("采购单", 26),
        }
        connection = _Connection(
            [("lingxing_purchase_order", None, None, 3)]
        )
        results = run_freshness_guard(
            expectations=expectations, connection=connection
        )
        self.assertTrue(results[0].is_stale)


class GuardExpectationsConfigTest(unittest.TestCase):
    def test_thresholds_and_labels_sane(self) -> None:
        labels = [expectation.label for expectation in GUARD_EXPECTATIONS.values()]
        self.assertEqual(len(labels), len(set(labels)), "中文名不得重复")
        for expectation in GUARD_EXPECTATIONS.values():
            self.assertGreater(expectation.max_stale_hours, 0)

    def test_purchase_chain_fully_covered(self) -> None:
        for job_code in (
            "lingxing_purchase_order",
            "lingxing_purchase_plan",
            "lingxing_purchase_receipt",
            "lingxing_inbound_order",
            "lingxing_purchase_qc",
            "lingxing_purchase_return",
        ):
            self.assertIn(job_code, GUARD_EXPECTATIONS)

    def test_retired_manual_job_excluded(self) -> None:
        # 未排期的手动/退役任务不设在岗期望，避免永久误报。
        # 供应商自 2026-12-10 起已回到采购全量班次，不再属于排除项。
        self.assertNotIn("lingxing_product_performance", GUARD_EXPECTATIONS)

    def test_supplier_is_guarded_with_36h_threshold(self) -> None:
        expectation = GUARD_EXPECTATIONS.get("lingxing_supplier")
        self.assertIsNotNone(expectation, "供应商刷新已排期，必须纳入守卫")
        self.assertEqual(expectation.max_stale_hours, 36)
        self.assertIsNone(expectation.max_data_age_days)

    def test_profit_job_guarded_with_data_age(self) -> None:
        expectation = GUARD_EXPECTATIONS["lingxing_profit_daily"]
        self.assertEqual(expectation.label, "利润统计")
        self.assertEqual(expectation.max_stale_hours, 26)
        self.assertEqual(expectation.max_data_age_days, 3)
        self.assertIn("dwd.fact_profit_msku_daily", DATA_AGE_QUERIES["lingxing_profit_daily"])

    def test_supplier_within_36h_is_fresh(self) -> None:
        result = _result(
            job_code="lingxing_supplier",
            label="供应商主数据",
            stale_hours=36.0,
            max_stale_hours=36,
        )
        self.assertFalse(result.is_stale)

    def test_supplier_beyond_36h_is_stale(self) -> None:
        result = _result(
            job_code="lingxing_supplier",
            label="供应商主数据",
            stale_hours=36.1,
            max_stale_hours=36,
        )
        self.assertTrue(result.is_stale)
        self.assertIn("36.1h", result.describe())


class _RowsConnection:
    """按 SQL 内容返回不同行的假连接，用于数据年龄用例。"""

    def __init__(self, rows_by_marker):
        self.rows_by_marker = rows_by_marker
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        for marker, rows in self.rows_by_marker.items():
            if marker in sql:
                return _Cursor(rows)
        return _Cursor([])


class DataAgeTest(unittest.TestCase):
    """2026-11-05 新增:只校验"跑成功"会漏掉 rows_read=0 的空转（Review 事故）。"""

    def test_data_age_queries_target_guarded_jobs_only(self) -> None:
        for job_code, sql in DATA_AGE_QUERIES.items():
            self.assertIn(job_code, GUARD_EXPECTATIONS)
            self.assertIsNotNone(
                GUARD_EXPECTATIONS[job_code].max_data_age_days,
                f"{job_code} 有数据年龄查询但没设阈值",
            )
            self.assertTrue(sql.strip().lower().startswith("select"))

    def test_collect_data_age_reads_latest_business_date(self) -> None:
        connection = _RowsConnection(
            {"max(review_date)": [(date(2026, 9, 24),)]}
        )
        ages = collect_data_age(connection)
        self.assertEqual(ages["lingxing_product_review"], date(2026, 9, 24))
        self.assertIn("lingxing_sales_daily", ages)

    def test_review_data_age_flags_stalled_upstream(self) -> None:
        expectations = {
            "lingxing_product_review": FreshnessExpectation("商品Review", 26, 7),
        }
        connection = _RowsConnection(
            {
                "meta.sync_run": [("lingxing_product_review", None, 0.2, 0)],
                "max(review_date)": [(date(2026, 9, 24),)],
            }
        )
        results = collect_freshness(
            connection,
            expectations,
            data_age={"lingxing_product_review": date(2026, 9, 24)},
            today=date(2026, 11, 5),
        )
        result = results[0]
        self.assertFalse(result.is_run_stale)
        self.assertTrue(result.is_data_stale)
        self.assertTrue(result.is_stale)
        self.assertEqual(result.data_age_days, 42.0)
        description = result.describe()
        self.assertIn("数据停在 2026-09-24", description)
        self.assertIn("42 天前", description)

    def test_data_age_within_threshold_is_healthy(self) -> None:
        expectations = {
            "lingxing_sales_daily": FreshnessExpectation("销售日报", 26, 3),
        }
        connection = _RowsConnection(
            {"meta.sync_run": [("lingxing_sales_daily", None, 1.0, 0)]}
        )
        results = collect_freshness(
            connection,
            expectations,
            data_age={"lingxing_sales_daily": date(2026, 11, 4)},
            today=date(2026, 11, 5),
        )
        self.assertFalse(results[0].is_stale)

    def test_empty_fact_table_counts_as_stale(self) -> None:
        expectations = {
            "lingxing_product_review": FreshnessExpectation("商品Review", 26, 7),
        }
        connection = _RowsConnection(
            {"meta.sync_run": [("lingxing_product_review", None, 0.2, 0)]}
        )
        results = collect_freshness(
            connection,
            expectations,
            data_age={"lingxing_product_review": None},
            today=date(2026, 11, 5),
        )
        self.assertTrue(results[0].is_data_stale)
        self.assertIn("事实表没有任何数据", results[0].describe())

    def test_job_without_age_expectation_is_not_data_checked(self) -> None:
        expectations = {
            "lingxing_purchase_order": FreshnessExpectation("采购单", 26),
        }
        connection = _RowsConnection(
            {"meta.sync_run": [("lingxing_purchase_order", None, 1.0, 0)]}
        )
        results = collect_freshness(
            connection,
            expectations,
            data_age={"lingxing_purchase_order": date(2020, 1, 1)},
            today=date(2026, 11, 5),
        )
        self.assertFalse(results[0].data_age_checked)
        self.assertFalse(results[0].is_stale)


class KnownUpstreamStallTest(unittest.TestCase):
    """已知上游停采：抑制期内只打印、不失败；到期自动恢复告警。"""

    def _results(self, today, known_stalls):
        expectations = {
            "lingxing_product_review": FreshnessExpectation("商品Review", 26, 7),
        }
        connection = _RowsConnection(
            {"meta.sync_run": [("lingxing_product_review", None, 0.3, 0)]}
        )
        return collect_freshness(
            connection,
            expectations,
            data_age={"lingxing_product_review": date(2026, 9, 24)},
            today=today,
            known_stalls=known_stalls,
        )

    def test_suppressed_before_expiry(self) -> None:
        stalls = {"lingxing_product_review": (date(2026, 11, 30), "领星停采")}
        (result,) = self._results(date(2026, 11, 5), stalls)
        self.assertTrue(result.is_stale)
        self.assertTrue(result.is_suppressed)
        self.assertFalse(result.is_blocking)
        self.assertIn("已知停采-抑制", result.describe_suppressed())
        self.assertIn("2026-11-30", result.describe_suppressed())

    def test_expired_suppression_alerts_again(self) -> None:
        stalls = {"lingxing_product_review": (date(2026, 11, 4), "领星停采")}
        (result,) = self._results(date(2026, 11, 5), stalls)
        self.assertTrue(result.is_stale)
        self.assertFalse(result.is_suppressed)
        self.assertTrue(result.is_blocking)

    def test_report_separates_suppressed_from_blocking(self) -> None:
        stalls = {"lingxing_product_review": (date(2026, 11, 30), "领星停采")}
        results = self._results(date(2026, 11, 5), stalls) + (
            _result(job_code="lingxing_purchase_order", stale_hours=30.0),
        )
        report = format_guard_report(results)
        self.assertIn("[断更] 采购单", report)
        self.assertIn("[已知停采-抑制] 商品Review", report)
        self.assertIn("1 个断更", report)
        self.assertIn("1 个已知上游停采（已抑制）", report)

    def test_default_registry_documents_expiry(self) -> None:
        from sync_freshness_guard import KNOWN_UPSTREAM_STALLS

        for job_code, (expiry, reason) in KNOWN_UPSTREAM_STALLS.items():
            self.assertIn(job_code, GUARD_EXPECTATIONS)
            self.assertIsInstance(expiry, date)
            self.assertTrue(reason.strip())

    def test_default_review_registry_suppresses_until_2027_01_15(self) -> None:
        from sync_freshness_guard import KNOWN_UPSTREAM_STALLS

        expiry, _reason = KNOWN_UPSTREAM_STALLS["lingxing_product_review"]
        self.assertEqual(expiry, date(2027, 1, 15))
        (before,) = self._results(date(2027, 1, 15), KNOWN_UPSTREAM_STALLS)
        self.assertTrue(before.is_suppressed)
        self.assertFalse(before.is_blocking)
        self.assertIn("2027-01-15", before.describe_suppressed())
        (after,) = self._results(date(2027, 1, 16), KNOWN_UPSTREAM_STALLS)
        self.assertFalse(after.is_suppressed)
        self.assertTrue(after.is_blocking)


if __name__ == "__main__":
    unittest.main()


class RequestBudgetTest(unittest.TestCase):
    """2026-11-13：请求量异常必须在"一切成功"时也能发现。"""

    def test_collect_usage_reads_last_24h(self) -> None:
        connection = _Connection(
            [("lingxing_advertising_daily", 5753), ("lingxing_listing", 313)]
        )
        usage = collect_request_usage(connection)
        (sql, _params), = connection.calls
        self.assertIn("interval '24 hours'", sql)
        self.assertEqual(usage[0], RequestUsage("lingxing_advertising_daily", 5753))

    def test_within_budget(self) -> None:
        usage = (RequestUsage("lingxing_advertising_daily", 5753),)
        ok, report = format_request_budget_report(usage, 20000)
        self.assertTrue(ok)
        self.assertIn("5753/20000", report)
        self.assertIn("在预算内", report)

    def test_over_budget_fails_with_hint(self) -> None:
        usage = (RequestUsage("lingxing_advertising_daily", 25000),)
        ok, report = format_request_budget_report(usage, 20000)
        self.assertFalse(ok)
        self.assertIn("超出预算", report)
        self.assertIn("usage-report", report)

    def test_zero_limit_means_unbounded(self) -> None:
        usage = (RequestUsage("lingxing_advertising_daily", 999999),)
        ok, report = format_request_budget_report(usage, 0)
        self.assertTrue(ok)
        self.assertIn("未设置上限", report)

    def test_default_limit_is_generous(self) -> None:
        # 默认必须远高于当前实测 8016 次/天，否则天天误报。
        self.assertEqual(request_budget_limit(None), REQUEST_BUDGET_DEFAULT)
        self.assertGreaterEqual(REQUEST_BUDGET_DEFAULT, 16000)
