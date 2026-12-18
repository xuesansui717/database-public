#!/usr/bin/env python3
"""同步新鲜度守卫：检查各同步任务上次成功运行距今是否超过阈值。

背景：采购流水审计（2026-09-29）发现两处日程断更（8-29~30、9-16~21）都
是被 30 天滑动窗口静默自愈的，无人当时察觉。日常增量只回看有限窗口，
断更一旦超过窗口期数据会永久缺失，因此需要「断更当天就有人知道」。

机制：对 `meta.sync_run` 中每个在岗 job_code 查上次成功运行时间，
距今超过阈值（或从未成功）即视为断更。流水线末尾跑一次，超时任务
令该步骤失败，由流水线既有的失败告警统一推飞书；独立运行加 --notify
可直接推飞书。成功时静默（符合 AGENTS.md §6.5 自动任务成功不告警）。

阈值口径：流水线任务每日 07:00/14:30 两班，合法最大间隔实测 17~20h，
统一 26h（错过一整天才告警）；收货/入库另有 10:00-20:00 加密刷新
timer（合法间隔 ≤12.5h）同样取 26h；机器人送货单为独立 timer 节奏
略散，放宽到 30h；供应商主数据只在采购全量班次（07:00/14:30）刷新，
取 36h，两班都没跑才告警。

第二维度（2026-11-05 新增）：**数据年龄**。只校验"上次成功"存在一个致命盲区——
同步正常退出但一行都没读到，也会被判健康。2026-10-20 起领星 Review 采集停摆，
我方每天两次 `status=success, rows_read=0` 空转半个月，守卫全程无感。因此对
可量化业务日期的任务再加 `max_data_age_days`：直接查事实表里最大的业务日期，
超过阈值同样视为断更，并在告警里写明"数据停在 X 月 X 日"。

**已知上游停采抑制**：若确认是来源方停采（而非我方同步缺陷），可在
`KNOWN_UPSTREAM_STALLS` 登记一条带**到期日**的说明。到期前该任务只打印
"[已知停采-抑制]"行、不再令守卫失败，避免每天两次刷同一条告警；到期后自动
恢复为正常断更告警，防止"登记一次永久静默"。
"""
from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from check_connection import database_connection
from notify_ops import send_ops_notification


SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class FreshnessExpectation:
    """一个 job_code 的在岗期望。

    * ``max_stale_hours``：上次成功运行距今的允许上限（小时）。
    * ``max_data_age_days``：事实表里最大业务日期距今的允许上限（天）。
      为空表示该任务不可用业务日期衡量（当前态快照类任务只看运行时间）。
    """

    label: str
    max_stale_hours: float
    max_data_age_days: float | None = None


# 已知上游停采登记：job_code -> (到期日, 说明)。
# 只在"确认是来源方问题、我方无代码缺陷"时登记，且必须写到期日——
# 到期后自动恢复告警，不允许把它当成永久静音开关。
KNOWN_UPSTREAM_STALLS: dict[str, tuple[date, str]] = {
    "lingxing_product_review": (
        date(2027, 1, 15),
        "领星 Review 采集自 2026-10-20 停摆（crawl_date 不再前进，"
        "近60天 last_update_time 仅6条），已报业务侧跟进；"
        "12-01 到期恢复告警后仍无修复，续期至 12-14；"
        "12-14 到期后仍停摆，本次续期至 2027-01-15，到期仍停摆则再次提醒",
    ),
}

