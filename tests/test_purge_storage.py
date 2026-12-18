from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from purge_storage import (  # noqa: E402
    BloatRow,
    ResourcePlan,
    load_plans,
    print_bloat_report,
    print_plans,
    purge_ods,
    reclaim_table,
)

MIGRATION = ROOT / "sql" / "095_stg_fact_retention.sql"


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeConnection:
    """按 SQL 内容返回配置行与统计值，避免测试连库。"""

    def __init__(self, config, stats):
        self._config = config
        self._stats = stats

    def execute(self, sql, params=None):
        if "FROM meta.stg_resource_retention" in sql:
            return _FakeCursor(self._config)
        for table, (expired, expired_bytes, total, table_bytes) in self._stats.items():
            if f"FROM {table} t" in sql:
                return _FakeCursor([(expired, expired_bytes)])
            if f"pg_total_relation_size('{table}')" in sql:
                return _FakeCursor([(total, table_bytes)])
        raise AssertionError(f"unexpected SQL: {sql}")


CONFIG = [
    ("ad_product_daily", "stg.lingxing_ad_product_daily", "report_date", 95),
    ("sales_daily", "stg.lingxing_sales_daily", "sales_date", 95),
]
STATS = {
    "stg.lingxing_ad_product_daily": (5_000_000, 1_600 * 1024**2, 6_000_000, 5_000 * 1024**2),
    "stg.lingxing_sales_daily": (0, 0, 2_400_000, 1_700 * 1024**2),
}


class PurgeStoragePlanTest(unittest.TestCase):
    def test_load_plans_computes_expired_share(self) -> None:
        plans = load_plans(_FakeConnection(CONFIG, STATS))
        self.assertEqual([plan.resource_code for plan in plans],
                         ["ad_product_daily", "sales_daily"])
        ads = plans[0]
        self.assertEqual(ads.expired_rows, 5_000_000)
        self.assertEqual(ads.total_rows, 6_000_000)
        self.assertAlmostEqual(ads.expired_pct, 83.33, places=2)
        # 无超期行的资源也必须出现在计划里，dry-run 要能显示"0 行"
        self.assertEqual(plans[1].expired_rows, 0)

    def test_resource_filter_keeps_only_requested(self) -> None:
        plans = load_plans(_FakeConnection(CONFIG, STATS), only=["sales_daily"])
        self.assertEqual([plan.resource_code for plan in plans], ["sales_daily"])

    def test_print_plans_tolerates_empty_list(self) -> None:
        print_plans([])  # 不应抛异常


class StgRetentionMigrationTest(unittest.TestCase):
    """配置与迁移文件的一致性守卫（不连库）。"""

    def setUp(self) -> None:
        self.text = MIGRATION.read_text(encoding="utf-8")

    def test_only_leaf_fact_tables_are_configured(self) -> None:
        # 有子表的父表一律不得进清理配置，否则 DELETE 会被 FK 拦下或误删明细。
        parents_with_children = {
            "stg.lingxing_fba_shipment",
            "stg.lingxing_purchase_order",
            "stg.lingxing_purchase_receipt",
            "stg.lingxing_inbound_shipment",
            "stg.lingxing_inbound_order",
            "stg.lingxing_purchase_return",
        }
        configured = set(re.findall(r"'stg\.lingxing_[a-z_]+'", self.text))
        self.assertFalse(configured & parents_with_children,
                         f"叶子表守卫失效: {configured & parents_with_children}")

    def test_retention_covers_published_ninety_day_window(self) -> None:
        days = [int(value) for value in
                re.findall(r", (\d+),\s*\n", self.text)]
        self.assertTrue(days, "未解析到保留天数")
        self.assertGreaterEqual(min(days), 95,
                                "保留期必须 ≥ 95 天，业务表按 90 天窗口发布")

    def test_procedure_does_not_drop_or_truncate(self) -> None:
        # 只看可执行语句，注释里提到"不做 VACUUM FULL"是设计说明，不算违规。
        statements = "\n".join(
            line for line in self.text.splitlines() if not line.strip().startswith("--")
        ).lower()
        self.assertNotIn("truncate", statements)
        self.assertNotIn("vacuum full", statements)
        self.assertNotIn("drop table", statements)


class BloatReportTest(unittest.TestCase):
    def test_dead_estimate_and_share(self) -> None:
        row = BloatRow("stg.x", 6 * 1024**3, 256 * 1024**2)
        self.assertAlmostEqual(row.dead_pct, 95.8, places=1)
        self.assertEqual(row.dead_estimate_bytes, 6 * 1024**3 - 256 * 1024**2)

    def test_zero_sized_table_is_safe(self) -> None:
        self.assertEqual(BloatRow("stg.x", 0, 0).dead_pct, 0.0)

    def test_print_report_handles_empty(self) -> None:
        print_bloat_report([])  # 不应抛异常


