#!/usr/bin/env python3
"""同步领星本地/海外仓与FBA库存当前状态。

两个接口均只提供当前全量状态，没有可靠的更新时间过滤，因此每次完整分页成功后
才发布DWD current；ODS只保存新payload，变化历史只记录状态哈希发生变化的行。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
from contextlib import contextmanager
from datetime import date, datetime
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


LOCAL_ENDPOINT = "/erp/sc/routing/data/local_inventory/inventoryDetails"
FBA_ENDPOINT = "/erp/sc/routing/fba/fbaStock/fbaList"
LOCAL_RESOURCE = "local_inventory"
FBA_RESOURCE = "fba_inventory"
LOCAL_JOB = "lingxing_local_inventory"
FBA_JOB = "lingxing_fba_inventory"
LOCAL_PAGE_SIZE = 800
# 2026-11-09 实测：本地库存 length>800 直接回 code=100101，800 已是接口上限。
# FBA 接口能吃更大页（2000/3000/8000 都能返回），但 STG 列数 56，
# psycopg 单条 INSERT 参数上限 65535，一页最多约 1170 行，否则报
# "number of parameters must be between 0 and 65535"。所以 1000 已接近
# 数据库侧上限；要再加大必须先按行分块写库（本页内多语句）。
FBA_PAGE_SIZE = 1000
# 2026-11-09: 每页请求实测 5.7~8.7 秒，但限速器只约束“同一 path 的起点间隔
# 1.05 秒”，所以原来的串行翻页白白空等几十秒/页。允许 N 页同时在途后，
# 起点仍按 1.05 秒发出，吞吐从 1/latency 提升到接近 1/1.05s。
# 默认 1 = 与旧行为完全一致，便于 A/B；经生产验证后再调默认值。
PAGE_CONCURRENCY_ENV = "LINGXING_INVENTORY_PAGE_CONCURRENCY"
PAGE_CONCURRENCY_MAX = 8
# API 分页本身已经是批量写入；减少每页一次 fsync，仍保留首屏提交和
# 每十页提交，避免长事务过大。失败时最多重做最近一批页面，写入仍幂等。
INVENTORY_COMMIT_EVERY_PAGES = 10
FOSHAN_SOURCE_WAREHOUSE_ID = 7386

LOCAL_INTEGER_COLUMNS = (
    "product_total", "product_valid_num", "expect_valid_num", "product_bad_num",
    "product_qc_num", "product_lock_num", "good_lock_num", "bad_lock_num",
    "quantity_receive", "expect_pending_num", "product_onway",
    "available_inventory_box_qty",
)
LOCAL_DECIMAL_COLUMNS = (
    "stock_cost_total", "stock_cost", "purchase_price", "price",
    "head_stock_price", "stock_price", "transit_head_cost",
)

# Keep the source-to-STG mapping explicit. Do not rebuild this row with
# positional slices: the inventory API has added fields over time and a silent
# offset would publish plausible-looking but incorrect stock numbers.
FBA_INTEGER_COLUMNS = (
    "sid", "brand_id", "category_id", "share_type", "afn_fulfillable_quantity",
    "reserved_fc_transfers", "reserved_fc_processing", "reserved_customerorders",
    "total_fulfillable_quantity", "afn_reserved_quantity", "afn_unsellable_quantity",
    "afn_inbound_working_quantity", "afn_inbound_shipped_quantity",
    "afn_inbound_receiving_quantity", "afn_erp_real_shipped_quantity", "afn_researching_quantity",
    "inv_age_0_to_30_days", "inv_age_31_to_60_days", "inv_age_61_to_90_days",
    "inv_age_0_to_90_days", "inv_age_91_to_180_days", "inv_age_181_to_270_days",
    "inv_age_271_to_330_days", "inv_age_331_to_365_days", "inv_age_271_to_365_days",
    "inv_age_365_plus_days",
)
FBA_DECIMAL_COLUMNS = (
    "stock_cost_total", "cost", "estimated_excess_quantity",
    "estimated_storage_cost_next_month", "fba_minimum_inventory_level",
    "historical_days_of_supply", "short_term_historical_days_of_supply",
    "long_term_historical_days_of_supply", "sell_through",
)

# ODS keeps a hash of the complete upstream payload for audit and deduplication.
# Balance history is intentionally narrower: analytics such as average_age and
# sell_through change naturally even when no stock balance moved.
LOCAL_BALANCE_INTEGER_COLUMNS = LOCAL_INTEGER_COLUMNS
LOCAL_BALANCE_DECIMAL_COLUMNS = ("stock_cost_total",)
FBA_BALANCE_INTEGER_COLUMNS = FBA_INTEGER_COLUMNS[4:16]
FBA_BALANCE_DECIMAL_COLUMNS = ("stock_cost_total", "cost")

FBA_STG_COLUMNS = (
    "source_account_id", "source_record_id", "sid", "msku", "fnsku", "asin", "sku",
    "wname", "name", "product_name", "product_image", "brand_id", "brand_name",
    "category_id", "category_name", "share_type", "fulfillment_channel_name",
    "stock_cost_total", "cost", *FBA_INTEGER_COLUMNS[4:],
    *FBA_DECIMAL_COLUMNS[2:],
    "fba_inventory_level_health_status", "low_inventory_level_fee_applied",
    "recommended_action", "shared_inventory", "balance_hash", "state_hash",
    "raw_id", "sync_run_id",
)


def _decimal(value: Any) -> Decimal | None:
    if value in (None, "", "-"):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _json_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(
        orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _canonical_decimal(value: Any) -> str:
    number = _decimal(value)
    if number is None:
        return "<null>"
    return format(number.normalize(), "f")


def _inventory_balance_hash(record: dict[str, Any], *, fba: bool) -> str:
    integer_columns = (
        FBA_BALANCE_INTEGER_COLUMNS if fba else LOCAL_BALANCE_INTEGER_COLUMNS
    )
    decimal_columns = (
        FBA_BALANCE_DECIMAL_COLUMNS if fba else LOCAL_BALANCE_DECIMAL_COLUMNS
    )
    parts = []
    for column in integer_columns:
        value = _integer(record.get(column))
        parts.append("<null>" if value is None else str(value))
    parts.extend(_canonical_decimal(record.get(column)) for column in decimal_columns)
    return hashlib.md5("\x1f".join(parts).encode(), usedforsecurity=False).hexdigest()


def _balance_json_sql(alias: str, *, fba: bool) -> str:
    columns = (
        (*FBA_BALANCE_INTEGER_COLUMNS, *FBA_BALANCE_DECIMAL_COLUMNS)
        if fba
        else (*LOCAL_BALANCE_INTEGER_COLUMNS, *LOCAL_BALANCE_DECIMAL_COLUMNS)
    )
    pairs = ", ".join(f"'{column}', {alias}.{column}" for column in columns)
    return f"jsonb_strip_nulls(jsonb_build_object({pairs}))"


FBA_BALANCE_JSON_CURRENT = _balance_json_sql("x", fba=True)
FBA_BALANCE_JSON_PREVIOUS = _balance_json_sql("d", fba=True)
LOCAL_BALANCE_JSON_CURRENT = _balance_json_sql("x", fba=False)
LOCAL_BALANCE_JSON_PREVIOUS = _balance_json_sql("d", fba=False)


def _page_records(response: ApiResponse, *, fba: bool) -> tuple[list[dict[str, Any]], int | None]:
    data = response.data
    if fba:
        if not isinstance(data, dict):
            raise TypeError(f"Expected object response from {FBA_ENDPOINT}")
        rows = data.get("list") or []
        total = data.get("total")
    else:
        if not isinstance(data, list):
            raise TypeError(f"Expected list response from {LOCAL_ENDPOINT}")
        rows = data
        total = response.total
    return [row for row in rows if isinstance(row, dict)], int(total) if total is not None else None


def _local_id(record: dict[str, Any]) -> str:
    return ":".join(
        (
            str(record.get("wid") or "0"),
            str(record.get("product_id") or "0"),
            str(record.get("seller_id") or ""),
            str(record.get("fnsku") or ""),
        )
    )


def _fba_id(record: dict[str, Any]) -> str:
    return f"{record.get('sid') or 0}:{record.get('msku') or ''}"


def _prepare(records: list[dict[str, Any]], *, fba: bool) -> list[tuple[str, dict[str, Any], None, None, str]]:
    result: dict[str, tuple[str, dict[str, Any], None, None, str]] = {}
    for record in records:
        source_id = _fba_id(record) if fba else _local_id(record)
        result[source_id] = (source_id, record, None, None, _json_hash(record))
    return list(result.values())


def _should_commit_page(page: int, row_count: int, page_size: int) -> bool:
    return (
        page == 1
        or page % INVENTORY_COMMIT_EVERY_PAGES == 0
        or row_count < page_size
    )


# ---------------------------------------------------------------------------
# 阶段耗时探针（2026-11-13）
# ---------------------------------------------------------------------------
# 库存步骤是整条流水线里最慢的一步（实测 15 分钟），但"慢在哪"一直没有数据：
# 分页等待？ODS 写入？STG upsert？逐页 JSON 校验？还是余额变化发布？
# 没有这条数据就只能瞎猜着改，容易改错。
#
# `INVENTORY_PROFILE=1` 时把各阶段秒数累计并在每个域结束时打印一次；默认关闭，
# 关闭时只有几次 `time.monotonic()` 的开销，不影响生产行为。
PROFILE_ENV = "INVENTORY_PROFILE"
_PHASE_SECONDS: dict[str, float] = {}


def profile_enabled() -> bool:
    return os.getenv(PROFILE_ENV, "").strip().lower() in {"1", "true", "yes"}


@contextmanager
def _timed(phase: str):
    """累计某阶段耗时；未开启探针时不记录，调用方无需判断。"""
    if not profile_enabled():
        yield
        return
    started = time.monotonic()
    try:
        yield
    finally:
        _PHASE_SECONDS[phase] = _PHASE_SECONDS.get(phase, 0.0) + (
            time.monotonic() - started
        )


def _report_profile(domain: str, wall_seconds: float) -> None:
    if not profile_enabled():
        return
    items = sorted(
        (
            (phase, seconds)
            for phase, seconds in _PHASE_SECONDS.items()
            if phase.startswith(f"{domain}.")
        ),
        key=lambda item: item[1],
        reverse=True,
    )
    total = sum(seconds for _, seconds in items)
    print(
        f"inventory profile domain={domain} wall={wall_seconds:.1f}s "
        f"measured={total:.1f}s unaccounted={max(wall_seconds - total, 0.0):.1f}s "
        + " ".join(f"{phase.split('.', 1)[1]}={seconds:.1f}s" for phase, seconds in items),
        flush=True,
    )


def page_concurrency() -> int:
    """同一 domain 内允许同时在途的分页请求数（1~8，默认 1）。

    限速器按 path 起点 1.05 秒间隔，所以并发只重叠响应等待，不会突破
    线上一直遵守的请求起点间隔；非法配置按 1 处理，宁慢不失控。
    """
    raw = os.getenv(PAGE_CONCURRENCY_ENV, "1").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        print(
            f"inventory 忽略非法 {PAGE_CONCURRENCY_ENV}={raw!r}，按 1 处理",
            flush=True,
        )
        return 1
    return max(1, min(value, PAGE_CONCURRENCY_MAX))


def _persist_local_stg(connection: Any, context: SourceContext, records: list[dict[str, Any]], run_id: int) -> int:
    with _timed("local.prepare"):
        prepared = _prepare(records, fba=False)
        raw_map, inserted = _persist_raw_page(
            connection, context, LOCAL_RESOURCE, prepared, run_id
        )
    rows = []
    with _timed("local.build_rows"):
        for source_id, record, _, _, payload_hash in prepared:
            rows.append(
                (
                    context.source_account_id, source_id, _integer(record.get("wid")) or 0,
                    _integer(record.get("product_id")) or 0, _text(record.get("sku")) or "",
                    _text(record.get("seller_id")) or "", _text(record.get("fnsku")) or "",
                    *[_integer(record.get(k)) for k in LOCAL_INTEGER_COLUMNS],
                    *[_decimal(record.get(k)) for k in LOCAL_DECIMAL_COLUMNS],
                    _integer(record.get("average_age")),
                    Jsonb(record.get("stock_age_list") or []),
                    Jsonb(record.get("third_inventory") or {}),
                    _inventory_balance_hash(record, fba=False), payload_hash,
                    raw_map[(source_id, payload_hash)], run_id,
                )
            )
    with _timed("local.stg_upsert"):
        loaded = _execute_bulk_values(
            connection,
            """INSERT INTO stg.lingxing_local_inventory_current (
                source_account_id, source_record_id, wid, product_id, sku, seller_id, fnsku,
                product_total, product_valid_num, expect_valid_num, product_bad_num,
                product_qc_num, product_lock_num, good_lock_num, bad_lock_num,
                quantity_receive, expect_pending_num, product_onway, available_inventory_box_qty,
                stock_cost_total, stock_cost, purchase_price, price, head_stock_price,
                stock_price, transit_head_cost, average_age, stock_age_list, third_inventory,
                balance_hash, state_hash, raw_id, sync_run_id
            ) """,
            rows,
            """ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
                wid=EXCLUDED.wid, product_id=EXCLUDED.product_id, sku=EXCLUDED.sku,
                seller_id=EXCLUDED.seller_id, fnsku=EXCLUDED.fnsku,
                product_total=EXCLUDED.product_total, product_valid_num=EXCLUDED.product_valid_num,
                expect_valid_num=EXCLUDED.expect_valid_num, product_bad_num=EXCLUDED.product_bad_num,
                product_qc_num=EXCLUDED.product_qc_num, product_lock_num=EXCLUDED.product_lock_num,
                good_lock_num=EXCLUDED.good_lock_num, bad_lock_num=EXCLUDED.bad_lock_num,
                quantity_receive=EXCLUDED.quantity_receive, expect_pending_num=EXCLUDED.expect_pending_num,
                product_onway=EXCLUDED.product_onway, available_inventory_box_qty=EXCLUDED.available_inventory_box_qty,
                stock_cost_total=EXCLUDED.stock_cost_total, stock_cost=EXCLUDED.stock_cost,
                purchase_price=EXCLUDED.purchase_price, price=EXCLUDED.price,
                head_stock_price=EXCLUDED.head_stock_price, stock_price=EXCLUDED.stock_price,
                transit_head_cost=EXCLUDED.transit_head_cost, average_age=EXCLUDED.average_age,
                stock_age_list=EXCLUDED.stock_age_list, third_inventory=EXCLUDED.third_inventory,
                balance_hash=EXCLUDED.balance_hash, state_hash=EXCLUDED.state_hash,
                raw_id=EXCLUDED.raw_id, sync_run_id=EXCLUDED.sync_run_id,
                last_seen_at=now()""",
        )
    with _timed("local.assert"):
        _assert_local_stg_matches_raw(
            connection,
            context.source_account_id,
            run_id,
            [row[1] for row in rows],
        )
    return loaded, inserted


def _assert_local_stg_matches_raw(
    connection: Any,
    source_account_id: int,
    run_id: int,
    source_record_ids: list[str],
) -> None:
    """Fail the page when structured local stock differs from the raw payload."""
    if not source_record_ids:
        return
    comparisons = " OR ".join(
        f"s.{column}::numeric IS DISTINCT FROM NULLIF(r.payload->>'{column}', '')::numeric"
        for column in (*LOCAL_INTEGER_COLUMNS, *LOCAL_DECIMAL_COLUMNS)
    )
    row = connection.execute(
        f"""
        SELECT count(*), min(s.source_record_id)
        FROM stg.lingxing_local_inventory_current s
        JOIN ods.source_api_raw r ON r.raw_id=s.raw_id
        WHERE s.source_account_id=%s AND s.sync_run_id=%s
          AND s.source_record_id=ANY(%s)
          AND ({comparisons})
        """,
        (source_account_id, run_id, source_record_ids),
    ).fetchone()
    if row[0]:
        raise RuntimeError(
            "本地库存STG与ODS原始字段不一致: "
            f"mismatched_rows={row[0]}, sample_source_record_id={row[1]}"
        )


def _build_fba_stg_row(
    source_account_id: int,
    source_id: str,
    record: dict[str, Any],
    payload_hash: str,
    raw_id: int,
    run_id: int,
) -> tuple[Any, ...]:
    values = {
        "source_account_id": source_account_id,
        "source_record_id": source_id,
        **{column: _integer(record.get(column)) for column in FBA_INTEGER_COLUMNS},
        **{column: _decimal(record.get(column)) for column in FBA_DECIMAL_COLUMNS},
        "msku": _text(record.get("msku")) or "",
        "fnsku": _text(record.get("fnsku")) or "",
        "asin": _text(record.get("asin")) or "",
        "sku": _text(record.get("sku")) or "",
        "wname": _text(record.get("wname")),
        "name": _text(record.get("name")),
        "product_name": _text(record.get("product_name")),
        "product_image": _text(record.get("product_image")),
        "brand_name": _text(record.get("brand_name")),
        "category_name": _text(record.get("category_name")),
        "fulfillment_channel_name": _text(record.get("fulfillment_channel_name")),
        "fba_inventory_level_health_status": _text(record.get("fba_inventory_level_health_status")),
        "low_inventory_level_fee_applied": _text(record.get("low_inventory_level_fee_applied")),
        "recommended_action": _text(record.get("recommended_action")),
        "shared_inventory": Jsonb(record.get("afn_fulfillable_quantity_multi") or []),
        "balance_hash": _inventory_balance_hash(record, fba=True),
        "state_hash": payload_hash,
        "raw_id": raw_id,
        "sync_run_id": run_id,
    }
    return tuple(values[column] for column in FBA_STG_COLUMNS)


def _persist_fba_stg(connection: Any, context: SourceContext, records: list[dict[str, Any]], run_id: int) -> int:
    with _timed("fba.prepare"):
        prepared = _prepare(records, fba=True)
        raw_map, inserted = _persist_raw_page(
            connection, context, FBA_RESOURCE, prepared, run_id
        )
    rows = []
    with _timed("fba.build_rows"):
        for source_id, record, _, _, payload_hash in prepared:
            rows.append(
                _build_fba_stg_row(
                    context.source_account_id,
                    source_id,
                    record,
                    payload_hash,
                    raw_map[(source_id, payload_hash)],
                    run_id,
                )
            )
    with _timed("fba.stg_upsert"):
        loaded = _execute_bulk_values(
            connection,
            """INSERT INTO stg.lingxing_fba_inventory_current (
                source_account_id, source_record_id, sid, msku, fnsku, asin, sku, wname, name,
                product_name, product_image, brand_id, brand_name, category_id, category_name,
                share_type, fulfillment_channel_name, stock_cost_total, cost,
                afn_fulfillable_quantity, reserved_fc_transfers, reserved_fc_processing,
                reserved_customerorders, total_fulfillable_quantity, afn_reserved_quantity,
                afn_unsellable_quantity, afn_inbound_working_quantity, afn_inbound_shipped_quantity,
                afn_inbound_receiving_quantity, afn_erp_real_shipped_quantity, afn_researching_quantity,
                inv_age_0_to_30_days, inv_age_31_to_60_days, inv_age_61_to_90_days, inv_age_0_to_90_days,
                inv_age_91_to_180_days, inv_age_181_to_270_days, inv_age_271_to_330_days,
                inv_age_331_to_365_days, inv_age_271_to_365_days, inv_age_365_plus_days,
                estimated_excess_quantity, estimated_storage_cost_next_month, fba_minimum_inventory_level,
                historical_days_of_supply, short_term_historical_days_of_supply, long_term_historical_days_of_supply,
                sell_through, fba_inventory_level_health_status, low_inventory_level_fee_applied,
                recommended_action, shared_inventory, balance_hash, state_hash, raw_id, sync_run_id
            ) """,
            rows,
            """ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
                sid=EXCLUDED.sid, msku=EXCLUDED.msku, fnsku=EXCLUDED.fnsku, asin=EXCLUDED.asin,
                sku=EXCLUDED.sku, wname=EXCLUDED.wname, name=EXCLUDED.name,
                product_name=EXCLUDED.product_name, product_image=EXCLUDED.product_image,
                brand_id=EXCLUDED.brand_id, brand_name=EXCLUDED.brand_name, category_id=EXCLUDED.category_id,
                category_name=EXCLUDED.category_name, share_type=EXCLUDED.share_type,
                fulfillment_channel_name=EXCLUDED.fulfillment_channel_name, stock_cost_total=EXCLUDED.stock_cost_total,
                cost=EXCLUDED.cost, afn_fulfillable_quantity=EXCLUDED.afn_fulfillable_quantity,
                reserved_fc_transfers=EXCLUDED.reserved_fc_transfers, reserved_fc_processing=EXCLUDED.reserved_fc_processing,
                reserved_customerorders=EXCLUDED.reserved_customerorders, total_fulfillable_quantity=EXCLUDED.total_fulfillable_quantity,
                afn_reserved_quantity=EXCLUDED.afn_reserved_quantity, afn_unsellable_quantity=EXCLUDED.afn_unsellable_quantity,
                afn_inbound_working_quantity=EXCLUDED.afn_inbound_working_quantity, afn_inbound_shipped_quantity=EXCLUDED.afn_inbound_shipped_quantity,
                afn_inbound_receiving_quantity=EXCLUDED.afn_inbound_receiving_quantity, afn_erp_real_shipped_quantity=EXCLUDED.afn_erp_real_shipped_quantity,
                afn_researching_quantity=EXCLUDED.afn_researching_quantity, inv_age_0_to_30_days=EXCLUDED.inv_age_0_to_30_days,
                inv_age_31_to_60_days=EXCLUDED.inv_age_31_to_60_days, inv_age_61_to_90_days=EXCLUDED.inv_age_61_to_90_days,
                inv_age_0_to_90_days=EXCLUDED.inv_age_0_to_90_days, inv_age_91_to_180_days=EXCLUDED.inv_age_91_to_180_days,
                inv_age_181_to_270_days=EXCLUDED.inv_age_181_to_270_days, inv_age_271_to_330_days=EXCLUDED.inv_age_271_to_330_days,
                inv_age_331_to_365_days=EXCLUDED.inv_age_331_to_365_days, inv_age_271_to_365_days=EXCLUDED.inv_age_271_to_365_days,
                inv_age_365_plus_days=EXCLUDED.inv_age_365_plus_days, estimated_excess_quantity=EXCLUDED.estimated_excess_quantity,
                estimated_storage_cost_next_month=EXCLUDED.estimated_storage_cost_next_month,
                fba_minimum_inventory_level=EXCLUDED.fba_minimum_inventory_level,
                historical_days_of_supply=EXCLUDED.historical_days_of_supply,
                short_term_historical_days_of_supply=EXCLUDED.short_term_historical_days_of_supply,
                long_term_historical_days_of_supply=EXCLUDED.long_term_historical_days_of_supply,
                sell_through=EXCLUDED.sell_through, fba_inventory_level_health_status=EXCLUDED.fba_inventory_level_health_status,
                low_inventory_level_fee_applied=EXCLUDED.low_inventory_level_fee_applied,
                recommended_action=EXCLUDED.recommended_action, shared_inventory=EXCLUDED.shared_inventory,
                balance_hash=EXCLUDED.balance_hash, state_hash=EXCLUDED.state_hash,
                raw_id=EXCLUDED.raw_id, sync_run_id=EXCLUDED.sync_run_id,
                last_seen_at=now()""",
        )
    with _timed("fba.assert"):
        _assert_fba_stg_matches_raw(
            connection,
            context.source_account_id,
            run_id,
            [row[1] for row in rows],
        )
    return loaded, inserted


def _assert_fba_stg_matches_raw(
    connection: Any,
    source_account_id: int,
    run_id: int,
    source_record_ids: list[str],
) -> None:
    """Fail the page before publish when structured stock differs from ODS raw."""
    if not source_record_ids:
        return
    comparisons = " OR ".join(
        f"s.{column}::numeric IS DISTINCT FROM NULLIF(r.payload->>'{column}', '')::numeric"
        for column in (*FBA_INTEGER_COLUMNS[4:], *FBA_DECIMAL_COLUMNS)
    )
    row = connection.execute(
        f"""
        SELECT count(*), min(s.source_record_id)
        FROM stg.lingxing_fba_inventory_current s
        JOIN ods.source_api_raw r ON r.raw_id=s.raw_id
        WHERE s.source_account_id=%s AND s.sync_run_id=%s
          AND s.source_record_id=ANY(%s)
          AND ({comparisons})
        """,
        (source_account_id, run_id, source_record_ids),
    ).fetchone()
    if row[0]:
        raise RuntimeError(
            "FBA库存STG与ODS原始字段不一致: "
            f"mismatched_rows={row[0]}, sample_source_record_id={row[1]}"
        )


def _publish(connection: Any, context: SourceContext, run_id: int, *, fba: bool, snapshot_date: date) -> dict[str, int]:
    if fba:
        connection.execute(f"""
            INSERT INTO dwd.fact_inventory_balance_change (
                source_account_id, inventory_domain, source_record_id, change_type,
                previous_raw_id, current_raw_id, previous_values, current_values, sync_run_id
            )
            SELECT x.source_account_id, 'fba', x.source_record_id,
                   CASE WHEN d.fba_inventory_id IS NULL THEN 'initial' ELSE 'changed' END,
                   d.raw_id, x.raw_id,
                   CASE WHEN d.fba_inventory_id IS NULL THEN '{{}}'::jsonb ELSE {FBA_BALANCE_JSON_PREVIOUS} END,
                   {FBA_BALANCE_JSON_CURRENT}, %s
            FROM stg.lingxing_fba_inventory_current x
            LEFT JOIN dwd.fact_fba_inventory_current d
              ON d.source_account_id=x.source_account_id AND d.source_record_id=x.source_record_id
            WHERE x.source_account_id=%s AND x.sync_run_id=%s
              AND (d.fba_inventory_id IS NULL OR d.balance_hash IS DISTINCT FROM x.balance_hash)
        """, (run_id, context.source_account_id, run_id))
        connection.execute(f"""
            INSERT INTO dwd.fact_inventory_balance_change (
                source_account_id, inventory_domain, source_record_id, change_type,
                previous_raw_id, current_raw_id, previous_values, current_values, sync_run_id
            )
            SELECT d.source_account_id, 'fba', d.source_record_id, 'removed',
                   d.raw_id, NULL, {FBA_BALANCE_JSON_PREVIOUS}, '{{}}'::jsonb, %s
            FROM dwd.fact_fba_inventory_current d
            WHERE d.source_account_id=%s
              AND NOT EXISTS (
                  SELECT 1 FROM stg.lingxing_fba_inventory_current x
                  WHERE x.source_account_id=d.source_account_id
                    AND x.sync_run_id=%s AND x.source_record_id=d.source_record_id
              )
        """, (run_id, context.source_account_id, run_id))
        connection.execute("""
            INSERT INTO mdm.entity_xref (
                entity_type, entity_id, source_system_id, source_account_id,
                source_entity_type, source_record_id, source_business_code
            )
            SELECT 'warehouse', w.warehouse_id, ss.source_system_id, w.source_account_id,
                   'warehouse', w.source_warehouse_id::text, w.warehouse_code
            FROM mdm.warehouse w JOIN meta.source_system ss ON ss.source_code='lingxing'
            WHERE w.source_account_id=%s
            ON CONFLICT DO NOTHING
        """, (context.source_account_id,))
        connection.execute("""
            INSERT INTO dwd.fact_fba_inventory_current (
                source_account_id, source_record_id, store_id, channel_listing_id, product_sku_id,
                sid, msku, fnsku, asin, sku, wname, name, product_name, product_image,
                brand_id, brand_name, category_id, category_name, share_type, fulfillment_channel_name,
                stock_cost_total, cost, afn_fulfillable_quantity, reserved_fc_transfers,
                reserved_fc_processing, reserved_customerorders, total_fulfillable_quantity,
                afn_reserved_quantity, afn_unsellable_quantity, afn_inbound_working_quantity,
                afn_inbound_shipped_quantity, afn_inbound_receiving_quantity, afn_erp_real_shipped_quantity,
                afn_researching_quantity, inv_age_0_to_30_days, inv_age_31_to_60_days,
                inv_age_61_to_90_days, inv_age_0_to_90_days, inv_age_91_to_180_days,
                inv_age_181_to_270_days, inv_age_271_to_330_days, inv_age_331_to_365_days,
                inv_age_271_to_365_days, inv_age_365_plus_days, estimated_excess_quantity,
                estimated_storage_cost_next_month, fba_minimum_inventory_level, historical_days_of_supply,
                short_term_historical_days_of_supply, long_term_historical_days_of_supply, sell_through,
                fba_inventory_level_health_status, low_inventory_level_fee_applied, recommended_action,
                shared_inventory, raw_id, sync_run_id, balance_hash, state_hash, observed_at, data_updated_at
            )
            SELECT x.source_account_id, x.source_record_id, sx.entity_id, cl.channel_listing_id,
                   COALESCE(cl.product_sku_id, ps.product_sku_id), x.sid, x.msku, x.fnsku, x.asin,
                   x.sku, x.wname, x.name, x.product_name, x.product_image, x.brand_id, x.brand_name,
                   x.category_id, x.category_name, x.share_type, x.fulfillment_channel_name,
                   x.stock_cost_total, x.cost, x.afn_fulfillable_quantity, x.reserved_fc_transfers,
                   x.reserved_fc_processing, x.reserved_customerorders, x.total_fulfillable_quantity,
                   x.afn_reserved_quantity, x.afn_unsellable_quantity, x.afn_inbound_working_quantity,
                   x.afn_inbound_shipped_quantity, x.afn_inbound_receiving_quantity, x.afn_erp_real_shipped_quantity,
                   x.afn_researching_quantity, x.inv_age_0_to_30_days, x.inv_age_31_to_60_days,
                   x.inv_age_61_to_90_days, x.inv_age_0_to_90_days, x.inv_age_91_to_180_days,
                   x.inv_age_181_to_270_days, x.inv_age_271_to_330_days, x.inv_age_331_to_365_days,
                   x.inv_age_271_to_365_days, x.inv_age_365_plus_days, x.estimated_excess_quantity,
                   x.estimated_storage_cost_next_month, x.fba_minimum_inventory_level, x.historical_days_of_supply,
                   x.short_term_historical_days_of_supply, x.long_term_historical_days_of_supply, x.sell_through,
                   x.fba_inventory_level_health_status, x.low_inventory_level_fee_applied, x.recommended_action,
                   x.shared_inventory, x.raw_id, x.sync_run_id, x.balance_hash, x.state_hash, now(),
                   CASE WHEN d.state_hash IS DISTINCT FROM x.state_hash THEN now() ELSE d.data_updated_at END
            FROM stg.lingxing_fba_inventory_current x
            LEFT JOIN mdm.entity_xref sx ON sx.source_account_id=x.source_account_id
              AND sx.source_entity_type='store' AND sx.source_record_id=x.sid::text AND sx.is_current
            LEFT JOIN LATERAL (
                SELECT cl.channel_listing_id, cl.product_sku_id
                FROM mdm.channel_listing cl
                WHERE cl.store_id=sx.entity_id
                  AND (
                      cl.seller_sku=x.msku
                      OR (NULLIF(x.fnsku, '') IS NOT NULL AND cl.fnsku=x.fnsku)
                      OR (NULLIF(x.asin, '') IS NOT NULL AND cl.asin=x.asin)
                  )
                ORDER BY
                    CASE
                        WHEN cl.seller_sku=x.msku THEN 1
                        WHEN NULLIF(x.fnsku, '') IS NOT NULL AND cl.fnsku=x.fnsku THEN 2
                        WHEN NULLIF(x.asin, '') IS NOT NULL AND cl.asin=x.asin THEN 3
                        ELSE 4
                    END,
                    CASE WHEN cl.product_sku_id IS NULL THEN 1 ELSE 0 END,
                    cl.updated_at DESC NULLS LAST,
                    cl.channel_listing_id
                LIMIT 1
            ) cl ON true
            LEFT JOIN mdm.product_sku ps ON ps.business_sku=x.sku
            LEFT JOIN dwd.fact_fba_inventory_current d ON d.source_account_id=x.source_account_id
              AND d.source_record_id=x.source_record_id
            WHERE x.source_account_id=%s AND x.sync_run_id=%s
            ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
                store_id=EXCLUDED.store_id, channel_listing_id=EXCLUDED.channel_listing_id,
                product_sku_id=EXCLUDED.product_sku_id, msku=EXCLUDED.msku, fnsku=EXCLUDED.fnsku,
                asin=EXCLUDED.asin, sku=EXCLUDED.sku, wname=EXCLUDED.wname, name=EXCLUDED.name,
                product_name=EXCLUDED.product_name, product_image=EXCLUDED.product_image,
                stock_cost_total=EXCLUDED.stock_cost_total, cost=EXCLUDED.cost,
                afn_fulfillable_quantity=EXCLUDED.afn_fulfillable_quantity,
                reserved_fc_transfers=EXCLUDED.reserved_fc_transfers, reserved_fc_processing=EXCLUDED.reserved_fc_processing,
                reserved_customerorders=EXCLUDED.reserved_customerorders, total_fulfillable_quantity=EXCLUDED.total_fulfillable_quantity,
                afn_reserved_quantity=EXCLUDED.afn_reserved_quantity, afn_unsellable_quantity=EXCLUDED.afn_unsellable_quantity,
                afn_inbound_working_quantity=EXCLUDED.afn_inbound_working_quantity, afn_inbound_shipped_quantity=EXCLUDED.afn_inbound_shipped_quantity,
                afn_inbound_receiving_quantity=EXCLUDED.afn_inbound_receiving_quantity, afn_erp_real_shipped_quantity=EXCLUDED.afn_erp_real_shipped_quantity,
                afn_researching_quantity=EXCLUDED.afn_researching_quantity, inv_age_0_to_30_days=EXCLUDED.inv_age_0_to_30_days,
                inv_age_31_to_60_days=EXCLUDED.inv_age_31_to_60_days, inv_age_61_to_90_days=EXCLUDED.inv_age_61_to_90_days,
                inv_age_0_to_90_days=EXCLUDED.inv_age_0_to_90_days, inv_age_91_to_180_days=EXCLUDED.inv_age_91_to_180_days,
                inv_age_181_to_270_days=EXCLUDED.inv_age_181_to_270_days, inv_age_271_to_330_days=EXCLUDED.inv_age_271_to_330_days,
                inv_age_331_to_365_days=EXCLUDED.inv_age_331_to_365_days, inv_age_271_to_365_days=EXCLUDED.inv_age_271_to_365_days,
                inv_age_365_plus_days=EXCLUDED.inv_age_365_plus_days, estimated_excess_quantity=EXCLUDED.estimated_excess_quantity,
                estimated_storage_cost_next_month=EXCLUDED.estimated_storage_cost_next_month,
                fba_minimum_inventory_level=EXCLUDED.fba_minimum_inventory_level,
                historical_days_of_supply=EXCLUDED.historical_days_of_supply,
                short_term_historical_days_of_supply=EXCLUDED.short_term_historical_days_of_supply,
                long_term_historical_days_of_supply=EXCLUDED.long_term_historical_days_of_supply,
                sell_through=EXCLUDED.sell_through, fba_inventory_level_health_status=EXCLUDED.fba_inventory_level_health_status,
                low_inventory_level_fee_applied=EXCLUDED.low_inventory_level_fee_applied,
                recommended_action=EXCLUDED.recommended_action, shared_inventory=EXCLUDED.shared_inventory,
                raw_id=EXCLUDED.raw_id, sync_run_id=EXCLUDED.sync_run_id,
                balance_hash=EXCLUDED.balance_hash, state_hash=EXCLUDED.state_hash,
                observed_at=now(), data_updated_at=EXCLUDED.data_updated_at
        """, (context.source_account_id, run_id))
        connection.execute("""DELETE FROM dwd.fact_fba_inventory_current d
            WHERE d.source_account_id=%s AND NOT EXISTS (
                SELECT 1 FROM stg.lingxing_fba_inventory_current x
                WHERE x.source_account_id=d.source_account_id AND x.sync_run_id=%s
                  AND x.source_record_id=d.source_record_id)""", (context.source_account_id, run_id))
        return {"current_rows": int(connection.execute("SELECT count(*) FROM dwd.fact_fba_inventory_current WHERE source_account_id=%s", (context.source_account_id,)).fetchone()[0])}
    connection.execute(f"""
        INSERT INTO dwd.fact_inventory_balance_change (
            source_account_id, inventory_domain, source_record_id, change_type,
                previous_raw_id, current_raw_id, previous_values, current_values, sync_run_id
        )
        SELECT x.source_account_id, 'local', x.source_record_id,
               CASE WHEN d.local_inventory_id IS NULL THEN 'initial' ELSE 'changed' END,
               d.raw_id, x.raw_id,
               CASE WHEN d.local_inventory_id IS NULL THEN '{{}}'::jsonb ELSE {LOCAL_BALANCE_JSON_PREVIOUS} END,
               {LOCAL_BALANCE_JSON_CURRENT}, %s
        FROM stg.lingxing_local_inventory_current x
        LEFT JOIN dwd.fact_local_inventory_current d
          ON d.source_account_id=x.source_account_id AND d.source_record_id=x.source_record_id
        WHERE x.source_account_id=%s AND x.sync_run_id=%s
          AND (d.local_inventory_id IS NULL OR d.balance_hash IS DISTINCT FROM x.balance_hash)
    """, (run_id, context.source_account_id, run_id))
    connection.execute(f"""
        INSERT INTO dwd.fact_inventory_balance_change (
            source_account_id, inventory_domain, source_record_id, change_type,
            previous_raw_id, current_raw_id, previous_values, current_values, sync_run_id
        )
        SELECT d.source_account_id, 'local', d.source_record_id, 'removed',
               d.raw_id, NULL, {LOCAL_BALANCE_JSON_PREVIOUS}, '{{}}'::jsonb, %s
        FROM dwd.fact_local_inventory_current d
        WHERE d.source_account_id=%s
          AND NOT EXISTS (
              SELECT 1 FROM stg.lingxing_local_inventory_current x
              WHERE x.source_account_id=d.source_account_id
                AND x.sync_run_id=%s AND x.source_record_id=d.source_record_id
          )
    """, (run_id, context.source_account_id, run_id))
    connection.execute("""
        INSERT INTO mdm.warehouse (source_account_id, source_warehouse_id, warehouse_code, warehouse_name, warehouse_type)
        SELECT %s, wid, 'lingxing:'||wid::text,
               CASE WHEN wid=7386 THEN '佛山仓库' ELSE NULL END,
               CASE WHEN wid=7386 THEN 'local' ELSE 'unknown' END
        FROM stg.lingxing_local_inventory_current
        WHERE source_account_id=%s AND sync_run_id=%s
        GROUP BY wid
        ON CONFLICT (source_account_id, source_warehouse_id) DO UPDATE SET
            warehouse_name=COALESCE(EXCLUDED.warehouse_name, mdm.warehouse.warehouse_name),
            warehouse_type=CASE WHEN EXCLUDED.warehouse_type <> 'unknown' THEN EXCLUDED.warehouse_type ELSE mdm.warehouse.warehouse_type END,
            updated_at=now()
    """, (context.source_account_id, context.source_account_id, run_id))
    connection.execute("""INSERT INTO dwd.fact_local_inventory_current (
        source_account_id, source_record_id, warehouse_id, product_sku_id, source_product_id, wid,
        sku, seller_id, fnsku, product_total, product_valid_num, expect_valid_num, product_bad_num,
        product_qc_num, product_lock_num, good_lock_num, bad_lock_num, quantity_receive,
        expect_pending_num, product_onway, available_inventory_box_qty, stock_cost_total, stock_cost,
        purchase_price, price, head_stock_price, stock_price, transit_head_cost, average_age,
        stock_age_list, third_inventory, raw_id, sync_run_id, balance_hash, state_hash, observed_at, data_updated_at
    ) SELECT x.source_account_id, x.source_record_id, w.warehouse_id, ps.product_sku_id,
        x.product_id, x.wid, x.sku, x.seller_id, x.fnsku, x.product_total, x.product_valid_num,
        x.expect_valid_num, x.product_bad_num, x.product_qc_num, x.product_lock_num, x.good_lock_num,
        x.bad_lock_num, x.quantity_receive, x.expect_pending_num, x.product_onway,
        x.available_inventory_box_qty, x.stock_cost_total, x.stock_cost, x.purchase_price, x.price,
        x.head_stock_price, x.stock_price, x.transit_head_cost, x.average_age, x.stock_age_list,
        x.third_inventory, x.raw_id, x.sync_run_id, x.balance_hash, x.state_hash, now(),
        CASE WHEN d.state_hash IS DISTINCT FROM x.state_hash THEN now() ELSE d.data_updated_at END
    FROM stg.lingxing_local_inventory_current x
    JOIN mdm.warehouse w ON w.source_account_id=x.source_account_id AND w.source_warehouse_id=x.wid
    LEFT JOIN mdm.product_sku ps ON ps.business_sku=x.sku
    LEFT JOIN dwd.fact_local_inventory_current d ON d.source_account_id=x.source_account_id AND d.source_record_id=x.source_record_id
    WHERE x.source_account_id=%s AND x.sync_run_id=%s
    ON CONFLICT (source_account_id, source_record_id) DO UPDATE SET
        warehouse_id=EXCLUDED.warehouse_id, product_sku_id=EXCLUDED.product_sku_id,
        product_total=EXCLUDED.product_total, product_valid_num=EXCLUDED.product_valid_num,
        expect_valid_num=EXCLUDED.expect_valid_num, product_bad_num=EXCLUDED.product_bad_num,
        product_qc_num=EXCLUDED.product_qc_num, product_lock_num=EXCLUDED.product_lock_num,
        good_lock_num=EXCLUDED.good_lock_num, bad_lock_num=EXCLUDED.bad_lock_num,
        quantity_receive=EXCLUDED.quantity_receive, expect_pending_num=EXCLUDED.expect_pending_num,
        product_onway=EXCLUDED.product_onway, available_inventory_box_qty=EXCLUDED.available_inventory_box_qty,
        stock_cost_total=EXCLUDED.stock_cost_total, stock_cost=EXCLUDED.stock_cost,
        purchase_price=EXCLUDED.purchase_price, price=EXCLUDED.price, head_stock_price=EXCLUDED.head_stock_price,
        stock_price=EXCLUDED.stock_price, transit_head_cost=EXCLUDED.transit_head_cost,
        average_age=EXCLUDED.average_age, stock_age_list=EXCLUDED.stock_age_list,
        third_inventory=EXCLUDED.third_inventory, raw_id=EXCLUDED.raw_id, sync_run_id=EXCLUDED.sync_run_id,
        balance_hash=EXCLUDED.balance_hash, state_hash=EXCLUDED.state_hash,
        observed_at=now(), data_updated_at=EXCLUDED.data_updated_at
    """, (context.source_account_id, run_id))
    connection.execute("""DELETE FROM dwd.fact_local_inventory_current d
        WHERE d.source_account_id=%s AND NOT EXISTS (
            SELECT 1 FROM stg.lingxing_local_inventory_current x
            WHERE x.source_account_id=d.source_account_id AND x.sync_run_id=%s
              AND x.source_record_id=d.source_record_id)""", (context.source_account_id, run_id))
    return {"current_rows": int(connection.execute("SELECT count(*) FROM dwd.fact_local_inventory_current WHERE source_account_id=%s", (context.source_account_id,)).fetchone()[0])}


def _refresh_daily(connection: Any, context: SourceContext, run_id: int, snapshot_date: date) -> int:
    connection.execute("""INSERT INTO dws.sku_inventory_daily (
        snapshot_date, product_sku_id, business_sku, local_available_qty, local_bad_qty,
        local_qc_qty, local_locked_qty, local_pending_qty, local_onway_qty, fba_available_qty,
        fba_reserved_qty, fba_unsellable_qty, fba_inbound_working_qty, fba_inbound_shipped_qty,
        fba_inbound_receiving_qty, fba_actual_onway_qty, fba_researching_qty, local_stock_cost,
        fba_stock_cost, source_account_id, sync_run_id
    )
    SELECT snapshot_date, product_sku_id, business_sku,
        COALESCE(sum(q.local_available_qty),0) AS local_available_qty, COALESCE(sum(q.local_bad_qty),0) AS local_bad_qty,
        COALESCE(sum(q.local_qc_qty),0) AS local_qc_qty, COALESCE(sum(q.local_locked_qty),0) AS local_locked_qty,
        COALESCE(sum(q.local_pending_qty),0) AS local_pending_qty, COALESCE(sum(q.local_onway_qty),0) AS local_onway_qty,
        COALESCE(sum(q.fba_available_qty),0) AS fba_available_qty, COALESCE(sum(q.fba_reserved_qty),0) AS fba_reserved_qty,
        COALESCE(sum(q.fba_unsellable_qty),0) AS fba_unsellable_qty, COALESCE(sum(q.fba_inbound_working_qty),0) AS fba_inbound_working_qty,
        COALESCE(sum(q.fba_inbound_shipped_qty),0) AS fba_inbound_shipped_qty,
        COALESCE(sum(q.fba_inbound_receiving_qty),0) AS fba_inbound_receiving_qty,
        COALESCE(sum(q.fba_actual_onway_qty),0) AS fba_actual_onway_qty, COALESCE(sum(q.fba_researching_qty),0) AS fba_researching_qty,
        COALESCE(sum(q.local_stock_cost),0) AS local_stock_cost, COALESCE(sum(q.fba_stock_cost),0) AS fba_stock_cost,
        q.source_account_id, max(q.sync_run_id) AS sync_run_id
    FROM (
        SELECT %s snapshot_date, l.product_sku_id, COALESCE(ps.business_sku, l.sku) business_sku,
            sum(l.product_valid_num), sum(l.product_bad_num), sum(l.product_qc_num), sum(l.product_lock_num),
            sum(l.quantity_receive), sum(l.product_onway), 0::bigint, 0::bigint, 0::bigint, 0::bigint,
            0::bigint, 0::bigint, 0::bigint, 0::bigint, sum(l.stock_cost_total), 0::numeric, l.source_account_id, %s
        FROM dwd.fact_local_inventory_current l LEFT JOIN mdm.product_sku ps ON ps.product_sku_id=l.product_sku_id
        WHERE l.source_account_id=%s GROUP BY l.product_sku_id, COALESCE(ps.business_sku, l.sku), l.source_account_id
        UNION ALL
        SELECT %s, f.product_sku_id, COALESCE(ps.business_sku, f.sku), 0,0,0,0,0,0,
            sum(f.afn_fulfillable_quantity), sum(f.afn_reserved_quantity), sum(f.afn_unsellable_quantity),
            sum(f.afn_inbound_working_quantity), sum(f.afn_inbound_shipped_quantity), sum(f.afn_inbound_receiving_quantity),
            sum(f.afn_erp_real_shipped_quantity), sum(f.afn_researching_quantity), 0::numeric, sum(f.stock_cost_total), f.source_account_id, %s
        FROM dwd.fact_fba_inventory_current f LEFT JOIN mdm.product_sku ps ON ps.product_sku_id=f.product_sku_id
        WHERE f.source_account_id=%s GROUP BY f.product_sku_id, COALESCE(ps.business_sku, f.sku), f.source_account_id
    ) q(
        snapshot_date, product_sku_id, business_sku, local_available_qty, local_bad_qty,
        local_qc_qty, local_locked_qty, local_pending_qty, local_onway_qty, fba_available_qty,
        fba_reserved_qty, fba_unsellable_qty, fba_inbound_working_qty, fba_inbound_shipped_qty,
        fba_inbound_receiving_qty, fba_actual_onway_qty, fba_researching_qty, local_stock_cost,
        fba_stock_cost, source_account_id, sync_run_id
    ) GROUP BY snapshot_date, product_sku_id, business_sku, source_account_id
    ON CONFLICT (snapshot_date, source_account_id, business_sku) DO UPDATE SET
        product_sku_id=EXCLUDED.product_sku_id, local_available_qty=EXCLUDED.local_available_qty,
        local_bad_qty=EXCLUDED.local_bad_qty, local_qc_qty=EXCLUDED.local_qc_qty,
        local_locked_qty=EXCLUDED.local_locked_qty, local_pending_qty=EXCLUDED.local_pending_qty,
        local_onway_qty=EXCLUDED.local_onway_qty, fba_available_qty=EXCLUDED.fba_available_qty,
        fba_reserved_qty=EXCLUDED.fba_reserved_qty, fba_unsellable_qty=EXCLUDED.fba_unsellable_qty,
        fba_inbound_working_qty=EXCLUDED.fba_inbound_working_qty, fba_inbound_shipped_qty=EXCLUDED.fba_inbound_shipped_qty,
        fba_inbound_receiving_qty=EXCLUDED.fba_inbound_receiving_qty, fba_actual_onway_qty=EXCLUDED.fba_actual_onway_qty,
        fba_researching_qty=EXCLUDED.fba_researching_qty, local_stock_cost=EXCLUDED.local_stock_cost,
        fba_stock_cost=EXCLUDED.fba_stock_cost, sync_run_id=EXCLUDED.sync_run_id, calculated_at=now()""",
        (snapshot_date, run_id, context.source_account_id,
         snapshot_date, run_id, context.source_account_id),
    )
    return int(connection.execute("SELECT count(*) FROM dws.sku_inventory_daily WHERE snapshot_date=%s AND source_account_id=%s", (snapshot_date, context.source_account_id)).fetchone()[0])


async def _iter_pages(
    api: Any,
    endpoint: str,
    body: dict[str, Any],
    page_size: int,
    *,
    fba: bool,
    concurrency: int = 1,
    max_pages: int | None = None,
    on_requests: Any = None,
) -> Any:
    """按 offset 顺序产出 (page, offset, records, total)。

    每个窗口内最多并发 `concurrency` 页，逐页按 offset 顺序交出，保证写入顺序
    与串行版本一致；限速器仍按 path 起点 1.05 秒间隔，所以并发只重叠等待。
    短页/空页即接口自然耗尽，窗口内多余的响应直接丢弃（已发出的请求仍计入
    请求数，便于评估浪费）。
    """
    offset = 0
    page = 0
    while True:
        if max_pages is None:
            window = max(1, concurrency)
        else:
            window = max(1, min(concurrency, max_pages - page))
        offsets = [offset + index * page_size for index in range(window)]
        responses = await asyncio.gather(
            *[
                api.request(
                    "POST",
                    endpoint,
                    body={**body, "offset": start, "length": page_size},
                )
                for start in offsets
            ],
            return_exceptions=True,
        )
        if on_requests is not None:
            on_requests(len(responses))
        finished = False
        for item in responses:
            if isinstance(item, BaseException):
                raise item
            page += 1
            records, total = _page_records(item, fba=fba)
            yield page, offset, records, total
            offset += len(records)
            if (
                not records
                or len(records) < page_size
                or (total is not None and offset >= total)
                or (max_pages is not None and page >= max_pages)
            ):
                finished = True
                break
        if finished:
            return


async def _sync_domain(
    api: Any,
    context: SourceContext,
    *,
    fba: bool,
    sids: list[str],
    max_pages: int | None,
) -> dict[str, int]:
    """同步一个库存域（本地仓或 FBA），使用自己的连接与 sync_run 记录。"""
    domain = "fba" if fba else "local"
    endpoint = FBA_ENDPOINT if fba else LOCAL_ENDPOINT
    job = FBA_JOB if fba else LOCAL_JOB
    page_size = FBA_PAGE_SIZE if fba else LOCAL_PAGE_SIZE
    wall_started = time.monotonic()
    body: dict[str, Any] = {"sid": ",".join(sids)} if fba else {}
    stats = SyncStats()
    seen: set[str] = set()
    total: int | None = None
    natural_end = False
    concurrency = page_concurrency()
    print(
        f"inventory domain={domain} start page_size={page_size} "
        f"concurrency={concurrency}",
        flush=True,
    )
    with database_connection(profile="sync") as connection:
        run_id = _start_run(connection, context, job, "all")
        try:
            async for page, offset, records, total in _iter_pages(
                api,
                endpoint,
                body,
                page_size,
                fba=fba,
                concurrency=concurrency,
                max_pages=max_pages,
                on_requests=lambda count: setattr(
                    stats, "request_count", stats.request_count + count
                ),
            ):
                unique = []
                for record in records:
                    source_id = _fba_id(record) if fba else _local_id(record)
                    if source_id not in seen:
                        seen.add(source_id)
                        unique.append(record)
                if fba:
                    inserted, raw_inserted = _persist_fba_stg(
                        connection, context, unique, run_id
                    )
                else:
                    inserted, raw_inserted = _persist_local_stg(
                        connection, context, unique, run_id
                    )
                stats.rows_read += len(unique)
                stats.rows_inserted += raw_inserted
                stats.rows_skipped += len(records) - len(unique)
                if not records or len(records) < page_size:
                    # 短页/空页 = 接口自然耗尽，读到的就是当前全部数据
                    natural_end = True
                if _should_commit_page(page, len(records), page_size):
                    with _timed(f"{domain}.commit"):
                        connection.commit()
                print(
                    f"inventory domain={domain} page={page} offset={offset} "
                    f"rows={len(records)} unique={len(unique)} total={total}",
                    flush=True,
                )
            # 领星的 total 两个方向都不可靠：偶发少报（实际多返回一条），
            # 也偶发多报（2026-08-28 实测 total=98087 而实际唯一行 98086，
            # 活数据在 17 分钟翻页期间变动所致）。完整性以"短页自然耗尽"
            # 为准；只有未到自然末页且唯一数不足 total 时才判定不完整。
            complete = max_pages is None and total is not None and (
                len(seen) >= total or natural_end
            )
            if not complete:
                raise RuntimeError(
                    f"库存分页未完整完成: total={total}, unique={len(seen)}, "
                    f"max_pages={max_pages}"
                )
            if len(seen) < total:
                print(
                    f"inventory 接口total多报: total={total}, unique={len(seen)}, "
                    "按实际末页数据为准",
                    flush=True,
                )
            with _timed(f"{domain}.publish"):
                published = _publish(
                    connection,
                    context,
                    run_id,
                    fba=fba,
                    snapshot_date=datetime.now(SHANGHAI).date(),
                )
            stats.rows_updated = published.get("current_rows", 0)
            connection.commit()
            _finish_run(connection, run_id, "success", stats)
        except BaseException as error:
            connection.rollback()
            _finish_run(
                connection, run_id, "failed", stats, f"{type(error).__name__}: {error}"
            )
            raise
    _report_profile(domain, time.monotonic() - wall_started)
    return {f"{domain}_rows": len(seen), f"{domain}_requests": stats.request_count}


async def sync_inventory(*, max_pages: int | None = None) -> dict[str, int]:
    client = LingxingClient(default_timeout=120)
    # 不传 minimum_interval：让 lingxing_limits 按 path 容量决定间隔——本地仓
    # inventoryDetails 容量 1 → 1.05 秒；FBA fbaStock/fbaList 容量 3 → 0.35 秒。
    api = RateLimitedLingxingClient(client, budget_label="sync-inventory")
    result: dict[str, int] = {}
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            sids = [
                str(row[0])
                for row in connection.execute(
                    "SELECT sid FROM stg.lingxing_store "
                    "WHERE source_account_id=%s AND COALESCE(status,1)<>0 ORDER BY sid",
                    (context.source_account_id,),
                ).fetchall()
            ]
        if not sids:
            raise RuntimeError("没有可用领星店铺，无法同步FBA库存")
        # 2026-11-09 实测：领星对同一 path 的并发（即使换成独立会话）会回
        # code=3001008 new requests too frequently，但不同 path 可以同时请求。
        # 因此本地仓与 FBA 两个域并行（各自独立连接/run），单域内仍按
        # 1.05 秒起点间隔串行翻页。
        outcomes = await asyncio.gather(
            _sync_domain(api, context, fba=False, sids=sids, max_pages=max_pages),
            _sync_domain(api, context, fba=True, sids=sids, max_pages=max_pages),
            return_exceptions=True,
        )
        errors = [item for item in outcomes if isinstance(item, BaseException)]
        for item in outcomes:
            if not isinstance(item, BaseException):
                result.update(item)
        if errors:
            raise errors[0]
        with database_connection(profile="sync") as connection:
            run_id = _start_run(connection, context, "lingxing_inventory_daily", "all")
            try:
                result["daily_rows"] = _refresh_daily(
                    connection, context, run_id, datetime.now(SHANGHAI).date()
                )
                connection.commit()
                _finish_run(
                    connection,
                    run_id,
                    "success",
                    SyncStats(
                        rows_read=result["daily_rows"],
                        rows_inserted=result["daily_rows"],
                    ),
                )
            except BaseException as error:
                connection.rollback()
                _finish_run(
                    connection,
                    run_id,
                    "failed",
                    SyncStats(),
                    f"{type(error).__name__}: {error}",
                )
                raise
    finally:
        await client.close()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="同步领星本地仓和FBA库存")
    parser.add_argument("--max-pages", type=int, help="受控测试页数；不完整时不发布")
    args = parser.parse_args()
    result = asyncio.run(sync_inventory(max_pages=args.max_pages))
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