# 在岗任务清单：全部来自 meta.sync_run 实际节奏（近14天合法最大间隔
# 流水线任务 17~20h、加密刷新任务 12.5h、送货单 19.6h）。
# 有意排除：lingxing_product_performance（已被父ASIN销售流量报告替代的
# 手动任务）。供应商维度自 2026-12-10 起随采购全量班次刷新，已纳入守卫。
GUARD_EXPECTATIONS: dict[str, FreshnessExpectation] = {
    "lingxing_product": FreshnessExpectation("商品目录", 26),
    "lingxing_spu": FreshnessExpectation("商品SPU", 26),
    "lingxing_store": FreshnessExpectation("店铺", 26),
    "lingxing_account": FreshnessExpectation("账号", 26),
    "lingxing_listing": FreshnessExpectation("Listing", 26),
    # 业务日期阈值：销售/广告/报告类按"事实表最大业务日期"判定，容忍上游归因延迟。
    "lingxing_sales_daily": FreshnessExpectation("销售日报", 26, 3),
    # 利润统计默认回看 T-7..T-1，两班刷新；数据年龄按事实表最大 data_date。
    "lingxing_profit_daily": FreshnessExpectation("利润统计", 26, 3),
    "lingxing_advertising_daily": FreshnessExpectation("广告日报", 26, 4),
    "lingxing_fba_shipment": FreshnessExpectation("FBA货件", 26),
    "lingxing_inbound_shipment": FreshnessExpectation("领星发货单/系统TO", 26),
    "lingxing_purchase_order": FreshnessExpectation("采购单", 26),
    "lingxing_purchase_plan": FreshnessExpectation("采购计划", 26),
    "lingxing_purchase_receipt": FreshnessExpectation("收货单", 26),
    "lingxing_inbound_order": FreshnessExpectation("入库单", 26),
    "lingxing_purchase_qc": FreshnessExpectation("质检单", 26),
    "lingxing_purchase_return": FreshnessExpectation("采购退货单", 26),
    "lingxing_fba_order_item": FreshnessExpectation("FBA订单", 26),
    "lingxing_fba_return": FreshnessExpectation("FBA退货", 26),
    "lingxing_voice_of_buyer": FreshnessExpectation("买家之声/VOC", 26),
    # Review 上游爬取本身有数天延迟，取 7 天；2026-10-20 领星停采会立即命中。
    "lingxing_product_review": FreshnessExpectation("商品Review", 26, 7),
    "lingxing_local_inventory": FreshnessExpectation("本地仓库存", 26),
    "lingxing_fba_inventory": FreshnessExpectation("FBA库存", 26),
    "lingxing_inventory_daily": FreshnessExpectation("库存日快照", 26),
    "lingxing_sales_traffic_parent": FreshnessExpectation("父ASIN销售流量报告", 26, 4),
    "logistics_shipment": FreshnessExpectation("机器人送货单", 30),
    # 供应商主数据只在采购全量班次刷新（07:00/14:30 两班；高频 timer、
    # --orders-only 等与 --max-pages 采样都跳过）。两班都失败后的间隔约 24h，
    # 取 36h 留出一整天的重试余量：只有连续两班都没跑才算断更。
    "lingxing_supplier": FreshnessExpectation("供应商主数据", 36),
}

_FRESHNESS_SQL = """
WITH last_ok AS (
    SELECT job_code, max(started_at) AS last_success
    FROM meta.sync_run
    WHERE status = 'success'
    GROUP BY job_code
)
SELECT e.job_code,
       l.last_success,
       CASE WHEN l.last_success IS NULL THEN NULL
            ELSE extract(epoch FROM (now() - l.last_success)) / 3600.0
       END AS stale_hours,
       (SELECT count(*)
        FROM meta.sync_run AS f
        WHERE f.job_code = e.job_code
          AND f.status = 'failed'
          AND (l.last_success IS NULL OR f.started_at > l.last_success)
       ) AS failed_since
FROM unnest(%s::text[]) AS e(job_code)
LEFT JOIN last_ok AS l USING (job_code)
"""


# 数据年龄查询白名单：job_code -> 单条只读 SQL（返回一个业务日期）。
# 与 meta.data_quality_rule 的口径一致——查询写在代码里，数据库配置不能注入任意 SQL。
DATA_AGE_QUERIES: dict[str, str] = {
    "lingxing_sales_daily": "SELECT max(sales_date) FROM dws.msku_sales_daily",
    "lingxing_profit_daily": "SELECT max(data_date) FROM dwd.fact_profit_msku_daily",
    "lingxing_advertising_daily": (
        "SELECT max(report_date) FROM dwd.fact_ad_campaign_daily"
    ),
    "lingxing_product_review": "SELECT max(review_date) FROM dwd.fact_product_review",
    "lingxing_sales_traffic_parent": (
        "SELECT max(report_date) FROM stg.lingxing_sales_traffic_parent"
    ),
}


def collect_data_age(connection: Any) -> dict[str, date | None]:
    """逐个业务日期查询事实表最大日期；单条失败只影响该任务。"""
    ages: dict[str, date | None] = {}
    for job_code, sql in DATA_AGE_QUERIES.items():
        try:
            row = connection.execute(sql, ()).fetchone()
        except Exception as error:  # pragma: no cover - 依赖真实环境
            print(
                f"[数据年龄] {job_code} 查询失败，跳过该项: "
                f"{type(error).__name__}: {error}",
                flush=True,
            )
            continue
        value = row[0] if row else None
        if isinstance(value, datetime):
            value = value.date()
        ages[job_code] = value
    return ages


