#!/usr/bin/env python3
"""同步领星FBA订单商品和FBA退货事件，供AI退货分析使用。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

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
from sync_checkpoints import (
    PendingCheckpoint,
    date_checkpoint_window,
)


ORDER_ENDPOINT = "/erp/sc/data/mws_report/fbaOrders"
RETURN_ENDPOINT = "/erp/sc/data/mws_report/refundOrders"
ORDER_RESOURCE = "fba_order_item"
RETURN_RESOURCE = "fba_return"
ORDER_JOB = "lingxing_fba_order_item"
RETURN_JOB = "lingxing_fba_return"
PAGE_SIZE = 1000
INITIAL_BACKFILL_DAYS = 365
ORDER_LOOKBACK_DAYS = 14
RETURN_UPDATE_LOOKBACK_DAYS = 7
INCREMENTAL_CHECKPOINT_LOOKBACK_DAYS = 2
RECONCILE_LOOKBACK_DAYS = 30


@dataclass(frozen=True)
class ResourceSpec:
    code: str
    job_code: str
    endpoint: str
    date_type: int
    incremental_date_type: int
    source_record_id: Callable[[int, dict[str, Any]], str]
    persist_stg: Callable[..., bool]


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _date(value: Any) -> date | None:
    if value in (None, "", "-"):
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _payload_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(
        orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _records(response: ApiResponse, endpoint: str) -> list[dict[str, Any]]:
    if response.data is None:
        return []
    if not isinstance(response.data, list):
        raise TypeError(
            f"Expected list response from {endpoint}, "
            f"got {type(response.data).__name__}"
        )
    return [record for record in response.data if isinstance(record, dict)]


def _order_source_record_id(sid: int, record: dict[str, Any]) -> str:
    identity = (
        sid,
        _text(record.get("amazon_order_id")),
        _text(record.get("amazon_order_item_id")),
        _text(record.get("shipment_id")),
        _text(record.get("shipment_item_id")),
        _text(record.get("sku")),
    )
    digest = hashlib.sha256(
        orjson.dumps(identity, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()[:40]
    return f"{sid}:{digest}"


def _return_source_record_id(sid: int, record: dict[str, Any]) -> str:
    license_plate_number = _text(record.get("license_plate_number"))
    if license_plate_number:
        identity = (
            sid,
            _text(record.get("order_id")),
            license_plate_number,
        )
        digest = hashlib.sha256(
            orjson.dumps(identity, option=orjson.OPT_SORT_KEYS)
        ).hexdigest()[:40]
        return f"{sid}:{digest}"
    identity = (
        sid,
        _text(record.get("order_id")),
        _text(record.get("sku")),
        _text(record.get("fnsku")),
        _text(record.get("return_date")),
    )
    digest = hashlib.sha256(
        orjson.dumps(identity, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()[:40]
    return f"{sid}:{digest}"


def _insert_raw(
    connection,
    context: SourceContext,
    resource_code: str,
    source_record_id: str,
    record: dict[str, Any],
    sync_run_id: int,
    *,
    source_created_at: datetime | None = None,
    source_updated_at: datetime | None = None,
) -> tuple[int, bool]:
    payload_hash = _payload_hash(record)
    row = connection.execute(
        """
        INSERT INTO ods.source_api_raw (
            source_system_id, source_account_id, resource_code,
            source_record_id, source_created_at, source_updated_at,
            payload, payload_hash, sync_run_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        RETURNING raw_id
        """,
        (
            context.source_system_id,
            context.source_account_id,
            resource_code,
            source_record_id,
            source_created_at,
            source_updated_at,
            Jsonb(record),
            payload_hash,
            sync_run_id,
        ),
    ).fetchone()
    inserted = row is not None
    if row is None:
        row = connection.execute(
            """
            SELECT raw_id
            FROM ods.source_api_raw
            WHERE source_account_id = %s
              AND resource_code = %s
              AND source_record_id = %s
              AND source_record_version = ''
              AND payload_hash = %s
            """,
            (
                context.source_account_id,
                resource_code,
                source_record_id,
                payload_hash,
            ),
        ).fetchone()
    if row is None:
        raise RuntimeError(
            f"raw id lookup failed for {resource_code}:{source_record_id}"
        )
    return int(row[0]), inserted


def _execute_bulk_values(
    connection,
    insert_sql: str,
    rows: list[tuple[Any, ...]],
    conflict_sql: str,
) -> int:
    """用单条多 VALUES SQL 写入一个 API 分页。

    每页最多 1000 条；订单最宽 31 列，参数数低于 PostgreSQL
    协议上限。这样可以把原来每行多次网络往返收口为每页数次。
    """
    if not rows:
        return 0
    width = len(rows[0])
    if any(len(row) != width for row in rows):
        raise ValueError("bulk rows have inconsistent widths")
    row_placeholder = "(" + ", ".join(["%s"] * width) + ")"
    values_sql = ", ".join([row_placeholder] * len(rows))
    params = [value for row in rows for value in row]
    cursor = connection.execute(
        f"{insert_sql} VALUES {values_sql} {conflict_sql}",
        params,
    )
    return max(int(cursor.rowcount or 0), 0)


def _persist_raw_page(
    connection,
    context: SourceContext,
    resource_code: str,
    prepared: list[
        tuple[
            str,
            dict[str, Any],
            datetime | None,
            datetime | None,
            str,
        ]
    ],
    sync_run_id: int,
) -> tuple[dict[tuple[str, str], int], int]:
    raw_rows = [
        (
            context.source_system_id,
            context.source_account_id,
            resource_code,
            source_record_id,
            source_created_at,
            source_updated_at,
            Jsonb(record),
            payload_hash,
            sync_run_id,
        )
        for (
            source_record_id,
            record,
            source_created_at,
            source_updated_at,
            payload_hash,
        ) in prepared
    ]
    inserted = _execute_bulk_values(
        connection,
        """
        INSERT INTO ods.source_api_raw (
            source_system_id, source_account_id, resource_code,
            source_record_id, source_created_at, source_updated_at,
            payload, payload_hash, sync_run_id
        )
        """,
        raw_rows,
        "ON CONFLICT DO NOTHING",
    )
    source_record_ids = sorted({item[0] for item in prepared})
    raw_map = {
        (str(source_record_id), str(payload_hash)): int(raw_id)
        for source_record_id, payload_hash, raw_id in connection.execute(
            """
            SELECT source_record_id, payload_hash, raw_id
            FROM ods.source_api_raw
            WHERE source_account_id = %s
              AND resource_code = %s
              AND source_record_version = ''
              AND source_record_id = ANY(%s)
            """,
            (
                context.source_account_id,
                resource_code,
                source_record_ids,
            ),
        ).fetchall()
    }
    missing = [
        (source_record_id, payload_hash)
        for source_record_id, _, _, _, payload_hash in prepared
        if (source_record_id, payload_hash) not in raw_map
    ]
    if missing:
        raise RuntimeError(
            f"raw id lookup failed for {resource_code}: {missing[0][0]}"
        )
    return raw_map, inserted


def _persist_order(
    connection,
    context: SourceContext,
    sid: int,
    record: dict[str, Any],
    sync_run_id: int,
) -> bool:
    record = {**record, "sid": sid}
    source_record_id = _order_source_record_id(sid, record)
    purchase_at = _datetime(record.get("purchase_date"))
    reporting_at = _datetime(record.get("reporting_date"))
    raw_id, inserted = _insert_raw(
        connection,
        context,
        ORDER_RESOURCE,
        source_record_id,
        record,
        sync_run_id,
        source_created_at=purchase_at,
        source_updated_at=reporting_at,
    )
    msku = _text(record.get("sku"))
    if not msku:
        raise ValueError(f"FBA order item is missing sku: {source_record_id}")
    connection.execute(
        """
        INSERT INTO stg.lingxing_fba_order_item (
            source_account_id, source_record_id, sid, amazon_order_id,
            amazon_order_item_id, shipment_id, shipment_item_id, msku,
            product_name, purchase_at, payment_at, shipment_at, reporting_at,
            estimated_arrival_at, quantity_shipped, currency_code, item_price,
            item_tax, shipping_price, shipping_tax, gift_wrap_price,
            gift_wrap_tax, item_promotion_discount,
            shipping_promotion_discount, fulfillment_channel,
            ship_service_level, carrier, tracking_number, raw_id, sync_run_id,
            last_seen_at
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()
        )
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET amazon_order_id = EXCLUDED.amazon_order_id,
            amazon_order_item_id = EXCLUDED.amazon_order_item_id,
            shipment_id = EXCLUDED.shipment_id,
            shipment_item_id = EXCLUDED.shipment_item_id,
            msku = EXCLUDED.msku,
            product_name = EXCLUDED.product_name,
            purchase_at = EXCLUDED.purchase_at,
            payment_at = EXCLUDED.payment_at,
            shipment_at = EXCLUDED.shipment_at,
            reporting_at = EXCLUDED.reporting_at,
            estimated_arrival_at = EXCLUDED.estimated_arrival_at,
            quantity_shipped = EXCLUDED.quantity_shipped,
            currency_code = EXCLUDED.currency_code,
            item_price = EXCLUDED.item_price,
            item_tax = EXCLUDED.item_tax,
            shipping_price = EXCLUDED.shipping_price,
            shipping_tax = EXCLUDED.shipping_tax,
            gift_wrap_price = EXCLUDED.gift_wrap_price,
            gift_wrap_tax = EXCLUDED.gift_wrap_tax,
            item_promotion_discount = EXCLUDED.item_promotion_discount,
            shipping_promotion_discount = EXCLUDED.shipping_promotion_discount,
            fulfillment_channel = EXCLUDED.fulfillment_channel,
            ship_service_level = EXCLUDED.ship_service_level,
            carrier = EXCLUDED.carrier,
            tracking_number = EXCLUDED.tracking_number,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now()
        """,
        (
            context.source_account_id,
            source_record_id,
            sid,
            _text(record.get("amazon_order_id")),
            _text(record.get("amazon_order_item_id")),
            _text(record.get("shipment_id")),
            _text(record.get("shipment_item_id")),
            msku,
            _text(record.get("product_name")),
            purchase_at,
            _datetime(record.get("payments_date")),
            _datetime(record.get("shipment_date")),
            reporting_at,
            _datetime(record.get("estimated_arrival_date")),
            _integer(record.get("quantity_shipped")),
            (_text(record.get("currency")) or "").upper() or None,
            _decimal(record.get("item_price")),
            _decimal(record.get("item_tax")),
            _decimal(record.get("shipping_price")),
            _decimal(record.get("shipping_tax")),
            _decimal(record.get("gift_wrap_price")),
            _decimal(record.get("gift_wrap_tax")),
            _decimal(record.get("item_promotion_discount")),
            _decimal(record.get("ship_promotion_discount")),
            _text(record.get("fulfillment_channel")),
            _text(record.get("ship_service_level")),
            _text(record.get("carrier")),
            _text(record.get("tracking_number")),
            raw_id,
            sync_run_id,
        ),
    )
    return inserted


def _persist_return(
    connection,
    context: SourceContext,
    sid: int,
    record: dict[str, Any],
    sync_run_id: int,
) -> bool:
    effective_sid = _integer(record.get("sid")) or sid
    record = {**record, "sid": effective_sid}
    source_record_id = _return_source_record_id(effective_sid, record)
    return_at = _datetime(record.get("return_date"))
    source_updated_at = _datetime(record.get("gmt_modified"), SHANGHAI)
    raw_id, inserted = _insert_raw(
        connection,
        context,
        RETURN_RESOURCE,
        source_record_id,
        record,
        sync_run_id,
        source_created_at=return_at,
        source_updated_at=source_updated_at,
    )
    msku = _text(record.get("sku"))
    if not msku:
        raise ValueError(f"FBA return is missing sku: {source_record_id}")
    tags = record.get("tag") if isinstance(record.get("tag"), list) else []
    connection.execute(
        """
        INSERT INTO stg.lingxing_fba_return (
            source_account_id, source_record_id, sid, amazon_order_id, msku,
            local_sku, asin, fnsku, product_name, quantity, return_at,
            return_local_date, purchase_at, purchase_local_date,
            source_updated_at, fulfillment_center_id, detailed_disposition,
            return_reason, return_status, license_plate_number,
            customer_comment, remark, tags, raw_id, sync_run_id,
            last_seen_at
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, now()
        )
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET amazon_order_id = EXCLUDED.amazon_order_id,
            msku = EXCLUDED.msku,
            local_sku = EXCLUDED.local_sku,
            asin = EXCLUDED.asin,
            fnsku = EXCLUDED.fnsku,
            product_name = EXCLUDED.product_name,
            quantity = EXCLUDED.quantity,
            return_at = EXCLUDED.return_at,
            return_local_date = EXCLUDED.return_local_date,
            purchase_at = EXCLUDED.purchase_at,
            purchase_local_date = EXCLUDED.purchase_local_date,
            source_updated_at = EXCLUDED.source_updated_at,
            fulfillment_center_id = EXCLUDED.fulfillment_center_id,
            detailed_disposition = EXCLUDED.detailed_disposition,
            return_reason = EXCLUDED.return_reason,
            return_status = EXCLUDED.return_status,
            license_plate_number = EXCLUDED.license_plate_number,
            customer_comment = EXCLUDED.customer_comment,
            remark = EXCLUDED.remark,
            tags = EXCLUDED.tags,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now()
        """,
        (
            context.source_account_id,
            source_record_id,
            effective_sid,
            _text(record.get("order_id")),
            msku,
            _text(record.get("local_sku")),
            _text(record.get("asin")),
            _text(record.get("fnsku")),
            _text(record.get("product_name")),
            _integer(record.get("quantity")),
            return_at,
            _date(record.get("return_date_locale")),
            _datetime(record.get("purchase_date")),
            _date(record.get("purchase_date_locale")),
            source_updated_at,
            _text(record.get("fulfillment_center_id")),
            _text(record.get("detailed_disposition")),
            _text(record.get("reason")),
            _text(record.get("status")),
            _text(record.get("license_plate_number")),
            _text(record.get("customer_comments")),
            _text(record.get("remark")),
            Jsonb(tags),
            raw_id,
            sync_run_id,
        ),
    )
    return inserted


def _persist_order_page(
    connection,
    context: SourceContext,
    sid: int,
    records: list[dict[str, Any]],
    sync_run_id: int,
) -> int:
    prepared = []
    for source in records:
        record = {**source, "sid": sid}
        source_record_id = _order_source_record_id(sid, record)
        prepared.append(
            (
                source_record_id,
                record,
                _datetime(record.get("purchase_date")),
                _datetime(record.get("reporting_date")),
                _payload_hash(record),
            )
        )
    raw_map, inserted = _persist_raw_page(
        connection,
        context,
        ORDER_RESOURCE,
        prepared,
        sync_run_id,
    )

    # 同一业务键在分页中若重复，STG 取最后一条；ODS 仍保留全部版本。
    latest = {item[0]: item for item in prepared}
    stg_rows: list[tuple[Any, ...]] = []
    for source_record_id, record, _, _, payload_hash in latest.values():
        msku = _text(record.get("sku"))
        if not msku:
            raise ValueError(
                f"FBA order item is missing sku: {source_record_id}"
            )
        stg_rows.append(
            (
                context.source_account_id,
                source_record_id,
                sid,
                _text(record.get("amazon_order_id")),
                _text(record.get("amazon_order_item_id")),
                _text(record.get("shipment_id")),
                _text(record.get("shipment_item_id")),
                msku,
                _text(record.get("product_name")),
                _datetime(record.get("purchase_date")),
                _datetime(record.get("payments_date")),
                _datetime(record.get("shipment_date")),
                _datetime(record.get("reporting_date")),
                _datetime(record.get("estimated_arrival_date")),
                _integer(record.get("quantity_shipped")),
                (_text(record.get("currency")) or "").upper() or None,
                _decimal(record.get("item_price")),
                _decimal(record.get("item_tax")),
                _decimal(record.get("shipping_price")),
                _decimal(record.get("shipping_tax")),
                _decimal(record.get("gift_wrap_price")),
                _decimal(record.get("gift_wrap_tax")),
                _decimal(record.get("item_promotion_discount")),
                _decimal(record.get("ship_promotion_discount")),
                _text(record.get("fulfillment_channel")),
                _text(record.get("ship_service_level")),
                _text(record.get("carrier")),
                _text(record.get("tracking_number")),
                raw_map[(source_record_id, payload_hash)],
                sync_run_id,
            )
        )
    _execute_bulk_values(
        connection,
        """
        INSERT INTO stg.lingxing_fba_order_item (
            source_account_id, source_record_id, sid, amazon_order_id,
            amazon_order_item_id, shipment_id, shipment_item_id, msku,
            product_name, purchase_at, payment_at, shipment_at, reporting_at,
            estimated_arrival_at, quantity_shipped, currency_code, item_price,
            item_tax, shipping_price, shipping_tax, gift_wrap_price,
            gift_wrap_tax, item_promotion_discount,
            shipping_promotion_discount, fulfillment_channel,
            ship_service_level, carrier, tracking_number, raw_id, sync_run_id
        )
        """,
        stg_rows,
        """
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET amazon_order_id = EXCLUDED.amazon_order_id,
            amazon_order_item_id = EXCLUDED.amazon_order_item_id,
            shipment_id = EXCLUDED.shipment_id,
            shipment_item_id = EXCLUDED.shipment_item_id,
            msku = EXCLUDED.msku,
            product_name = EXCLUDED.product_name,
            purchase_at = EXCLUDED.purchase_at,
            payment_at = EXCLUDED.payment_at,
            shipment_at = EXCLUDED.shipment_at,
            reporting_at = EXCLUDED.reporting_at,
            estimated_arrival_at = EXCLUDED.estimated_arrival_at,
            quantity_shipped = EXCLUDED.quantity_shipped,
            currency_code = EXCLUDED.currency_code,
            item_price = EXCLUDED.item_price,
            item_tax = EXCLUDED.item_tax,
            shipping_price = EXCLUDED.shipping_price,
            shipping_tax = EXCLUDED.shipping_tax,
            gift_wrap_price = EXCLUDED.gift_wrap_price,
            gift_wrap_tax = EXCLUDED.gift_wrap_tax,
            item_promotion_discount = EXCLUDED.item_promotion_discount,
            shipping_promotion_discount = EXCLUDED.shipping_promotion_discount,
            fulfillment_channel = EXCLUDED.fulfillment_channel,
            ship_service_level = EXCLUDED.ship_service_level,
            carrier = EXCLUDED.carrier,
            tracking_number = EXCLUDED.tracking_number,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now()
        """,
    )
    return inserted


def _persist_return_page(
    connection,
    context: SourceContext,
    sid: int,
    records: list[dict[str, Any]],
    sync_run_id: int,
) -> int:
    prepared = []
    for source in records:
        effective_sid = _integer(source.get("sid")) or sid
        record = {**source, "sid": effective_sid}
        source_record_id = _return_source_record_id(effective_sid, record)
        prepared.append(
            (
                source_record_id,
                record,
                _datetime(record.get("return_date")),
                _datetime(record.get("gmt_modified"), SHANGHAI),
                _payload_hash(record),
            )
        )
    raw_map, inserted = _persist_raw_page(
        connection,
        context,
        RETURN_RESOURCE,
        prepared,
        sync_run_id,
    )

    latest = {item[0]: item for item in prepared}
    stg_rows: list[tuple[Any, ...]] = []
    for source_record_id, record, _, _, payload_hash in latest.values():
        msku = _text(record.get("sku"))
        if not msku:
            raise ValueError(f"FBA return is missing sku: {source_record_id}")
        tags = record.get("tag") if isinstance(record.get("tag"), list) else []
        stg_rows.append(
            (
                context.source_account_id,
                source_record_id,
                _integer(record.get("sid")) or sid,
                _text(record.get("order_id")),
                msku,
                _text(record.get("local_sku")),
                _text(record.get("asin")),
                _text(record.get("fnsku")),
                _text(record.get("product_name")),
                _integer(record.get("quantity")),
                _datetime(record.get("return_date")),
                _date(record.get("return_date_locale")),
                _datetime(record.get("purchase_date")),
                _date(record.get("purchase_date_locale")),
                _datetime(record.get("gmt_modified"), SHANGHAI),
                _text(record.get("fulfillment_center_id")),
                _text(record.get("detailed_disposition")),
                _text(record.get("reason")),
                _text(record.get("status")),
                _text(record.get("license_plate_number")),
                _text(record.get("customer_comments")),
                _text(record.get("remark")),
                Jsonb(tags),
                raw_map[(source_record_id, payload_hash)],
                sync_run_id,
            )
        )
    _execute_bulk_values(
        connection,
        """
        INSERT INTO stg.lingxing_fba_return (
            source_account_id, source_record_id, sid, amazon_order_id, msku,
            local_sku, asin, fnsku, product_name, quantity, return_at,
            return_local_date, purchase_at, purchase_local_date,
            source_updated_at, fulfillment_center_id, detailed_disposition,
            return_reason, return_status, license_plate_number,
            customer_comment, remark, tags, raw_id, sync_run_id
        )
        """,
        stg_rows,
        """
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET amazon_order_id = EXCLUDED.amazon_order_id,
            msku = EXCLUDED.msku,
            local_sku = EXCLUDED.local_sku,
            asin = EXCLUDED.asin,
            fnsku = EXCLUDED.fnsku,
            product_name = EXCLUDED.product_name,
            quantity = EXCLUDED.quantity,
            return_at = EXCLUDED.return_at,
            return_local_date = EXCLUDED.return_local_date,
            purchase_at = EXCLUDED.purchase_at,
            purchase_local_date = EXCLUDED.purchase_local_date,
            source_updated_at = EXCLUDED.source_updated_at,
            fulfillment_center_id = EXCLUDED.fulfillment_center_id,
            detailed_disposition = EXCLUDED.detailed_disposition,
            return_reason = EXCLUDED.return_reason,
            return_status = EXCLUDED.return_status,
            license_plate_number = EXCLUDED.license_plate_number,
            customer_comment = EXCLUDED.customer_comment,
            remark = EXCLUDED.remark,
            tags = EXCLUDED.tags,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now()
        """,
    )
    return inserted


def _persist_page(
    connection,
    context: SourceContext,
    spec: ResourceSpec,
    sid: int,
    records: list[dict[str, Any]],
    sync_run_id: int,
) -> int:
    if not records:
        return 0
    if spec.code == ORDER_RESOURCE:
        return _persist_order_page(
            connection, context, sid, records, sync_run_id
        )
    if spec.code == RETURN_RESOURCE:
        return _persist_return_page(
            connection, context, sid, records, sync_run_id
        )
    raise ValueError(f"unsupported bulk resource: {spec.code}")


ORDER_SPEC = ResourceSpec(
    ORDER_RESOURCE,
    ORDER_JOB,
    ORDER_ENDPOINT,
    1,
    2,
    _order_source_record_id,
    _persist_order,
)
RETURN_SPEC = ResourceSpec(
    RETURN_RESOURCE,
    RETURN_JOB,
    RETURN_ENDPOINT,
    2,
    2,
    _return_source_record_id,
    _persist_return,
)


def _refresh_orders_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> int:
    connection.execute(
        """
        INSERT INTO dwd.fact_sales_order_item (
            source_account_id, source_record_id, store_id,
            channel_listing_id, product_sku_id, sid, amazon_order_id,
            amazon_order_item_id, shipment_id, shipment_item_id, msku,
            product_name, purchase_at, payment_at, shipment_at, reporting_at,
            estimated_arrival_at, quantity_shipped, currency_code, item_price,
            item_tax, shipping_price, shipping_tax, gift_wrap_price,
            gift_wrap_tax, item_promotion_discount,
            shipping_promotion_discount, fulfillment_channel,
            ship_service_level, carrier, tracking_number, raw_id, sync_run_id,
            attributes
        )
        SELECT
            d.source_account_id,
            d.source_record_id,
            sx.entity_id,
            cl.channel_listing_id,
            cl.product_sku_id,
            d.sid,
            d.amazon_order_id,
            d.amazon_order_item_id,
            d.shipment_id,
            d.shipment_item_id,
            d.msku,
            d.product_name,
            d.purchase_at,
            d.payment_at,
            d.shipment_at,
            d.reporting_at,
            d.estimated_arrival_at,
            d.quantity_shipped,
            d.currency_code,
            d.item_price,
            d.item_tax,
            d.shipping_price,
            d.shipping_tax,
            d.gift_wrap_price,
            d.gift_wrap_tax,
            d.item_promotion_discount,
            d.shipping_promotion_discount,
            d.fulfillment_channel,
            d.ship_service_level,
            d.carrier,
            d.tracking_number,
            d.raw_id,
            d.sync_run_id,
            jsonb_build_object('mapping_method', 'store_msku')
        FROM stg.lingxing_fba_order_item AS d
        LEFT JOIN mdm.entity_xref AS sx
          ON sx.source_account_id = d.source_account_id
         AND sx.source_entity_type = 'store'
         AND sx.source_record_id = d.sid::text
         AND sx.is_current
        LEFT JOIN mdm.channel_listing AS cl
          ON cl.store_id = sx.entity_id
         AND cl.seller_sku = d.msku
        WHERE d.source_account_id = %s
          AND d.sync_run_id = %s
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET store_id = EXCLUDED.store_id,
            channel_listing_id = EXCLUDED.channel_listing_id,
            product_sku_id = EXCLUDED.product_sku_id,
            amazon_order_id = EXCLUDED.amazon_order_id,
            amazon_order_item_id = EXCLUDED.amazon_order_item_id,
            shipment_id = EXCLUDED.shipment_id,
            shipment_item_id = EXCLUDED.shipment_item_id,
            msku = EXCLUDED.msku,
            product_name = EXCLUDED.product_name,
            purchase_at = EXCLUDED.purchase_at,
            payment_at = EXCLUDED.payment_at,
            shipment_at = EXCLUDED.shipment_at,
            reporting_at = EXCLUDED.reporting_at,
            estimated_arrival_at = EXCLUDED.estimated_arrival_at,
            quantity_shipped = EXCLUDED.quantity_shipped,
            currency_code = EXCLUDED.currency_code,
            item_price = EXCLUDED.item_price,
            item_tax = EXCLUDED.item_tax,
            shipping_price = EXCLUDED.shipping_price,
            shipping_tax = EXCLUDED.shipping_tax,
            gift_wrap_price = EXCLUDED.gift_wrap_price,
            gift_wrap_tax = EXCLUDED.gift_wrap_tax,
            item_promotion_discount = EXCLUDED.item_promotion_discount,
            shipping_promotion_discount = EXCLUDED.shipping_promotion_discount,
            fulfillment_channel = EXCLUDED.fulfillment_channel,
            ship_service_level = EXCLUDED.ship_service_level,
            carrier = EXCLUDED.carrier,
            tracking_number = EXCLUDED.tracking_number,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            attributes = EXCLUDED.attributes,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )
    return connection.execute(
        """
        SELECT count(*)
        FROM dwd.fact_sales_order_item
        WHERE source_account_id = %s AND sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]


def _refresh_returns_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> int:
    connection.execute(
        """
        INSERT INTO dwd.fact_return_event (
            source_account_id, source_record_id, store_id,
            channel_listing_id, product_sku_id, sid, amazon_order_id, msku,
            local_sku, asin, fnsku, product_name, quantity, return_at,
            return_local_date, purchase_at, purchase_local_date,
            source_updated_at, fulfillment_center_id, detailed_disposition,
            return_reason, return_status, license_plate_number,
            customer_comment, remark, tags, raw_id, sync_run_id, attributes
        )
        SELECT
            d.source_account_id,
            d.source_record_id,
            sx.entity_id,
            cl.channel_listing_id,
            COALESCE(cl.product_sku_id, direct_sku.product_sku_id),
            d.sid,
            d.amazon_order_id,
            d.msku,
            d.local_sku,
            d.asin,
            d.fnsku,
            d.product_name,
            d.quantity,
            d.return_at,
            d.return_local_date,
            d.purchase_at,
            d.purchase_local_date,
            d.source_updated_at,
            d.fulfillment_center_id,
            d.detailed_disposition,
            d.return_reason,
            d.return_status,
            d.license_plate_number,
            d.customer_comment,
            d.remark,
            d.tags,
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
        FROM stg.lingxing_fba_return AS d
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
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET store_id = EXCLUDED.store_id,
            channel_listing_id = EXCLUDED.channel_listing_id,
            product_sku_id = EXCLUDED.product_sku_id,
            amazon_order_id = EXCLUDED.amazon_order_id,
            msku = EXCLUDED.msku,
            local_sku = EXCLUDED.local_sku,
            asin = EXCLUDED.asin,
            fnsku = EXCLUDED.fnsku,
            product_name = EXCLUDED.product_name,
            quantity = EXCLUDED.quantity,
            return_at = EXCLUDED.return_at,
            return_local_date = EXCLUDED.return_local_date,
            purchase_at = EXCLUDED.purchase_at,
            purchase_local_date = EXCLUDED.purchase_local_date,
            source_updated_at = EXCLUDED.source_updated_at,
            fulfillment_center_id = EXCLUDED.fulfillment_center_id,
            detailed_disposition = EXCLUDED.detailed_disposition,
            return_reason = EXCLUDED.return_reason,
            return_status = EXCLUDED.return_status,
            license_plate_number = EXCLUDED.license_plate_number,
            customer_comment = EXCLUDED.customer_comment,
            remark = EXCLUDED.remark,
            tags = EXCLUDED.tags,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            attributes = EXCLUDED.attributes,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    connection.execute(
        """
        WITH unique_match AS (
            SELECT
                r.return_event_id,
                min(o.sales_order_item_id) AS sales_order_item_id
            FROM dwd.fact_return_event AS r
            JOIN dwd.fact_sales_order_item AS o
              ON o.store_id = r.store_id
             AND o.amazon_order_id = r.amazon_order_id
             AND o.msku = r.msku
            WHERE r.source_account_id = %s
              AND r.sync_run_id = %s
            GROUP BY r.return_event_id
            HAVING count(*) = 1
        )
        UPDATE dwd.fact_return_event AS r
        SET sales_order_item_id = m.sales_order_item_id,
            updated_at = now()
        FROM unique_match AS m
        WHERE m.return_event_id = r.return_event_id
        """,
        (context.source_account_id, sync_run_id),
    )
    _refresh_return_exceptions(connection, context, sync_run_id)
    return connection.execute(
        """
        SELECT count(*)
        FROM dwd.fact_return_event
        WHERE source_account_id = %s AND sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]


def _refresh_return_exceptions(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> None:
    exception_specs = (
        (
            "return_store_unmapped",
            "warn",
            "退货记录无法关联店铺",
            "r.store_id IS NULL",
        ),
        (
            "return_listing_unmapped",
            "warn",
            "退货记录无法按店铺+MSKU关联Listing",
            "r.channel_listing_id IS NULL",
        ),
        (
            "return_sku_unmapped",
            "warn",
            "退货记录无法关联公司SKU",
            "r.product_sku_id IS NULL",
        ),
        (
            "return_sku_conflict",
            "error",
            "退货local_sku与Listing映射SKU不一致",
            "COALESCE((r.attributes->>'sku_conflict')::boolean, false)",
        ),
    )
    for code, severity, message, predicate in exception_specs:
        connection.execute(
            f"""
            INSERT INTO meta.data_exception (
                exception_code, severity, source_account_id, resource_code,
                source_record_id, entity_type, entity_id, fingerprint,
                message, details, last_seen_at
            )
            SELECT
                %s, %s, r.source_account_id, %s, r.source_record_id,
                'return_event', r.return_event_id,
                md5(%s || ':' || r.source_account_id::text || ':' ||
                    r.source_record_id),
                %s,
                jsonb_build_object(
                    'sid', r.sid,
                    'msku', r.msku,
                    'local_sku', r.local_sku,
                    'amazon_order_id', r.amazon_order_id,
                    'sync_run_id', r.sync_run_id
                ),
                now()
            FROM dwd.fact_return_event AS r
            WHERE r.source_account_id = %s
              AND r.sync_run_id = %s
              AND {predicate}
            ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
            DO UPDATE
            SET severity = EXCLUDED.severity,
                message = EXCLUDED.message,
                details = EXCLUDED.details,
                last_seen_at = now(),
                updated_at = now()
            """,
            (
                code,
                severity,
                RETURN_RESOURCE,
                code,
                message,
                context.source_account_id,
                sync_run_id,
            ),
        )

    connection.execute(
        """
        UPDATE meta.data_exception AS e
        SET status = 'resolved',
            resolved_at = now(),
            updated_at = now()
        WHERE e.source_account_id = %s
          AND e.resource_code = %s
          AND e.status IN ('open', 'assigned')
          AND e.exception_code IN (
              'return_store_unmapped',
              'return_listing_unmapped',
              'return_sku_unmapped',
              'return_sku_conflict'
          )
          AND EXISTS (
              SELECT 1
              FROM dwd.fact_return_event AS r
              WHERE r.source_account_id = e.source_account_id
                AND r.source_record_id = e.source_record_id
                AND r.store_id IS NOT NULL
                AND r.channel_listing_id IS NOT NULL
                AND r.product_sku_id IS NOT NULL
                AND NOT COALESCE(
                    (r.attributes->>'sku_conflict')::boolean,
                    false
                )
          )
        """,
        (context.source_account_id, RETURN_RESOURCE),
    )


async def _sync_resource(
    spec: ResourceSpec,
    start_date: date,
    end_date: date,
    *,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
    use_checkpoint: bool = False,
    checkpoint_shadow: bool = False,
) -> dict[str, Any]:
    if end_date <= start_date:
        raise ValueError("end_date must be after start_date")
    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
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
                raise RuntimeError(f"No active stores found for {spec.code} sync")

            store_windows: dict[int, tuple[date, date, int, str]] = {}
            for sid, _store_name in stores:
                partition_key = f"sid:{int(sid)}"
                if use_checkpoint or checkpoint_shadow:
                    checkpoint_window = date_checkpoint_window(
                        connection,
                        context,
                        spec.job_code,
                        partition_key,
                        fallback_start=start_date,
                        end_date=end_date,
                        lookback_days=INCREMENTAL_CHECKPOINT_LOOKBACK_DAYS,
                        shadow=checkpoint_shadow,
                    )
                    request_date_type = (
                        spec.incremental_date_type
                        if checkpoint_window.had_checkpoint or checkpoint_shadow
                        else spec.date_type
                    )
                    store_windows[int(sid)] = (
                        checkpoint_window.start_date,
                        checkpoint_window.end_date,
                        request_date_type,
                        partition_key,
                    )
                else:
                    store_windows[int(sid)] = (
                        start_date,
                        end_date,
                        spec.date_type,
                        partition_key,
                    )

            run_start = min(item[0] for item in store_windows.values())
            run_end = max(item[1] for item in store_windows.values())
            date_types = sorted({item[2] for item in store_windows.values()})

            run_id = _start_run(
                connection,
                context,
                spec.job_code,
                f"{run_start}:{run_end}:date_type={','.join(map(str, date_types))}",
            )
            connection.execute(
                """
                UPDATE meta.sync_run
                SET window_start = %s::date::timestamptz,
                    window_end = %s::date::timestamptz,
                    details = details || jsonb_build_object(
                    'date_type', %s::jsonb,
                    'date_semantics', 'left_closed_right_open',
                    'store_count', %s,
                    'page_size', %s,
                    'checkpoint_enabled', %s,
                    'checkpoint_shadow', %s,
                    'checkpoint_lookback_days', %s
                    )
                WHERE sync_run_id = %s
                """,
                (
                    run_start,
                    run_end,
                    Jsonb(date_types),
                    len(stores),
                    PAGE_SIZE,
                    use_checkpoint,
                    checkpoint_shadow,
                    INCREMENTAL_CHECKPOINT_LOOKBACK_DAYS,
                    run_id,
                ),
            )
            connection.commit()

            try:
                for sid, store_name in stores:
                    (
                        store_start_date,
                        store_end_date,
                        request_date_type,
                        _partition_key,
                    ) = store_windows[int(sid)]
                    offset = 0
                    page = 0
                    while True:
                        page += 1
                        response = await api.request(
                            "POST",
                            spec.endpoint,
                            body={
                                "sid": int(sid),
                                "date_type": request_date_type,
                                "start_date": store_start_date.isoformat(),
                                "end_date": store_end_date.isoformat(),
                                "offset": offset,
                                "length": PAGE_SIZE,
                            },
                        )
                        stats.request_count += 1
                        records = _records(response, spec.endpoint)
                        inserted = _persist_page(
                            connection,
                            context,
                            spec,
                            int(sid),
                            records,
                            run_id,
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
                        offset += len(records)
                        if os.getenv("SYNC_PAGE_PROGRESS", "1") != "0":
                            print(
                                f"{spec.code} store={store_name} sid={sid} "
                                f"page={page} rows={len(records)} "
                                f"total={response.total}",
                                flush=True,
                            )
                        if not records or len(records) < PAGE_SIZE:
                            break
                        if response.total is not None and offset >= response.total:
                            break
                        if max_pages is not None and page >= max_pages:
                            break

                if spec.code == ORDER_RESOURCE:
                    dwd_rows = _refresh_orders_dwd(
                        connection, context, run_id
                    )
                else:
                    dwd_rows = _refresh_returns_dwd(
                        connection, context, run_id
                    )
                connection.execute(
                    """
                    UPDATE meta.sync_run
                    SET details = details || jsonb_build_object(
                        'dwd_rows', %s
                    )
                    WHERE sync_run_id = %s
                    """,
                    (dwd_rows, run_id),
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
                "stores": len(stores),
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                "dwd_rows": dwd_rows,
            }
            if use_checkpoint and not checkpoint_shadow and max_pages is None:
                result["_pending_checkpoint"] = PendingCheckpoint(
                    job_code=spec.job_code,
                    source_account_id=context.source_account_id,
                    partition_keys=tuple(
                        item[3] for item in store_windows.values()
                    ),
                    boundary_date=end_date,
                    sync_run_id=run_id,
                    mode="incremental",
                    lookback_days=INCREMENTAL_CHECKPOINT_LOOKBACK_DAYS,
                    date_filter=f"date_type={spec.incremental_date_type}",
                )
            return result
    finally:
        await client.close()


def default_initial_window(as_of: date | None = None) -> tuple[date, date]:
    current = as_of or datetime.now(SHANGHAI).date()
    end_date = current + timedelta(days=1)
    return end_date - timedelta(days=INITIAL_BACKFILL_DAYS), end_date


def default_order_window(as_of: date | None = None) -> tuple[date, date]:
    current = as_of or datetime.now(SHANGHAI).date()
    end_date = current + timedelta(days=1)
    return end_date - timedelta(days=ORDER_LOOKBACK_DAYS), end_date


def default_return_window(as_of: date | None = None) -> tuple[date, date]:
    current = as_of or datetime.now(SHANGHAI).date()
    end_date = current + timedelta(days=1)
    return end_date - timedelta(days=RETURN_UPDATE_LOOKBACK_DAYS), end_date


def default_reconcile_window(as_of: date | None = None) -> tuple[date, date]:
    current = as_of or datetime.now(SHANGHAI).date()
    end_date = current + timedelta(days=1)
    return end_date - timedelta(days=RECONCILE_LOOKBACK_DAYS), end_date


async def sync_returns_foundation(
    resources: tuple[str, ...],
    *,
    initial: bool = False,
    start_date: date | None = None,
    end_date: date | None = None,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
    use_checkpoint: bool = False,
    checkpoint_shadow: bool = False,
    reconcile: bool = False,
) -> dict[str, dict[str, Any]]:
    specs = {ORDER_RESOURCE: ORDER_SPEC, RETURN_RESOURCE: RETURN_SPEC}
    results: dict[str, dict[str, int]] = {}
    for resource in resources:
        spec = specs[resource]
        if (initial or reconcile) and resource == RETURN_RESOURCE:
            # 历史回溯/周期对账按退货发生日期，日常增量按修改日期。
            spec = ResourceSpec(
                spec.code,
                spec.job_code,
                spec.endpoint,
                1,
                spec.incremental_date_type,
                spec.source_record_id,
                spec.persist_stg,
            )
        if start_date and end_date:
            window = (start_date, end_date)
        elif initial:
            window = default_initial_window()
        elif reconcile:
            window = default_reconcile_window()
        elif resource == ORDER_RESOURCE:
            window = default_order_window()
        else:
            window = default_return_window()
        checkpoint_allowed = (
            (use_checkpoint or checkpoint_shadow)
            and not initial
            and not reconcile
            and start_date is None
            and end_date is None
        )
        results[resource] = await _sync_resource(
            spec,
            *window,
            store_ids=store_ids,
            max_pages=max_pages,
            use_checkpoint=checkpoint_allowed and use_checkpoint,
            checkpoint_shadow=checkpoint_allowed and checkpoint_shadow,
        )
    return results


def _parse_resources(value: str) -> tuple[str, ...]:
    resources = tuple(part.strip() for part in value.split(",") if part.strip())
    allowed = {ORDER_RESOURCE, RETURN_RESOURCE}
    unknown = sorted(set(resources) - allowed)
    if unknown:
        raise argparse.ArgumentTypeError(
            f"unknown resources: {', '.join(unknown)}"
        )
    if not resources:
        raise argparse.ArgumentTypeError("at least one resource is required")
    return resources


def main() -> None:
    parser = argparse.ArgumentParser(
        description="同步领星FBA订单商品和退货事件"
    )
    parser.add_argument(
        "--resources",
        type=_parse_resources,
        default=(ORDER_RESOURCE, RETURN_RESOURCE),
        help="逗号分隔：fba_order_item,fba_return",
    )
    parser.add_argument("--initial", action="store_true")
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--store-id", type=int, action="append")
    parser.add_argument("--max-pages", type=int)
    args = parser.parse_args()
    if bool(args.start_date) != bool(args.end_date):
        parser.error("--start-date and --end-date must be provided together")
    result = asyncio.run(
        sync_returns_foundation(
            args.resources,
            initial=args.initial,
            start_date=(date.fromisoformat(args.start_date) if args.start_date else None),
            end_date=(date.fromisoformat(args.end_date) if args.end_date else None),
            store_ids=tuple(args.store_id) if args.store_id else None,
            max_pages=args.max_pages,
        )
    )
    for resource, values in result.items():
        print(f"[{resource}]")
        for key, value in values.items():
            print(f"{key}={value}")


if __name__ == "__main__":
    main()
