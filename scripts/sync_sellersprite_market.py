#!/usr/bin/env python3
"""同步卖家精灵外部类目与竞品情报。

边界非常明确：
* 不采集自家销量、销售额、广告或关键词；这些以领星/Amazon 实绩为准；
* 一次性用自家 Top 父 ASIN 的代表子 ASIN 识别 Amazon 末级 nodeIdPath；
* 月度只采集类目结构、外部竞品榜、直接竞品、重点竞品趋势与低星评论；
* 每次 HTTP 请求先写 meta.sellersprite_call_log，reserved 即占用月额度；
* secret-key 只从环境变量读取，绝不写日志或数据库。

用法：
    python scripts/sync_sellersprite_market.py --mode discover --dry-run
    python scripts/sync_sellersprite_market.py --mode discover --top-parents 200
    python scripts/sync_sellersprite_market.py --mode monthly --dry-run
    python scripts/sync_sellersprite_market.py --mode monthly --month 202610
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from psycopg.types.json import Jsonb

from check_connection import database_connection


# 生产 venv 是 Python 3.10，没有 datetime.UTC（3.11+ 才有）；统一用 timezone.utc。
UTC = timezone.utc


ENDPOINT = "https://mcp.sellersprite.com/mcp"
JOB_CODE = "sellersprite_market_monthly"
DISCOVERY_JOB_CODE = "sellersprite_category_discovery"
DEFAULT_BUDGET = 4000
DEFAULT_RESERVE = 200
DEFAULT_INTERVAL_SECONDS = 1.55  # 40 次/分钟上限，留少量网络抖动余量
DEFAULT_MAX_REQUESTS = 1800
MARKETPLACE = "US"

MARKET_METRICS = (
    "market_research",
    "market_product_demand_trend",
    "market_price_distribution",
    "market_rating_distribution",
    "market_ratings_count_distribution",
    "market_listing_date_distribution",
    "market_product_concentration",
    "market_brand_concentration",
    "market_seller_concentration",
    "market_seller_type_concentration",
    "market_seller_country_distribution",
    "market_ebc_distribution",
)

# 每个节点 7 次：月销量 Top300（3页）+ 4 个各 Top100 的机会榜。
COMPETITOR_RANKINGS = (
    ("top_units", "total_units", True, 3),
    ("units_growth", "total_units_growth", True, 1),
    ("revenue_growth", "total_amount_growth", True, 1),
    ("newest", "available_date", True, 1),
    ("review_growth", "reviews_increasement", True, 1),
)


class SellerSpriteError(RuntimeError):
    pass


class BudgetExhausted(SellerSpriteError):
    pass


@dataclass
class RunStats:
    rows_read: int = 0
    rows_inserted: int = 0
    rows_skipped: int = 0
    request_count: int = 0
    errors: int = 0


@dataclass(frozen=True)
class SourceContext:
    source_system_id: int
    source_account_id: int


@dataclass(frozen=True)
class CategoryCandidate:
    parent_asin: str
    representative_asin: str
    units_90d: int


@dataclass(frozen=True)
class CategoryNode:
    node_id_path: str
    units_90d: int
    parent_count: int


def _text(value: Any) -> str | None:
    if value is None:
        return None
    result = str(value).strip()
    return result or None


def _integer(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _first(record: dict[str, Any], *names: str) -> Any:
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return value
    return None


def _date_from_value(value: Any) -> date | None:
    """统一日期解析：兼容毫秒/秒、负数、``\"<ms>.0\"`` 字符串与 ISO 日期/时间字符串。"""
    if value in (None, "", 0, "0") or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        raw = int(value)
    else:
        text = str(value).strip()
        if re.fullmatch(r"-?\d+(?:\.0+)?", text):
            raw = int(text.split(".", 1)[0])
        else:
            text = text[:10]
            try:
                return date.fromisoformat(text)
            except ValueError:
                return None
    if raw <= 10_000_000_000:
        raw *= 1000
    seconds, millis = divmod(raw, 1000)
    try:
        return (
            datetime.fromtimestamp(seconds, tz=UTC)
            + timedelta(milliseconds=millis)
        ).date()
    except (OverflowError, OSError, ValueError):
        return None


def _month_start(value: str | None) -> date:
    if value:
        try:
            parsed = datetime.strptime(value, "%Y%m")
        except ValueError as error:
            raise argparse.ArgumentTypeError("--month 必须是 YYYYMM") from error
        return parsed.date().replace(day=1)
    first_this_month = date.today().replace(day=1)
    return (first_this_month - timedelta(days=1)).replace(day=1)


def _next_month(value: date) -> date:
    return (value.replace(day=28) + timedelta(days=4)).replace(day=1)


def _items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("items", "list", "records"):
        value = data.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _response_row_count(data: Any) -> int:
    items = _items(data)
    if items:
        return len(items)
    if isinstance(data, dict):
        for key in ("dailyItemList", "monthlyItemList", "trends"):
            value = data.get(key)
            if isinstance(value, list):
                return len(value)
        return 1 if data else 0
    return len(data) if isinstance(data, list) else 0


