"""采购履约看板的取数层：SQL 全部来自 ads / ads_cn 视图。

每个数据集单独执行、单独容错：某个视图尚未发布（例如群台账迁移还没跑）时，
只有依赖它的卡片显示「待接」，其它卡片照常出数。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from .purchase_filters import Filters
from .warehouse import WarehouseUnavailable, cache_key, cached, discard, query


LOG = logging.getLogger("bi_bridge.purchase_data")

SHANGHAI = ZoneInfo("Asia/Shanghai")

# 群名称优先取群台账（业务真正在用的群名），其次采购单上的供应商名，
# 最后退回送货单上的供应商编码。
_GROUP_EXPR_SHIPMENT = """
        COALESCE(
            NULLIF(btrim(g.group_name), ''),
            NULLIF(btrim(s.purchase_order_supplier_name), ''),
            NULLIF(btrim(s.supplier_id), ''),
            '未登记供应商群'
        )"""

_GROUP_EXPR_CHAIN = """
        COALESCE(
            NULLIF(btrim(g.group_name), ''),
            NULLIF(btrim(c.supplier_name), ''),
            '未登记供应商群'
        )"""

_GROUP_EXPR_EXCEPTION = """
        COALESCE(
            NULLIF(btrim(g.group_name), ''),
            NULLIF(btrim(e.supplier_id), ''),
            '未登记供应商群'
        )"""

_GROUP_EXPR_DIAGNOSTIC = """
        COALESCE(
            NULLIF(btrim(g.group_name), ''),
            NULLIF(btrim(d.supplier_name), ''),
            '未登记供应商群'
        )"""

SQL_SHIPMENTS_WINDOW = f"""
SELECT
    s.supplier_shipment_id,
    s.purchase_order_sn,
    s.status,
    s.ship_date,
    s.shipped_qty,
    s.item_count,
    s.source_created_at,
    s.last_synced_at,
{_GROUP_EXPR_SHIPMENT} AS group_name
FROM ads.supplier_shipment_overview AS s
LEFT JOIN ads.group_ledger_po_latest AS g
  ON g.purchase_order_sn = s.purchase_order_sn
WHERE s.source_created_at >= %(start)s
  AND s.source_created_at < %(end)s
ORDER BY s.source_created_at
"""

# 待补/拒收不受时间窗限制：滞留越久越要看见。
SQL_SHIPMENTS_OPEN = f"""
WITH accepted_po AS (
    SELECT DISTINCT purchase_order_sn
    FROM ads.supplier_shipment_overview
    WHERE status = 'accepted'
      AND NULLIF(btrim(purchase_order_sn), '') IS NOT NULL
)
SELECT
    s.supplier_shipment_id,
    s.purchase_order_sn,
    s.status,
    s.ship_date,
    s.shipped_qty,
    s.item_count,
    s.source_created_at,
    s.last_synced_at,
    (s.status = 'rejected' AND a.purchase_order_sn IS NULL) AS rejected_no_followup
{", " + _GROUP_EXPR_SHIPMENT} AS group_name
FROM ads.supplier_shipment_overview AS s
LEFT JOIN accepted_po AS a
  ON a.purchase_order_sn = s.purchase_order_sn
LEFT JOIN ads.group_ledger_po_latest AS g
  ON g.purchase_order_sn = s.purchase_order_sn
WHERE s.status IN ('needs_input', 'rejected')
ORDER BY s.source_created_at
"""

SQL_LEDGER_ACTIVE = """
SELECT
    purchase_order_sn,
    COALESCE(NULLIF(btrim(group_name), ''), '未登记供应商群') AS group_name,
    owner_name,
    production_status,
    plan_ship_date,
    supplier_note,
    captured_at
FROM ads.group_ledger_po_latest
WHERE is_active
"""

SQL_UNLINKED = f"""
SELECT
    {_GROUP_EXPR_EXCEPTION} AS group_name,
    e.purchase_order_sn,
    count(*) AS line_count,
    count(*) FILTER (
        WHERE e.link_status = 'unlinked_missing_sku'
    ) AS missing_sku_count,
    min(e.source_created_at) AS first_seen_at,
    array_remove(array_agg(DISTINCT e.link_status), NULL) AS link_statuses
FROM ads.supplier_shipment_exceptions AS e
LEFT JOIN ads.group_ledger_po_latest AS g
  ON g.purchase_order_sn = e.purchase_order_sn
GROUP BY 1, 2
ORDER BY 3 DESC
"""

# 「货到没发单」：入库已有数量，但整单没有任何已审核送货单。
SQL_MISSING_SHIPMENT = f"""
SELECT
    {_GROUP_EXPR_CHAIN} AS group_name,
    c.purchase_order_sn,
    count(*) AS item_count,
    sum(COALESCE(c.inbound_qty, 0)) AS inbound_qty,
    max(c.last_inbound_time) AS last_inbound_at
FROM ads.purchase_chain_with_shipments AS c
LEFT JOIN ads.group_ledger_po_latest AS g
  ON g.purchase_order_sn = c.purchase_order_sn
WHERE COALESCE(c.inbound_qty, 0) > 0
  AND COALESCE(c.shipped_qty, 0) = 0
