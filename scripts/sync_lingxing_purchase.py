#!/usr/bin/env python3
"""同步领星【采购 > 采购单 / 采购计划 / 收货单 / 采购退货单】与【仓储 > 入库单】。

采购单为主子表结构（PO 头 + item_list 明细 + logistics_info 物流），
采购计划为扁平结构（一行一个 plan_sn），
收货单（CR）与入库单（IB）为主子表结构并回指采购单明细行，
采购退货单（PR）为主子表结构并回指采购单（purchase_order_sn）。
单据链「采购计划 → 采购单 → 收货单 → 质检单 → 入库单 / 退货单」
补齐「工厂→本地仓」在途黑盒与退货流出，
为发货/补货计划提供到货时间与去重依据。

命名注意：本脚本的「入库单」(inbound_order) 是仓储入库单据，
与「发货单」(lingxing_inbound_shipment, sync_lingxing_inbound_shipments.py) 无关。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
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
    _source_context,
    _start_run,
    _text,
)


ORDER_ENDPOINT = "/erp/sc/routing/data/local_inventory/purchaseOrderList"
ORDER_RESOURCE_CODE = "purchase_order"
ORDER_JOB_CODE = "lingxing_purchase_order"

PLAN_ENDPOINT = "/erp/sc/routing/data/local_inventory/getPurchasePlans"
PLAN_RESOURCE_CODE = "purchase_plan"
PLAN_JOB_CODE = "lingxing_purchase_plan"

RECEIPT_ENDPOINT = "/erp/sc/routing/deliveryReceipt/PurchaseReceiptOrder/getOrderList"
RECEIPT_RESOURCE_CODE = "purchase_receipt"
RECEIPT_JOB_CODE = "lingxing_purchase_receipt"

# 领星【仓储 > 入库单】；与发货单(lingxing_inbound_shipment)无关。
INBOUND_ENDPOINT = "/erp/sc/routing/storage/inbound/getOrders"
INBOUND_RESOURCE_CODE = "inbound_order"
INBOUND_JOB_CODE = "lingxing_inbound_order"

# 领星【采购 > 质检单列表】：扁平一行一个qc_sn，补全五级单据链的质检环节。
QC_ENDPOINT = "/erp/sc/routing/deliveryReceipt/ReceiptOrderQc/getOrderList"
QC_RESOURCE_CODE = "purchase_qc"
QC_JOB_CODE = "lingxing_purchase_qc"

# 领星【采购 > 采购退货单列表】：主子表结构（PR 头 + item_list 明细），
# 回指采购单 purchase_order_sn，补全采购链路的退货环节。
RETURN_ENDPOINT = (
    "/erp/sc/routing/purchase/purchase_return_order/getPurchaseReturnOrderList"
)
RETURN_RESOURCE_CODE = "purchase_return"
RETURN_JOB_CODE = "lingxing_purchase_return"

# 页大小依据 2026-11-13 在生产 ECS 上的实测探测（scripts/probe_endpoint_limits.py）：
# 收货单 200 与 500 均正常（5.2s / 9.4s）；入库单 200 正常、500 回 code=300000
# 参数错误（接口硬上限就是 200）；质检单 200 与 500 均正常（1.1s，扁平行）；
# 采购退货单探测期间命中 3001008 未取得结论，维持原值不动。
#
# 注意：页大小只是**省请求数**，不一定省墙钟——单次请求耗时会随 payload 变大
# 而超线性上升（发货单 20 行 2.4s、100 行 15s、200 行 61s、500 行直接网关超时），
# 所以这里刻意不追求"页越大越好"，含 item_list 的单据保持 200 以免形成超大事务。
PAGE_SIZE = 200
RECEIPT_PAGE_SIZE = 200
INBOUND_PAGE_SIZE = 100
# 质检单是扁平行（一行一个 qc_sn），500 页不会形成大事务，直接吃满接口上限。
QC_PAGE_SIZE = 500
RETURN_PAGE_SIZE = 200
INITIAL_BACKFILL_DAYS = 365
DAILY_UPDATE_LOOKBACK_DAYS = 30
# 质检单日常双窗口：创建时间窗捕捉新单（含待质检，qc_time为空），
# 质检时间窗捕捉久挂单据新完成的质检与状态流转。
QC_DAILY_LOOKBACK_DAYS = 30
# 退货单日常双窗口：创建时间窗捕捉新单（含待审批），
# last_time 更新窗捕捉既有单据的状态流转与金额修订。
RETURN_DAILY_LOOKBACK_DAYS = 30


def _date(value: Any) -> date | None:
    parsed = _datetime(value, SHANGHAI)
    return parsed.date() if parsed else None


def _numeric(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _payload_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(
        orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _records(response: ApiResponse, endpoint: str) -> list[dict[str, Any]]:
    if response.data is None:
        return []
    if isinstance(response.data, list):
        values = response.data
    elif isinstance(response.data, dict):
        values = response.data.get("list") or []
    else:
        raise TypeError(
            f"Expected object/list response from {endpoint}, "
            f"got {type(response.data).__name__}"
        )
    if not isinstance(values, list):
        raise TypeError(
            f"Expected array from {endpoint}, got {type(values).__name__}"
        )
    return [value for value in values if isinstance(value, dict)]


def _list_of_dicts(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = _text(item)
        if text and text not in result:
            result.append(text)
    return result


def _page_total(response: ApiResponse) -> int | None:
    """取分页 total。data 为对象时以 data.total 为准（收货单顶层 total 恒为0），
    data 为数组时回退顶层 total（入库单）。"""
    if isinstance(response.data, dict):
        data_total = _integer(response.data.get("total"))
        if data_total is not None:
            return data_total
    if response.total is not None:
        return response.total
    return None


def _api_window_bounds(
    window_start: date, window_end: date, *, with_time: bool
) -> tuple[str, str]:
    """创建窗口发纯日期；更新维度接口支持 Ymd H:i:s，发全天边界。"""
    if with_time:
        return (
            f"{window_start.isoformat()} 00:00:00",
            f"{window_end.isoformat()} 23:59:59",
        )
    return window_start.isoformat(), window_end.isoformat()


def default_initial_window(as_of: date | None = None) -> tuple[date, date]:
    """首次回溯：过去365天到上海当天（双闭区间，含当天）。"""
    current_date = as_of or datetime.now(SHANGHAI).date()
    return current_date - timedelta(days=INITIAL_BACKFILL_DAYS), current_date


def default_daily_windows(
    as_of: date | None = None,
    *,
    update_lookback_days: int | None = None,
) -> tuple[date, date, date, date]:
    """日常：一年创建范围内，只取最近 N 天更新的记录（默认 30 天）。"""
    created_start, end_date = default_initial_window(as_of)
    lookback = DAILY_UPDATE_LOOKBACK_DAYS if update_lookback_days is None else update_lookback_days
    if lookback <= 0:
        raise ValueError("update_lookback_days 必须为正数")
    updated_start = end_date - timedelta(days=lookback)
    return created_start, end_date, updated_start, end_date


# ---------------------------------------------------------------------------
# 通用 ODS 写入
# ---------------------------------------------------------------------------

def _insert_raw(
    connection,
    context: SourceContext,
    resource_code: str,
    source_record_id: str,
    record: dict[str, Any],
    sync_run_id: int,
    *,
    updated_field: str = "update_time",
) -> tuple[int, bool]:
    payload_hash = _payload_hash(record)
    source_created_at = _datetime(record.get("create_time"), SHANGHAI)
    source_updated_at = _datetime(
        record.get(updated_field) or record.get("gmt_modified"), SHANGHAI
    )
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
        (context.source_account_id, resource_code, source_record_id, payload_hash),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"raw id lookup failed for {resource_code}:{source_record_id}"
        )
    return int(row[0]), False


# ---------------------------------------------------------------------------
# 采购单：STG 主子表 + 物流
# ---------------------------------------------------------------------------

def _order_source_record_id(record: dict[str, Any]) -> str:
    order_sn = _text(record.get("order_sn"))
    if order_sn:
        return order_sn
    return f"payload:{_payload_hash(record)[:32]}"


def _item_keys(
    items: Iterable[dict[str, Any]],
) -> list[tuple[str, dict[str, Any]]]:
    """为明细构造稳定键，保留同内容重复行。"""
    seen: defaultdict[str, int] = defaultdict(int)
    result: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        source_item_id = _integer(item.get("id"))
        if source_item_id is not None:
            base_key = f"id:{source_item_id}"
        else:
            identity = {
                "sku": _text(item.get("sku")),
                "plan_sn": _text(item.get("plan_sn")),
                "fnsku": _text(item.get("fnsku")),
            }
            digest = hashlib.sha256(
                orjson.dumps(identity, option=orjson.OPT_SORT_KEYS)
            ).hexdigest()[:32]
            base_key = f"business:{digest}"
        seen[base_key] += 1
        suffix = f":{seen[base_key]}" if seen[base_key] > 1 else ""
        result.append((base_key + suffix, item))
    return result


def _document_item_keys(
    items: Iterable[dict[str, Any]],
    *,
    id_field: str,
    key_prefix: str,
    identity_fields: tuple[str, ...],
) -> list[tuple[str, dict[str, Any]]]:
    """收货单/入库单明细稳定键，逻辑与 _item_keys 一致，保留同内容重复行。"""
    seen: defaultdict[str, int] = defaultdict(int)
    result: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        source_id = _integer(item.get(id_field))
        if source_id is not None:
            base_key = f"{key_prefix}:{source_id}"
        else:
            identity = {
                field: _text(item.get(field)) for field in identity_fields
            }
            digest = hashlib.sha256(
                orjson.dumps(identity, option=orjson.OPT_SORT_KEYS)
            ).hexdigest()[:32]
            base_key = f"business:{digest}"
        seen[base_key] += 1
        suffix = f":{seen[base_key]}" if seen[base_key] > 1 else ""
        result.append((base_key + suffix, item))
    return result


def _upsert_stg_order(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
    sync_run_id: int,
) -> int:
    row = connection.execute(
        """
        INSERT INTO stg.lingxing_purchase_order (
            source_account_id, source_record_id, order_sn, custom_order_sn,
            supplier_id, supplier_name, opt_uid, opt_realname,
            auditor_uid, auditor_realname, last_uid, last_realname,
            status, status_text, status_shipped, status_shipped_text,
            pay_status, pay_status_text, is_tax, wid, ware_house_name,
            quantity_total, quantity_real, quantity_entry, quantity_receive,
            amount_total, total_price, payment, other_fee, shipping_price,
            purchase_currency, purchase_rate, icon, purchase_type,
            purchase_type_text, alibaba_order_sn, settlement_method,
            settlement_description, remark, reason, order_time, create_time,
            auditor_time, last_time, update_time, principal_uids,
            custom_fields, raw_id, sync_run_id, source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET custom_order_sn = EXCLUDED.custom_order_sn,
            supplier_id = EXCLUDED.supplier_id,
            supplier_name = EXCLUDED.supplier_name,
            opt_uid = EXCLUDED.opt_uid,
            opt_realname = EXCLUDED.opt_realname,
            auditor_uid = EXCLUDED.auditor_uid,
            auditor_realname = EXCLUDED.auditor_realname,
            last_uid = EXCLUDED.last_uid,
            last_realname = EXCLUDED.last_realname,
            status = EXCLUDED.status,
            status_text = EXCLUDED.status_text,
            status_shipped = EXCLUDED.status_shipped,
            status_shipped_text = EXCLUDED.status_shipped_text,
            pay_status = EXCLUDED.pay_status,
            pay_status_text = EXCLUDED.pay_status_text,
            is_tax = EXCLUDED.is_tax,
            wid = EXCLUDED.wid,
            ware_house_name = EXCLUDED.ware_house_name,
            quantity_total = EXCLUDED.quantity_total,
            quantity_real = EXCLUDED.quantity_real,
            quantity_entry = EXCLUDED.quantity_entry,
            quantity_receive = EXCLUDED.quantity_receive,
            amount_total = EXCLUDED.amount_total,
            total_price = EXCLUDED.total_price,
            payment = EXCLUDED.payment,
            other_fee = EXCLUDED.other_fee,
            shipping_price = EXCLUDED.shipping_price,
            purchase_currency = EXCLUDED.purchase_currency,
            purchase_rate = EXCLUDED.purchase_rate,
            icon = EXCLUDED.icon,
            purchase_type = EXCLUDED.purchase_type,
            purchase_type_text = EXCLUDED.purchase_type_text,
            alibaba_order_sn = EXCLUDED.alibaba_order_sn,
            settlement_method = EXCLUDED.settlement_method,
            settlement_description = EXCLUDED.settlement_description,
            remark = EXCLUDED.remark,
            reason = EXCLUDED.reason,
            order_time = EXCLUDED.order_time,
            create_time = EXCLUDED.create_time,
            auditor_time = EXCLUDED.auditor_time,
            last_time = EXCLUDED.last_time,
            update_time = EXCLUDED.update_time,
            principal_uids = EXCLUDED.principal_uids,
            custom_fields = EXCLUDED.custom_fields,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        RETURNING purchase_order_stg_id
        """,
        (
            context.source_account_id,
            _order_source_record_id(record),
            _text(record.get("order_sn")),
            _text(record.get("custom_order_sn")),
            _integer(record.get("supplier_id")),
            _text(record.get("supplier_name")),
            _integer(record.get("opt_uid")),
            _text(record.get("opt_realname")),
            _integer(record.get("auditor_uid")),
            _text(record.get("auditor_realname")),
            _integer(record.get("last_uid")),
            _text(record.get("last_realname")),
            _integer(record.get("status")),
            _text(record.get("status_text")),
            _integer(record.get("status_shipped")),
            _text(record.get("status_shipped_text")),
            _integer(record.get("pay_status")),
            _text(record.get("pay_status_text")),
            _integer(record.get("is_tax")),
            _integer(record.get("wid")),
            _text(record.get("ware_house_name")),
            _numeric(record.get("quantity_total")),
            _numeric(record.get("quantity_real")),
            _numeric(record.get("quantity_entry")),
            _numeric(record.get("quantity_receive")),
            _numeric(record.get("amount_total")),
            _numeric(record.get("total_price")),
            _numeric(record.get("payment")),
            _numeric(record.get("other_fee")),
            _numeric(record.get("shipping_price")),
            _text(record.get("purchase_currency")),
            _numeric(record.get("purchase_rate")),
            _text(record.get("icon")),
            _integer(record.get("purchase_type")),
            _text(record.get("purchase_type_text")),
            _text(record.get("alibaba_order_sn")),
            _integer(record.get("settlement_method")),
            _text(record.get("settlement_description")),
            _text(record.get("remark")),
            _text(record.get("reason")),
            _datetime(record.get("order_time"), SHANGHAI),
            _datetime(record.get("create_time"), SHANGHAI),
            _datetime(record.get("auditor_time"), SHANGHAI),
            _datetime(record.get("last_time"), SHANGHAI),
            _datetime(record.get("update_time"), SHANGHAI),
            Jsonb(record.get("principal_uids") or []),
            Jsonb(record.get("custom_fields") or []),
            raw_id,
            sync_run_id,
            Jsonb(record),
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"stg upsert failed for purchase order {_order_source_record_id(record)}"
        )
    return int(row[0])


def _replace_stg_order_items(
    connection,
    order_stg_id: int,
    record: dict[str, Any],
) -> int:
    connection.execute(
        "DELETE FROM stg.lingxing_purchase_order_item WHERE purchase_order_stg_id = %s",
        (order_stg_id,),
    )
    count = 0
    for source_item_key, item in _item_keys(
        _list_of_dicts(record.get("item_list"))
    ):
        connection.execute(
            """
            INSERT INTO stg.lingxing_purchase_order_item (
                purchase_order_stg_id, source_item_key, source_item_id,
                plan_sn, relation_purchase_plan, product_id, product_name,
                sku, fnsku, msku, sid, model, spu, spu_name, price, amount,
                tax_rate, quantity_plan, quantity_real, quantity_entry,
                quantity_receive, quantity_qc, quantity_qc_prepare,
                quantity_return, quantity_exchange, quantity_per_case,
                cases_num, wid, ware_house_name, expect_arrive_time,
                attribute, remark, is_delete, custom_fields, source_payload
            )
            VALUES (
                %s, %s, %s, %s, %s::text[], %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s
            )
            """,
            (
                order_stg_id,
                source_item_key,
                _integer(item.get("id")),
                _text(item.get("plan_sn")),
                _string_list(item.get("relation_purchase_plan")),
                _integer(item.get("product_id")),
                _text(item.get("product_name")),
                _text(item.get("sku")),
                _text(item.get("fnsku")),
                Jsonb(item.get("msku") or []),
                _integer(item.get("sid")),
                _text(item.get("model")),
                _text(item.get("spu")),
                _text(item.get("spu_name")),
                _numeric(item.get("price")),
                _numeric(item.get("amount")),
                _text(item.get("tax_rate")),
                _numeric(item.get("quantity_plan")),
                _numeric(item.get("quantity_real")),
                _numeric(item.get("quantity_entry")),
                _numeric(item.get("quantity_receive")),
                _numeric(item.get("quantity_qc")),
                _numeric(item.get("quantity_qc_prepare")),
                _numeric(item.get("quantity_return")),
                _numeric(item.get("quantity_exchange")),
                _numeric(item.get("quantity_per_case")),
                _numeric(item.get("cases_num")),
                _integer(item.get("wid")),
                _text(item.get("ware_house_name")),
                _date(item.get("expect_arrive_time")),
                _text(item.get("attribute")),
                _text(item.get("remark")),
                _integer(item.get("is_delete")),
                Jsonb(item.get("custom_fields") or []),
                Jsonb(item),
            ),
        )
        count += 1
    return count


def _replace_stg_order_logistics(
    connection,
    order_stg_id: int,
    record: dict[str, Any],
) -> int:
    connection.execute(
        "DELETE FROM stg.lingxing_purchase_order_logistics WHERE purchase_order_stg_id = %s",
        (order_stg_id,),
    )
    count = 0
    seen: defaultdict[str, int] = defaultdict(int)
    for index, logi in enumerate(
        _list_of_dicts(record.get("logistics_info"))
    ):
        pol_id = _text(logi.get("pol_id"))
        base_key = f"pol:{pol_id}" if pol_id else f"seq:{index}"
        seen[base_key] += 1
        suffix = f":{seen[base_key]}" if seen[base_key] > 1 else ""
        connection.execute(
            """
            INSERT INTO stg.lingxing_purchase_order_logistics (
                purchase_order_stg_id, source_logistics_key, pol_id,
                logistics_company, logistics_order_no, source_payload
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (
                order_stg_id,
                base_key + suffix,
                pol_id,
                _text(logi.get("logistics_company")),
                _text(logi.get("logistics_order_no")),
                Jsonb(logi),
            ),
        )
        count += 1
    return count


def _refresh_order_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> dict[str, int]:
    connection.execute(
        """
        INSERT INTO dwd.fact_purchase_order (
            source_account_id, source_record_id, order_sn, custom_order_sn,
            supplier_id, supplier_name, opt_uid, opt_realname,
            status, status_text, status_shipped, status_shipped_text,
            pay_status, pay_status_text, wid, ware_house_name,
            quantity_total, quantity_real, quantity_entry, quantity_receive,
            amount_total, total_price, purchase_currency, purchase_rate,
            purchase_type, purchase_type_text, remark, order_time,
            create_time, update_time, principal_uids, raw_id, sync_run_id
        )
        SELECT
            s.source_account_id, s.source_record_id, s.order_sn,
            s.custom_order_sn, s.supplier_id, s.supplier_name, s.opt_uid,
            s.opt_realname, s.status, s.status_text, s.status_shipped,
            s.status_shipped_text, s.pay_status, s.pay_status_text, s.wid,
            s.ware_house_name, s.quantity_total, s.quantity_real,
            s.quantity_entry, s.quantity_receive, s.amount_total,
            s.total_price, s.purchase_currency, s.purchase_rate,
            s.purchase_type, s.purchase_type_text, s.remark, s.order_time,
            s.create_time, s.update_time, s.principal_uids, s.raw_id,
            s.sync_run_id
        FROM stg.lingxing_purchase_order AS s
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET order_sn = EXCLUDED.order_sn,
            custom_order_sn = EXCLUDED.custom_order_sn,
            supplier_id = EXCLUDED.supplier_id,
            supplier_name = EXCLUDED.supplier_name,
            opt_uid = EXCLUDED.opt_uid,
            opt_realname = EXCLUDED.opt_realname,
            status = EXCLUDED.status,
            status_text = EXCLUDED.status_text,
            status_shipped = EXCLUDED.status_shipped,
            status_shipped_text = EXCLUDED.status_shipped_text,
            pay_status = EXCLUDED.pay_status,
            pay_status_text = EXCLUDED.pay_status_text,
            wid = EXCLUDED.wid,
            ware_house_name = EXCLUDED.ware_house_name,
            quantity_total = EXCLUDED.quantity_total,
            quantity_real = EXCLUDED.quantity_real,
            quantity_entry = EXCLUDED.quantity_entry,
            quantity_receive = EXCLUDED.quantity_receive,
            amount_total = EXCLUDED.amount_total,
            total_price = EXCLUDED.total_price,
            purchase_currency = EXCLUDED.purchase_currency,
            purchase_rate = EXCLUDED.purchase_rate,
            purchase_type = EXCLUDED.purchase_type,
            purchase_type_text = EXCLUDED.purchase_type_text,
            remark = EXCLUDED.remark,
            order_time = EXCLUDED.order_time,
            create_time = EXCLUDED.create_time,
            update_time = EXCLUDED.update_time,
            principal_uids = EXCLUDED.principal_uids,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    # 明细：先将本次涉及采购单的现有明细标记为非当前，再 upsert 回来。
    connection.execute(
        """
        UPDATE dwd.fact_purchase_order_item AS i
        SET is_current = false, updated_at = now()
        WHERE i.purchase_order_id IN (
            SELECT f.purchase_order_id
            FROM dwd.fact_purchase_order AS f
            JOIN stg.lingxing_purchase_order AS s
              ON s.source_account_id = f.source_account_id
             AND s.source_record_id = f.source_record_id
            WHERE s.source_account_id = %s AND s.sync_run_id = %s
        )
        """,
        (context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        INSERT INTO dwd.fact_purchase_order_item (
            purchase_order_id, source_item_key, source_item_id, plan_sn,
            relation_purchase_plan, product_sku_id, product_id, product_name,
            sku, fnsku, msku, spu, spu_name, price, amount, quantity_plan,
            quantity_real, quantity_entry, quantity_receive, quantity_qc,
            quantity_per_case, cases_num, wid, expect_arrive_time, remark,
            is_delete, attributes, is_current
        )
        SELECT
            f.purchase_order_id, i.source_item_key, i.source_item_id,
            i.plan_sn, i.relation_purchase_plan, ps.product_sku_id,
            i.product_id, i.product_name, i.sku, i.fnsku, i.msku, i.spu,
            i.spu_name, i.price, i.amount, i.quantity_plan, i.quantity_real,
            i.quantity_entry, i.quantity_receive, i.quantity_qc,
            i.quantity_per_case, i.cases_num, i.wid, i.expect_arrive_time,
            i.remark, i.is_delete,
            jsonb_build_object(
                'source_account_id', s.source_account_id,
                'source_record_id', s.source_record_id
            ),
            true
        FROM stg.lingxing_purchase_order_item AS i
        JOIN stg.lingxing_purchase_order AS s
          ON s.purchase_order_stg_id = i.purchase_order_stg_id
        JOIN dwd.fact_purchase_order AS f
          ON f.source_account_id = s.source_account_id
         AND f.source_record_id = s.source_record_id
        LEFT JOIN mdm.product_sku AS ps
          ON ps.business_sku = i.sku
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (purchase_order_id, source_item_key) DO UPDATE
        SET source_item_id = EXCLUDED.source_item_id,
            plan_sn = EXCLUDED.plan_sn,
            relation_purchase_plan = EXCLUDED.relation_purchase_plan,
            product_sku_id = EXCLUDED.product_sku_id,
            product_id = EXCLUDED.product_id,
            product_name = EXCLUDED.product_name,
            sku = EXCLUDED.sku,
            fnsku = EXCLUDED.fnsku,
            msku = EXCLUDED.msku,
            spu = EXCLUDED.spu,
            spu_name = EXCLUDED.spu_name,
            price = EXCLUDED.price,
            amount = EXCLUDED.amount,
            quantity_plan = EXCLUDED.quantity_plan,
            quantity_real = EXCLUDED.quantity_real,
            quantity_entry = EXCLUDED.quantity_entry,
            quantity_receive = EXCLUDED.quantity_receive,
            quantity_qc = EXCLUDED.quantity_qc,
            quantity_per_case = EXCLUDED.quantity_per_case,
            cases_num = EXCLUDED.cases_num,
            wid = EXCLUDED.wid,
            expect_arrive_time = EXCLUDED.expect_arrive_time,
            remark = EXCLUDED.remark,
            is_delete = EXCLUDED.is_delete,
            attributes = EXCLUDED.attributes,
            is_current = true,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    _refresh_order_exceptions(connection, context, sync_run_id)

    order_count = connection.execute(
        """
        SELECT count(*) FROM stg.lingxing_purchase_order
        WHERE source_account_id = %s AND sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]
    item_count = connection.execute(
        """
        SELECT count(*)
        FROM dwd.fact_purchase_order_item AS i
        JOIN dwd.fact_purchase_order AS f
          ON f.purchase_order_id = i.purchase_order_id
        WHERE f.sync_run_id = %s AND i.is_current
        """,
        (sync_run_id,),
    ).fetchone()[0]
    return {
        "dwd_orders": int(order_count),
        "dwd_order_items": int(item_count),
    }


def _refresh_order_exceptions(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> None:
    # 采购单明细 SKU 未映射到产品主数据（保留明细，仅记录异常）。
    connection.execute(
        """
        INSERT INTO meta.data_exception (
            exception_code, severity, source_account_id, resource_code,
            source_record_id, entity_type, entity_id, fingerprint,
            message, details
        )
        SELECT
            'purchase_order_item_unmapped',
            'warn',
            f.source_account_id,
            %s,
            f.source_record_id || ':' || i.source_item_key,
            'purchase_order_item',
            i.purchase_order_item_id,
            md5(
                'purchase_order_item_unmapped:' ||
                f.source_account_id::text || ':' ||
                f.source_record_id || ':' || i.source_item_key
            ),
            '采购单明细SKU未映射到产品主数据，明细已保留',
            jsonb_build_object('order_sn', f.order_sn, 'sku', i.sku)
        FROM dwd.fact_purchase_order_item AS i
        JOIN dwd.fact_purchase_order AS f
          ON f.purchase_order_id = i.purchase_order_id
        WHERE f.source_account_id = %s
          AND f.sync_run_id = %s
          AND i.is_current
          AND i.product_sku_id IS NULL
          AND COALESCE(i.is_delete, 0) = 0
          AND NULLIF(btrim(i.sku), '') IS NOT NULL
        ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
        DO UPDATE SET
            last_seen_at = now(),
            entity_id = EXCLUDED.entity_id,
            details = EXCLUDED.details,
            updated_at = now()
        """,
        (ORDER_RESOURCE_CODE, context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        UPDATE meta.data_exception AS e
        SET status = 'resolved', resolved_at = now(), updated_at = now()
        WHERE e.source_account_id = %s
          AND e.status IN ('open', 'assigned')
          AND e.exception_code = 'purchase_order_item_unmapped'
          AND EXISTS (
              SELECT 1
              FROM dwd.fact_purchase_order_item AS i
              JOIN dwd.fact_purchase_order AS f
                ON f.purchase_order_id = i.purchase_order_id
              WHERE f.source_account_id = e.source_account_id
                AND f.source_record_id || ':' || i.source_item_key =
                    e.source_record_id
                AND f.sync_run_id = %s
                AND i.is_current
                AND i.product_sku_id IS NOT NULL
          )
        """,
        (context.source_account_id, sync_run_id),
    )


# ---------------------------------------------------------------------------
# 采购计划：STG 扁平 + DWD
# ---------------------------------------------------------------------------

def _plan_source_record_id(record: dict[str, Any]) -> str:
    plan_sn = _text(record.get("plan_sn"))
    if plan_sn:
        return plan_sn
    return f"payload:{_payload_hash(record)[:32]}"


def _upsert_stg_plan(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
    sync_run_id: int,
) -> int:
    row = connection.execute(
        """
        INSERT INTO stg.lingxing_purchase_plan (
            source_account_id, source_record_id, plan_sn, ppg_sn, status,
            status_text, product_id, product_name, sku, fnsku, msku, spu,
            spu_name, sid, seller_name, marketplace, supplier_id,
            supplier_name, purchaser_id, purchaser_name, wid, warehouse_name,
            cg_uid, cg_opt_username, creator_uid, creator_real_name,
            cg_box_pcs, quantity_plan, expect_arrive_time, is_combo, is_aux,
            is_related_process_plan, plan_remark, remark, pic_url, attribute,
            custom_fields, file, create_time, update_time, raw_id,
            sync_run_id, source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s
        )
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET ppg_sn = EXCLUDED.ppg_sn,
            status = EXCLUDED.status,
            status_text = EXCLUDED.status_text,
            product_id = EXCLUDED.product_id,
            product_name = EXCLUDED.product_name,
            sku = EXCLUDED.sku,
            fnsku = EXCLUDED.fnsku,
            msku = EXCLUDED.msku,
            spu = EXCLUDED.spu,
            spu_name = EXCLUDED.spu_name,
            sid = EXCLUDED.sid,
            seller_name = EXCLUDED.seller_name,
            marketplace = EXCLUDED.marketplace,
            supplier_id = EXCLUDED.supplier_id,
            supplier_name = EXCLUDED.supplier_name,
            purchaser_id = EXCLUDED.purchaser_id,
            purchaser_name = EXCLUDED.purchaser_name,
            wid = EXCLUDED.wid,
            warehouse_name = EXCLUDED.warehouse_name,
            cg_uid = EXCLUDED.cg_uid,
            cg_opt_username = EXCLUDED.cg_opt_username,
            creator_uid = EXCLUDED.creator_uid,
            creator_real_name = EXCLUDED.creator_real_name,
            cg_box_pcs = EXCLUDED.cg_box_pcs,
            quantity_plan = EXCLUDED.quantity_plan,
            expect_arrive_time = EXCLUDED.expect_arrive_time,
            is_combo = EXCLUDED.is_combo,
            is_aux = EXCLUDED.is_aux,
            is_related_process_plan = EXCLUDED.is_related_process_plan,
            plan_remark = EXCLUDED.plan_remark,
            remark = EXCLUDED.remark,
            pic_url = EXCLUDED.pic_url,
            attribute = EXCLUDED.attribute,
            custom_fields = EXCLUDED.custom_fields,
            file = EXCLUDED.file,
            create_time = EXCLUDED.create_time,
            update_time = EXCLUDED.update_time,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        RETURNING purchase_plan_stg_id
        """,
        (
            context.source_account_id,
            _plan_source_record_id(record),
            _text(record.get("plan_sn")),
            _text(record.get("ppg_sn")),
            _integer(record.get("status")),
            _text(record.get("status_text")),
            _integer(record.get("product_id")),
            _text(record.get("product_name")),
            _text(record.get("sku")),
            _text(record.get("fnsku")),
            Jsonb(record.get("msku") or []),
            _text(record.get("spu")),
            _text(record.get("spu_name")),
            _integer(record.get("sid")),
            _text(record.get("seller_name")),
            _text(record.get("marketplace")),
            _integer(record.get("supplier_id")),
            _text(record.get("supplier_name")),
            _integer(record.get("purchaser_id")),
            _text(record.get("purchaser_name")),
            _integer(record.get("wid")),
            _text(record.get("warehouse_name")),
            _integer(record.get("cg_uid")),
            _text(record.get("cg_opt_username")),
            _integer(record.get("creator_uid")),
            _text(record.get("creator_real_name")),
            _numeric(record.get("cg_box_pcs")),
            _numeric(record.get("quantity_plan")),
            _date(record.get("expect_arrive_time")),
            _integer(record.get("is_combo")),
            _integer(record.get("is_aux")),
            _integer(record.get("is_related_process_plan")),
            _text(record.get("plan_remark")),
            _text(record.get("remark")),
            _text(record.get("pic_url")),
            Jsonb(record.get("attribute") or []),
            Jsonb(record.get("custom_fields") or []),
            Jsonb(record.get("file") or []),
            _datetime(record.get("create_time"), SHANGHAI),
            _datetime(record.get("update_time") or record.get("gmt_modified"), SHANGHAI),
            raw_id,
            sync_run_id,
            Jsonb(record),
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"stg upsert failed for purchase plan {_plan_source_record_id(record)}"
        )
    return int(row[0])


def _refresh_plan_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> dict[str, int]:
    connection.execute(
        """
        INSERT INTO dwd.fact_purchase_plan (
            source_account_id, source_record_id, plan_sn, ppg_sn, status,
            status_text, product_sku_id, product_id, product_name, sku,
            fnsku, msku, spu, spu_name, sid, seller_name, marketplace,
            supplier_id, supplier_name, purchaser_id, purchaser_name, wid,
            warehouse_name, cg_uid, cg_opt_username, creator_real_name, cg_box_pcs,
            quantity_plan, expect_arrive_time, is_combo, is_aux, plan_remark,
            create_time, update_time, raw_id, sync_run_id, is_current
        )
        SELECT
            s.source_account_id, s.source_record_id, s.plan_sn, s.ppg_sn,
            s.status, s.status_text, ps.product_sku_id, s.product_id,
            s.product_name, s.sku, s.fnsku, s.msku, s.spu, s.spu_name, s.sid,
            s.seller_name, s.marketplace, s.supplier_id, s.supplier_name,
            s.purchaser_id, s.purchaser_name, s.wid, s.warehouse_name,
            s.cg_uid, s.cg_opt_username, s.creator_real_name, s.cg_box_pcs, s.quantity_plan,
            s.expect_arrive_time, s.is_combo, s.is_aux, s.plan_remark,
            s.create_time, s.update_time, s.raw_id, s.sync_run_id, true
        FROM stg.lingxing_purchase_plan AS s
        LEFT JOIN mdm.product_sku AS ps ON ps.business_sku = s.sku
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET plan_sn = EXCLUDED.plan_sn,
            ppg_sn = EXCLUDED.ppg_sn,
            status = EXCLUDED.status,
            status_text = EXCLUDED.status_text,
            product_sku_id = EXCLUDED.product_sku_id,
            product_id = EXCLUDED.product_id,
            product_name = EXCLUDED.product_name,
            sku = EXCLUDED.sku,
            fnsku = EXCLUDED.fnsku,
            msku = EXCLUDED.msku,
            spu = EXCLUDED.spu,
            spu_name = EXCLUDED.spu_name,
            sid = EXCLUDED.sid,
            seller_name = EXCLUDED.seller_name,
            marketplace = EXCLUDED.marketplace,
            supplier_id = EXCLUDED.supplier_id,
            supplier_name = EXCLUDED.supplier_name,
            purchaser_id = EXCLUDED.purchaser_id,
            purchaser_name = EXCLUDED.purchaser_name,
            wid = EXCLUDED.wid,
            warehouse_name = EXCLUDED.warehouse_name,
            cg_uid = EXCLUDED.cg_uid,
            cg_opt_username = EXCLUDED.cg_opt_username,
            creator_real_name = EXCLUDED.creator_real_name,
            cg_box_pcs = EXCLUDED.cg_box_pcs,
            quantity_plan = EXCLUDED.quantity_plan,
            expect_arrive_time = EXCLUDED.expect_arrive_time,
            is_combo = EXCLUDED.is_combo,
            is_aux = EXCLUDED.is_aux,
            plan_remark = EXCLUDED.plan_remark,
            create_time = EXCLUDED.create_time,
            update_time = EXCLUDED.update_time,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            is_current = true,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )
    plan_count = connection.execute(
        """
        SELECT count(*) FROM stg.lingxing_purchase_plan
        WHERE source_account_id = %s AND sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]
    return {"dwd_plans": int(plan_count)}


# ---------------------------------------------------------------------------
# 收货单：STG 主子表 + DWD（解析到采购单明细行）
# ---------------------------------------------------------------------------

def _receipt_source_record_id(record: dict[str, Any]) -> str:
    order_sn = _text(record.get("order_sn"))
    if order_sn:
        return order_sn
    return f"payload:{_payload_hash(record)[:32]}"


def _upsert_stg_receipt(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
    sync_run_id: int,
) -> int:
    row = connection.execute(
        """
        INSERT INTO stg.lingxing_purchase_receipt (
            source_account_id, source_record_id, order_sn, status,
            create_uid, create_realname, create_time,
            receive_time, receive_uid, receive_realname,
            wid, order_type, qc_type, business_order_sn,
            inbound_order_sns, supplier_id, logistics_company,
            logistics_order_no, expect_arrival_time,
            shipping_currency, shipping_cost, other_currency, other_fee,
            opt_uid, opt_realname, remark, raw_id, sync_run_id, source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s::text[], %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET order_sn = EXCLUDED.order_sn,
            status = EXCLUDED.status,
            create_uid = EXCLUDED.create_uid,
            create_realname = EXCLUDED.create_realname,
            create_time = EXCLUDED.create_time,
            receive_time = EXCLUDED.receive_time,
            receive_uid = EXCLUDED.receive_uid,
            receive_realname = EXCLUDED.receive_realname,
            wid = EXCLUDED.wid,
            order_type = EXCLUDED.order_type,
            qc_type = EXCLUDED.qc_type,
            business_order_sn = EXCLUDED.business_order_sn,
            inbound_order_sns = EXCLUDED.inbound_order_sns,
            supplier_id = EXCLUDED.supplier_id,
            logistics_company = EXCLUDED.logistics_company,
            logistics_order_no = EXCLUDED.logistics_order_no,
            expect_arrival_time = EXCLUDED.expect_arrival_time,
            shipping_currency = EXCLUDED.shipping_currency,
            shipping_cost = EXCLUDED.shipping_cost,
            other_currency = EXCLUDED.other_currency,
            other_fee = EXCLUDED.other_fee,
            opt_uid = EXCLUDED.opt_uid,
            opt_realname = EXCLUDED.opt_realname,
            remark = EXCLUDED.remark,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        RETURNING purchase_receipt_stg_id
        """,
        (
            context.source_account_id,
            _receipt_source_record_id(record),
            _text(record.get("order_sn")),
            _integer(record.get("status")),
            _integer(record.get("create_uid")),
            _text(record.get("create_realname")),
            _datetime(record.get("create_time"), SHANGHAI),
            _datetime(record.get("receive_time"), SHANGHAI),
            _integer(record.get("receive_uid")),
            _text(record.get("receive_realname")),
            _integer(record.get("wid")),
            _integer(record.get("order_type")),
            _integer(record.get("qc_type")),
            _text(record.get("business_order_sn")),
            _string_list(record.get("inbound_order_sns")),
            _integer(record.get("supplier_id")),
            _text(record.get("logistics_company")),
            _text(record.get("logistics_order_no")),
            _date(record.get("expect_arrival_time")),
            _text(record.get("shipping_currency")),
            _numeric(record.get("shipping_cost")),
            _text(record.get("other_currency")),
            _numeric(record.get("other_fee")),
            _integer(record.get("opt_uid")),
            _text(record.get("opt_realname")),
            _text(record.get("remark")),
            raw_id,
            sync_run_id,
            Jsonb(record),
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"stg upsert failed for purchase receipt "
            f"{_receipt_source_record_id(record)}"
        )
    return int(row[0])


def _replace_stg_receipt_items(
    connection,
    receipt_stg_id: int,
    record: dict[str, Any],
) -> int:
    connection.execute(
        "DELETE FROM stg.lingxing_purchase_receipt_item "
        "WHERE purchase_receipt_stg_id = %s",
        (receipt_stg_id,),
    )
    count = 0
    for source_item_key, item in _document_item_keys(
        _list_of_dicts(record.get("item_list")),
        id_field="item_id",
        key_prefix="ri",
        identity_fields=("sku", "order_item_id", "fnsku"),
    ):
        connection.execute(
            """
            INSERT INTO stg.lingxing_purchase_receipt_item (
                purchase_receipt_stg_id, source_item_key, item_id,
                order_item_id, product_name, sku, fnsku, seller_id,
                notice_num_total, product_receive_num,
                quantity_qc_prepare, quantity_qc_already,
                quality_examine_status, qc_sn, remark, source_payload
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::text[], %s, %s)
            """,
            (
                receipt_stg_id,
                source_item_key,
                _integer(item.get("item_id")),
                _integer(item.get("order_item_id")),
                _text(item.get("product_name")),
                _text(item.get("sku")),
                _text(item.get("fnsku")),
                _text(item.get("seller_id")),
                _numeric(item.get("notice_num_total")),
                _numeric(item.get("product_receive_num")),
                _numeric(item.get("quantity_qc_prepare")),
                _numeric(item.get("quantity_qc_already")),
                _integer(item.get("quality_examine_status")),
                _string_list(item.get("qc_sn")),
                _text(item.get("remark")),
                Jsonb(item),
            ),
        )
        count += 1
    return count


def _refresh_receipt_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> dict[str, int]:
    connection.execute(
        """
        INSERT INTO dwd.fact_purchase_receipt (
            source_account_id, source_record_id, order_sn, status,
            create_uid, create_realname, create_time,
            receive_time, receive_uid, receive_realname,
            wid, order_type, qc_type, business_order_sn,
            inbound_order_sns, supplier_id, logistics_company,
            logistics_order_no, expect_arrival_time,
            shipping_currency, shipping_cost, other_currency, other_fee,
            opt_uid, opt_realname, remark, raw_id, sync_run_id
        )
        SELECT
            s.source_account_id, s.source_record_id, s.order_sn, s.status,
            s.create_uid, s.create_realname, s.create_time,
            s.receive_time, s.receive_uid, s.receive_realname,
            s.wid, s.order_type, s.qc_type, s.business_order_sn,
            s.inbound_order_sns, s.supplier_id, s.logistics_company,
            s.logistics_order_no, s.expect_arrival_time,
            s.shipping_currency, s.shipping_cost, s.other_currency,
            s.other_fee, s.opt_uid, s.opt_realname, s.remark,
            s.raw_id, s.sync_run_id
        FROM stg.lingxing_purchase_receipt AS s
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET order_sn = EXCLUDED.order_sn,
            status = EXCLUDED.status,
            create_uid = EXCLUDED.create_uid,
            create_realname = EXCLUDED.create_realname,
            create_time = EXCLUDED.create_time,
            receive_time = EXCLUDED.receive_time,
            receive_uid = EXCLUDED.receive_uid,
            receive_realname = EXCLUDED.receive_realname,
            wid = EXCLUDED.wid,
            order_type = EXCLUDED.order_type,
            qc_type = EXCLUDED.qc_type,
            business_order_sn = EXCLUDED.business_order_sn,
            inbound_order_sns = EXCLUDED.inbound_order_sns,
            supplier_id = EXCLUDED.supplier_id,
            logistics_company = EXCLUDED.logistics_company,
            logistics_order_no = EXCLUDED.logistics_order_no,
            expect_arrival_time = EXCLUDED.expect_arrival_time,
            shipping_currency = EXCLUDED.shipping_currency,
            shipping_cost = EXCLUDED.shipping_cost,
            other_currency = EXCLUDED.other_currency,
            other_fee = EXCLUDED.other_fee,
            opt_uid = EXCLUDED.opt_uid,
            opt_realname = EXCLUDED.opt_realname,
            remark = EXCLUDED.remark,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    # 明细：先将本次涉及收货单的现有明细标记为非当前，再 upsert 回来。
    connection.execute(
        """
        UPDATE dwd.fact_purchase_receipt_item AS i
        SET is_current = false, updated_at = now()
        WHERE i.purchase_receipt_id IN (
            SELECT f.purchase_receipt_id
            FROM dwd.fact_purchase_receipt AS f
            JOIN stg.lingxing_purchase_receipt AS s
              ON s.source_account_id = f.source_account_id
             AND s.source_record_id = f.source_record_id
            WHERE s.source_account_id = %s AND s.sync_run_id = %s
        )
        """,
        (context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        INSERT INTO dwd.fact_purchase_receipt_item (
            purchase_receipt_id, source_item_key, item_id, order_item_id,
            purchase_order_item_id, product_sku_id, product_name, sku,
            fnsku, seller_id, notice_num_total, product_receive_num,
            quantity_qc_prepare, quantity_qc_already,
            quality_examine_status, qc_sn, remark, attributes, is_current
        )
        SELECT
            f.purchase_receipt_id, i.source_item_key, i.item_id,
            i.order_item_id, resolved.purchase_order_item_id,
            ps.product_sku_id, i.product_name, i.sku, i.fnsku, i.seller_id,
            i.notice_num_total, i.product_receive_num,
            i.quantity_qc_prepare, i.quantity_qc_already,
            i.quality_examine_status, i.qc_sn, i.remark,
            jsonb_build_object(
                'source_account_id', s.source_account_id,
                'source_record_id', s.source_record_id
            ),
            true
        FROM stg.lingxing_purchase_receipt_item AS i
        JOIN stg.lingxing_purchase_receipt AS s
          ON s.purchase_receipt_stg_id = i.purchase_receipt_stg_id
        JOIN dwd.fact_purchase_receipt AS f
          ON f.source_account_id = s.source_account_id
         AND f.source_record_id = s.source_record_id
        LEFT JOIN LATERAL (
            -- source_item_id 仅采购单内唯一：先按来源单号限定单头，再取当前明细行。
            SELECT poi.purchase_order_item_id
            FROM dwd.fact_purchase_order_item AS poi
            JOIN dwd.fact_purchase_order AS po
              ON po.purchase_order_id = poi.purchase_order_id
            WHERE po.source_account_id = s.source_account_id
              AND po.order_sn = s.business_order_sn
              AND poi.source_item_id = i.order_item_id
              AND poi.is_current
            LIMIT 1
        ) AS resolved ON true
        LEFT JOIN mdm.product_sku AS ps
          ON ps.business_sku = i.sku
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (purchase_receipt_id, source_item_key) DO UPDATE
        SET item_id = EXCLUDED.item_id,
            order_item_id = EXCLUDED.order_item_id,
            purchase_order_item_id = EXCLUDED.purchase_order_item_id,
            product_sku_id = EXCLUDED.product_sku_id,
            product_name = EXCLUDED.product_name,
            sku = EXCLUDED.sku,
            fnsku = EXCLUDED.fnsku,
            seller_id = EXCLUDED.seller_id,
            notice_num_total = EXCLUDED.notice_num_total,
            product_receive_num = EXCLUDED.product_receive_num,
            quantity_qc_prepare = EXCLUDED.quantity_qc_prepare,
            quantity_qc_already = EXCLUDED.quantity_qc_already,
            quality_examine_status = EXCLUDED.quality_examine_status,
            qc_sn = EXCLUDED.qc_sn,
            remark = EXCLUDED.remark,
            attributes = EXCLUDED.attributes,
            is_current = true,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    _refresh_receipt_exceptions(connection, context, sync_run_id)

    receipt_count = connection.execute(
        """
        SELECT count(*) FROM stg.lingxing_purchase_receipt
        WHERE source_account_id = %s AND sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]
    item_count = connection.execute(
        """
        SELECT count(*)
        FROM dwd.fact_purchase_receipt_item AS i
        JOIN dwd.fact_purchase_receipt AS f
          ON f.purchase_receipt_id = i.purchase_receipt_id
        WHERE f.sync_run_id = %s AND i.is_current
        """,
        (sync_run_id,),
    ).fetchone()[0]
    return {
        "dwd_receipts": int(receipt_count),
        "dwd_receipt_items": int(item_count),
    }


def _refresh_receipt_exceptions(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> None:
    # 收货明细带采购单子项id但解析不到采购单明细（保留明细，仅记录异常）。
    connection.execute(
        """
        INSERT INTO meta.data_exception (
            exception_code, severity, source_account_id, resource_code,
            source_record_id, entity_type, entity_id, fingerprint,
            message, details
        )
        SELECT
            'purchase_receipt_item_unlinked',
            'warn',
            f.source_account_id,
            %s,
            f.source_record_id || ':' || i.source_item_key,
            'purchase_receipt_item',
            i.purchase_receipt_item_id,
            md5(
                'purchase_receipt_item_unlinked:' ||
                f.source_account_id::text || ':' ||
                f.source_record_id || ':' || i.source_item_key
            ),
            '收货明细未能解析到采购单明细行，明细已保留',
            jsonb_build_object(
                'order_sn', f.order_sn,
                'business_order_sn', f.business_order_sn,
                'order_item_id', i.order_item_id,
                'sku', i.sku
            )
        FROM dwd.fact_purchase_receipt_item AS i
        JOIN dwd.fact_purchase_receipt AS f
          ON f.purchase_receipt_id = i.purchase_receipt_id
        WHERE f.source_account_id = %s
          AND f.sync_run_id = %s
          AND i.is_current
          AND i.purchase_order_item_id IS NULL
          AND i.order_item_id IS NOT NULL
          AND NULLIF(btrim(COALESCE(f.business_order_sn, '')), '') IS NOT NULL
        ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
        DO UPDATE SET
            last_seen_at = now(),
            entity_id = EXCLUDED.entity_id,
            details = EXCLUDED.details,
            updated_at = now()
        """,
        (RECEIPT_RESOURCE_CODE, context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        UPDATE meta.data_exception AS e
        SET status = 'resolved', resolved_at = now(), updated_at = now()
        WHERE e.source_account_id = %s
          AND e.status IN ('open', 'assigned')
          AND e.exception_code = 'purchase_receipt_item_unlinked'
          AND EXISTS (
              SELECT 1
              FROM dwd.fact_purchase_receipt_item AS i
              JOIN dwd.fact_purchase_receipt AS f
                ON f.purchase_receipt_id = i.purchase_receipt_id
              WHERE f.source_account_id = e.source_account_id
                AND f.source_record_id || ':' || i.source_item_key =
                    e.source_record_id
                AND f.sync_run_id = %s
                AND i.is_current
                AND i.purchase_order_item_id IS NOT NULL
          )
        """,
        (context.source_account_id, sync_run_id),
    )


# ---------------------------------------------------------------------------
# 入库单（仓储）：STG 主子表 + DWD（解析到采购单明细行）
# ---------------------------------------------------------------------------

def _inbound_source_record_id(record: dict[str, Any]) -> str:
    order_sn = _text(record.get("order_sn"))
    if order_sn:
        return order_sn
    return f"payload:{_payload_hash(record)[:32]}"


def _upsert_stg_inbound(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
    sync_run_id: int,
) -> int:
    row = connection.execute(
        """
        INSERT INTO stg.lingxing_inbound_order (
            source_account_id, source_record_id, order_sn, status,
            status_text, type, type_text, custom_type_id, custom_type_name,
            wid, ware_house_name, purchase_order_sn, custom_purchase_order_sn,
            receipt_order_sn, opt_uid, opt_time, opt_realname, inbound_time,
            commit_uid, commit_realname, commit_time, revoke_uid,
            revoke_realname, revoke_time, create_uid, create_realname,
            create_time, supplier_id, supplier_name, source_sn,
            order_amount, cg_uid, cg_realname, return_price, currency,
            other_fee, fee_part_type, fee_part_type_text,
            inbound_idempotent_code, increment_time, origin_purchase_rate,
            origin_shipping_currency, origin_shipping_fee, custom_fields,
            raw_id, sync_run_id, source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s
        )
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET order_sn = EXCLUDED.order_sn,
            status = EXCLUDED.status,
            status_text = EXCLUDED.status_text,
            type = EXCLUDED.type,
            type_text = EXCLUDED.type_text,
            custom_type_id = EXCLUDED.custom_type_id,
            custom_type_name = EXCLUDED.custom_type_name,
            wid = EXCLUDED.wid,
            ware_house_name = EXCLUDED.ware_house_name,
            purchase_order_sn = EXCLUDED.purchase_order_sn,
            custom_purchase_order_sn = EXCLUDED.custom_purchase_order_sn,
            receipt_order_sn = EXCLUDED.receipt_order_sn,
            opt_uid = EXCLUDED.opt_uid,
            opt_time = EXCLUDED.opt_time,
            opt_realname = EXCLUDED.opt_realname,
            inbound_time = EXCLUDED.inbound_time,
            commit_uid = EXCLUDED.commit_uid,
            commit_realname = EXCLUDED.commit_realname,
            commit_time = EXCLUDED.commit_time,
            revoke_uid = EXCLUDED.revoke_uid,
            revoke_realname = EXCLUDED.revoke_realname,
            revoke_time = EXCLUDED.revoke_time,
            create_uid = EXCLUDED.create_uid,
            create_realname = EXCLUDED.create_realname,
            create_time = EXCLUDED.create_time,
            supplier_id = EXCLUDED.supplier_id,
            supplier_name = EXCLUDED.supplier_name,
            source_sn = EXCLUDED.source_sn,
            order_amount = EXCLUDED.order_amount,
            cg_uid = EXCLUDED.cg_uid,
            cg_realname = EXCLUDED.cg_realname,
            return_price = EXCLUDED.return_price,
            currency = EXCLUDED.currency,
            other_fee = EXCLUDED.other_fee,
            fee_part_type = EXCLUDED.fee_part_type,
            fee_part_type_text = EXCLUDED.fee_part_type_text,
            inbound_idempotent_code = EXCLUDED.inbound_idempotent_code,
            increment_time = EXCLUDED.increment_time,
            origin_purchase_rate = EXCLUDED.origin_purchase_rate,
            origin_shipping_currency = EXCLUDED.origin_shipping_currency,
            origin_shipping_fee = EXCLUDED.origin_shipping_fee,
            custom_fields = EXCLUDED.custom_fields,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        RETURNING inbound_order_stg_id
        """,
        (
            context.source_account_id,
            _inbound_source_record_id(record),
            _text(record.get("order_sn")),
            _integer(record.get("status")),
            _text(record.get("status_text")),
            _integer(record.get("type")),
            _text(record.get("type_text")),
            _integer(record.get("custom_type_id")),
            _text(record.get("custom_type_name")),
            _integer(record.get("wid")),
            _text(record.get("ware_house_name")),
            _text(record.get("purchase_order_sn")),
            _text(record.get("custom_purchase_order_sn")),
            _text(record.get("receipt_order_sn")),
            _integer(record.get("opt_uid")),
            _datetime(record.get("opt_time"), SHANGHAI),
            _text(record.get("opt_realname")),
            _datetime(record.get("inbound_time"), SHANGHAI),
            _integer(record.get("commit_uid")),
            _text(record.get("commit_realname")),
            _datetime(record.get("commit_time"), SHANGHAI),
            _integer(record.get("revoke_uid")),
            _text(record.get("revoke_realname")),
            _datetime(record.get("revoke_time"), SHANGHAI),
            _integer(record.get("create_uid")),
            _text(record.get("create_realname")),
            _datetime(record.get("create_time"), SHANGHAI),
            _integer(record.get("supplier_id")),
            _text(record.get("supplier_name")),
            _text(record.get("source_sn")),
            _numeric(record.get("order_amount")),
            _integer(record.get("cg_uid")),
            _text(record.get("cg_realname")),
            _numeric(record.get("return_price")),
            _text(record.get("currency")),
            _numeric(record.get("other_fee")),
            _text(record.get("fee_part_type")),
            _text(record.get("fee_part_type_text")),
            _text(record.get("inbound_idempotent_code")),
            _datetime(record.get("increment_time"), SHANGHAI),
            _numeric(record.get("origin_purchase_rate")),
            _text(record.get("origin_shipping_currency")),
            _numeric(record.get("origin_shipping_fee")),
            Jsonb(record.get("custom_fields") or []),
            raw_id,
            sync_run_id,
            Jsonb(record),
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"stg upsert failed for inbound order "
            f"{_inbound_source_record_id(record)}"
        )
    return int(row[0])


def _replace_stg_inbound_items(
    connection,
    inbound_stg_id: int,
    record: dict[str, Any],
) -> int:
    connection.execute(
        "DELETE FROM stg.lingxing_inbound_order_item "
        "WHERE inbound_order_stg_id = %s",
        (inbound_stg_id,),
    )
    count = 0
    for source_item_key, item in _document_item_keys(
        _list_of_dicts(record.get("item_list")),
        id_field="purchase_item_id",
        key_prefix="poi",
        identity_fields=("sku", "fnsku"),
    ):
        connection.execute(
            """
            INSERT INTO stg.lingxing_inbound_order_item (
                inbound_order_stg_id, source_item_key, purchase_item_id,
                sku, product_name, fnsku, seller_id, price, amount,
                fee_cost, product_good_num, product_bad_num, product_qc_num,
                product_total, product_amounts, product_onshelf_num,
                product_shelf_num, single_fee, single_stock_cost,
                unit_head_fee, head_way_fee, product_remark, custom_fields,
                source_payload
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s
            )
            """,
            (
                inbound_stg_id,
                source_item_key,
                _integer(item.get("purchase_item_id")),
                _text(item.get("sku")),
                _text(item.get("product_name")),
                _text(item.get("fnsku")),
                _text(item.get("seller_id")),
                _numeric(item.get("price")),
                _numeric(item.get("amount")),
                _numeric(item.get("fee_cost")),
                _numeric(item.get("product_good_num")),
                _numeric(item.get("product_bad_num")),
                _numeric(item.get("product_qc_num")),
                _numeric(item.get("product_total")),
                _numeric(item.get("product_amounts")),
                _numeric(item.get("product_onshelf_num")),
                _numeric(item.get("product_shelf_num")),
                _numeric(item.get("single_fee")),
                _numeric(item.get("single_stock_cost")),
                _numeric(item.get("unit_head_fee")),
                _numeric(item.get("head_way_fee")),
                _text(item.get("product_remark")),
                Jsonb(item.get("custom_fields") or []),
                Jsonb(item),
            ),
        )
        count += 1
    return count


def _refresh_inbound_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> dict[str, int]:
    connection.execute(
        """
        INSERT INTO dwd.fact_inbound_order (
            source_account_id, source_record_id, order_sn, status,
            status_text, type, type_text, custom_type_id, custom_type_name,
            wid, ware_house_name, purchase_order_sn, custom_purchase_order_sn,
            receipt_order_sn, opt_uid, opt_time, opt_realname, inbound_time,
            commit_time, revoke_time, create_time,
            supplier_id, supplier_name, source_sn,
            order_amount, cg_uid, cg_realname, return_price, currency,
            other_fee, fee_part_type, fee_part_type_text,
            inbound_idempotent_code, increment_time, origin_purchase_rate,
            origin_shipping_currency, origin_shipping_fee, custom_fields,
            raw_id, sync_run_id
        )
        SELECT
            s.source_account_id, s.source_record_id, s.order_sn, s.status,
            s.status_text, s.type, s.type_text, s.custom_type_id,
            s.custom_type_name, s.wid, s.ware_house_name,
            s.purchase_order_sn, s.custom_purchase_order_sn,
            s.receipt_order_sn, s.opt_uid, s.opt_time, s.opt_realname,
            s.inbound_time, s.commit_time, s.revoke_time, s.create_time,
            s.supplier_id, s.supplier_name, s.source_sn,
            s.order_amount, s.cg_uid, s.cg_realname, s.return_price,
            s.currency, s.other_fee, s.fee_part_type, s.fee_part_type_text,
            s.inbound_idempotent_code, s.increment_time,
            s.origin_purchase_rate, s.origin_shipping_currency,
            s.origin_shipping_fee, s.custom_fields, s.raw_id, s.sync_run_id
        FROM stg.lingxing_inbound_order AS s
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET order_sn = EXCLUDED.order_sn,
            status = EXCLUDED.status,
            status_text = EXCLUDED.status_text,
            type = EXCLUDED.type,
            type_text = EXCLUDED.type_text,
            custom_type_id = EXCLUDED.custom_type_id,
            custom_type_name = EXCLUDED.custom_type_name,
            wid = EXCLUDED.wid,
            ware_house_name = EXCLUDED.ware_house_name,
            purchase_order_sn = EXCLUDED.purchase_order_sn,
            custom_purchase_order_sn = EXCLUDED.custom_purchase_order_sn,
            receipt_order_sn = EXCLUDED.receipt_order_sn,
            opt_uid = EXCLUDED.opt_uid,
            opt_time = EXCLUDED.opt_time,
            opt_realname = EXCLUDED.opt_realname,
            inbound_time = EXCLUDED.inbound_time,
            commit_time = EXCLUDED.commit_time,
            revoke_time = EXCLUDED.revoke_time,
            create_time = EXCLUDED.create_time,
            supplier_id = EXCLUDED.supplier_id,
            supplier_name = EXCLUDED.supplier_name,
            source_sn = EXCLUDED.source_sn,
            order_amount = EXCLUDED.order_amount,
            cg_uid = EXCLUDED.cg_uid,
            cg_realname = EXCLUDED.cg_realname,
            return_price = EXCLUDED.return_price,
            currency = EXCLUDED.currency,
            other_fee = EXCLUDED.other_fee,
            fee_part_type = EXCLUDED.fee_part_type,
            fee_part_type_text = EXCLUDED.fee_part_type_text,
            inbound_idempotent_code = EXCLUDED.inbound_idempotent_code,
            increment_time = EXCLUDED.increment_time,
            origin_purchase_rate = EXCLUDED.origin_purchase_rate,
            origin_shipping_currency = EXCLUDED.origin_shipping_currency,
            origin_shipping_fee = EXCLUDED.origin_shipping_fee,
            custom_fields = EXCLUDED.custom_fields,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    # 明细：先将本次涉及入库单的现有明细标记为非当前，再 upsert 回来。
    connection.execute(
        """
        UPDATE dwd.fact_inbound_order_item AS i
        SET is_current = false, updated_at = now()
        WHERE i.inbound_order_id IN (
            SELECT f.inbound_order_id
            FROM dwd.fact_inbound_order AS f
            JOIN stg.lingxing_inbound_order AS s
              ON s.source_account_id = f.source_account_id
             AND s.source_record_id = f.source_record_id
            WHERE s.source_account_id = %s AND s.sync_run_id = %s
        )
        """,
        (context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        INSERT INTO dwd.fact_inbound_order_item (
            inbound_order_id, source_item_key, purchase_item_id,
            purchase_order_item_id, product_sku_id, sku, product_name,
            fnsku, seller_id, price, amount, fee_cost, product_good_num,
            product_bad_num, product_qc_num, product_total, product_amounts,
            product_onshelf_num, product_shelf_num, single_fee,
            single_stock_cost, unit_head_fee, head_way_fee, product_remark,
            custom_fields, attributes, is_current
        )
        SELECT
            f.inbound_order_id, i.source_item_key, i.purchase_item_id,
            resolved.purchase_order_item_id, ps.product_sku_id, i.sku,
            i.product_name, i.fnsku, i.seller_id, i.price, i.amount,
            i.fee_cost, i.product_good_num, i.product_bad_num,
            i.product_qc_num, i.product_total, i.product_amounts,
            i.product_onshelf_num, i.product_shelf_num, i.single_fee,
            i.single_stock_cost, i.unit_head_fee, i.head_way_fee,
            i.product_remark, i.custom_fields,
            jsonb_build_object(
                'source_account_id', s.source_account_id,
                'source_record_id', s.source_record_id
            ),
            true
        FROM stg.lingxing_inbound_order_item AS i
        JOIN stg.lingxing_inbound_order AS s
          ON s.inbound_order_stg_id = i.inbound_order_stg_id
        JOIN dwd.fact_inbound_order AS f
          ON f.source_account_id = s.source_account_id
         AND f.source_record_id = s.source_record_id
        LEFT JOIN LATERAL (
            -- source_item_id 仅采购单内唯一：先按来源单号限定单头，再取当前明细行。
            SELECT poi.purchase_order_item_id
            FROM dwd.fact_purchase_order_item AS poi
            JOIN dwd.fact_purchase_order AS po
              ON po.purchase_order_id = poi.purchase_order_id
            WHERE po.source_account_id = s.source_account_id
              AND po.order_sn = s.purchase_order_sn
              AND poi.source_item_id = i.purchase_item_id
              AND poi.is_current
            LIMIT 1
        ) AS resolved ON true
        LEFT JOIN mdm.product_sku AS ps
          ON ps.business_sku = i.sku
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (inbound_order_id, source_item_key) DO UPDATE
        SET purchase_item_id = EXCLUDED.purchase_item_id,
            purchase_order_item_id = EXCLUDED.purchase_order_item_id,
            product_sku_id = EXCLUDED.product_sku_id,
            sku = EXCLUDED.sku,
            product_name = EXCLUDED.product_name,
            fnsku = EXCLUDED.fnsku,
            seller_id = EXCLUDED.seller_id,
            price = EXCLUDED.price,
            amount = EXCLUDED.amount,
            fee_cost = EXCLUDED.fee_cost,
            product_good_num = EXCLUDED.product_good_num,
            product_bad_num = EXCLUDED.product_bad_num,
            product_qc_num = EXCLUDED.product_qc_num,
            product_total = EXCLUDED.product_total,
            product_amounts = EXCLUDED.product_amounts,
            product_onshelf_num = EXCLUDED.product_onshelf_num,
            product_shelf_num = EXCLUDED.product_shelf_num,
            single_fee = EXCLUDED.single_fee,
            single_stock_cost = EXCLUDED.single_stock_cost,
            unit_head_fee = EXCLUDED.unit_head_fee,
            head_way_fee = EXCLUDED.head_way_fee,
            product_remark = EXCLUDED.product_remark,
            custom_fields = EXCLUDED.custom_fields,
            attributes = EXCLUDED.attributes,
            is_current = true,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    _refresh_inbound_exceptions(connection, context, sync_run_id)

    inbound_count = connection.execute(
        """
        SELECT count(*) FROM stg.lingxing_inbound_order
        WHERE source_account_id = %s AND sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]
    item_count = connection.execute(
        """
        SELECT count(*)
        FROM dwd.fact_inbound_order_item AS i
        JOIN dwd.fact_inbound_order AS f
          ON f.inbound_order_id = i.inbound_order_id
        WHERE f.sync_run_id = %s AND i.is_current
        """,
        (sync_run_id,),
    ).fetchone()[0]
    return {
        "dwd_inbound_orders": int(inbound_count),
        "dwd_inbound_items": int(item_count),
    }


def _refresh_inbound_exceptions(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> None:
    # 入库明细带采购单子项id但解析不到采购单明细（保留明细，仅记录异常）。
    connection.execute(
        """
        INSERT INTO meta.data_exception (
            exception_code, severity, source_account_id, resource_code,
            source_record_id, entity_type, entity_id, fingerprint,
            message, details
        )
        SELECT
            'inbound_order_item_unlinked',
            'warn',
            f.source_account_id,
            %s,
            f.source_record_id || ':' || i.source_item_key,
            'inbound_order_item',
            i.inbound_order_item_id,
            md5(
                'inbound_order_item_unlinked:' ||
                f.source_account_id::text || ':' ||
                f.source_record_id || ':' || i.source_item_key
            ),
            '入库明细未能解析到采购单明细行，明细已保留',
            jsonb_build_object(
                'order_sn', f.order_sn,
                'purchase_order_sn', f.purchase_order_sn,
                'purchase_item_id', i.purchase_item_id,
                'sku', i.sku
            )
        FROM dwd.fact_inbound_order_item AS i
        JOIN dwd.fact_inbound_order AS f
          ON f.inbound_order_id = i.inbound_order_id
        WHERE f.source_account_id = %s
          AND f.sync_run_id = %s
          AND i.is_current
          AND i.purchase_order_item_id IS NULL
          AND i.purchase_item_id IS NOT NULL
          AND NULLIF(btrim(COALESCE(f.purchase_order_sn, '')), '') IS NOT NULL
        ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
        DO UPDATE SET
            last_seen_at = now(),
            entity_id = EXCLUDED.entity_id,
            details = EXCLUDED.details,
            updated_at = now()
        """,
        (INBOUND_RESOURCE_CODE, context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        UPDATE meta.data_exception AS e
        SET status = 'resolved', resolved_at = now(), updated_at = now()
        WHERE e.source_account_id = %s
          AND e.status IN ('open', 'assigned')
          AND e.exception_code = 'inbound_order_item_unlinked'
          AND EXISTS (
              SELECT 1
              FROM dwd.fact_inbound_order_item AS i
              JOIN dwd.fact_inbound_order AS f
                ON f.inbound_order_id = i.inbound_order_id
              WHERE f.source_account_id = e.source_account_id
                AND f.source_record_id || ':' || i.source_item_key =
                    e.source_record_id
                AND f.sync_run_id = %s
                AND i.is_current
                AND i.purchase_order_item_id IS NOT NULL
          )
        """,
        (context.source_account_id, sync_run_id),
    )


# ---------------------------------------------------------------------------
# 采购退货单：STG 主子表 + DWD（回指采购单，扁平单据照 qc 的 upsert 模式）
# ---------------------------------------------------------------------------

def _return_source_record_id(record: dict[str, Any]) -> str:
    order_sn = _text(record.get("order_sn"))
    if order_sn:
        return order_sn
    return f"payload:{_payload_hash(record)[:32]}"


def _upsert_stg_return(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
    sync_run_id: int,
) -> int:
    row = connection.execute(
        """
        INSERT INTO stg.lingxing_purchase_return (
            source_account_id, source_record_id, order_sn, purchase_order_sn,
            wid, supplier_id, supplier_name, status, return_method,
            replenish_method, return_reason, return_amount_total,
            shipping_price, other_fee, purchase_currency, remark,
            create_realname, create_uid, buyer_realname, buyer_uid,
            create_time, last_time, receipt_funds_order_sn, fee_part_type,
            raw_id, sync_run_id, source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET order_sn = EXCLUDED.order_sn,
            purchase_order_sn = EXCLUDED.purchase_order_sn,
            wid = EXCLUDED.wid,
            supplier_id = EXCLUDED.supplier_id,
            supplier_name = EXCLUDED.supplier_name,
            status = EXCLUDED.status,
            return_method = EXCLUDED.return_method,
            replenish_method = EXCLUDED.replenish_method,
            return_reason = EXCLUDED.return_reason,
            return_amount_total = EXCLUDED.return_amount_total,
            shipping_price = EXCLUDED.shipping_price,
            other_fee = EXCLUDED.other_fee,
            purchase_currency = EXCLUDED.purchase_currency,
            remark = EXCLUDED.remark,
            create_realname = EXCLUDED.create_realname,
            create_uid = EXCLUDED.create_uid,
            buyer_realname = EXCLUDED.buyer_realname,
            buyer_uid = EXCLUDED.buyer_uid,
            create_time = EXCLUDED.create_time,
            last_time = EXCLUDED.last_time,
            receipt_funds_order_sn = EXCLUDED.receipt_funds_order_sn,
            fee_part_type = EXCLUDED.fee_part_type,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        RETURNING purchase_return_stg_id
        """,
        (
            context.source_account_id,
            _return_source_record_id(record),
            _text(record.get("order_sn")),
            _text(record.get("purchase_order_sn")),
            _integer(record.get("wid")),
            _integer(record.get("supplier_id")),
            _text(record.get("supplier_name")),
            _integer(record.get("status")),
            _integer(record.get("return_method")),
            _integer(record.get("replenish_method")),
            _text(record.get("return_reason")),
            _numeric(record.get("return_amount_total")),
            _numeric(record.get("shipping_price")),
            _numeric(record.get("other_fee")),
            _text(record.get("purchase_currency")),
            _text(record.get("remark")),
            _text(record.get("create_realname")),
            _integer(record.get("create_uid")),
            _text(record.get("buyer_realname")),
            _integer(record.get("buyer_uid")),
            _datetime(record.get("create_time"), SHANGHAI),
            _datetime(record.get("last_time"), SHANGHAI),
            _text(record.get("receipt_funds_order_sn")),
            _integer(record.get("fee_part_type")),
            raw_id,
            sync_run_id,
            Jsonb(record),
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"stg upsert failed for purchase return "
            f"{_return_source_record_id(record)}"
        )
    return int(row[0])


def _replace_stg_return_items(
    connection,
    return_stg_id: int,
    record: dict[str, Any],
) -> int:
    connection.execute(
        "DELETE FROM stg.lingxing_purchase_return_item "
        "WHERE purchase_return_stg_id = %s",
        (return_stg_id,),
    )
    count = 0
    for source_item_key, item in _document_item_keys(
        _list_of_dicts(record.get("item_list")),
        id_field="item_id",
        key_prefix="reti",
        identity_fields=("sku", "spu", "product_name"),
    ):
        connection.execute(
            """
            INSERT INTO stg.lingxing_purchase_return_item (
                purchase_return_stg_id, source_item_key, item_id,
                purchase_order_sn, sku, spu, spu_name, product_name,
                quantity_real, return_good_num, return_bad_num,
                replenish_num, deduction_amount, price,
                expect_arrive_time, remark, source_payload
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s
            )
            """,
            (
                return_stg_id,
                source_item_key,
                _integer(item.get("item_id")),
                _text(record.get("purchase_order_sn")),
                _text(item.get("sku")),
                _text(item.get("spu")),
                _text(item.get("spu_name")),
                _text(item.get("product_name")),
                _numeric(item.get("quantity_real")),
                _numeric(item.get("return_good_num")),
                _numeric(item.get("return_bad_num")),
                _numeric(item.get("replenish_num")),
                _numeric(item.get("deduction_amount")),
                _numeric(item.get("price")),
                _date(item.get("expect_arrive_time")),
                _text(item.get("remark")),
                Jsonb(item),
            ),
        )
        count += 1
    return count


def _refresh_return_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> dict[str, int]:
    connection.execute(
        """
        INSERT INTO dwd.fact_purchase_return_order (
            source_account_id, source_record_id, order_sn, purchase_order_sn,
            wid, supplier_id, supplier_name, status, return_method,
            replenish_method, return_reason, return_amount_total,
            shipping_price, other_fee, purchase_currency, remark,
            create_realname, create_uid, buyer_realname, buyer_uid,
            create_time, last_time, receipt_funds_order_sn, fee_part_type,
            raw_id, sync_run_id
        )
        SELECT
            s.source_account_id, s.source_record_id, s.order_sn,
            s.purchase_order_sn, s.wid, s.supplier_id, s.supplier_name,
            s.status, s.return_method, s.replenish_method, s.return_reason,
            s.return_amount_total, s.shipping_price, s.other_fee,
            s.purchase_currency, s.remark, s.create_realname, s.create_uid,
            s.buyer_realname, s.buyer_uid, s.create_time, s.last_time,
            s.receipt_funds_order_sn, s.fee_part_type, s.raw_id, s.sync_run_id
        FROM stg.lingxing_purchase_return AS s
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET order_sn = EXCLUDED.order_sn,
            purchase_order_sn = EXCLUDED.purchase_order_sn,
            wid = EXCLUDED.wid,
            supplier_id = EXCLUDED.supplier_id,
            supplier_name = EXCLUDED.supplier_name,
            status = EXCLUDED.status,
            return_method = EXCLUDED.return_method,
            replenish_method = EXCLUDED.replenish_method,
            return_reason = EXCLUDED.return_reason,
            return_amount_total = EXCLUDED.return_amount_total,
            shipping_price = EXCLUDED.shipping_price,
            other_fee = EXCLUDED.other_fee,
            purchase_currency = EXCLUDED.purchase_currency,
            remark = EXCLUDED.remark,
            create_realname = EXCLUDED.create_realname,
            create_uid = EXCLUDED.create_uid,
            buyer_realname = EXCLUDED.buyer_realname,
            buyer_uid = EXCLUDED.buyer_uid,
            create_time = EXCLUDED.create_time,
            last_time = EXCLUDED.last_time,
            receipt_funds_order_sn = EXCLUDED.receipt_funds_order_sn,
            fee_part_type = EXCLUDED.fee_part_type,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    # 明细照 qc 的扁平 upsert 模式（无行级 is_current），
    # 以 (来源退货单, item_id) 为键覆盖刷新。
    connection.execute(
        """
        INSERT INTO dwd.fact_purchase_return_order_item (
            purchase_return_order_id, source_item_key, item_id,
            purchase_order_sn, sku, spu, spu_name, product_name,
            quantity_real, return_good_num, return_bad_num,
            replenish_num, deduction_amount, price,
            expect_arrive_time, remark, attributes
        )
        SELECT
            f.purchase_return_order_id, i.source_item_key, i.item_id,
            f.purchase_order_sn, i.sku, i.spu, i.spu_name, i.product_name,
            i.quantity_real, i.return_good_num, i.return_bad_num,
            i.replenish_num, i.deduction_amount, i.price,
            i.expect_arrive_time, i.remark,
            jsonb_build_object(
                'source_account_id', s.source_account_id,
                'source_record_id', s.source_record_id
            )
        FROM stg.lingxing_purchase_return_item AS i
        JOIN stg.lingxing_purchase_return AS s
          ON s.purchase_return_stg_id = i.purchase_return_stg_id
        JOIN dwd.fact_purchase_return_order AS f
          ON f.source_account_id = s.source_account_id
         AND f.source_record_id = s.source_record_id
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (purchase_return_order_id, source_item_key) DO UPDATE
        SET item_id = EXCLUDED.item_id,
            purchase_order_sn = EXCLUDED.purchase_order_sn,
            sku = EXCLUDED.sku,
            spu = EXCLUDED.spu,
            spu_name = EXCLUDED.spu_name,
            product_name = EXCLUDED.product_name,
            quantity_real = EXCLUDED.quantity_real,
            return_good_num = EXCLUDED.return_good_num,
            return_bad_num = EXCLUDED.return_bad_num,
            replenish_num = EXCLUDED.replenish_num,
            deduction_amount = EXCLUDED.deduction_amount,
            price = EXCLUDED.price,
            expect_arrive_time = EXCLUDED.expect_arrive_time,
            remark = EXCLUDED.remark,
            attributes = EXCLUDED.attributes,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    return_count = connection.execute(
        """
        SELECT count(*) FROM stg.lingxing_purchase_return
        WHERE source_account_id = %s AND sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]
    item_count = connection.execute(
        """
        SELECT count(*)
        FROM dwd.fact_purchase_return_order_item AS i
        JOIN dwd.fact_purchase_return_order AS f
          ON f.purchase_return_order_id = i.purchase_return_order_id
        WHERE f.sync_run_id = %s
        """,
        (sync_run_id,),
    ).fetchone()[0]
    return {
        "dwd_return_orders": int(return_count),
        "dwd_return_items": int(item_count),
    }


# ---------------------------------------------------------------------------
# 失败记账
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 质检单：STG 扁平 + DWD（双解析到采购单明细与收货明细）
# ---------------------------------------------------------------------------

def _qc_source_record_id(record: dict[str, Any]) -> str:
    qc_sn = _text(record.get("qc_sn"))
    if qc_sn:
        return qc_sn
    return f"payload:{_payload_hash(record)[:32]}"


def _upsert_stg_qc(
    connection,
    context: SourceContext,
    record: dict[str, Any],
    raw_id: int,
    sync_run_id: int,
) -> int:
    row = connection.execute(
        """
        INSERT INTO stg.lingxing_purchase_qc (
            source_account_id, source_record_id, qc_sn, status,
            order_type, qc_type, qc_method, order_sn, custom_order_sn,
            order_item_id, delivery_order_sn, delivery_item_id,
            opt_uid, opt_realname, receive_uid, receive_realname,
            receive_time, qc_uid, qc_realname, qc_time, wid, supplier_id,
            sku, product_name, fnsku, seller_id,
            product_receive_num, qc_num, qc_bad_num, qc_rate, qc_rate_pass,
            product_good_num, product_bad_num, not_qc_num,
            product_entry_total, product_box_good_num,
            whb_code_good, whb_code_bad, qc_remark, create_time,
            raw_id, sync_run_id, source_payload
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s
        )
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET qc_sn = EXCLUDED.qc_sn,
            status = EXCLUDED.status,
            order_type = EXCLUDED.order_type,
            qc_type = EXCLUDED.qc_type,
            qc_method = EXCLUDED.qc_method,
            order_sn = EXCLUDED.order_sn,
            custom_order_sn = EXCLUDED.custom_order_sn,
            order_item_id = EXCLUDED.order_item_id,
            delivery_order_sn = EXCLUDED.delivery_order_sn,
            delivery_item_id = EXCLUDED.delivery_item_id,
            opt_uid = EXCLUDED.opt_uid,
            opt_realname = EXCLUDED.opt_realname,
            receive_uid = EXCLUDED.receive_uid,
            receive_realname = EXCLUDED.receive_realname,
            receive_time = EXCLUDED.receive_time,
            qc_uid = EXCLUDED.qc_uid,
            qc_realname = EXCLUDED.qc_realname,
            qc_time = EXCLUDED.qc_time,
            wid = EXCLUDED.wid,
            supplier_id = EXCLUDED.supplier_id,
            sku = EXCLUDED.sku,
            product_name = EXCLUDED.product_name,
            fnsku = EXCLUDED.fnsku,
            seller_id = EXCLUDED.seller_id,
            product_receive_num = EXCLUDED.product_receive_num,
            qc_num = EXCLUDED.qc_num,
            qc_bad_num = EXCLUDED.qc_bad_num,
            qc_rate = EXCLUDED.qc_rate,
            qc_rate_pass = EXCLUDED.qc_rate_pass,
            product_good_num = EXCLUDED.product_good_num,
            product_bad_num = EXCLUDED.product_bad_num,
            not_qc_num = EXCLUDED.not_qc_num,
            product_entry_total = EXCLUDED.product_entry_total,
            product_box_good_num = EXCLUDED.product_box_good_num,
            whb_code_good = EXCLUDED.whb_code_good,
            whb_code_bad = EXCLUDED.whb_code_bad,
            qc_remark = EXCLUDED.qc_remark,
            create_time = EXCLUDED.create_time,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            source_payload = EXCLUDED.source_payload,
            last_seen_at = now()
        RETURNING purchase_qc_stg_id
        """,
        (
            context.source_account_id,
            _qc_source_record_id(record),
            _text(record.get("qc_sn")),
            _integer(record.get("status")),
            _integer(record.get("order_type")),
            _integer(record.get("qc_type")),
            _integer(record.get("qc_method")),
            _text(record.get("order_sn")),
            _text(record.get("custom_order_sn")),
            _text(record.get("order_item_id")),
            _text(record.get("delivery_order_sn")),
            _text(record.get("delivery_item_id")),
            _integer(record.get("opt_uid")),
            _text(record.get("opt_realname")),
            _integer(record.get("receive_uid")),
            _text(record.get("receive_realname")),
            _datetime(record.get("receive_time"), SHANGHAI),
            _integer(record.get("qc_uid")),
            _text(record.get("qc_realname")),
            _datetime(record.get("qc_time"), SHANGHAI),
            _integer(record.get("wid")),
            _integer(record.get("supplier_id")),
            _text(record.get("sku")),
            _text(record.get("product_name")),
            _text(record.get("fnsku")),
            _text(record.get("seller_id")),
            _numeric(record.get("product_receive_num")),
            _numeric(record.get("qc_num")),
            _numeric(record.get("qc_bad_num")),
            _text(record.get("qc_rate")),
            _text(record.get("qc_rate_pass")),
            _numeric(record.get("product_good_num")),
            _numeric(record.get("product_bad_num")),
            _numeric(record.get("not_qc_num")),
            _numeric(record.get("product_entry_total")),
            _numeric(record.get("product_box_good_num")),
            _text(record.get("whb_code_good")),
            _text(record.get("whb_code_bad")),
            _text(record.get("qc_remark")),
            _datetime(record.get("create_time"), SHANGHAI),
            raw_id,
            sync_run_id,
            Jsonb(record),
        ),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"stg upsert failed for purchase qc {_qc_source_record_id(record)}"
        )
    return int(row[0])


def _refresh_qc_dwd(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> dict[str, int]:
    # 百分比来源为 '100%' 形式文本；btrim 去空白与百分号后转数值。
    connection.execute(
        """
        INSERT INTO dwd.fact_purchase_qc (
            source_account_id, source_record_id, qc_sn, status,
            order_type, qc_type, qc_method, order_sn, custom_order_sn,
            order_item_id, purchase_order_item_id, purchase_receipt_item_id,
            product_sku_id, delivery_order_sn, delivery_item_id,
            opt_uid, opt_realname, receive_uid, receive_realname,
            receive_time, qc_uid, qc_realname, qc_time, wid, supplier_id,
            sku, product_name, fnsku, seller_id,
            product_receive_num, qc_num, qc_bad_num, qc_rate, qc_rate_pass,
            product_good_num, product_bad_num, not_qc_num,
            product_entry_total, product_box_good_num,
            whb_code_good, whb_code_bad, qc_remark, create_time,
            raw_id, sync_run_id
        )
        SELECT
            s.source_account_id, s.source_record_id, s.qc_sn, s.status,
            s.order_type, s.qc_type, s.qc_method, s.order_sn,
            s.custom_order_sn, s.order_item_id,
            poi.purchase_order_item_id,
            pri.purchase_receipt_item_id,
            ps.product_sku_id,
            s.delivery_order_sn, s.delivery_item_id,
            s.opt_uid, s.opt_realname, s.receive_uid, s.receive_realname,
            s.receive_time, s.qc_uid, s.qc_realname, s.qc_time, s.wid,
            s.supplier_id, s.sku, s.product_name, s.fnsku, s.seller_id,
            s.product_receive_num, s.qc_num, s.qc_bad_num,
            NULLIF(btrim(COALESCE(s.qc_rate, ''), ' %%'), '')::numeric,
            NULLIF(btrim(COALESCE(s.qc_rate_pass, ''), ' %%'), '')::numeric,
            s.product_good_num, s.product_bad_num, s.not_qc_num,
            s.product_entry_total, s.product_box_good_num,
            s.whb_code_good, s.whb_code_bad, s.qc_remark, s.create_time,
            s.raw_id, s.sync_run_id
        FROM stg.lingxing_purchase_qc AS s
        LEFT JOIN LATERAL (
            SELECT poi.purchase_order_item_id
            FROM dwd.fact_purchase_order_item AS poi
            JOIN dwd.fact_purchase_order AS po
              ON po.purchase_order_id = poi.purchase_order_id
            WHERE po.source_account_id = s.source_account_id
              AND po.order_sn = s.order_sn
              AND btrim(s.order_item_id) ~ '^[0-9]+$'
              AND poi.source_item_id = btrim(s.order_item_id)::bigint
              AND poi.is_current
            LIMIT 1
        ) AS poi ON true
        LEFT JOIN LATERAL (
            SELECT pri.purchase_receipt_item_id
            FROM dwd.fact_purchase_receipt_item AS pri
            JOIN dwd.fact_purchase_receipt AS pr
              ON pr.purchase_receipt_id = pri.purchase_receipt_id
            WHERE pr.source_account_id = s.source_account_id
              AND pr.order_sn = s.delivery_order_sn
              AND btrim(s.delivery_item_id) ~ '^[0-9]+$'
              AND pri.item_id = btrim(s.delivery_item_id)::bigint
              AND pri.is_current
            LIMIT 1
        ) AS pri ON true
        LEFT JOIN mdm.product_sku AS ps
          ON ps.business_sku = s.sku
        WHERE s.source_account_id = %s AND s.sync_run_id = %s
        ON CONFLICT (source_account_id, source_record_id) DO UPDATE
        SET qc_sn = EXCLUDED.qc_sn,
            status = EXCLUDED.status,
            order_type = EXCLUDED.order_type,
            qc_type = EXCLUDED.qc_type,
            qc_method = EXCLUDED.qc_method,
            order_sn = EXCLUDED.order_sn,
            custom_order_sn = EXCLUDED.custom_order_sn,
            order_item_id = EXCLUDED.order_item_id,
            purchase_order_item_id = EXCLUDED.purchase_order_item_id,
            purchase_receipt_item_id = EXCLUDED.purchase_receipt_item_id,
            product_sku_id = EXCLUDED.product_sku_id,
            delivery_order_sn = EXCLUDED.delivery_order_sn,
            delivery_item_id = EXCLUDED.delivery_item_id,
            opt_uid = EXCLUDED.opt_uid,
            opt_realname = EXCLUDED.opt_realname,
            receive_uid = EXCLUDED.receive_uid,
            receive_realname = EXCLUDED.receive_realname,
            receive_time = EXCLUDED.receive_time,
            qc_uid = EXCLUDED.qc_uid,
            qc_realname = EXCLUDED.qc_realname,
            qc_time = EXCLUDED.qc_time,
            wid = EXCLUDED.wid,
            supplier_id = EXCLUDED.supplier_id,
            sku = EXCLUDED.sku,
            product_name = EXCLUDED.product_name,
            fnsku = EXCLUDED.fnsku,
            seller_id = EXCLUDED.seller_id,
            product_receive_num = EXCLUDED.product_receive_num,
            qc_num = EXCLUDED.qc_num,
            qc_bad_num = EXCLUDED.qc_bad_num,
            qc_rate = EXCLUDED.qc_rate,
            qc_rate_pass = EXCLUDED.qc_rate_pass,
            product_good_num = EXCLUDED.product_good_num,
            product_bad_num = EXCLUDED.product_bad_num,
            not_qc_num = EXCLUDED.not_qc_num,
            product_entry_total = EXCLUDED.product_entry_total,
            product_box_good_num = EXCLUDED.product_box_good_num,
            whb_code_good = EXCLUDED.whb_code_good,
            whb_code_bad = EXCLUDED.whb_code_bad,
            qc_remark = EXCLUDED.qc_remark,
            create_time = EXCLUDED.create_time,
            raw_id = EXCLUDED.raw_id,
            sync_run_id = EXCLUDED.sync_run_id,
            last_seen_at = now(),
            updated_at = now()
        """,
        (context.source_account_id, sync_run_id),
    )

    _refresh_qc_exceptions(connection, context, sync_run_id)

    qc_count = connection.execute(
        """
        SELECT count(*) FROM stg.lingxing_purchase_qc
        WHERE source_account_id = %s AND sync_run_id = %s
        """,
        (context.source_account_id, sync_run_id),
    ).fetchone()[0]
    return {"dwd_qc_records": int(qc_count)}


def _refresh_qc_exceptions(
    connection,
    context: SourceContext,
    sync_run_id: int,
) -> None:
    # 质检记录带采购单子项id但解析不到采购单明细（保留明细，仅记录异常）。
    connection.execute(
        """
        INSERT INTO meta.data_exception (
            exception_code, severity, source_account_id, resource_code,
            source_record_id, entity_type, entity_id, fingerprint,
            message, details
        )
        SELECT
            'purchase_qc_unlinked',
            'warn',
            f.source_account_id,
            %s,
            f.source_record_id,
            'purchase_qc',
            f.purchase_qc_id,
            md5(
                'purchase_qc_unlinked:' ||
                f.source_account_id::text || ':' || f.source_record_id
            ),
            '质检记录未能解析到采购单明细行，明细已保留',
            jsonb_build_object(
                'qc_sn', f.qc_sn,
                'order_sn', f.order_sn,
                'order_item_id', f.order_item_id,
                'sku', f.sku
            )
        FROM dwd.fact_purchase_qc AS f
        WHERE f.source_account_id = %s
          AND f.sync_run_id = %s
          AND f.purchase_order_item_id IS NULL
          AND NULLIF(btrim(COALESCE(f.order_item_id, '')), '') IS NOT NULL
          AND NULLIF(btrim(COALESCE(f.order_sn, '')), '') IS NOT NULL
        ON CONFLICT (fingerprint) WHERE status IN ('open', 'assigned')
        DO UPDATE SET
            last_seen_at = now(),
            entity_id = EXCLUDED.entity_id,
            details = EXCLUDED.details,
            updated_at = now()
        """,
        (QC_RESOURCE_CODE, context.source_account_id, sync_run_id),
    )
    connection.execute(
        """
        UPDATE meta.data_exception AS e
        SET status = 'resolved', resolved_at = now(), updated_at = now()
        WHERE e.source_account_id = %s
          AND e.status IN ('open', 'assigned')
          AND e.exception_code = 'purchase_qc_unlinked'
          AND EXISTS (
              SELECT 1
              FROM dwd.fact_purchase_qc AS f
              WHERE f.source_account_id = e.source_account_id
                AND f.source_record_id = e.source_record_id
                AND f.sync_run_id = %s
                AND f.purchase_order_item_id IS NOT NULL
          )
        """,
        (context.source_account_id, sync_run_id),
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
            _finish_run(recovery_connection, sync_run_id, "failed", stats, message)
    except Exception as recovery_error:
        print(
            "failed to record run on recovery connection: "
            f"{type(recovery_error).__name__}: {recovery_error}",
            flush=True,
        )


# ---------------------------------------------------------------------------
# 入口：采购单
# ---------------------------------------------------------------------------

async def sync_purchase_orders(
    start_date: date,
    end_date: date,
    *,
    search_field_time: str = "create_time",
    updated_start_date: date | None = None,
    updated_end_date: date | None = None,
    order_sns: tuple[str, ...] | None = None,
    max_pages: int | None = None,
) -> dict[str, int]:
    """同步双闭区间内的采购单。updated_* 提供时改用 update_time 维度。"""
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be at least 1")

    field = search_field_time
    window_start, window_end = start_date, end_date
    if updated_start_date is not None and updated_end_date is not None:
        field = "update_time"
        window_start, window_end = updated_start_date, updated_end_date

    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    item_total = 0
    logistics_total = 0
    dwd_counts: dict[str, int] = {}
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            partition_key = f"{field}={window_start}:{window_end}"
            run_id = _start_run(connection, context, ORDER_JOB_CODE, partition_key)
            connection.execute(
                """
                UPDATE meta.sync_run
                SET window_start = %s::date::timestamptz,
                    window_end = %s::date::timestamptz,
                    details = details || jsonb_build_object(
                        'date_semantics', 'double_closed',
                        'search_field_time', %s::text,
                        'start_date', %s::text,
                        'end_date', %s::text,
                        'page_size', %s::int
                    )
                WHERE sync_run_id = %s
                """,
                (
                    window_start, window_end, field,
                    window_start.isoformat(), window_end.isoformat(),
                    PAGE_SIZE, run_id,
                ),
            )
            connection.commit()
            try:
                offset = 0
                page = 0
                while True:
                    page += 1
                    body: dict[str, Any] = {
                        "search_field_time": field,
                        "start_date": window_start.isoformat(),
                        "end_date": window_end.isoformat(),
                        "offset": offset,
                        "length": PAGE_SIZE,
                    }
                    if order_sns:
                        body["order_sn"] = list(order_sns)
                    response = await api.request("POST", ORDER_ENDPOINT, body=body)
                    stats.request_count += 1
                    records = _records(response, ORDER_ENDPOINT)
                    for record in records:
                        stats.rows_read += 1
                        raw_id, inserted = _insert_raw(
                            connection, context, ORDER_RESOURCE_CODE,
                            _order_source_record_id(record), record, run_id,
                        )
                        if inserted:
                            stats.rows_inserted += 1
                        else:
                            stats.rows_skipped += 1
                        order_stg_id = _upsert_stg_order(
                            connection, context, record, raw_id, run_id
                        )
                        item_total += _replace_stg_order_items(
                            connection, order_stg_id, record
                        )
                        logistics_total += _replace_stg_order_logistics(
                            connection, order_stg_id, record
                        )
                    connection.commit()
                    print(
                        f"purchase_orders page={page} offset={offset} "
                        f"rows={len(records)} total={response.total}",
                        flush=True,
                    )
                    offset += len(records)
                    if not records or len(records) < PAGE_SIZE:
                        break
                    if response.total is not None and offset >= response.total:
                        break
                    if max_pages is not None and page >= max_pages:
                        break

                dwd_counts = _refresh_order_dwd(connection, context, run_id)
                connection.execute(
                    "UPDATE meta.sync_run SET details = details || %s WHERE sync_run_id = %s",
                    (Jsonb(dwd_counts), run_id),
                )
                connection.commit()
            except BaseException as error:
                _record_failed_run(connection, run_id, stats, error)
                raise
            _finish_run(connection, run_id, "success", stats)
            return {
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                "stg_items": item_total,
                "stg_logistics": logistics_total,
                **dwd_counts,
            }
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# 入口：采购计划
# ---------------------------------------------------------------------------

async def sync_purchase_plans(
    start_date: date,
    end_date: date,
    *,
    search_field_time: str = "creator_time",
    updated_start_date: date | None = None,
    updated_end_date: date | None = None,
    statuses: tuple[int, ...] | None = None,
    max_pages: int | None = None,
) -> dict[str, int]:
    """同步双闭区间内的采购计划。updated_* 提供时改用 update_time 维度。"""
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be at least 1")

    field = search_field_time
    window_start, window_end = start_date, end_date
    if updated_start_date is not None and updated_end_date is not None:
        field = "update_time"
        window_start, window_end = updated_start_date, updated_end_date

    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    dwd_counts: dict[str, int] = {}
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            partition_key = f"{field}={window_start}:{window_end}"
            run_id = _start_run(connection, context, PLAN_JOB_CODE, partition_key)
            connection.execute(
                """
                UPDATE meta.sync_run
                SET window_start = %s::date::timestamptz,
                    window_end = %s::date::timestamptz,
                    details = details || jsonb_build_object(
                        'date_semantics', 'double_closed',
                        'search_field_time', %s::text,
                        'start_date', %s::text,
                        'end_date', %s::text,
                        'page_size', %s::int
                    )
                WHERE sync_run_id = %s
                """,
                (
                    window_start, window_end, field,
                    window_start.isoformat(), window_end.isoformat(),
                    PAGE_SIZE, run_id,
                ),
            )
            connection.commit()
            try:
                offset = 0
                page = 0
                while True:
                    page += 1
                    body: dict[str, Any] = {
                        "search_field_time": field,
                        "start_date": window_start.isoformat(),
                        "end_date": window_end.isoformat(),
                        "offset": offset,
                        "length": PAGE_SIZE,
                    }
                    if statuses:
                        body["status"] = list(statuses)
                    response = await api.request("POST", PLAN_ENDPOINT, body=body)
                    stats.request_count += 1
                    records = _records(response, PLAN_ENDPOINT)
                    for record in records:
                        stats.rows_read += 1
                        raw_id, inserted = _insert_raw(
                            connection, context, PLAN_RESOURCE_CODE,
                            _plan_source_record_id(record), record, run_id,
                        )
                        if inserted:
                            stats.rows_inserted += 1
                        else:
                            stats.rows_skipped += 1
                        _upsert_stg_plan(connection, context, record, raw_id, run_id)
                    connection.commit()
                    print(
                        f"purchase_plans page={page} offset={offset} "
                        f"rows={len(records)} total={response.total}",
                        flush=True,
                    )
                    offset += len(records)
                    if not records or len(records) < PAGE_SIZE:
                        break
                    if response.total is not None and offset >= response.total:
                        break
                    if max_pages is not None and page >= max_pages:
                        break

                dwd_counts = _refresh_plan_dwd(connection, context, run_id)
                connection.execute(
                    "UPDATE meta.sync_run SET details = details || %s WHERE sync_run_id = %s",
                    (Jsonb(dwd_counts), run_id),
                )
                connection.commit()
            except BaseException as error:
                _record_failed_run(connection, run_id, stats, error)
                raise
            _finish_run(connection, run_id, "success", stats)
            return {
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                **dwd_counts,
            }
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# 入口：收货单（创建 date_type=3 / 更新 date_type=4，双闭区间）
# ---------------------------------------------------------------------------

async def sync_purchase_receipts(
    start_date: date,
    end_date: date,
    *,
    updated_start_date: date | None = None,
    updated_end_date: date | None = None,
    order_sns: tuple[str, ...] | None = None,
    max_pages: int | None = None,
) -> dict[str, int]:
    """同步双闭区间内的收货单。updated_* 提供时改用更新时间维度。"""
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be at least 1")

    use_update = updated_start_date is not None and updated_end_date is not None
    date_type = 4 if use_update else 3
    window_start, window_end = (
        (updated_start_date, updated_end_date) if use_update
        else (start_date, end_date)
    )
    start_text, end_text = _api_window_bounds(
        window_start, window_end, with_time=use_update
    )

    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    item_total = 0
    dwd_counts: dict[str, int] = {}
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            partition_key = (
                f"date_type={date_type}:{window_start}:{window_end}"
            )
            run_id = _start_run(
                connection, context, RECEIPT_JOB_CODE, partition_key
            )
            connection.execute(
                """
                UPDATE meta.sync_run
                SET window_start = %s::date::timestamptz,
                    window_end = %s::date::timestamptz,
                    details = details || jsonb_build_object(
                        'date_semantics', 'double_closed',
                        'date_type', %s::int,
                        'start_date', %s::text,
                        'end_date', %s::text,
                        'page_size', %s::int
                    )
                WHERE sync_run_id = %s
                """,
                (
                    window_start, window_end, date_type,
                    window_start.isoformat(), window_end.isoformat(),
                    RECEIPT_PAGE_SIZE, run_id,
                ),
            )
            connection.commit()
            try:
                offset = 0
                page = 0
                while True:
                    page += 1
                    body: dict[str, Any] = {
                        "date_type": date_type,
                        "start_date": start_text,
                        "end_date": end_text,
                        "offset": offset,
                        "length": RECEIPT_PAGE_SIZE,
                    }
                    if order_sns:
                        body["order_sns"] = list(order_sns)
                    response = await api.request(
                        "POST", RECEIPT_ENDPOINT, body=body
                    )
                    stats.request_count += 1
                    records = _records(response, RECEIPT_ENDPOINT)
                    for record in records:
                        stats.rows_read += 1
                        raw_id, inserted = _insert_raw(
                            connection, context, RECEIPT_RESOURCE_CODE,
                            _receipt_source_record_id(record), record, run_id,
                        )
                        if inserted:
                            stats.rows_inserted += 1
                        else:
                            stats.rows_skipped += 1
                        receipt_stg_id = _upsert_stg_receipt(
                            connection, context, record, raw_id, run_id
                        )
                        item_total += _replace_stg_receipt_items(
                            connection, receipt_stg_id, record
                        )
                    connection.commit()
                    page_total = _page_total(response)
                    print(
                        f"purchase_receipts page={page} offset={offset} "
                        f"rows={len(records)} total={page_total}",
                        flush=True,
                    )
                    offset += len(records)
                    if not records or len(records) < RECEIPT_PAGE_SIZE:
                        break
                    if page_total is not None and offset >= page_total:
                        break
                    if max_pages is not None and page >= max_pages:
                        break

                dwd_counts = _refresh_receipt_dwd(connection, context, run_id)
                connection.execute(
                    "UPDATE meta.sync_run SET details = details || %s WHERE sync_run_id = %s",
                    (Jsonb(dwd_counts), run_id),
                )
                connection.commit()
            except BaseException as error:
                _record_failed_run(connection, run_id, stats, error)
                raise
            _finish_run(connection, run_id, "success", stats)
            return {
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                "stg_items": item_total,
                **dwd_counts,
            }
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# 入口：入库单（创建 create_time / 更新 increment_time，双闭区间）
# ---------------------------------------------------------------------------

async def sync_inbound_orders(
    start_date: date,
    end_date: date,
    *,
    updated_start_date: date | None = None,
    updated_end_date: date | None = None,
    order_sns: tuple[str, ...] | None = None,
    max_pages: int | None = None,
) -> dict[str, int]:
    """同步双闭区间内的入库单。updated_* 提供时改用 increment_time 维度。"""
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be at least 1")

    use_update = updated_start_date is not None and updated_end_date is not None
    field = "increment_time" if use_update else "create_time"
    window_start, window_end = (
        (updated_start_date, updated_end_date) if use_update
        else (start_date, end_date)
    )
    start_text, end_text = _api_window_bounds(
        window_start, window_end, with_time=use_update
    )

    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    item_total = 0
    dwd_counts: dict[str, int] = {}
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            partition_key = f"{field}={window_start}:{window_end}"
            run_id = _start_run(
                connection, context, INBOUND_JOB_CODE, partition_key
            )
            connection.execute(
                """
                UPDATE meta.sync_run
                SET window_start = %s::date::timestamptz,
                    window_end = %s::date::timestamptz,
                    details = details || jsonb_build_object(
                        'date_semantics', 'double_closed',
                        'search_field_time', %s::text,
                        'start_date', %s::text,
                        'end_date', %s::text,
                        'page_size', %s::int
                    )
                WHERE sync_run_id = %s
                """,
                (
                    window_start, window_end, field,
                    window_start.isoformat(), window_end.isoformat(),
                    INBOUND_PAGE_SIZE, run_id,
                ),
            )
            connection.commit()
            try:
                offset = 0
                page = 0
                while True:
                    page += 1
                    body: dict[str, Any] = {
                        "search_field_time": field,
                        "start_date": start_text,
                        "end_date": end_text,
                        "offset": offset,
                        "length": INBOUND_PAGE_SIZE,
                    }
                    if order_sns:
                        body["order_sn"] = list(order_sns)
                    response = await api.request(
                        "POST", INBOUND_ENDPOINT, body=body
                    )
                    stats.request_count += 1
                    records = _records(response, INBOUND_ENDPOINT)
                    for record in records:
                        stats.rows_read += 1
                        raw_id, inserted = _insert_raw(
                            connection, context, INBOUND_RESOURCE_CODE,
                            _inbound_source_record_id(record), record, run_id,
                            updated_field="increment_time",
                        )
                        if inserted:
                            stats.rows_inserted += 1
                        else:
                            stats.rows_skipped += 1
                        inbound_stg_id = _upsert_stg_inbound(
                            connection, context, record, raw_id, run_id
                        )
                        item_total += _replace_stg_inbound_items(
                            connection, inbound_stg_id, record
                        )
                    connection.commit()
                    page_total = _page_total(response)
                    print(
                        f"inbound_orders page={page} offset={offset} "
                        f"rows={len(records)} total={page_total}",
                        flush=True,
                    )
                    offset += len(records)
                    if not records or len(records) < INBOUND_PAGE_SIZE:
                        break
                    if page_total is not None and offset >= page_total:
                        break
                    if max_pages is not None and page >= max_pages:
                        break

                dwd_counts = _refresh_inbound_dwd(connection, context, run_id)
                connection.execute(
                    "UPDATE meta.sync_run SET details = details || %s WHERE sync_run_id = %s",
                    (Jsonb(dwd_counts), run_id),
                )
                connection.commit()
            except BaseException as error:
                _record_failed_run(connection, run_id, stats, error)
                raise
            _finish_run(connection, run_id, "success", stats)
            return {
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                "stg_items": item_total,
                **dwd_counts,
            }
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# 入口：质检单（创建时间 + 质检时间 双窗口，双闭区间）
# ---------------------------------------------------------------------------

async def sync_purchase_qc(
    created_start: date,
    created_end: date,
    qc_start: date | None = None,
    qc_end: date | None = None,
    *,
    qc_sns: tuple[str, ...] | None = None,
    max_pages: int | None = None,
) -> dict[str, int]:
    """同步双闭区间内的质检记录。

    传 qc_* 时跑两个窗口：创建时间窗捕捉新单（待质检记录 qc_time 为空，
    质检时间窗抓不到），质检时间窗捕捉久挂单据新完成的质检与撤销流转。
    只传创建窗口时（首次回溯）只跑创建维度。
    """
    if created_end < created_start:
        raise ValueError("created_end must be on or after created_start")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be at least 1")

    passes: list[tuple[int, date, date]] = [(3, created_start, created_end)]
    if qc_start is not None and qc_end is not None:
        if qc_end < qc_start:
            raise ValueError("qc_end must be on or after qc_start")
        passes.append((1, qc_start, qc_end))

    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    dwd_counts: dict[str, int] = {}
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            partition_key = "|".join(
                f"date_type={t}:{ws}:{we}" for t, ws, we in passes
            )
            run_id = _start_run(
                connection, context, QC_JOB_CODE, partition_key
            )
            connection.execute(
                """
                UPDATE meta.sync_run
                SET window_start = %s::date::timestamptz,
                    window_end = %s::date::timestamptz,
                    details = details || jsonb_build_object(
                        'date_semantics', 'double_closed',
                        'windows', %s::jsonb,
                        'page_size', %s::int
                    )
                WHERE sync_run_id = %s
                """,
                (
                    passes[0][1], passes[-1][2],
                    Jsonb([
                        {"date_type": t, "start_date": ws.isoformat(),
                         "end_date": we.isoformat()}
                        for t, ws, we in passes
                    ]),
                    QC_PAGE_SIZE, run_id,
                ),
            )
            connection.commit()
            try:
                for date_type, window_start, window_end in passes:
                    offset = 0
                    page = 0
                    while True:
                        page += 1
                        body: dict[str, Any] = {
                            "date_type": date_type,
                            "start_date": window_start.isoformat(),
                            "end_date": window_end.isoformat(),
                            "offset": offset,
                            "length": QC_PAGE_SIZE,
                        }
                        if qc_sns:
                            body["qc_sns"] = list(qc_sns)
                        response = await api.request(
                            "POST", QC_ENDPOINT, body=body
                        )
                        stats.request_count += 1
                        records = _records(response, QC_ENDPOINT)
                        for record in records:
                            stats.rows_read += 1
                            raw_id, inserted = _insert_raw(
                                connection, context, QC_RESOURCE_CODE,
                                _qc_source_record_id(record), record, run_id,
                            )
                            if inserted:
                                stats.rows_inserted += 1
                            else:
                                stats.rows_skipped += 1
                            _upsert_stg_qc(
                                connection, context, record, raw_id, run_id
                            )
                        connection.commit()
                        page_total = _page_total(response)
                        print(
                            f"purchase_qc date_type={date_type} "
                            f"page={page} offset={offset} "
                            f"rows={len(records)} total={page_total}",
                            flush=True,
                        )
                        offset += len(records)
                        if not records or len(records) < QC_PAGE_SIZE:
                            break
                        if page_total is not None and offset >= page_total:
                            break
                        if max_pages is not None and page >= max_pages:
                            break
                    if max_pages is not None and page >= max_pages:
                        break

                dwd_counts = _refresh_qc_dwd(connection, context, run_id)
                connection.execute(
                    "UPDATE meta.sync_run SET details = details || %s WHERE sync_run_id = %s",
                    (Jsonb(dwd_counts), run_id),
                )
                connection.commit()
            except BaseException as error:
                _record_failed_run(connection, run_id, stats, error)
                raise
            _finish_run(connection, run_id, "success", stats)
            return {
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                **dwd_counts,
            }
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# 入口：采购退货单（创建时间 + last_time 双窗口，双闭区间）
# ---------------------------------------------------------------------------

async def sync_purchase_return(
    created_start: date,
    created_end: date,
    last_time_start: date | None = None,
    last_time_end: date | None = None,
    *,
    max_pages: int | None = None,
) -> dict[str, int]:
    """同步双闭区间内的采购退货单。

    传 last_time_* 时跑两个窗口：创建时间窗捕捉新单（含待审批），
    last_time 更新窗捕捉既有单据的状态流转与金额修订
    （该维度接口支持 Y-m-d H:i:s，发全天边界）。
    只传创建窗口时（首次回溯）只跑创建维度。
    """
    if created_end < created_start:
        raise ValueError("created_end must be on or after created_start")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be at least 1")

    passes: list[tuple[str, date, date]] = [
        ("create_time", created_start, created_end)
    ]
    if last_time_start is not None and last_time_end is not None:
        if last_time_end < last_time_start:
            raise ValueError(
                "last_time_end must be on or after last_time_start"
            )
        passes.append(("last_time", last_time_start, last_time_end))

    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    item_total = 0
    dwd_counts: dict[str, int] = {}
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            partition_key = "|".join(
                f"{field}={ws}:{we}" for field, ws, we in passes
            )
            run_id = _start_run(
                connection, context, RETURN_JOB_CODE, partition_key
            )
            connection.execute(
                """
                UPDATE meta.sync_run
                SET window_start = %s::date::timestamptz,
                    window_end = %s::date::timestamptz,
                    details = details || jsonb_build_object(
                        'date_semantics', 'double_closed',
                        'windows', %s::jsonb,
                        'page_size', %s::int
                    )
                WHERE sync_run_id = %s
                """,
                (
                    passes[0][1], passes[-1][2],
                    Jsonb([
                        {"search_field_time": field,
                         "start_date": ws.isoformat(),
                         "end_date": we.isoformat()}
                        for field, ws, we in passes
                    ]),
                    RETURN_PAGE_SIZE, run_id,
                ),
            )
            connection.commit()
            try:
                for field, window_start, window_end in passes:
                    start_text, end_text = _api_window_bounds(
                        window_start, window_end,
                        with_time=(field == "last_time"),
                    )
                    offset = 0
                    page = 0
                    while True:
                        page += 1
                        body: dict[str, Any] = {
                            "search_field_time": field,
                            "start_date": start_text,
                            "end_date": end_text,
                            "offset": offset,
                            "length": RETURN_PAGE_SIZE,
                        }
                        response = await api.request(
                            "POST", RETURN_ENDPOINT, body=body
                        )
                        stats.request_count += 1
                        records = _records(response, RETURN_ENDPOINT)
                        for record in records:
                            stats.rows_read += 1
                            raw_id, inserted = _insert_raw(
                                connection, context, RETURN_RESOURCE_CODE,
                                _return_source_record_id(record), record,
                                run_id,
                                updated_field="last_time",
                            )
                            if inserted:
                                stats.rows_inserted += 1
                            else:
                                stats.rows_skipped += 1
                            return_stg_id = _upsert_stg_return(
                                connection, context, record, raw_id, run_id
                            )
                            item_total += _replace_stg_return_items(
                                connection, return_stg_id, record
                            )
                        connection.commit()
                        page_total = _page_total(response)
                        print(
                            f"purchase_return {field} "
                            f"page={page} offset={offset} "
                            f"rows={len(records)} total={page_total}",
                            flush=True,
                        )
                        offset += len(records)
                        if not records or len(records) < RETURN_PAGE_SIZE:
                            break
                        if page_total is not None and offset >= page_total:
                            break
                        if max_pages is not None and page >= max_pages:
                            break
                    if max_pages is not None and page >= max_pages:
                        break

                dwd_counts = _refresh_return_dwd(
                    connection, context, run_id
                )
                connection.execute(
                    "UPDATE meta.sync_run SET details = details || %s WHERE sync_run_id = %s",
                    (Jsonb(dwd_counts), run_id),
                )
                connection.commit()
            except BaseException as error:
                _record_failed_run(connection, run_id, stats, error)
                raise
            _finish_run(connection, run_id, "success", stats)
            return {
                "rows_read": stats.rows_read,
                "new_raw": stats.rows_inserted,
                "duplicate_raw": stats.rows_skipped,
                "requests": stats.request_count,
                "stg_items": item_total,
                **dwd_counts,
            }
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="同步领星采购单与采购计划")
    parser.add_argument(
        "--initial",
        action="store_true",
        help="首次回溯过去365天；不加时为过去一年范围+最近30天更新",
    )
    parser.add_argument("--orders-only", action="store_true", help="仅同步采购单")
    parser.add_argument("--plans-only", action="store_true", help="仅同步采购计划")
    parser.add_argument("--receipts-only", action="store_true", help="仅同步收货单")
    parser.add_argument("--inbound-only", action="store_true", help="仅同步入库单")
    parser.add_argument("--qc-only", action="store_true", help="仅同步质检单")
    parser.add_argument("--return-only", action="store_true", help="仅同步采购退货单")
    parser.add_argument("--start-date", help="创建开始日期")
    parser.add_argument("--end-date", help="创建截止日期（含）")
    parser.add_argument("--updated-start-date", help="更新开始日期")
    parser.add_argument("--updated-end-date", help="更新截止日期（含）")
    parser.add_argument("--order-sn", action="append", help="指定采购单号")
    parser.add_argument("--max-pages", type=int)
    return parser


def _resolve_windows(
    args: argparse.Namespace,
) -> tuple[date, date, date | None, date | None]:
    if args.initial:
        default_start, default_end = default_initial_window()
        updated_start = None
        updated_end = None
    else:
        default_start, default_end, updated_start, updated_end = (
            default_daily_windows()
        )
    created_start = (
        date.fromisoformat(args.start_date) if args.start_date else default_start
    )
    created_end = (
        date.fromisoformat(args.end_date) if args.end_date else default_end
    )
    if args.updated_start_date:
        updated_start = date.fromisoformat(args.updated_start_date)
    if args.updated_end_date:
        updated_end = date.fromisoformat(args.updated_end_date)
    return created_start, created_end, updated_start, updated_end


async def _run(args: argparse.Namespace) -> dict[str, dict[str, int]]:
    created_start, created_end, updated_start, updated_end = _resolve_windows(args)
    order_sns = tuple(args.order_sn) if args.order_sn else None
    results: dict[str, dict[str, int]] = {}
    # 供应商是采购域主数据（慢变）：只在全量模式刷新，高频 timer（--orders-only 等）跳过。
    if not (
        args.orders_only
        or args.plans_only
        or args.receipts_only
        or args.inbound_only
        or args.qc_only
        or args.return_only
    ):
        from sync_lingxing_supplier import sync_suppliers

        results["suppliers"] = await sync_suppliers(max_pages=args.max_pages)
    if not (
        args.plans_only
        or args.receipts_only
        or args.inbound_only
        or args.qc_only
        or args.return_only
    ):
        results["purchase_orders"] = await sync_purchase_orders(
            created_start,
            created_end,
            updated_start_date=updated_start,
            updated_end_date=updated_end,
            order_sns=order_sns,
            max_pages=args.max_pages,
        )
    if not (
        args.orders_only
        or args.receipts_only
        or args.inbound_only
        or args.qc_only
        or args.return_only
    ):
        # 采购计划的创建时间维度为 creator_time。
        plan_updated_start = updated_start
        plan_updated_end = updated_end
        results["purchase_plans"] = await sync_purchase_plans(
            created_start,
            created_end,
            updated_start_date=plan_updated_start,
            updated_end_date=plan_updated_end,
            max_pages=args.max_pages,
        )
    if not (
        args.orders_only
        or args.plans_only
        or args.inbound_only
        or args.qc_only
        or args.return_only
    ):
        results["purchase_receipts"] = await sync_purchase_receipts(
            created_start,
            created_end,
            updated_start_date=updated_start,
            updated_end_date=updated_end,
            order_sns=order_sns,
            max_pages=args.max_pages,
        )
    if not (
        args.orders_only
        or args.plans_only
        or args.receipts_only
        or args.qc_only
        or args.return_only
    ):
        results["inbound_orders"] = await sync_inbound_orders(
            created_start,
            created_end,
            updated_start_date=updated_start,
            updated_end_date=updated_end,
            order_sns=order_sns,
            max_pages=args.max_pages,
        )
    if not (
        args.orders_only
        or args.plans_only
        or args.receipts_only
        or args.inbound_only
        or args.return_only
    ):
        # 质检单日常走 30 天创建窗 + 30 天质检时间窗；首次回溯只走创建窗。
        if args.initial:
            qc_created_start, qc_created_end = created_start, created_end
            qc_start = qc_end = None
        else:
            qc_created_end = created_end
            qc_created_start = created_end - timedelta(
                days=QC_DAILY_LOOKBACK_DAYS
            )
            qc_start = qc_created_start
            qc_end = created_end
        results["purchase_qc"] = await sync_purchase_qc(
            qc_created_start,
            qc_created_end,
            qc_start,
            qc_end,
            max_pages=args.max_pages,
        )
    if not (
        args.orders_only
        or args.plans_only
        or args.receipts_only
        or args.inbound_only
        or args.qc_only
    ):
        # 退货单日常走 30 天创建窗 + 30 天 last_time 更新窗；首次回溯只走创建窗。
        if args.initial:
            return_created_start, return_created_end = created_start, created_end
            last_time_start = last_time_end = None
        else:
            return_created_end = created_end
            return_created_start = created_end - timedelta(
                days=RETURN_DAILY_LOOKBACK_DAYS
            )
            last_time_start = return_created_start
            last_time_end = created_end
        results["purchase_return"] = await sync_purchase_return(
            return_created_start,
            return_created_end,
            last_time_start,
            last_time_end,
            max_pages=args.max_pages,
        )
    return results


def main() -> None:
    args = _build_parser().parse_args()
    results = asyncio.run(_run(args))
    for section, result in results.items():
        print(f"[{section}]")
        for key, value in result.items():
            print(f"  {key}={value}")


if __name__ == "__main__":
    main()
