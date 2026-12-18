#!/usr/bin/env python3
"""卖家精灵自家父 ASIN 评论每日同步与每日采集状态（事项 174）。

与月度 90 天回填 `sync_sellersprite_own_reviews.py` 共存：
* 只跑 `mdm.sellersprite_own_review_target` 中启用的父 ASIN（US/UK 均可）；
* 每天按站点当地时区取昨日及近 N 天（默认 7 天）滚动复查；
* 迟到评论写回原发表当地日期，已有行保留 first_seen_at；首次发现晚于原发表日的
  标记 is_backfill=true；
* 逐 `marketplace + parent_asin + local_date` 维护状态
  `dws.sellersprite_own_parent_review_daily`；
* 只有“当地日已结束 + 翻页自然停止或已翻过该日 + 明细对账一致”才是 complete，
  才填计数（可为真实 0）；否则计数一律 NULL 并写明原因；
* 每日默认请求上限 120（owner 已停月报，不再预留 1775 次），按最近一次尝试时间轮转清单；
  计划阶段不再按最坏页数一次性预选父体，而是按轮转顺序逐父体动态采集，每完成一个
  父体后用剩余请求预算继续下一个，直到全部尝试完或预算真正用完；
  受额度/轮转未抓取的父体也会显式写 unknown 状态，绝不静默跳过；
* 清单为空直接失败告警（不调用接口、不静默成功）。

用法：
    python scripts/data_platform.py sync-sellersprite-own-reviews-daily --dry-run
    python scripts/data_platform.py sync-sellersprite-own-reviews-daily
    python scripts/sync_sellersprite_own_reviews_daily.py --dry-run
"""
from __future__ import annotations

import argparse
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from check_connection import database_connection
from sync_sellersprite_market import (
    DEFAULT_BUDGET,
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_RESERVE,
    ENDPOINT,
    BudgetExhausted,
    RunStats,
    SellerSpriteClient,
    SellerSpriteError,
    _finish_run,
    _integer,
    _items,
    _month_start,
    _source_context,
    _start_run,
)
from sync_sellersprite_own_reviews import (
    DEFAULT_MARKETPLACE,
    MARKETPLACES,
    PAGE_SIZE,
    _marketplace_config,
    _month_used,
    _parse_own_review,
    _upsert_own_reviews,
    local_date_start_utc,
)


DAILY_JOB_CODE = "sellersprite_own_parent_reviews_daily"
DEFAULT_DAILY_RECHECK_DAYS = 7
DEFAULT_DAILY_MAX_PAGES_PER_PARENT = 3
DEFAULT_DAILY_MAX_REQUESTS = int(
    os.getenv("SELLERSPRITE_OWN_REVIEWS_DAILY_MAX_REQUESTS_PER_RUN", "120")
)
DEFAULT_MONTHLY_REPORT_RESERVE = int(
    os.getenv("SELLERSPRITE_MONTHLY_REPORT_RESERVE_CALLS", "0")
)
DAILY_SOURCE = "sellersprite_mcp:review"


@dataclass(frozen=True)
class ReviewTarget:
    marketplace: str
    parent_asin: str
    source: str = "manual"
    effective_from: date | None = None
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None


@dataclass
class ParentFetchOutcome:
    marketplace: str
    parent_asin: str
    pages_done: int = 0
    source_total: int | None = None
    rows_fetched: int = 0
    natural_end: bool = False
    crossed_date_cutoff: bool = False
    incomplete_empty_page: bool = False
    observed_min_date: date | None = None
    observed_newest_date: date | None = None
    observed_min_published_at: datetime | None = None
    fetched_by_date: dict[date, list[dict[str, Any]]] = field(default_factory=dict)
    failure_status: str | None = None
    failure_reason: str | None = None
    budget_exhausted: bool = False
    inserted: int = 0
    skipped: int = 0


def _source_total(data: Any) -> int | None:
    if not isinstance(data, dict):
        return None
    for key in ("total", "totalCount", "total_count"):
        value = _integer(data.get(key))
        if value is not None:
            return value
    return None


def _marketplace_tz(marketplace: str) -> tuple[str, str]:
    marketplace, config = _marketplace_config(marketplace)
    return marketplace, config["site_tz"]


def target_dates_for_marketplace(
    marketplace: str,
    *,
    now_utc: datetime | None = None,
    recheck_days: int = DEFAULT_DAILY_RECHECK_DAYS,
) -> tuple[date, date, date, list[date]]:
    """返回 (当地今天, 昨日/窗口截止, 窗口起点, 窗口内升序日期列表)。"""
    if recheck_days < 1:
        raise ValueError("recheck_days 必须 >= 1")
    marketplace, site_tz_name = _marketplace_tz(marketplace)
    current = now_utc or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    local_today = current.astimezone(ZoneInfo(site_tz_name)).date()
    yesterday = local_today - timedelta(days=1)
    window_start = yesterday - timedelta(days=recheck_days - 1)
    dates = [
        window_start + timedelta(days=offset)
        for offset in range((yesterday - window_start).days + 1)
    ]
    return local_today, yesterday, window_start, dates


def _enabled_targets(
    connection: Any,
    *,
    marketplace: str | None = None,
) -> list[ReviewTarget]:
    normalized = None
    if marketplace:
        normalized, _ = _marketplace_config(marketplace)
    rows = connection.execute(
        """
        SELECT
            t.marketplace,
            t.parent_asin,
            t.source,
            t.effective_from,
            (
                SELECT max(d.last_success_at)
                FROM dws.sellersprite_own_parent_review_daily AS d
                WHERE d.marketplace = t.marketplace
                  AND d.parent_asin = t.parent_asin
            ) AS last_success_at,
            t.last_attempt_at
        FROM mdm.sellersprite_own_review_target AS t
        WHERE t.enabled
          AND t.effective_from <= CASE
              WHEN t.marketplace = 'UK'
                  THEN (now() AT TIME ZONE 'Europe/London')::date
              ELSE (now() AT TIME ZONE 'America/Los_Angeles')::date
          END
          AND (%s::text IS NULL OR t.marketplace = %s::text)
        ORDER BY t.last_attempt_at ASC NULLS FIRST, t.marketplace, t.parent_asin
        """,
        (normalized, normalized),
    ).fetchall()
    targets: list[ReviewTarget] = []
    for row in rows:
        targets.append(
            ReviewTarget(
                marketplace=str(row[0]),
                parent_asin=str(row[1]),
                source=str(row[2] or "manual"),
                effective_from=row[3] if len(row) > 3 else None,
                last_success_at=row[4] if len(row) > 4 else None,
                last_attempt_at=row[5] if len(row) > 5 else None,
            )
        )
    return order_targets_for_rotation(targets)


