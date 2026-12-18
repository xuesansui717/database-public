#!/usr/bin/env python3
"""同步领星买家之声列表并生成每日 NCX/VOC 快照。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
from datetime import date, datetime, time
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
    _finish_run,
    _integer,
    _source_context,
    _start_run,
    _text,
)
from sync_lingxing_returns import _execute_bulk_values, _persist_raw_page


ENDPOINT = "/basicOpen/customerService/voiceOfBuyer/list"
RESOURCE_CODE = "voice_of_buyer"
JOB_CODE = "lingxing_voice_of_buyer"
PAGE_SIZE = 200
HEALTH_VALUES = {"反馈不足", "极差", "不合格", "一般", "良好", "极好"}


def _decimal(value: Any) -> Decimal | None:
    if value in (None, "", "-"):
        return None
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None


def _ratio(value: Any) -> Decimal | None:
    """把来源比率统一成 0~1；兼容 0.12 与 12% 两种文本。"""
    if value in (None, "", "-"):
        return None
    text = str(value).strip()
    percent = text.endswith("%")
    if percent:
        text = text[:-1].strip()
    try:
        result = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result / Decimal("100") if percent else result


def _date(value: Any) -> date | None:
    if value in (None, "", "-"):
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _boolean(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (None, "", "-"):
        return None
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    return None


def _first_value(record: dict[str, Any], *names: str) -> Any:
    """兼容接口新旧字段名，同时保留数值 0 和布尔 false。"""
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return value
    return None


def _records(response: ApiResponse) -> list[dict[str, Any]]:
    if response.data is None:
        return []
    if not isinstance(response.data, list):
        raise TypeError(
            f"Expected list response from {ENDPOINT}, "
            f"got {type(response.data).__name__}"
        )
    return [record for record in response.data if isinstance(record, dict)]


def _source_record_id(record: dict[str, Any]) -> str:
    identity = (
        _text(record.get("sid")),
        _text(record.get("msku")),
        _text(record.get("asin")),
        _text(record.get("fnsku")),
    )
    digest = hashlib.sha256(orjson.dumps(identity)).hexdigest()[:40]
    return f"{identity[0] or 'unknown'}:{digest}"


def _payload_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(
        orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _source_updated_at(record: dict[str, Any]) -> datetime | None:
    event_date = _date(record.get("event_date"))
    if event_date is None:
        return None
    return datetime.combine(event_date, time.min, tzinfo=SHANGHAI)


def _prepare_page(records: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    """去重同页来源键，避免 PostgreSQL 一条 upsert 重复命中同一行。"""
    prepared: dict[str, tuple[Any, ...]] = {}
    for record in records:
        source_record_id = _source_record_id(record)
        prepared[source_record_id] = (
            source_record_id,
            record,
            None,
            _source_updated_at(record),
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
    for source_record_id, record, _, _, payload_hash in prepared:
        sid = _integer(record.get("sid"))
        if sid is None:
            # ODS 已保存；缺失店铺 ID 的记录无法进入结构化事实，质量异常另行登记。
            _record_raw_exception(
                connection,
                context,
                source_record_id,
                sync_run_id,
                "voc_sid_missing",
                "买家之声记录缺少店铺sid",
                record,
            )
            continue
        rows.append(
            (
                context.source_account_id,
                source_record_id,
                sid,
                _text(record.get("seller_name")),
                _text(record.get("country")),
                _text(record.get("image_url")),
                _text(record.get("asin")),
                _text(record.get("asin_url")),
                _text(record.get("title")),
                _text(record.get("msku")),
                _text(record.get("fnsku")),
                _text(record.get("fulfillment_channel")),
                _ratio(record.get("ncx_rate")),
                _integer(record.get("ncx_count")),
                _integer(record.get("order_count")),
                _text(record.get("most_common_return_reason_bucket")),
                _date(record.get("last_action_date")),
                _date(record.get("event_date")),
                _text(
                    _first_value(record, "pcx_health_text", "pxc_health_text")
                ),
                _text(record.get("product_name")),
                _text(record.get("sku")),
                _boolean(record.get("listing_exists")),
                _decimal(record.get("star_rating")),
                _text(_first_value(record, "return_badge", "returnBadge")),
                _ratio(_first_value(record, "return_rate", "returnRate")),
                raw_map[(source_record_id, payload_hash)],
                sync_run_id,
                Jsonb(record),
                True,
            )
        )
    _execute_bulk_values(
        connection,
        """
        INSERT INTO stg.lingxing_voice_of_buyer (
            source_account_id, source_record_id, sid, seller_name, country,
            image_url, asin, asin_url, title, msku, fnsku,
            fulfillment_channel, ncx_rate, ncx_count, order_count,
            most_common_return_reason_bucket, last_action_date, event_date,
            pcx_health_text, product_name, local_sku, listing_exists,
            star_rating, return_badge, return_rate, raw_id, sync_run_id,
            source_payload, is_current
        )
        """,
        rows,
        """
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET sid = EXCLUDED.sid,
            seller_name = EXCLUDED.seller_name,
            country = EXCLUDED.country,
            image_url = EXCLUDED.image_url,
            asin = EXCLUDED.asin,
            asin_url = EXCLUDED.asin_url,
            title = EXCLUDED.title,
            msku = EXCLUDED.msku,
            fnsku = EXCLUDED.fnsku,
            fulfillment_channel = EXCLUDED.fulfillment_channel,
            ncx_rate = EXCLUDED.ncx_rate,
            ncx_count = EXCLUDED.ncx_count,
            order_count = EXCLUDED.order_count,
            most_common_return_reason_bucket =
                EXCLUDED.most_common_return_reason_bucket,
            last_action_date = EXCLUDED.last_action_date,
            event_date = EXCLUDED.event_date,
            pcx_health_text = EXCLUDED.pcx_health_text,
            product_name = EXCLUDED.product_name,
            local_sku = EXCLUDED.local_sku,
            listing_exists = EXCLUDED.listing_exists,
            star_rating = EXCLUDED.star_rating,
            return_badge = EXCLUDED.return_badge,
            return_rate = EXCLUDED.return_rate,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now(),
            is_current = true
        """,
    )
    return inserted


def _record_raw_exception(
    connection,
    context: SourceContext,
    source_record_id: str,
    sync_run_id: int,
    code: str,
    message: str,
    record: dict[str, Any],
) -> None:
    connection.execute(
        """
        INSERT INTO meta.data_exception (
            exception_code, severity, source_account_id, resource_code,
            source_record_id, fingerprint, message, details, last_seen_at
        )
        VALUES (
            %s, 'error', %s, %s, %s,
            md5(%s || ':' || %s::text || ':' || %s),
            %s, %s, now()
        )
        ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
        DO UPDATE SET
            message = EXCLUDED.message,
            details = EXCLUDED.details,
            last_seen_at = now(),
            updated_at = now()
        """,
        (
            code,
            context.source_account_id,
            RESOURCE_CODE,
            source_record_id,
            code,
            context.source_account_id,
            source_record_id,
            message,
            Jsonb({"sync_run_id": sync_run_id, "record": record}),
        ),
    )


def _mark_current_rows(
    connection,
    context: SourceContext,
    sync_run_id: int,
    store_ids: tuple[int, ...] | None,
) -> None:
    query = """
        UPDATE stg.lingxing_voice_of_buyer
        SET is_current = (sync_run_id = %s)
        WHERE source_account_id = %s
    """
    params: list[Any] = [sync_run_id, context.source_account_id]
    if store_ids:
        query += " AND sid = ANY(%s)"
        params.append(list(store_ids))
    connection.execute(query, params)


def _refresh_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
    snapshot_date: date,
    *,
    replace_snapshot: bool,
    store_ids: tuple[int, ...] | None,
) -> int:
    cursor = connection.execute(
        """
        INSERT INTO dwd.fact_customer_experience_snapshot (
            source_account_id, source_record_id, snapshot_date,
            store_id, channel_listing_id, product_sku_id,
            sid, seller_name, country, asin, msku, fnsku, local_sku,
            title, product_name, image_url, asin_url, fulfillment_channel,
            ncx_rate, ncx_count, order_count,
            most_common_return_reason_bucket, last_action_date, event_date,
            pcx_health_text, listing_exists, star_rating, return_badge,
            return_rate, raw_id, sync_run_id, attributes
        )
        SELECT
            d.source_account_id,
            d.source_record_id,
            %s,
            sx.entity_id,
            cl.channel_listing_id,
            COALESCE(cl.product_sku_id, direct_sku.product_sku_id),
            d.sid,
            d.seller_name,
            d.country,
            d.asin,
            d.msku,
            d.fnsku,
            d.local_sku,
            d.title,
            d.product_name,
            d.image_url,
            d.asin_url,
            d.fulfillment_channel,
            d.ncx_rate,
            d.ncx_count,
            d.order_count,
            d.most_common_return_reason_bucket,
            d.last_action_date,
            d.event_date,
            d.pcx_health_text,
            d.listing_exists,
            d.star_rating,
            d.return_badge,
            d.return_rate,
            d.raw_id,
            d.sync_run_id,
            jsonb_build_object(
                'mapping_method', CASE
                    WHEN cl.product_sku_id IS NOT NULL THEN 'store_msku'
                    WHEN direct_sku.product_sku_id IS NOT NULL THEN 'local_sku'
                    ELSE 'unmapped'
                END,
                'sku_conflict', (
                    cl.product_sku_id IS NOT NULL
                    AND direct_sku.product_sku_id IS NOT NULL
                    AND cl.product_sku_id <> direct_sku.product_sku_id
                )
            )
        FROM stg.lingxing_voice_of_buyer AS d
        LEFT JOIN mdm.entity_xref AS sx
          ON sx.source_account_id = d.source_account_id
         AND sx.source_entity_type = 'store'
         AND sx.source_record_id = d.sid::text
         AND sx.is_current
        LEFT JOIN mdm.channel_listing AS cl
          ON cl.store_id = sx.entity_id
         AND cl.seller_sku = d.msku
        LEFT JOIN mdm.product_sku AS direct_sku
          ON direct_sku.business_sku = d.local_sku
        WHERE d.source_account_id = %s
          AND d.sync_run_id = %s
        ON CONFLICT (source_account_id, snapshot_date, source_record_id)
        DO UPDATE SET
            store_id = EXCLUDED.store_id,
            channel_listing_id = EXCLUDED.channel_listing_id,
            product_sku_id = EXCLUDED.product_sku_id,
            sid = EXCLUDED.sid,
            seller_name = EXCLUDED.seller_name,
            country = EXCLUDED.country,
            asin = EXCLUDED.asin,
            msku = EXCLUDED.msku,
            fnsku = EXCLUDED.fnsku,
            local_sku = EXCLUDED.local_sku,
            title = EXCLUDED.title,
            product_name = EXCLUDED.product_name,
            image_url = EXCLUDED.image_url,
            asin_url = EXCLUDED.asin_url,
            fulfillment_channel = EXCLUDED.fulfillment_channel,
            ncx_rate = EXCLUDED.ncx_rate,
            ncx_count = EXCLUDED.ncx_count,
            order_count = EXCLUDED.order_count,
            most_common_return_reason_bucket =
                EXCLUDED.most_common_return_reason_bucket,
            last_action_date = EXCLUDED.last_action_date,
            event_date = EXCLUDED.event_date,
            pcx_health_text = EXCLUDED.pcx_health_text,
            listing_exists = EXCLUDED.listing_exists,
            star_rating = EXCLUDED.star_rating,
            return_badge = EXCLUDED.return_badge,
            return_rate = EXCLUDED.return_rate,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            attributes = EXCLUDED.attributes,
            updated_at = now()
        """,
        (snapshot_date, context.source_account_id, sync_run_id),
    )
    touched = max(int(cursor.rowcount or 0), 0)
    if replace_snapshot:
        delete_sql = """
            DELETE FROM dwd.fact_customer_experience_snapshot
            WHERE source_account_id = %s
              AND snapshot_date = %s
              AND sync_run_id <> %s
        """
        params: list[Any] = [
            context.source_account_id,
            snapshot_date,
            sync_run_id,
        ]
        if store_ids:
            delete_sql += " AND sid = ANY(%s)"
            params.append(list(store_ids))
        connection.execute(delete_sql, params)
    return touched


def _refresh_exceptions(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> None:
    specs = (
        ("voc_msku_missing", "error", "买家之声记录缺少MSKU", "x.msku IS NULL"),
        ("voc_store_unmapped", "warn", "买家之声无法关联店铺", "x.store_id IS NULL"),
        (
            "voc_listing_unmapped",
            "warn",
            "买家之声无法按店铺+MSKU关联Listing",
            "x.channel_listing_id IS NULL",
        ),
        ("voc_sku_unmapped", "warn", "买家之声无法关联公司SKU", "x.product_sku_id IS NULL"),
        (
            "voc_ncx_rate_invalid",
            "error",
            "买家之声不满意率不在0~1范围",
            "x.ncx_rate IS NOT NULL AND (x.ncx_rate < 0 OR x.ncx_rate > 1)",
        ),
        (
            "voc_ncx_count_invalid",
            "error",
            "买家之声不满意订单数大于订单总数",
            "x.ncx_count IS NOT NULL AND x.order_count IS NOT NULL "
            "AND x.ncx_count > x.order_count",
        ),
        (
            "voc_ncx_rate_mismatch",
            "warn",
            "买家之声不满意率与订单计数不一致",
            "x.ncx_rate IS NOT NULL AND x.ncx_count IS NOT NULL "
            "AND x.order_count > 0 AND abs(x.ncx_rate - "
            "x.ncx_count::numeric / x.order_count) > 0.0002",
        ),
        (
            "voc_health_unknown",
            "warn",
            "买家之声满意度出现未知枚举值",
            "x.pcx_health_text IS NOT NULL AND x.pcx_health_text <> ALL(%s)",
        ),
    )
    for code, severity, message, predicate in specs:
        predicate_params: list[Any] = []
        if "%s" in predicate:
            predicate_params.append(sorted(HEALTH_VALUES))
        connection.execute(
            f"""
            INSERT INTO meta.data_exception (
                exception_code, severity, source_account_id, resource_code,
                source_record_id, entity_type, entity_id, fingerprint,
                message, details, last_seen_at
            )
            SELECT
                %s, %s, x.source_account_id, %s, x.source_record_id,
                'customer_experience_snapshot',
                x.customer_experience_snapshot_id,
                md5(%s || ':' || x.source_account_id::text || ':' ||
                    x.source_record_id),
                %s,
                jsonb_build_object(
                    'sid', x.sid,
                    'msku', x.msku,
                    'local_sku', x.local_sku,
                    'ncx_rate', x.ncx_rate,
                    'ncx_count', x.ncx_count,
                    'order_count', x.order_count,
                    'pcx_health_text', x.pcx_health_text,
                    'sync_run_id', x.sync_run_id
                ),
                now()
            FROM dwd.fact_customer_experience_snapshot AS x
            WHERE x.source_account_id = %s
              AND x.sync_run_id = %s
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
                *predicate_params,
            ),
        )


