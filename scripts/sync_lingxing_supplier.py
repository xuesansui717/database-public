#!/usr/bin/env python3
"""同步领星【采购 > 供应商】列表到 ODS + DWDD 维度（2026-11-12）。

为什么要有这个脚本：`dwd.dim_lingxing_supplier` 有 101 行，但联系人/电话/地址/
结算方式全是空——因为 2026-09-10 的一次性脚本之后**再没有任何任务调过该接口**，
而且字段映射漏了 3 个、名字写错 1 个。本脚本按接口实际字段（39 个）重建映射，
并把银行账户类信息隔离到 `mdm.supplier_payment`（财务敏感，不授 ro_*）；
主数据落 `mdm.supplier`（内部 ID + source_supplier_id），并维护 `mdm.entity_xref` 映射。

接口：POST /erp/sc/data/local_inventory/supplier（令牌桶容量 1，offset/length 分页）
实测 2026-11-12：105 家供应商，一页（length=1000）取完。

与项目约定的关系：
* 原始响应照常落 `ods.source_api_raw`（resource_code='supplier'），可用于审计回放；
* 维度表只做 upsert，不做删除；领星侧删除的供应商以 `is_delete=1` 体现；
* 敏感字段只写 `mdm.supplier_payment`，且**不**出现在
  `supplier_ro.supplier_list`（机器人 FDW 视图）里；
* 常规由 `sync-purchase` 全量模式触发（07:00/14:30 两班），也可单独跑。

用法::

    python scripts/sync_lingxing_supplier.py              # 全量
    python scripts/sync_lingxing_supplier.py --max-pages 1  # 受控采样
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from decimal import Decimal, InvalidOperation
from typing import Any

import orjson
from psycopg.types.json import Jsonb

from check_connection import database_connection
from lingxing_sdk import LingxingClient
from sync_lingxing_catalog import (
    RateLimitedLingxingClient,
    SyncStats,
    _finish_run,
    _integer,
    _source_context,
    _start_run,
    _text,
)
from sync_lingxing_returns import _execute_bulk_values, _persist_raw_page


ENDPOINT = "/erp/sc/data/local_inventory/supplier"
RESOURCE_CODE = "supplier"
JOB_CODE = "lingxing_supplier"
PAGE_SIZE = 1000

# API 的"新采购合同模板"键名带模板语义词，用多候选兼容
CONTRACT_ID_KEYS = ("template_id", "contract_template_id")
CONTRACT_NAME_KEYS = ("template_name", "contract_template_name")


def _first(record: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in record and record[name] not in (None, ""):
            return record[name]
    return None


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _source_record_id(record: dict[str, Any]) -> str:
    supplier_id = _integer(_first(record, "supplier_id"))
    if supplier_id is None:
        raise ValueError(f"supplier_id 缺失: {str(record)[:200]}")
    return str(supplier_id)


def _payload_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(
        orjson.dumps(record, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _prepare(records: list[dict[str, Any]]) -> list[tuple[str, dict, None, None, str]]:
    """ODS 只需要 record 与哈希；供应商接口没有可靠更新时间，时间列留空。"""
    return [
        (_source_record_id(record), record, None, None, _payload_hash(record))
        for record in records
    ]


def _upsert_dimension(connection, context, records: list[dict[str, Any]], raw_ids: dict) -> int:
    rows = []
    payment_rows = []
    for record in records:
        supplier_id = _integer(_first(record, "supplier_id"))
        if supplier_id is None:
            continue
        raw_id = raw_ids.get((str(supplier_id), _payload_hash(record)))
        rows.append(
            (
                context.source_account_id,
                supplier_id,
                _text(_first(record, "supplier_code")),
                _text(_first(record, "supplier_name")) or "",
                _text(_first(record, "contact_person")),
                _text(_first(record, "contact_number")),
                _text(_first(record, "email")),
                _integer(_first(record, "status")),
                _text(_first(record, "status_text")),
                _integer(_first(record, "is_delete")) or 0,
                _text(_first(record, "level_text")),
                _text(_first(record, "settlement_method_text")),
                _text(_first(record, "period_config_text")),
                _integer(_first(record, "wid")),
                _text(_first(record, "w_name")),
                _integer(_first(record, "receipt_wid")),
                _text(_first(record, "receipt_wid_text")),
                _text(_first(record, "credit_code")),
                _text(_first(record, "address_full")),
                _text(_first(record, "remark")),
                _text(_first(record, "settlement_description")),
                _text(_first(record, "period_config_key")),
                _decimal(_first(record, "prepay_percent")),
                _text(_first(record, "payment_method_text")),
                _integer(_first(record, "purchaser_id")),
                _text(_first(record, "purchaser_id_text")),
                _integer(_first(record, "employees")),
                _text(_first(record, "employees_text")),
                _text(_first(record, "pc_name")),
                _integer(_first(record, *CONTRACT_ID_KEYS)),
                _text(_first(record, *CONTRACT_NAME_KEYS)),
                _text(_first(record, "qq")),
                _text(_first(record, "url")),
                _text(_first(record, "fax")),
                _text(_first(record, "customer_supplier_id")),
                raw_id,
            )
        )
        groups = _first(record, "payment_account_group") or []
        payment_rows.append(
            (
                supplier_id,
                _text(_first(record, "account_name")),
                _text(_first(record, "open_bank")),
                _text(_first(record, "bank_card_number")),
                Jsonb(groups if isinstance(groups, list) else []),
                raw_id,
            )
        )

    _execute_bulk_values(
        connection,
        """
        INSERT INTO mdm.supplier (
            source_account_id, source_supplier_id, supplier_code, supplier_name,
            link_man, tel_phone, email, status, status_text, is_delete,
            level_text, settlement_type_text, period_config_text,
            wid, w_name, receipt_wid, receipt_wid_text, credit_code,
            address_all, remark, settlement_description, period_config_key,
            prepay_percent, payment_method_text, purchaser_id, purchaser_id_text,
            employees, employees_text, pc_name, contract_template_id, contract_template_name,
            qq, url, fax, customer_supplier_id, raw_id
        )
        """,
        rows,
        """
        ON CONFLICT (source_account_id, source_supplier_id) DO UPDATE SET
            supplier_code=EXCLUDED.supplier_code,
            supplier_name=EXCLUDED.supplier_name,
            source_supplier_id=EXCLUDED.source_supplier_id,
            link_man=EXCLUDED.link_man,
            tel_phone=EXCLUDED.tel_phone,
            email=EXCLUDED.email,
            status=EXCLUDED.status,
            status_text=EXCLUDED.status_text,
            is_delete=EXCLUDED.is_delete,
            level_text=EXCLUDED.level_text,
            settlement_type_text=EXCLUDED.settlement_type_text,
            period_config_text=EXCLUDED.period_config_text,
            wid=EXCLUDED.wid,
            w_name=EXCLUDED.w_name,
            receipt_wid=EXCLUDED.receipt_wid,
            receipt_wid_text=EXCLUDED.receipt_wid_text,
            credit_code=EXCLUDED.credit_code,
            address_all=EXCLUDED.address_all,
            remark=EXCLUDED.remark,
            settlement_description=EXCLUDED.settlement_description,
            period_config_key=EXCLUDED.period_config_key,
            prepay_percent=EXCLUDED.prepay_percent,
            payment_method_text=EXCLUDED.payment_method_text,
            purchaser_id=EXCLUDED.purchaser_id,
            purchaser_id_text=EXCLUDED.purchaser_id_text,
            employees=EXCLUDED.employees,
            employees_text=EXCLUDED.employees_text,
            pc_name=EXCLUDED.pc_name,
            contract_template_id=EXCLUDED.contract_template_id,
            contract_template_name=EXCLUDED.contract_template_name,
            qq=EXCLUDED.qq,
            url=EXCLUDED.url,
            fax=EXCLUDED.fax,
            customer_supplier_id=EXCLUDED.customer_supplier_id,
            raw_id=EXCLUDED.raw_id,
            last_seen_at=now()
        """,
    )

    # 解析内部 ID（领星 supplier_id → mdm.supplier.supplier_id）
    id_map = {
        int(row[0]): int(row[1])
        for row in connection.execute(
            "SELECT source_supplier_id, supplier_id FROM mdm.supplier"
            " WHERE source_account_id = %s",
            (context.source_account_id,),
        ).fetchall()
    }

    # 财务敏感：单独表，只授 rw_sync；主键是内部 ID
    _execute_bulk_values(
        connection,
        """
        INSERT INTO mdm.supplier_payment (
            supplier_id, account_name, open_bank,
            bank_card_number, payment_account_group, raw_id
        )
        """,
        [(id_map[row[0]], *row[1:]) for row in payment_rows if row[0] in id_map],
        """
        ON CONFLICT (supplier_id) DO UPDATE SET
            account_name=EXCLUDED.account_name,
            open_bank=EXCLUDED.open_bank,
            bank_card_number=EXCLUDED.bank_card_number,
            payment_account_group=EXCLUDED.payment_account_group,
            raw_id=EXCLUDED.raw_id,
            last_seen_at=now()
        """,
    )
    # 来源映射：领星 supplier_id → 内部 supplier_id（已有则跳过，避免重复行）
    xref_rows = [
        (
            "supplier",
            internal_id,
            1,
            context.source_account_id,
            "supplier",
            str(source_id),
            None,
            True,
        )
        for source_id, internal_id in id_map.items()
    ]
    _execute_bulk_values(
        connection,
        """
        INSERT INTO mdm.entity_xref (
            entity_type, entity_id, source_system_id, source_account_id,
            source_entity_type, source_record_id, source_business_code, is_current
        )
        """,
        xref_rows,
        """
        ON CONFLICT DO NOTHING
        """,
    )
    return len(rows)


async def sync_suppliers(*, max_pages: int | None = None) -> dict[str, int]:
    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=1.05)
    stats = SyncStats()
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            run_id = _start_run(connection, context, JOB_CODE, "full=1")
            connection.execute(
                """
                UPDATE meta.sync_run
                SET details = details || jsonb_build_object('mode', 'full_snapshot')
                WHERE sync_run_id = %s
                """,
                (run_id,),
            )
            connection.commit()
            try:
                offset = 0
                page = 0
                source_total: int | None = None
                dimension_rows = 0
                seen: set[int] = set()
                while True:
                    response = await api.request(
                        "POST", ENDPOINT, body={"offset": offset, "length": PAGE_SIZE}
                    )
                    stats.request_count += 1
                    page += 1
                    data = response.data
                    if isinstance(data, dict):  # 兼容 {list: [...]} 形状
                        data = data.get("list")
                    records = [r for r in (data or []) if isinstance(r, dict)]
                    source_total = response.total or source_total

                    raw_ids, _ = _persist_raw_page(
                        connection, context, RESOURCE_CODE, _prepare(records), run_id
                    )
                    dimension_rows += _upsert_dimension(connection, context, records, raw_ids)
                    for record in records:
                        supplier_id = _integer(_first(record, "supplier_id"))
                        if supplier_id is not None:
                            seen.add(supplier_id)

                    stats.rows_read += len(records)
                    connection.execute(
                        """
                        UPDATE meta.sync_run
                        SET rows_read = %s, request_count = %s
                        WHERE sync_run_id = %s
                        """,
                        (stats.rows_read, stats.request_count, run_id),
                    )
                    connection.commit()
                    print(
                        f"supplier page={page} offset={offset} rows={len(records)} "
                        f"total={source_total}",
                        flush=True,
                    )
                    offset += len(records)
                    # total 在两个方向都不可靠，以"翻到短页自然耗尽"为准
                    if not records or len(records) < PAGE_SIZE:
                        break
                    if max_pages is not None and page >= max_pages:
                        break

                if stats.rows_read == 0:
                    raise RuntimeError("供应商接口返回 0 行")

                missing = connection.execute(
                    """
                    SELECT count(*) FROM dwd.fact_purchase_order po
                     WHERE po.supplier_id IS NOT NULL
                       AND NOT EXISTS (
                         SELECT 1 FROM mdm.supplier s
                          WHERE s.source_supplier_id = po.supplier_id)
                    """
                ).fetchone()[0]
                filled = connection.execute(
                    """
                    SELECT count(*) FILTER (WHERE link_man IS NOT NULL),
                           count(*) FILTER (WHERE tel_phone IS NOT NULL),
                           count(*) FILTER (WHERE settlement_type_text IS NOT NULL),
                           count(*) FILTER (WHERE is_delete = 0)
                      FROM mdm.supplier
                    """
                ).fetchone()
                connection.execute(
                    """
                    UPDATE meta.sync_run
                    SET details = details || jsonb_build_object(
                        'source_total', %s, 'suppliers', %s,
                        'dimension_rows', %s, 'with_contact', %s,
                        'with_phone', %s, 'with_settlement', %s,
                        'active', %s, 'po_unlinked', %s
                    )
                    WHERE sync_run_id = %s
                    """,
                    (
                        source_total or 0, len(seen), dimension_rows,
                        int(filled[0]), int(filled[1]), int(filled[2]),
                        int(filled[3]), int(missing), run_id,
                    ),
                )
                connection.commit()
            except BaseException as error:
                connection.rollback()
                _finish_run(
                    connection, run_id, "failed", stats,
                    f"{type(error).__name__}: {error}",
                )
                raise
            _finish_run(connection, run_id, "success", stats)
            return {
                "rows_read": stats.rows_read,
                "requests": stats.request_count,
                "source_total": source_total or 0,
                "suppliers": len(seen),
                "with_contact": int(filled[0]),
                "with_phone": int(filled[1]),
                "with_settlement": int(filled[2]),
                "po_unlinked": int(missing),
            }
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="同步领星供应商列表到 DWD 维度")
    parser.add_argument("--max-pages", type=int)
    args = parser.parse_args()
    result = asyncio.run(sync_suppliers(max_pages=args.max_pages))
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
