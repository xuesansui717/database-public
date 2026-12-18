#!/usr/bin/env python3
"""同步领星店铺/子ASIN/MSKU每日销量。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

import orjson
from psycopg.types.json import Jsonb

from check_connection import database_connection
from lingxing_sdk import LingxingClient
from sync_lingxing_catalog import (
    RateLimitedLingxingClient,
    SourceContext,
    SyncStats,
    _finish_run,
    _records,
    _source_context,
    _start_run,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")
ENDPOINT = "/erp/sc/data/sales_report/sales"


def _integer(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _sales_date(record: dict[str, Any]) -> date:
    value = str(record.get("r_date") or "").strip()
    if not value:
        raise ValueError("sales record is missing r_date")
    return datetime.strptime(value, "%Y-%m-%d").date()


def _source_record_id(record: dict[str, Any], sid: int) -> str:
    return ":".join(
        (
            str(sid),
            _sales_date(record).isoformat(),
            str(record.get("seller_sku") or ""),
            str(record.get("asin") or "").strip(),
            str(record.get("currency_code") or ""),
        )
    )


def _payload_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(
        orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _persist_record(
    connection,
    context: SourceContext,
    sid: int,
    record: dict[str, Any],
    sync_run_id: int,
) -> bool:
    record = {**record, "sid": sid}
    source_record_id = _source_record_id(record, sid)
    payload_hash = _payload_hash(record)
    raw_row = connection.execute(
        """
        INSERT INTO ods.source_api_raw (
            source_system_id, source_account_id, resource_code,
            source_record_id, payload, payload_hash, sync_run_id
        )
        VALUES (%s, %s, 'sales_daily', %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        RETURNING raw_id
        """,
        (
            context.source_system_id,
            context.source_account_id,
            source_record_id,
            Jsonb(record),
            payload_hash,
            sync_run_id,
        ),
    ).fetchone()
    inserted = raw_row is not None
    if raw_row is None:
        raw_row = connection.execute(
            """
            SELECT raw_id
            FROM ods.source_api_raw
            WHERE source_account_id = %s
              AND resource_code = 'sales_daily'
              AND source_record_id = %s
              AND source_record_version = ''
              AND payload_hash = %s
            """,
            (context.source_account_id, source_record_id, payload_hash),
        ).fetchone()
    if raw_row is None:
        raise RuntimeError(f"raw id lookup failed for sales_daily:{source_record_id}")
    raw_id = int(raw_row[0])

    seller_sku = str(record.get("seller_sku") or "").strip()
    if not seller_sku:
        raise ValueError(f"sales record is missing seller_sku: {source_record_id}")
    asin = str(record.get("asin") or "").strip()
    currency_code = str(record.get("currency_code") or "").strip().upper()
    connection.execute(
        """
        INSERT INTO stg.lingxing_sales_daily (
            source_account_id, sid, sales_date, seller_sku, asin,
            product_name, currency_code, order_item_count, units_sold,
            sales_amount, raw_id, sync_run_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (
            source_account_id, sid, sales_date, seller_sku, asin, currency_code
        ) DO UPDATE
        SET product_name = EXCLUDED.product_name,
            order_item_count = EXCLUDED.order_item_count,
            units_sold = EXCLUDED.units_sold,
            sales_amount = EXCLUDED.sales_amount,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now()
        """,
        (
            context.source_account_id,
            sid,
            _sales_date(record),
            seller_sku,
            asin,
            str(record.get("product_name") or "").strip() or None,
            currency_code,
            _integer(record.get("order_items")),
            _integer(record.get("volume")),
            _decimal(record.get("amount")),
            raw_id,
            sync_run_id,
        ),
    )
    return inserted


def _refresh_dws(
    connection,
    context: SourceContext,
    start_date: date,
    end_date: date,
) -> int:
    connection.execute(
        """
        INSERT INTO dws.msku_sales_daily (
            sales_date, store_id, channel_listing_id, product_sku_id,
            msku, asin, currency_code, order_item_count, units_sold,
            sales_amount, source_account_id, raw_id, sync_run_id
        )
        SELECT
            d.sales_date,
            sx.entity_id,
            cl.channel_listing_id,
            cl.product_sku_id,
            d.seller_sku,
            COALESCE(d.asin, ''),
            d.currency_code,
            COALESCE(d.order_item_count, 0),
            COALESCE(d.units_sold, 0),
            COALESCE(d.sales_amount, 0),
            d.source_account_id,
            d.raw_id,
            d.sync_run_id
        FROM stg.lingxing_sales_daily AS d
        JOIN mdm.entity_xref AS sx
          ON sx.source_account_id = d.source_account_id
         AND sx.source_entity_type = 'store'
         AND sx.source_record_id = d.sid::text
         AND sx.is_current
        LEFT JOIN LATERAL (
            SELECT cl.channel_listing_id, cl.product_sku_id
            FROM mdm.channel_listing AS cl
            WHERE cl.store_id = sx.entity_id
              AND cl.seller_sku = d.seller_sku
            ORDER BY
                CASE
                    WHEN COALESCE(cl.asin, '') = COALESCE(d.asin, '') THEN 0
                    ELSE 1
                END,
                CASE WHEN COALESCE(cl.status, 'unknown') = 'deleted'
                    THEN 1 ELSE 0 END,
                cl.channel_listing_id DESC
            LIMIT 1
        ) AS cl ON true
        WHERE d.source_account_id = %s
          AND d.sales_date BETWEEN %s AND %s
          AND NULLIF(d.currency_code, '') IS NOT NULL
        ON CONFLICT (sales_date, store_id, msku, asin, currency_code) DO UPDATE
        SET channel_listing_id = EXCLUDED.channel_listing_id,
            product_sku_id = EXCLUDED.product_sku_id,
            asin = EXCLUDED.asin,
            order_item_count = EXCLUDED.order_item_count,
            units_sold = EXCLUDED.units_sold,
            sales_amount = EXCLUDED.sales_amount,
            source_account_id = EXCLUDED.source_account_id,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            calculated_at = now()
        """,
        (context.source_account_id, start_date, end_date),
    )
    return connection.execute(
        """
        SELECT COUNT(*)
        FROM dws.msku_sales_daily
        WHERE source_account_id = %s
          AND sales_date BETWEEN %s AND %s
        """,
        (context.source_account_id, start_date, end_date),
    ).fetchone()[0]


async def sync_sales(
    start_date: date,
    end_date: date,
    *,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
) -> dict[str, int]:
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")

    client = LingxingClient()
    api = RateLimitedLingxingClient(client, minimum_interval=0.22)
    stats = SyncStats()
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            query = """
                SELECT sid, store_name
                FROM stg.lingxing_store
                WHERE source_account_id = %s
                  AND COALESCE(status, 1) <> 0
            """
            params: list[Any] = [context.source_account_id]
            if store_ids:
                query += " AND sid = ANY(%s)"
                params.append(list(store_ids))
            query += " ORDER BY sid"
            stores = connection.execute(query, params).fetchall()
            if not stores:
                raise RuntimeError("No active stores found for sales sync")

            run_id = _start_run(
                connection,
                context,
                "lingxing_sales_daily",
                f"{start_date}:{end_date}",
            )
            connection.execute(
                """
                UPDATE meta.sync_run
                SET window_start = %s::date::timestamptz,
                    window_end = (%s::date + 1)::timestamptz,
                    details = details || jsonb_build_object(
                        'date_semantics', 'marketplace_local',
                        'store_count', %s
                    )
                WHERE sync_run_id = %s
                """,
                (start_date, end_date, len(stores), run_id),
            )
            connection.commit()

            try:
                for sid, store_name in stores:
                    offset = 0
                    page = 0
                    while True:
                        page += 1
                        response = await api.request(
                            "POST",
                            ENDPOINT,
                            body={
                                "sid": int(sid),
                                "start_date": start_date.isoformat(),
                                "end_date": end_date.isoformat(),
                                "offset": offset,
                                "length": 1000,
                            },
                        )
                        stats.request_count += 1
                        records = _records(response, ENDPOINT)
                        for record in records:
                            inserted = _persist_record(
                                connection, context, int(sid), record, run_id
                            )
                            stats.rows_read += 1
                            stats.rows_inserted += int(inserted)
                            stats.rows_skipped += int(not inserted)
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
                        offset += len(records)
                        print(
                            f"sales store={store_name} sid={sid} "
                            f"page={page} rows={len(records)}",
                            flush=True,
                        )
                        if not records or len(records) < 1000:
                            break
                        if response.total is not None and offset >= response.total:
                            break
                        if max_pages is not None and page >= max_pages:
                            break

                dws_rows = _refresh_dws(
                    connection, context, start_date, end_date
                )
                connection.commit()
            except Exception as error:
                connection.rollback()
                _finish_run(connection, run_id, "failed", stats, str(error))
                raise

            _finish_run(connection, run_id, "success", stats)
            return {
                "stores": len(stores),
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                "dws_rows": dws_rows,
            }
    finally:
        await client.close()


def default_window(lookback_days: int = 7) -> tuple[date, date]:
    end_date = datetime.now(SHANGHAI).date() - timedelta(days=1)
    return end_date - timedelta(days=lookback_days - 1), end_date


def main() -> None:
    default_start, default_end = default_window()
    parser = argparse.ArgumentParser(description="同步领星MSKU每日销量")
    parser.add_argument("--start-date", default=default_start.isoformat())
    parser.add_argument("--end-date", default=default_end.isoformat())
    parser.add_argument("--store-id", type=int, action="append")
    parser.add_argument("--max-pages", type=int)
    args = parser.parse_args()
    result = asyncio.run(
        sync_sales(
            date.fromisoformat(args.start_date),
            date.fromisoformat(args.end_date),
            store_ids=tuple(args.store_id) if args.store_id else None,
            max_pages=args.max_pages,
        )
    )
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
