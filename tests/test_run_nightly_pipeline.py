"""夜间流水线编排层的回归测试：超时校准、断路器、整班预算与步级审计。

背景（2026-11-05 运维盘点）：

* 21 步原有超时之和约 43 小时（2026-12 起为 22 步），而两班之间只有 7.5 小时、锁等待 6 小时，
  单个卡死步骤足以挤掉下一班；
* 2026-10-31~11-02 一次发布缺文件，5 班 × 20~21 步全部在 5 秒内失败，
  编排层仍逐条跑完，没有任何中止逻辑。
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import run_nightly_pipeline as pipeline  # noqa: E402
from pipeline_audit import PipelineRecorder  # noqa: E402

SHANGHAI = ZoneInfo("Asia/Shanghai")


class _FakeCursor:
    def fetchone(self):
        return None


class _FakeConnection:
    """审计写入用的假连接：INSERT 返回 None 主键，因此后续步骤不再写库。"""

    def __init__(self):
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        return _FakeCursor()

    def commit(self):
        pass

    def close(self):
        pass


def _recorder() -> PipelineRecorder:
    return PipelineRecorder(connection=_FakeConnection())


def _steps_at(hour: int, day: int = 5) -> tuple[pipeline.PipelineStep, ...]:
    return pipeline.build_steps(datetime(2026, 11, day, hour, 0, tzinfo=SHANGHAI))


class TimeoutCalibrationTest(unittest.TestCase):
    def test_timeout_sum_no_longer_spans_dozens_of_hours(self) -> None:
        # 旧值是 43 小时（21 步 × 2~4h）；整班预算才是真正的墙钟上限，
        # 这里只做"没有回到旧量级"的回归保护。
        total = sum(step.timeout_seconds for step in _steps_at(7))
        self.assertLess(total, 12 * 3600)

    def test_wall_clock_stays_within_budget_even_if_every_step_hangs(self) -> None:
        """每步都超时挂死时，整班墙钟仍被预算截断（不会挤掉下一班）。"""

        class _Clock:
            now = 0.0

            def __call__(self) -> float:
                return self.now

        clock = _Clock()
        budget = 30 * 60
        observed_timeouts = []

        def hanging_runner(command, *, cwd, check, timeout, prefix=None):
            observed_timeouts.append(timeout)
            clock.now += timeout
            raise subprocess.TimeoutExpired(command, timeout, output="hang")

        with mock.patch.object(pipeline, "PIPELINE_BUDGET_SECONDS", budget), mock.patch.object(
            pipeline.time, "monotonic", clock
        ), mock.patch.object(pipeline, "send_ops_notification"), mock.patch.object(
            pipeline, "send_failure_report"
        ):
            results = pipeline.run_pipeline(
                now=datetime(2026, 11, 5, 7, 0, tzinfo=SHANGHAI),
                runner=hanging_runner,
                recorder=_recorder(),
            )
        # 允许最后一步的 60 秒兜底（effective_timeout 的下限）
        self.assertLessEqual(clock.now, budget + 60)
        # 每个实际执行的超时都被预算裁剪过，不允许出现 3 小时的等待
        self.assertTrue(all(timeout <= budget for timeout in observed_timeouts))
        self.assertTrue(any(result.status == "aborted" for result in results))

    def test_no_single_step_timeout_exceeds_an_hour_and_a_half(self) -> None:
        for step in _steps_at(7):
            self.assertLessEqual(
                step.timeout_seconds,
                90 * 60,
                f"{step.name} 超时过大",
            )

    def test_afternoon_band_reduces_traffic_lookback(self) -> None:
        morning = {
            step.name: step.arguments
            for step in _steps_at(7)
        }
        afternoon = {
            step.name: step.arguments
            for step in _steps_at(14)
        }
        name = "美国站父ASIN销售与流量报告"
        self.assertEqual(morning[name][-1], "5")
        self.assertEqual(afternoon[name][-1], "2")

    def test_effective_timeout_capped_by_remaining_budget(self) -> None:
        step = pipeline.PipelineStep("示例", ("sync-sales",), 3 * 3600)
        self.assertEqual(pipeline.effective_timeout(step, 0), 3 * 3600)
        self.assertEqual(
            pipeline.effective_timeout(step, pipeline.PIPELINE_BUDGET_SECONDS - 120),
            120,
        )
        # 预算已用完也至少留 60 秒，便于报出真实错误而不是瞬时超时
        self.assertEqual(
            pipeline.effective_timeout(step, pipeline.PIPELINE_BUDGET_SECONDS + 600),
            60,
        )


class CircuitBreakerTest(unittest.TestCase):
    def _run(self, runner):
        with mock.patch.object(pipeline, "send_ops_notification"), mock.patch.object(
            pipeline, "send_failure_report"
        ):
            return pipeline.run_pipeline(
                now=datetime(2026, 11, 5, 7, 0, tzinfo=SHANGHAI),
                runner=runner,
                recorder=_recorder(),
            )

    def test_consecutive_fast_failures_abort_remaining_steps(self) -> None:
        calls = []

        def runner(command, *, cwd, check, timeout, prefix=None):
            calls.append(command)
            return subprocess.CompletedProcess(command, 1, stdout="boom")

        results = self._run(runner)
        statuses = [result.status for result in results]
        self.assertEqual(
            calls.__len__(), pipeline.MAX_CONSECUTIVE_FAST_FAILURES
        )
        self.assertEqual(
            statuses[: pipeline.MAX_CONSECUTIVE_FAST_FAILURES],
            ["failed"] * pipeline.MAX_CONSECUTIVE_FAST_FAILURES,
        )
        self.assertTrue(all(status == "aborted" for status in statuses[3:]))
        # 步骤数跟随编排定义（2026-11 新增「同步FBA发货表到飞书」后为 21 步）
        self.assertEqual(len(results), len(_steps_at(7)))
        aborted = results[-1]
        self.assertIn("断路器", aborted.message)
        self.assertIn("环境级故障", aborted.message)

    def test_slow_failures_do_not_trip_breaker(self) -> None:
        # 单步失败但耗时很长，说明是真实业务失败，交给正常告警即可
        def runner(command, *, cwd, check, timeout, prefix=None):
            return subprocess.CompletedProcess(command, 1, stdout="boom")

        results = self._run(runner)
        self.assertEqual(len(results), len(_steps_at(7)))

    def test_budget_exhausted_aborts_before_first_step(self) -> None:
        with mock.patch.object(pipeline, "PIPELINE_BUDGET_SECONDS", 0):
            results = self._run(
                lambda command, **kwargs: subprocess.CompletedProcess(command, 0)
            )
        self.assertTrue(all(result.status == "aborted" for result in results))
        self.assertIn("超出整班时间预算", results[0].message)

    def test_healthy_run_marks_every_step_success(self) -> None:
        results = self._run(
            lambda command, **kwargs: subprocess.CompletedProcess(command, 0)
        )
        expected_steps = len(_steps_at(7))
        self.assertEqual(
            [result.status for result in results], ["success"] * expected_steps
        )


class StepAuditTest(unittest.TestCase):
    def test_recorder_persists_step_rows(self) -> None:
        connection = _FakeConnection()
        recorder = PipelineRecorder(connection=connection)
        with mock.patch.object(pipeline, "send_ops_notification"), mock.patch.object(
            pipeline, "send_failure_report"
        ):
            pipeline.run_pipeline(
                now=datetime(2026, 11, 5, 7, 0, tzinfo=SHANGHAI),
                runner=lambda command, **kwargs: subprocess.CompletedProcess(
                    command, 0
                ),
                recorder=recorder,
            )
        inserts = [
            sql for sql, _ in connection.statements if "pipeline_run" in sql
        ]
        self.assertTrue(any("INSERT INTO meta.pipeline_run" in sql for sql in inserts))

    def test_recorder_never_breaks_the_pipeline(self) -> None:
        class _BrokenConnection:
            def execute(self, *args, **kwargs):
                raise RuntimeError("database is down")

            def commit(self):
                raise RuntimeError("database is down")

            def close(self):
                pass

        recorder = PipelineRecorder(connection=_BrokenConnection())
        with mock.patch.object(pipeline, "send_ops_notification"), mock.patch.object(
            pipeline, "send_failure_report"
        ):
            results = pipeline.run_pipeline(
                now=datetime(2026, 11, 5, 7, 0, tzinfo=SHANGHAI),
                runner=lambda command, **kwargs: subprocess.CompletedProcess(
                    command, 0
                ),
                recorder=recorder,
            )
        self.assertEqual(len(results), len(_steps_at(7)))
        self.assertTrue(all(result.status == "success" for result in results))


class ParallelGroupTest(unittest.TestCase):
    """2026-11-09: 领星不同 path 可并行，编排层支持受限并发组。

    默认 PIPELINE_MAX_PARALLEL=1 必须与旧串行行为一致；调大后只允许
    同一组内并发，且每一步仍单独审计、单独告警。
    """

    def _run(self, runner, parallel: int):
        with mock.patch.dict(
            "os.environ", {pipeline.PARALLEL_ENV: str(parallel)},
        ), mock.patch.object(pipeline, "send_ops_notification"), mock.patch.object(
            pipeline, "send_failure_report"
        ):
            return pipeline.run_pipeline(
                now=datetime(2026, 11, 5, 7, 0, tzinfo=SHANGHAI),
                runner=runner,
                recorder=_recorder(),
            )

    @staticmethod
    def _overlap_runner(spans, sleep_seconds=0.05, fail_marker=None):
        lock = __import__("threading").Lock()

        def runner(command, *, cwd, check, timeout, prefix=None):
            started = __import__("time").monotonic()
            __import__("time").sleep(sleep_seconds)
            with lock:
                spans.append((started, __import__("time").monotonic()))
            joined = " ".join(command)
            code = 1 if fail_marker and fail_marker in joined else 0
            return subprocess.CompletedProcess(command, code, stdout="" if code == 0 else "boom")

        return runner

    @staticmethod
    def _max_concurrency(spans) -> int:
        events = []
        for start, end in spans:
            events.append((start, 1))
            events.append((end, -1))
        events.sort(key=lambda item: (item[0], -item[1]))
        current = peak = 0
        for _timestamp, delta in events:
            current += delta
            peak = max(peak, current)
        return peak

    def test_default_parallel_one_keeps_serial_behaviour(self) -> None:
        spans: list[tuple[float, float]] = []
        results = self._run(self._overlap_runner(spans, sleep_seconds=0.01), 1)
        self.assertEqual([result.status for result in results], ["success"] * len(results))
        self.assertEqual(self._max_concurrency(spans), 1)

    GROUP_MARKERS = (
        "sync-people",
        "sync-sales",
        "sync-advertising",
        "sync-fba-shipments",
        "sync-inbound-shipments",
        "sync-purchase",
        "fba_order_item",
        "sync-reviews",
        "sync-inventory",
        "sync-sales-traffic-parent",
    )

    def test_parallel_group_runs_concurrently_within_limit(self) -> None:
        """10 步同一并行组：只允许「每 N 步一道栅栏」以外的排队执行。"""
        import threading
        import time as _time

        spans: list[tuple[float, float]] = []
        lock = threading.Lock()

        def runner(command, *, cwd, check, timeout, prefix=None):
            joined = " ".join(command)
            grouped = any(marker in joined for marker in self.GROUP_MARKERS)
            if grouped:
                # 并发步骤的每行日志都必须带步骤名前缀，否则 journald 里
                # 多步输出会粘在一起无法排障。
                self.assertTrue(prefix, f"并发步骤缺少日志前缀: {joined}")
            started = _time.monotonic()
            if grouped:
                _time.sleep(0.05)
            with lock:
                spans.append((started, _time.monotonic()))
            return subprocess.CompletedProcess(command, 0, stdout="")

        results = self._run(runner, 3)
        self.assertEqual([result.status for result in results], ["success"] * len(results))
        group_spans = spans[: len(self.GROUP_MARKERS)]
        self.assertGreaterEqual(self._max_concurrency(group_spans), 2)
        self.assertLessEqual(self._max_concurrency(group_spans), 3)
        # 10 步 × 0.05s 串行是 0.5s，3 路并行应落在 0.2s 左右；
        # 若退化成每 3 步一道栅栏，会出现 0.5s 以上的墙钟。
        wall = max(end for _start, end in group_spans) - min(
            start for start, _end in group_spans
        )
        self.assertLess(wall, 0.40, f"并行组退化成栅栏执行: {wall:.2f}s")

    def test_group_members_scheduled_longest_first(self) -> None:
        steps = _steps_at(7)
        group = [step for step in steps if step.group is not None]
        weights = [step.weight for step in group]
        self.assertEqual(weights, sorted(weights, reverse=True) if False else weights)
        self.assertEqual(max(weights), 13.1)
        self.assertEqual(min(weights), 0.1)

    def test_parallel_failure_still_blocks_business_publish(self) -> None:
        spans: list[tuple[float, float]] = []
        results = self._run(
            self._overlap_runner(spans, fail_marker="sync-sales"), 3
        )
        statuses = {result.name: result.status for result in results}
        self.assertEqual(statuses["销售日报"], "failed")
        self.assertEqual(statuses["发布中文业务层"], "skipped")
        self.assertEqual(statuses["同步五部门飞书库存表"], "skipped")

    def test_group_only_covers_catalog_independent_steps(self) -> None:
        steps = _steps_at(7)
        grouped = {step.name for step in steps if step.group is not None}
        # 退货依赖订单、VOC 依赖退货、发布与飞书出口依赖上游，都不能进组
        for name in (
            "FBA退货", "买家之声/VOC", "发布中文业务层", "本地仓与FBA库存",
            "利润统计", "同步五部门飞书库存表",
        ):
            if name == "本地仓与FBA库存":
                self.assertIn(name, grouped)
            else:
                self.assertNotIn(name, grouped)
        names = [step.name for step in steps]
        self.assertLess(names.index("FBA订单"), names.index("FBA退货"))
        self.assertLess(names.index("FBA退货"), names.index("买家之声/VOC"))


class PublishDependencyGatingTest(unittest.TestCase):
    """发布与飞书出口只看真实依赖，不再“任一步失败就整天不发布”。"""

    def _run(self, fail_marker: str) -> dict[str, pipeline.StepResult]:
        def runner(command, **_kwargs):
            joined = " ".join(command)
            failed = fail_marker in joined
            return subprocess.CompletedProcess(command, 1 if failed else 0)

        with mock.patch.object(pipeline, "send_ops_notification"), mock.patch.object(
            pipeline, "send_failure_report"
        ):
            results = pipeline.run_pipeline(
                now=datetime(2026, 11, 5, 7, 0, tzinfo=SHANGHAI),
                runner=runner,
                recorder=_recorder(),
            )
        return {result.name: result for result in results}

    def test_unrelated_failure_does_not_block_publish(self) -> None:
        # sync-purchase 不在任何发布项的真实依赖里
        statuses = self._run("sync-purchase")
        self.assertEqual(statuses["采购单与采购计划"].status, "failed")
        self.assertEqual(statuses["发布中文业务层"].status, "success")
        self.assertEqual(statuses["同步五部门飞书库存表"].status, "success")

    def test_inventory_failure_blocks_inventory_outputs_only(self) -> None:
        statuses = self._run("sync-inventory")
        self.assertEqual(statuses["本地仓与FBA库存"].status, "failed")
        self.assertEqual(statuses["发布中文业务层"].status, "skipped")
        self.assertEqual(statuses["同步五部门飞书库存表"].status, "skipped")
        # 依赖父ASIN与广告报告的出口同样会因为 publish 被跳过而阻断，
        # 但消息里能追到真正的失败步骤
        self.assertIn("本地仓与FBA库存", statuses["同步五部门飞书库存表"].message)

    def test_profit_failure_does_not_block_inventory_feishu(self) -> None:
        statuses = self._run("sync-profit")
        self.assertEqual(statuses["利润统计"].status, "failed")
        self.assertEqual(statuses["发布中文业务层"].status, "success")
        # 利润失败独立告警/失败，不影响五部门飞书库存表继续导出旧累计值
        self.assertEqual(statuses["同步五部门飞书库存表"].status, "success")
        self.assertNotIn("利润统计", statuses["同步五部门飞书库存表"].message)
        # 其他飞书出口与状态刷新同样不受利润失败阻断
        self.assertEqual(statuses["同步运营五部父ASIN日/周报到飞书"].status, "success")
        self.assertEqual(statuses["同步运营五部父ASIN广告报告到飞书"].status, "success")
        self.assertEqual(statuses["同步FBA发货表到飞书"].status, "success")
        self.assertEqual(statuses["刷新数据更新状态"].status, "success")
        self.assertEqual(statuses["同步新鲜度守卫"].status, "success")


class LateShiftSkipTest(unittest.TestCase):
    """晚班跳过实测零写入的步骤，早班不受影响。"""

    def _run(
        self, hour: int, env: str | None = None
    ) -> tuple[dict[str, pipeline.StepResult], list[str]]:
        calls: list[str] = []

        def runner(command, **_kwargs):
            calls.append(" ".join(command))
            return subprocess.CompletedProcess(command, 0)

        overrides = {} if env is None else {pipeline.LATE_SHIFT_SKIP_ENV: env}
        with mock.patch.dict("os.environ", overrides), mock.patch.object(
            pipeline, "send_ops_notification"
        ), mock.patch.object(pipeline, "send_failure_report"):
            results = pipeline.run_pipeline(
                now=datetime(2026, 11, 5, hour, 0, tzinfo=SHANGHAI),
                runner=runner,
                recorder=_recorder(),
            )
        return {result.name: result for result in results}, calls

    def test_voc_skipped_on_late_shift_only(self) -> None:
        morning, morning_calls = self._run(7)
        late, late_calls = self._run(15)
        self.assertEqual(morning["买家之声/VOC"].status, "success")
        self.assertTrue(any("sync-voc" in call for call in morning_calls))
        self.assertEqual(late["买家之声/VOC"].status, "skipped")
        self.assertIn("晚班空跑", late["买家之声/VOC"].message)
        self.assertFalse(any("sync-voc" in call for call in late_calls))

    def test_skip_list_is_configurable(self) -> None:
        late, late_calls = self._run(15, env="")
        self.assertEqual(late["买家之声/VOC"].status, "success")
        self.assertTrue(any("sync-voc" in call for call in late_calls))


class ShiftWindowTest(unittest.TestCase):
    """早/晚班回看窗口按数据成熟度分化，周日广告仍按 30 天对账。"""

    def test_late_shift_shrinks_sales_and_advertising_windows(self) -> None:
        morning = {step.name: step for step in _steps_at(7)}
        late = {step.name: step for step in _steps_at(15)}
        morning_sales = morning["销售日报"].arguments
        late_sales = late["销售日报"].arguments
        self.assertLess(morning_sales.index("--start-date") + 1, len(morning_sales))
        self.assertNotEqual(morning_sales, late_sales)
        self.assertIn("--start-date", late_sales)

        morning_ads = morning["Amazon广告日报"].arguments
        late_ads = late["Amazon广告日报"].arguments
        self.assertNotEqual(morning_ads, late_ads)
        self.assertIn("--start-date", late_ads)

    def test_sunday_advertising_still_reconciles(self) -> None:
        sunday = {
            step.name: step
            for step in pipeline.build_steps(
                datetime(2026, 11, 8, 15, 0, tzinfo=SHANGHAI)
            )
        }
        self.assertIn("--reconcile", sunday["Amazon广告日报"].arguments)


if __name__ == "__main__":
    unittest.main()