GROUP BY 1, 2
ORDER BY 5 DESC NULLS LAST
"""

# 「重复记录 / 超发」：同一采购单的已审核送货量超过采购量。
SQL_OVER_SHIPMENT = f"""
SELECT
    {_GROUP_EXPR_DIAGNOSTIC} AS group_name,
    d.purchase_order_sn,
    d.po_overage_item_count,
    d.po_overage_qty,
    d.purchase_owner_name,
    d.data_updated_at
FROM ads.purchase_chain_diagnostics AS d
LEFT JOIN ads.group_ledger_po_latest AS g
  ON g.purchase_order_sn = d.purchase_order_sn
WHERE COALESCE(d.po_overage_item_count, 0) > 0
ORDER BY d.po_overage_qty DESC NULLS LAST
"""

SQL_LOGISTICS_OVERDUE = """
SELECT
    count(*) AS overdue_count
FROM ads.logistics_shipment_overview
WHERE expected_arrival_at IS NOT NULL
  AND delivered_at IS NULL
  AND expected_arrival_at < now()
"""

SQL_LISTING_ACTIVE = """
SELECT count(*) AS listing_count
FROM ads.product_listing_overview
WHERE listing_status = 'active'
"""

SQL_SYNC_HEALTH = """
WITH latest AS (
    SELECT DISTINCT ON (job_code)
        job_code, status, started_at, finished_at
    FROM ads.sync_run_health
    ORDER BY job_code, started_at DESC
)
SELECT
    count(*) AS job_count,
    count(*) FILTER (WHERE status = 'success') AS success_count,
    count(*) FILTER (WHERE status IN ('failed', 'error')) AS failed_count,
    max(finished_at) AS last_finished_at
FROM latest
WHERE started_at >= %(start)s
"""

DATASETS: dict[str, str] = {
    "shipments_window": SQL_SHIPMENTS_WINDOW,
    "shipments_open": SQL_SHIPMENTS_OPEN,
    "ledger_active": SQL_LEDGER_ACTIVE,
    "unlinked": SQL_UNLINKED,
    "missing_shipment": SQL_MISSING_SHIPMENT,
    "over_shipment": SQL_OVER_SHIPMENT,
    "logistics_overdue": SQL_LOGISTICS_OVERDUE,
    "listing_active": SQL_LISTING_ACTIVE,
    "sync_health": SQL_SYNC_HEALTH,
}

DATASET_LABELS = {
    "shipments_window": "送货单",
    "shipments_open": "待补/拒收送货单",
    "ledger_active": "群台账在产单",
    "unlinked": "未关联采购明细",
    "missing_shipment": "货到没发单",
    "over_shipment": "超发/重复收货",
    "logistics_overdue": "逾期未签收货件",
    "listing_active": "在售 Listing",
    "sync_health": "同步任务状态",
}


def window_bounds(today: date, days: int) -> tuple[datetime, datetime]:
    start_day = today - timedelta(days=days - 1)
    start = datetime.combine(start_day, time.min, tzinfo=SHANGHAI)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=SHANGHAI)
    return start, end


def today_shanghai() -> date:
    return datetime.now(SHANGHAI).date()


def _params_for(name: str, filters: Filters, today: date) -> dict[str, Any]:
    if name in {"shipments_window"}:
        start, end = window_bounds(today, filters.days)
        return {"start": start, "end": end}
    if name == "sync_health":
        start, _ = window_bounds(today, 1)
        return {"start": start}
    return {}


def load_purchase(
    filters: Filters,
    *,
    today: date | None = None,
    refresh: bool = False,
    sample: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """取齐看板所需全部数据集。

    返回 ``(data, errors)``：``errors`` 是「某数据集暂不可用」的可读原因列表，
    页面据此显示降级提示，不影响其它卡片。
    """
    current_day = today or today_shanghai()
    if sample:
        from .dev_sample import sample_purchase_data

        return sample_purchase_data(filters, current_day)

    key = cache_key(
        f"purchase:{current_day.isoformat()}", filters.cache_params()
    )

    def loader() -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
        data: dict[str, list[dict[str, Any]]] = {}
        errors: list[str] = []
        for name, sql in DATASETS.items():
            try:
                data[name] = query(sql, _params_for(name, filters, current_day))
            except WarehouseUnavailable as error:
                # 失败的数据集不放进 data：指标层据此区分「没有数据」与「取不到数据」。
                errors.append(f"{DATASET_LABELS.get(name, name)}暂不可用：{error}")
                LOG.warning("数据集 %s 取数失败: %s", name, error)
        return data, errors

    if refresh:
        result = loader()
    else:
        result = cached(key, loader)
    data, errors = result
    # 有失败的数据集不进缓存，下一次刷新会自动重试。
    if errors:
        discard(key)
    return data, list(errors)


def group_options(data: Mapping[str, list[dict[str, Any]]]) -> list[str]:
    names: set[str] = set()
    for rows in data.values():
        for row in rows:
            name = str(row.get("group_name") or "").strip()
            if name and name != "未登记供应商群":
                names.add(name)
    return sorted(names)
