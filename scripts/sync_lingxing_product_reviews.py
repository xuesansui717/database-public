#!/usr/bin/env python3
"""同步领星Amazon商品Review明细，并关联Listing/SKU。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import orjson
from psycopg.types.json import Jsonb

from check_connection import database_connection
from lingxing_sdk import ApiResponse, LingxingClient
from sync_lingxing_catalog import (
    SHANGHAI,
    RateLimitedLingxingClient,
    SourceContext,
    SyncStats,
    _datetime,
    _finish_run,
    _integer,
    _source_context,
    _start_run,
    _text,
)
from sync_lingxing_returns import _execute_bulk_values, _persist_raw_page
from sync_checkpoints import PendingCheckpoint, date_checkpoint_window


ENDPOINT = "/basicOpen/openapi/service/v3/data/mws/reviews"
RESOURCE_CODE = "product_review"
JOB_CODE = "lingxing_product_review"
PAGE_SIZE = 200
INITIAL_BACKFILL_DAYS = 365
UPDATE_LOOKBACK_DAYS = 7
INCREMENTAL_CHECKPOINT_LOOKBACK_DAYS = 2
RECONCILE_LOOKBACK_DAYS = 90
SENSITIVE_FIELDS = {
    "author",
    "buyer_email",
    "amazon_order_list",
    "remark",
    "cs_principals",
}


def _decimal(value: Any) -> Decimal | None:
    if value in (None, "", "-"):
        return None
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None


def _boolean(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (None, "", "-"):
        return None
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes"}:
        return True
    if normalized in {"0", "false", "no"}:
        return False
    return None


def _date(value: Any) -> date | None:
    if value in (None, "", "-"):
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _text_list(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    return sorted(
        {
            text
            for item in values
            if (text := _text(item)) is not None
        }
    )


def _local_skus(record: dict[str, Any]) -> list[str]:
    local_info = record.get("local_info")
    if not isinstance(local_info, list):
        return []
    return sorted(
        {
            sku
            for item in local_info
            if isinstance(item, dict)
            if (sku := _text(item.get("local_sku"))) is not None
        }
    )


def _safe_payload(record: dict[str, Any]) -> dict[str, Any]:
    """STG只保留分析字段；敏感原文仍完整存在受限ODS。"""
    return {key: value for key, value in record.items() if key not in SENSITIVE_FIELDS}


def _payload_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(
        orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _source_record_id(record: dict[str, Any]) -> str:
    review_id = _text(record.get("review_id"))
    if review_id:
        return review_id
    identity = (
        _text(record.get("asin")),
        _text(record.get("review_date")),
        _text(record.get("last_title")),
        _text(record.get("last_content")),
    )
    return "missing:" + hashlib.sha256(orjson.dumps(identity)).hexdigest()[:40]


def _records(response: ApiResponse) -> list[dict[str, Any]]:
    if response.data is None:
        return []
    if not isinstance(response.data, list):
        raise TypeError(
            f"Expected list response from {ENDPOINT}, "
            f"got {type(response.data).__name__}"
        )
    return [item for item in response.data if isinstance(item, dict)]


def _prepare_page(records: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    prepared: dict[str, tuple[Any, ...]] = {}
    for record in records:
        source_record_id = _source_record_id(record)
        prepared[source_record_id] = (
            source_record_id,
            record,
            _datetime(record.get("create_time"), SHANGHAI),
            _datetime(record.get("update_time"), SHANGHAI),
            _payload_hash(record),
        )
    return list(prepared.values())


def _persist_page(
    connection,
    context: SourceContext,
    records: list[dict[str, Any]],
    sync_run_id: int,
) -> int:
    prepared = _prepare_page(records)
    raw_map, inserted = _persist_raw_page(
        connection,
        context,
        RESOURCE_CODE,
        prepared,
        sync_run_id,
    )
    rows: list[tuple[Any, ...]] = []
    for source_record_id, record, source_created, source_updated, payload_hash in prepared:
        local_info = record.get("local_info")
        if not isinstance(local_info, list):
            local_info = []
        images = record.get("images") if isinstance(record.get("images"), list) else []
        videos = record.get("videos") if isinstance(record.get("videos"), list) else []
        tags = record.get("tags") if isinstance(record.get("tags"), list) else []
        rows.append(
            (
                context.source_account_id,
                source_record_id,
                _text(record.get("review_id")),
                _text(record.get("asin")),
                _text_list(record.get("seller_sku")),
                _text_list(record.get("parent_asin")),
                _text_list(record.get("seller_name")),
                _text_list(record.get("item_name")),
                _local_skus(record),
                Jsonb(local_info),
                _text(record.get("marketplace")),
                _decimal(record.get("last_star")),
                _text(record.get("last_title")),
                _text(record.get("last_content")),
                _integer(record.get("review_likes")),
                _text(record.get("review_url")),
                _text(record.get("small_image_url")),
                Jsonb(images),
                Jsonb(videos),
                _date(record.get("review_date")),
                source_created,
                source_updated,
                _datetime(record.get("crawl_date"), SHANGHAI),
                _integer(record.get("review_modified_status")),
                _integer(record.get("status")),
                _boolean(record.get("is_vp")),
                _boolean(record.get("is_er")),
                _boolean(record.get("is_topc")),
                _boolean(record.get("is_topr")),
                _boolean(record.get("is_vine")),
                Jsonb(tags),
                raw_map[(source_record_id, payload_hash)],
                sync_run_id,
                Jsonb(_safe_payload(record)),
            )
        )
    _execute_bulk_values(
        connection,
        """
        INSERT INTO stg.lingxing_product_review (
            source_account_id, source_record_id, review_id, asin,
            seller_skus, parent_asins, seller_names, item_names,
            local_skus, local_info, marketplace, star, review_title,
            review_content, review_likes, review_url, small_image_url,
            image_urls, video_urls, review_date, source_created_at,
            source_updated_at, crawled_at, review_modified_status,
            processing_status, is_verified_purchase, is_early_reviewer,
            is_top_contributor, is_top_reviewer, is_vine, tags,
            raw_id, sync_run_id, source_payload
        )
        """,
        rows,
        """
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
            review_id = EXCLUDED.review_id,
            asin = EXCLUDED.asin,
            seller_skus = EXCLUDED.seller_skus,
            parent_asins = EXCLUDED.parent_asins,
            seller_names = EXCLUDED.seller_names,
            item_names = EXCLUDED.item_names,
            local_skus = EXCLUDED.local_skus,
            local_info = EXCLUDED.local_info,
            marketplace = EXCLUDED.marketplace,
            star = EXCLUDED.star,
            review_title = EXCLUDED.review_title,
            review_content = EXCLUDED.review_content,
            review_likes = EXCLUDED.review_likes,
            review_url = EXCLUDED.review_url,
            small_image_url = EXCLUDED.small_image_url,
            image_urls = EXCLUDED.image_urls,
            video_urls = EXCLUDED.video_urls,
            review_date = EXCLUDED.review_date,
            source_created_at = EXCLUDED.source_created_at,
            source_updated_at = EXCLUDED.source_updated_at,
            crawled_at = EXCLUDED.crawled_at,
            review_modified_status = EXCLUDED.review_modified_status,
            processing_status = EXCLUDED.processing_status,
            is_verified_purchase = EXCLUDED.is_verified_purchase,
            is_early_reviewer = EXCLUDED.is_early_reviewer,
            is_top_contributor = EXCLUDED.is_top_contributor,
            is_top_reviewer = EXCLUDED.is_top_reviewer,
            is_vine = EXCLUDED.is_vine,
            tags = EXCLUDED.tags,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        """,
    )
    return inserted


def _refresh_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> tuple[int, int, int]:
    touched = connection.execute(
        """
        INSERT INTO dwd.fact_product_review (
            source_account_id, source_record_id, review_id,
            primary_product_sku_id, asin, parent_asins, seller_skus,
            local_skus, marketplace, star, review_title, review_content,
            review_likes, review_url, small_image_url, image_urls,
            video_urls, review_date, source_created_at, source_updated_at,
            crawled_at, review_modified_status, processing_status,
            is_verified_purchase, is_early_reviewer, is_top_contributor,
            is_top_reviewer, is_vine, raw_id, sync_run_id, attributes
        )
        SELECT
            d.source_account_id, d.source_record_id, d.review_id,
            direct.product_sku_id, d.asin, d.parent_asins, d.seller_skus,
            d.local_skus, d.marketplace, d.star, d.review_title,
            d.review_content, d.review_likes, d.review_url,
            d.small_image_url, d.image_urls, d.video_urls, d.review_date,
            d.source_created_at, d.source_updated_at, d.crawled_at,
            d.review_modified_status, d.processing_status,
            d.is_verified_purchase, d.is_early_reviewer,
            d.is_top_contributor, d.is_top_reviewer, d.is_vine,
            d.raw_id, d.sync_run_id,
            jsonb_build_object(
                'local_sku_match_count', COALESCE(direct.match_count, 0),
                'pii_propagated', false
            )
        FROM stg.lingxing_product_review AS d
        LEFT JOIN LATERAL (
            SELECT
                CASE WHEN count(DISTINCT ps.product_sku_id) = 1
                     THEN min(ps.product_sku_id) END AS product_sku_id,
                count(DISTINCT ps.product_sku_id) AS match_count
            FROM unnest(d.local_skus) AS source_sku(local_sku)
            JOIN mdm.product_sku AS ps
              ON ps.business_sku = source_sku.local_sku
        ) AS direct ON true
        WHERE d.source_account_id = %s AND d.sync_run_id = %s
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
            review_id = EXCLUDED.review_id,
            primary_product_sku_id = EXCLUDED.primary_product_sku_id,
            asin = EXCLUDED.asin,
            parent_asins = EXCLUDED.parent_asins,
            seller_skus = EXCLUDED.seller_skus,
            local_skus = EXCLUDED.local_skus,
            marketplace = EXCLUDED.marketplace,
            star = EXCLUDED.star,
            review_title = EXCLUDED.review_title,
            review_content = EXCLUDED.review_content,
            review_likes = EXCLUDED.review_likes,
            review_url = EXCLUDED.review_url,
            small_image_url = EXCLUDED.small_image_url,
            image_urls = EXCLUDED.image_urls,
            video_urls = EXCLUDED.video_urls,
            review_date = EXCLUDED.review_date,
            source_created_at = EXCLUDED.source_created_at,
            source_updated_at = EXCLUDED.source_updated_at,
            crawled_at = EXCLUDED.crawled_at,
            review_modified_status = EXCLUDED.review_modified_status,
            processing_status = EXCLUDED.processing_status,
            is_verified_purchase = EXCLUDED.is_verified_purchase,
            is_early_reviewer = EXCLUDED.is_early_reviewer,
            is_top_contributor = EXCLUDED.is_top_contributor,
            is_top_reviewer = EXCLUDED.is_top_reviewer,
            is_vine = EXCLUDED.is_vine,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            attributes = EXCLUDED.attributes,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    ).rowcount

    connection.execute(
        """
        DELETE FROM dwd.bridge_product_review_listing AS b
        USING dwd.fact_product_review AS r
        WHERE b.product_review_id = r.product_review_id
          AND r.source_account_id = %s
          AND r.sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    )
    bridge_rows = connection.execute(
        """
        INSERT INTO dwd.bridge_product_review_listing (
            product_review_id, channel_listing_id, store_id,
            product_sku_id, match_method
        )
        SELECT DISTINCT
            r.product_review_id,
            cl.channel_listing_id,
            cl.store_id,
            cl.product_sku_id,
            CASE WHEN cardinality(r.seller_skus) > 0
                 THEN 'asin_msku' ELSE 'asin' END
        FROM dwd.fact_product_review AS r
        JOIN mdm.channel_listing AS cl
          ON cl.asin = r.asin
         AND (
             cardinality(r.seller_skus) = 0
             OR cl.seller_sku = ANY(r.seller_skus)
         )
        WHERE r.source_account_id = %s
          AND r.sync_run_id = %s
        ON CONFLICT (product_review_id, channel_listing_id) DO UPDATE SET
            store_id = EXCLUDED.store_id,
            product_sku_id = EXCLUDED.product_sku_id,
            match_method = EXCLUDED.match_method,
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    ).rowcount

    connection.execute(
        """
        WITH unique_sku AS (
            SELECT
                r.product_review_id,
                CASE WHEN count(DISTINCT b.product_sku_id) = 1
                     THEN min(b.product_sku_id) END AS product_sku_id
            FROM dwd.fact_product_review AS r
            LEFT JOIN dwd.bridge_product_review_listing AS b
              ON b.product_review_id = r.product_review_id
             AND b.product_sku_id IS NOT NULL
            WHERE r.source_account_id = %s AND r.sync_run_id = %s
            GROUP BY r.product_review_id
        )
        UPDATE dwd.fact_product_review AS r
        SET primary_product_sku_id = COALESCE(
                r.primary_product_sku_id, u.product_sku_id
            ),
            updated_at = now()
        FROM unique_sku AS u
        WHERE u.product_review_id = r.product_review_id
        """,
        (context.source_account_id, sync_run_id),
    )
    mapped_reviews = connection.execute(
        """
        SELECT count(DISTINCT r.product_review_id)
        FROM dwd.fact_product_review AS r
        JOIN dwd.bridge_product_review_listing AS b
          ON b.product_review_id = r.product_review_id
        WHERE r.source_account_id = %s AND r.sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]
    return max(int(touched or 0), 0), max(int(bridge_rows or 0), 0), int(mapped_reviews)


def _refresh_exceptions(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> None:
    specs = (
        ("review_id_missing", "error", "商品评价缺少Review ID", "r.review_id IS NULL"),
        ("review_asin_missing", "error", "商品评价缺少ASIN", "r.asin IS NULL"),
        (
            "review_listing_unmapped",
            "warn",
            "商品评价无法关联任何Listing",
            "NOT EXISTS (SELECT 1 FROM dwd.bridge_product_review_listing b "
            "WHERE b.product_review_id = r.product_review_id)",
        ),
        (
            "review_sku_unmapped",
            "warn",
            "商品评价无法关联公司SKU",
            "r.primary_product_sku_id IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM dwd.bridge_product_review_listing b "
            "WHERE b.product_review_id = r.product_review_id "
            "AND b.product_sku_id IS NOT NULL)",
        ),
        (
            "review_star_invalid",
            "error",
            "商品评价星级不在1至5范围",
            "r.star IS NOT NULL AND (r.star < 1 OR r.star > 5)",
        ),
        (
            "review_content_missing",
            "info",
            "商品评价正文为空",
            "NULLIF(trim(r.review_content), '') IS NULL",
        ),
    )
    for code, severity, message, predicate in specs:
        connection.execute(
            f"""
            INSERT INTO meta.data_exception (
                exception_code, severity, source_account_id, resource_code,
                source_record_id, entity_type, entity_id, fingerprint,
                message, details, last_seen_at
            )
            SELECT
                %s, %s, r.source_account_id, %s, r.source_record_id,
                'product_review', r.product_review_id,
                md5(%s || ':' || r.source_account_id::text || ':' ||
                    r.source_record_id),
                %s,
                jsonb_build_object(
                    'review_id', r.review_id,
                    'asin', r.asin,
                    'seller_skus', r.seller_skus,
                    'local_skus', r.local_skus,
                    'star', r.star,
                    'sync_run_id', r.sync_run_id
                ),
                now()
            FROM dwd.fact_product_review AS r
            WHERE r.source_account_id = %s AND r.sync_run_id = %s
              AND {predicate}
            ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
            DO UPDATE SET
                severity = EXCLUDED.severity,
                entity_id = EXCLUDED.entity_id,
                message = EXCLUDED.message,
                details = EXCLUDED.details,
                last_seen_at = now(),
                updated_at = now()
            """,
            (
                code,
                severity,
                RESOURCE_CODE,
                code,
                message,
                context.source_account_id,
                sync_run_id,
            ),
        )


def default_initial_window(as_of: date | None = None) -> tuple[date, date]:
    current = as_of or datetime.now(SHANGHAI).date()
    return current - timedelta(days=INITIAL_BACKFILL_DAYS), current


def default_update_window(as_of: date | None = None) -> tuple[date, date]:
    current = as_of or datetime.now(SHANGHAI).date()
    return current - timedelta(days=UPDATE_LOOKBACK_DAYS), current


def default_reconcile_window(as_of: date | None = None) -> tuple[date, date]:
    current = as_of or datetime.now(SHANGHAI).date()
    return current - timedelta(days=RECONCILE_LOOKBACK_DAYS), current


async def sync_product_reviews(
    start_date: date,
    end_date: date,
    *,
    date_field: str,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
    use_checkpoint: bool = False,
    checkpoint_shadow: bool = False,
) -> dict[str, Any]:
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")
    if date_field not in {"review_time", "create_time", "last_update_time"}:
        raise ValueError(f"unsupported date_field: {date_field}")
    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            if use_checkpoint or checkpoint_shadow:
                checkpoint_window = date_checkpoint_window(
                    connection,
                    context,
                    JOB_CODE,
                    "default",
                    fallback_start=start_date,
                    end_date=end_date,
                    lookback_days=INCREMENTAL_CHECKPOINT_LOOKBACK_DAYS,
                    shadow=checkpoint_shadow,
                )
                start_date = checkpoint_window.start_date
            run_id = _start_run(
                connection,
                context,
                JOB_CODE,
                f"{start_date}:{end_date}:date_field={date_field}",
            )
            connection.execute(
                """
                UPDATE meta.sync_run
                SET details = details || jsonb_build_object(
                    'start_date', %s::date, 'end_date', %s::date,
                    'date_field', %s::text, 'page_size', %s::integer,
                    'store_filter', %s::jsonb,
                    'date_semantics', 'inclusive',
                    'checkpoint_enabled', %s,
                    'checkpoint_shadow', %s,
                    'checkpoint_lookback_days', %s
                )
                WHERE sync_run_id = %s
                """,
                (
                    start_date,
                    end_date,
                    date_field,
                    PAGE_SIZE,
                    Jsonb(list(store_ids) if store_ids else []),
                    use_checkpoint,
                    checkpoint_shadow,
                    INCREMENTAL_CHECKPOINT_LOOKBACK_DAYS,
                    run_id,
                ),
            )
            connection.commit()
            try:
                offset = 0
                page = 0
                source_total: int | None = None
                while True:
                    body: dict[str, Any] = {
                        "sort_field": "review_date",
                        "sort_type": "desc",
                        "date_field": date_field,
                        "start_date": start_date.isoformat(),
                        "end_date": end_date.isoformat(),
                        "offset": offset,
                        "length": PAGE_SIZE,
                        "cids": "",
                        "global_tag_ids": "",
                        "match_types": "",
                    }
                    if store_ids:
                        body["sids"] = ",".join(map(str, store_ids))
                    response = await api.request("POST", ENDPOINT, body=body)
                    stats.request_count += 1
                    page += 1
                    records = _records(response)
                    source_total = response.total
                    inserted = _persist_page(
                        connection, context, records, run_id
                    )
                    stats.rows_read += len(records)
                    stats.rows_inserted += inserted
                    stats.rows_skipped += len(records) - inserted
                    connection.execute(
                        """
                        UPDATE meta.sync_run SET
                            rows_read=%s, rows_inserted=%s,
                            rows_skipped=%s, request_count=%s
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
                    connection.commit()
                    if os.getenv("SYNC_PAGE_PROGRESS", "1") != "0":
                        print(
                            f"product_review page={page} offset={offset} "
                            f"rows={len(records)} total={source_total}",
                            flush=True,
                        )
                    offset += len(records)
                    if not records or len(records) < PAGE_SIZE:
                        break
                    if source_total is not None and offset >= source_total:
                        break
                    if max_pages is not None and page >= max_pages:
                        break

                dwd_rows, bridge_rows, mapped_reviews = _refresh_dwd(
                    connection, context, run_id
                )
                _refresh_exceptions(connection, context, run_id)
                quality = connection.execute(
                    """
                    SELECT
                        count(*),
                        count(*) FILTER (WHERE review_id IS NOT NULL),
                        count(*) FILTER (WHERE asin IS NOT NULL),
                        count(*) FILTER (WHERE primary_product_sku_id IS NOT NULL),
                        count(*) FILTER (
                            WHERE star IS NOT NULL AND (star < 1 OR star > 5)
                        ),
                        count(*) FILTER (
                            WHERE NULLIF(trim(review_content), '') IS NOT NULL
                        )
                    FROM dwd.fact_product_review
                    WHERE source_account_id=%s AND sync_run_id=%s
                    """,
                    (context.source_account_id, run_id),
                ).fetchone()
                connection.execute(
                    """
                    UPDATE meta.sync_run
                    SET details = details || jsonb_build_object(
                        'source_total', %s,
                        'dwd_rows', %s,
                        'bridge_rows', %s,
                        'listing_mapped_reviews', %s,
                        'primary_sku_mapped_rows', %s,
                        'invalid_star_rows', %s,
                        'content_rows', %s,
                        'pii_propagated_to_stg_dwd', false
                    )
                    WHERE sync_run_id=%s
                    """,
                    (
                        source_total,
                        dwd_rows,
                        bridge_rows,
                        mapped_reviews,
                        quality[3],
                        quality[4],
                        quality[5],
                        run_id,
                    ),
                )
                connection.commit()
            except BaseException as error:
                connection.rollback()
                _finish_run(
                    connection,
                    run_id,
                    "failed",
                    stats,
                    f"{type(error).__name__}: {error}",
                )
                raise
            _finish_run(connection, run_id, "success", stats)
            result: dict[str, Any] = {
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                "source_total": source_total or 0,
                "dwd_rows": dwd_rows,
                "bridge_rows": bridge_rows,
                "listing_mapped_reviews": mapped_reviews,
                "primary_sku_mapped": int(quality[3]),
                "content_rows": int(quality[5]),
            }
            if use_checkpoint and not checkpoint_shadow and max_pages is None:
                result["_pending_checkpoint"] = PendingCheckpoint(
                    job_code=JOB_CODE,
                    source_account_id=context.source_account_id,
                    partition_keys=("default",),
                    boundary_date=end_date + timedelta(days=1),
                    sync_run_id=run_id,
                    mode="incremental",
                    lookback_days=INCREMENTAL_CHECKPOINT_LOOKBACK_DAYS,
                    date_filter=date_field,
                )
            return result
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="同步领星Amazon商品Review")
    parser.add_argument("--initial", action="store_true")
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument(
        "--date-field",
        choices=("review_time", "create_time", "last_update_time"),
    )
    parser.add_argument("--store-id", type=int, action="append")
    parser.add_argument("--max-pages", type=int)
    args = parser.parse_args()
    if bool(args.start_date) != bool(args.end_date):
        parser.error("--start-date and --end-date must be provided together")
    if args.start_date:
        window = (date.fromisoformat(args.start_date), date.fromisoformat(args.end_date))
    elif args.initial:
        window = default_initial_window()
    else:
        window = default_update_window()
    result = asyncio.run(
        sync_product_reviews(
            *window,
            date_field=args.date_field or (
                "review_time" if args.initial else "last_update_time"
            ),
            store_ids=tuple(args.store_id) if args.store_id else None,
            max_pages=args.max_pages,
        )
    )
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
