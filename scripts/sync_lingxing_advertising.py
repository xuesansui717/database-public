#!/usr/bin/env python3
"""同步领星 Amazon 广告账号、活动和日报。

日常回看 14 个完整自然日，周日对账 30 天；历史回溯可按日期窗口分批执行。
活动日报与商品广告日报是不同粒度，不在同一汇总中相加。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import orjson
from psycopg.types.json import Jsonb

from check_connection import database_connection
from lingxing_limits import RequestBudget, interval_for
from lingxing_sdk import ApiResponse, LingxingClient
from sync_lingxing_catalog import (
    SHANGHAI,
    SourceContext,
    SyncStats,
    _finish_run,
    _integer,
    _source_context,
    _start_run,
    _text,
)
from sync_lingxing_returns import _execute_bulk_values, _persist_raw_page


ACCOUNT_ENDPOINT = "/basicOpen/baseData/account/list"
JOB_CODE = "lingxing_advertising_daily"
PAGE_SIZE = 1000
ACCOUNT_PAGE_SIZE = 200
DAILY_LOOKBACK_DAYS = 14
RECONCILE_DAYS = 30

CAMPAIGN_ENDPOINTS = {
    "SP": "/pb/openapi/newad/spCampaigns",
    "SB": "/pb/openapi/newad/hsaCampaigns",
    "SD": "/pb/openapi/newad/sdCampaigns",
}
CAMPAIGN_REPORT_ENDPOINTS = {
    "SP": "/pb/openapi/newad/spCampaignReports",
    "SB": "/pb/openapi/newad/hsaCampaignReports",
    "SD": "/pb/openapi/newad/sdCampaignReports",
}
PRODUCT_REPORT_ENDPOINTS = {
    "SP": "/pb/openapi/newad/spProductAdReports",
    "SD": "/pb/openapi/newad/sdProductAdReports",
}
SP_AD_GROUP_ENDPOINT = "/pb/openapi/newad/spAdGroups"

METRIC_COLUMNS = (
    "impressions", "view_impressions", "clicks", "cost",
    "orders", "sales", "units", "same_orders", "same_sales", "same_units",
    "same_orders_7d", "same_sales_7d", "same_units_7d",
    "orders_1d", "orders_7d", "orders_14d", "orders_30d",
    "sales_1d", "sales_7d", "sales_14d", "sales_30d",
    "units_1d", "units_7d", "units_14d", "units_30d",
    "new_to_brand_orders", "new_to_brand_sales", "new_to_brand_units",
)
INTEGER_METRICS = {"impressions", "view_impressions", "clicks"}


# 广告接口里值得重试的业务码：限流（103/429/3001008）与领星侧临时错误（5xx）。
# 2026-11-13 前的实现只在"抛异常"时重试，命中这些**返回 200 但 code 非 0** 的
# 限流码会直接让整个广告步骤失败（再由流水线整步重试一次），一次抖动就浪费
# 一整个班次的广告数据。现在与 RateLimitedLingxingClient 对齐，在同层退避重试。
AD_RETRYABLE_CODES = {103, 429, 500, 502, 503, 504, 3001008}
AD_RETRY_DELAYS = (2.0, 5.0, 10.0, 20.0)


class AdvertisingApi:
    """广告接口按 path 节流（容量 10 → 0.12 秒）+ 限流退避重试 + 请求预算。"""

    def __init__(self, client: LingxingClient, minimum_interval: float | None = None) -> None:
        self.client = client
        self.minimum_interval = minimum_interval
        self._last_call: dict[str, float] = {}
        self._path_locks: dict[str, asyncio.Lock] = {}
        self.budget = RequestBudget(label="sync-advertising")

    @property
    def request_count(self) -> int:
        return self.budget.count

    def interval(self, path: str) -> float:
        return interval_for(path, floor=self.minimum_interval)

    async def post(self, path: str, body: dict[str, Any], *, versioned: bool = True) -> ApiResponse:
        lock = self._path_locks.setdefault(path, asyncio.Lock())
        interval = self.interval(path)
        async with lock:
            attempts = len(AD_RETRY_DELAYS)
            for attempt in range(1, attempts + 1):
                elapsed = time.monotonic() - self._last_call.get(path, 0.0)
                if elapsed < interval:
                    await asyncio.sleep(interval - elapsed)
                self._last_call[path] = time.monotonic()
                try:
                    self.budget.add(1, path=path)
                    response = await self.client.request(
                        "POST", path, body=body,
                        headers={"X-API-VERSION": "2"} if versioned else None,
                    )
                except Exception:
                    if attempt == attempts:
                        raise
                    await asyncio.sleep(min(2 ** attempt, 8))
                    continue
                if response.ok:
                    return response
                if response.code in AD_RETRYABLE_CODES and attempt < attempts:
                    delay = AD_RETRY_DELAYS[attempt - 1]
                    print(
                        f"广告接口限流/临时错误 code={response.code}，"
                        f"{delay:.0f}秒后重试: path={path}, attempt={attempt}/{attempts - 1}",
                        flush=True,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise RuntimeError(
                    f"Lingxing advertising API failed: path={path}, "
                    f"code={response.code}, message={response.message}, "
                    f"request_id={response.request_id}"
                )
        raise RuntimeError(f"advertising API failed after retries: {path}")


def _decimal(value: Any) -> Decimal | None:
    if value in (None, "", "-"):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _date(value: Any) -> date | None:
    if value in (None, "", "-"):
        return None
    text = str(value).strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _timestamp(value: Any) -> datetime | None:
    if value in (None, "", 0, "0"):
        return None
    if isinstance(value, (int, float)) or str(value).isdigit():
        number = int(value)
        if number > 10_000_000_000:
            number /= 1000
        return datetime.fromtimestamp(number, tz=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=SHANGHAI)


def _hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(orjson.dumps(record, option=orjson.OPT_SORT_KEYS)).hexdigest()


def _records(response: ApiResponse) -> tuple[list[dict[str, Any]], int | None]:
    if not isinstance(response.data, list):
        raise TypeError("advertising API response.data must be a list")
    rows = [item for item in response.data if isinstance(item, dict)]
    return rows, response.total


def _prepared(resource: str, identified: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any], None, None, str]]:
    deduplicated: dict[str, dict[str, Any]] = {}
    for source_record_id, record in identified:
        deduplicated[source_record_id] = record
    return [
        (source_record_id, record, None, None, _hash(record))
        for source_record_id, record in deduplicated.items()
    ]


async def _fetch_pages(
    api: AdvertisingApi,
    path: str,
    base_body: dict[str, Any],
    stats: SyncStats,
    *,
    page_size: int = PAGE_SIZE,
    max_pages: int | None = None,
    versioned: bool = True,
) -> list[list[dict[str, Any]]]:
    pages: list[list[dict[str, Any]]] = []
    offset = 0
    next_token: str | None = None
    page_number = 0
    while True:
        used_next_token = bool(next_token)
        request_body = {**base_body, "offset": offset, "length": page_size}
        if next_token:
            request_body["next_token"] = next_token
        response = await api.post(
            path, request_body,
            versioned=versioned,
        )
        stats.request_count += 1
        rows, total = _records(response)
        pages.append(rows)
        stats.rows_read += len(rows)
        page_number += 1
        if max_pages is not None and page_number >= max_pages:
            break
        response_next_token = response.dict().get("next_token") or response.dict().get("nextToken")
        if response_next_token:
            if response_next_token == next_token:
                break
            next_token = str(response_next_token)
            offset = 0
            continue
        if used_next_token:
            break
        next_token = None
        offset += len(rows)
        if not rows or len(rows) < page_size or (total is not None and offset >= total):
            break
    return pages


def _persist_ad_groups(
    connection: Any, context: SourceContext, sid: int,
    rows: list[dict[str, Any]], run_id: int,
) -> int:
    identified = []
    for record in rows:
        campaign_id = _text(record.get("campaign_id"))
        ad_group_id = _text(record.get("ad_group_id") or record.get("adGroupId"))
        if campaign_id and ad_group_id:
            source_id = f"{sid}:SP:{campaign_id}:{ad_group_id}"
            identified.append((source_id, {**record, "sid": sid}))
    prepared = _prepared("ad_group", identified)
    raw_map, inserted = _persist_raw_page(connection, context, "ad_group", prepared, run_id)
    values = []
    for source_id, record, _, _, payload_hash in prepared:
        known = {
            "campaign_id", "ad_group_id", "adGroupId", "profile_id", "name",
            "default_bid", "state", "serving_status", "optimization",
            "creation_date", "last_updated_date", "sid",
        }
        attributes = {key: value for key, value in record.items() if key not in known}
        values.append((
            context.source_account_id, source_id, sid,
            _text(record.get("profile_id")), _text(record.get("campaign_id")),
            _text(record.get("ad_group_id") or record.get("adGroupId")),
            _text(record.get("name")), _decimal(record.get("default_bid")),
            _text(record.get("state")), _text(record.get("serving_status")),
            _text(record.get("optimization")), _timestamp(record.get("creation_date")),
            _timestamp(record.get("last_updated_date")), Jsonb(attributes),
            raw_map[(source_id, payload_hash)], run_id,
        ))
    _execute_bulk_values(connection, """
      INSERT INTO stg.lingxing_ad_group_current (
        source_account_id, source_record_id, sid, profile_id, campaign_id,
        ad_group_id, ad_group_name, default_bid, state, serving_status,
        optimization, source_created_at, source_updated_at, attributes,
        raw_id, sync_run_id
      )
    """, values, """ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
        sid=EXCLUDED.sid, profile_id=EXCLUDED.profile_id,
        campaign_id=EXCLUDED.campaign_id, ad_group_id=EXCLUDED.ad_group_id,
        ad_group_name=EXCLUDED.ad_group_name, default_bid=EXCLUDED.default_bid,
        state=EXCLUDED.state, serving_status=EXCLUDED.serving_status,
        optimization=EXCLUDED.optimization, source_created_at=EXCLUDED.source_created_at,
        source_updated_at=EXCLUDED.source_updated_at, attributes=EXCLUDED.attributes,
        raw_id=EXCLUDED.raw_id, sync_run_id=EXCLUDED.sync_run_id, last_seen_at=now()""")
    return inserted


def _persist_accounts(connection: Any, context: SourceContext, rows: list[dict[str, Any]], run_id: int) -> int:
    identified = [(str(row.get("profile_id") or ""), row) for row in rows if row.get("profile_id")]
    prepared = _prepared("ad_account", identified)
    raw_map, inserted = _persist_raw_page(connection, context, "ad_account", prepared, run_id)
    values = []
    for source_id, record, _, _, payload_hash in prepared:
        values.append((
            context.source_account_id, source_id, _integer(record.get("sid")),
            _text(record.get("type")) or "seller", _text(record.get("name")),
            _text(record.get("country_code")), (_text(record.get("currency_code")) or "").upper() or None,
            _integer(record.get("status")), raw_map[(source_id, payload_hash)], run_id,
        ))
    _execute_bulk_values(connection, """
        INSERT INTO stg.lingxing_ad_account_current (
          source_account_id, profile_id, sid, account_type, account_name,
          country_code, currency_code, status, raw_id, sync_run_id
        )
    """, values, """ON CONFLICT (source_account_id, profile_id) DO UPDATE SET
          sid=EXCLUDED.sid, account_type=EXCLUDED.account_type,
          account_name=EXCLUDED.account_name, country_code=EXCLUDED.country_code,
          currency_code=EXCLUDED.currency_code, status=EXCLUDED.status,
          raw_id=EXCLUDED.raw_id, sync_run_id=EXCLUDED.sync_run_id, last_seen_at=now()""")
    return inserted


def _persist_campaigns(
    connection: Any, context: SourceContext, sid: int, ad_type: str,
    rows: list[dict[str, Any]], run_id: int,
) -> int:
    identified = []
    for record in rows:
        campaign_id = _text(record.get("campaign_id"))
        if campaign_id:
            identified.append((f"{sid}:{ad_type}:{campaign_id}", {**record, "sid": sid, "ad_type": ad_type}))
    prepared = _prepared("ad_campaign", identified)
    raw_map, inserted = _persist_raw_page(connection, context, "ad_campaign", prepared, run_id)
    values = []
    for source_id, record, _, _, payload_hash in prepared:
        budget = record.get("daily_budget") if ad_type == "SP" else record.get("budget")
        known = {
            "campaign_id", "profile_id", "name", "state", "serving_status",
            "targeting_type", "tactic", "daily_budget", "budget", "budget_type",
            "portfolio_id", "start_date", "end_date", "creation_date",
            "last_updated_date", "sid", "ad_type",
        }
        attributes = {key: value for key, value in record.items() if key not in known}
        values.append((
            context.source_account_id, source_id, sid,
            _text(record.get("profile_id")), ad_type, _text(record.get("campaign_id")),
            _text(record.get("name")), _text(record.get("state")),
            _text(record.get("serving_status")), _text(record.get("targeting_type")),
            _text(record.get("tactic")), _decimal(budget), _text(record.get("budget_type")),
            _text(record.get("portfolio_id")), _date(record.get("start_date")),
            _date(record.get("end_date")), _timestamp(record.get("creation_date")),
            _timestamp(record.get("last_updated_date")), Jsonb(attributes),
            raw_map[(source_id, payload_hash)], run_id,
        ))
    _execute_bulk_values(connection, """
      INSERT INTO stg.lingxing_ad_campaign_current (
        source_account_id, source_record_id, sid, profile_id, ad_type,
        campaign_id, campaign_name, state, serving_status, targeting_type,
        tactic, budget, budget_type, portfolio_id, start_date, end_date,
        source_created_at, source_updated_at, attributes, raw_id, sync_run_id
      )
    """, values, """ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
        profile_id=EXCLUDED.profile_id, campaign_name=EXCLUDED.campaign_name,
        state=EXCLUDED.state, serving_status=EXCLUDED.serving_status,
        targeting_type=EXCLUDED.targeting_type, tactic=EXCLUDED.tactic,
        budget=EXCLUDED.budget, budget_type=EXCLUDED.budget_type,
        portfolio_id=EXCLUDED.portfolio_id, start_date=EXCLUDED.start_date,
        end_date=EXCLUDED.end_date, source_created_at=EXCLUDED.source_created_at,
        source_updated_at=EXCLUDED.source_updated_at, attributes=EXCLUDED.attributes,
        raw_id=EXCLUDED.raw_id, sync_run_id=EXCLUDED.sync_run_id, last_seen_at=now()""")
    return inserted


def _metric_values(record: dict[str, Any]) -> list[Any]:
    aliases = {
        "new_to_brand_orders": "attributed_orders_new_to_brand_14d",
        "new_to_brand_sales": "attributed_sales_new_to_brand_14d",
        "new_to_brand_units": "attributed_units_ordered_new_to_brand_14d",
    }
    def value(column: str) -> Any:
        direct = record.get(column)
        if direct not in (None, ""):
            return direct
        return record.get(aliases.get(column, ""))
    return [
        _integer(value(column)) if column in INTEGER_METRICS else _decimal(value(column))
        for column in METRIC_COLUMNS
    ]


def _persist_campaign_report(
    connection: Any, context: SourceContext, sid: int, ad_type: str,
    report_date: date, rows: list[dict[str, Any]], run_id: int,
) -> int:
    identified = []
    for record in rows:
        campaign_id = _text(record.get("campaign_id"))
        if campaign_id:
            source_id = f"{sid}:{report_date}:{ad_type}:{campaign_id}"
            identified.append((source_id, {**record, "sid": sid, "ad_type": ad_type}))
    prepared = _prepared("ad_campaign_daily", identified)
    raw_map, inserted = _persist_raw_page(connection, context, "ad_campaign_daily", prepared, run_id)
    values = []
    for source_id, record, _, _, payload_hash in prepared:
        values.append((
            context.source_account_id, sid, report_date, ad_type,
            _text(record.get("profile_id")), _text(record.get("campaign_id")),
            *_metric_values(record), _text(record.get("targeting_type")),
            _text(record.get("tactic")), raw_map[(source_id, payload_hash)], run_id,
        ))
    columns = ", ".join(METRIC_COLUMNS)
    updates = ", ".join(f"{name}=EXCLUDED.{name}" for name in METRIC_COLUMNS)
    _execute_bulk_values(connection, f"""
      INSERT INTO stg.lingxing_ad_campaign_daily (
        source_account_id, sid, report_date, ad_type, profile_id, campaign_id,
        {columns}, targeting_type, tactic, raw_id, sync_run_id
      )
    """, values, f"""ON CONFLICT (source_account_id, sid, report_date, ad_type, campaign_id) DO UPDATE SET
        profile_id=EXCLUDED.profile_id, {updates}, targeting_type=EXCLUDED.targeting_type,
        tactic=EXCLUDED.tactic, raw_id=EXCLUDED.raw_id,
        sync_run_id=EXCLUDED.sync_run_id, last_seen_at=now()""")
    return inserted


def _product_source_id(sid: int, report_date: date, ad_type: str, record: dict[str, Any]) -> str:
    identity = (
        sid, report_date.isoformat(), ad_type, _text(record.get("campaign_id")),
        _text(record.get("ad_group_id")), _text(record.get("ad_id")),
        _text(record.get("sku")), _text(record.get("asin")),
    )
    digest = hashlib.sha256(orjson.dumps(identity)).hexdigest()[:40]
    return f"{sid}:{report_date}:{ad_type}:{digest}"


def _persist_product_report(
    connection: Any, context: SourceContext, sid: int, ad_type: str,
    report_date: date, rows: list[dict[str, Any]], run_id: int,
) -> int:
    identified = [
        (_product_source_id(sid, report_date, ad_type, row), {**row, "sid": sid, "ad_type": ad_type})
        for row in rows
    ]
    prepared = _prepared("ad_product_daily", identified)
    raw_map, inserted = _persist_raw_page(connection, context, "ad_product_daily", prepared, run_id)
    values = []
    for source_id, record, _, _, payload_hash in prepared:
        values.append((
            context.source_account_id, source_id, sid, report_date, ad_type,
            _text(record.get("profile_id")), _text(record.get("campaign_id")) or "",
            _text(record.get("ad_group_id")), _text(record.get("ad_id")),
            _text(record.get("sku")) or "", _text(record.get("asin")) or "",
            *_metric_values(record), _text(record.get("tactic")),
            raw_map[(source_id, payload_hash)], run_id,
        ))
    columns = ", ".join(METRIC_COLUMNS)
    updates = ", ".join(f"{name}=EXCLUDED.{name}" for name in METRIC_COLUMNS)
    _execute_bulk_values(connection, f"""
      INSERT INTO stg.lingxing_ad_product_daily (
        source_account_id, source_record_id, sid, report_date, ad_type,
        profile_id, campaign_id, ad_group_id, ad_id, msku, asin,
        {columns}, tactic, raw_id, sync_run_id
      )
    """, values, f"""ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
        profile_id=EXCLUDED.profile_id, campaign_id=EXCLUDED.campaign_id,
        ad_group_id=EXCLUDED.ad_group_id, ad_id=EXCLUDED.ad_id,
        msku=EXCLUDED.msku, asin=EXCLUDED.asin, {updates}, tactic=EXCLUDED.tactic,
        raw_id=EXCLUDED.raw_id, sync_run_id=EXCLUDED.sync_run_id, last_seen_at=now()""")
    return inserted


def _refresh_facts(
    connection: Any, context: SourceContext, start_date: date, end_date: date,
) -> dict[str, int]:
    metric_columns = ", ".join(METRIC_COLUMNS)
    metric_select = ", ".join(f"x.{name}" for name in METRIC_COLUMNS)
    metric_updates = ", ".join(f"{name}=EXCLUDED.{name}" for name in METRIC_COLUMNS)
    connection.execute(f"""
      INSERT INTO dwd.fact_ad_campaign_daily (
        source_account_id, store_id, report_date, sid, profile_id, ad_type,
        campaign_id, currency_code, {metric_columns}, raw_id, sync_run_id
      )
      SELECT x.source_account_id, sx.entity_id, x.report_date, x.sid,
             x.profile_id, x.ad_type, x.campaign_id, a.currency_code,
             {metric_select}, x.raw_id, x.sync_run_id
      FROM stg.lingxing_ad_campaign_daily x
      LEFT JOIN mdm.entity_xref sx ON sx.source_account_id=x.source_account_id
       AND sx.source_entity_type='store' AND sx.source_record_id=x.sid::text AND sx.is_current
      LEFT JOIN LATERAL (
        SELECT currency_code FROM stg.lingxing_ad_account_current a0
        WHERE a0.source_account_id=x.source_account_id AND a0.sid=x.sid
          AND a0.account_type='seller'
        ORDER BY (a0.status=1) DESC, a0.profile_id LIMIT 1
      ) a ON true
      WHERE x.source_account_id=%s AND x.report_date >= %s AND x.report_date < %s
      ON CONFLICT (source_account_id, sid, report_date, ad_type, campaign_id) DO UPDATE SET
        store_id=EXCLUDED.store_id, profile_id=EXCLUDED.profile_id,
        currency_code=EXCLUDED.currency_code, {metric_updates},
        raw_id=EXCLUDED.raw_id, sync_run_id=EXCLUDED.sync_run_id, data_updated_at=now()
    """, (context.source_account_id, start_date, end_date))

    connection.execute(f"""
      INSERT INTO dwd.fact_ad_product_daily (
        source_account_id, store_id, channel_listing_id, product_sku_id,
        source_record_id, report_date, sid, profile_id, ad_type, campaign_id,
        ad_group_id, ad_id, msku, asin, currency_code,
        {metric_columns}, raw_id, sync_run_id
      )
      SELECT x.source_account_id, sx.entity_id, cl.channel_listing_id,
             cl.product_sku_id, x.source_record_id, x.report_date, x.sid,
             x.profile_id, x.ad_type, x.campaign_id, x.ad_group_id, x.ad_id,
             x.msku, x.asin, a.currency_code, {metric_select}, x.raw_id, x.sync_run_id
      FROM stg.lingxing_ad_product_daily x
      LEFT JOIN mdm.entity_xref sx ON sx.source_account_id=x.source_account_id
       AND sx.source_entity_type='store' AND sx.source_record_id=x.sid::text AND sx.is_current
      LEFT JOIN mdm.channel_listing cl ON cl.store_id=sx.entity_id AND cl.seller_sku=x.msku
      LEFT JOIN LATERAL (
        SELECT currency_code FROM stg.lingxing_ad_account_current a0
        WHERE a0.source_account_id=x.source_account_id AND a0.sid=x.sid
          AND a0.account_type='seller'
        ORDER BY (a0.status=1) DESC, a0.profile_id LIMIT 1
      ) a ON true
      WHERE x.source_account_id=%s AND x.report_date >= %s AND x.report_date < %s
      ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
        store_id=EXCLUDED.store_id, channel_listing_id=EXCLUDED.channel_listing_id,
        product_sku_id=EXCLUDED.product_sku_id, profile_id=EXCLUDED.profile_id,
        campaign_id=EXCLUDED.campaign_id, ad_group_id=EXCLUDED.ad_group_id,
        ad_id=EXCLUDED.ad_id, msku=EXCLUDED.msku, asin=EXCLUDED.asin,
        currency_code=EXCLUDED.currency_code, {metric_updates}, raw_id=EXCLUDED.raw_id,
        sync_run_id=EXCLUDED.sync_run_id, data_updated_at=now()
    """, (context.source_account_id, start_date, end_date))

    connection.execute("""
      DELETE FROM dws.msku_advertising_daily
      WHERE source_account_id=%s AND report_date >= %s AND report_date < %s
    """, (context.source_account_id, start_date, end_date))
    connection.execute("""
      INSERT INTO dws.msku_advertising_daily (
        report_date, source_account_id, store_id, channel_listing_id,
        product_sku_id, ad_type, msku, asin, currency_code,
        impressions, view_impressions, clicks, cost,
        attributed_orders_14d, attributed_sales_14d, attributed_units_14d,
        sync_run_id
      )
      SELECT report_date, source_account_id, store_id,
             max(channel_listing_id), max(product_sku_id), ad_type, msku, asin,
             COALESCE(currency_code,''), COALESCE(sum(impressions),0),
             COALESCE(sum(view_impressions),0), COALESCE(sum(clicks),0),
             COALESCE(sum(cost),0), COALESCE(sum(COALESCE(orders_14d,orders)),0),
             COALESCE(sum(COALESCE(sales_14d,sales)),0),
             COALESCE(sum(COALESCE(units_14d,units)),0), max(sync_run_id)
      FROM dwd.fact_ad_product_daily
      WHERE source_account_id=%s AND report_date >= %s AND report_date < %s
        AND store_id IS NOT NULL AND msku<>''
      GROUP BY report_date, source_account_id, store_id, ad_type, msku, asin,
               COALESCE(currency_code,'')
    """, (context.source_account_id, start_date, end_date))
    return {
        "campaign_fact_rows": int(connection.execute(
            "SELECT count(*) FROM dwd.fact_ad_campaign_daily WHERE source_account_id=%s AND report_date >= %s AND report_date < %s",
            (context.source_account_id, start_date, end_date),
        ).fetchone()[0]),
        "product_fact_rows": int(connection.execute(
            "SELECT count(*) FROM dwd.fact_ad_product_daily WHERE source_account_id=%s AND report_date >= %s AND report_date < %s",
            (context.source_account_id, start_date, end_date),
        ).fetchone()[0]),
        "msku_daily_rows": int(connection.execute(
            "SELECT count(*) FROM dws.msku_advertising_daily WHERE source_account_id=%s AND report_date >= %s AND report_date < %s",
            (context.source_account_id, start_date, end_date),
        ).fetchone()[0]),
    }


def _save_progress(connection: Any, run_id: int, stats: SyncStats) -> None:
    connection.execute(
        """
        UPDATE meta.sync_run
        SET rows_read=%s, rows_inserted=%s, rows_skipped=%s, request_count=%s
        WHERE sync_run_id=%s
        """,
        (
            stats.rows_read,
            stats.rows_inserted,
            stats.rows_skipped,
            stats.request_count,
            run_id,
        ),
    )


def _record_run_window(
    connection: Any,
    run_id: int,
    start_date: date,
    end_date: date,
) -> None:
    """记录广告同步的左闭右开业务日期窗口。"""
    connection.execute(
        """
        UPDATE meta.sync_run
        SET window_start=(%s::date::timestamp AT TIME ZONE 'Asia/Shanghai'),
            window_end=(%s::date::timestamp AT TIME ZONE 'Asia/Shanghai'),
            details=COALESCE(details, '{}'::jsonb) || %s::jsonb
        WHERE sync_run_id=%s
        """,
        (
            start_date,
            end_date,
            orjson.dumps({
                "window_semantics": "left_closed_right_open",
                "requested_start_date": start_date.isoformat(),
                "requested_end_date": end_date.isoformat(),
            }).decode(),
            run_id,
        ),
    )


async def sync_advertising(
    start_date: date,
    end_date: date,
    *,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
) -> dict[str, int]:
    """同步 [start_date, end_date) 的广告日报。"""
    if end_date <= start_date:
        raise ValueError("end_date must be after start_date")
    client = LingxingClient()
    api = AdvertisingApi(client)
    stats = SyncStats()
    run_id: int | None = None
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            run_id = _start_run(connection, context, JOB_CODE)
            _record_run_window(connection, run_id, start_date, end_date)
            connection.commit()
            try:
                account_pages = await _fetch_pages(
                    api, ACCOUNT_ENDPOINT, {"type": "seller"}, stats,
                    page_size=ACCOUNT_PAGE_SIZE, max_pages=max_pages,
                    versioned=False,
                )
                accounts = [row for page in account_pages for row in page]
                stats.rows_inserted += _persist_accounts(connection, context, accounts, run_id)
                allowed = set(store_ids or ())
                active_accounts = [
                    row for row in accounts
                    if _integer(row.get("status")) == 1
                    and _integer(row.get("sid")) is not None
                    and (not allowed or _integer(row.get("sid")) in allowed)
                ]
                if not active_accounts:
                    raise RuntimeError("no active advertising accounts in selected scope")

                campaign_specs = tuple(
                    (int(account["sid"]), ad_type, path)
                    for account in active_accounts
                    for ad_type, path in CAMPAIGN_ENDPOINTS.items()
                )
                campaign_pages = await asyncio.gather(*(
                    _fetch_pages(
                        api, path, {"sid": sid}, stats,
                        max_pages=max_pages,
                    )
                    for sid, _ad_type, path in campaign_specs
                ))
                for (sid, ad_type, _path), pages in zip(
                    campaign_specs, campaign_pages
                ):
                    for page in pages:
                        if not page:
                            continue
                        stats.rows_inserted += _persist_campaigns(
                            connection, context, sid, ad_type, page, run_id,
                        )
                ad_group_specs = tuple(int(account["sid"]) for account in active_accounts)
                ad_group_pages = await asyncio.gather(*(
                    _fetch_pages(
                        api, SP_AD_GROUP_ENDPOINT, {"sid": sid}, stats,
                        max_pages=max_pages,
                    )
                    for sid in ad_group_specs
                ))
                for sid, pages in zip(ad_group_specs, ad_group_pages):
                    for page in pages:
                        if page:
                            stats.rows_inserted += _persist_ad_groups(
                                connection, context, sid, page, run_id,
                            )
                connection.commit()
                active_sids = {int(account["sid"]) for account in active_accounts}
                campaign_scope = {
                    (int(sid), str(ad_type))
                    for sid, ad_type in connection.execute(
                        """
                        SELECT DISTINCT sid, ad_type
                        FROM stg.lingxing_ad_campaign_current
                        WHERE source_account_id=%s
                        """,
                        (context.source_account_id,),
                    ).fetchall()
                    if int(sid) in active_sids
                }
                if not campaign_scope:
                    raise RuntimeError(
                        "no advertising campaigns in active account scope"
                    )

                _save_progress(connection, run_id, stats)
                connection.commit()
                print(
                    f"广告账号/活动同步完成: accounts={len(active_accounts)}, "
                    f"campaign_scopes={len(campaign_scope)}, "
                    f"rows_read={stats.rows_read}, requests={stats.request_count}",
                    flush=True,
                )

                current = start_date
                while current < end_date:
                    report_specs = tuple(
                        (
                            int(account["sid"]), grain, ad_type, path
                        )
                        for account in active_accounts
                        for grain, endpoints in (
                            ("campaign", CAMPAIGN_REPORT_ENDPOINTS),
                            ("product", PRODUCT_REPORT_ENDPOINTS),
                        )
                        for ad_type, path in endpoints.items()
                        if (int(account["sid"]), ad_type) in campaign_scope
                    )
                    report_pages = await asyncio.gather(*(
                        _fetch_pages(
                            api, path,
                            {
                                "sid": sid,
                                "report_date": current.isoformat(),
                                "show_detail": 1,
                            },
                            stats,
                            max_pages=max_pages,
                        )
                        for sid, _grain, _ad_type, path in report_specs
                    ))
                    for (sid, grain, ad_type, _path), pages in zip(
                        report_specs, report_pages
                    ):
                        for page in pages:
                            if not page:
                                continue
                            if grain == "campaign":
                                stats.rows_inserted += _persist_campaign_report(
                                    connection, context, sid, ad_type,
                                    current, page, run_id,
                                )
                            else:
                                stats.rows_inserted += _persist_product_report(
                                    connection, context, sid, ad_type,
                                    current, page, run_id,
                                )
                    connection.commit()
                    _save_progress(connection, run_id, stats)
                    connection.commit()
                    print(
                        f"广告日报日期完成: date={current}, "
                        f"rows_read={stats.rows_read}, requests={stats.request_count}",
                        flush=True,
                    )
                    current += timedelta(days=1)

                result = _refresh_facts(connection, context, start_date, end_date)
                connection.commit()
                _finish_run(connection, run_id, "success", stats)
                return {
                    "active_accounts": len(active_accounts),
                    "rows_read": stats.rows_read,
                    "raw_versions_inserted": stats.rows_inserted,
                    "request_count": stats.request_count,
                    **result,
                }
            except Exception as error:
                connection.rollback()
                if run_id is not None:
                    _finish_run(connection, run_id, "failed", stats, str(error))
                raise
    finally:
        await client.close()


def default_window(*, reconcile: bool = False) -> tuple[date, date]:
    today = datetime.now(SHANGHAI).date()
    days = RECONCILE_DAYS if reconcile else DAILY_LOOKBACK_DAYS
    return today - timedelta(days=days), today


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date")
    parser.add_argument("--end-date", help="右边界，不含")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--store-id", type=int, action="append")
    parser.add_argument("--max-pages", type=int)
    args = parser.parse_args()
    if bool(args.start_date) != bool(args.end_date):
        parser.error("--start-date and --end-date must be provided together")
    start_date, end_date = (
        (date.fromisoformat(args.start_date), date.fromisoformat(args.end_date))
        if args.start_date else default_window(reconcile=args.reconcile)
    )
    result = asyncio.run(sync_advertising(
        start_date, end_date,
        store_ids=tuple(args.store_id) if args.store_id else None,
        max_pages=args.max_pages,
    ))
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
