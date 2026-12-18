#!/usr/bin/env python3
"""用卖家精灵 MCP review 工具补充自家父 ASIN 近期评论。

边界（owner 2026-12-15 已确认）：
* 只到父 ASIN 维度（Amazon 产品家族聚合），**不做**子 ASIN / MSKU / 店铺 / 运营归因；
* 不能并入领星自家评论事实表（dwd.fact_product_review），必须分开展示；
* 领星评论仍是自家评论的唯一权威来源，本链路只补近期（默认 90 天）文本评论缺口；
* 不采集外部竞品，不重复采销量/广告/关键词；
* 接口实测 startTimestamp/endTimestamp 无效：必须从 page=1 按日期倒序翻页并在本地截断；
* 返回 item 没有 asin、没有 reviewId：用 SHA-256(父ASIN+日期+星级+标题+正文) 幂等去重；
* 评论人姓名及个人标识（author/authorLabels/image/profileUrl 等）不落库；
* 每次 HTTP 请求前先写 meta.sellersprite_call_log（reserved 即占月额度）；
* 月额度与月报共用：4000 次/月，自动任务最多 3800，固定保留 200 次人工机动。

用法：
    python scripts/sync_sellersprite_own_reviews.py --dry-run
    python scripts/sync_sellersprite_own_reviews.py --max-parents 10 --days 90
    python scripts/data_platform.py sync-sellersprite-own-reviews --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any

from psycopg.types.json import Jsonb

from check_connection import database_connection
from sync_sellersprite_market import (
    DEFAULT_BUDGET,
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_RESERVE,
    ENDPOINT,
    MARKETPLACE,
    BudgetExhausted,
    RunStats,
    SellerSpriteClient,
    SellerSpriteError,
    _date_from_value,
    _finish_run,
    _integer,
    _items,
    _month_start,
    _source_context,
    _start_run,
    _text,
)


JOB_CODE = "sellersprite_own_parent_reviews"
DEFAULT_MARKETPLACE = "US"
MARKETPLACES = {
    "US": {"country_name": "美国", "site_tz": "America/Los_Angeles"},
    "UK": {"country_name": "英国", "site_tz": "Europe/London"},
}
DATE_ONLY_SHANGHAI_UTC_TIME = (16, 0, 0, 0)
UNKNOWN_DATE_ONLY_UTC_HOURS = (4, 5)
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?$"
)
DEFAULT_MAX_PARENTS_CAP = 40
DEFAULT_MAX_PAGES_PER_PARENT = 10
MAX_PAGES_PER_PARENT_LIMIT = 50
DEFAULT_DAYS = 90
PAGE_SIZE = 20
PARENT_SALES_DAYS = 30
DEFAULT_OWN_MAX_REQUESTS = int(
    os.getenv("SELLERSPRITE_OWN_REVIEWS_MAX_REQUESTS_PER_RUN", "500")
)

# 只按白名单保留非个人字段；author/authorLabels/image/profileUrl 等一律不进库。
OWN_REVIEW_SAFE_FIELDS = (
    "title",
    "content",
    "date",
    "star",
    "skus",
    "images",
    "videos",
    "likes",
    "verified",
    "vine",
    "free",
    "experience",
)


@dataclass(frozen=True)
class ParentCandidate:
    parent_asin: str
    units_30d: int
    review_count: int


def _normalize_text(value: Any) -> str:
    text = _text(value)
    if text is None:
        return ""
    return " ".join(text.split())


def _review_fingerprint(
    parent_asin: str,
    review_date: date | None,
    star: int | None,
    title: Any,
    content: Any,
) -> str:
    source = json.dumps(
        [
            parent_asin.strip(),
            review_date.isoformat() if review_date else None,
            star,
            _normalize_text(title),
            _normalize_text(content),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _review_content_key(
    marketplace: str,
    parent_asin: str,
    review_date: date | None,
    title: Any,
    content: Any,
) -> str:
    """不含星级的稳定内容标识（事项 189）。

    sha256(marketplace|parent_asin|review_date(UTC)|规范化标题|规范化正文)。
    与迁移 151 的 SQL 回填同规则；星级变化不会改变该值，因此仅评分下降不会被
    当成新评论提醒。review_fingerprint 仍含 star，保留用于明细稳定。
    """
    source = "|".join(
        (
            marketplace.strip(),
            parent_asin.strip(),
            review_date.isoformat() if review_date else "",
            _normalize_text(title),
            _normalize_text(content),
        )
    )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _safe_own_review(record: dict[str, Any]) -> dict[str, Any]:
    """白名单裁剪：评论人姓名/个人标识不落库，避免扩散到内部层。"""
    return {
        key: record.get(key)
        for key in OWN_REVIEW_SAFE_FIELDS
        if key in record
    }


def _variant_labels(safe: dict[str, Any]) -> list[Any]:
    value = safe.get("skus")
    if value is None:
        return []
    if isinstance(value, list):
        return [item for item in value if item not in (None, "")]
    text = _text(value)
    return [text] if text else []


def _marketplace_config(marketplace: str | None) -> tuple[str, dict[str, str]]:
    key = (marketplace or DEFAULT_MARKETPLACE).upper()
    if key not in MARKETPLACES:
        raise ValueError(f"不支持的站点 marketplace={marketplace!r}，可选：{','.join(MARKETPLACES)}")
    return key, MARKETPLACES[key]


def _epoch_ms_from_value(value: Any) -> tuple[int | None, str | None]:
    """把接口 date 原始值解析成毫秒时间戳，同时保留原值文本。"""
    if value in (None, "", 0, "0"):
        return None, None
    if isinstance(value, bool):
        return None, None
    if isinstance(value, (int, float)):
        raw = int(value)
        raw_text = str(raw)
    else:
        raw_text = str(value).strip()
        if not re.fullmatch(r"-?\d+(?:\.0+)?", raw_text):
            return None, None
        raw = int(raw_text.split(".", 1)[0])
    if raw > 10_000_000_000:
        return raw, raw_text
    return raw * 1000, raw_text


def decode_own_review_date(value: Any, marketplace: str = DEFAULT_MARKETPLACE) -> dict[str, Any] | None:
    """还原评论的原始时间戳、日期精度与站点展示日期。

    2026-12-16 用生产 stg 现有 2444 条样本核验（见 reports/卖家精灵评论每日状态-2026-12-16.md）：
    * 2425/2444 条的毫秒时间戳在 UTC 16:00:00，即 Asia/Shanghai 次日 00:00，
      它们是“只有日期、没有时刻”的合成零点；前台展示日期与 Shanghai 日期一致
      （B0HMV8VSKL 3★：库内旧 UTC 日期 11-23，原始 1795449600000 = 11-23 16:00 UTC
      = 11-24 00:00 Shanghai，前台显示 11-24）。
    * 少量 07:00/08:00 UTC 正好是 America/Los_Angeles 零点（夏令时/冬令时），
      按站点时区零点识别；UTC 零点归 UTC。
    * 其余非零点按真实时间戳，换算到站点时区（US America/Los_Angeles，
      UK Europe/London，自动处理夏令时）。
    * published_at 始终保留原始毫秒时间戳对应的 UTC 时刻；日期型样本不伪造时刻。
    """
    if value in (None, "", 0, "0") or isinstance(value, bool):
        return None
    marketplace, config = _marketplace_config(marketplace)
    site_tz_name = config["site_tz"]
    site_tz = ZoneInfo(site_tz_name)
    raw_ms, raw_text = _epoch_ms_from_value(value)
    if raw_ms is not None:
        seconds, millis = divmod(raw_ms, 1000)
        try:
            published_at = datetime.fromtimestamp(seconds, tz=timezone.utc) + timedelta(milliseconds=millis)
        except (OverflowError, OSError, ValueError):
            return None
        utc_time = (published_at.hour, published_at.minute, published_at.second, published_at.microsecond)
        sh_dt = published_at.astimezone(ZoneInfo("Asia/Shanghai"))
        site_dt = published_at.astimezone(site_tz)
        is_sh_midnight = (sh_dt.hour, sh_dt.minute, sh_dt.second, sh_dt.microsecond) == (0, 0, 0, 0)
        is_site_midnight = (site_dt.hour, site_dt.minute, site_dt.second, site_dt.microsecond) == (0, 0, 0, 0)
        is_utc_midnight = utc_time == (0, 0, 0, 0)
        if utc_time == DATE_ONLY_SHANGHAI_UTC_TIME and is_sh_midnight:
            return {
                "published_at": published_at,
                "raw_date": raw_text,
                "source_tz": "Asia/Shanghai",
                "local_date": sh_dt.date(),
                "date_precision": "date_only",
            }
        if is_site_midnight:
            return {
                "published_at": published_at,
                "raw_date": raw_text,
                "source_tz": site_tz_name,
                "local_date": site_dt.date(),
                "date_precision": "date_only",
            }
        if is_utc_midnight:
            return {
                "published_at": published_at,
                "raw_date": raw_text,
                "source_tz": "UTC",
                "local_date": published_at.date(),
                "date_precision": "date_only",
            }
        if (
            published_at.minute == 0
            and published_at.second == 0
            and published_at.microsecond == 0
            and published_at.hour in UNKNOWN_DATE_ONLY_UTC_HOURS
        ):
            # 04:00/05:00 UTC 等少量未知零点的日期型样本：按 UTC 日期保留 review_date，
            # 不按站点时区换算到前一日，也不伪造真实发表时刻。
            return {
                "published_at": published_at,
                "raw_date": raw_text,
                "source_tz": "UTC",
                "local_date": published_at.date(),
                "date_precision": "date_only",
            }
        return {
            "published_at": published_at,
            "raw_date": raw_text,
            "source_tz": "UTC",
            "local_date": site_dt.date(),
            "date_precision": "timestamp",
        }
    text = str(value).strip()
    try:
        if ISO_DATE_RE.fullmatch(text):
            parsed_date = date.fromisoformat(text)
            return {
                "published_at": datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=timezone.utc),
                "raw_date": text,
                "source_tz": "UTC",
                "local_date": parsed_date,
                "date_precision": "date_only",
            }
        if not ISO_DATETIME_RE.fullmatch(text):
            return None
        normalized = text.replace("Z", "+00:00")
        if re.search(r"[+-]\d{4}$", normalized):
            normalized = normalized[:-2] + ":" + normalized[-2:]
        parsed_dt = datetime.fromisoformat(normalized)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
        parsed_dt = parsed_dt.astimezone(timezone.utc)
        return {
            "published_at": parsed_dt,
            "raw_date": text,
            "source_tz": "UTC",
            "local_date": parsed_dt.astimezone(site_tz).date(),
            "date_precision": "timestamp",
        }
    except ValueError:
        return None


def _local_today(marketplace: str = DEFAULT_MARKETPLACE, now_utc: datetime | None = None) -> date:
    marketplace, config = _marketplace_config(marketplace)
    current = now_utc or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(ZoneInfo(config["site_tz"])).date()


def local_date_start_utc(day: date, marketplace: str = DEFAULT_MARKETPLACE) -> datetime:
    """返回当地日期 day 的评论最早可能出现的 UTC 时刻（翻页停止/覆盖的单调水位）。

    日期型样本可能编码为上海零点（前一天 16:00 UTC），也可能编码为站点零点；
    取二者较早者，避免 UK 站点 local_date 与原始 UTC 时间不单调时提前停止翻页。
    """
    marketplace, config = _marketplace_config(marketplace)
    site_tz = ZoneInfo(config["site_tz"])
    site_midnight = datetime(day.year, day.month, day.day, tzinfo=site_tz)
    site_bound = site_midnight.astimezone(timezone.utc)
    shanghai_encoded_day = day - timedelta(days=1)
    shanghai_bound = datetime(
        shanghai_encoded_day.year,
        shanghai_encoded_day.month,
        shanghai_encoded_day.day,
        16,
        0,
        tzinfo=timezone.utc,
    )
    return min(shanghai_bound, site_bound)


def _parse_own_review(
    parent_asin: str, record: dict[str, Any], marketplace: str = DEFAULT_MARKETPLACE
) -> dict[str, Any] | None:
    safe = _safe_own_review(record)
    marketplace, _ = _marketplace_config(marketplace)
    review_date = _date_from_value(safe.get("date"))
    date_info = decode_own_review_date(safe.get("date"), marketplace)
    if review_date is None or date_info is None:
        return None
    star = _integer(safe.get("star"))
    if star is not None and not 1 <= star <= 5:
        star = None
    title = _text(safe.get("title"))
    content = _text(safe.get("content"))
    images = safe.get("images")
    videos = safe.get("videos")
    media = {
        "images": images if images not in (None, "") else [],
        "videos": videos if videos not in (None, "") else [],
    }
    return {
        "parent_asin": parent_asin,
        "review_fingerprint": _review_fingerprint(
            parent_asin, review_date, star, title, content
        ),
        "review_content_key": _review_content_key(
            marketplace, parent_asin, review_date, title, content
        ),
        "review_date": review_date,
        "published_at": date_info["published_at"],
        "raw_date": date_info["raw_date"],
        "source_tz": date_info["source_tz"],
        "local_date": date_info["local_date"],
        "date_precision": date_info["date_precision"],
        "star": star,
        "title": title,
        "content": content,
        "variant_labels": _variant_labels(safe),
        "verified": bool(safe.get("verified")),
        "vine": bool(safe.get("vine")),
        "likes": _integer(safe.get("likes")),
        "media": media,
        "payload": safe,
    }


def _cutoff_date(
    days: int | None,
    since: str | None,
    *,
    today: date | None = None,
    marketplace: str = DEFAULT_MARKETPLACE,
) -> date:
    if since:
        return date.fromisoformat(since)
    effective_days = DEFAULT_DAYS if days is None else days
    base = today or _local_today(marketplace)
    return base - timedelta(days=effective_days)


def _should_stop_paging(
    items: list[dict[str, Any]],
    cutoff: date,
    data: Any,
    marketplace: str = DEFAULT_MARKETPLACE,
) -> bool:
    """接口按日期倒序分页；某页最旧原始 UTC 时刻早于截止日最早可能时刻才停止。

    与每日窗口同一单调水位：截止日 cutoff 的评论最早可能来自 UTC（前一日 16:00
    上海编码）或站点当地零点，二者取较早者。不能直接比较 local_date——UK 站点
    的 local_date 与原始时间戳不单调，会提前停止漏掉窗口起点当天评论。
    """
    if not items:
        return True
    published: list[datetime] = []
    for item in items:
        decoded = decode_own_review_date(item.get("date"), marketplace)
        if decoded is not None:
            published.append(decoded["published_at"])
    if published and min(published) < local_date_start_utc(cutoff, marketplace):
        return True
    if isinstance(data, dict):
        if data.get("hasNextPage") is False:
            return True
        page = _integer(data.get("page"))
        pages = _integer(data.get("pages"))
        if page is not None and pages is not None and page >= pages:
            return True
    return False


def _month_used(connection: Any) -> int:
    return int(
        connection.execute(
            """
            SELECT count(*)
            FROM meta.sellersprite_call_log
            WHERE called_at >= date_trunc('month', timezone('Asia/Shanghai', now()))
                  AT TIME ZONE 'Asia/Shanghai'
              AND called_at < (date_trunc('month', timezone('Asia/Shanghai', now()))
                  + interval '1 month') AT TIME ZONE 'Asia/Shanghai'
            """
        ).fetchone()[0]
    )


def _parent_candidate_count(
    connection: Any, *, marketplace: str = DEFAULT_MARKETPLACE
) -> int:
    marketplace, config = _marketplace_config(marketplace)
    row = connection.execute(
        """
        WITH parent_sales AS (
            SELECT p.parent_asin
            FROM ads.sales_daily AS s
            JOIN ads.product_listing_overview AS p
              ON p.store_name = s.store_name AND p.msku = s.msku
            WHERE s.country_name = %s
              AND s.sales_date >= current_date - %s
              AND p.parent_asin IS NOT NULL
              AND btrim(p.parent_asin) <> ''
            GROUP BY p.parent_asin
            HAVING sum(s.units_sold) > 0
        )
        SELECT count(*) FROM parent_sales
        """,
        (config["country_name"], PARENT_SALES_DAYS),
    ).fetchone()
    return int(row[0] or 0)


def _parent_candidates(
    connection: Any, *, limit: int, marketplace: str = DEFAULT_MARKETPLACE
) -> list[ParentCandidate]:
    if limit <= 0:
        return []
    marketplace, config = _marketplace_config(marketplace)
    rows = connection.execute(
        """
        WITH parent_sales AS (
            SELECT
                p.parent_asin,
                sum(s.units_sold)::bigint AS units_30d,
                max(coalesce(p.review_count, 0))::bigint AS review_count
            FROM ads.sales_daily AS s
            JOIN ads.product_listing_overview AS p
              ON p.store_name = s.store_name AND p.msku = s.msku
            WHERE s.country_name = %s
              AND s.sales_date >= current_date - %s
              AND p.parent_asin IS NOT NULL
              AND btrim(p.parent_asin) <> ''
            GROUP BY p.parent_asin
            HAVING sum(s.units_sold) > 0
        )
        SELECT parent_asin, units_30d, review_count
        FROM parent_sales
        ORDER BY units_30d DESC, review_count DESC, parent_asin
        LIMIT %s
        """,
        (config["country_name"], PARENT_SALES_DAYS, limit),
    ).fetchall()
    return [
        ParentCandidate(str(row[0]), int(row[1]), int(row[2] or 0))
        for row in rows
    ]


def build_run_plan(
    *,
    used_this_month: int,
    candidate_count: int,
    requested_parents: int | None = None,
    monthly_budget: int = DEFAULT_BUDGET,
    protected_reserve: int = DEFAULT_RESERVE,
    max_requests: int = DEFAULT_OWN_MAX_REQUESTS,
    max_pages_per_parent: int = DEFAULT_MAX_PAGES_PER_PARENT,
    days: int | None = None,
    since: str | None = None,
    today: date | None = None,
    marketplace: str = DEFAULT_MARKETPLACE,
) -> dict[str, Any]:
    marketplace, _ = _marketplace_config(marketplace)
    cutoff = _cutoff_date(days, since, today=today, marketplace=marketplace)
    requested = (
        DEFAULT_MAX_PARENTS_CAP if requested_parents is None else requested_parents
    )
    available_auto_budget = max(
        0, monthly_budget - protected_reserve - used_this_month
    )
    available = min(available_auto_budget, max(0, max_requests))
    affordable_parents = available // max_pages_per_parent
    selected_parents = min(requested, affordable_parents, max(0, candidate_count))
    return {
        "marketplace": marketplace,
        "used_this_month": used_this_month,
        "monthly_budget": monthly_budget,
        "protected_reserve": protected_reserve,
        "available_auto_budget": available_auto_budget,
        "max_requests": max_requests,
        "requested_parents": requested,
        "candidate_parents": candidate_count,
        "affordable_parents": affordable_parents,
        "selected_parents": selected_parents,
        "max_pages_per_parent": max_pages_per_parent,
        "page_size": PAGE_SIZE,
        "days": None if since else (DEFAULT_DAYS if days is None else days),
        "cutoff_date": cutoff.isoformat(),
        "estimated_calls_max": selected_parents * max_pages_per_parent,
        "budget_limited": selected_parents
        < min(requested, max(0, candidate_count)),
    }


def _upsert_own_reviews(
    connection: Any,
    *,
    parent_asin: str,
    items: list[dict[str, Any]],
    cutoff: date,
    report_month: date,
    run_id: int,
    marketplace: str = DEFAULT_MARKETPLACE,
    skip_before: date | None = None,
    backfill_new: bool = True,
    late_before: date | None = None,
) -> tuple[int, int]:
    marketplace, _ = _marketplace_config(marketplace)
    inserted = 0
    skipped = 0
    for record in items:
        parsed = _parse_own_review(parent_asin, record, marketplace=marketplace)
        if parsed is None or parsed["local_date"] < cutoff:
            skipped += 1
            continue
        if skip_before is not None and parsed["local_date"] < skip_before:
            skipped += 1
            continue
        if backfill_new:
            is_backfill = True
        elif late_before is not None:
            is_backfill = parsed["local_date"] < late_before
        else:
            is_backfill = False
        connection.execute(
            """
            INSERT INTO stg.sellersprite_own_parent_review (
                marketplace, parent_asin, review_fingerprint, review_date,
                star, title, content, variant_labels, verified, vine, likes,
                media, report_month, sync_run_id,
                published_at, raw_date, source_tz, local_date, date_precision,
                review_content_key, is_backfill, payload
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                %s,%s,%s,%s,%s,%s,%s,%s
            )
            ON CONFLICT (marketplace, parent_asin, review_fingerprint) DO UPDATE SET
                review_date=EXCLUDED.review_date,
                star=EXCLUDED.star,
                title=EXCLUDED.title,
                content=EXCLUDED.content,
                variant_labels=EXCLUDED.variant_labels,
                verified=EXCLUDED.verified,
                vine=EXCLUDED.vine,
                likes=EXCLUDED.likes,
                media=EXCLUDED.media,
                report_month=EXCLUDED.report_month,
                last_seen_at=now(),
                sync_run_id=EXCLUDED.sync_run_id,
                published_at=EXCLUDED.published_at,
                raw_date=EXCLUDED.raw_date,
                source_tz=EXCLUDED.source_tz,
                local_date=EXCLUDED.local_date,
                date_precision=EXCLUDED.date_precision,
                review_content_key=EXCLUDED.review_content_key,
                payload=EXCLUDED.payload
            """,
            (
                marketplace,
                parent_asin,
                parsed["review_fingerprint"],
                parsed["review_date"],
                parsed["star"],
                parsed["title"],
                parsed["content"],
                Jsonb(parsed["variant_labels"]),
                parsed["verified"],
                parsed["vine"],
                parsed["likes"],
                Jsonb(parsed["media"]),
                report_month,
                run_id,
                parsed["published_at"],
                parsed["raw_date"],
                parsed["source_tz"],
                parsed["local_date"],
                parsed["date_precision"],
                parsed["review_content_key"],
                is_backfill,
                Jsonb(parsed["payload"]),
            ),
        )
        inserted += 1
    connection.commit()
    return inserted, skipped


def sync_parent_reviews(
    connection: Any,
    client: Any,
    *,
    run_id: int,
    report_month: date,
    parents: list[ParentCandidate],
    cutoff: date,
    max_pages_per_parent: int,
    stats: RunStats,
    details: dict[str, Any],
    marketplace: str = DEFAULT_MARKETPLACE,
) -> None:
    marketplace, _ = _marketplace_config(marketplace)
    parent_details: list[dict[str, Any]] = details.setdefault("parents", [])
    total = len(parents)
    for index, parent in enumerate(parents, 1):
        pages_fetched = 0
        inserted_for_parent = 0
        skipped_for_parent = 0
        parent_errors = 0
        truncated = False
        for page in range(1, max_pages_per_parent + 1):
            try:
                data = client.call(
                    connection,
                    run_id=run_id,
                    report_month=report_month,
                    tool_name="review",
                    arguments={
                        "marketplace": marketplace,
                        "asin": parent.parent_asin,
                        "starList": [1, 2, 3, 4, 5],
                        "page": page,
                        "size": PAGE_SIZE,
                    },
                )
                stats.request_count += 1
                items = _items(data)
                stats.rows_read += len(items)
                inserted, skipped = _upsert_own_reviews(
                    connection,
                    parent_asin=parent.parent_asin,
                    items=items,
                    cutoff=cutoff,
                    report_month=report_month,
                    run_id=run_id,
                    marketplace=marketplace,
                    backfill_new=True,
                )
                stats.rows_inserted += inserted
                stats.rows_skipped += skipped
                inserted_for_parent += inserted
                skipped_for_parent += skipped
                pages_fetched += 1
                if _should_stop_paging(items, cutoff, data, marketplace=marketplace):
                    break
            except BudgetExhausted:
                raise
            except Exception as error:
                stats.request_count += 1
                stats.errors += 1
                parent_errors += 1
                print(
                    f"父ASIN评论失败 {index}/{total} parent={parent.parent_asin} "
                    f"page={page}: {error}",
                    flush=True,
                )
                break
        else:
            # 翻满 max_pages_per_parent 仍未命中截止日/末页：可能漏抓，必须留痕提示。
            truncated = True
            details.setdefault("truncated_parents", []).append(parent.parent_asin)
            print(
                f"警告：父ASIN评论达到页数上限 {max_pages_per_parent}，可能漏抓 "
                f"parent={parent.parent_asin}；可提高 --max-pages-per-parent",
                flush=True,
            )
        parent_details.append(
            {
                "parent_asin": parent.parent_asin,
                "units_30d": parent.units_30d,
                "pages": pages_fetched,
                "rows_inserted": inserted_for_parent,
                "rows_skipped": skipped_for_parent,
                "errors": parent_errors,
                "truncated": truncated,
            }
        )
        print(
            f"父ASIN评论进度 {index}/{total} parent={parent.parent_asin} "
            f"pages={pages_fetched} rows={inserted_for_parent} "
            f"errors={stats.errors} truncated={truncated}",
            flush=True,
        )


def run_sync(args: argparse.Namespace) -> dict[str, Any]:
    report_month = _month_start(getattr(args, "month", None))
    marketplace = (getattr(args, "marketplace", None) or DEFAULT_MARKETPLACE).upper()
    marketplace, _ = _marketplace_config(marketplace)
    with database_connection(profile="sync") as connection:
        plan = build_run_plan(
            used_this_month=_month_used(connection),
            candidate_count=_parent_candidate_count(
                connection, marketplace=marketplace
            ),
            requested_parents=args.max_parents,
            monthly_budget=args.monthly_budget,
            protected_reserve=args.protected_reserve,
            max_requests=args.max_requests,
            max_pages_per_parent=args.max_pages_per_parent,
            days=args.days,
            since=args.since,
            marketplace=marketplace,
        )
        print("卖家精灵自家父ASIN评论计划: " + ", ".join(f"{k}={v}" for k, v in plan.items()))
        if args.dry_run:
            preview = _parent_candidates(
                connection, limit=plan["selected_parents"], marketplace=marketplace
            )
            return {
                "status": "dry_run",
                **plan,
                "preview_parents": ",".join(p.parent_asin for p in preview) or None,
            }

        context = _source_context(connection)
        run_id = _start_run(
            connection,
            context,
            JOB_CODE,
            report_month.strftime("%Y%m"),
            {
                "plan": plan,
                "scope": "own_parent_reviews_only",
                "parent_asin_only": True,
                "marketplace": marketplace,
            },
        )
        stats = RunStats()
        client = SellerSpriteClient(
            secret_key=os.getenv("SELLERSPRITE_MCP_SECRET_KEY", ""),
            endpoint=os.getenv("SELLERSPRITE_MCP_ENDPOINT", ENDPOINT),
            monthly_budget=args.monthly_budget,
            protected_reserve=args.protected_reserve,
            max_requests=args.max_requests,
            interval_seconds=args.interval_seconds,
        )
        details: dict[str, Any] = {"plan": plan, "parents": []}
        budget_exhausted = False
        try:
            if plan["selected_parents"] > 0:
                parents = _parent_candidates(
                    connection, limit=plan["selected_parents"], marketplace=marketplace
                )
                try:
                    sync_parent_reviews(
                        connection,
                        client,
                        run_id=run_id,
                        report_month=report_month,
                        parents=parents,
                        cutoff=date.fromisoformat(plan["cutoff_date"]),
                        max_pages_per_parent=plan["max_pages_per_parent"],
                        stats=stats,
                        details=details,
                        marketplace=marketplace,
                    )
                except BudgetExhausted as error:
                    budget_exhausted = True
                    details["budget_exhausted"] = str(error)
                    print(f"额度不足，停止后续父ASIN: {error}", flush=True)
            elif plan["candidate_parents"] > 0 and plan["affordable_parents"] == 0:
                budget_exhausted = True
                details["budget_exhausted"] = (
                    f"本月已登记 {plan['used_this_month']} 次，"
                    f"剩余自动额度 {plan['available_auto_budget']} 次不足以抓取任一父ASIN"
                )
            status = "partial" if (stats.errors or budget_exhausted) else "success"
            _finish_run(connection, run_id, status, stats, details)
            result = {
                "status": status,
                "sync_run_id": run_id,
                "requests": stats.request_count,
                "rows_read": stats.rows_read,
                "rows_inserted": stats.rows_inserted,
                "rows_skipped": stats.rows_skipped,
                "errors": stats.errors,
                "budget_exhausted": budget_exhausted,
                **details,
            }
            if stats.errors or budget_exhausted:
                reason = "额度不足" if budget_exhausted else "部分成功"
                raise SellerSpriteError(
                    f"任务{reason}，status={status}；sync_run_id={run_id}"
                )
            return result
        except BaseException as error:
            connection.rollback()
            row = connection.execute(
                "SELECT status FROM meta.sync_run WHERE sync_run_id=%s", (run_id,)
            ).fetchone()
            if row and row[0] == "running":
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
        choices=tuple(MARKETPLACES),
        default=DEFAULT_MARKETPLACE,
        help="Amazon 站点代码（US/UK），默认 US；候选按站点筛选",
    )
    parser.add_argument(
        "--max-parents",
        "--parents",
        dest="max_parents",
        type=int,
        default=None,
        help="最多抓取的父ASIN数；默认按剩余额度动态取，上限 40",
    )
    parser.add_argument("--days", type=int, default=None, help="回看天数，默认 90")
    parser.add_argument("--since", help="回看起始日 YYYY-MM-DD；与 --days 二选一")
    parser.add_argument(
        "--max-pages-per-parent",
        type=int,
        default=DEFAULT_MAX_PAGES_PER_PARENT,
        help="单个父ASIN最多翻页数，默认 10",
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
        "--max-requests",
        type=int,
        default=int(
            os.getenv(
                "SELLERSPRITE_OWN_REVIEWS_MAX_REQUESTS_PER_RUN",
                str(DEFAULT_OWN_MAX_REQUESTS),
            )
        ),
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
        description="卖家精灵补充自家父ASIN近期评论（只到父ASIN维度）"
    )
    return add_arguments(parser)


def validate_args(args: argparse.Namespace) -> None:
    marketplace = getattr(args, "marketplace", DEFAULT_MARKETPLACE)
    if marketplace not in MARKETPLACES:
        raise SystemExit("--marketplace 仅支持 US/UK")
    if args.max_parents is not None and args.max_parents < 1:
        raise SystemExit("--max-parents 必须大于 0")
    if args.days is not None and args.days < 1:
        raise SystemExit("--days 必须大于 0")
    if args.days is not None and args.since:
        raise SystemExit("--days 与 --since 只能指定一个")
    if args.since:
        try:
            date.fromisoformat(args.since)
        except ValueError as error:
            raise SystemExit("--since 必须是 YYYY-MM-DD") from error
    if not 1 <= args.max_pages_per_parent <= MAX_PAGES_PER_PARENT_LIMIT:
        raise SystemExit(
            f"--max-pages-per-parent 必须在 1~{MAX_PAGES_PER_PARENT_LIMIT} 之间"
        )
    if args.monthly_budget < 1 or args.protected_reserve < 0:
        raise SystemExit("额度参数无效")
    if args.protected_reserve >= args.monthly_budget:
        raise SystemExit("--protected-reserve 必须小于 --monthly-budget")
    if args.max_requests < 1:
        raise SystemExit("--max-requests 必须大于 0")
    if args.interval_seconds < 1.5:
        raise SystemExit("40次/分钟限制下 --interval-seconds 不得小于 1.5")


def main() -> None:
    args = build_parser().parse_args()
    validate_args(args)
    result = run_sync(args)
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