@dataclass(frozen=True)
class JobFreshness:
    """单个任务的鲜度检查结果（stale_hours 为空表示从未成功）。"""

    job_code: str
    label: str
    max_stale_hours: float
    last_success: datetime | None
    stale_hours: float | None
    failed_since: int
    max_data_age_days: float | None = None
    data_age_days: float | None = None
    latest_date: date | None = None
    data_age_checked: bool = False
    suppressed_until: date | None = None
    suppressed_reason: str | None = None

    @property
    def is_run_stale(self) -> bool:
        if self.stale_hours is None:
            return True
        return self.stale_hours > self.max_stale_hours

    @property
    def is_data_stale(self) -> bool:
        """业务日期过旧，或已声明要查但事实表里根本没有数据。"""
        if not self.data_age_checked or self.max_data_age_days is None:
            return False
        if self.data_age_days is None:
            return True
        return self.data_age_days > self.max_data_age_days

    @property
    def is_stale(self) -> bool:
        return self.is_run_stale or self.is_data_stale

    @property
    def is_suppressed(self) -> bool:
        return self.is_stale and self.suppressed_until is not None

    @property
    def is_blocking(self) -> bool:
        """真正让守卫失败的状态：断更且不在已知上游停采抑制期内。"""
        return self.is_stale and not self.is_suppressed

    def describe_suppressed(self) -> str:
        reason = self.suppressed_reason or "已在 KNOWN_UPSTREAM_STALLS 登记"
        until = self.suppressed_until
        return (
            f"[已知停采-抑制] {self.label} {self.job_code}: {reason}"
            f"（抑制至 {until:%Y-%m-%d}，到期后恢复告警）"
            if until
            else f"[已知停采-抑制] {self.label} {self.job_code}: {reason}"
        )

    def describe(self) -> str:
        if self.last_success is None:
            detail = "从未成功运行"
        else:
            detail = (
                f"上次成功 "
                f"{self.last_success.astimezone(SHANGHAI):%m-%d %H:%M}"
                f"（距 {self.stale_hours:.1f}h > 阈值 {self.max_stale_hours:g}h）"
            )
        if self.is_data_stale:
            if self.latest_date is None:
                detail += "；事实表没有任何数据"
            else:
                detail += (
                    f"；数据停在 {self.latest_date:%Y-%m-%d}"
                    f"（{self.data_age_days:.0f} 天前 > 阈值 "
                    f"{self.max_data_age_days:g} 天）"
                )
        suffix = f"，此后已失败 {self.failed_since} 次" if self.failed_since else ""
        return f"[断更] {self.label} {self.job_code}: {detail}{suffix}"


def collect_freshness(
    connection: Any,
    expectations: dict[str, FreshnessExpectation],
    *,
    data_age: dict[str, date | None] | None = None,
    today: date | None = None,
    known_stalls: dict[str, tuple[date, str]] | None = None,
) -> tuple[JobFreshness, ...]:
    """查 meta.sync_run（+ 事实表最大业务日期），产出每个在岗任务的鲜度结果。"""
    job_codes = sorted(expectations)
    rows = connection.execute(_FRESHNESS_SQL, (job_codes,)).fetchall()
    by_code = {row[0]: row for row in rows}
    reference_day = today or datetime.now(SHANGHAI).date()
    age_by_job = data_age or {}
    known_stalls = (
        KNOWN_UPSTREAM_STALLS if known_stalls is None else known_stalls
    )
    results: list[JobFreshness] = []
    for job_code in job_codes:
        expectation = expectations[job_code]
        row = by_code.get(job_code)
        checked = job_code in age_by_job and expectation.max_data_age_days is not None
        latest_date = age_by_job.get(job_code) if checked else None
        age_days = (
            float((reference_day - latest_date).days)
            if checked and latest_date is not None
            else None
        )
        suppressed = known_stalls.get(job_code)
        suppressed_until = None
        suppressed_reason = None
        if suppressed is not None:
            expiry, reason = suppressed
            if reference_day <= expiry:
                suppressed_until, suppressed_reason = expiry, reason
        results.append(
            JobFreshness(
                job_code=job_code,
                label=expectation.label,
                max_stale_hours=expectation.max_stale_hours,
                last_success=row[1] if row else None,
                stale_hours=float(row[2]) if row and row[2] is not None else None,
                failed_since=int(row[3]) if row else 0,
                max_data_age_days=expectation.max_data_age_days,
                data_age_days=age_days,
                latest_date=latest_date,
                data_age_checked=checked,
                suppressed_until=suppressed_until,
                suppressed_reason=suppressed_reason,
            )
        )
    return tuple(results)


# 每日请求预算（2026-11-13 新增）：第三维度——"跑成功但请求量异常"。
# 只校验运行和数据年龄，仍然漏掉一类问题：节流参数被改小、循环条件写错、
# 分页退化成逐行，都会在"一切成功"的表象下把领星额度打穿
# （2026-11-09 库存限流事故就是这个形态）。这里用一个总预算兜底：
# 近 24h 全平台请求数超过 `LINGXING_DAILY_REQUEST_BUDGET` 即让守卫失败告警。
# 默认 20000 是当前实测 8016 次/天的 2.5 倍，只在真正跑飞时才响。
REQUEST_BUDGET_ENV = "LINGXING_DAILY_REQUEST_BUDGET"
REQUEST_BUDGET_DEFAULT = 20000

