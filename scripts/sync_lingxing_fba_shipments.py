#!/usr/bin/env python3
"""同步领星【FBA > FBA货件】列表、商品明细和追踪编号。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Iterable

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
    _save_progress,
    _source_context,
    _start_run,
    _text,
)


ENDPOINT = "/erp/sc/data/fba_report/shipmentList"
RESOURCE_CODE = "fba_shipment"
JOB_CODE = "lingxing_fba_shipment"
# 单条货件包含 item_list 和 tracking_number_list。1000 条大页会形成超大事务，
# 经 SSH 隧道验证容易断连；100 条兼顾令牌桶请求数和事务稳定性。
PAGE_SIZE = 100
INITIAL_BACKFILL_DAYS = 365
DAILY_UPDATE_LOOKBACK_DAYS = 30


def _date(value: Any) -> date | None:
    parsed = _datetime(value, SHANGHAI)
    return parsed.date() if parsed else None


def _payload_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(
        orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _source_record_id(record: dict[str, Any]) -> str:
    lingxing_id = _integer(record.get("id"))
    if lingxing_id is not None:
        return str(lingxing_id)
    sid = _text(record.get("sid")) or "unknown-store"
    shipment_number = _text(record.get("shipment_id"))
    if shipment_number:
        return f"{sid}:{shipment_number}"
    return f"payload:{_payload_hash(record)[:32]}"


def _fba_records(response: ApiResponse) -> list[dict[str, Any]]:
    if response.data is None:
        return []
    if isinstance(response.data, list):
        values = response.data
    elif isinstance(response.data, dict):
        values = response.data.get("list") or []
    else:
        raise TypeError(
            f"Expected object/list response from {ENDPOINT}, "
            f"got {type(response.data).__name__}"
        )
    if not isinstance(values, list):
        raise TypeError(
            f"Expected data.list array from {ENDPOINT}, "
            f"got {type(values).__name__}"
        )
    return [value for value in values if isinstance(value, dict)]


def _list_of_dicts(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _address(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _tracking_number(record: dict[str, Any]) -> str | None:
    # 官方文档曾出现 tractracking_numberkingNumber 的拼写错误，兼容实际与文档键名。
    for key in (
        "tracking_number",
        "trackingNumber",
        "tractracking_numberkingNumber",
        "tracking_numberkingNumber",
    ):
        value = _text(record.get(key))
        if value:
            return value
    return None


def _shipment_plan_numbers(record: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for plan in _list_of_dicts(record.get("shipment_plan_list")):
        value = _text(plan.get("shipment_plan_sn"))
        if value and value not in values:
            values.append(value)
    return values


def _item_keys(items: Iterable[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """为无来源 item id 的明细构造稳定键，并保留同内容重复行。"""
    seen: defaultdict[str, int] = defaultdict(int)
    result: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        source_item_id = _integer(item.get("id"))
        if source_item_id is not None:
            base_key = f"id:{source_item_id}"
        else:
            identity = {
                "msku": _text(item.get("msku")),
                "fnsku": _text(item.get("fnsku")),
                "sku": _text(item.get("sku")),
                "warehouse_storage_id": _integer(
                    item.get("ware_house_storage_id")
                ),
                "shipment_plan_numbers": _shipment_plan_numbers(item),
            }
            digest = hashlib.sha256(
                orjson.dumps(identity, option=orjson.OPT_SORT_KEYS)
            ).hexdigest()[:32]
            base_key = f"business:{digest}"
        seen[base_key] += 1
        suffix = f":{seen[base_key]}" if seen[base_key] > 1 else ""
        result.append((base_key + suffix, item))
    return result


def default_initial_window(
    as_of: date | None = None,
) -> tuple[date, date]:
    """首次回溯：过去365天到上海当天，end为左闭右开的右边界。"""
    current_date = as_of or datetime.now(SHANGHAI).date()
    end_date = current_date + timedelta(days=1)
    return end_date - timedelta(days=INITIAL_BACKFILL_DAYS), end_date


def default_daily_windows(
    as_of: date | None = None,
) -> tuple[date, date, date, date]:
    """日常：一年创建范围内，只取最近30天发生修改的货件。"""
    created_start, end_date = default_initial_window(as_of)
    updated_start = end_date - timedelta(days=DAILY_UPDATE_LOOKBACK_DAYS)
    return created_start, end_date, updated_start, end_date


def _insert_raw(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    sync_run_id: int,
) -> tuple[int, bool]:
    source_record_id = _source_record_id(record)
    payload_hash = _payload_hash(record)
    source_created_at = _datetime(record.get("gmt_create"), SHANGHAI)
    source_updated_at = _datetime(record.get("gmt_modified"), SHANGHAI)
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
            RESOURCE_CODE,
            source_record_id,
            source_created_at,
            source_updated_at,
            Jsonb(record),
            payload_hash,
            sync_run_id,
        ),
    ).fetchone()
    if row is not None:
        return int(row[0]), True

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
            RESOURCE_CODE,
            source_record_id,
            payload_hash,
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"raw id lookup failed for {RESOURCE_CODE}:{source_record_id}"
        )
    return int(row[0]), False


def _upsert_stg_shipment(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
    sync_run_id: int,
) -> int:
    row = connection.execute(
        """
        INSERT INTO stg.lingxing_fba_shipment (
            source_account_id, source_record_id, lingxing_shipment_id,
            sid, seller, created_by_user_id, created_by_username,
            shipment_id, shipment_name, sta_shipment_id,
            sta_inbound_plan_id, sta_plan_name, is_closed,
            shipment_status, destination_fulfillment_center_id,
            is_synchronous, is_uploaded_box, is_sta, shipping_mode,
            shipping_solution, alpha_code, alpha_name, shipment_date,
            delivery_window_start, delivery_window_end,
            bill_of_lading_number, freight_bill_number, working_at,
            shipped_at, receiving_at, closed_at, reference_id,
            ship_from_address, ship_to_address, source_created_at,
            source_updated_at, raw_id, sync_run_id, source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET lingxing_shipment_id = EXCLUDED.lingxing_shipment_id,
            sid = EXCLUDED.sid,
            seller = EXCLUDED.seller,
            created_by_user_id = EXCLUDED.created_by_user_id,
            created_by_username = EXCLUDED.created_by_username,
            shipment_id = EXCLUDED.shipment_id,
            shipment_name = EXCLUDED.shipment_name,
            sta_shipment_id = EXCLUDED.sta_shipment_id,
            sta_inbound_plan_id = EXCLUDED.sta_inbound_plan_id,
            sta_plan_name = EXCLUDED.sta_plan_name,
            is_closed = EXCLUDED.is_closed,
            shipment_status = EXCLUDED.shipment_status,
            destination_fulfillment_center_id =
                EXCLUDED.destination_fulfillment_center_id,
            is_synchronous = EXCLUDED.is_synchronous,
            is_uploaded_box = EXCLUDED.is_uploaded_box,
            is_sta = EXCLUDED.is_sta,
            shipping_mode = EXCLUDED.shipping_mode,
            shipping_solution = EXCLUDED.shipping_solution,
            alpha_code = EXCLUDED.alpha_code,
            alpha_name = EXCLUDED.alpha_name,
            shipment_date = EXCLUDED.shipment_date,
            delivery_window_start = EXCLUDED.delivery_window_start,
            delivery_window_end = EXCLUDED.delivery_window_end,
            bill_of_lading_number = EXCLUDED.bill_of_lading_number,
            freight_bill_number = EXCLUDED.freight_bill_number,
            working_at = EXCLUDED.working_at,
            shipped_at = EXCLUDED.shipped_at,
            receiving_at = EXCLUDED.receiving_at,
            closed_at = EXCLUDED.closed_at,
            reference_id = EXCLUDED.reference_id,
            ship_from_address = EXCLUDED.ship_from_address,
            ship_to_address = EXCLUDED.ship_to_address,
            source_created_at = EXCLUDED.source_created_at,
            source_updated_at = EXCLUDED.source_updated_at,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        RETURNING fba_shipment_stg_id
        """,
        (
            context.source_account_id,
            _source_record_id(record),
            _integer(record.get("id")),
            _integer(record.get("sid")),
            _text(record.get("seller")),
            _integer(record.get("uid")),
            _text(record.get("username")),
            _text(record.get("shipment_id")),
            _text(record.get("shipment_name")),
            _text(record.get("sta_shipment_id")),
            _text(record.get("sta_inbound_plan_id")),
            _text(record.get("sta_plan_name")),
            (
                bool(_integer(record.get("is_closed")))
                if record.get("is_closed") not in (None, "")
                else None
            ),
            _text(record.get("shipment_status")),
            _text(record.get("destination_fulfillment_center_id")),
            (
                bool(_integer(record.get("is_synchronous")))
                if record.get("is_synchronous") not in (None, "")
                else None
            ),
            (
                bool(_integer(record.get("is_uploaded_box")))
                if record.get("is_uploaded_box") not in (None, "")
                else None
            ),
            (
                bool(_integer(record.get("is_sta")))
                if record.get("is_sta") not in (None, "")
                else None
            ),
            _text(record.get("shipping_mode")),
            _text(record.get("shipping_solution")),
            _text(record.get("alpha_code")),
            _text(record.get("alpha_name")),
            _date(record.get("sta_shipment_date")),
            _datetime(record.get("sta_delivery_start_date"), SHANGHAI),
            _datetime(record.get("sta_delivery_end_date"), SHANGHAI),
            _text(record.get("bill_of_lading_number")),
            _text(record.get("freight_bill_number")),
            _datetime(record.get("working_time"), SHANGHAI),
            _datetime(record.get("shipped_time"), SHANGHAI),
            _datetime(record.get("receiving_time"), SHANGHAI),
            _datetime(record.get("closed_time"), SHANGHAI),
            _text(record.get("reference_id")),
            Jsonb(_address(record.get("ship_from_address"))),
            Jsonb(_address(record.get("ship_to_address"))),
            _datetime(record.get("gmt_create"), SHANGHAI),
            _datetime(record.get("gmt_modified"), SHANGHAI),
            raw_id,
            sync_run_id,
            Jsonb(record),
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"stg upsert failed for fba shipment {_source_record_id(record)}"
        )
    return int(row[0])


def _replace_stg_items(
    connection,
    shipment_stg_id: int,
    record: dict[str, Any],
) -> int:
    connection.execute(
        """
        DELETE FROM stg.lingxing_fba_shipment_item
        WHERE fba_shipment_stg_id = %s
        """,
        (shipment_stg_id,),
    )
    count = 0
    for source_item_key, item in _item_keys(
        _list_of_dicts(record.get("item_list"))
    ):
        connection.execute(
            """
            INSERT INTO stg.lingxing_fba_shipment_item (
                fba_shipment_stg_id, source_item_key, source_item_id,
                msku, fnsku, sku, quantity_shipped,
                initial_quantity_shipped, quantity_received,
                quantity_shipped_local, quantity_in_case, prep_details,
                prep_instruction, prep_owner, prep_label_owner,
                expiration_date, release_date, warehouse_storage_id,
                shipment_plan_numbers, source_payload
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            """,
            (
                shipment_stg_id,
                source_item_key,
                _integer(item.get("id")),
                _text(item.get("msku")),
                _text(item.get("fnsku")),
                _text(item.get("sku")),
                _integer(item.get("quantity_shipped")),
                _integer(item.get("init_quantity_shipped")),
                _integer(item.get("quantity_received")),
                _integer(item.get("quantity_shipped_local")),
                _integer(item.get("quantity_in_case")),
                Jsonb(item.get("prep_details")),
                _text(item.get("prep_instruction")),
                _text(item.get("prep_owner")),
                _text(item.get("prep_label_owner")),
                _date(item.get("expiration")),
                _date(item.get("release_date")),
                _integer(item.get("ware_house_storage_id")),
                _shipment_plan_numbers(item),
                Jsonb(item),
            ),
        )
        count += 1
    return count


def _replace_stg_tracking(
    connection,
    shipment_stg_id: int,
    record: dict[str, Any],
) -> int:
    connection.execute(
        """
        DELETE FROM stg.lingxing_fba_shipment_tracking
        WHERE fba_shipment_stg_id = %s
        """,
        (shipment_stg_id,),
    )
    count = 0
    for tracking in _list_of_dicts(record.get("tracking_number_list")):
        tracking_number = _tracking_number(tracking)
        if not tracking_number:
            continue
        connection.execute(
            """
            INSERT INTO stg.lingxing_fba_shipment_tracking (
                fba_shipment_stg_id, box_id, tracking_number, source_payload
            )
            VALUES (%s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (
                shipment_stg_id,
                _text(tracking.get("box_id")) or "",
                tracking_number,
                Jsonb(tracking),
            ),
        )
        count += 1
    return count


def _persist_record(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    sync_run_id: int,
) -> tuple[bool, int, int]:
    raw_id, inserted = _insert_raw(connection, context, record, sync_run_id)
    shipment_stg_id = _upsert_stg_shipment(
        connection,
        context,
        record,
        raw_id,
        sync_run_id,
    )
    item_count = _replace_stg_items(connection, shipment_stg_id, record)
    tracking_count = _replace_stg_tracking(
        connection,
        shipment_stg_id,
        record,
    )
    return inserted, item_count, tracking_count


def _refresh_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> dict[str, int]:
    connection.execute(
        """
        INSERT INTO dwd.fact_fba_shipment (
            source_account_id, source_record_id, store_id,
            lingxing_shipment_id, sid, seller, created_by_user_id,
            created_by_username, shipment_number, shipment_name,
            sta_shipment_id, sta_inbound_plan_id, sta_plan_name,
            is_closed, shipment_status,
            destination_fulfillment_center_id, is_synchronous,
            is_uploaded_box, is_sta, shipping_mode, shipping_solution,
            alpha_code, alpha_name, shipment_date,
            delivery_window_start, delivery_window_end,
            bill_of_lading_number, freight_bill_number, working_at,
            shipped_at, receiving_at, closed_at, reference_id,
            ship_from_address, ship_to_address, source_created_at,
            source_updated_at, raw_id, sync_run_id
        )
        SELECT
            s.source_account_id,
            s.source_record_id,
            sx.entity_id,
            s.lingxing_shipment_id,
            s.sid,
            s.seller,
            s.created_by_user_id,
            s.created_by_username,
            s.shipment_id,
            s.shipment_name,
            s.sta_shipment_id,
            s.sta_inbound_plan_id,
            s.sta_plan_name,
            s.is_closed,
            s.shipment_status,
            s.destination_fulfillment_center_id,
            s.is_synchronous,
            s.is_uploaded_box,
            s.is_sta,
            s.shipping_mode,
            s.shipping_solution,
            s.alpha_code,
            s.alpha_name,
            s.shipment_date,
            s.delivery_window_start,
            s.delivery_window_end,
            s.bill_of_lading_number,
            s.freight_bill_number,
            s.working_at,
            s.shipped_at,
            s.receiving_at,
            s.closed_at,
            s.reference_id,
            s.ship_from_address,
            s.ship_to_address,
            s.source_created_at,
            s.source_updated_at,
            s.raw_id,
            s.sync_run_id
        FROM stg.lingxing_fba_shipment AS s
        LEFT JOIN mdm.entity_xref AS sx
          ON sx.source_account_id = s.source_account_id
         AND sx.source_entity_type = 'store'
         AND sx.source_record_id = s.sid::text
         AND sx.is_current
        WHERE s.source_account_id = %s
          AND s.sync_run_id = %s
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET store_id = EXCLUDED.store_id,
            lingxing_shipment_id = EXCLUDED.lingxing_shipment_id,
            sid = EXCLUDED.sid,
            seller = EXCLUDED.seller,
            created_by_user_id = EXCLUDED.created_by_user_id,
            created_by_username = EXCLUDED.created_by_username,
            shipment_number = EXCLUDED.shipment_number,
            shipment_name = EXCLUDED.shipment_name,
            sta_shipment_id = EXCLUDED.sta_shipment_id,
            sta_inbound_plan_id = EXCLUDED.sta_inbound_plan_id,
            sta_plan_name = EXCLUDED.sta_plan_name,
            is_closed = EXCLUDED.is_closed,
            shipment_status = EXCLUDED.shipment_status,
            destination_fulfillment_center_id =
                EXCLUDED.destination_fulfillment_center_id,
            is_synchronous = EXCLUDED.is_synchronous,
            is_uploaded_box = EXCLUDED.is_uploaded_box,
            is_sta = EXCLUDED.is_sta,
            shipping_mode = EXCLUDED.shipping_mode,
            shipping_solution = EXCLUDED.shipping_solution,
            alpha_code = EXCLUDED.alpha_code,
            alpha_name = EXCLUDED.alpha_name,
            shipment_date = EXCLUDED.shipment_date,
            delivery_window_start = EXCLUDED.delivery_window_start,
            delivery_window_end = EXCLUDED.delivery_window_end,
            bill_of_lading_number = EXCLUDED.bill_of_lading_number,
            freight_bill_number = EXCLUDED.freight_bill_number,
            working_at = EXCLUDED.working_at,
            shipped_at = EXCLUDED.shipped_at,
            receiving_at = EXCLUDED.receiving_at,
            closed_at = EXCLUDED.closed_at,
            reference_id = EXCLUDED.reference_id,
            ship_from_address = EXCLUDED.ship_from_address,
            ship_to_address = EXCLUDED.ship_to_address,
            source_created_at = EXCLUDED.source_created_at,
            source_updated_at = EXCLUDED.source_updated_at,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    connection.execute(
        """
        UPDATE dwd.fact_fba_shipment_item AS i
        SET is_current = false, updated_at = now()
        WHERE i.fba_shipment_id IN (
            SELECT f.fba_shipment_id
            FROM dwd.fact_fba_shipment AS f
            JOIN stg.lingxing_fba_shipment AS s
              ON s.source_account_id = f.source_account_id
             AND s.source_record_id = f.source_record_id
            WHERE s.source_account_id = %s
              AND s.sync_run_id = %s
        )
        """,
        (context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        INSERT INTO dwd.fact_fba_shipment_item (
            fba_shipment_id, source_item_key, source_item_id,
            channel_listing_id, product_sku_id, msku, fnsku, sku,
            quantity_shipped, initial_quantity_shipped,
            quantity_received, quantity_shipped_local, quantity_in_case,
            prep_details, prep_instruction, prep_owner, prep_label_owner,
            expiration_date, release_date, warehouse_storage_id,
            shipment_plan_numbers, attributes, is_current
        )
        SELECT
            f.fba_shipment_id,
            i.source_item_key,
            i.source_item_id,
            cl.channel_listing_id,
            COALESCE(ps.product_sku_id, cl.product_sku_id),
            i.msku,
            i.fnsku,
            i.sku,
            i.quantity_shipped,
            i.initial_quantity_shipped,
            i.quantity_received,
            i.quantity_shipped_local,
            i.quantity_in_case,
            i.prep_details,
            i.prep_instruction,
            i.prep_owner,
            i.prep_label_owner,
            i.expiration_date,
            i.release_date,
            i.warehouse_storage_id,
            i.shipment_plan_numbers,
            jsonb_build_object(
                'source_account_id', s.source_account_id,
                'source_record_id', s.source_record_id
            ),
            true
        FROM stg.lingxing_fba_shipment_item AS i
        JOIN stg.lingxing_fba_shipment AS s
          ON s.fba_shipment_stg_id = i.fba_shipment_stg_id
        JOIN dwd.fact_fba_shipment AS f
          ON f.source_account_id = s.source_account_id
         AND f.source_record_id = s.source_record_id
        LEFT JOIN mdm.channel_listing AS cl
          ON cl.store_id = f.store_id
         AND cl.seller_sku = i.msku
        LEFT JOIN mdm.product_sku AS ps
          ON ps.business_sku = i.sku
        WHERE s.source_account_id = %s
          AND s.sync_run_id = %s
        ON CONFLICT (fba_shipment_id, source_item_key) DO UPDATE
        SET source_item_id = EXCLUDED.source_item_id,
            channel_listing_id = EXCLUDED.channel_listing_id,
            product_sku_id = EXCLUDED.product_sku_id,
            msku = EXCLUDED.msku,
            fnsku = EXCLUDED.fnsku,
            sku = EXCLUDED.sku,
            quantity_shipped = EXCLUDED.quantity_shipped,
            initial_quantity_shipped = EXCLUDED.initial_quantity_shipped,
            quantity_received = EXCLUDED.quantity_received,
            quantity_shipped_local = EXCLUDED.quantity_shipped_local,
            quantity_in_case = EXCLUDED.quantity_in_case,
            prep_details = EXCLUDED.prep_details,
            prep_instruction = EXCLUDED.prep_instruction,
            prep_owner = EXCLUDED.prep_owner,
            prep_label_owner = EXCLUDED.prep_label_owner,
            expiration_date = EXCLUDED.expiration_date,
            release_date = EXCLUDED.release_date,
            warehouse_storage_id = EXCLUDED.warehouse_storage_id,
            shipment_plan_numbers = EXCLUDED.shipment_plan_numbers,
            attributes = EXCLUDED.attributes,
            is_current = true,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    connection.execute(
        """
        UPDATE dwd.fact_fba_shipment_tracking_number AS t
        SET is_current = false, updated_at = now()
        WHERE t.fba_shipment_id IN (
            SELECT f.fba_shipment_id
            FROM dwd.fact_fba_shipment AS f
            JOIN stg.lingxing_fba_shipment AS s
              ON s.source_account_id = f.source_account_id
             AND s.source_record_id = f.source_record_id
            WHERE s.source_account_id = %s
              AND s.sync_run_id = %s
        )
        """,
        (context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        INSERT INTO dwd.fact_fba_shipment_tracking_number (
            fba_shipment_id, box_id, tracking_number, is_current
        )
        SELECT
            f.fba_shipment_id,
            t.box_id,
            t.tracking_number,
            true
        FROM stg.lingxing_fba_shipment_tracking AS t
        JOIN stg.lingxing_fba_shipment AS s
          ON s.fba_shipment_stg_id = t.fba_shipment_stg_id
        JOIN dwd.fact_fba_shipment AS f
          ON f.source_account_id = s.source_account_id
         AND f.source_record_id = s.source_record_id
        WHERE s.source_account_id = %s
          AND s.sync_run_id = %s
        ON CONFLICT (fba_shipment_id, box_id, tracking_number) DO UPDATE
        SET is_current = true,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    _refresh_exceptions(connection, context, sync_run_id)

    shipment_count = connection.execute(
        """
        SELECT count(*)
        FROM stg.lingxing_fba_shipment
        WHERE source_account_id = %s AND sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]
    item_count = connection.execute(
        """
        SELECT count(*)
        FROM dwd.fact_fba_shipment_item AS i
        JOIN dwd.fact_fba_shipment AS f
          ON f.fba_shipment_id = i.fba_shipment_id
        WHERE f.sync_run_id = %s AND i.is_current
        """,
        (sync_run_id,),
    ).fetchone()[0]
    tracking_count = connection.execute(
        """
        SELECT count(*)
        FROM dwd.fact_fba_shipment_tracking_number AS t
        JOIN dwd.fact_fba_shipment AS f
          ON f.fba_shipment_id = t.fba_shipment_id
        WHERE f.sync_run_id = %s AND t.is_current
        """,
        (sync_run_id,),
    ).fetchone()[0]
    return {
        "dwd_shipments": int(shipment_count),
        "dwd_items": int(item_count),
        "dwd_tracking_numbers": int(tracking_count),
    }


def _refresh_exceptions(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> None:
    connection.execute(
        """
        INSERT INTO meta.data_exception (
            exception_code, severity, source_account_id, resource_code,
            source_record_id, entity_type, entity_id, fingerprint,
            message, details
        )
        SELECT
            'fba_shipment_number_missing',
            'warn',
            f.source_account_id,
            %s,
            f.source_record_id,
            'fba_shipment',
            f.fba_shipment_id,
            md5(
                'fba_shipment_number_missing:' ||
                f.source_account_id::text || ':' || f.source_record_id
            ),
            'FBA货件编号为空，原始数据已保留',
            jsonb_build_object('lingxing_shipment_id', f.lingxing_shipment_id)
        FROM dwd.fact_fba_shipment AS f
        WHERE f.source_account_id = %s
          AND f.sync_run_id = %s
          AND NULLIF(btrim(f.shipment_number), '') IS NULL
        ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
        DO UPDATE SET
            last_seen_at = now(),
            entity_id = EXCLUDED.entity_id,
            details = EXCLUDED.details,
            updated_at = now()
        """,
        (RESOURCE_CODE, context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        INSERT INTO meta.data_exception (
            exception_code, severity, source_account_id, resource_code,
            source_record_id, entity_type, entity_id, fingerprint,
            message, details
        )
        SELECT
            'fba_shipment_store_unmapped',
            'warn',
            f.source_account_id,
            %s,
            f.source_record_id,
            'fba_shipment',
            f.fba_shipment_id,
            md5(
                'fba_shipment_store_unmapped:' ||
                f.source_account_id::text || ':' || f.source_record_id
            ),
            'FBA货件店铺未映射到MDM，原始数据已保留',
            jsonb_build_object('sid', f.sid, 'seller', f.seller)
        FROM dwd.fact_fba_shipment AS f
        WHERE f.source_account_id = %s
          AND f.sync_run_id = %s
          AND f.store_id IS NULL
        ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
        DO UPDATE SET
            last_seen_at = now(),
            entity_id = EXCLUDED.entity_id,
            details = EXCLUDED.details,
            updated_at = now()
        """,
        (RESOURCE_CODE, context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        INSERT INTO meta.data_exception (
            exception_code, severity, source_account_id, resource_code,
            source_record_id, entity_type, entity_id, fingerprint,
            message, details
        )
        SELECT
            'fba_shipment_item_unmapped',
            'warn',
            f.source_account_id,
            %s,
            f.source_record_id || ':' || i.source_item_key,
            'fba_shipment_item',
            i.fba_shipment_item_id,
            md5(
                'fba_shipment_item_unmapped:' ||
                f.source_account_id::text || ':' ||
                f.source_record_id || ':' || i.source_item_key
            ),
            'FBA货件商品未映射到Listing或产品SKU，明细已保留',
            jsonb_build_object(
                'shipment_number', f.shipment_number,
                'msku', i.msku,
                'fnsku', i.fnsku,
                'sku', i.sku
            )
        FROM dwd.fact_fba_shipment_item AS i
        JOIN dwd.fact_fba_shipment AS f
          ON f.fba_shipment_id = i.fba_shipment_id
        WHERE f.source_account_id = %s
          AND f.sync_run_id = %s
          AND i.is_current
          AND i.channel_listing_id IS NULL
          AND i.product_sku_id IS NULL
          AND (
              NULLIF(btrim(i.msku), '') IS NOT NULL OR
              NULLIF(btrim(i.sku), '') IS NOT NULL
          )
        ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
        DO UPDATE SET
            last_seen_at = now(),
            entity_id = EXCLUDED.entity_id,
            details = EXCLUDED.details,
            updated_at = now()
        """,
        (RESOURCE_CODE, context.source_account_id, sync_run_id),
    )

    connection.execute(
        """
        UPDATE meta.data_exception AS e
        SET status = 'resolved',
            resolved_at = now(),
            updated_at = now()
        WHERE e.source_account_id = %s
          AND e.status IN ('open', 'assigned')
          AND (
              (
                  e.exception_code = 'fba_shipment_number_missing'
                  AND EXISTS (
                      SELECT 1
                      FROM dwd.fact_fba_shipment AS f
                      WHERE f.source_account_id = e.source_account_id
                        AND f.source_record_id = e.source_record_id
                        AND f.sync_run_id = %s
                        AND NULLIF(btrim(f.shipment_number), '') IS NOT NULL
                  )
              )
              OR
              (
                  e.exception_code = 'fba_shipment_store_unmapped'
                  AND EXISTS (
                      SELECT 1
                      FROM dwd.fact_fba_shipment AS f
                      WHERE f.source_account_id = e.source_account_id
                        AND f.source_record_id = e.source_record_id
                        AND f.sync_run_id = %s
                        AND f.store_id IS NOT NULL
                  )
              )
              OR
              (
                  e.exception_code = 'fba_shipment_item_unmapped'
                  AND EXISTS (
                      SELECT 1
                      FROM dwd.fact_fba_shipment_item AS i
                      JOIN dwd.fact_fba_shipment AS f
                        ON f.fba_shipment_id = i.fba_shipment_id
                      WHERE f.source_account_id = e.source_account_id
                        AND f.source_record_id || ':' || i.source_item_key =
                            e.source_record_id
                        AND f.sync_run_id = %s
                        AND i.is_current
                        AND (
                            i.channel_listing_id IS NOT NULL OR
                            i.product_sku_id IS NOT NULL
                        )
                  )
              )
          )
        """,
        (
            context.source_account_id,
            sync_run_id,
            sync_run_id,
            sync_run_id,
        ),
    )


def _record_failed_run(
    connection,
    sync_run_id: int,
    stats: SyncStats,
    error: BaseException,
) -> None:
    """连接失效时另开连接补记失败，避免遗留 running 任务。"""
    message = f"{type(error).__name__}: {error}"
    try:
        connection.rollback()
        _finish_run(connection, sync_run_id, "failed", stats, message)
        return
    except Exception as bookkeeping_error:
        print(
            "failed to record run on original connection: "
            f"{type(bookkeeping_error).__name__}: {bookkeeping_error}",
            flush=True,
        )

    try:
        with database_connection(profile="sync") as recovery_connection:
            _finish_run(
                recovery_connection,
                sync_run_id,
                "failed",
                stats,
                message,
            )
    except Exception as recovery_error:
        print(
            "failed to record run on recovery connection: "
            f"{type(recovery_error).__name__}: {recovery_error}",
            flush=True,
        )


async def sync_fba_shipments(
    created_start_date: date,
    created_end_date: date,
    *,
    updated_start_date: date | None = None,
    updated_end_date: date | None = None,
    store_ids: tuple[int, ...] | None = None,
    shipment_numbers: tuple[str, ...] | None = None,
    shipment_statuses: tuple[str, ...] | None = None,
    max_pages: int | None = None,
) -> dict[str, int]:
    """同步指定左闭右开日期窗口内的 FBA 货件。"""
    if created_end_date <= created_start_date:
        raise ValueError("created_end_date must be after created_start_date")
    if (updated_start_date is None) != (updated_end_date is None):
        raise ValueError(
            "updated_start_date and updated_end_date must be provided together"
        )
    if (
        updated_start_date is not None
        and updated_end_date is not None
        and updated_end_date <= updated_start_date
    ):
        raise ValueError("updated_end_date must be after updated_start_date")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be at least 1")

    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    item_count = 0
    tracking_count = 0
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
                raise RuntimeError("No active stores found for FBA shipment sync")

            partition_key = (
                f"created={created_start_date}:{created_end_date};"
                f"updated={updated_start_date or '-'}:{updated_end_date or '-'}"
            )
            run_id = _start_run(
                connection,
                context,
                JOB_CODE,
                partition_key,
            )
            connection.execute(
                """
                UPDATE meta.sync_run
                SET window_start = %s::date::timestamptz,
                    window_end = %s::date::timestamptz,
                    details = details || jsonb_build_object(
                        'date_semantics', 'left_closed_right_open',
                        'created_start_date', %s::text,
                        'created_end_date', %s::text,
                        'updated_start_date', %s::text,
                        'updated_end_date', %s::text,
                        'store_count', %s,
                        'page_size', %s
                    )
                WHERE sync_run_id = %s
                """,
                (
                    created_start_date,
                    created_end_date,
                    created_start_date.isoformat(),
                    created_end_date.isoformat(),
                    (
                        updated_start_date.isoformat()
                        if updated_start_date
                        else None
                    ),
                    (
                        updated_end_date.isoformat()
                        if updated_end_date
                        else None
                    ),
                    len(stores),
                    PAGE_SIZE,
                    run_id,
                ),
            )
            connection.commit()

            try:
                offset = 0
                page = 0
                while True:
                    page += 1
                    body: dict[str, Any] = {
                        "sid": ",".join(str(sid) for sid, _ in stores),
                        "start_date": created_start_date.isoformat(),
                        "end_date": created_end_date.isoformat(),
                        "offset": offset,
                        "length": PAGE_SIZE,
                    }
                    if updated_start_date and updated_end_date:
                        body.update(
                            {
                                "extra_date_field": "update",
                                "start_extra_date":
                                    updated_start_date.isoformat(),
                                "end_extra_date": updated_end_date.isoformat(),
                            }
                        )
                    if shipment_numbers:
                        body["shipment_id"] = ",".join(shipment_numbers)
                    if shipment_statuses:
                        body["shipment_status"] = ",".join(
                            shipment_statuses
                        )

                    response = await api.request(
                        "POST",
                        ENDPOINT,
                        body=body,
                    )
                    stats.request_count += 1
                    records = _fba_records(response)
                    for record in records:
                        inserted, record_items, record_tracking = (
                            _persist_record(
                                connection,
                                context,
                                record,
                                run_id,
                            )
                        )
                        stats.rows_read += 1
                        stats.rows_inserted += int(inserted)
                        stats.rows_skipped += int(not inserted)
                        item_count += record_items
                        tracking_count += record_tracking
                    _save_progress(connection, run_id, stats)
                    connection.execute(
                        """
                        UPDATE meta.sync_run
                        SET details = details || jsonb_build_object(
                            'stg_item_count', %s,
                            'stg_tracking_count', %s,
                            'api_total', %s
                        )
                        WHERE sync_run_id = %s
                        """,
                        (
                            item_count,
                            tracking_count,
                            response.total,
                            run_id,
                        ),
                    )
                    connection.commit()

                    offset += len(records)
                    print(
                        f"fba_shipments page={page} offset={offset} "
                        f"rows={len(records)} total={response.total}",
                        flush=True,
                    )
                    if not records or len(records) < PAGE_SIZE:
                        break
                    if response.total is not None and offset >= response.total:
                        break
                    if max_pages is not None and page >= max_pages:
                        break

                dwd_counts = _refresh_dwd(connection, context, run_id)
                connection.execute(
                    """
                    UPDATE meta.sync_run
                    SET details = details || %s
                    WHERE sync_run_id = %s
                    """,
                    (Jsonb(dwd_counts), run_id),
                )
                connection.commit()
            except BaseException as error:
                _record_failed_run(
                    connection,
                    run_id,
                    stats,
                    error,
                )
                raise

            _finish_run(connection, run_id, "success", stats)
            return {
                "stores": len(stores),
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                "stg_items": item_count,
                "stg_tracking_numbers": tracking_count,
                **dwd_counts,
            }
    finally:
        await client.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="同步领星FBA货件")
    parser.add_argument(
        "--initial",
        action="store_true",
        help="首次回溯过去365天；不加时为过去一年范围+最近30天修改",
    )
    parser.add_argument("--start-date", help="货件创建开始日期")
    parser.add_argument("--end-date", help="货件创建截止日期（不含）")
    parser.add_argument("--updated-start-date", help="货件修改开始日期")
    parser.add_argument("--updated-end-date", help="货件修改截止日期（不含）")
    parser.add_argument("--store-id", type=int, action="append")
    parser.add_argument("--shipment-id", action="append")
    parser.add_argument("--shipment-status", action="append")
    parser.add_argument("--max-pages", type=int)
    return parser


def _resolve_windows(args: argparse.Namespace) -> tuple[
    date,
    date,
    date | None,
    date | None,
]:
    if args.initial:
        default_start, default_end = default_initial_window()
        updated_start = None
        updated_end = None
    else:
        (
            default_start,
            default_end,
            updated_start,
            updated_end,
        ) = default_daily_windows()

    created_start = (
        date.fromisoformat(args.start_date)
        if args.start_date
        else default_start
    )
    created_end = (
        date.fromisoformat(args.end_date)
        if args.end_date
        else default_end
    )
    if args.updated_start_date:
        updated_start = date.fromisoformat(args.updated_start_date)
    if args.updated_end_date:
        updated_end = date.fromisoformat(args.updated_end_date)
    return created_start, created_end, updated_start, updated_end


def main() -> None:
    args = _build_parser().parse_args()
    created_start, created_end, updated_start, updated_end = (
        _resolve_windows(args)
    )
    result = asyncio.run(
        sync_fba_shipments(
            created_start,
            created_end,
            updated_start_date=updated_start,
            updated_end_date=updated_end,
            store_ids=tuple(args.store_id) if args.store_id else None,
            shipment_numbers=(
                tuple(args.shipment_id) if args.shipment_id else None
            ),
            shipment_statuses=(
                tuple(args.shipment_status)
                if args.shipment_status
                else None
            ),
            max_pages=args.max_pages,
        )
    )
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