async def sync_voice_of_buyer(
    *,
    snapshot_date: date | None = None,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
) -> dict[str, int]:
    effective_date = snapshot_date or datetime.now(SHANGHAI).date()
    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            run_id = _start_run(
                connection,
                context,
                JOB_CODE,
                f"snapshot={effective_date}:stores="
                + (",".join(map(str, store_ids)) if store_ids else "all"),
            )
            connection.execute(
                """
                UPDATE meta.sync_run
                SET details = details || jsonb_build_object(
                    'snapshot_date', %s,
                    'mode', 'full_snapshot',
                    'page_size', %s,
                    'store_filter', %s::jsonb
                )
                WHERE sync_run_id = %s
                """,
                (
                    effective_date,
                    PAGE_SIZE,
                    Jsonb(list(store_ids) if store_ids else []),
                    run_id,
                ),
            )
            connection.commit()
            try:
                offset = 0
                page = 0
                source_total: int | None = None
                observed_sids: set[int] = set()
                while True:
                    body: dict[str, Any] = {
                        "offset": offset,
                        "length": PAGE_SIZE,
                    }
                    if store_ids:
                        body["sids"] = list(store_ids)
                    response = await api.request("POST", ENDPOINT, body=body)
                    stats.request_count += 1
                    page += 1
                    records = _records(response)
                    source_total = response.total
                    observed_sids.update(
                        sid
                        for sid in (_integer(row.get("sid")) for row in records)
                        if sid is not None
                    )
                    inserted = _persist_page(
                        connection, context, records, run_id
                    )
                    stats.rows_read += len(records)
                    stats.rows_inserted += inserted
                    stats.rows_skipped += len(records) - inserted
                    connection.execute(
                        """
                        UPDATE meta.sync_run
                        SET rows_read = %s, rows_inserted = %s,
                            rows_skipped = %s, request_count = %s
                        WHERE sync_run_id = %s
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
                            f"voice_of_buyer page={page} offset={offset} "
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

                if stats.rows_read == 0:
                    raise RuntimeError("Voice of Buyer API returned zero rows")
                complete = max_pages is None
                if complete:
                    _mark_current_rows(
                        connection, context, run_id, store_ids
                    )
                dwd_rows = _refresh_dwd(
                    connection,
                    context,
                    run_id,
                    effective_date,
                    replace_snapshot=complete,
                    store_ids=store_ids,
                )
                _refresh_exceptions(connection, context, run_id)
                quality = connection.execute(
                    """
                    SELECT
                        count(*),
                        count(store_id),
                        count(channel_listing_id),
                        count(product_sku_id),
                        count(*) FILTER (
                            WHERE ncx_rate IS NOT NULL
                              AND (ncx_rate < 0 OR ncx_rate > 1)
                        ),
                        count(*) FILTER (
                            WHERE ncx_count IS NOT NULL
                              AND order_count IS NOT NULL
                              AND ncx_count > order_count
                        )
                    FROM dwd.fact_customer_experience_snapshot
                    WHERE source_account_id = %s AND sync_run_id = %s
                    """,
                    (context.source_account_id, run_id),
                ).fetchone()
                connection.execute(
                    """
                    UPDATE meta.sync_run
                    SET details = details || jsonb_build_object(
                        'source_total', %s,
                        'observed_store_count', %s,
                        'observed_sids', %s::jsonb,
                        'dwd_rows', %s,
                        'store_mapped_rows', %s,
                        'listing_mapped_rows', %s,
                        'sku_mapped_rows', %s,
                        'invalid_ncx_rate_rows', %s,
                        'invalid_ncx_count_rows', %s,
                        'complete_snapshot', %s
                    )
                    WHERE sync_run_id = %s
                    """,
                    (
                        source_total,
                        len(observed_sids),
                        Jsonb(sorted(observed_sids)),
                        dwd_rows,
                        quality[1],
                        quality[2],
                        quality[3],
                        quality[4],
                        quality[5],
                        complete,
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
            return {
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                "source_total": source_total or 0,
                "stores": len(observed_sids),
                "dwd_rows": dwd_rows,
                "store_mapped": int(quality[1]),
                "listing_mapped": int(quality[2]),
                "sku_mapped": int(quality[3]),
            }
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="同步领星买家之声每日快照")
    parser.add_argument("--snapshot-date", help="快照日期 YYYY-MM-DD")
    parser.add_argument("--store-id", type=int, action="append")
    parser.add_argument("--max-pages", type=int)
    args = parser.parse_args()
    result = asyncio.run(
        sync_voice_of_buyer(
            snapshot_date=(
                date.fromisoformat(args.snapshot_date)
                if args.snapshot_date
                else None
            ),
            store_ids=tuple(args.store_id) if args.store_id else None,
            max_pages=args.max_pages,
        )
    )
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