_REQUEST_USAGE_SQL = """
SELECT job_code, sum(request_count) AS requests
FROM meta.sync_run
WHERE started_at > now() - interval '24 hours'
GROUP BY job_code
ORDER BY requests DESC NULLS LAST
"""


@dataclass(frozen=True)
class RequestUsage:
    job_code: str
    requests: int


def collect_request_usage(connection: Any) -> tuple[RequestUsage, ...]:
    """近 24 小时各任务的领星请求数（来自 meta.sync_run.request_count）。"""
    rows = connection.execute(_REQUEST_USAGE_SQL, ()).fetchall()
    return tuple(
        RequestUsage(job_code=row[0], requests=int(row[1] or 0))
        for row in rows
        if row and row[0]
    )


def request_budget_limit(budget: int | None = None) -> int:
    if budget is not None:
        return max(int(budget), 0)
    raw = os.getenv(REQUEST_BUDGET_ENV, "").strip()
    if not raw:
        return REQUEST_BUDGET_DEFAULT
    try:
        return max(int(raw), 0)
    except ValueError:
        print(
            f"忽略非法 {REQUEST_BUDGET_ENV}={raw!r}，按 {REQUEST_BUDGET_DEFAULT} 处理",
            flush=True,
        )
        return REQUEST_BUDGET_DEFAULT


def format_request_budget_report(
    usage: tuple[RequestUsage, ...], limit: int
) -> tuple[bool, str]:
    """返回 (是否在预算内, 报告文本)。"""
    total = sum(item.requests for item in usage)
    top = "、".join(
        f"{item.job_code} {item.requests}" for item in usage[:5] if item.requests
    )
    if limit <= 0:
        return True, f"领星请求预算: 近24h {total} 次（未设置上限）" + (
            f"；Top5 {top}" if top else ""
        )
    share = total / limit * 100
    verdict = "在预算内" if total <= limit else "超出预算"
    line = (
        f"领星请求预算: 近24h {total}/{limit} 次（{share:.0f}%）{verdict}"
        + (f"；Top5 {top}" if top else "")
    )
    if total > limit:
        line += (
            f"\n  → 请先查 `python scripts/data_platform.py usage-report --days 1`，"
            f"确认是否节流参数被改小或分页退化，再决定调大 {REQUEST_BUDGET_ENV}"
        )
    return total <= limit, line


def check_request_budget(
    connection: Any = None, *, budget: int | None = None
) -> tuple[bool, str]:
    """独立执行的预算检查（供统一入口调用，不参与鲜度判定）。"""
    limit = request_budget_limit(budget)
    if connection is not None:
        usage = collect_request_usage(connection)
        return format_request_budget_report(usage, limit)
    with database_connection(profile="sync") as owned:
        usage = collect_request_usage(owned)
    return format_request_budget_report(usage, limit)


def format_guard_report(results: tuple[JobFreshness, ...]) -> str:
    """产出告警文本：断更任务逐行 + 已知停采（抑制）行 + 汇总行。"""
    blocking = [result for result in results if result.is_blocking]
    suppressed = [result for result in results if result.is_suppressed]
    lines = [result.describe() for result in blocking]
    lines.extend(result.describe_suppressed() for result in suppressed)
    healthy = len(results) - len(blocking) - len(suppressed)
    summary = (
        f"同步新鲜度守卫: {healthy}/{len(results)} 在岗，"
        f"{len(blocking)} 个断更"
        + (f"，{len(suppressed)} 个已知上游停采（已抑制）" if suppressed else "")
    )
    lines.append(summary)
    return "\n".join(lines)


def run_freshness_guard(
    *,
    expectations: dict[str, FreshnessExpectation] | None = None,
    notify: bool = False,
    connection: Any = None,
) -> tuple[JobFreshness, ...]:
    """执行守卫；返回全部结果，断更时打印告警并按需推飞书。"""
    active = expectations if expectations is not None else GUARD_EXPECTATIONS
    if connection is not None:
        age = collect_data_age(connection)
        results = collect_freshness(connection, active, data_age=age)
    else:
        with database_connection(profile="sync") as owned:
            age = collect_data_age(owned)
            results = collect_freshness(owned, active, data_age=age)
    stale = [result for result in results if result.is_blocking]
    report = format_guard_report(results)
    print(report, flush=True)
    if stale and notify:
        send_ops_notification(
            "告警",
            "同步任务断更",
            report,
        )
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--notify",
        action="store_true",
        help="断更时直接推飞书告警（流水线内无需此参数，由流水线统一告警）",
    )
    arguments = parser.parse_args()
    results = run_freshness_guard(notify=arguments.notify)
    if any(result.is_blocking for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
