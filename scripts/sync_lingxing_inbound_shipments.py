#!/usr/bin/env python3
"""同步领星「发货单」(shipment_sn/系统TO)及其关联FBA货件。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from datetime import date, datetime, timedelta
from typing import Any

import orjson
from psycopg.types.json import Jsonb

from check_connection import database_connection
from lingxing_sdk import LingxingClient
from sync_lingxing_catalog import (
    SHANGHAI, RateLimitedLingxingClient, SyncStats, _datetime, _finish_run,
    _integer, _save_progress, _source_context, _start_run, _text,
)

ENDPOINT = "/erp/sc/routing/storage/shipment/getInboundShipmentList"
RESOURCE_CODE = "inbound_shipment"
JOB_CODE = "lingxing_inbound_shipment"
PAGE_SIZE = 20
DEFAULT_MONTHS = 4
INBOUND_MINIMUM_INTERVAL = 2.0
INBOUND_RETRY_DELAYS = (30.0, 60.0, 120.0)
INBOUND_RETRY_JITTER = 30.0


def default_window(as_of: date | None = None, months: int = DEFAULT_MONTHS) -> tuple[date, date]:
    current = as_of or datetime.now(SHANGHAI).date()
    return current - timedelta(days=months * 31), current + timedelta(days=1)


def _records(response: Any) -> list[dict[str, Any]]:
    data = response.data or {}
    values = data if isinstance(data, list) else data.get("list", []) if isinstance(data, dict) else []
    return [item for item in values if isinstance(item, dict)]


def _hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(orjson.dumps(record, option=orjson.OPT_SORT_KEYS)).hexdigest()


def _source_id(record: dict[str, Any]) -> str:
    return _text(record.get("id")) or _text(record.get("shipment_sn")) or _hash(record)[:32]


def _shipment_time(record: dict[str, Any]) -> datetime | None:
    return _datetime(_text(record.get("shipment_time_second")), SHANGHAI) or _datetime(
        _text(record.get("shipment_time")), SHANGHAI
    )


def _raw(connection, context, record, run_id: int) -> tuple[int, bool]:
    source_id = _source_id(record)
    payload_hash = _hash(record)
    row = connection.execute(
        """INSERT INTO ods.source_api_raw
        (source_system_id, source_account_id, resource_code, source_record_id,
         source_created_at, source_updated_at, payload, payload_hash, sync_run_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING raw_id""",
        (context.source_system_id, context.source_account_id, RESOURCE_CODE,
         source_id, _datetime(record.get("gmt_create") or record.get("create_time"), SHANGHAI),
         _datetime(record.get("gmt_modified") or record.get("update_time"), SHANGHAI),
         Jsonb(record), payload_hash, run_id),
    ).fetchone()
    if row:
        return int(row[0]), True
    row = connection.execute(
        """SELECT raw_id FROM ods.source_api_raw
        WHERE source_account_id=%s AND resource_code=%s AND source_record_id=%s
          AND source_record_version='' AND payload_hash=%s""",
        (context.source_account_id, RESOURCE_CODE, source_id, payload_hash),
    ).fetchone()
    if not row:
        raise RuntimeError(f"raw id lookup failed: {source_id}")
    return int(row[0]), False


def _persist(connection, context, record, run_id: int) -> tuple[bool, int]:
    raw_id, inserted = _raw(connection, context, record, run_id)
    source_id = _source_id(record)
    vals = (
        context.source_account_id, source_id, _text(record.get("shipment_sn")),
        _text(record.get("status")), _datetime(record.get("create_time"), SHANGHAI),
        _datetime(record.get("update_time"), SHANGHAI), _shipment_time(record),
        _datetime(record.get("gmt_create"), SHANGHAI),
        _datetime(record.get("gmt_modified"), SHANGHAI), _text(record.get("remark")),
        _integer(record.get("wid")), _text(record.get("wname")), _text(record.get("create_user")),
        _text(record.get("principal_user")), _text(record.get("logistics_channel_name")),
        _integer(record.get("logistics_provider_id")), _text(record.get("logistics_provider_name")),
        Jsonb(record.get("relate_list") or []), Jsonb(record.get("not_relate_list") or []),
        raw_id, run_id, Jsonb(record),
    )
    row = connection.execute(
        """INSERT INTO stg.lingxing_inbound_shipment
        (source_account_id,source_record_id,shipment_sn,shipment_status,create_time,update_time,
         shipment_time,gmt_create,gmt_modified,remark,wid,warehouse_name,create_user,principal_user,
         logistics_channel_name,logistics_provider_id,logistics_provider_name,relate_list,
         not_relate_list,raw_id,sync_run_id,source_payload)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (source_account_id,source_record_id) DO UPDATE SET
         shipment_sn=EXCLUDED.shipment_sn,shipment_status=EXCLUDED.shipment_status,
         create_time=EXCLUDED.create_time,update_time=EXCLUDED.update_time,
         shipment_time=EXCLUDED.shipment_time,
         gmt_create=EXCLUDED.gmt_create,gmt_modified=EXCLUDED.gmt_modified,remark=EXCLUDED.remark,
         wid=EXCLUDED.wid,warehouse_name=EXCLUDED.warehouse_name,create_user=EXCLUDED.create_user,
         principal_user=EXCLUDED.principal_user,logistics_channel_name=EXCLUDED.logistics_channel_name,
         logistics_provider_id=EXCLUDED.logistics_provider_id,logistics_provider_name=EXCLUDED.logistics_provider_name,
         relate_list=EXCLUDED.relate_list,not_relate_list=EXCLUDED.not_relate_list,raw_id=EXCLUDED.raw_id,
         sync_run_id=EXCLUDED.sync_run_id,source_payload=EXCLUDED.source_payload,last_seen_at=now()
        RETURNING inbound_shipment_stg_id""", vals).fetchone()
    stg_id = int(row[0])
    for rel in record.get("relate_list") or []:
        fba = _text(rel.get("shipment_id"))
        if not fba:
            continue
        connection.execute(
            """INSERT INTO stg.lingxing_inbound_shipment_relation
            (inbound_shipment_stg_id,fba_number,sid,store_name,msku,sku,asin,quantity,source_payload)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (inbound_shipment_stg_id,fba_number) DO UPDATE SET
             sid=EXCLUDED.sid,store_name=EXCLUDED.store_name,msku=EXCLUDED.msku,
             sku=EXCLUDED.sku,asin=EXCLUDED.asin,quantity=EXCLUDED.quantity,source_payload=EXCLUDED.source_payload""",
            (stg_id, fba, _integer(rel.get("sid")), _text(rel.get("sname")),
             _text(rel.get("msku")), _text(rel.get("sku")), _text(rel.get("asin")),
             _integer(rel.get("quantity") or rel.get("qty")), Jsonb(rel)),
        )
    return inserted, len(record.get("relate_list") or [])


def _refresh_dwd(connection, context, run_id: int) -> dict[str, int]:
    connection.execute("""INSERT INTO dwd.fact_lingxing_inbound_shipment
    (source_account_id,source_record_id,shipment_sn,shipment_status,create_time,update_time,
     shipment_time,gmt_create,gmt_modified,remark,wid,warehouse_name,create_user,principal_user,
     logistics_channel_name,logistics_provider_id,logistics_provider_name,raw_id,sync_run_id,attributes)
    SELECT source_account_id,source_record_id,shipment_sn,shipment_status,create_time,update_time,
           shipment_time,gmt_create,gmt_modified,remark,wid,warehouse_name,create_user,principal_user,
           logistics_channel_name,logistics_provider_id,logistics_provider_name,raw_id,sync_run_id,
           jsonb_build_object('relate_count',jsonb_array_length(relate_list),'not_relate_count',jsonb_array_length(not_relate_list))
    FROM stg.lingxing_inbound_shipment WHERE source_account_id=%s AND sync_run_id=%s
    ON CONFLICT (source_account_id,source_record_id) DO UPDATE SET
      shipment_sn=EXCLUDED.shipment_sn,shipment_status=EXCLUDED.shipment_status,create_time=EXCLUDED.create_time,
      update_time=EXCLUDED.update_time,shipment_time=EXCLUDED.shipment_time,
      gmt_create=EXCLUDED.gmt_create,gmt_modified=EXCLUDED.gmt_modified,
      remark=EXCLUDED.remark,wid=EXCLUDED.wid,warehouse_name=EXCLUDED.warehouse_name,create_user=EXCLUDED.create_user,
      principal_user=EXCLUDED.principal_user,logistics_channel_name=EXCLUDED.logistics_channel_name,
      logistics_provider_id=EXCLUDED.logistics_provider_id,logistics_provider_name=EXCLUDED.logistics_provider_name,
      raw_id=EXCLUDED.raw_id,sync_run_id=EXCLUDED.sync_run_id,attributes=EXCLUDED.attributes,last_seen_at=now(),updated_at=now()""",
        (context.source_account_id, run_id))
    connection.execute("""INSERT INTO dwd.bridge_lingxing_inbound_shipment_fba
    (inbound_shipment_id,fba_number,fba_shipment_id,sid,store_name,msku,sku,asin,quantity,attributes)
    SELECT d.inbound_shipment_id,r.fba_number,f.fba_shipment_id,r.sid,r.store_name,r.msku,r.sku,r.asin,r.quantity,r.source_payload
    FROM stg.lingxing_inbound_shipment_relation r
    JOIN stg.lingxing_inbound_shipment s ON s.inbound_shipment_stg_id=r.inbound_shipment_stg_id
    JOIN dwd.fact_lingxing_inbound_shipment d ON d.source_account_id=s.source_account_id AND d.source_record_id=s.source_record_id
    LEFT JOIN dwd.fact_fba_shipment f ON f.shipment_number=r.fba_number
    WHERE s.source_account_id=%s AND s.sync_run_id=%s
    ON CONFLICT (inbound_shipment_id,fba_number) DO UPDATE SET
      fba_shipment_id=EXCLUDED.fba_shipment_id,sid=EXCLUDED.sid,store_name=EXCLUDED.store_name,msku=EXCLUDED.msku,sku=EXCLUDED.sku,
      asin=EXCLUDED.asin,quantity=EXCLUDED.quantity,attributes=EXCLUDED.attributes,last_seen_at=now()""",
        (context.source_account_id, run_id))
    return {"dwd_inbound": connection.execute("SELECT count(*) FROM dwd.fact_lingxing_inbound_shipment").fetchone()[0],
            "dwd_inbound_fba": connection.execute("SELECT count(*) FROM dwd.bridge_lingxing_inbound_shipment_fba").fetchone()[0]}


async def sync_inbound_shipments(start_date: date, end_date: date, *, max_pages: int | None = None) -> dict[str, int]:
    client = LingxingClient(default_timeout=120)
    api = RateLimitedLingxingClient(
        client,
        minimum_interval=INBOUND_MINIMUM_INTERVAL,
        retry_jitter=INBOUND_RETRY_JITTER,
    )
    stats = SyncStats()
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            run_id = _start_run(connection, context, JOB_CODE, f"created={start_date}:{end_date}")
            connection.execute("UPDATE meta.sync_run SET window_start=%s::date::timestamptz,window_end=%s::date::timestamptz WHERE sync_run_id=%s", (start_date,end_date,run_id)); connection.commit()
            try:
                offset = 0; page = 0
                while True:
                    page += 1
                    response = await api.request(
                        "POST",
                        ENDPOINT,
                        body={
                            "time_type": 2,
                            "start_date": start_date.isoformat(),
                            "end_date": end_date.isoformat(),
                            "offset": offset,
                            "length": PAGE_SIZE,
                            "is_delete": 0,
                        },
                        attempts=4,
                        retry_delays=INBOUND_RETRY_DELAYS,
                    )
                    records = _records(response); stats.request_count += 1
                    for record in records:
                        inserted, relations = _persist(connection, context, record, run_id)
                        stats.rows_read += 1; stats.rows_inserted += int(inserted); stats.rows_skipped += int(not inserted)
                    _save_progress(connection, run_id, stats); connection.commit()
                    offset += len(records)
                    print(f"inbound_shipments page={page} offset={offset} rows={len(records)} total={response.total}", flush=True)
                    if not records or len(records) < PAGE_SIZE or (max_pages and page >= max_pages): break
                dwd_counts = _refresh_dwd(connection, context, run_id); connection.commit()
            except BaseException as error:
                connection.rollback(); _finish_run(connection, run_id, "failed", stats, f"{type(error).__name__}: {error}"); raise
            _finish_run(connection, run_id, "success", stats)
            return {"rows_read":stats.rows_read,"new_raw":stats.rows_inserted,"duplicate_raw":stats.rows_skipped,"requests":stats.request_count,**dwd_counts}
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="同步领星发货单")
    start, end = default_window()
    parser.add_argument("--start-date", default=start.isoformat())
    parser.add_argument("--end-date", default=end.isoformat())
    parser.add_argument("--max-pages", type=int)
    args = parser.parse_args()
    result = asyncio.run(sync_inbound_shipments(date.fromisoformat(args.start_date), date.fromisoformat(args.end_date), max_pages=args.max_pages))
    for key, value in result.items(): print(f"{key}={value}")


if __name__ == "__main__":
    main()
