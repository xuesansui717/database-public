from __future__ import annotations

import sys
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from data_quality import _passes  # noqa: E402
from readiness import (  # noqa: E402
    SHANGHAI,
    UpstreamRequirement,
    require_upstream_success,
)
from run_nightly_pipeline import build_steps, run_pipeline  # noqa: E402
from sync_lingxing_catalog import (  # noqa: E402
    CHECKPOINT_LOOKBACK,
    SourceContext,
    _checkpoint_window,
)


class _Cursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _Connection:
    def __init__(self, row):
        self._row = row

    def execute(self, _sql, _params):
        return _Cursor(self._row)


class _DatabaseContext:
    def __init__(self, row):
        self.connection = _Connection(row)

    def __enter__(self):
        return self.connection

    def __exit__(self, *_args):
        return None


class PlatformGovernanceTest(unittest.TestCase):
    def test_checkpoint_uses_24_hour_lookback(self) -> None:
        checkpoint = datetime(2026, 8, 6, 4, tzinfo=timezone.utc)
        window_end = datetime(2026, 8, 7, 4, tzinfo=timezone.utc)
        start, end = _checkpoint_window(
            _Connection((checkpoint,)),
            SourceContext(1, 2),
            "lingxing_product",
            "default",
            full=False,
            window_end=window_end,
        )
        self.assertEqual(start, checkpoint - CHECKPOINT_LOOKBACK)
        self.assertEqual(end, window_end)

    def test_full_mode_ignores_existing_checkpoint(self) -> None:
        window_end = datetime(2026, 8, 7, 4, tzinfo=timezone.utc)
        start, end = _checkpoint_window(
            _Connection((window_end - timedelta(days=1),)),
            SourceContext(1, 2),
            "lingxing_product",
            "default",
            full=True,
            window_end=window_end,
        )
        self.assertIsNone(start)
        self.assertEqual(end, window_end)

    def test_quality_comparisons_are_explicit(self) -> None:
        self.assertTrue(_passes("eq", Decimal("1"), Decimal("1")))
        self.assertTrue(_passes("gte", Decimal("99.1"), Decimal("99")))
        self.assertFalse(_passes("lte", Decimal("2"), Decimal("1")))
        with self.assertRaises(ValueError):
            _passes("sql", Decimal("1"), Decimal("1"))

    @patch("readiness.database_connection")
    def test_readiness_accepts_today_success(self, database_connection) -> None:
        database_connection.return_value = _DatabaseContext(
            (123, datetime.now(SHANGHAI))
        )
        require_upstream_success(
            "downstream", (UpstreamRequirement("upstream"),)
        )

    @patch("readiness.database_connection")
    def test_readiness_rejects_stale_success(self, database_connection) -> None:
        database_connection.return_value = _DatabaseContext(
            (123, datetime.now(SHANGHAI) - timedelta(days=2))
        )
        with self.assertRaisesRegex(RuntimeError, "上游数据就绪门禁"):
            require_upstream_success(
                "downstream", (UpstreamRequirement("upstream"),)
            )

    def test_nightly_pipeline_uses_full_catalog_on_sunday(self) -> None:
        sunday = datetime(2026, 8, 9, 1, tzinfo=SHANGHAI)
        steps = build_steps(sunday)
        by_name = {step.name: step for step in steps}
        self.assertEqual(steps[0].arguments, ("daily-catalog", "--full"))
        self.assertEqual(by_name["FBA订单"].arguments[-1], "--reconcile")
        self.assertEqual(by_name["FBA退货"].arguments[-1], "--reconcile")
        self.assertEqual(by_name["商品Review"].arguments[-1], "--reconcile")
        self.assertEqual(
            by_name["Amazon广告日报"].arguments,
            ("sync-advertising", "--reconcile"),
        )
        self.assertEqual(steps[-9].arguments, ("publish-business",))
        self.assertEqual(steps[-8].arguments, ("audit-business-inventory",))
        self.assertEqual(steps[-7].arguments, ("sync-profit",))
        self.assertEqual(steps[-6].arguments, ("sync-feishu-business-inventory",))
        self.assertEqual(steps[-5].arguments, ("sync-feishu-parent-asins",))
        self.assertEqual(steps[-4].arguments, ("sync-feishu-advertising-parent-asins",))
        self.assertEqual(steps[-3].arguments, ("sync-feishu-fba-shipments",))
        self.assertEqual(steps[-2].arguments, ("publish-business-status",))
        self.assertEqual(steps[-1].arguments, ("check-sync-freshness",))

    @patch("run_nightly_pipeline.send_failure_report")
    @patch("run_nightly_pipeline.send_ops_notification")
    def test_nightly_pipeline_continues_after_failure(
        self, notify, failure_report
    ) -> None:
        calls = []

        def runner(command, **_kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(
                command,
                1 if len(calls) == 1 else 0,
            )

        now = datetime(2026, 8, 7, 1, tzinfo=SHANGHAI)
        results = run_pipeline(
            now=now,
            runner=runner,
        )
        # 22 步中发布及其下游（库存字段/三组飞书出库）因商品目录失败被跳过，
        # 利润统计不依赖商品目录照常执行，实际执行 17 步。
        self.assertEqual(len(calls), 17)
        self.assertEqual(results[0].status, "failed")
        self.assertTrue(all(result.status == "success" for result in results[1:13]))
        self.assertEqual(results[-9].status, "skipped")  # 发布中文业务层
        self.assertEqual(results[-8].status, "skipped")  # 核对中文库存字段
        self.assertEqual(results[-7].status, "success")  # 利润统计（独立）
        self.assertEqual(results[-6].status, "skipped")  # 同步五部门飞书库存表
        self.assertEqual(results[-5].status, "skipped")
        self.assertEqual(results[-4].status, "skipped")
        self.assertIn("商品目录", results[-4].message)
        # FBA发货表只依赖 FBA货件 + 人员负责人，仍正常运行
        self.assertEqual(results[-3].status, "success")
        self.assertEqual(results[-2].status, "success")
        # 守卫不进跳过名单：上游失败日也必须运行，此时最有价值
        self.assertEqual(results[-1].name, "同步新鲜度守卫")
        self.assertEqual(results[-1].status, "success")
        notify.assert_called_once()
        failure_report.assert_called_once()


if __name__ == "__main__":
    unittest.main()