class _ReclaimConnection:
    """按表名返回 (文件大小, 估算活数据)；记录是否真的执行了 VACUUM。"""

    def __init__(self, file_bytes: int, live_bytes: int):
        self.file_bytes = file_bytes
        self.live_bytes = live_bytes
        self.vacuumed = False

    def execute(self, sql, params=None):
        if sql.strip().startswith("VACUUM"):
            self.vacuumed = True
            return _FakeCursor([])
        if "pg_total_relation_size(%s::regclass)" in sql:
            return _FakeCursor([(self.live_bytes,)])
        return _FakeCursor([(self.file_bytes, self.live_bytes)])


class ReclaimTableGuardTest(unittest.TestCase):
    def test_refuses_when_live_data_exceeds_limit(self) -> None:
        connection = _ReclaimConnection(6 * 1024**3, 5 * 1024**3)
        ok = reclaim_table(connection, "stg.big", execute=True, max_live_gb=3.0)
        self.assertFalse(ok)
        self.assertFalse(connection.vacuumed, "超限表不得执行 VACUUM FULL")

    def test_missing_table_is_reported_not_raised(self) -> None:
        class _Missing(_ReclaimConnection):
            def execute(self, sql, params=None):
                return _FakeCursor([])

        ok = reclaim_table(_Missing(0, 0), "stg.nope", execute=True, max_live_gb=3.0)
        self.assertFalse(ok)

    def test_dry_run_does_not_vacuum(self) -> None:
        connection = _ReclaimConnection(6 * 1024**3, 200 * 1024**2)
        ok = reclaim_table(connection, "stg.shell", execute=False, max_live_gb=3.0)
        self.assertTrue(ok)
        self.assertFalse(connection.vacuumed)


class OdsWallClockGuardTest(unittest.TestCase):
    class _TimeoutError(Exception):
        sqlstate = "57014"

    class _Connection:
        def __init__(self, *, timeout_first: bool = True):
            self.timeout_first = timeout_first
            self.calls: list[tuple[str, object]] = []

        def execute(self, sql, params=None):
            normalized = " ".join(sql.split())
            self.calls.append((normalized, params))
            if "FROM meta.ods_resource_retention" in normalized:
                return _FakeCursor([("big",), ("small",)])
            if normalized.startswith("CALL") and params == ("big",):
                if self.timeout_first:
                    raise OdsWallClockGuardTest._TimeoutError("statement timeout")
                raise RuntimeError("real database error")
            return _FakeCursor([])

    def test_statement_timeout_defers_without_failing_service(self) -> None:
        connection = self._Connection(timeout_first=True)
        failures = purge_ods(
            connection,
            deadline=__import__("time").monotonic() + 120,
            per_call_minutes=1,
        )
        self.assertEqual(failures, 0)
        sql = [item[0] for item in connection.calls]
        self.assertTrue(any("set_config('statement_timeout'" in item for item in sql))
        self.assertTrue(any(item.startswith("CALL") for item in sql))
        self.assertTrue(any("UPDATE meta.ods_retention_log" in item for item in sql))
        self.assertTrue(any("'0'" in item for item in sql if "set_config" in item))

    def test_real_error_still_fails_service(self) -> None:
        connection = self._Connection(timeout_first=False)
        failures = purge_ods(
            connection,
            deadline=__import__("time").monotonic() + 120,
            per_call_minutes=1,
        )
        self.assertEqual(failures, 1)


class OdsDecoupleMigrationTest(unittest.TestCase):
    """迁移 099 的结构守卫（不连库）。"""

    def setUp(self) -> None:
        self.sql = (ROOT / "sql" / "099_decouple_ods_audit_pointer_fk.sql").read_text(
            encoding="utf-8"
        )

    def test_drops_only_dwd_dws_mdm_constraints(self) -> None:
        drops = re.findall(r"ALTER TABLE ([\w.]+)\s+DROP CONSTRAINT", self.sql)
        self.assertEqual(len(drops), 23, f"应删 23 个外键，实际 {len(drops)}")
        for table in drops:
            self.assertTrue(
                table.startswith(("dwd.", "dws.", "mdm.")),
                f"不得删除 STG 侧外键: {table}",
            )

    def test_keeps_columns_and_indexes(self) -> None:
        lowered = self.sql.lower()
        self.assertNotIn("drop column", lowered)
        self.assertNotIn("drop index", lowered)

    def test_guard_narrowed_to_stg_only(self) -> None:
        body = self.sql[self.sql.index("CREATE OR REPLACE FUNCTION meta.ods_raw_still_referenced"):]
        body = body[: body.index("$$;") + 3]
        self.assertEqual(re.findall(r"FROM (\w+)\.", body).count("stg"), 27)
        for schema in ("dwd", "dws", "mdm"):
            self.assertNotIn(f"FROM {schema}.", body)

    def test_asserts_final_state(self) -> None:
        self.assertIn("v_non_stg <> 0", self.sql)
        self.assertIn("v_stg <> 27", self.sql)


class ResourcePlanTest(unittest.TestCase):
    def test_zero_rows_share_is_safe(self) -> None:
        plan = ResourcePlan("x", "stg.x", "d", 95, 0, 0, 0, 0)
        self.assertEqual(plan.expired_pct, 0.0)


if __name__ == "__main__":
    unittest.main()