def _request_fingerprint(tool_name: str, arguments: dict[str, Any]) -> str:
    payload = json.dumps(
        {"tool": tool_name, "arguments": arguments},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _parse_mcp_response(payload: dict[str, Any]) -> tuple[str, Any]:
    if "error" in payload:
        raise SellerSpriteError(f"MCP JSON-RPC error: {payload['error']}")
    result = payload.get("result") or {}
    content = result.get("content") or []
    text = next(
        (item.get("text") for item in content if item.get("type") == "text"),
        None,
    )
    if not text:
        raise SellerSpriteError("MCP response has no text content")
    try:
        body = json.loads(text)
    except json.JSONDecodeError as error:
        raise SellerSpriteError("MCP tool result is not JSON") from error
    code = str(body.get("code") or "")
    if code != "OK":
        message = _text(body.get("message")) or "unknown error"
        raise SellerSpriteError(f"SellerSprite {code or 'ERROR'}: {message}")
    return code, body.get("data")


def _source_context(connection: Any) -> SourceContext:
    row = connection.execute(
        """
        SELECT ss.source_system_id, sa.source_account_id
        FROM meta.source_system AS ss
        JOIN meta.source_account AS sa
          ON sa.source_system_id = ss.source_system_id
        WHERE ss.source_code = 'sellersprite'
          AND sa.account_code = 'primary'
          AND ss.enabled AND sa.enabled
        """
    ).fetchone()
    if not row:
        raise RuntimeError("卖家精灵来源未初始化，请先执行迁移 140")
    return SourceContext(int(row[0]), int(row[1]))


def _start_run(
    connection: Any,
    context: SourceContext,
    job_code: str,
    partition_key: str,
    details: dict[str, Any],
) -> int:
    row = connection.execute(
        """
        INSERT INTO meta.sync_run (
            job_code, status, source_account_id, partition_key, details
        ) VALUES (%s, 'running', %s, %s, %s)
        RETURNING sync_run_id
        """,
        (job_code, context.source_account_id, partition_key, Jsonb(details)),
    ).fetchone()
    connection.commit()
    return int(row[0])


def _finish_run(
    connection: Any,
    run_id: int,
    status: str,
    stats: RunStats,
    details: dict[str, Any],
    error_message: str | None = None,
) -> None:
    connection.execute(
        """
        UPDATE meta.sync_run
        SET status=%s, finished_at=now(), rows_read=%s, rows_inserted=%s,
            rows_skipped=%s, request_count=%s, rows_failed=%s,
            error_message=%s, details=details || %s
        WHERE sync_run_id=%s
        """,
        (
            status,
            stats.rows_read,
            stats.rows_inserted,
            stats.rows_skipped,
            stats.request_count,
            stats.errors,
            error_message[:4000] if error_message else None,
            Jsonb(details),
            run_id,
        ),
    )
    connection.commit()


class SellerSpriteClient:
    def __init__(
        self,
        *,
        secret_key: str,
        endpoint: str = ENDPOINT,
        monthly_budget: int = DEFAULT_BUDGET,
        protected_reserve: int = DEFAULT_RESERVE,
        max_requests: int = DEFAULT_MAX_REQUESTS,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        timeout: int = 90,
    ) -> None:
        if not secret_key:
            raise SystemExit("缺少 SELLERSPRITE_MCP_SECRET_KEY")
        self.url = endpoint + "?" + urllib.parse.urlencode({"secret-key": secret_key})
        self.monthly_budget = monthly_budget
        self.protected_reserve = protected_reserve
        self.max_requests = max_requests
        self.interval_seconds = interval_seconds
        self.timeout = timeout
        self._request_id = 0
        self._last_request_at = 0.0
        self.run_requests = 0

    def _reserve_call(
        self,
        connection: Any,
        *,
        run_id: int,
        report_month: date | None,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> int:
        if self.run_requests >= self.max_requests:
            raise BudgetExhausted(
                f"本班请求上限 {self.max_requests} 已到，保留剩余任务给下次"
            )
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtext('sellersprite_monthly_budget'))"
        )
        used = int(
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
        available_limit = self.monthly_budget - self.protected_reserve
        if used >= available_limit:
            connection.rollback()
            raise BudgetExhausted(
                f"本月已登记 {used} 次，达到自动任务上限 {available_limit}；"
                f"保留 {self.protected_reserve} 次人工机动额度"
            )
        fingerprint = _request_fingerprint(tool_name, arguments)
        row = connection.execute(
            """
            INSERT INTO meta.sellersprite_call_log (
                sync_run_id, report_month, tool_name,
                request_fingerprint, request_summary
            ) VALUES (%s, %s, %s, %s, %s)
            RETURNING call_id
            """,
            (
                run_id,
                report_month,
                tool_name,
                fingerprint,
                Jsonb({"arguments": arguments}),
            ),
        ).fetchone()
        connection.commit()  # HTTP 前提交：进程中断也占用一次预算
        self.run_requests += 1
        return int(row[0])

    def call(
        self,
        connection: Any,
        *,
        run_id: int,
        report_month: date | None,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> Any:
        call_id = self._reserve_call(
            connection,
            run_id=run_id,
            report_month=report_month,
            tool_name=tool_name,
            arguments=arguments,
        )
        delay = self.interval_seconds - (time.monotonic() - self._last_request_at)
        if delay > 0:
            time.sleep(delay)
        self._request_id += 1
        request_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": self._request_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            self.url,
            data=request_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "User-Agent": "company-data-sellersprite/1.0",
            },
            method="POST",
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                self._last_request_at = time.monotonic()
                payload = json.loads(response.read().decode("utf-8"))
            code, data = _parse_mcp_response(payload)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            connection.execute(
                """
                UPDATE meta.sellersprite_call_log
                SET status='success', response_code=%s, rows_returned=%s,
                    elapsed_ms=%s, finished_at=now()
                WHERE call_id=%s
                """,
                (code, _response_row_count(data), elapsed_ms, call_id),
            )
            connection.commit()
            return data
        except Exception as error:
            self._last_request_at = time.monotonic()
            elapsed_ms = int((time.monotonic() - started) * 1000)
            connection.rollback()
            connection.execute(
                """
                UPDATE meta.sellersprite_call_log
                SET status='error', elapsed_ms=%s, error_message=%s,
                    finished_at=now()
                WHERE call_id=%s
                """,
                (elapsed_ms, f"{type(error).__name__}: {error}"[:4000], call_id),
            )
            connection.commit()
            raise


def _discovery_candidates(
    connection: Any,
    *,
    top_parents: int,
    refresh: bool,
) -> list[CategoryCandidate]:
    rows = connection.execute(
        """
        WITH child AS (
            SELECT
                p.parent_asin,
                s.asin,
                sum(s.units_sold)::bigint AS child_units
            FROM ads.sales_daily AS s
            JOIN ads.product_listing_overview AS p
              ON p.store_name = s.store_name AND p.msku = s.msku
            WHERE s.country_name = '美国'
              AND s.sales_date >= current_date - 90
              AND p.parent_asin IS NOT NULL
              AND s.asin IS NOT NULL
            GROUP BY p.parent_asin, s.asin
        ), ranked AS (
            SELECT
                parent_asin,
                asin,
                sum(child_units) OVER (PARTITION BY parent_asin)::bigint AS parent_units,
                row_number() OVER (
                    PARTITION BY parent_asin ORDER BY child_units DESC, asin
                ) AS child_rank
            FROM child
        ), top_parent AS (
            SELECT parent_asin, asin, parent_units
            FROM ranked
            WHERE child_rank = 1
            ORDER BY parent_units DESC, parent_asin
            LIMIT %s
        )
        SELECT t.parent_asin, t.asin, t.parent_units
        FROM top_parent AS t
        LEFT JOIN meta.sellersprite_parent_category_map AS m
          ON m.marketplace = %s AND m.parent_asin = t.parent_asin
        WHERE %s OR m.parent_asin IS NULL
        ORDER BY t.parent_units DESC, t.parent_asin
        """,
        (top_parents, MARKETPLACE, refresh),
    ).fetchall()
    return [CategoryCandidate(str(row[0]), str(row[1]), int(row[2])) for row in rows]


def _upsert_category_mapping(
    connection: Any,
    *,
    candidate: CategoryCandidate,
    data: dict[str, Any],
    run_id: int,
) -> bool:
    node_path = _text(data.get("nodeIdPath"))
    if not node_path:
        return False
    node_id = _text(data.get("nodeId")) or node_path.rsplit(":", 1)[-1]
    label = _text(data.get("nodeLabelPath"))
    label_locale = _text(data.get("nodeLabelPathLocale"))
    connection.execute(
        """
        INSERT INTO meta.sellersprite_category_node (
            marketplace, node_id_path, node_id,
            node_label_path, node_label_path_locale
        ) VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (marketplace, node_id_path) DO UPDATE SET
            node_id=EXCLUDED.node_id,
            node_label_path=COALESCE(EXCLUDED.node_label_path,
                                     meta.sellersprite_category_node.node_label_path),
            node_label_path_locale=COALESCE(EXCLUDED.node_label_path_locale,
                                     meta.sellersprite_category_node.node_label_path_locale),
            last_seen_at=now()
        """,
        (MARKETPLACE, node_path, node_id, label, label_locale),
    )
    connection.execute(
        """
        INSERT INTO meta.sellersprite_parent_category_map (
            marketplace, parent_asin, representative_asin,
            node_id_path, node_id, node_label_path, node_label_path_locale,
            sales_units_90d, sync_run_id, attributes
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (marketplace, parent_asin) DO UPDATE SET
            representative_asin=EXCLUDED.representative_asin,
            node_id_path=EXCLUDED.node_id_path,
            node_id=EXCLUDED.node_id,
            node_label_path=EXCLUDED.node_label_path,
            node_label_path_locale=EXCLUDED.node_label_path_locale,
            sales_units_90d=EXCLUDED.sales_units_90d,
            sync_run_id=EXCLUDED.sync_run_id,
            last_checked_at=now()
        """,
        (
            MARKETPLACE,
            candidate.parent_asin,
            candidate.representative_asin,
            node_path,
            node_id,
            label,
            label_locale,
            candidate.units_90d,
            run_id,
            Jsonb({"source": "asin_detail", "category_only": True}),
        ),
    )
    connection.commit()
    return True


def discover_categories(
    connection: Any,
    client: SellerSpriteClient,
    *,
    run_id: int,
    top_parents: int,
    refresh: bool,
    stats: RunStats,
) -> int:
    candidates = _discovery_candidates(
        connection, top_parents=top_parents, refresh=refresh
    )
    mapped = 0
    for index, candidate in enumerate(candidates, 1):
        try:
            data = client.call(
                connection,
                run_id=run_id,
                report_month=None,
                tool_name="asin_detail",
                arguments={
                    "marketplace": MARKETPLACE,
                    "asin": candidate.representative_asin,
                },
            )
            stats.request_count += 1
            stats.rows_read += 1
            if isinstance(data, dict) and _upsert_category_mapping(
                connection, candidate=candidate, data=data, run_id=run_id
            ):
                mapped += 1
                stats.rows_inserted += 1
            else:
                stats.rows_skipped += 1
                print(
                    f"类目识别无 nodeIdPath: parent={candidate.parent_asin} "
                    f"asin={candidate.representative_asin}",
                    flush=True,
                )
        except BudgetExhausted:
            raise
        except Exception as error:
            stats.request_count += 1
            stats.errors += 1
            print(
                f"类目识别失败 {index}/{len(candidates)} "
                f"asin={candidate.representative_asin}: {error}",
                flush=True,
            )
        if index % 20 == 0 or index == len(candidates):
            print(
                f"类目识别进度 {index}/{len(candidates)} mapped={mapped} "
                f"errors={stats.errors}",
                flush=True,
            )
    return mapped


def _monthly_nodes(connection: Any, max_nodes: int) -> list[CategoryNode]:
    rows = connection.execute(
        """
        WITH parent_sales AS (
            SELECT p.parent_asin, sum(s.units_sold)::bigint AS units_90d
            FROM ads.sales_daily AS s
            JOIN ads.product_listing_overview AS p
              ON p.store_name=s.store_name AND p.msku=s.msku
            WHERE s.country_name='美国'
              AND s.sales_date >= current_date - 90
              AND p.parent_asin IS NOT NULL
            GROUP BY p.parent_asin
        )
        SELECT
            m.node_id_path,
            coalesce(sum(ps.units_90d), 0)::bigint AS units_90d,
            count(*)::integer AS parent_count
        FROM meta.sellersprite_parent_category_map AS m
        JOIN meta.sellersprite_category_node AS n
          ON n.marketplace=m.marketplace AND n.node_id_path=m.node_id_path
        LEFT JOIN parent_sales AS ps ON ps.parent_asin=m.parent_asin
        WHERE m.marketplace=%s AND m.enabled AND n.enabled
        GROUP BY m.node_id_path, n.priority
        ORDER BY n.priority, units_90d DESC, m.node_id_path
        LIMIT %s
        """,
        (MARKETPLACE, max_nodes),
    ).fetchall()
    return [CategoryNode(str(row[0]), int(row[1]), int(row[2])) for row in rows]


def _own_brands(connection: Any) -> set[str]:
    rows = connection.execute(
        """
        SELECT DISTINCT lower(btrim(brand_name))
        FROM ads.product_listing_overview
        WHERE country_name='美国' AND listing_status='active'
          AND nullif(btrim(brand_name),'') IS NOT NULL
        """
    ).fetchall()
    return {str(row[0]) for row in rows}


def _upsert_market_metric(
    connection: Any,
    *,
    report_month: date,
    node_path: str,
    metric_code: str,
    data: Any,
    run_id: int,
) -> None:
    connection.execute(
        """
        INSERT INTO stg.sellersprite_market_monthly (
            report_month, marketplace, node_id_path,
            metric_code, payload, sync_run_id
        ) VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (report_month, marketplace, node_id_path, metric_code)
        DO UPDATE SET payload=EXCLUDED.payload,
                      sync_run_id=EXCLUDED.sync_run_id,
                      ingested_at=now()
        """,
        (
            report_month,
            MARKETPLACE,
            node_path,
            metric_code,
            Jsonb(data if data is not None else {}),
            run_id,
        ),
    )
    connection.commit()


def sync_market_metrics(
    connection: Any,
    client: SellerSpriteClient,
    *,
    run_id: int,
    report_month: date,
    nodes: list[CategoryNode],
    stats: RunStats,
) -> None:
    month = report_month.strftime("%Y%m")
    total = len(nodes) * len(MARKET_METRICS)
    completed = 0
    for node in nodes:
        for metric in MARKET_METRICS:
            try:
                data = client.call(
                    connection,
                    run_id=run_id,
                    report_month=report_month,
                    tool_name=metric,
                    arguments={
                        "request": {
                            "marketplace": MARKETPLACE,
                            "nodeIdPath": node.node_id_path,
                            "month": month,
                            "newProduct": 1,
                            "topN": 10,
                        }
                    },
                )
                stats.request_count += 1
                stats.rows_read += _response_row_count(data)
                _upsert_market_metric(
                    connection,
                    report_month=report_month,
                    node_path=node.node_id_path,
                    metric_code=metric,
                    data=data,
                    run_id=run_id,
                )
                stats.rows_inserted += 1
            except BudgetExhausted:
                raise
            except Exception as error:
                stats.request_count += 1
                stats.errors += 1
                print(
                    f"类目指标失败 node={node.node_id_path} metric={metric}: {error}",
                    flush=True,
                )
            completed += 1
            if completed % 25 == 0 or completed == total:
                print(
                    f"类目指标进度 {completed}/{total} errors={stats.errors}",
                    flush=True,
                )


def _competitor_values(
    item: dict[str, Any],
) -> tuple[Any, ...]:
    return (
        _text(_first(item, "parent", "parentAsin", "parent_asin")),
        _text(item.get("title")),
        _text(item.get("brand")),
        _text(_first(item, "sellerName", "seller_name")),
        _decimal(item.get("price")),
        _text(_first(item, "currency", "currencyCode", "currency_code")) or "USD",
        _integer(_first(item, "units", "totalUnits", "total_units")),
        _decimal(_first(item, "revenue", "totalAmount", "total_amount")),
        _decimal(_first(item, "unitsGr", "totalUnitsGrowth", "unitsGrowth", "total_units_growth")),
        _decimal(_first(item, "revenueGr", "totalAmountGrowth", "revenueGrowth", "total_amount_growth")),
        _integer(_first(item, "bsr", "bsrRank", "bsr_rank")),
        _decimal(item.get("rating")),
        _integer(_first(item, "ratings", "reviews", "ratingsCount")),
        _integer(_first(item, "ratingsCv", "reviewsIncreasement", "reviewsIncrement")),
        _date_from_value(_first(item, "availableDate", "available_date")),
        _text(item.get("fulfillment")),
        _decimal(_first(item, "lqs", "listingQualityScore")),
    )


def _upsert_competitors(
    connection: Any,
    *,
    report_month: date,
    node_path: str,
    ranking_type: str,
    page: int,
    items: list[dict[str, Any]],
    own_brands: set[str],
    run_id: int,
) -> tuple[int, int]:
    inserted = 0
    skipped = 0
    for offset, item in enumerate(items, 1):
        asin = _text(item.get("asin"))
        brand = (_text(item.get("brand")) or "").casefold()
        if not asin or brand in own_brands:
            skipped += 1
            continue
        connection.execute(
            """
            INSERT INTO stg.sellersprite_competitor_monthly (
                report_month, marketplace, node_id_path, ranking_type,
                ranking_position, asin, parent_asin, title, brand, seller_name,
                price, currency_code, estimated_units, estimated_revenue,
                units_growth, revenue_growth, bsr_rank, rating, ratings_count,
                reviews_increment, available_date, fulfillment, lqs,
                payload, sync_run_id
            ) VALUES (
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
            )
            ON CONFLICT (
                report_month, marketplace, node_id_path, ranking_type, asin
            ) DO UPDATE SET
                ranking_position=EXCLUDED.ranking_position,
                parent_asin=EXCLUDED.parent_asin,
                title=EXCLUDED.title,
                brand=EXCLUDED.brand,
                seller_name=EXCLUDED.seller_name,
                price=EXCLUDED.price,
                currency_code=EXCLUDED.currency_code,
                estimated_units=EXCLUDED.estimated_units,
                estimated_revenue=EXCLUDED.estimated_revenue,
                units_growth=EXCLUDED.units_growth,
                revenue_growth=EXCLUDED.revenue_growth,
                bsr_rank=EXCLUDED.bsr_rank,
                rating=EXCLUDED.rating,
                ratings_count=EXCLUDED.ratings_count,
                reviews_increment=EXCLUDED.reviews_increment,
                available_date=EXCLUDED.available_date,
                fulfillment=EXCLUDED.fulfillment,
                lqs=EXCLUDED.lqs,
                payload=EXCLUDED.payload,
                sync_run_id=EXCLUDED.sync_run_id,
                ingested_at=now()
            """,
            (
                report_month,
                MARKETPLACE,
                node_path,
                ranking_type,
                (page - 1) * 100 + offset,
                asin,
                *_competitor_values(item),
                Jsonb(item),
                run_id,
            ),
        )
        inserted += 1
    connection.commit()
    return inserted, skipped


def sync_competitor_rankings(
    connection: Any,
    client: SellerSpriteClient,
    *,
    run_id: int,
    report_month: date,
    nodes: list[CategoryNode],
    stats: RunStats,
) -> None:
    own_brands = _own_brands(connection)
    month = report_month.strftime("%Y%m")
    for node_index, node in enumerate(nodes, 1):
        for ranking_type, field, descending, pages in COMPETITOR_RANKINGS:
            for page in range(1, pages + 1):
                try:
                    data = client.call(
                        connection,
                        run_id=run_id,
                        report_month=report_month,
                        tool_name="product_research",
                        arguments={
                            "request": {
                                "marketplace": MARKETPLACE,
                                "nodeIdPath": node.node_id_path,
                                "month": month,
                                "variation": "Y",
                                "order": {"field": field, "desc": descending},
                                "page": page,
                                "size": 100,
                            }
                        },
                    )
                    stats.request_count += 1
                    items = _items(data)
                    stats.rows_read += len(items)
                    inserted, skipped = _upsert_competitors(
                        connection,
                        report_month=report_month,
                        node_path=node.node_id_path,
                        ranking_type=ranking_type,
                        page=page,
                        items=items,
                        own_brands=own_brands,
                        run_id=run_id,
                    )
                    stats.rows_inserted += inserted
                    stats.rows_skipped += skipped
                except BudgetExhausted:
                    raise
                except Exception as error:
                    stats.request_count += 1
                    stats.errors += 1
                    print(
                        f"竞品榜失败 node={node.node_id_path} "
                        f"ranking={ranking_type} page={page}: {error}",
                        flush=True,
                    )
        print(
            f"竞品榜节点进度 {node_index}/{len(nodes)} "
            f"rows={stats.rows_inserted} errors={stats.errors}",
            flush=True,
        )


def _direct_seeds(connection: Any, limit: int) -> list[CategoryCandidate]:
    rows = connection.execute(
        """
        SELECT parent_asin, representative_asin, sales_units_90d
        FROM meta.sellersprite_parent_category_map
        WHERE marketplace=%s AND enabled
        ORDER BY sales_units_90d DESC, parent_asin
        LIMIT %s
        """,
        (MARKETPLACE, limit),
    ).fetchall()
    return [CategoryCandidate(str(r[0]), str(r[1]), int(r[2])) for r in rows]


def sync_direct_competitors(
    connection: Any,
    client: SellerSpriteClient,
    *,
    run_id: int,
    report_month: date,
    limit: int,
    stats: RunStats,
) -> None:
    own_brands = _own_brands(connection)
    seeds = _direct_seeds(connection, limit)
    for index, seed in enumerate(seeds, 1):
        try:
            data = client.call(
                connection,
                run_id=run_id,
                report_month=report_month,
                tool_name="asin_competitor",
                arguments={
                    "marketplace": MARKETPLACE,
                    "asin": seed.representative_asin,
                    "size": 100,
                },
            )
            stats.request_count += 1
            items = _items(data)
            stats.rows_read += len(items)
            for rank, item in enumerate(items, 1):
                asin = _text(item.get("asin"))
                brand = (_text(item.get("brand")) or "").casefold()
                if not asin or brand in own_brands:
                    stats.rows_skipped += 1
                    continue
                connection.execute(
                    """
                    INSERT INTO stg.sellersprite_direct_competitor_monthly (
                        report_month, marketplace, own_parent_asin, seed_asin,
                        competitor_asin, ranking_position, payload, sync_run_id
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (
                        report_month, marketplace, own_parent_asin, competitor_asin
                    ) DO UPDATE SET
                        seed_asin=EXCLUDED.seed_asin,
                        ranking_position=EXCLUDED.ranking_position,
                        payload=EXCLUDED.payload,
                        sync_run_id=EXCLUDED.sync_run_id,
                        ingested_at=now()
                    """,
                    (
                        report_month,
                        MARKETPLACE,
                        seed.parent_asin,
                        seed.representative_asin,
                        asin,
                        rank,
                        Jsonb(item),
                        run_id,
                    ),
                )
                stats.rows_inserted += 1
            connection.commit()
        except BudgetExhausted:
            raise
        except Exception as error:
            stats.request_count += 1
            stats.errors += 1
            print(
                f"直接竞品失败 {index}/{len(seeds)} asin={seed.representative_asin}: {error}",
                flush=True,
            )
        if index % 25 == 0 or index == len(seeds):
            print(
                f"直接竞品进度 {index}/{len(seeds)} errors={stats.errors}",
                flush=True,
            )


def _deep_competitor_asins(
    connection: Any, report_month: date, limit: int
) -> list[str]:
    rows = connection.execute(
        """
        WITH candidates AS (
            SELECT asin,
                   min(ranking_position) AS best_rank,
                   max(coalesce(estimated_units,0)) AS estimated_units,
                   max(coalesce(units_growth,0)) AS units_growth,
                   count(DISTINCT node_id_path) AS node_count,
                   0 AS direct_count
            FROM stg.sellersprite_competitor_monthly
            WHERE report_month=%s AND marketplace=%s
            GROUP BY asin
            UNION ALL
            SELECT competitor_asin AS asin,
                   min(ranking_position) AS best_rank,
                   0 AS estimated_units,
                   0 AS units_growth,
                   0 AS node_count,
                   count(DISTINCT own_parent_asin) AS direct_count
            FROM stg.sellersprite_direct_competitor_monthly
            WHERE report_month=%s AND marketplace=%s
            GROUP BY competitor_asin
        ), scored AS (
            SELECT asin,
                   max(estimated_units) AS estimated_units,
                   max(units_growth) AS units_growth,
                   min(best_rank) AS best_rank,
                   sum(node_count) AS node_count,
                   sum(direct_count) AS direct_count
            FROM candidates GROUP BY asin
        )
        SELECT s.asin
        FROM scored AS s
        WHERE NOT EXISTS (
            SELECT 1 FROM ads.product_listing_overview AS p
            WHERE p.country_name='美国' AND p.asin=s.asin
        )
        ORDER BY
            (s.direct_count > 0) DESC,
            s.direct_count DESC,
            s.estimated_units DESC,
            s.units_growth DESC,
            s.node_count DESC,
            s.best_rank,
            s.asin
        LIMIT %s
        """,
        (report_month, MARKETPLACE, report_month, MARKETPLACE, limit),
    ).fetchall()
    return [str(row[0]) for row in rows]


def _upsert_profile(
    connection: Any,
    *,
    report_month: date,
    asin: str,
    field: str,
    data: Any,
    run_id: int,
) -> None:
    if field not in {"keepa_payload", "sales_trend_payload"}:
        raise ValueError(field)
    connection.execute(
        f"""
        INSERT INTO stg.sellersprite_competitor_profile_monthly (
            report_month, marketplace, asin, {field}, sync_run_id
        ) VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (report_month, marketplace, asin) DO UPDATE SET
            {field}=EXCLUDED.{field},
            sync_run_id=EXCLUDED.sync_run_id,
            ingested_at=now()
        """,
        (report_month, MARKETPLACE, asin, Jsonb(data), run_id),
    )
    connection.commit()


def _safe_review(record: dict[str, Any]) -> dict[str, Any]:
    # 评论人姓名没有分析价值，落库前即删除，避免把个人标识扩散到内部层。
    return {
        key: value
        for key, value in record.items()
        if key not in {"author", "reviewer", "reviewerName", "profileUrl"}
    }


def _upsert_reviews(
    connection: Any,
    *,
    asin: str,
    items: list[dict[str, Any]],
    run_id: int,
) -> int:
    inserted = 0
    for record in items:
        safe = _safe_review(record)
        title = _text(_first(safe, "title", "reviewTitle"))
        content = _text(_first(safe, "content", "reviewContent"))
        review_date = _date_from_value(_first(safe, "date", "reviewTime"))
        star = _integer(safe.get("star"))
        fingerprint_source = json.dumps(
            [asin, review_date.isoformat() if review_date else None, star, title, content],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        fingerprint = hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()
        connection.execute(
            """
            INSERT INTO stg.sellersprite_competitor_review (
                marketplace, asin, review_fingerprint, review_date,
                star, title, content, verified, vine, likes,
                variant_labels, media, sync_run_id, payload
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (marketplace, asin, review_fingerprint) DO UPDATE SET
                last_seen_at=now(), sync_run_id=EXCLUDED.sync_run_id,
                payload=EXCLUDED.payload
            """,
            (
                MARKETPLACE,
                asin,
                fingerprint,
                review_date,
                star,
                title,
                content,
                bool(safe.get("verified")),
                bool(safe.get("vine")),
                _integer(safe.get("likes")),
                Jsonb(safe.get("skus") or safe.get("variantLabels") or []),
                Jsonb(
                    {
                        "images": safe.get("images") or [],
                        "videos": safe.get("videos") or [],
                    }
                ),
                run_id,
                Jsonb(safe),
            ),
        )
        inserted += 1
    connection.commit()
    return inserted


def sync_deep_competitors(
    connection: Any,
    client: SellerSpriteClient,
    *,
    run_id: int,
    report_month: date,
    limit: int,
    stats: RunStats,
) -> None:
    asins = _deep_competitor_asins(connection, report_month, limit)
    start_ts = int(datetime.combine(report_month, datetime.min.time(), tzinfo=UTC).timestamp() * 1000)
    end_ts = int(datetime.combine(_next_month(report_month), datetime.min.time(), tzinfo=UTC).timestamp() * 1000)
    keepa_start = int((datetime.now(UTC) - timedelta(days=366)).timestamp() * 1000)
    keepa_end = int(datetime.now(UTC).timestamp() * 1000)
    for index, asin in enumerate(asins, 1):
        calls = (
            (
                "keepa_info",
                {
                    "marketplace": MARKETPLACE,
                    "asin": asin,
                    "startTimestamp": keepa_start,
                    "endTimestamp": keepa_end,
                },
                "keepa_payload",
            ),
            (
                "asin_sales_trend",
                {"marketplace": MARKETPLACE, "asin": asin},
                "sales_trend_payload",
            ),
        )
        for tool_name, arguments, field in calls:
            try:
                data = client.call(
                    connection,
                    run_id=run_id,
                    report_month=report_month,
                    tool_name=tool_name,
                    arguments=arguments,
                )
                stats.request_count += 1
                stats.rows_read += _response_row_count(data)
                _upsert_profile(
                    connection,
                    report_month=report_month,
                    asin=asin,
                    field=field,
                    data=data,
                    run_id=run_id,
                )
                stats.rows_inserted += 1
            except BudgetExhausted:
                raise
            except Exception as error:
                stats.request_count += 1
                stats.errors += 1
                print(f"竞品深挖失败 tool={tool_name} asin={asin}: {error}", flush=True)
        try:
            data = client.call(
                connection,
                run_id=run_id,
                report_month=report_month,
                tool_name="review",
                arguments={
                    "marketplace": MARKETPLACE,
                    "asin": asin,
                    "starList": [1, 2, 3],
                    "page": 1,
                    "size": 20,
                    "startTimestamp": start_ts,
                    "endTimestamp": end_ts,
                },
            )
            stats.request_count += 1
            items = _items(data)
            stats.rows_read += len(items)
            stats.rows_inserted += _upsert_reviews(
                connection, asin=asin, items=items, run_id=run_id
            )
        except BudgetExhausted:
            raise
        except Exception as error:
            stats.request_count += 1
            stats.errors += 1
            print(f"竞品低星评论失败 asin={asin}: {error}", flush=True)
        if index % 25 == 0 or index == len(asins):
            print(
                f"重点竞品进度 {index}/{len(asins)} errors={stats.errors}",
                flush=True,
            )


def _plan(
    connection: Any,
    *,
    mode: str,
    top_parents: int,
    max_nodes: int,
    direct_parents: int,
    deep_competitors: int,
    refresh_categories: bool,
) -> dict[str, int]:
    candidates = (
        _discovery_candidates(
            connection, top_parents=top_parents, refresh=refresh_categories
        )
        if mode in {"discover", "all"}
        else []
    )
    nodes = _monthly_nodes(connection, max_nodes) if mode in {"monthly", "all"} else []
    discovery_calls = len(candidates)
    # --mode all 在首次运行时尚无节点；计划必须按“发现后最多 max_nodes”保守估算，
    # 否则会把 1870 次误报成仅 200 次，并在任务尾部撞本班预算。
    planned_node_count = len(nodes)
    if mode == "all" and candidates:
        planned_node_count = min(max_nodes, max(planned_node_count, len(candidates)))
    market_calls = planned_node_count * len(MARKET_METRICS)
    ranking_calls = planned_node_count * sum(spec[3] for spec in COMPETITOR_RANKINGS)
    mapped_count = int(connection.execute(
        "SELECT count(*) FROM meta.sellersprite_parent_category_map WHERE marketplace=%s AND enabled",
        (MARKETPLACE,),
    ).fetchone()[0])
    planned_mapped_count = mapped_count + (len(candidates) if mode == "all" else 0)
    direct_calls = min(direct_parents, planned_mapped_count) if planned_node_count else 0
    deep_calls = deep_competitors * 3 if planned_node_count else 0
    return {
        "category_candidates": len(candidates),
        "category_nodes": planned_node_count,
        "discovery_calls": discovery_calls,
        "market_calls": market_calls,
        "ranking_calls": ranking_calls,
        "direct_calls": direct_calls,
        "deep_calls": deep_calls,
        "estimated_calls": discovery_calls + market_calls + ranking_calls + direct_calls + deep_calls,
    }


def run_sync(args: argparse.Namespace) -> dict[str, Any]:
    report_month = _month_start(args.month)
    with database_connection(profile="sync") as connection:
        plan = _plan(
            connection,
            mode=args.mode,
            top_parents=args.top_parents,
            max_nodes=args.max_nodes,
            direct_parents=args.direct_parents,
            deep_competitors=args.deep_competitors,
            refresh_categories=args.refresh_categories,
        )
        print("卖家精灵任务计划: " + ", ".join(f"{k}={v}" for k, v in plan.items()))
        if args.dry_run:
            return {"status": "dry_run", **plan}
        if plan["estimated_calls"] > args.max_requests:
            raise SystemExit(
                f"计划 {plan['estimated_calls']} 次超过本班上限 {args.max_requests}；"
                "请降低 --max-nodes/--direct-parents/--deep-competitors，或显式提高 --max-requests"
            )

        context = _source_context(connection)
        partition = (
            f"discover:{date.today().isoformat()}"
            if args.mode == "discover"
            else report_month.strftime("%Y%m")
        )
        run_id = _start_run(
            connection,
            context,
            DISCOVERY_JOB_CODE if args.mode == "discover" else JOB_CODE,
            partition,
            {"mode": args.mode, "plan": plan, "external_market_only": True},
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
        details: dict[str, Any] = {"plan": plan}
        try:
            if args.mode in {"discover", "all"}:
                details["categories_mapped"] = discover_categories(
                    connection,
                    client,
                    run_id=run_id,
                    top_parents=args.top_parents,
                    refresh=args.refresh_categories,
                    stats=stats,
                )
            if args.mode in {"monthly", "all"}:
                nodes = _monthly_nodes(connection, args.max_nodes)
                if not nodes:
                    raise RuntimeError(
                        "没有已启用的类目节点；先运行 --mode discover"
                    )
                details["nodes"] = len(nodes)
                sync_market_metrics(
                    connection,
                    client,
                    run_id=run_id,
                    report_month=report_month,
                    nodes=nodes,
                    stats=stats,
                )
                sync_competitor_rankings(
                    connection,
                    client,
                    run_id=run_id,
                    report_month=report_month,
                    nodes=nodes,
                    stats=stats,
                )
                sync_direct_competitors(
                    connection,
                    client,
                    run_id=run_id,
                    report_month=report_month,
                    limit=args.direct_parents,
                    stats=stats,
                )
                sync_deep_competitors(
                    connection,
                    client,
                    run_id=run_id,
                    report_month=report_month,
                    limit=args.deep_competitors,
                    stats=stats,
                )
            status = "success" if stats.errors == 0 else "partial"
            _finish_run(connection, run_id, status, stats, details)
            result = {
                "status": status,
                "sync_run_id": run_id,
                "requests": stats.request_count,
                "rows_read": stats.rows_read,
                "rows_inserted": stats.rows_inserted,
                "rows_skipped": stats.rows_skipped,
                "errors": stats.errors,
                **details,
            }
            if stats.errors:
                raise SellerSpriteError(
                    f"任务部分成功但有 {stats.errors} 个调用失败；sync_run_id={run_id}"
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
    """把统一入口和独立脚本共用的参数注册到 parser。"""
    parser.add_argument("--mode", choices=("discover", "monthly", "all"), default="monthly")
    parser.add_argument("--month", help="报告月份 YYYYMM；默认上一个自然月")
    parser.add_argument("--top-parents", type=int, default=200)
    parser.add_argument("--refresh-categories", action="store_true")
    parser.add_argument("--max-nodes", type=int, default=45)
    parser.add_argument("--direct-parents", type=int, default=200)
    parser.add_argument("--deep-competitors", type=int, default=240)
    parser.add_argument("--monthly-budget", type=int, default=int(os.getenv("SELLERSPRITE_MONTHLY_BUDGET", "4000")))
    parser.add_argument("--protected-reserve", type=int, default=int(os.getenv("SELLERSPRITE_PROTECTED_RESERVE", "200")))
    parser.add_argument("--max-requests", type=int, default=int(os.getenv("SELLERSPRITE_MAX_REQUESTS_PER_RUN", "1800")))
    parser.add_argument("--interval-seconds", type=float, default=float(os.getenv("SELLERSPRITE_MIN_INTERVAL", "1.55")))
    parser.add_argument("--dry-run", action="store_true")
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="同步卖家精灵外部类目与竞品情报")
    return add_arguments(parser)


def validate_args(args: argparse.Namespace) -> None:
    if args.top_parents < 1 or args.max_nodes < 1:
        raise SystemExit("--top-parents/--max-nodes 必须大于 0")
    if args.direct_parents < 0 or args.deep_competitors < 0:
        raise SystemExit("--direct-parents/--deep-competitors 不得为负数")
    if args.monthly_budget < 1 or args.protected_reserve < 0:
        raise SystemExit("额度参数无效")
    if args.protected_reserve >= args.monthly_budget:
        raise SystemExit("--protected-reserve 必须小于 --monthly-budget")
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