def order_targets_for_rotation(targets: list[ReviewTarget]) -> list[ReviewTarget]:
    """轮转顺序：从未尝试的优先，其次按最近一次尝试时间从旧到新（失败也刷新尝试时间）。"""
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    def key(target: ReviewTarget) -> tuple[Any, ...]:
        attempted = target.last_attempt_at is not None
        attempt = target.last_attempt_at or epoch
        if attempt.tzinfo is None:
            attempt = attempt.replace(tzinfo=timezone.utc)
        return (attempted, attempt, target.marketplace, target.parent_asin)
    return sorted(targets, key=key)


def _mark_target_attempt(
    connection: Any, target: ReviewTarget, *, now_utc: datetime | None = None
) -> None:
    connection.execute(
        """
        UPDATE mdm.sellersprite_own_review_target
        SET last_attempt_at = %s
        WHERE marketplace = %s AND parent_asin = %s
        """,
        (now_utc or datetime.now(timezone.utc), target.marketplace, target.parent_asin),
    )
    connection.commit()


def _monthly_report_done(connection: Any) -> bool:
    row = connection.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM meta.sync_run
            WHERE job_code = 'sellersprite_market_monthly'
              AND status = 'success'
              AND started_at >= date_trunc('month', now() AT TIME ZONE 'Asia/Shanghai')
                  AT TIME ZONE 'Asia/Shanghai'
        )
        """
    ).fetchone()
    return bool(row and row[0])


def build_daily_plan(
    *,
    used_this_month: int,
    monthly_report_done: bool,
    target_count: int,
    requested_parents: int | None = None,
    monthly_budget: int = DEFAULT_BUDGET,
    protected_reserve: int = DEFAULT_RESERVE,
    max_requests: int = DEFAULT_DAILY_MAX_REQUESTS,
    max_pages_per_parent: int = DEFAULT_DAILY_MAX_PAGES_PER_PARENT,
    recheck_days: int = DEFAULT_DAILY_RECHECK_DAYS,
    monthly_report_reserve: int = DEFAULT_MONTHLY_REPORT_RESERVE,
    marketplace: str | None = None,
) -> dict[str, Any]:
    """计算本班请求预算与动态处理上限。

    与卖家精灵共享 4000 次/月（自动上限 3800，保留 200 人工）。owner 已决定停用月报，
    monthly_report_reserve 默认 0（保留参数供临时启月报时显式预留）。每日默认最多 120
    次：120×30=3600，自动上限内留 200 余量。

    计划阶段**不再按最坏页数一次性预选父体**：每个父体至少消耗 1 次请求，所以计划最多
    尝试 `min(target, requested, daily_request_budget)` 个父体；实际运行按轮转顺序逐父体
    采集，每完成一个后用剩余请求预算继续下一个，直到全部尝试完或预算真正用完。
    `max_parents_by_budget`（每父 1 页时的乐观上限）与
    `worst_case_parents_by_budget`（每父用满 max_pages_per_parent 的最坏情况）只作估算，
    不再决定预选数量；`selected_parents`/`deferred_parents`/`budget_limited` 在运行结束
    时按实际动态结果回填。未轮到/未翻完的日期显式写 unknown 或 partial，不写假 complete。
    轮转按最近一次尝试时间（任何状态都刷新），避免长期失败父体霸占额度。
    """
    target_count = max(0, target_count)
    available_auto_budget = max(
        0, monthly_budget - protected_reserve - used_this_month
    )
    if monthly_report_done:
        monthly_reserve_held = 0
    else:
        monthly_reserve_held = min(
            max(0, monthly_report_reserve), available_auto_budget
        )
    available_for_daily = max(0, available_auto_budget - monthly_reserve_held)
    daily_request_budget = min(max(0, max_requests), available_for_daily)
    requested = target_count if requested_parents is None else max(0, requested_parents)
    pages_per_parent = max(1, max_pages_per_parent)
    request_cap = min(target_count, requested)
    if daily_request_budget <= 0:
        selected_parents = 0
    else:
        # 每个父体至少 1 次请求；动态逐父体继续，预算决定实际能走多远。
        selected_parents = min(request_cap, daily_request_budget)
    deferred_parents = max(0, target_count - selected_parents)
    budget_limited = bool(
        (target_count > 0 and daily_request_budget == 0)
        or (request_cap > 0 and daily_request_budget < request_cap)
    )
    return {
        "marketplace": marketplace or "ALL",
        "used_this_month": used_this_month,
        "monthly_budget": monthly_budget,
        "protected_reserve": protected_reserve,
        "available_auto_budget": available_auto_budget,
        "monthly_report_done": bool(monthly_report_done),
        "monthly_report_reserve_held": monthly_reserve_held,
        "available_for_daily": available_for_daily,
        "max_requests": max_requests,
        "daily_request_budget": daily_request_budget,
        "requested_parents": requested,
        "target_parents": target_count,
        "selected_parents": selected_parents,
        "deferred_parents": deferred_parents,
        "planned_dynamic": True,
        "max_pages_per_parent": max_pages_per_parent,
        "max_parents_by_budget": daily_request_budget,
        "worst_case_parents_by_budget": daily_request_budget // pages_per_parent,
        "recheck_days": recheck_days,
        "page_size": PAGE_SIZE,
        "budget_limited": budget_limited,
        "no_daily_budget": target_count > 0 and daily_request_budget == 0,
    }


def _note_observed(parsed: dict[str, Any], outcome: ParentFetchOutcome) -> None:
    local_date = parsed.get("local_date")
    if not isinstance(local_date, date):
        return
    outcome.fetched_by_date.setdefault(local_date, []).append(parsed)
    if outcome.observed_min_date is None or local_date < outcome.observed_min_date:
        outcome.observed_min_date = local_date
    if outcome.observed_newest_date is None or local_date > outcome.observed_newest_date:
        outcome.observed_newest_date = local_date
    published_at = parsed.get("published_at")
    if isinstance(published_at, datetime):
        if published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=timezone.utc)
        if (
            outcome.observed_min_published_at is None
            or published_at < outcome.observed_min_published_at
        ):
            outcome.observed_min_published_at = published_at


def fetch_review_window(
    connection: Any,
    client: Any,
    *,
    marketplace: str,
    parent_asin: str,
    run_id: int,
    report_month: date,
    window_start: date,
    window_end: date,
    max_pages_per_parent: int,
    stats: RunStats,
) -> ParentFetchOutcome:
    """从 page=1 倒序翻到越过窗口起点/自然末页；不依赖无效的日期参数。"""
    marketplace, _ = _marketplace_config(marketplace)
    outcome = ParentFetchOutcome(marketplace=marketplace, parent_asin=parent_asin)
    for page in range(1, max_pages_per_parent + 1):
        try:
            data = client.call(
                connection,
                run_id=run_id,
                report_month=report_month,
                tool_name="review",
                arguments={
                    "marketplace": marketplace,
                    "asin": parent_asin,
                    "starList": [1, 2, 3, 4, 5],
                    "page": page,
                    "size": PAGE_SIZE,
                },
            )
        except BudgetExhausted as error:
            outcome.budget_exhausted = True
            outcome.failure_status = "partial" if outcome.pages_done > 0 else "unknown"
            outcome.failure_reason = f"额度/请求上限不足：{error}"
            break
        except Exception as error:  # noqa: BLE001 - 单父体失败要落 failed 状态并继续审计
            stats.request_count += 1
            stats.errors += 1
            outcome.failure_status = "failed"
            outcome.failure_reason = f"读取失败：{type(error).__name__}: {error}"
            print(
                f"每日评论读取失败 parent={parent_asin} page={page}: {error}",
                flush=True,
            )
            break

        stats.request_count += 1
        items = _items(data)
        stats.rows_read += len(items)
        outcome.pages_done += 1
        outcome.rows_fetched += len(items)
        total = _source_total(data)
        if total is not None:
            outcome.source_total = total

        parsed_items: list[dict[str, Any]] = []
        for record in items:
            parsed = _parse_own_review(parent_asin, record, marketplace=marketplace)
            if parsed is None:
                continue
            parsed_items.append(parsed)
            _note_observed(parsed, outcome)

        # 事项 189：低星提醒生效日之后的“迟到评论”不算历史补录（仍应发提醒），
        # 生效日之前才标 is_backfill=true；未配置站点沿用原 window_end 口径。
        from generate_sellersprite_low_star_alerts import alert_effective_dates

        alert_effective_from = alert_effective_dates(connection).get(marketplace)
        alert_late_before = alert_effective_from or window_end

        inserted, skipped = _upsert_own_reviews(
            connection,
            parent_asin=parent_asin,
            items=items,
            cutoff=window_start,
            report_month=report_month,
            run_id=run_id,
            marketplace=marketplace,
            backfill_new=False,
            late_before=alert_late_before,
        )
        stats.rows_inserted += inserted
        stats.rows_skipped += skipped
        outcome.inserted += inserted
        outcome.skipped += skipped

        cutoff_start_utc = local_date_start_utc(window_start, marketplace)
        if (
            outcome.observed_min_published_at is not None
            and outcome.observed_min_published_at < cutoff_start_utc
        ):
            outcome.crossed_date_cutoff = True

        has_next = data.get("hasNextPage") if isinstance(data, dict) else None
        pages = _integer(data.get("pages")) if isinstance(data, dict) else None
        data_page = _integer(data.get("page")) if isinstance(data, dict) else None
        effective_page = data_page or page
        natural_by_page = (
            has_next is False
            or (pages is not None and effective_page >= pages)
            or (
                outcome.source_total == 0
                and not items
            )
            or (
                outcome.source_total is not None
                and outcome.rows_fetched >= outcome.source_total
            )
        )
        if outcome.crossed_date_cutoff or natural_by_page:
            outcome.natural_end = natural_by_page
            break
        if not items:
            # 空页但接口既没有说结束、total 也不为 0：按未完成处理，绝不把空页当真实 0。
            outcome.incomplete_empty_page = True
            if outcome.failure_status is None:
                outcome.failure_status = "partial"
                outcome.failure_reason = "返回空页但接口未自然结束，空页不能视为真实 0"
            break
    return outcome


def _detail_rows_by_date(
    connection: Any,
    *,
    marketplace: str,
    parent_asin: str,
    target_dates: list[date],
) -> dict[date, int]:
    if not target_dates:
        return {}
    rows = connection.execute(
        """
        SELECT local_date, count(*)::bigint
        FROM stg.sellersprite_own_parent_review
        WHERE marketplace = %s
          AND parent_asin = %s
          AND local_date = ANY(%s)
        GROUP BY local_date
        """,
        (marketplace, parent_asin, list(target_dates)),
    ).fetchall()
    result: dict[date, int] = {}
    for row in rows:
        if row and row[0] is not None:
            result[row[0]] = int(row[1])
    return result


def derive_daily_statuses(
    *,
    marketplace: str,
    parent_asin: str,
    business_tz: str,
    local_today: date,
    target_dates: list[date],
    expected_start_date: date,
    expected_end_date: date,
    pages_done: int,
    source_total: int | None,
    rows_fetched: int,
    fetched_by_date: dict[date, list[dict[str, Any]]],
    detail_rows_by_date: dict[date, int] | None,
    natural_end: bool,
    crossed_date_cutoff: bool,
    observed_min_date: date | None,
    observed_newest_date: date | None,
    observed_min_published_at: datetime | None = None,
    incomplete_empty_page: bool = False,
    failure_status: str | None = None,
    failure_reason: str | None = None,
    batch_id: str | None = None,
    source: str = DAILY_SOURCE,
) -> list[dict[str, Any]]:
    """纯函数派生每日状态，便于单测覆盖无评论/缺页/失败/全零占位/恢复。"""
    marketplace, _ = _marketplace_config(marketplace)
    ordered_dates = sorted(target_dates)
    parent_mismatch_reason = None
    if (
        failure_status is None
        and natural_end
        and source_total is not None
        and rows_fetched != source_total
    ):
        parent_mismatch_reason = (
            f"接口total={source_total}与已抓取条数={rows_fetched}不一致"
        )
    rows: list[dict[str, Any]] = []
    for target_date in ordered_dates:
        db_rows = (
            None
            if detail_rows_by_date is None
            else int(detail_rows_by_date.get(target_date, 0) or 0)
        )
        unique_by_fingerprint: dict[str, dict[str, Any]] = {}
        for parsed in fetched_by_date.get(target_date, []):
            fingerprint = str(parsed.get("review_fingerprint") or "")
            if fingerprint and fingerprint not in unique_by_fingerprint:
                unique_by_fingerprint[fingerprint] = parsed
        fetched_count = len(unique_by_fingerprint)
        row: dict[str, Any] = {
            "marketplace": marketplace,
            "parent_asin": parent_asin,
            "local_date": target_date,
            "business_tz": business_tz,
            "new_review_count": None,
            "low_star_count": None,
            "star_counts": None,
            "coverage_status": "unknown",
            "reason": None,
            "covered_until": None,
            "source": source,
            "batch_id": batch_id,
            "pages_done": pages_done,
            "source_total": source_total,
            "expected_start_date": expected_start_date,
            "expected_end_date": expected_end_date,
            "observed_oldest_date": observed_min_date,
            "observed_newest_date": observed_newest_date,
            "fetched_rows": rows_fetched,
            "detail_rows": db_rows,
            "natural_end": bool(natural_end),
            "crossed_date_cutoff": bool(crossed_date_cutoff),
            "reconciled": False,
        }
        if target_date >= local_today:
            row["coverage_status"] = "in_progress"
            row["reason"] = "当地日尚未结束"
            rows.append(row)
            continue
        if failure_status not in (None, "partial") or (
            failure_status == "partial" and pages_done == 0
        ):
            row["coverage_status"] = failure_status
            row["reason"] = failure_reason or "未完成抓取"
            rows.append(row)
            continue
        if incomplete_empty_page:
            row["coverage_status"] = "partial"
            row["reason"] = failure_reason or "返回空页但接口未自然结束，不能视为真实 0"
            rows.append(row)
            continue
        if parent_mismatch_reason:
            row["coverage_status"] = "partial"
            row["reason"] = parent_mismatch_reason
            rows.append(row)
            continue
        watermark = observed_min_published_at
        if watermark is not None and watermark.tzinfo is None:
            watermark = watermark.replace(tzinfo=timezone.utc)
        covered = (
            natural_end
            or crossed_date_cutoff
            or (
                watermark is not None
                and watermark < local_date_start_utc(target_date, marketplace)
            )
        )
        if not covered:
            row["coverage_status"] = "partial"
            row["reason"] = (
                failure_reason
                if failure_status == "partial" and failure_reason
                else "翻页未覆盖该日期（达到页数上限或接口提前停止）"
            )
            rows.append(row)
            continue
        if failure_status == "partial" and detail_rows_by_date is None:
            row["coverage_status"] = "partial"
            row["reason"] = failure_reason or "本次抓取未完成"
            rows.append(row)
            continue
        if db_rows is None or fetched_count != db_rows:
            row["coverage_status"] = "partial"
            row["reason"] = (
                f"明细对账不一致：本次抓取{fetched_count}条，库内{db_rows}条"
            )
            rows.append(row)
            continue
        star_counts = {str(star): 0 for star in range(1, 6)}
        low_star_count = 0
        for parsed in unique_by_fingerprint.values():
            star = parsed.get("star")
            if isinstance(star, int) and 1 <= star <= 5:
                star_counts[str(star)] += 1
                if star <= 3:
                    low_star_count += 1
        row.update(
            {
                "new_review_count": fetched_count,
                "low_star_count": low_star_count,
                "star_counts": star_counts,
                "coverage_status": "complete",
                "reason": None,
                "reconciled": True,
            }
        )
        rows.append(row)
    complete_dates = [
        row["local_date"]
        for row in rows
        if row["coverage_status"] == "complete"
    ]
    covered_until = max(complete_dates) if complete_dates else None
    for row in rows:
        row["covered_until"] = covered_until
    return rows


def _upsert_daily_statuses(
    connection: Any,
    rows: list[dict[str, Any]],
    *,
    preserve_complete: bool = False,
) -> None:
    now_utc = datetime.now(timezone.utc)
    for row in rows:
        complete = row["coverage_status"] == "complete"
        conflict_guard = (
            "\n                WHERE (EXCLUDED.coverage_status = 'complete'"
            " OR t.coverage_status <> 'complete')"
            if preserve_complete
            else ""
        )
        connection.execute(
            f"""
            INSERT INTO dws.sellersprite_own_parent_review_daily AS t (
                marketplace, parent_asin, local_date, business_tz,
                new_review_count, low_star_count, star_counts,
                coverage_status, reason, covered_until, last_success_at,
                source, batch_id, pages_done, source_total,
                expected_start_date, expected_end_date,
                observed_oldest_date, observed_newest_date,
                fetched_rows, detail_rows, natural_end, crossed_date_cutoff,
                reconciled
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                %s,%s,%s,%s,%s,%s,%s,%s,%s
            )
            ON CONFLICT (marketplace, parent_asin, local_date) DO UPDATE SET
                business_tz = EXCLUDED.business_tz,
                new_review_count = EXCLUDED.new_review_count,
                low_star_count = EXCLUDED.low_star_count,
                star_counts = EXCLUDED.star_counts,
                coverage_status = EXCLUDED.coverage_status,
                reason = EXCLUDED.reason,
                covered_until = GREATEST(EXCLUDED.covered_until, t.covered_until),
                last_success_at = CASE
                    WHEN EXCLUDED.coverage_status = 'complete' THEN now()
                    ELSE t.last_success_at
                END,
                source = EXCLUDED.source,
                batch_id = EXCLUDED.batch_id,
                pages_done = EXCLUDED.pages_done,
                source_total = EXCLUDED.source_total,
                expected_start_date = EXCLUDED.expected_start_date,
                expected_end_date = EXCLUDED.expected_end_date,
                observed_oldest_date = EXCLUDED.observed_oldest_date,
                observed_newest_date = EXCLUDED.observed_newest_date,
                fetched_rows = EXCLUDED.fetched_rows,
                detail_rows = EXCLUDED.detail_rows,
                natural_end = EXCLUDED.natural_end,
                crossed_date_cutoff = EXCLUDED.crossed_date_cutoff,
                reconciled = EXCLUDED.reconciled,
                previous_coverage_status = CASE
                    WHEN (t.coverage_status IS DISTINCT FROM EXCLUDED.coverage_status
                          OR t.reason IS DISTINCT FROM EXCLUDED.reason
                          OR t.new_review_count IS DISTINCT FROM EXCLUDED.new_review_count
                          OR t.low_star_count IS DISTINCT FROM EXCLUDED.low_star_count
                          OR t.star_counts IS DISTINCT FROM EXCLUDED.star_counts)
                    THEN t.coverage_status
                    ELSE t.previous_coverage_status
                END,
                previous_reason = CASE
                    WHEN (t.coverage_status IS DISTINCT FROM EXCLUDED.coverage_status
                          OR t.reason IS DISTINCT FROM EXCLUDED.reason
                          OR t.new_review_count IS DISTINCT FROM EXCLUDED.new_review_count
                          OR t.low_star_count IS DISTINCT FROM EXCLUDED.low_star_count
                          OR t.star_counts IS DISTINCT FROM EXCLUDED.star_counts)
                    THEN t.reason
                    ELSE t.previous_reason
                END,
                previous_new_review_count = CASE
                    WHEN (t.coverage_status IS DISTINCT FROM EXCLUDED.coverage_status
                          OR t.reason IS DISTINCT FROM EXCLUDED.reason
                          OR t.new_review_count IS DISTINCT FROM EXCLUDED.new_review_count
                          OR t.low_star_count IS DISTINCT FROM EXCLUDED.low_star_count
                          OR t.star_counts IS DISTINCT FROM EXCLUDED.star_counts)
                    THEN t.new_review_count
                    ELSE t.previous_new_review_count
                END,
                previous_low_star_count = CASE
                    WHEN (t.coverage_status IS DISTINCT FROM EXCLUDED.coverage_status
                          OR t.reason IS DISTINCT FROM EXCLUDED.reason
                          OR t.new_review_count IS DISTINCT FROM EXCLUDED.new_review_count
                          OR t.low_star_count IS DISTINCT FROM EXCLUDED.low_star_count
                          OR t.star_counts IS DISTINCT FROM EXCLUDED.star_counts)
                    THEN t.low_star_count
                    ELSE t.previous_low_star_count
                END,
                previous_star_counts = CASE
                    WHEN (t.coverage_status IS DISTINCT FROM EXCLUDED.coverage_status
                          OR t.reason IS DISTINCT FROM EXCLUDED.reason
                          OR t.new_review_count IS DISTINCT FROM EXCLUDED.new_review_count
                          OR t.low_star_count IS DISTINCT FROM EXCLUDED.low_star_count
                          OR t.star_counts IS DISTINCT FROM EXCLUDED.star_counts)
                    THEN t.star_counts
                    ELSE t.previous_star_counts
                END,
                revision = t.revision + CASE
                    WHEN (t.coverage_status IS DISTINCT FROM EXCLUDED.coverage_status
                          OR t.reason IS DISTINCT FROM EXCLUDED.reason
                          OR t.new_review_count IS DISTINCT FROM EXCLUDED.new_review_count
                          OR t.low_star_count IS DISTINCT FROM EXCLUDED.low_star_count
                          OR t.star_counts IS DISTINCT FROM EXCLUDED.star_counts)
                    THEN 1
                    ELSE 0
                END,
                updated_at = now()
            {conflict_guard}""",
            (
                row["marketplace"],
                row["parent_asin"],
                row["local_date"],
                row["business_tz"],
                row["new_review_count"],
                row["low_star_count"],
                Jsonb(row["star_counts"]) if row["star_counts"] is not None else None,
                row["coverage_status"],
                row["reason"],
                row["covered_until"],
                now_utc if complete else None,
                row["source"],
                row["batch_id"],
                row["pages_done"],
                row["source_total"],
                row["expected_start_date"],
                row["expected_end_date"],
                row["observed_oldest_date"],
                row["observed_newest_date"],
                row["fetched_rows"],
                row["detail_rows"],
                row["natural_end"],
                row["crossed_date_cutoff"],
                row["reconciled"],
            ),
        )
    connection.commit()


def _status_common_dates(
    target: ReviewTarget, *, now_utc: datetime | None, recheck_days: int
) -> tuple[str, date, date, date, list[date]]:
    marketplace, business_tz = _marketplace_tz(target.marketplace)
    local_today, yesterday, window_start, dates = target_dates_for_marketplace(
        marketplace, now_utc=now_utc, recheck_days=recheck_days
    )
    if target.effective_from is not None:
        dates = [day for day in dates if day >= target.effective_from]
        if dates:
            window_start = dates[0]
        else:
            # 清单生效日晚于窗口内最近已结束日：保留一条当地今日 in_progress 记录，
            # 让工作台能看到目标存在而不是无记录。
            dates = [local_today]
            window_start = local_today
    return marketplace, business_tz, local_today, window_start, dates


def _write_unfetched_statuses(
    connection: Any,
    targets: list[ReviewTarget],
    *,
    now_utc: datetime | None,
    recheck_days: int,
    batch_id_prefix: str,
    coverage_status: str,
    reason: str,
) -> None:
    for target in targets:
        marketplace, business_tz, local_today, window_start, dates = (
            _status_common_dates(target, now_utc=now_utc, recheck_days=recheck_days)
        )
        rows = derive_daily_statuses(
            marketplace=marketplace,
            parent_asin=target.parent_asin,
            business_tz=business_tz,
            local_today=local_today,
            target_dates=dates,
            expected_start_date=window_start,
            expected_end_date=dates[-1],
            pages_done=0,
            source_total=None,
            rows_fetched=0,
            fetched_by_date={},
            detail_rows_by_date=None,
            natural_end=False,
            crossed_date_cutoff=False,
            observed_min_date=None,
            observed_newest_date=None,
            failure_status=coverage_status,
            failure_reason=reason,
            batch_id=f"{batch_id_prefix}:{marketplace}:{target.parent_asin}",
        )
        _upsert_daily_statuses(connection, rows, preserve_complete=True)


def sync_target_window(
    connection: Any,
    client: Any,
    *,
    target: ReviewTarget,
    run_id: int,
    report_month: date,
    now_utc: datetime | None,
    recheck_days: int,
    max_pages_per_parent: int,
    stats: RunStats,
    batch_id_prefix: str,
) -> dict[str, Any]:
    _mark_target_attempt(connection, target, now_utc=now_utc)
    marketplace, business_tz, local_today, window_start, dates = _status_common_dates(
        target, now_utc=now_utc, recheck_days=recheck_days
    )
    window_end = dates[-1]
    outcome = fetch_review_window(
        connection,
        client,
        marketplace=marketplace,
        parent_asin=target.parent_asin,
        run_id=run_id,
        report_month=report_month,
        window_start=window_start,
        window_end=window_end,
        max_pages_per_parent=max_pages_per_parent,
        stats=stats,
    )
    detail_counts = (
        _detail_rows_by_date(
            connection,
            marketplace=marketplace,
            parent_asin=target.parent_asin,
            target_dates=dates,
        )
        if outcome.failure_status in (None, "partial")
        else None
    )
    batch_id = f"{batch_id_prefix}:{marketplace}:{target.parent_asin}"
    rows = derive_daily_statuses(
        marketplace=marketplace,
        parent_asin=target.parent_asin,
        business_tz=business_tz,
        local_today=local_today,
        target_dates=dates,
        expected_start_date=window_start,
        expected_end_date=window_end,
        pages_done=outcome.pages_done,
        source_total=outcome.source_total,
        rows_fetched=outcome.rows_fetched,
        fetched_by_date=outcome.fetched_by_date,
        detail_rows_by_date=detail_counts,
        natural_end=outcome.natural_end,
        crossed_date_cutoff=outcome.crossed_date_cutoff,
        observed_min_date=outcome.observed_min_date,
        observed_newest_date=outcome.observed_newest_date,
        observed_min_published_at=outcome.observed_min_published_at,
        incomplete_empty_page=outcome.incomplete_empty_page,
        failure_status=outcome.failure_status,
        failure_reason=outcome.failure_reason,
        batch_id=batch_id,
    )
    # 中途额度耗尽（BudgetExhausted）时，未覆盖日期会派生为 partial/unknown；
    # 已有 complete 的日期与计数不得因此被抹掉，但仍允许本次新达成的 complete 正常更新。
    _upsert_daily_statuses(
        connection, rows, preserve_complete=bool(outcome.budget_exhausted)
    )
    summary = {
        "marketplace": marketplace,
        "parent_asin": target.parent_asin,
        "target_dates": [d.isoformat() for d in dates],
        "pages_done": outcome.pages_done,
        "source_total": outcome.source_total,
        "rows_fetched": outcome.rows_fetched,
        "rows_inserted": outcome.inserted,
        "rows_skipped": outcome.skipped,
        "natural_end": outcome.natural_end,
        "crossed_date_cutoff": outcome.crossed_date_cutoff,
        "incomplete_empty_page": outcome.incomplete_empty_page,
        "observed_min_date": (
            outcome.observed_min_date.isoformat()
            if outcome.observed_min_date
            else None
        ),
        "observed_newest_date": (
            outcome.observed_newest_date.isoformat()
            if outcome.observed_newest_date
            else None
        ),
        "failure_status": outcome.failure_status,
        "failure_reason": outcome.failure_reason,
        "budget_exhausted": outcome.budget_exhausted,
        "complete_dates": [
            row["local_date"].isoformat()
            for row in rows
            if row["coverage_status"] == "complete"
        ],
    }
    print(
        "每日评论进度 "
        f"target={marketplace}:{target.parent_asin} pages={outcome.pages_done} "
        f"rows={outcome.rows_fetched} complete_dates={len(summary['complete_dates'])} "
        f"failure={outcome.failure_status or '-'}",
        flush=True,
    )
    return summary


def _remaining_request_budget(client: Any) -> int | None:
    """当班剩余请求数；客户端没有计数属性时返回 None（交由调用内部预算守卫兜底）。"""
    max_requests = getattr(client, "max_requests", None)
    run_requests = getattr(client, "run_requests", None)
    if isinstance(max_requests, int) and isinstance(run_requests, int):
        return max(0, max_requests - run_requests)
    return None


def _apply_plan_actuals(
    plan: dict[str, Any],
    *,
    target_summaries: list[dict[str, Any]],
    deferred: list[dict[str, Any]],
    requests_used: int,
    budget_exhausted: bool = False,
) -> None:
    """用本班实际动态处理结果回填计划字段（meta.sync_run.details.plan 与 stdout 一致）。"""
    attempted = len(target_summaries)
    completed = 0
    failed = 0
    for summary in target_summaries:
        if summary.get("failure_status") is not None:
            failed += 1
            continue
        target_dates = summary.get("target_dates")
        complete_dates = summary.get("complete_dates") or []
        if target_dates is None or set(complete_dates) >= set(target_dates):
            completed += 1
    plan["selected_parents"] = attempted
    plan["deferred_parents"] = len(deferred)
    plan["budget_limited"] = bool(budget_exhausted) or any(
        item.get("kind") == "budget" for item in deferred
    )
    plan["parents_attempted"] = attempted
    plan["parents_completed"] = completed
    # 翻满页数上限/仅部分日期 complete 但无读失败的父体：既非 completed 也非 failed。
    plan["parents_partial"] = max(0, attempted - completed - failed)
    plan["parents_failed"] = failed
    plan["requests_used"] = requests_used


def _print_actual_plan(
    plan: dict[str, Any], deferred: list[dict[str, Any]]
) -> None:
    """运行结束后打印回填后的实际计划；成功、partial 与异常路径都要进 journal。"""
    print(
        "卖家精灵每日评论计划(实际): "
        f"selected_parents={plan.get('selected_parents')}, "
        f"deferred_parents={plan.get('deferred_parents')}, "
        f"budget_limited={plan.get('budget_limited')}, "
        f"requests_used={plan.get('requests_used')}, "
        f"daily_request_budget={plan.get('daily_request_budget')}, "
        f"max_pages_per_parent={plan.get('max_pages_per_parent')}",
        flush=True,
    )
    print(
        "卖家精灵每日评论父体结果(实际): "
        f"parents_attempted={plan.get('parents_attempted', 0)}, "
        f"parents_completed={plan.get('parents_completed', 0)}, "
        f"parents_partial={plan.get('parents_partial', 0)}, "
        f"parents_failed={plan.get('parents_failed', 0)}",
        flush=True,
    )
    budget_deferred = sum(1 for item in deferred if item.get("kind") == "budget")
    cap_deferred = sum(
        1 for item in deferred if item.get("kind") == "max_parents"
    )
    print(
        "卖家精灵每日评论轮转(实际): "
        f"deferred_budget={budget_deferred}, "
        f"deferred_max_parents={cap_deferred}; "
        "parents_attempted=completed+partial+failed，"
        "parents_partial 含翻满页数上限或仅部分日期 complete"
        "（无读失败、无页内预算耗尽），"
        "parents_failed 含读失败与页内 BudgetExhausted",
        flush=True,
    )


def run_daily_sync(
    args: argparse.Namespace, *, now_utc: datetime | None = None
) -> dict[str, Any]:
    report_month = _month_start(getattr(args, "month", None))
    marketplace_filter = getattr(args, "marketplace", None)
    if marketplace_filter in (None, "", "ALL"):
        normalized_marketplace = None
    else:
        normalized_marketplace, _ = _marketplace_config(marketplace_filter)
    recheck_days = int(
        getattr(args, "recheck_days", DEFAULT_DAILY_RECHECK_DAYS)
    )
    now_value = now_utc or datetime.now(timezone.utc)
    with database_connection(profile="sync") as connection:
        used_this_month = _month_used(connection)
        monthly_done = _monthly_report_done(connection)
        targets = _enabled_targets(connection, marketplace=normalized_marketplace)
        plan = build_daily_plan(
            used_this_month=used_this_month,
            monthly_report_done=monthly_done,
            target_count=len(targets),
            requested_parents=getattr(args, "max_parents", None),
            monthly_budget=args.monthly_budget,
            protected_reserve=args.protected_reserve,
            max_requests=args.max_requests,
            max_pages_per_parent=args.max_pages_per_parent,
            recheck_days=recheck_days,
            monthly_report_reserve=getattr(
                args, "monthly_report_reserve", DEFAULT_MONTHLY_REPORT_RESERVE
            ),
            marketplace=marketplace_filter or "ALL",
        )
        print(
            "卖家精灵每日评论计划: "
            + ", ".join(f"{k}={v}" for k, v in plan.items())
        )
        if args.dry_run:
            preview = targets[: plan["selected_parents"]]
            return {
                "status": "dry_run",
                **plan,
                "preview_targets": ",".join(
                    f"{t.marketplace}:{t.parent_asin}" for t in preview
                )
                or None,
                "empty_tracking_list": len(targets) == 0,
            }

        context = _source_context(connection)
        batch_prefix = "pre"
        run_id = _start_run(
            connection,
            context,
            DAILY_JOB_CODE,
            report_month.strftime("%Y%m"),
            {
                "plan": plan,
                "scope": "own_parent_reviews_only",
                "parent_asin_only": True,
                "mode": "daily",
                "recheck_days": recheck_days,
            },
        )
        batch_prefix = f"run-{run_id}"
        stats = RunStats()
        details: dict[str, Any] = {
            "plan": plan,
            "targets": [],
            "deferred": [],
        }
        try:
            if not targets:
                reason = (
                    "跟踪清单 mdm.sellersprite_own_review_target 无启用的父ASIN；"
                    "请先由工作台/CLI 维护清单"
                )
                details["error"] = reason
                _apply_plan_actuals(
                    plan,
                    target_summaries=[],
                    deferred=[],
                    requests_used=stats.request_count,
                )
                _print_actual_plan(plan, details["deferred"])
                _finish_run(
                    connection,
                    run_id,
                    "failed",
                    stats,
                    details,
                    f"SellerSpriteError: {reason}",
                )
                raise SellerSpriteError(reason)

            if plan["no_daily_budget"]:
                reserve_text = ""
                if plan["monthly_report_reserve_held"]:
                    reserve_text = (
                        f"；月报预留 {plan['monthly_report_reserve_held']} 次"
                    )
                reason = (
                    f"本月已用 {plan['used_this_month']} 次，自动剩余 "
                    f"{plan['available_auto_budget']} 次{reserve_text}，"
                    "每日可用额度为 0"
                )
                details["budget_exhausted"] = reason
                _write_unfetched_statuses(
                    connection,
                    targets,
                    now_utc=now_value,
                    recheck_days=recheck_days,
                    batch_id_prefix=batch_prefix,
                    coverage_status="unknown",
                    reason=reason,
                )
                details["deferred"].extend(
                    [
                        {
                            "marketplace": target.marketplace,
                            "parent_asin": target.parent_asin,
                            "reason": reason,
                            "kind": "budget",
                        }
                        for target in targets
                    ]
                )
                _apply_plan_actuals(
                    plan,
                    target_summaries=details["targets"],
                    deferred=details["deferred"],
                    requests_used=stats.request_count,
                    budget_exhausted=True,
                )
                _print_actual_plan(plan, details["deferred"])
                _finish_run(
                    connection,
                    run_id,
                    "partial",
                    stats,
                    details,
                    f"SellerSpriteError: {reason}",
                )
                raise SellerSpriteError(reason)

            # 动态处理：按轮转顺序逐个父体采集，每完成一个后用剩余预算继续下一个；
            # 只有预算真正用完（或显式 --max-parents 截断）才把剩余父体记为 deferred。
            explicit_cap = min(len(targets), plan["requested_parents"])
            planned_limited_by_budget = bool(
                plan["daily_request_budget"] > 0
                and plan["selected_parents"] < explicit_cap
            )
            selected = targets[: plan["selected_parents"]]
            deferred = targets[plan["selected_parents"] :]

            client = SellerSpriteClient(
                secret_key=os.getenv("SELLERSPRITE_MCP_SECRET_KEY", ""),
                endpoint=os.getenv("SELLERSPRITE_MCP_ENDPOINT", ENDPOINT),
                monthly_budget=args.monthly_budget,
                protected_reserve=args.protected_reserve,
                max_requests=plan["daily_request_budget"],
                interval_seconds=args.interval_seconds,
            )
            budget_stop_reason: str | None = None
            for target in selected:
                if budget_stop_reason is None:
                    remaining = _remaining_request_budget(client)
                    if remaining is not None and remaining <= 0:
                        budget_stop_reason = (
                            f"本班请求上限 {plan['daily_request_budget']} 或月度自动额度已到，"
                            "剩余父体下一班按最近一次尝试时间轮转"
                        )
                        details["budget_exhausted"] = budget_stop_reason
                if budget_stop_reason is not None:
                    _write_unfetched_statuses(
                        connection,
                        [target],
                        now_utc=now_value,
                        recheck_days=recheck_days,
                        batch_id_prefix=batch_prefix,
                        coverage_status="unknown",
                        reason=budget_stop_reason,
                    )
                    details["deferred"].append(
                        {
                            "marketplace": target.marketplace,
                            "parent_asin": target.parent_asin,
                            "reason": budget_stop_reason,
                            "kind": "budget",
                        }
                    )
                    continue
                summary = sync_target_window(
                    connection,
                    client,
                    target=target,
                    run_id=run_id,
                    report_month=report_month,
                    now_utc=now_value,
                    recheck_days=recheck_days,
                    max_pages_per_parent=args.max_pages_per_parent,
                    stats=stats,
                    batch_id_prefix=batch_prefix,
                )
                details["targets"].append(summary)
                if summary["budget_exhausted"]:
                    budget_stop_reason = (
                        f"本班请求上限 {plan['daily_request_budget']} 或月度自动额度已到，"
                        "剩余父体下一班按最近一次尝试时间轮转"
                    )
                    details["budget_exhausted"] = budget_stop_reason

            if deferred:
                deferred_reason = (
                    "超出本班请求上限/额度，本班未轮到（按最近一次尝试时间轮转，"
                    "下一班优先）"
                )
                _write_unfetched_statuses(
                    connection,
                    deferred,
                    now_utc=now_value,
                    recheck_days=recheck_days,
                    batch_id_prefix=batch_prefix,
                    coverage_status="unknown",
                    reason=deferred_reason,
                )
                deferred_kind = (
                    "budget" if planned_limited_by_budget else "max_parents"
                )
                details["deferred"].extend(
                    [
                        {
                            "marketplace": t.marketplace,
                            "parent_asin": t.parent_asin,
                            "reason": deferred_reason,
                            "kind": deferred_kind,
                        }
                        for t in deferred
                    ]
                )
            _apply_plan_actuals(
                plan,
                target_summaries=details["targets"],
                deferred=details["deferred"],
                requests_used=stats.request_count,
                budget_exhausted=bool(details.get("budget_exhausted")),
            )
            # 预运行计划只是乐观预估；这里打印回填后的实际值，partial 退出也能在 journal 看到。
            _print_actual_plan(plan, details["deferred"])
            run_failed = bool(stats.errors or details.get("budget_exhausted"))
            status = "partial" if run_failed else "success"
            _finish_run(connection, run_id, status, stats, details)
            result = {
                "status": status,
                "sync_run_id": run_id,
                "requests": stats.request_count,
                "rows_read": stats.rows_read,
                "rows_inserted": stats.rows_inserted,
                "rows_skipped": stats.rows_skipped,
                "errors": stats.errors,
                "deferred_parents": len(details["deferred"]),
                **details,
            }
            if run_failed:
                raise SellerSpriteError(
                    f"每日评论任务部分失败，status={status}；sync_run_id={run_id}"
                )
            return result
        except SellerSpriteError:
            raise
        except BaseException as error:
            connection.rollback()
            row = connection.execute(
                "SELECT status FROM meta.sync_run WHERE sync_run_id=%s", (run_id,)
            ).fetchone()
            if row and row[0] == "running":
                try:
                    _apply_plan_actuals(
                        plan,
                        target_summaries=details["targets"],
                        deferred=details["deferred"],
                        requests_used=stats.request_count,
                        budget_exhausted=bool(details.get("budget_exhausted")),
                    )
                    _print_actual_plan(plan, details["deferred"])
                except Exception:
                    # 输出失败不得掩盖原始异常。
                    pass
                _finish_run(
                    connection,
                    run_id,
                    "failed",
                    stats,
                    details,
                    f"{type(error).__name__}: {error}",
                )
            raise


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--month", help="报告月份 YYYYMM；默认上一个自然月")
    parser.add_argument(
        "--marketplace",
        choices=("ALL", "US", "UK"),
        default="ALL",
        help="站点过滤：ALL（默认，清单内所有站点）/US/UK",
    )
    parser.add_argument(
        "--recheck-days",
        type=int,
        default=DEFAULT_DAILY_RECHECK_DAYS,
        help="滚动复查当地日数（含昨日），默认 7",
    )
    parser.add_argument(
        "--max-parents",
        "--parents",
        dest="max_parents",
        type=int,
        default=None,
        help="本班最多处理的清单父体数（默认按请求预算轮转）",
    )
    parser.add_argument(
        "--max-pages-per-parent",
        type=int,
        default=DEFAULT_DAILY_MAX_PAGES_PER_PARENT,
        help="单个父体单班最多翻页数，默认 3",
    )
    parser.add_argument(
        "--monthly-budget",
        type=int,
        default=int(os.getenv("SELLERSPRITE_MONTHLY_BUDGET", "4000")),
    )
    parser.add_argument(
        "--protected-reserve",
        type=int,
        default=int(os.getenv("SELLERSPRITE_PROTECTED_RESERVE", "200")),
    )
    parser.add_argument(
        "--monthly-report-reserve",
        type=int,
        default=DEFAULT_MONTHLY_REPORT_RESERVE,
        help="本月月报尚未成功前为月报预留的调用数；owner 已决定停月报，默认 0",
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=int(
            os.getenv(
                "SELLERSPRITE_OWN_REVIEWS_DAILY_MAX_REQUESTS_PER_RUN",
                str(DEFAULT_DAILY_MAX_REQUESTS),
            )
        ),
        help="本班最多请求数，默认 120",
    )
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=float(os.getenv("SELLERSPRITE_MIN_INTERVAL", "1.55")),
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="卖家精灵自家父ASIN评论每日同步与每日采集状态"
    )
    return add_arguments(parser)


def validate_args(args: argparse.Namespace) -> None:
    if getattr(args, "marketplace", "ALL") not in ("ALL", "US", "UK"):
        raise SystemExit("--marketplace 仅支持 ALL/US/UK")
    if getattr(args, "recheck_days", 7) < 1:
        raise SystemExit("--recheck-days 必须大于 0")
    if args.max_parents is not None and args.max_parents < 1:
        raise SystemExit("--max-parents 必须大于 0")
    if not 1 <= args.max_pages_per_parent <= 50:
        raise SystemExit("--max-pages-per-parent 必须在 1~50 之间")
    if args.monthly_budget < 1 or args.protected_reserve < 0:
        raise SystemExit("额度参数无效")
    if args.protected_reserve >= args.monthly_budget:
        raise SystemExit("--protected-reserve 必须小于 --monthly-budget")
    if getattr(args, "monthly_report_reserve", 0) < 0:
        raise SystemExit("--monthly-report-reserve 不得小于 0")
    if args.max_requests < 1:
        raise SystemExit("--max-requests 必须大于 0")
    if args.interval_seconds < 1.5:
        raise SystemExit("40次/分钟限制下 --interval-seconds 不得小于 1.5")


def main() -> None:
    args = build_parser().parse_args()
    validate_args(args)
    result = run_daily_sync(args)
    for key, value in result.items():
        if key in ("targets", "deferred"):
            continue
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
