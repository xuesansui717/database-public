"""事项 189：低星评论提醒待发清单生成器的单元与静态测试。

不连接生产、不调用外部接口；用假 connection 模拟 SQL 结果。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from generate_sellersprite_low_star_alerts import (  # noqa: E402
    MISSING_RECIPIENT,
    build_alert_key,
    derive_recipients,
    generate_alerts,
)

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "sql"
SCRIPT = ROOT / "scripts"


class FakeConnection:
    def __init__(
        self,
        *,
        candidates: list[tuple],
        operators: list[str] | None = None,
        supervisors: list[str] | None = None,
        skipped_count: int = 0,
    ) -> None:
        self.candidates = candidates
        self.operators = operators or []
        self.supervisors = supervisors or []
        self.skipped_count = skipped_count
        self.seen: dict[str, tuple] = {}
        self.outbox: set[str] = set()
        self.outbox_rows: list[tuple] = []
        self.rows: list[tuple] = []
        self.rowcount = 0

    def execute(self, sql: str, params: tuple | None = None) -> "FakeConnection":
        sql = " ".join(sql.split())
        self.rows = []
        self.rowcount = 0
        if "e.marketplace IS NULL" in sql:
            self.rows = [(self.skipped_count,)]
        elif "FROM stg.sellersprite_own_parent_review" in sql:
            self.rows = list(self.candidates)
        elif "FROM mdm.channel_listing" in sql:
            self.rows = [(name,) for name in self.operators]
        elif "FROM mdm.sellersprite_review_alert_supervisor" in sql:
            self.rows = [(name,) for name in self.supervisors]
        elif "INSERT INTO dws.sellersprite_own_review_alert_seen" in sql:
            key = params[0]
            if key in self.seen:
                self.rows = []
            else:
                self.seen[key] = tuple(params)
                self.rows = [(key,)]
        elif "FROM dws.sellersprite_own_review_alert_seen" in sql:
            self.rows = [(1,)] if params and params[0] in self.seen else []
        elif "UPDATE dws.sellersprite_own_review_alert_seen" in sql:
            key = params[1] if params else None
            if key in self.seen:
                old = self.seen[key]
                self.seen[key] = old[:5] + (params[0],) + old[6:]
                self.rowcount = 1
            else:
                self.rowcount = 0
        elif "INSERT INTO dws.sellersprite_own_review_alert_outbox" in sql:
            key = params[0]
            if key in self.outbox:
                self.rows = []
            else:
                self.outbox.add(key)
                self.outbox_rows.append(tuple(params))
                self.rows = [(key,)]
        return self

    def fetchall(self) -> list[tuple]:
        return list(self.rows)

    def fetchone(self) -> tuple | None:
        return self.rows[0] if self.rows else None

    def commit(self) -> None:
        pass


def review(
    content_key: str,
    first_star: int,
    *,
    current_star: int | None = None,
    day: date = date(2026, 12, 16),
    fingerprint: str | None = None,
) -> tuple:
    """模拟 SQL 聚合后的候选行：first_star=最早观测，current_star=最新观测。"""
    return (
        "US",
        "B0TEST",
        day,
        first_star,
        first_star if current_star is None else current_star,
        content_key,
        fingerprint or f"fp-{content_key}-{first_star}",
    )


class LowStarAlertTest(unittest.TestCase):
    def setUp(self) -> None:
        self.effective = {"US": date(2026, 12, 16)}

    def test_three_star_next_day_creates_operator_and_supervisor_once(self) -> None:
        connection = FakeConnection(
            candidates=[review("ck3", 3, day=date(2026, 12, 17))],
            operators=["甲", "甲", "乙"],
            supervisors=["主管A", "主管A"],
        )
        first = generate_alerts(connection, effective_dates=self.effective)
        self.assertEqual(first["newly_seen_low_star"], 1)
        self.assertEqual(first["alerts_inserted"], 3)  # 2 运营 + 1 主管
        self.assertEqual(len(connection.outbox), 3)
        second = generate_alerts(connection, effective_dates=self.effective)
        self.assertEqual(second["newly_seen_low_star"], 0)
        self.assertEqual(second["alerts_inserted"], 0)
        self.assertEqual(second["alerts_existing"], 3)

    def test_duplicate_collection_same_content_key_only_once(self) -> None:
        connection = FakeConnection(
            candidates=[review("dup", 2), review("dup", 2)],
            operators=["甲"],
            supervisors=["主管A"],
        )
        result = generate_alerts(connection, effective_dates=self.effective)
        self.assertEqual(result["candidates"], 2)
        self.assertEqual(result["newly_seen_low_star"], 1)
        self.assertEqual(result["alerts_inserted"], 2)

    def test_dry_run_duplicate_content_key_counts_once(self) -> None:
        connection = FakeConnection(
            candidates=[review("dup", 2), review("dup", 2)],
            operators=["甲"],
            supervisors=["主管A"],
        )
        result = generate_alerts(
            connection, effective_dates=self.effective, dry_run=True
        )
        self.assertEqual(result["alerts_inserted"], 2)
        self.assertEqual(connection.outbox, set())

    def test_historical_backfill_is_excluded_by_query(self) -> None:
        # 资格 SQL 必须排除历史补录；假连接返回空结果验证整体无提醒。
        connection = FakeConnection(candidates=[], operators=["甲"])
        result = generate_alerts(connection, effective_dates=self.effective)
        self.assertEqual(result["alerts_inserted"], 0)
        from generate_sellersprite_low_star_alerts import _eligible_reviews_sql

        sql, _ = _eligible_reviews_sql(None)
        self.assertIn("r.is_backfill = false", sql)
        self.assertIn("r.first_seen_at", sql)
        self.assertIn("row_number() OVER", sql)
        self.assertIn("ORDER BY first_seen_at ASC", sql)

    def test_rating_only_decline_does_not_create_alert(self) -> None:
        connection = FakeConnection(
            candidates=[review("stars", 4, current_star=1)],
            operators=["甲"],
            supervisors=["主管A"],
        )
        result = generate_alerts(connection, effective_dates=self.effective)
        self.assertEqual(result["newly_seen_low_star"], 0)
        self.assertEqual(result["alerts_inserted"], 0)
        self.assertEqual(connection.seen["stars"][4], 4)
        self.assertEqual(connection.seen["stars"][5], 1)

    def test_empty_supervisor_keeps_checkable_placeholder(self) -> None:
        connection = FakeConnection(
            candidates=[review("nosup", 3)], operators=[], supervisors=[]
        )
        result = generate_alerts(connection, effective_dates=self.effective)
        self.assertEqual(result["alerts_inserted"], 2)
        roles = {row[8] for row in connection.outbox_rows}
        self.assertEqual(roles, {"operator", "supervisor"})
        self.assertIn(MISSING_RECIPIENT, {row[7] for row in connection.outbox_rows})
        self.assertTrue(all(row[10] for row in connection.outbox_rows))

    def test_placeholder_backfills_real_supervisor_without_duplicating_operator(self) -> None:
        connection = FakeConnection(
            candidates=[review("backfill", 2)],
            operators=["甲"],
            supervisors=[],
        )
        first = generate_alerts(connection, effective_dates=self.effective)
        self.assertEqual(first["alerts_inserted"], 2)  # 真实运营 + 主管占位
        self.assertEqual(len(connection.outbox_rows), 2)

        connection.supervisors = ["主管A"]
        second = generate_alerts(connection, effective_dates=self.effective)
        self.assertEqual(second["newly_seen_low_star"], 0)
        self.assertEqual(second["alerts_inserted"], 1)   # 仅新增真实主管
        self.assertEqual(second["alerts_existing"], 1)   # 运营真实行已存在，幂等跳过
        self.assertEqual(len(connection.outbox_rows), 3)  # 旧占位行保留
        recipient_names = {row[7] for row in connection.outbox_rows}
        self.assertIn("甲", recipient_names)
        self.assertIn("主管A", recipient_names)
        self.assertIn(MISSING_RECIPIENT, recipient_names)

    def test_unknown_marketplace_is_skipped(self) -> None:
        connection = FakeConnection(
            candidates=[], operators=["甲"], skipped_count=1
        )
        result = generate_alerts(connection, effective_dates=self.effective)
        self.assertEqual(result["skipped_no_effective_date"], 1)
        self.assertEqual(result["alerts_inserted"], 0)

    def test_derive_recipients_dedupes_same_role_only(self) -> None:
        result = derive_recipients(["甲", "甲", "乙"], ["甲", "主管A"])
        self.assertEqual(
            result,
            [
                ("operator", "甲"),
                ("operator", "乙"),
                ("supervisor", "甲"),
                ("supervisor", "主管A"),
            ],
        )

    def test_alert_key_is_stable_and_role_specific(self) -> None:
        first = build_alert_key("US", "B0", "ck", "operator", "甲")
        self.assertEqual(first, build_alert_key("US", "B0", "ck", "operator", "甲"))
        self.assertNotEqual(first, build_alert_key("US", "B0", "ck", "supervisor", "甲"))


class Migration151StaticTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sql = (SQL / "151_sellersprite_own_review_low_star_alerts.sql").read_text(
            encoding="utf-8"
        )

    def test_required_objects_and_columns(self) -> None:
        for token in (
            "ALTER TABLE stg.sellersprite_own_parent_review",
            "review_content_key text",
            "mdm.sellersprite_review_alert_supervisor",
            "mdm.sellersprite_review_alert_effective_date",
            "dws.sellersprite_own_review_alert_seen",
            "dws.sellersprite_own_review_alert_outbox",
            'ads_cn."低星评论提醒待发清单"',
            "no_messaging",
        ):
            self.assertIn(token, self.sql)

    def test_sync_job_endpoint_is_non_null_internal_uri(self) -> None:
        insert_block = self.sql.split("INSERT INTO meta.sync_job", 1)[1].split(
            "ON CONFLICT", 1
        )[0]
        self.assertIn("'internal://sellersprite_own_review_alert_outbox'", insert_block)
        self.assertIn("'sellersprite_own_review_alert_outbox'", insert_block)
        self.assertIn("'dws.sellersprite_own_review_alert_outbox'", insert_block)
        # endpoint 列对应值为非空内部 URI，不再传 NULL
        values = insert_block.split("VALUES", 1)[1]
        self.assertNotIn("\n    NULL,", values[: values.find("dws.sellersprite")])

    def test_rollback_documented(self) -> None:
        self.assertIn("-- 回滚", self.sql)
        for token in (
            "DROP VIEW IF EXISTS ads.sellersprite_own_review_alert_outbox",
            "DROP TABLE IF EXISTS dws.sellersprite_own_review_alert_outbox",
        ):
            self.assertIn(token, self.sql)

    def test_daily_sync_uses_alert_effective_date_for_late_reviews(self) -> None:
        source = (SCRIPT / "sync_sellersprite_own_reviews_daily.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("alert_effective_dates", source)
        self.assertIn("late_before=alert_late_before", source)


if __name__ == "__main__":
    unittest.main()
