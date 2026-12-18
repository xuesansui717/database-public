#!/usr/bin/env python3
"""串行执行公司数据夜间任务；单步失败后记录并继续下一步。"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Thread
from typing import Callable, Sequence
from zoneinfo import ZoneInfo

from notify_ops import send_failure_report, send_ops_notification
from pipeline_audit import PipelineRecorder


ROOT = Path(__file__).resolve().parents[1]
DATA_PLATFORM = ROOT / "scripts" / "data_platform.py"
SHANGHAI = ZoneInfo("Asia/Shanghai")
# 门禁用的“可用于下游”状态：只有真正跑成功（或按配置主动暂停）才算好。
# skipped 表示被上游失败或班次策略拦下，对下游仍是缺口。
NON_FAILURE_STATUSES = {"success", "paused"}
# 告警用的“不算失败”状态：主动跳过（晚班空跑步骤、发布被上游阻断）不该单独触发
# 失败告警；真正的失败步骤本身一定会出现在失败列表里。
NOT_ALERT_STATUSES = {"success", "paused", "skipped"}
# 断路器：连续若干步都在几十秒内以非零退出码失败，说明是环境级故障
# （发布缺文件、数据库不可达、依赖缺失），继续逐条跑完 22 步毫无价值，
# 只会把同一份 traceback 重复 21 次并刷屏告警。2026-10-31~11-02 的
# ImportError 事故即属此类：5 班全量秒失败，共约 100 次步级失败。
FAST_FAILURE_SECONDS = 5.0
MAX_CONSECUTIVE_FAST_FAILURES = 3
# 整班时间预算：两步之间的合法间隔只有 7.5 小时，单班必须在此之前收尾，
# 否则下一班要排队等锁。超预算后剩余步骤标记 aborted，由告警让人处理。
PIPELINE_BUDGET_SECONDS = int(os.getenv("PIPELINE_BUDGET_SECONDS", str(4 * 3600)))
RETRYABLE_STEP_MARKERS = (
    "请求过于频繁",
    "code=103",
    "http 429",
    "status=429",
    "temporarily unavailable",
    "service unavailable",
    "connection reset",
    "connection refused",
    "请求连接异常",
    "timed out",
    "timeout",
    "502",
    "503",
    "504",
)
STEP_RETRY_DELAY_MIN = 30.0
STEP_RETRY_DELAY_MAX = 60.0


def business_table_publish_enabled() -> bool:
    return "true" == os.getenv(
        "ENABLE_BUSINESS_TABLE_PUBLISH", "true"
    ).strip().lower()


ABA_TOKEN_ENV = "FEISHU_ABA_SEARCH_TERMS_TOKEN"
ABA_GROUPS_ENV = "ABA_RANK_SHEET_GROUPS"
ABA_SESSION_ENV = "LINGXING_ADS_SESSION_FILE"
ABA_DEFAULT_SESSION_PATH = Path("/opt/shujuku/shared/lingxing-ads-session.json")
ABA_LOGIN_CREDENTIALS_ENV = "LINGXING_ERP_CREDENTIALS_FILE"
ABA_EXTRA_WORKBOOKS_ENV = "ABA_EXTRA_WORKBOOKS"
ABA_EXCEL_TOKEN_ENV = "FEISHU_ABA_EXCEL_FILE_TOKEN"


def _aba_login_credentials_path() -> Path:
    value = os.getenv(ABA_LOGIN_CREDENTIALS_ENV, "").strip()
    return Path(value).expanduser() if value else Path.home() / ".config" / "lingxing-login.json"


def aba_extra_workbooks() -> tuple[list[dict[str, str]], str | None]:
    """解析 ABA_EXTRA_WORKBOOKS（部门工作簿 JSON 数组）。

    返回 (工作簿列表, 错误信息)；未配置时返回 ([], None)。
    每项格式: {"name": "部门名", "token": "spreadsheet_token"}。
    """
    raw = os.getenv(ABA_EXTRA_WORKBOOKS_ENV, "").strip()
    if not raw:
        return [], None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return [], f"{ABA_EXTRA_WORKBOOKS_ENV} 不是合法 JSON"
    if not isinstance(value, list) or not value:
        return [], f"{ABA_EXTRA_WORKBOOKS_ENV} 必须是非空数组"
    workbooks: list[dict[str, str]] = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            return [], f"{ABA_EXTRA_WORKBOOKS_ENV} 第 {index} 项必须是对象"
        token = str(item.get("token") or "").strip()
        if not token:
            return [], f"{ABA_EXTRA_WORKBOOKS_ENV} 第 {index} 项缺少 token"
        name = str(item.get("name") or "").strip() or token
        workbooks.append({"name": name, "token": token})
    return workbooks, None


def aba_config_problems() -> list[str]:
    """自包含检查 ABA 步骤所需配置；刻意不 import 业务模块——
    2026-11-02 事故正是发布缺失 lingxing_ads_web.py 导致流水线在
    import 期崩溃，缺配置必须能在这里被安全降级为 paused。"""
    problems: list[str] = []
    if not os.getenv(ABA_TOKEN_ENV, "").strip():
        problems.append(f"{ABA_TOKEN_ENV} 未配置")
    raw_groups = os.getenv(ABA_GROUPS_ENV, "").strip()
    if raw_groups:
        # 不配置即默认单张“排名表”；配置时必须是合法非空 JSON 对象
        try:
            groups = json.loads(raw_groups)
        except json.JSONDecodeError:
            problems.append(f"{ABA_GROUPS_ENV} 不是合法 JSON")
        else:
            if not isinstance(groups, dict) or not groups:
                problems.append(f"{ABA_GROUPS_ENV} 必须是非空对象")
    session_path = Path(
        os.getenv(ABA_SESSION_ENV, "").strip() or ABA_DEFAULT_SESSION_PATH
    )
    login_credentials = _aba_login_credentials_path()
    # 会话文件缺失但配了 ERP 登录凭证时，同步脚本会自动登录生成会话
    if not session_path.is_file() and not login_credentials.is_file():
        problems.append(
            f"领星会话文件不存在且未配置自动登录凭证: {session_path} / {login_credentials}"
        )
    _workbooks, workbook_error = aba_extra_workbooks()
    if workbook_error:
        problems.append(workbook_error)
    return problems


# 2026-11-09: 领星不同 path 可以并行（实测 code=3001008 只拦同一 path），
# 因此把“商品目录之后、彼此无依赖”的步骤放进同一个并行组。默认并发 1，
# 即完全保持原串行行为；确认稳定后由 systemd Environment 调大。
PARALLEL_ENV = "PIPELINE_MAX_PARALLEL"
PARALLEL_DEFAULT = 1
PARALLEL_MAX = 4


def max_parallel_steps() -> int:
    raw = os.getenv(PARALLEL_ENV, str(PARALLEL_DEFAULT)).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        print(f"忽略非法 {PARALLEL_ENV}={raw!r}，按 {PARALLEL_DEFAULT} 处理", flush=True)
        return PARALLEL_DEFAULT
    return max(1, min(value, PARALLEL_MAX))


@dataclass(frozen=True)
class PipelineStep:
    name: str
    arguments: tuple[str, ...]
    timeout_seconds: int
    group: str | None = None
    # 实测平均耗时（分钟），只用于并行组内"长的先起跑"，避免长尾单步
    # 最后才开始。不影响超时、顺序依赖或审计。
    weight: float = 1.0


@dataclass(frozen=True)
class StepResult:
    name: str
    status: str
    return_code: int | None
    elapsed_seconds: float
    message: str = ""


Runner = Callable[..., subprocess.CompletedProcess]


def run_streaming(
    command: Sequence[str],
    *,
    cwd: Path,
    check: bool = False,
    timeout: int | None = None,
    prefix: str | None = None,
) -> subprocess.CompletedProcess:
    """Run a child process with live logs while retaining a failure tail.

    并发组里多个步骤的日志会交错，`prefix` 给每一行加上步骤名，
    保证 journald 里每一行都能归属到具体步骤（排障时非常关键）。
    """
    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    tail: deque[str] = deque(maxlen=80)

    def forward_output() -> None:
        if process.stdout is None:
            return
        for line in process.stdout:
            tail.append(line.rstrip())
            if prefix:
                print(f"{prefix}{line}", end="", flush=True)
            else:
                print(line, end="", flush=True)

    output_thread = Thread(target=forward_output, daemon=True)
    output_thread.start()
    try:
        return_code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        process.kill()
        process.wait()
        output_thread.join(timeout=5)
        raise subprocess.TimeoutExpired(
            command,
            timeout,
            output="\n".join(tail),
        ) from error
    output_thread.join(timeout=5)
    completed = subprocess.CompletedProcess(
        command,
        return_code,
        stdout="\n".join(tail),
    )
    if check and return_code:
        raise subprocess.CalledProcessError(return_code, command, output=completed.stdout)
    return completed


def _output_tail(value: object, limit: int = 3000) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value)[-limit:].strip()


def _is_retryable_step_failure(message: str) -> bool:
    lowered = message.casefold()
    return any(marker.casefold() in lowered for marker in RETRYABLE_STEP_MARKERS)


def build_failure_report(results: Sequence[StepResult], started_at: datetime) -> str:
    """生成适合飞书机器人阅读的失败摘要，避免把整段日志刷进群。"""
    failures = [result for result in results if result.status not in NOT_ALERT_STATUSES]
    lines = [
        f"运行开始: {started_at.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"步骤结果: 共 {len(results)} 步，失败/跳过 {len(failures)} 步",
    ]
    for result in failures:
        detail = _output_tail(result.message, 600).replace("\n", "\n  ")
        lines.append(f"- {result.name}: {result.status}")
        if detail:
            lines.append(f"  {detail}")
    lines.append(
        "查看日志: journalctl -u company-data-nightly.service --since "
        f"'{started_at.strftime('%Y-%m-%d %H:%M:%S')}' --no-pager"
    )
    return "\n".join(lines)[:7000]


# 商品目录成功之后彼此无依赖的步骤：领星不同 path 互不阻塞，库存内部
# 已经是两域并行，父ASIN 走独立令牌桶。FBA退货依赖 FBA订单、VOC 依赖退货，
# 所以这两步不进本组，仍按顺序执行。
AFTER_CATALOG = "after-catalog"


def build_steps(now: datetime | None = None) -> tuple[PipelineStep, ...]:
    current = now or datetime.now(SHANGHAI)
    current = current.astimezone(SHANGHAI)
    catalog_arguments = ["daily-catalog"]
    if current.weekday() == 6:
        catalog_arguments.append("--full")
    reconcile_arguments = (
        ("--reconcile",)
        if current.weekday() == 6
        else ()
    )
    # 父ASIN 销售与流量报告的接口是严格令牌桶（实测 60 秒/次为硬下限，见
    # sync_lingxing_sales_traffic_parent 注释），单次请求约 200 秒，5 天回看
    # 固定吃掉约 19 分钟，无法并行化。该数据是日粒度，晚班只需要修正最近两天，
    # 因此早班 5 天、晚班 2 天，晚班省约 10 分钟。
    traffic_days = "5" if current.hour < 12 else "2"
    is_late_shift = current.hour >= 12
    today = current.date()
    # 销量与广告都按“数据成熟度”定回看窗口（2026-11-10）：
    # 销量早班覆盖 7 天、晚班只需修正最近 2 天；广告归因次日已累计 78.5%、
    # 7 日累计 95.45%（实测），晚班 3 天足够，14 天窗口留给早班，
    # 周日仍按 30 天对账。这样才能减少重复读取而不是把同样的数据再跑一遍。
    sales_end = today - timedelta(days=1)
    sales_start = sales_end - timedelta(days=(2 if is_late_shift else 7) - 1)
    sales_arguments = (
        "sync-sales",
        "--start-date", sales_start.isoformat(),
        "--end-date", sales_end.isoformat(),
    )
    if current.weekday() == 6:
        advertising_arguments = ("sync-advertising", *reconcile_arguments)
    else:
        ad_end = today
        ad_start = ad_end - timedelta(days=3 if is_late_shift else 14)
        advertising_arguments = (
            "sync-advertising",
            "--start-date", ad_start.isoformat(),
            "--end-date", ad_end.isoformat(),
        )
    # ABA 搜索词周更已拆到独立的 company-aba-search-terms.timer：
    # 周一凌晨先探测目标周是否发布，成功后刷新 Excel，并在当天重试时跳过。
    # 不再放进主流水线，避免连衣裙 4~5 万词条阻塞其余步骤。
    # 超时口径：2026-11-05 按 journalctl 近 14 天实测的 p-max × 3 收紧，
    # 下限 10 分钟。原值普遍是实测的 10~20 倍（例如 FBA订单 3h vs 实测 10.7min），
    # 一个卡死步骤足以吞掉整把锁并挤掉下一班。
    # 单步上限之上还有整班预算兜底：实际生效的超时是
    # min(本步上限, 剩余预算)，因此整班墙钟时间不会超过 PIPELINE_BUDGET_SECONDS。
    return (
        PipelineStep("商品目录", tuple(catalog_arguments), 60 * 60),
        PipelineStep(
            "人员与Listing负责人", ("sync-people",), 15 * 60, AFTER_CATALOG,
            weight=0.1,
        ),
        PipelineStep(
            "销售日报", sales_arguments, 20 * 60, AFTER_CATALOG, weight=0.9
        ),
        PipelineStep(
            "Amazon广告日报",
            advertising_arguments,
            40 * 60,
            AFTER_CATALOG,
            weight=6.3,
        ),
        PipelineStep(
            "FBA货件", ("sync-fba-shipments",), 20 * 60, AFTER_CATALOG, weight=2.0
        ),
        PipelineStep(
            "领星发货单/系统TO", ("sync-inbound-shipments",), 20 * 60,
            AFTER_CATALOG,
            weight=3.4,
        ),
        PipelineStep(
            "采购单与采购计划", ("sync-purchase",), 40 * 60, AFTER_CATALOG,
            weight=7.0,
        ),
        PipelineStep(
            "FBA订单",
            (
                "sync-returns",
                "--resources",
                "fba_order_item",
                *reconcile_arguments,
            ),
            45 * 60,
            AFTER_CATALOG,
            weight=2.8,
        ),
        PipelineStep(
            "商品Review",
            ("sync-reviews", *reconcile_arguments),
            15 * 60,
            AFTER_CATALOG,
            weight=0.1,
        ),
        PipelineStep(
            "本地仓与FBA库存", ("sync-inventory",), 75 * 60, AFTER_CATALOG,
            weight=10.9,
        ),
        PipelineStep(
            "美国站父ASIN销售与流量报告",
            # 早班回看 5 天、晚班 2 天（接口令牌桶硬限，见函数开头注释）。
            # 90 天历史仍保留，较早日期可用
            # data_platform.py sync-sales-traffic-parent --days 10 做周期校正。
            ("sync-sales-traffic-parent", "--days", traffic_days),
            60 * 60,
            AFTER_CATALOG,
            weight=13.1,
        ),
        # 退货依赖订单、VOC 依赖退货（readiness 门禁），必须排在并行组之后
        PipelineStep(
            "FBA退货",
            (
                "sync-returns",
                "--resources",
                "fba_return",
                *reconcile_arguments,
            ),
            20 * 60,
        ),
        PipelineStep("买家之声/VOC", ("sync-voc",), 15 * 60),
        PipelineStep("发布中文业务层", ("publish-business",), 20 * 60),
        PipelineStep(
            "核对中文库存字段",
            ("audit-business-inventory",),
            10 * 60,
        ),
        # 利润统计：逐自然日拉取领星利润统计（默认 T-7..T-1，CNY），写入
        # dwd.fact_profit_msku_daily；在五部门飞书库存表之前刷新累计值。
        # 利润失败不阻断飞书库存出口（继续用已入库累计值，新列可留空/旧值），
        # 仅本步骤独立告警/失败。
        PipelineStep(
            "利润统计",
            ("sync-profit",),
            30 * 60,
        ),
        PipelineStep(
            "同步五部门飞书库存表",
            ("sync-feishu-business-inventory",),
            45 * 60,
        ),
        PipelineStep(
            "同步运营五部父ASIN日/周报到飞书",
            ("sync-feishu-parent-asins",),
            30 * 60,
        ),
        PipelineStep(
            "同步运营五部父ASIN广告报告到飞书",
            ("sync-feishu-advertising-parent-asins",),
            25 * 60,
        ),
        # FBA发货表：只追新补旧，人工填的「物流方式」不覆盖；窗口 14 天。
        # 依赖「FBA货件」与「人员与Listing负责人」（运营列来自负责人关系），
        # 不依赖业务层发布，任一上游失败时只跳过本步。
        PipelineStep(
            "同步FBA发货表到飞书",
            ("sync-feishu-fba-shipments",),
            20 * 60,
        ),
        PipelineStep("刷新数据更新状态", ("publish-business-status",), 10 * 60),
        # 守卫放在最后：审计全班任务的断更情况，断更令本步骤失败并触发
        # 流水线既有的失败告警。上游步骤失败时不跳过本步骤（此时最有价值）。
        PipelineStep("同步新鲜度守卫", ("check-sync-freshness",), 10 * 60),
    )


def effective_timeout(step: PipelineStep, elapsed_total: float) -> int:
    """实际生效的单步超时：取本步上限与剩余整班预算的较小值。"""
    remaining = PIPELINE_BUDGET_SECONDS - elapsed_total
    return int(max(60, min(step.timeout_seconds, remaining)))


def record_step_result(
    recorder: PipelineRecorder,
    *,
    step_index: int,
    step: PipelineStep,
    result: StepResult,
    attempt: int = 1,
) -> None:
    """把单步结果写入审计表（失败不影响流水线）。"""
    recorder.record_step(
        step_index=step_index,
        step_name=step.name,
        command=" ".join(step.arguments),
        status=result.status,
        elapsed_seconds=result.elapsed_seconds,
        exit_code=result.return_code,
        attempt=attempt,
        timeout_seconds=step.timeout_seconds,
        message=result.message,
    )


def abort_remaining_steps(
    *,
    recorder: PipelineRecorder,
    steps: Sequence[PipelineStep],
    results: list[StepResult],
    first_index: int,
    reason: str,
) -> None:
    """断路器/时间预算触发后，把剩余步骤统一标记为 aborted 并落库。"""
    total = len(steps)
    for step_index in range(first_index, total + 1):
        step = steps[step_index - 1]
        result = StepResult(step.name, "aborted", None, 0.0, reason)
        results.append(result)
        record_step_result(
            recorder,
            step_index=step_index,
            step=step,
            result=result,
        )
        print(f"[{step_index}/{total}] 中止 {step.name}: {reason}", flush=True)


# 发布类步骤的真实上游依赖（2026-11-10）。
# 旧逻辑是“任何一步失败就跳过后面的发布和三个飞书出口”，但采购/货件/
# 发货单/Review/人员与已发布业务表没有任何依赖，一次不相干的失败会让业务
# 整天看到隔夜数据。这里按实际取数声明各自的最小依赖集合。
PUBLISH_DEPENDENCIES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("audit-business-inventory",): ("发布中文业务层",),
    ("publish-business",): (
        "商品目录",
        "销售日报",
        "本地仓与FBA库存",
        "美国站父ASIN销售与流量报告",
        "Amazon广告日报",
    ),
    ("sync-feishu-business-inventory",): (
        "发布中文业务层",
        "本地仓与FBA库存",
    ),
    ("sync-feishu-parent-asins",): (
        "发布中文业务层",
        "美国站父ASIN销售与流量报告",
    ),
    ("sync-feishu-advertising-parent-asins",): (
        "发布中文业务层",
        "Amazon广告日报",
        "美国站父ASIN销售与流量报告",
    ),
    ("sync-feishu-fba-shipments",): (
        "FBA货件",
        "人员与Listing负责人",
    ),
}

# 空跑步骤：按实测“跑了但一行也没写”的证据，只在指定班次跳过，可随时用环境变量改回。
# 买家之声是每日快照，7 天内 9 次午班运行、读取 5.7 万行、写入 0 行（早班已取当日快照）。
# 商品Review：领星侧采集自 2026-10-20 停摆（`crawl_date` 不再前进），晚班仍会发请求
# 但拿不到新数据；早班保留一次探测，上游恢复后当天早班就能拿到。
LATE_SHIFT_SKIP_ENV = "PIPELINE_LATE_SKIP_STEPS"
LATE_SHIFT_SKIP_DEFAULT = "买家之声/VOC,商品Review"


def late_shift_skip_steps() -> set[str]:
    raw = os.getenv(LATE_SHIFT_SKIP_ENV)
    if raw is None:
        raw = LATE_SHIFT_SKIP_DEFAULT
    return {name.strip() for name in raw.split(",") if name.strip()}


def _skip_result(step: PipelineStep, results: Sequence[StepResult]) -> StepResult | None:
    """上游未按真实依赖成功、业务表发布关闭时返回跳过结果。"""
    required = PUBLISH_DEPENDENCIES.get(step.arguments)
    if required is not None:
        by_name = {result.name: result for result in results}
        blockers: list[str] = []
        for name in required:
            dependency = by_name.get(name)
            if dependency is None or dependency.status in NON_FAILURE_STATUSES:
                continue
            # 依赖本身被跳过时带上它的原因，避免日志只剩“发布中文业务层”，
            # 排障时看不到真正失败的步骤。
            if dependency.status == "skipped" and dependency.message:
                blockers.append(f"{name}({dependency.message})")
            else:
                blockers.append(name)
        if blockers:
            return StepResult(
                step.name,
                "skipped",
                None,
                0.0,
                "依赖步骤未成功: " + "、".join(blockers),
            )
    if (
        step.arguments == ("publish-business",)
        and not business_table_publish_enabled()
    ):
        return StepResult(
            step.name,
            "paused",
            None,
            0.0,
            "按 ENABLE_BUSINESS_TABLE_PUBLISH 配置暂停中文业务表发布",
        )
    return None


def _execute_step(
    step: PipelineStep,
    index: int,
    total: int,
    runner: Runner,
    started_monotonic: float,
    prefix: str = "",
) -> tuple[StepResult, int]:
    """执行单个步骤（含一次可重试失败自动重试），不写审计、不打印结束行。"""
    started = time.monotonic()
    command: Sequence[str] = (
        sys.executable,
        str(DATA_PLATFORM),
        *step.arguments,
    )
    print(
        f"[{index}/{total}] 开始 {step.name}: " + " ".join(step.arguments),
        flush=True,
    )
    attempt = 1
    step_timeout = effective_timeout(step, time.monotonic() - started_monotonic)
    try:
        completed = runner(
            command,
            cwd=ROOT,
            check=False,
            timeout=step_timeout,
            **( {"prefix": prefix} if prefix else {} ),
        )
        elapsed = time.monotonic() - started
        first_tail = _output_tail(getattr(completed, "stdout", None))
        if completed.returncode and _is_retryable_step_failure(first_tail):
            retry_delay = random.uniform(
                STEP_RETRY_DELAY_MIN,
                STEP_RETRY_DELAY_MAX,
            )
            print(
                f"[{index}/{total}] {step.name} 命中可重试错误，"
                f"{retry_delay:.1f}秒后自动重试一次",
                flush=True,
            )
            time.sleep(retry_delay)
            attempt = 2
            retry_completed = runner(
                command,
                cwd=ROOT,
                check=False,
                timeout=effective_timeout(
                    step, time.monotonic() - started_monotonic
                ),
                **( {"prefix": prefix} if prefix else {} ),
            )
            elapsed = time.monotonic() - started
            retry_tail = _output_tail(getattr(retry_completed, "stdout", None))
            if retry_completed.returncode == 0:
                result = StepResult(step.name, "success", 0, elapsed)
            else:
                result = StepResult(
                    step.name,
                    "failed",
                    retry_completed.returncode,
                    elapsed,
                    "首次尝试可重试失败，自动重试仍失败"
                    + (f"\n最近日志:\n{retry_tail}" if retry_tail else ""),
                )
        elif completed.returncode == 0:
            result = StepResult(step.name, "success", 0, elapsed)
        else:
            result = StepResult(
                step.name,
                "failed",
                completed.returncode,
                elapsed,
                f"exit_code={completed.returncode}"
                + (f"\n最近日志:\n{first_tail}" if first_tail else ""),
            )
    except subprocess.TimeoutExpired as error:
        elapsed = time.monotonic() - started
        tail = _output_tail(error.output)
        result = StepResult(
            step.name,
            "timeout",
            None,
            elapsed,
            f"timeout={step_timeout}s"
            + (f"\n最近日志:\n{tail}" if tail else ""),
        )
    except Exception as error:
        elapsed = time.monotonic() - started
        result = StepResult(
            step.name,
            "failed",
            None,
            elapsed,
            f"{type(error).__name__}: {error}",
        )
    return result, attempt


def _log_step_end(index: int, total: int, result: StepResult) -> None:
    print(
        f"[{index}/{total}] 结束 {result.name}: "
        f"status={result.status}, elapsed={result.elapsed_seconds / 60:.1f}分钟"
        + (f", {result.message}" if result.message else ""),
        flush=True,
    )


def run_pipeline(
    *,
    now: datetime | None = None,
    runner: Runner = run_streaming,
    recorder: PipelineRecorder | None = None,
) -> tuple[StepResult, ...]:
    results: list[StepResult] = []
    steps = build_steps(now)
    started_at = datetime.now(SHANGHAI)
    started_monotonic = time.monotonic()
    current = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    # 晚班只笑该跳的空跑步骤（默认买家之声：早班已取当日快照，午班实测 0 写入）。
    shift_skips = late_shift_skip_steps() if current.hour >= 12 else set()
    audit = recorder if recorder is not None else PipelineRecorder()
    audit.start(total_steps=len(steps))
    consecutive_fast_failures = 0
    aborted = False
    print(
        f"夜间串行流水线开始: {started_at.isoformat(timespec='seconds')}",
        flush=True,
    )
    try:
        total = len(steps)
        position = 0
        while position < total:
            elapsed_total = time.monotonic() - started_monotonic
            if elapsed_total > PIPELINE_BUDGET_SECONDS:
                aborted = True
                abort_remaining_steps(
                    recorder=audit,
                    steps=steps,
                    results=results,
                    first_index=position + 1,
                    reason=(
                        "超出整班时间预算 "
                        f"{PIPELINE_BUDGET_SECONDS / 3600:.1f} 小时"
                        f"（已用 {elapsed_total / 3600:.1f} 小时），"
                        "剩余步骤不再执行，避免挤掉下一班"
                    ),
                )
                break
            # 带上 1-based 步序，后面按 weight 重排也不会串号
            batch: list[tuple[int, PipelineStep]] = [(position + 1, steps[position])]
            position += 1
            group = batch[0][1].group
            parallel_limit = max_parallel_steps()
            if group is not None and parallel_limit > 1:
                # 整组一次性收集（不按并发数切批），再交给线程池排队，
                # 避免"每 N 步一道栅栏"把最长的步骤留到最后。
                while position < total and steps[position].group == group:
                    batch.append((position + 1, steps[position]))
                    position += 1
                batch.sort(key=lambda item: item[1].weight, reverse=True)
            first_index = min(index for index, _step in batch)
            batch_results: dict[int, StepResult] = {}
            pending: list[tuple[int, PipelineStep]] = []
            for index, step in batch:
                if step.name in shift_skips:
                    skipped = StepResult(
                        step.name,
                        "skipped",
                        None,
                        0.0,
                        "晚班空跑跳过（实测上一步后无新增数据；"
                        f"可用 {LATE_SHIFT_SKIP_ENV} 调整）",
                    )
                    batch_results[index] = skipped
                    record_step_result(
                        audit, step_index=index, step=step, result=skipped
                    )
                    print(
                        f"[{index}/{total}] skipped {step.name}: "
                        f"{skipped.message}",
                        flush=True,
                    )
                    continue
                skipped = _skip_result(step, results)
                if skipped is not None:
                    batch_results[index] = skipped
                    record_step_result(
                        audit, step_index=index, step=step, result=skipped
                    )
                    print(
                        f"[{index}/{total}] {skipped.status} {step.name}: "
                        f"{skipped.message}",
                        flush=True,
                    )
                    continue
                pending.append((index, step))
            if len(pending) == 1:
                index, step = pending[0]
                result, attempt = _execute_step(
                    step, index, total, runner, started_monotonic
                )
                batch_results[index] = result
                _log_step_end(index, total, result)
                record_step_result(
                    audit, step_index=index, step=step, result=result,
                    attempt=attempt,
                )
            elif pending:
                print(
                    f"并行组 {group}: "
                    + "、".join(step.name for _, step in pending),
                    flush=True,
                )
                with ThreadPoolExecutor(max_workers=parallel_limit) as executor:
                    futures = {
                        executor.submit(
                            _execute_step,
                            step,
                            index,
                            total,
                            runner,
                            started_monotonic,
                            f"[{step.name}] ",
                        ): (index, step)
                        for index, step in pending
                    }
                    for future in as_completed(futures):
                        index, step = futures[future]
                        result, attempt = future.result()
                        batch_results[index] = result
                        _log_step_end(index, total, result)
                        record_step_result(
                            audit,
                            step_index=index,
                            step=step,
                            result=result,
                            attempt=attempt,
                        )
            for index in sorted(batch_results):
                results.append(batch_results[index])
            for index in sorted(batch_results):
                result = batch_results[index]
                if (
                    result.status in {"failed", "timeout"}
                    and result.elapsed_seconds < FAST_FAILURE_SECONDS
                ):
                    consecutive_fast_failures += 1
                else:
                    consecutive_fast_failures = 0
                if consecutive_fast_failures >= MAX_CONSECUTIVE_FAST_FAILURES:
                    aborted = True
                    abort_remaining_steps(
                        recorder=audit,
                        steps=steps,
                        results=results,
                        first_index=position + 1,
                        reason=(
                            "断路器：连续 "
                            f"{consecutive_fast_failures} 步在 "
                            f"{FAST_FAILURE_SECONDS:.0f} 秒内快速失败，"
                            "判定为环境级故障（发布缺文件/数据库不可达/依赖缺失），"
                            "剩余步骤不再执行"
                        ),
                    )
                    break
            if aborted:
                break
    finally:
        failures = [
            result for result in results
            if result.status not in NOT_ALERT_STATUSES
        ]
        # success/failed 只统计真实结果；主动跳过的步骤单列到 details，
        # 否则班次汇总会把“晚班空跑跳过”算成成功，看不出数据其实没跑。
        succeeded = sum(
            1 for result in results if result.status in {"success", "paused"}
        )
        skipped = sum(1 for result in results if result.status == "skipped")
        audit.finish(
            status="aborted" if aborted else ("failed" if failures else "success"),
            success_steps=succeeded,
            failed_steps=len(failures),
            aborted=aborted,
            details={
                "total_steps": len(steps),
                "skipped_steps": skipped,
                "consecutive_fast_failures": consecutive_fast_failures,
                "elapsed_minutes": round(
                    (time.monotonic() - started_monotonic) / 60, 1
                ),
            },
        )
        audit.close()

    failures = [result for result in results if result.status not in NOT_ALERT_STATUSES]
    if failures:
        send_ops_notification(
            "失败",
            "夜间数据串行流水线存在失败步骤",
            "\n".join(
                f"- {result.name}: {result.status}, {result.message}"
                for result in failures
            ),
        )
        send_failure_report(
            "失败",
            "夜间数据串行流水线失败报告",
            build_failure_report(results, started_at),
        )
    succeeded = sum(
        1 for result in results if result.status in {"success", "paused"}
    )
    skipped = sum(1 for result in results if result.status == "skipped")
    print(
        f"夜间串行流水线结束: success={succeeded}, failed={len(failures)}"
        + (f", skipped={skipped}" if skipped else "")
        + (", 已触发断路器/时间预算" if aborted else ""),
        flush=True,
    )
    return tuple(results)


def main() -> None:
    try:
        results = run_pipeline()
    except Exception as error:
        send_failure_report(
            "失败",
            "夜间数据流水线启动失败",
            f"{type(error).__name__}: {error}",
        )
        raise
    if any(result.status not in NOT_ALERT_STATUSES for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
