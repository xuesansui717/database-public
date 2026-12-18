from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable

from check_connection import database_connection


@dataclass(frozen=True)
class QualitySummary:
    job_code: str
    sync_run_id: int
    passed: int
    warned: int
    failed: int
    messages: tuple[str, ...]


MetricQuery = Callable[[Any, int], Decimal]


def _scalar(connection: Any, sql: str, params: tuple[Any, ...] = ()) -> Decimal:
    value = connection.execute(sql, params).fetchone()[0]
    return Decimal(str(value or 0))


def _sync_run_completed(connection: Any, sync_run_id: int) -> Decimal:
    return _scalar(
        connection,
        "SELECT COUNT(*) FROM meta.sync_run WHERE sync_run_id=%s AND status='success'",
        (sync_run_id,),
    )


def _catalog_listing_volume(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM stg.lingxing_listing")


def _catalog_listing_sku_mapping_rate(
    connection: Any, _sync_run_id: int
) -> Decimal:
    return _scalar(
        connection,
        """
        SELECT ROUND(
            100.0 * COUNT(*) FILTER (WHERE product_sku_id IS NOT NULL)
            / NULLIF(COUNT(*), 0),
            4
        )
        FROM mdm.channel_listing
        """,
    )


def _fba_shipment_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_fba_shipment")


def _inbound_shipment_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(
        connection,
        "SELECT COUNT(*) FROM dwd.fact_lingxing_inbound_shipment",
    )


def _purchase_order_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_purchase_order")


def _purchase_receipt_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_purchase_receipt")


def _inbound_order_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_inbound_order")


def _purchase_qc_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_purchase_qc")


def _purchase_return_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_purchase_return_order")


def _order_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_sales_order_item")


def _return_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_return_event")


def _logistics_fact_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_logistics_shipment")


def _voc_today_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(
        connection,
        """
        SELECT COUNT(*)
        FROM dwd.fact_customer_experience_snapshot
        WHERE snapshot_date = (now() AT TIME ZONE 'Asia/Shanghai')::date
        """,
    )


def _review_listing_mapping_rate(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(
        connection,
        """
        SELECT ROUND(
            100.0 * COUNT(*) FILTER (
                WHERE EXISTS (
                    SELECT 1
                    FROM dwd.bridge_product_review_listing AS bridge
                    WHERE bridge.product_review_id = review.product_review_id
                )
            )
            / NULLIF(COUNT(*), 0),
            4
        )
        FROM dwd.fact_product_review AS review
        """,
    )


def _local_inventory_current_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_local_inventory_current")


def _fba_inventory_current_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM dwd.fact_fba_inventory_current")


def _inventory_daily_count(connection: Any, sync_run_id: int) -> Decimal:
    return _scalar(
        connection,
        "SELECT COUNT(*) FROM dws.sku_inventory_daily WHERE sync_run_id=%s",
        (sync_run_id,),
    )


def _ad_campaign_daily_count(connection: Any, sync_run_id: int) -> Decimal:
    return _scalar(
        connection,
        "SELECT COUNT(*) FROM dwd.fact_ad_campaign_daily WHERE sync_run_id=%s",
        (sync_run_id,),
    )


def _profit_fact_count(connection: Any, sync_run_id: int) -> Decimal:
    return _scalar(
        connection,
        "SELECT COUNT(*) FROM dwd.fact_profit_msku_daily WHERE sync_run_id=%s",
        (sync_run_id,),
    )


def _profit_currency_cny_rate(connection: Any, sync_run_id: int) -> Decimal:
    return _scalar(
        connection,
        """
        SELECT ROUND(
            100.0 * COUNT(*) FILTER (WHERE currency_code = 'CNY')
            / NULLIF(COUNT(*), 0),
            4
        )
        FROM dwd.fact_profit_msku_daily
        WHERE sync_run_id = %s
        """,
        (sync_run_id,),
    )


def _profit_gross_profit_not_null_rate(connection: Any, sync_run_id: int) -> Decimal:
    return _scalar(
        connection,
        """
        SELECT COALESCE(
            ROUND(
                100.0 * COUNT(*) FILTER (WHERE gross_profit IS NOT NULL)
                / NULLIF(COUNT(*), 0),
                4
            ),
            0
        )
        FROM dwd.fact_profit_msku_daily
        WHERE sync_run_id = %s
        """,
        (sync_run_id,),
    )


def _ad_product_listing_mapping_rate(
    connection: Any, sync_run_id: int
) -> Decimal:
    return _scalar(
        connection,
        """
        SELECT ROUND(
            100.0 * COUNT(*) FILTER (WHERE channel_listing_id IS NOT NULL)
            / NULLIF(COUNT(*), 0),
            4
        )
        FROM dwd.fact_ad_product_daily
        WHERE sync_run_id=%s AND msku<>''
        """,
        (sync_run_id,),
    )


def _supplier_dimension_count(connection: Any, _sync_run_id: int) -> Decimal:
    return _scalar(connection, "SELECT COUNT(*) FROM mdm.supplier")


def _supplier_contact_fill_rate(connection: Any, _sync_run_id: int) -> Decimal:
    """联系人或电话任一有值的比例（%）——用于发现"同步成功但属性全空"的静默问题。"""
    return _scalar(
        connection,
        """
        SELECT ROUND(
            100.0 * COUNT(*) FILTER (
                WHERE COALESCE(link_man, '') <> '' OR COALESCE(tel_phone, '') <> ''
            ) / NULLIF(COUNT(*), 0),
            4
        )
        FROM mdm.supplier
        WHERE is_delete = 0
        """,
    )


def _supplier_po_unlinked_count(connection: Any, _sync_run_id: int) -> Decimal:
    """采购单里挂不上供应商维度的行数（应为 0）。"""
    return _scalar(
        connection,
        """
        SELECT COUNT(*)
        FROM dwd.fact_purchase_order po
        WHERE po.supplier_id IS NOT NULL
          AND NOT EXISTS (
            SELECT 1 FROM mdm.supplier s
             WHERE s.source_supplier_id = po.supplier_id)
        """,
    )


METRIC_QUERIES: dict[str, MetricQuery] = {
    "sync_run_completed": _sync_run_completed,
    "catalog_listing_volume": _catalog_listing_volume,
    "catalog_listing_sku_mapping_rate": _catalog_listing_sku_mapping_rate,
    "fba_shipment_fact_count": _fba_shipment_fact_count,
    "inbound_shipment_fact_count": _inbound_shipment_fact_count,
    "purchase_order_fact_count": _purchase_order_fact_count,
    "purchase_receipt_fact_count": _purchase_receipt_fact_count,
    "inbound_order_fact_count": _inbound_order_fact_count,
    "purchase_qc_fact_count": _purchase_qc_fact_count,
    "purchase_return_fact_count": _purchase_return_fact_count,
    "order_fact_count": _order_fact_count,
    "return_fact_count": _return_fact_count,
    "logistics_fact_count": _logistics_fact_count,
    "voc_today_count": _voc_today_count,
    "review_listing_mapping_rate": _review_listing_mapping_rate,
    "local_inventory_current_count": _local_inventory_current_count,
    "fba_inventory_current_count": _fba_inventory_current_count,
    "inventory_daily_count": _inventory_daily_count,
    "ad_campaign_daily_count": _ad_campaign_daily_count,
    "ad_product_listing_mapping_rate": _ad_product_listing_mapping_rate,
    "profit_fact_count": _profit_fact_count,
    "profit_currency_cny_rate": _profit_currency_cny_rate,
    "profit_gross_profit_not_null_rate": _profit_gross_profit_not_null_rate,
    "supplier_dimension_count": _supplier_dimension_count,
    "supplier_contact_fill_rate": _supplier_contact_fill_rate,
    "supplier_po_unlinked_count": _supplier_po_unlinked_count,
}


def _passes(operator: str, value: Decimal, threshold: Decimal) -> bool:
    if operator == "eq":
        return value == threshold
    if operator == "gte":
        return value >= threshold
    if operator == "lte":
        return value <= threshold
    raise ValueError(f"Unsupported quality comparison operator: {operator}")


def run_quality_checks(job_code: str) -> QualitySummary:
    """执行全局规则和当前任务规则，并持久化每一条检查结果。"""
    with database_connection(profile="sync") as connection:
        run = connection.execute(
            """
            SELECT sync_run_id
            FROM meta.sync_run
            WHERE job_code = %s AND status = 'success'
            ORDER BY sync_run_id DESC
            LIMIT 1
            """,
            (job_code,),
        ).fetchone()
        if run is None:
            raise RuntimeError(f"质量检查找不到成功同步记录: {job_code}")
        sync_run_id = int(run[0])

        rules = connection.execute(
            """
            SELECT
                data_quality_rule_id, rule_code, rule_name, checked_table,
                query_key, comparison_operator, threshold_value,
                failure_severity
            FROM meta.data_quality_rule
            WHERE enabled
              AND scope_job_code IN ('*', %s)
            ORDER BY data_quality_rule_id
            """,
            (job_code,),
        ).fetchall()

        passed = warned = failed = 0
        messages: list[str] = []
        for (
            rule_id,
            rule_code,
            rule_name,
            checked_table,
            query_key,
            operator,
            threshold_value,
            failure_severity,
        ) in rules:
            query = METRIC_QUERIES.get(query_key)
            if query is None:
                raise RuntimeError(f"质量规则缺少受控查询实现: {query_key}")
            metric_value = query(connection, sync_run_id)
            threshold = Decimal(str(threshold_value))
            ok = _passes(operator, metric_value, threshold)
            status = "pass" if ok else failure_severity
            if status == "pass":
                passed += 1
            elif status == "warn":
                warned += 1
            else:
                failed += 1
            message = (
                f"{rule_name}: value={metric_value}, "
                f"expected {operator} {threshold}"
            )
            if not ok:
                messages.append(message)
            connection.execute(
                """
                INSERT INTO meta.data_quality_result (
                    data_quality_rule_id, check_code, checked_table, status,
                    affected_rows, message, details, job_code, sync_run_id,
                    metric_value, threshold_value
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s,
                    jsonb_build_object('operator', %s::text),
                    %s, %s, %s, %s
                )
                """,
                (
                    rule_id,
                    rule_code,
                    checked_table,
                    status,
                    int(metric_value) if metric_value == metric_value.to_integral() else None,
                    message,
                    operator,
                    job_code,
                    sync_run_id,
                    metric_value,
                    threshold,
                ),
            )
        connection.commit()

    return QualitySummary(
        job_code=job_code,
        sync_run_id=sync_run_id,
        passed=passed,
        warned=warned,
        failed=failed,
        messages=tuple(messages),
    )


def assert_quality(summary: QualitySummary) -> None:
    if summary.failed:
        raise RuntimeError(
            f"数据质量检查失败 job={summary.job_code}: "
            + "; ".join(summary.messages)
        )
