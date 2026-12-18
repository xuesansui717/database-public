#!/usr/bin/env python3
"""公司数据平台统一命令入口。

保留原脚本供兼容使用；生产调度统一调用本入口。
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator

from check_connection import database_connection
from data_quality import assert_quality, run_quality_checks
from notify_ops import send_ops_notification
from readiness import (
    CATALOG_READY,
    FBA_READY,
    ORDER_READY,
    RETURN_READY,
    VOC_READY,
    require_upstream_success,
)
from sync_lingxing_catalog import RESOURCE_ORDER, _parse_resources, _run
from sync_lingxing_fba_shipments import (
    default_daily_windows as default_fba_daily_windows,
)
from sync_lingxing_fba_shipments import (
    default_initial_window as default_fba_initial_window,
)
from sync_lingxing_fba_shipments import sync_fba_shipments
from sync_lingxing_inbound_shipments import (
    default_window as default_inbound_shipment_window,
    sync_inbound_shipments,
)
from sync_lingxing_supplier import sync_suppliers
from sync_lingxing_purchase import (
    default_daily_windows as default_purchase_daily_windows,
)
from sync_lingxing_purchase import (
    default_initial_window as default_purchase_initial_window,
)
from sync_lingxing_purchase import (
    QC_DAILY_LOOKBACK_DAYS,
    RETURN_DAILY_LOOKBACK_DAYS,
    sync_inbound_orders,
    sync_purchase_orders,
    sync_purchase_plans,
    sync_purchase_qc,
    sync_purchase_receipts,
    sync_purchase_return,
)
from sync_company_bots_finish_reminders import sync_finish_reminders
from sync_company_bots_group_ledger import sync_group_ledger
from sync_company_bots_shipments import sync_supplier_shipments
from reconcile_supplier_shipments import main as reconcile_supplier_shipments_main
from sync_lingxing_sales import default_window as default_sales_window
from sync_lingxing_sales import sync_sales
from sync_lingxing_profit import default_window as default_profit_window
from sync_lingxing_profit import sync_profit
from sync_lingxing_advertising import (
    default_window as default_advertising_window,
)
from sync_lingxing_advertising import sync_advertising
from sync_lingxing_people import sync_people
from sync_lingxing_returns import (
    ORDER_RESOURCE,
    RETURN_RESOURCE,
    _parse_resources as _parse_return_resources,
    sync_returns_foundation,
)
from sync_lingxing_voice_of_buyer import sync_voice_of_buyer
from sync_lingxing_inventory import sync_inventory
from sync_lingxing_sales_traffic_parent import (
    DEFAULT_DAYS as SALES_TRAFFIC_PARENT_DEFAULT_DAYS,
    sync_sales_traffic_parent,
)
from sync_lingxing_product_reviews import (
    default_initial_window as default_review_initial_window,
)
from sync_lingxing_product_reviews import (
    default_update_window as default_review_update_window,
)
from sync_lingxing_product_reviews import (
    default_reconcile_window as default_review_reconcile_window,
)
from sync_lingxing_product_reviews import sync_product_reviews
from publish_business_data import publish_business_data, refresh_business_status
from sync_freshness_guard import check_request_budget, run_freshness_guard
from sync_feishu_business_inventory_by_department import (
    TARGETS_ENV as FEISHU_BUSINESS_TARGETS_ENV,
)
from sync_feishu_business_inventory_by_department import (
    sync_feishu_business_inventory,
)
from sync_feishu_parent_asin_operations_daily import (
    sync_feishu_parent_asin_operations_daily,
)
from sync_feishu_parent_asin_operations_weekly import (
    sync_feishu_parent_asin_operations_weekly,
)
from sync_feishu_advertising_parent_asin_report import (
    sync_feishu_advertising_parent_asin_report,
)
from sync_feishu_fba_shipments import (
    DEFAULT_TARGETS_PATH as FEISHU_FBA_DEFAULT_TARGETS,
    ENV_TARGETS_FILE as FEISHU_FBA_TARGETS_ENV,
    sync_feishu_fba_shipments,
)
# lingxing_ads_web 是浏览器登录态探测模块，只在 ABA 两个命令里用到。
# 2026-10-31 的发布事故正是这个文件缺失导致顶层 import 失败，进而让整条
# 流水线的 20~21 个步骤全部 ImportError。改为在命令分支内惰性 import，
# 使单模块缺失只影响 ABA 命令，不再连带打挂其他同步。
# ABA 同步模块同样只在两个 ABA 命令里使用，一并惰性加载，保证
# "ABA 依赖缺失"只停掉 ABA 步骤，不牵连其他 19 个步骤。
from sync_checkpoints import (
    PendingCheckpoint,
    advance_pending_checkpoints,
)
from take_daily_snapshot import take_snapshot


ROOT = Path(__file__).resolve().parents[1]
SQL_DIR = ROOT / "sql"


BUSINESS_INVENTORY_MAPPING_SQL = """
WITH local AS (
    SELECT
        ps.business_sku,
        sum(COALESCE(f.product_qc_num, 0))::bigint AS uninspected,
        sum(COALESCE(f.product_bad_num, 0))::bigint AS bad_qty,
        sum(COALESCE(f.product_valid_num, 0))::bigint AS domestic,
        sum(COALESCE(f.good_lock_num, 0))::bigint AS available_locked,
        sum(COALESCE(f.quantity_receive, 0) + COALESCE(f.product_onway, 0))::bigint AS onway,
        sum(COALESCE(age.age015, 0))::bigint AS age015,
        sum(COALESCE(age.age1630, 0))::bigint AS age1630,
        sum(COALESCE(age.age3190, 0))::bigint AS age3190,
        sum(COALESCE(age.age91, 0))::bigint AS age91
    FROM dwd.fact_local_inventory_current AS f
    JOIN mdm.warehouse AS w
      ON w.warehouse_id = f.warehouse_id
     AND w.source_warehouse_id = 7386
    JOIN mdm.product_sku AS ps ON ps.product_sku_id = f.product_sku_id
    LEFT JOIN LATERAL (
        SELECT
            sum(CASE WHEN item->>'name' = '0-15天库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age015,
            sum(CASE WHEN item->>'name' = '16-30天库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age1630,
            sum(CASE WHEN item->>'name' = '31-90天库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age3190,
            sum(CASE WHEN item->>'name' = '91天以上库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age91
        FROM jsonb_array_elements(COALESCE(f.stock_age_list, '[]'::jsonb)) AS item
    ) AS age ON true
    GROUP BY ps.business_sku
), business AS (
    SELECT
        "SKU" AS business_sku,
        max("未质检") AS uninspected,
        max("次品量") AS bad_qty,
        max("国内库存") AS domestic,
        max("可用锁定量") AS available_locked,
        max("在途库存") AS onway,
        max("国内0-15天库龄") AS age015,
        max("国内16-30天库龄") AS age1630,
        max("国内31-90天库龄") AS age3190,
        max("国内91天以上库龄") AS age91
    FROM "业务"."商品销售库存总览"
    GROUP BY "SKU"
), comparison AS (
    SELECT
        b.*,
        COALESCE(l.uninspected, 0) AS expected_uninspected,
        COALESCE(l.bad_qty, 0) AS expected_bad_qty,
        COALESCE(l.domestic, 0) AS expected_domestic,
        COALESCE(l.available_locked, 0) AS expected_available_locked,
        COALESCE(l.onway, 0) AS expected_onway,
        COALESCE(l.age015, 0) AS expected_age015,
        COALESCE(l.age1630, 0) AS expected_age1630,
        COALESCE(l.age3190, 0) AS expected_age3190,
        COALESCE(l.age91, 0) AS expected_age91
    FROM business AS b
    LEFT JOIN local AS l ON l.business_sku = b.business_sku
)
SELECT
    (SELECT count(*) FROM local) AS foshan_skus,
    (SELECT count(*) FROM local AS l
      LEFT JOIN business AS b ON b.business_sku = l.business_sku
      WHERE b.business_sku IS NULL) AS local_only_skus,
    count(*) AS business_skus,
    count(*) FILTER (WHERE uninspected IS DISTINCT FROM expected_uninspected) AS uninspected_diff,
    count(*) FILTER (WHERE bad_qty IS DISTINCT FROM expected_bad_qty) AS bad_diff,
    count(*) FILTER (WHERE domestic IS DISTINCT FROM expected_domestic) AS domestic_diff,
    count(*) FILTER (WHERE available_locked IS DISTINCT FROM expected_available_locked) AS available_locked_diff,
    count(*) FILTER (WHERE onway IS DISTINCT FROM expected_onway) AS onway_diff,
    count(*) FILTER (WHERE age015 IS DISTINCT FROM expected_age015) AS age015_diff,
    count(*) FILTER (WHERE age1630 IS DISTINCT FROM expected_age1630) AS age1630_diff,
    count(*) FILTER (WHERE age3190 IS DISTINCT FROM expected_age3190) AS age3190_diff,
    count(*) FILTER (WHERE age91 IS DISTINCT FROM expected_age91) AS age91_diff
FROM comparison;
"""


def audit_business_inventory_mapping() -> bool:
    """Compare published domestic fields with the current Foshan facts."""
    with database_connection(profile="sync") as connection:
        values = connection.execute(BUSINESS_INVENTORY_MAPPING_SQL).fetchone()
    labels = (
        "佛山SKU", "仅库存SKU", "业务表SKU", "未质检", "次品量", "国内库存",
        "可用锁定量", "在途库存", "0-15天库龄", "16-30天库龄", "31-90天库龄",
        "91天以上库龄",
    )
    print("库存业务字段对账: " + ", ".join(
        f"{label}={value}" for label, value in zip(labels, values)
    ))
    differences = sum(int(value or 0) for value in values[3:])
    if differences:
        print(f"库存业务字段对账失败: differences={differences}")
        return False
    print("库存业务字段对账通过: 业务表字段与佛山仓事实一致")
    return True


def _enabled(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _returns_checkpoint_enabled(resources: tuple[str, ...]) -> bool:
    names = {
        ORDER_RESOURCE: "ORDER_INCREMENTAL_CHECKPOINT_ENABLED",
        RETURN_RESOURCE: "RETURN_INCREMENTAL_CHECKPOINT_ENABLED",
    }
    return all(_enabled(names[resource]) for resource in resources)


def record_quality(job_codes: tuple[str, ...]) -> None:
    for job_code in job_codes:
        summary = run_quality_checks(job_code)
        print(
            f"质量检查 {job_code}: pass={summary.passed}, "
            f"warn={summary.warned}, fail={summary.failed}"
        )
        if summary.warned:
            send_ops_notification(
                "异常",
                f"数据质量警告: {job_code}",
                "\n".join(summary.messages),
            )
        assert_quality(summary)


@contextmanager
def task_lock(name: str) -> Iterator[None]:
    lock_dir = Path(os.getenv("DATA_PLATFORM_LOCK_DIR", "/tmp"))
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"company-data-platform-{name}.lock"
    with lock_path.open("w") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"任务 {name} 已在运行，拒绝重复启动") from error
        yield


def resolve_migration(value: str) -> Path:
    candidate = Path(value)
    if candidate.is_file():
        return candidate.resolve()
    matches = sorted(SQL_DIR.glob(f"{value.zfill(3)}_*.sql"))
    if len(matches) != 1:
        names = ", ".join(path.name for path in matches) or "无"
        raise SystemExit(f"无法唯一定位迁移 {value!r}，匹配结果: {names}")
    return matches[0]


def migration_checksum(path: Path) -> str:
    """迁移文件内容哈希（前 16 位），用于识别"执行后被改过"的迁移。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def run_migration(value: str, *, allow_rerun: bool = False) -> None:
    """执行一个向前迁移，并把结果登记到 meta.schema_migration。

    台账规则（2026-11-09 引入，迁移 094）：
    * 未登记 → 正常执行并登记；
    * 已登记且 checksum 一致 → 视为幂等重跑，打印提示后仍执行；
    * 已登记但 checksum 变化 → 拒绝执行（AGENTS §10：不得修改已执行的迁移），
      需要人工确认后用 --allow-rerun 放行。
    """
    migration = resolve_migration(value)
    checksum = migration_checksum(migration)
    print(f"执行迁移: {migration.name} (sha256:{checksum})")
    with database_connection(profile="admin") as connection:
        # 台账表由迁移 094 创建；首次执行 094 之前表还不存在。
        has_ledger = bool(
            connection.execute(
                "SELECT to_regclass('meta.schema_migration') IS NOT NULL"
            ).fetchone()[0]
        )
        row = (
            connection.execute(
                "SELECT checksum FROM meta.schema_migration WHERE filename = %s",
                (migration.name,),
            ).fetchone()
            if has_ledger
            else None
        )
        if row is not None:
            recorded = str(row[0])
            if recorded != checksum and not allow_rerun:
                raise SystemExit(
                    f"迁移 {migration.name} 已执行过但文件内容已变化"
                    f"（记录 {recorded} → 当前 {checksum}）。按 AGENTS §10 不得修改"
                    "已执行的迁移；请新追加迁移文件，确需重跑请加 --allow-rerun。"
                )
            if recorded == checksum:
                print(f"⚠️  {migration.name} 已登记执行过，按幂等重跑处理")
        connection.execute(migration.read_text(encoding="utf-8"))
        has_ledger = bool(
            connection.execute(
                "SELECT to_regclass('meta.schema_migration') IS NOT NULL"
            ).fetchone()[0]
        )
        if not has_ledger:
            print(
                "⚠️  台账表 meta.schema_migration 不存在（先执行迁移 094），"
                f"{migration.name} 已执行但未登记"
            )
            return
        connection.execute(
            """
            INSERT INTO meta.schema_migration (filename, checksum, applied_by)
            VALUES (%s, %s, current_user)
            ON CONFLICT (filename) DO UPDATE
            SET checksum = EXCLUDED.checksum,
                applied_at = now(),
                applied_by = EXCLUDED.applied_by
            """,
            (migration.name, checksum),
        )
    print(f"✅ 已执行并登记 {migration.name}")


def show_migration_status() -> None:
    """列出 sql/ 下的迁移与台账状态（未登记多为引入台账前执行的历史迁移）。"""
    files = sorted(SQL_DIR.glob("*.sql"))
    with database_connection(profile="sync") as connection:
        if not connection.execute(
            "SELECT to_regclass('meta.schema_migration') IS NOT NULL"
        ).fetchone()[0]:
            print("台账表 meta.schema_migration 不存在，请先执行迁移 094。")
            return
        rows = connection.execute(
            "SELECT filename, applied_at FROM meta.schema_migration"
        ).fetchall()
    recorded = {str(name): applied_at for name, applied_at in rows}
    pending = 0
    for path in files:
        applied_at = recorded.get(path.name)
        if applied_at is None:
            pending += 1
            print(f"[未登记] {path.name}")
        else:
            print(f"[已执行] {path.name}  {applied_at:%Y-%m-%d %H:%M}")
    print(
        f"共 {len(files)} 个迁移，已登记 {len(recorded)} 个，未登记 {pending} 个。"
        "（094 之前的迁移在引入台账前执行，未登记属正常；如需登记可手工补录）"
    )


def show_status() -> None:
    with database_connection(profile="sync") as connection:
        rows = connection.execute(
            """
            SELECT job_code, status, started_at, finished_at,
                   rows_read, rows_inserted, rows_failed
            FROM meta.sync_run
            ORDER BY sync_run_id DESC
            LIMIT 12
            """
        ).fetchall()
        snapshots = connection.execute(
            """
            SELECT snapshot_date, COUNT(*)
            FROM dws.listing_daily_snapshot
            GROUP BY snapshot_date
            ORDER BY snapshot_date DESC
            LIMIT 7
            """
        ).fetchall()

    print("最近同步:")
    for row in rows:
        print("  " + " | ".join(str(value) for value in row))
    print("最近快照:")
    for snapshot_date, count in snapshots:
        print(f"  {snapshot_date}: {count:,} 条")


def close_stale_runs(hours: int = 6) -> int:
    """关闭长期停留在 running 的历史任务，避免健康看板误报。"""
    cutoff = datetime.now().astimezone() - timedelta(hours=hours)
    with database_connection(profile="sync") as connection:
        rows = connection.execute(
            """
            UPDATE meta.sync_run
            SET status = 'failed',
                finished_at = now(),
                error_message = COALESCE(error_message || E'\n', '') ||
                    '自动关闭：任务超过允许时长仍为 running',
                details = details || jsonb_build_object(
                    'auto_closed_at', now(),
                    'auto_close_reason', 'stale_running'
                )
            WHERE status = 'running'
              AND started_at < %s
            RETURNING sync_run_id
            """,
            (cutoff,),
        ).fetchall()
    return len(rows)


def audit_platform() -> bool:
    """检查当前商品链路的关键字段与数据覆盖。"""
    required_columns = {
        ("mdm", "channel_listing"): (
            "fbm_available_qty",
            "fba_available_qty",
            "fba_reserved_qty",
            "fba_unsellable_qty",
            "fba_inbound_qty",
            "sales_30d_qty",
            "sales_30d_amount",
        ),
        ("dws", "listing_daily_snapshot"): (
            "sales_7d_qty",
            "sales_14d_qty",
            "sales_30d_qty",
            "fbm_available_qty",
            "fba_available_qty",
            "fba_unsellable_qty",
            "fba_inbound_qty",
        ),
        ("stg", "lingxing_sales_daily"): (
            "sales_date",
            "sid",
            "seller_sku",
            "currency_code",
            "units_sold",
            "sales_amount",
        ),
        ("dws", "msku_sales_daily"): (
            "sales_date",
            "store_id",
            "msku",
            "currency_code",
            "units_sold",
            "sales_amount",
        ),
        ("dwd", "fact_fba_shipment"): (
            "fba_shipment_id",
            "store_id",
            "shipment_number",
            "shipment_status",
            "source_created_at",
            "source_updated_at",
        ),
        ("dwd", "fact_fba_shipment_item"): (
            "fba_shipment_id",
            "channel_listing_id",
            "product_sku_id",
            "msku",
            "quantity_shipped",
            "quantity_received",
            "is_current",
        ),
        ("stg", "lingxing_voice_of_buyer"): (
            "sid",
            "msku",
            "ncx_rate",
            "ncx_count",
            "order_count",
            "pcx_health_text",
            "return_badge",
            "is_current",
        ),
        ("dwd", "fact_customer_experience_snapshot"): (
            "snapshot_date",
            "store_id",
            "channel_listing_id",
            "product_sku_id",
            "ncx_rate",
            "return_rate",
        ),
        ("stg", "lingxing_product_review"): (
            "review_id",
            "asin",
            "seller_skus",
            "local_skus",
            "star",
            "review_content",
            "source_updated_at",
        ),
        ("dwd", "fact_product_review"): (
            "review_id",
            "primary_product_sku_id",
            "asin",
            "star",
            "review_content",
            "review_modified_status",
        ),
    }
    with database_connection(profile="sync") as connection:
        missing_columns: list[str] = []
        for (schema, table), columns in required_columns.items():
            existing = {
                row[0]
                for row in connection.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = %s AND table_name = %s
                    """,
                    (schema, table),
                ).fetchall()
            }
            missing_columns.extend(
                f"{schema}.{table}.{column}"
                for column in columns
                if column not in existing
            )

        coverage = connection.execute(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(sales_7d_qty) AS sales_7d,
                COUNT(sales_14d_qty) AS sales_14d,
                COUNT(sales_30d_qty) AS sales_30d,
                COUNT(fbm_available_qty) AS fbm,
                COUNT(fba_available_qty) AS fba_available,
                COUNT(fba_unsellable_qty) AS fba_unsellable,
                COUNT(fba_inbound_qty) AS fba_inbound
            FROM dws.listing_daily_snapshot
            WHERE snapshot_date = (
                SELECT MAX(snapshot_date) FROM dws.listing_daily_snapshot
            )
            """
        ).fetchone()
        quality = connection.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE NULLIF(trim(local_sku), '') IS NULL),
                COUNT(*) FILTER (
                    WHERE jsonb_array_length(
                        COALESCE(source_payload->'seller_category_new', '[]'::jsonb)
                    ) = 0
                )
            FROM stg.lingxing_listing
            """
        ).fetchone()
        sales_quality = connection.execute(
            """
            SELECT
                MAX(sales_date),
                COUNT(*),
                COUNT(channel_listing_id),
                COUNT(product_sku_id),
                COUNT(*) FILTER (WHERE NULLIF(trim(currency_code), '') IS NULL),
                COUNT(DISTINCT store_id)
            FROM dws.msku_sales_daily
            """
        ).fetchone()
        sales_mismatch_count = connection.execute(
            """
            SELECT COUNT(*)
            FROM stg.lingxing_sales_daily AS s
            JOIN mdm.entity_xref AS x
              ON x.source_account_id = s.source_account_id
             AND x.source_entity_type = 'store'
             AND x.source_record_id = s.sid::text
             AND x.is_current
            LEFT JOIN dws.msku_sales_daily AS d
              ON d.sales_date = s.sales_date
             AND d.store_id = x.entity_id
             AND d.msku = s.seller_sku
             AND d.asin = COALESCE(s.asin, '')
             AND d.currency_code = s.currency_code
            WHERE d.store_id IS NULL
               OR d.units_sold IS DISTINCT FROM COALESCE(s.units_sold, 0)
               OR d.sales_amount IS DISTINCT FROM COALESCE(s.sales_amount, 0)
            """
        ).fetchone()[0]
        stale_count = connection.execute(
            """
            SELECT COUNT(*) FROM meta.sync_run
            WHERE status = 'running'
              AND started_at < now() - interval '6 hours'
            """
        ).fetchone()[0]
        fba_quality = connection.execute(
            """
            SELECT
                COUNT(*),
                COUNT(store_id),
                COUNT(NULLIF(trim(shipment_number), '')),
                MAX(source_updated_at)
            FROM dwd.fact_fba_shipment
            """
        ).fetchone()
        fba_item_quality = connection.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE is_current),
                COUNT(*) FILTER (
                    WHERE is_current AND channel_listing_id IS NOT NULL
                ),
                COUNT(*) FILTER (
                    WHERE is_current AND product_sku_id IS NOT NULL
                )
            FROM dwd.fact_fba_shipment_item
            """
        ).fetchone()
        voc_quality = connection.execute(
            """
            SELECT
                max(snapshot_date),
                count(*),
                count(DISTINCT sid),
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
            WHERE snapshot_date = (
                SELECT max(snapshot_date)
                FROM dwd.fact_customer_experience_snapshot
            )
            """
        ).fetchone()
        review_quality = connection.execute(
            """
            SELECT
                count(*),
                min(review_date),
                max(review_date),
                count(*) FILTER (WHERE review_id IS NOT NULL),
                count(*) FILTER (WHERE asin IS NOT NULL),
                count(*) FILTER (
                    WHERE NULLIF(trim(review_content), '') IS NOT NULL
                ),
                count(*) FILTER (WHERE primary_product_sku_id IS NOT NULL),
                count(*) FILTER (
                    WHERE star IS NOT NULL AND (star < 1 OR star > 5)
                ),
                (
                    SELECT count(DISTINCT product_review_id)
                    FROM dwd.bridge_product_review_listing
                )
            FROM dwd.fact_product_review
            """
        ).fetchone()

    print("平台审计:")
    print(f"  缺失结构字段: {len(missing_columns)}")
    for column in missing_columns:
        print(f"    - {column}")
    labels = (
        "总快照", "7日销量", "14日销量", "30日销量",
        "FBM库存", "FBA可售", "FBA不可售", "FBA在途",
    )
    for label, value in zip(labels, coverage, strict=True):
        print(f"  {label}: {value:,}")
    print(f"  缺 local_sku: {quality[0]:,}")
    print(f"  来源分类为空: {quality[1]:,}")
    print(f"  销量最新日期: {sales_quality[0]}")
    print(f"  销量明细: {sales_quality[1]:,}")
    print(f"  销量关联 Listing: {sales_quality[2]:,}")
    print(f"  销量关联产品 SKU: {sales_quality[3]:,}")
    print(f"  销量币种为空: {sales_quality[4]:,}")
    print(f"  有销量店铺: {sales_quality[5]:,}")
    print(f"  销量 STG/DWS 不一致: {sales_mismatch_count:,}")
    print(f"  FBA货件: {fba_quality[0]:,}")
    print(f"  FBA货件关联店铺: {fba_quality[1]:,}")
    print(f"  FBA货件编号非空: {fba_quality[2]:,}")
    print(f"  FBA货件最新修改: {fba_quality[3]}")
    print(f"  FBA货件商品明细: {fba_item_quality[0]:,}")
    print(f"  FBA商品关联 Listing: {fba_item_quality[1]:,}")
    print(f"  FBA商品关联产品 SKU: {fba_item_quality[2]:,}")
    print(f"  买家之声最新快照: {voc_quality[0]}")
    print(f"  买家之声记录: {voc_quality[1]:,}")
    print(f"  买家之声来源店铺: {voc_quality[2]:,}")
    print(f"  买家之声关联店铺: {voc_quality[3]:,}")
    print(f"  买家之声关联 Listing: {voc_quality[4]:,}")
    print(f"  买家之声关联产品 SKU: {voc_quality[5]:,}")
    print(f"  买家之声异常 NCX 比率: {voc_quality[6]:,}")
    print(f"  买家之声异常 NCX 计数: {voc_quality[7]:,}")
    print(f"  商品Review: {review_quality[0]:,}")
    print(f"  商品Review日期: {review_quality[1]} 至 {review_quality[2]}")
    print(f"  商品Review ID非空: {review_quality[3]:,}")
    print(f"  商品Review ASIN非空: {review_quality[4]:,}")
    print(f"  商品Review正文非空: {review_quality[5]:,}")
    print(f"  商品Review主SKU关联: {review_quality[6]:,}")
    print(f"  商品Review异常星级: {review_quality[7]:,}")
    print(f"  商品Review关联Listing: {review_quality[8]:,}")
    print(f"  超时 running 任务: {stale_count:,}")

    critical_coverage_ok = bool(coverage[0]) and all(
        value == coverage[0] for value in coverage[1:]
    )
    sales_quality_ok = (
        bool(sales_quality[0])
        and bool(sales_quality[1])
        and sales_quality[4] == 0
        and sales_mismatch_count == 0
    )
    fba_quality_ok = bool(fba_quality[0]) and bool(fba_quality[1])
    voc_quality_ok = (
        bool(voc_quality[0])
        and bool(voc_quality[1])
        and voc_quality[6] == 0
        and voc_quality[7] == 0
    )
    review_quality_ok = (
        bool(review_quality[0])
        and review_quality[3] == review_quality[0]
        and review_quality[4] == review_quality[0]
        and review_quality[7] == 0
    )
    return (
        not missing_columns
        and critical_coverage_ok
        and sales_quality_ok
        and fba_quality_ok
        and voc_quality_ok
        and review_quality_ok
        and stale_count == 0
    )


def failure_diagnostics() -> str:
    """尽力读取最近阶段状态；数据库本身故障时不覆盖原始异常。"""
    try:
        with database_connection(profile="sync") as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT ON (job_code)
                       job_code, status, started_at, finished_at,
                       rows_read, rows_inserted, rows_failed,
                       LEFT(COALESCE(error_message, ''), 300)
                FROM meta.sync_run
                WHERE job_code IN (
                    'lingxing_store', 'lingxing_spu',
                    'lingxing_product', 'lingxing_listing',
                    'lingxing_sales_daily', 'lingxing_fba_shipment',
                    'lingxing_account', 'lingxing_fba_order_item',
                    'lingxing_fba_return', 'lingxing_voice_of_buyer',
                    'lingxing_product_review',
                    'lingxing_profit_daily'
                )
                ORDER BY job_code, sync_run_id DESC
                """
            ).fetchall()
    except Exception as error:
        return f"阶段诊断: 无法读取数据库运行记录 ({type(error).__name__}: {error})"

    lines = ["最近阶段状态:"]
    for (
        job_code,
        status,
        started_at,
        finished_at,
        rows_read,
        rows_inserted,
        rows_failed,
        error_message,
    ) in rows:
        duration = (
            f"{(finished_at - started_at).total_seconds() / 60:.1f}分钟"
            if finished_at
            else "未结束"
        )
        line = (
            f"- {job_code}: {status}, 耗时={duration}, "
            f"读取={rows_read}, 新增原始={rows_inserted}, 失败={rows_failed}"
        )
        if error_message:
            line += f", 错误={error_message}"
        lines.append(line)
    return "\n".join(lines)


def run_catalog(
    resources: tuple[str, ...],
    max_pages: int | None,
    *,
    full: bool = False,
) -> None:
    with task_lock("catalog"):
        asyncio.run(_run(resources, max_pages, full=full))
        if max_pages is None:
            record_quality(
                tuple(
                    f"lingxing_{resource[:-1] if resource.endswith('s') else resource}"
                    for resource in resources
                )
            )


def run_daily(
    resources: tuple[str, ...],
    max_pages: int | None,
    *,
    full: bool = False,
) -> None:
    """严格按同步成功 → 快照的顺序执行。"""
    started = time.monotonic()
    with task_lock("daily-catalog"):
        try:
            closed_runs = close_stale_runs()
            if closed_runs:
                print(f"自动关闭 {closed_runs} 个超时 running 任务")
            asyncio.run(_run(resources, max_pages, full=full))
            if max_pages is None:
                record_quality(
                    tuple(
                        f"lingxing_{resource[:-1] if resource.endswith('s') else resource}"
                        for resource in resources
                    )
                )
            snapshot_count = take_snapshot(if_exists="replace", profile="sync")
            if snapshot_count == 0:
                raise RuntimeError("每日快照记录数为 0")
        except Exception as error:
            elapsed = time.monotonic() - started
            resource_text = ",".join(resources)
            send_ops_notification(
                "失败",
                "商品目录同步失败",
                "\n".join(
                    (
                        "任务: daily-catalog",
                        f"资源: {resource_text}",
                        f"最大页数: {max_pages if max_pages is not None else '全量'}",
                        f"总耗时: {elapsed / 60:.1f} 分钟",
                        f"错误类型: {type(error).__name__}",
                        f"错误详情: {error}",
                        "下游状态: 当日快照未完成或已中止",
                        failure_diagnostics(),
                        "排查命令: journalctl -u company-data-catalog.service -n 200 --no-pager",
                    )
                ),
            )
            raise

    elapsed = time.monotonic() - started
    print(
        f"任务成功，不发送飞书通知: 耗时={elapsed / 60:.1f}分钟, "
        f"快照记录={snapshot_count:,}"
    )


def run_sales(
    start_date: date,
    end_date: date,
    *,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
) -> None:
    started = time.monotonic()
    with task_lock("sales-daily"):
        try:
            result = asyncio.run(
                sync_sales(
                    start_date,
                    end_date,
                    store_ids=store_ids,
                    max_pages=max_pages,
                )
            )
            if max_pages is None:
                record_quality(("lingxing_sales_daily",))
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "MSKU每日销量同步失败",
                "\n".join(
                    (
                        "任务: sync-sales",
                        f"日期窗口: {start_date} 至 {end_date}",
                        f"店铺: {','.join(map(str, store_ids)) if store_ids else '全部'}",
                        f"最大页数: {max_pages if max_pages is not None else '全部'}",
                        f"总耗时: {elapsed / 60:.1f} 分钟",
                        f"错误类型: {type(error).__name__}",
                        f"错误详情: {error}",
                        failure_diagnostics(),
                        "排查命令: journalctl -u company-data-sales.service -n 200 --no-pager",
                    )
                ),
            )
            raise

    elapsed = time.monotonic() - started
    print(f"销量同步成功，不发送飞书通知: 耗时={elapsed / 60:.1f}分钟")
    for key, value in result.items():
        print(f"{key}={value}")


def run_advertising(
    start_date: date,
    end_date: date,
    *,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
) -> None:
    started = time.monotonic()
    with task_lock("advertising-daily"):
        try:
            require_upstream_success("lingxing_advertising_daily", CATALOG_READY)
            result = asyncio.run(
                sync_advertising(
                    start_date,
                    end_date,
                    store_ids=store_ids,
                    max_pages=max_pages,
                )
            )
            if max_pages is None:
                record_quality(("lingxing_advertising_daily",))
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "领星Amazon广告同步失败",
                "\n".join((
                    "任务: sync-advertising",
                    f"日期窗口: [{start_date}, {end_date})",
                    f"店铺: {','.join(map(str, store_ids)) if store_ids else '全部正常广告账号'}",
                    f"最大页数: {max_pages if max_pages is not None else '全部'}",
                    f"总耗时: {elapsed / 60:.1f} 分钟",
                    f"错误类型: {type(error).__name__}",
                    f"错误详情: {error}",
                    failure_diagnostics(),
                )),
            )
            raise
    print(f"广告同步成功，耗时={(time.monotonic() - started) / 60:.1f}分钟")
    for key, value in result.items():
        print(f"{key}={value}")


def run_fba_shipments(
    created_start_date: date,
    created_end_date: date,
    *,
    updated_start_date: date | None = None,
    updated_end_date: date | None = None,
    store_ids: tuple[int, ...] | None = None,
    shipment_numbers: tuple[str, ...] | None = None,
    shipment_statuses: tuple[str, ...] | None = None,
    max_pages: int | None = None,
    enforce_readiness: bool = True,
) -> None:
    started = time.monotonic()
    with task_lock("fba-shipments"):
        try:
            if enforce_readiness:
                require_upstream_success("lingxing_fba_shipment", FBA_READY)
            result = asyncio.run(
                sync_fba_shipments(
                    created_start_date,
                    created_end_date,
                    updated_start_date=updated_start_date,
                    updated_end_date=updated_end_date,
                    store_ids=store_ids,
                    shipment_numbers=shipment_numbers,
                    shipment_statuses=shipment_statuses,
                    max_pages=max_pages,
                )
            )
            if max_pages is None:
                record_quality(("lingxing_fba_shipment",))
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "领星FBA货件同步失败",
                "\n".join(
                    (
                        "任务: sync-fba-shipments",
                        (
                            "创建日期窗口: "
                            f"[{created_start_date}, {created_end_date})"
                        ),
                        (
                            "修改日期窗口: "
                            f"[{updated_start_date}, {updated_end_date})"
                            if updated_start_date and updated_end_date
                            else "修改日期窗口: 不限制（首次回溯）"
                        ),
                        (
                            "店铺: "
                            f"{','.join(map(str, store_ids))}"
                            if store_ids
                            else "店铺: 全部"
                        ),
                        (
                            "最大页数: "
                            f"{max_pages if max_pages is not None else '全部'}"
                        ),
                        f"总耗时: {elapsed / 60:.1f} 分钟",
                        f"错误类型: {type(error).__name__}",
                        f"错误详情: {error}",
                        failure_diagnostics(),
                        (
                            "排查命令: journalctl -u "
                            "company-data-fba-shipments.service "
                            "-n 200 --no-pager"
                        ),
                    )
                ),
            )
            raise

    elapsed = time.monotonic() - started
    print(
        "FBA货件同步成功，不发送飞书通知: "
        f"耗时={elapsed / 60:.1f}分钟"
    )
    for key, value in result.items():
        print(f"{key}={value}")


def run_inbound_shipments(
    start_date: date,
    end_date: date,
    *,
    max_pages: int | None = None,
) -> None:
    started = time.monotonic()
    with task_lock("inbound-shipments"):
        try:
            result = asyncio.run(
                sync_inbound_shipments(start_date, end_date, max_pages=max_pages)
            )
            if max_pages is None:
                record_quality(("lingxing_inbound_shipment",))
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "领星发货单同步失败",
                "\n".join((
                    "任务: sync-inbound-shipments",
                    f"创建日期窗口: [{start_date}, {end_date})",
                    f"总耗时: {elapsed / 60:.1f} 分钟",
                    f"错误类型: {type(error).__name__}",
                    f"错误详情: {error}",
                    failure_diagnostics(),
                )),
            )
            raise
    print(f"发货单同步成功，耗时={(time.monotonic() - started) / 60:.1f}分钟")
    for key, value in result.items():
        print(f"{key}={value}")


def run_purchase(
    start_date: date,
    end_date: date,
    *,
    updated_start_date: date | None = None,
    updated_end_date: date | None = None,
    orders_only: bool = False,
    plans_only: bool = False,
    receipts_only: bool = False,
    inbound_only: bool = False,
    qc_only: bool = False,
    return_only: bool = False,
    order_sns: tuple[str, ...] | None = None,
    max_pages: int | None = None,
) -> None:
    started = time.monotonic()
    results: dict[str, dict[str, int]] = {}
    with task_lock("purchase"):
        try:
            if (
                max_pages is None
                and not (
                    orders_only or plans_only or receipts_only or inbound_only
                    or qc_only or return_only
                )
            ):
                # 供应商是采购域主数据（慢变）：只在全量模式刷新，高频 timer
                # （--orders-only 等）和受控采样（--max-pages）都跳过。
                # 必须放在采购单之前，保证同一班的质量指标能对上供应商维度。
                results["suppliers"] = asyncio.run(sync_suppliers())
            if not (
                plans_only or receipts_only or inbound_only or qc_only
                or return_only
            ):
                results["purchase_orders"] = asyncio.run(
                    sync_purchase_orders(
                        start_date,
                        end_date,
                        updated_start_date=updated_start_date,
                        updated_end_date=updated_end_date,
                        order_sns=order_sns,
                        max_pages=max_pages,
                    )
                )
            if not (
                orders_only or receipts_only or inbound_only or qc_only
                or return_only
            ):
                results["purchase_plans"] = asyncio.run(
                    sync_purchase_plans(
                        start_date,
                        end_date,
                        updated_start_date=updated_start_date,
                        updated_end_date=updated_end_date,
                        max_pages=max_pages,
                    )
                )
            if not (
                orders_only or plans_only or inbound_only or qc_only
                or return_only
            ):
                results["purchase_receipts"] = asyncio.run(
                    sync_purchase_receipts(
                        start_date,
                        end_date,
                        updated_start_date=updated_start_date,
                        updated_end_date=updated_end_date,
                        order_sns=order_sns,
                        max_pages=max_pages,
                    )
                )
            if not (
                orders_only or plans_only or receipts_only or qc_only
                or return_only
            ):
                results["inbound_orders"] = asyncio.run(
                    sync_inbound_orders(
                        start_date,
                        end_date,
                        updated_start_date=updated_start_date,
                        updated_end_date=updated_end_date,
                        order_sns=order_sns,
                        max_pages=max_pages,
                    )
                )
            if not (
                orders_only or plans_only or receipts_only or inbound_only
                or return_only
            ):
                # 质检单日常走 30 天创建窗 + 更新时间窗（作为质检时间窗）；
                # 首次回溯走全创建窗、不加质检时间过滤。
                if updated_start_date and updated_end_date:
                    qc_created_start = end_date - timedelta(
                        days=QC_DAILY_LOOKBACK_DAYS
                    )
                    qc_created_end = end_date
                    qc_start, qc_end = updated_start_date, updated_end_date
                else:
                    qc_created_start, qc_created_end = start_date, end_date
                    qc_start = qc_end = None
                results["purchase_qc"] = asyncio.run(
                    sync_purchase_qc(
                        qc_created_start,
                        qc_created_end,
                        qc_start,
                        qc_end,
                        max_pages=max_pages,
                    )
                )
            if not (
                orders_only or plans_only or receipts_only or inbound_only
                or qc_only
            ):
                # 退货单日常走 30 天创建窗 + last_time 更新窗；
                # 首次回溯走全创建窗、不加更新时间过滤。
                if updated_start_date and updated_end_date:
                    return_created_start = end_date - timedelta(
                        days=RETURN_DAILY_LOOKBACK_DAYS
                    )
                    return_created_end = end_date
                    lt_start, lt_end = updated_start_date, updated_end_date
                else:
                    return_created_start, return_created_end = (
                        start_date,
                        end_date,
                    )
                    lt_start = lt_end = None
                results["purchase_return"] = asyncio.run(
                    sync_purchase_return(
                        return_created_start,
                        return_created_end,
                        lt_start,
                        lt_end,
                        max_pages=max_pages,
                    )
                )
            # 质量检查只覆盖本次实际运行的资源，避免以上一次成功运行冒充。
            if max_pages is None:
                quality_jobs = []
                if not (
                    plans_only or receipts_only or inbound_only or qc_only
                    or return_only
                ):
                    quality_jobs.append("lingxing_purchase_order")
                if not (
                    orders_only or plans_only or inbound_only or qc_only
                    or return_only
                ):
                    quality_jobs.append("lingxing_purchase_receipt")
                if not (
                    orders_only or plans_only or receipts_only or qc_only
                    or return_only
                ):
                    quality_jobs.append("lingxing_inbound_order")
                if not (
                    orders_only or plans_only or receipts_only or inbound_only
                    or return_only
                ):
                    quality_jobs.append("lingxing_purchase_qc")
                if not (
                    orders_only or plans_only or receipts_only or inbound_only
                    or qc_only
                ):
                    quality_jobs.append("lingxing_purchase_return")
                if not (
                    orders_only or plans_only or receipts_only or inbound_only
                    or qc_only or return_only
                ):
                    # 供应商维度只在全量模式刷新（见 sync_lingxing_purchase._run）
                    quality_jobs.append("lingxing_supplier")
                if quality_jobs:
                    record_quality(tuple(quality_jobs))
        except Exception as error:
            elapsed = time.monotonic() - started
            scope_text = (
                "仅采购单"
                if orders_only
                else "仅采购计划"
                if plans_only
                else "仅收货单"
                if receipts_only
                else "仅入库单"
                if inbound_only
                else "仅质检单"
                if qc_only
                else "仅退货单"
                if return_only
                else "采购链路六资源(单/计划/收货/入库/质检/退货)"
            )
            send_ops_notification(
                "失败",
                "领星采购链路同步失败",
                "\n".join(
                    (
                        "任务: sync-purchase",
                        f"创建日期窗口: [{start_date}, {end_date}]",
                        (
                            "更新日期窗口: "
                            f"[{updated_start_date}, {updated_end_date}]"
                            if updated_start_date and updated_end_date
                            else "更新日期窗口: 不限制（首次回溯）"
                        ),
                        f"范围: {scope_text}",
                        f"最大页数: {max_pages if max_pages is not None else '全部'}",
                        f"总耗时: {elapsed / 60:.1f} 分钟",
                        f"错误类型: {type(error).__name__}",
                        f"错误详情: {error}",
                        failure_diagnostics(),
                        (
                            "排查命令: journalctl -u "
                            "company-data-nightly.service -n 200 --no-pager"
                        ),
                    )
                ),
            )
            raise

    elapsed = time.monotonic() - started
    print(f"采购数据同步成功，不发送飞书通知: 耗时={elapsed / 60:.1f}分钟")
    for section, result in results.items():
        print(f"[{section}]")
        for key, value in result.items():
            print(f"  {key}={value}")


def run_people(*, backfill_owner_history: bool = False) -> None:
    started = time.monotonic()
    with task_lock("people"):
        try:
            result = asyncio.run(
                sync_people(backfill_owner_history=backfill_owner_history)
            )
            record_quality(("lingxing_account",))
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "领星人员与Listing负责人同步失败",
                "\n".join(
                    (
                        "任务: sync-people",
                        f"首次负责人历史回建: {backfill_owner_history}",
                        f"总耗时: {elapsed / 60:.1f} 分钟",
                        f"错误类型: {type(error).__name__}",
                        f"错误详情: {error}",
                        failure_diagnostics(),
                        (
                            "排查命令: journalctl -u "
                            "company-data-people.service -n 200 --no-pager"
                        ),
                    )
                ),
            )
            raise
    elapsed = time.monotonic() - started
    print(
        "人员与负责人同步成功，不发送飞书通知: "
        f"耗时={elapsed / 60:.1f}分钟"
    )
    for key, value in result.items():
        print(f"{key}={value}")


def run_returns(
    resources: tuple[str, ...],
    *,
    initial: bool = False,
    start_date: date | None = None,
    end_date: date | None = None,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
    enforce_readiness: bool = True,
    use_checkpoint: bool = False,
    checkpoint_shadow: bool = False,
    reconcile: bool = False,
) -> None:
    started = time.monotonic()
    with task_lock("returns"):
        try:
            if enforce_readiness:
                if resources == (RETURN_RESOURCE,):
                    require_upstream_success(
                        "lingxing_fba_return", RETURN_READY
                    )
                else:
                    require_upstream_success(
                        "lingxing_fba_order_item", ORDER_READY
                    )
            result = asyncio.run(
                sync_returns_foundation(
                    resources,
                    initial=initial,
                    start_date=start_date,
                    end_date=end_date,
                    store_ids=store_ids,
                    max_pages=max_pages,
                    use_checkpoint=use_checkpoint,
                    checkpoint_shadow=checkpoint_shadow,
                    reconcile=reconcile,
                )
            )
            pending: list[PendingCheckpoint] = []
            for values in result.values():
                item = values.pop("_pending_checkpoint", None)
                if item is not None:
                    pending.append(item)
            if max_pages is None:
                record_quality(
                    tuple(f"lingxing_{resource}" for resource in resources)
                )
                advance_pending_checkpoints(
                    pending, connection_factory=database_connection
                )
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "领星订单与退货同步失败",
                "\n".join(
                    (
                        "任务: sync-returns",
                        f"资源: {','.join(resources)}",
                        f"首次回溯: {initial}",
                        (
                            f"日期窗口: [{start_date}, {end_date})"
                            if start_date and end_date
                            else "日期窗口: 使用任务默认值"
                        ),
                        (
                            "店铺: " + ",".join(map(str, store_ids))
                            if store_ids
                            else "店铺: 全部"
                        ),
                        f"最大页数: {max_pages if max_pages else '全部'}",
                        f"总耗时: {elapsed / 60:.1f} 分钟",
                        f"错误类型: {type(error).__name__}",
                        f"错误详情: {error}",
                        failure_diagnostics(),
                        (
                            "排查命令: journalctl -u "
                            "company-data-returns.service -n 200 --no-pager"
                        ),
                    )
                ),
            )
            raise
    elapsed = time.monotonic() - started
    print(
        "订单与退货同步成功，不发送飞书通知: "
        f"耗时={elapsed / 60:.1f}分钟"
    )
    for resource, values in result.items():
        print(f"[{resource}]")
        for key, value in values.items():
            print(f"{key}={value}")


def run_voice_of_buyer(
    *,
    snapshot_date: date | None = None,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
    enforce_readiness: bool = True,
) -> None:
    started = time.monotonic()
    with task_lock("voice-of-buyer"):
        try:
            if enforce_readiness:
                require_upstream_success(
                    "lingxing_voice_of_buyer", VOC_READY
                )
            result = asyncio.run(
                sync_voice_of_buyer(
                    snapshot_date=snapshot_date,
                    store_ids=store_ids,
                    max_pages=max_pages,
                )
            )
            if max_pages is None:
                record_quality(("lingxing_voice_of_buyer",))
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "领星买家之声同步失败",
                "\n".join(
                    (
                        "任务: sync-voc",
                        (
                            f"快照日期: {snapshot_date}"
                            if snapshot_date
                            else "快照日期: 上海当天"
                        ),
                        (
                            "店铺: " + ",".join(map(str, store_ids))
                            if store_ids
                            else "店铺: 接口可见的全部店铺"
                        ),
                        f"最大页数: {max_pages if max_pages else '全部'}",
                        f"总耗时: {elapsed / 60:.1f} 分钟",
                        f"错误类型: {type(error).__name__}",
                        f"错误详情: {error}",
                        failure_diagnostics(),
                        (
                            "排查命令: journalctl -u "
                            "company-data-voc.service -n 200 --no-pager"
                        ),
                    )
                ),
            )
            raise
    elapsed = time.monotonic() - started
    print(
        "买家之声同步成功，不发送飞书通知: "
        f"耗时={elapsed / 60:.1f}分钟"
    )
    for key, value in result.items():
        print(f"{key}={value}")


def run_inventory(*, max_pages: int | None = None) -> None:
    started = time.monotonic()
    with task_lock("inventory"):
        try:
            require_upstream_success("lingxing_local_inventory", CATALOG_READY)
            result = asyncio.run(sync_inventory(max_pages=max_pages))
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "领星库存同步失败",
                "\n".join((
                    "任务: sync-inventory",
                    f"最大页数: {max_pages if max_pages is not None else '全部'}",
                    f"总耗时: {elapsed / 60:.1f} 分钟",
                    f"错误类型: {type(error).__name__}",
                    f"错误详情: {error}",
                )),
            )
            raise
    record_quality(("lingxing_local_inventory",))
    record_quality(("lingxing_fba_inventory",))
    record_quality(("lingxing_inventory_daily",))
    print(f"库存同步成功，耗时={ (time.monotonic() - started) / 60:.1f}分钟")
    for key, value in result.items():
        print(f"{key}={value}")


def run_product_reviews(
    start_date: date,
    end_date: date,
    *,
    date_field: str,
    store_ids: tuple[int, ...] | None = None,
    max_pages: int | None = None,
    use_checkpoint: bool = False,
    checkpoint_shadow: bool = False,
) -> None:
    started = time.monotonic()
    with task_lock("product-reviews"):
        try:
            result = asyncio.run(
                sync_product_reviews(
                    start_date,
                    end_date,
                    date_field=date_field,
                    store_ids=store_ids,
                    max_pages=max_pages,
                    use_checkpoint=use_checkpoint,
                    checkpoint_shadow=checkpoint_shadow,
                )
            )
            pending_item = result.pop("_pending_checkpoint", None)
            if max_pages is None:
                record_quality(("lingxing_product_review",))
                if pending_item is not None:
                    advance_pending_checkpoints(
                        (pending_item,), connection_factory=database_connection
                    )
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "领星商品Review同步失败",
                "\n".join(
                    (
                        "任务: sync-reviews",
                        f"日期字段: {date_field}",
                        f"日期窗口: [{start_date}, {end_date}]",
                        (
                            "店铺: " + ",".join(map(str, store_ids))
                            if store_ids
                            else "店铺: 接口可见的全部店铺"
                        ),
                        f"最大页数: {max_pages if max_pages else '全部'}",
                        f"总耗时: {elapsed / 60:.1f} 分钟",
                        f"错误类型: {type(error).__name__}",
                        f"错误详情: {error}",
                        failure_diagnostics(),
                        (
                            "排查命令: journalctl -u "
                            "company-data-reviews.service -n 200 --no-pager"
                        ),
                    )
                ),
            )
            raise
    elapsed = time.monotonic() - started
    print(
        "商品Review同步成功，不发送飞书通知: "
        f"耗时={elapsed / 60:.1f}分钟"
    )
    for key, value in result.items():
        print(f"{key}={value}")


# ---------------------------------------------------------------------------
# 发布烟测（selfcheck）
# ---------------------------------------------------------------------------
def run_profit(
    start_date: date,
    end_date: date,
    *,
    resume: bool = False,
    max_pages: int | None = None,
) -> None:
    """领星 MSKU 利润统计同步：同步失败与质量检查失败分别告警。"""
    started = time.monotonic()
    with task_lock("profit-daily"):
        try:
            result = asyncio.run(
                sync_profit(
                    start_date,
                    end_date,
                    resume=resume,
                    max_pages=max_pages,
                )
            )
        except Exception as error:
            elapsed = time.monotonic() - started
            send_ops_notification(
                "失败",
                "MSKU利润统计同步失败",
                "\n".join(
                    (
                        "任务: sync-profit",
                        f"日期窗口: {start_date} 至 {end_date}",
                        f"续跑: {'是' if resume else '否'}",
                        f"最大页数: {max_pages if max_pages is not None else '全部'}",
                        f"总耗时: {elapsed / 60:.1f} 分钟",
                        f"错误类型: {type(error).__name__}",
                        f"错误详情: {error}",
                        failure_diagnostics(),
                    )
                ),
            )
            raise

        if max_pages is None and int(result.get("days_succeeded", 0)) > 0:
            try:
                record_quality(("lingxing_profit_daily",))
            except Exception as error:
                elapsed = time.monotonic() - started
                send_ops_notification(
                    "失败",
                    "MSKU利润统计质量检查失败",
                    "\n".join(
                        (
                            "任务: sync-profit（数据同步已成功，质量检查未通过）",
                            f"日期窗口: {start_date} 至 {end_date}",
                            f"续跑: {'是' if resume else '否'}",
                            f"总耗时: {elapsed / 60:.1f} 分钟",
                            f"同步结果: {result}",
                            f"错误类型: {type(error).__name__}",
                            f"错误详情: {error}",
                            failure_diagnostics(),
                        )
                    ),
                )
                raise

        if int(result.get("not_ready_days", 0)) > 0:
            send_ops_notification(
                "警告",
                "MSKU利润统计 T-1 尚未就绪",
                "\n".join(
                    (
                        "任务: sync-profit",
                        f"日期窗口: {start_date} 至 {end_date}",
                        f"未就绪天数: {result.get('not_ready_days')}（已记 partial，不推进该日断点）",
                        f"同步结果: {result}",
                        "下一班回看窗口仍会重试该日；历史日期空响应仍按失败处理。",
                    )
                ),
            )

    elapsed = time.monotonic() - started
    if int(result.get("days_partial", 0)) > 0:
        print(
            f"利润统计同步完成（含 partial={result.get('days_partial')}，"
            f"其中 T-1 未就绪={result.get('not_ready_days', 0)}）: "
            f"耗时={elapsed / 60:.1f}分钟"
        )
    else:
        print(f"利润统计同步成功，不发送飞书通知: 耗时={elapsed / 60:.1f}分钟")
    for key, value in result.items():
        print(f"{key}={value}")


# 2026-10-31 生产事故：某次发布目录缺 lingxing_ads_web.py，而 data_platform.py
# 在顶层 import 它，于是整条流水线的 20~21 个步骤在 5 秒内全部 ImportError，
# 连续 5 班约 100 次步级失败。切 current 软链之前先跑 selfcheck，可把这类
# "文件缺失 / 命令对不上 / 数据库不可达" 的问题挡在发布之前。

# 流水线命令 -> 该命令实际依赖的本地模块（模块缺失即发布不完整）
PIPELINE_COMMAND_MODULES: dict[str, tuple[str, ...]] = {
    "daily-catalog": ("sync_lingxing_catalog",),
    "sync-people": ("sync_lingxing_people",),
    "sync-sales": ("sync_lingxing_sales",),
    "sync-profit": ("sync_lingxing_profit",),
    "sync-advertising": ("sync_lingxing_advertising",),
    "sync-fba-shipments": ("sync_lingxing_fba_shipments",),
    "sync-inbound-shipments": ("sync_lingxing_inbound_shipments",),
    "sync-purchase": ("sync_lingxing_purchase",),
    "sync-supplier": ("sync_lingxing_supplier",),
    "sync-returns": ("sync_lingxing_returns",),
    "sync-voc": ("sync_lingxing_voice_of_buyer",),
    "sync-reviews": ("sync_lingxing_product_reviews",),
    "sync-inventory": ("sync_lingxing_inventory",),
    "sync-sales-traffic-parent": ("sync_lingxing_sales_traffic_parent",),
    "publish-business": ("publish_business_data",),
    "sync-feishu-business-inventory": (
        "sync_feishu_business_inventory_by_department",
    ),
    "sync-feishu-parent-asins": ("sync_feishu_parent_asin_operations_daily",),
    "sync-feishu-advertising-parent-asins": (
        "sync_feishu_advertising_parent_asin_report",
    ),
    "sync-feishu-fba-shipments": ("sync_feishu_fba_shipments",),
    "sync-feishu-aba-search-terms": (
        "sync_feishu_aba_search_terms",
        "lingxing_ads_web",
    ),
    "refresh-aba-excel-workbook": (
        "refresh_aba_excel_workbook",
        "update_aba_excel_workbook",
    ),
    "sync-aba-excel": ("sync_aba_excel_workbook", "lingxing_ads_web"),
    "sync-logistics-tracking": ("sync_logistics_tracking",),
    "sync-store-departments": ("sync_store_departments",),
    "check-sync-freshness": ("sync_freshness_guard",),
}
# 这些表是流水线各步骤的落点；缺表说明迁移没跟上，发布照样会全线失败。
SELFCHECK_TABLES = (
    "meta.sync_run",
    "meta.pipeline_run",
    "meta.pipeline_step_run",
    "stg.lingxing_listing",
    "dwd.fact_product_review",
    "dws.msku_sales_daily",
    "dwd.fact_profit_msku_daily",
    "dwd.fact_fba_inventory_current",
    "业务.商品销售库存总览",
)


def _selfcheck_modules() -> list[str]:
    """逐个导入流水线依赖模块，返回问题列表。"""
    import importlib

    problems: list[str] = []
    names: list[str] = sorted(
        {name for modules in PIPELINE_COMMAND_MODULES.values() for name in modules}
    )
    for name in names:
        try:
            importlib.import_module(name)
        except Exception as error:
            problems.append(f"模块 {name} 导入失败: {type(error).__name__}: {error}")
    return problems


def _selfcheck_pipeline_commands(parser: argparse.ArgumentParser) -> list[str]:
    """校验 build_steps() 里用到的每个命令都在 CLI 里注册过。"""
    problems: list[str] = []
    try:
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from run_nightly_pipeline import build_steps

        steps = build_steps()
    except Exception as error:
        return [f"无法构建流水线步骤: {type(error).__name__}: {error}"]
    subparsers = [
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    ]
    known = set(subparsers[0].choices) if subparsers else set()
    for step in steps:
        command = step.arguments[0]
        if command not in known:
            problems.append(f"流水线步骤「{step.name}」使用了未注册命令 {command}")
        elif command in PIPELINE_COMMAND_MODULES:
            continue
    return problems


# 2026-11-18 事故：迁移 114 的款号归位依赖「同步代码里调用
# mdm.apply_sku_style_overrides()」。钩子写进了代码但那个 release 没带上，
# 于是 11-18 两班同步把 4,841 条归位全部按领星来源值冲回，而流水线全程 success。
# 这条检查把它变成发布期可发现的问题：
#   * 表存在且有启用行  且  代码里没有钩子  → FAIL（漏发布）
#   * 钩子在但覆盖没生效（如刚被上一班冲回）→ 只告警，不阻塞发布，
#     否则「代码没发布 → 数据被冲回 → selfcheck 失败 → 永远发布不了」会死锁。
SKU_OVERRIDE_HOOK = "apply_sku_style_overrides"


def _selfcheck_sku_override_hook(*, source_path: Path | None = None) -> list[str]:
    """静态检查：覆盖表有启用行时，同步代码必须带 re-point 钩子。"""
    table_exists = False
    enabled_rows = 0
    try:
        with database_connection(profile="sync") as connection:
            found = connection.execute(
                "SELECT to_regclass('mdm.sku_style_override')::text"
            ).fetchone()
            table_exists = bool(found and found[0])
            if table_exists:
                enabled_rows = connection.execute(
                    "SELECT count(*) FROM mdm.sku_style_override WHERE enabled"
                ).fetchone()[0]
    except SystemExit as error:
        return [f"数据库配置缺失: {error}"]
    except Exception as error:
        return [f"数据库不可用: {type(error).__name__}: {error}"]
    if not table_exists or not enabled_rows:
        return []
    source_path = source_path or (
        Path(__file__).resolve().parent / "sync_lingxing_catalog.py"
    )
    try:
        source = source_path.read_text(encoding="utf-8")
    except OSError as error:
        return [f"无法读取 {source_path.name}: {error}"]
    if SKU_OVERRIDE_HOOK not in source:
        return [
            f"mdm.sku_style_override 有 {enabled_rows} 条启用覆盖，但 "
            f"sync_lingxing_catalog.py 里没有 {SKU_OVERRIDE_HOOK}() 钩子；"
            "本班会按领星来源值把款号归位冲回"
        ]
    return []


def _sku_override_status() -> tuple[int, int]:
    """返回 (启用覆盖数, 已应用数)；表不存在时返回 (0, 0)。"""
    try:
        with database_connection(profile="sync") as connection:
            found = connection.execute(
                "SELECT to_regclass('mdm.sku_style_override')::text"
            ).fetchone()
            if not found or not found[0]:
                return (0, 0)
            row = connection.execute(
                """
                SELECT count(*) FILTER (WHERE o.enabled),
                       count(*) FILTER (
                           WHERE o.enabled AND ps.product_style_id = st.product_style_id
                       )
                FROM mdm.sku_style_override AS o
                LEFT JOIN mdm.product_sku AS ps ON ps.business_sku = o.business_sku
                LEFT JOIN mdm.product_style AS st ON st.style_code = o.canonical_style_code
                """
            ).fetchone()
            return (int(row[0] or 0), int(row[1] or 0))
    except Exception:
        return (0, 0)


def _selfcheck_database() -> list[str]:
    """连库并逐个检查关键表存在。"""
    problems: list[str] = []
    try:
        with database_connection(profile="sync") as connection:
            for table in SELFCHECK_TABLES:
                found = connection.execute(
                    "SELECT to_regclass(%s)::text", (table,)
                ).fetchone()
                if not found or found[0] is None:
                    problems.append(f"缺少表 {table}（迁移未执行？）")
    except SystemExit as error:  # check_connection 缺配置时用 SystemExit
        return [f"数据库配置缺失: {error}"]
    except Exception as error:
        return [f"数据库不可用: {type(error).__name__}: {error}"]
    return problems


def run_selfcheck(*, skip_database: bool = False) -> int:
    """发布烟测入口：返回 0 表示可以切 current。"""
    parser = build_parser()
    checks: list[tuple[str, list[str]]] = [
        ("流水线依赖模块", _selfcheck_modules()),
        ("流水线命令注册", _selfcheck_pipeline_commands(parser)),
    ]
    skipped: list[str] = []
    if skip_database:
        skipped.append("数据库与关键表")
        skipped.append("款号覆盖钩子")
    else:
        checks.append(("数据库与关键表", _selfcheck_database()))
        checks.append(("款号覆盖钩子", _selfcheck_sku_override_hook()))
        enabled_rows, applied_rows = _sku_override_status()
        if enabled_rows and applied_rows < enabled_rows:
            print(
                f"[WARN] 款号覆盖: {applied_rows}/{enabled_rows} 已应用，"
                f"{enabled_rows - applied_rows} 条当前是来源款号（发布后首班同步会重新归位）"
            )
    failures = 0
    for name, problems in checks:
        if problems:
            failures += len(problems)
            print(f"[FAIL] {name}:")
            for problem in problems:
                print(f"  - {problem}")
        else:
            print(f"[ OK ] {name}")
    for name in skipped:
        print(f"[SKIP] {name}（--skip-database）")
    if failures:
        print(f"自我检查失败: {failures} 项问题，禁止切换 current", flush=True)
        return 1
    print("自我检查通过，可以切换 current", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="公司数据平台统一任务入口")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("check", help="检查数据库连接")
    selfcheck_parser = subparsers.add_parser(
        "selfcheck",
        help="发布烟测：模块可导入、流水线命令齐全、数据库与关键表可用",
    )
    selfcheck_parser.add_argument(
        "--skip-database",
        action="store_true",
        help="只做静态检查（本机无数据库凭证时使用）",
    )
    subparsers.add_parser("status", help="查看最近同步与快照")
    subparsers.add_parser("audit", help="审计关键字段与数据覆盖")
    subparsers.add_parser("maintenance", help="关闭超时 running 任务")
    usage_report = subparsers.add_parser(
        "usage-report", help="领星接口用量与瓶颈归属报告（只读）"
    )
    usage_report.add_argument("--days", type=int, default=14, help="统计窗口，默认 14 天")
    usage_report.add_argument(
        "--format", choices=("table", "csv"), default="table"
    )
    subparsers.add_parser("notify-test", help="发送飞书运维通知测试")
    subparsers.add_parser("publish-business", help="发布中文物理业务表")
    subparsers.add_parser("audit-business-inventory", help="核对中文业务库存字段映射")
    subparsers.add_parser("publish-business-status", help="刷新中文数据更新状态表")
    freshness = subparsers.add_parser(
        "check-sync-freshness",
        help="守卫：检查各同步任务上次成功距今是否超阈值，断更则失败退出",
    )
    freshness.add_argument(
        "--notify",
        action="store_true",
        help="断更时直接推飞书告警（流水线内由流水线统一告警，无需此参数）",
    )
    freshness.add_argument(
        "--request-budget",
        type=int,
        default=None,
        help=(
            "领星每日请求预算（默认读 LINGXING_DAILY_REQUEST_BUDGET，"
            "未设置时 20000）；近24h 请求数超预算同样令本步失败"
        ),
    )
    feishu_business = subparsers.add_parser(
        "sync-feishu-business-inventory",
        help="将中文业务库存总览同步到五个运营部门飞书表",
    )
    feishu_business.add_argument("--targets-file", type=Path)
    feishu_business.add_argument("--dry-run", action="store_true")
    traffic_parent = subparsers.add_parser(
        "sync-sales-traffic-parent",
        help="同步美国站父ASIN销售与流量报告",
    )
    traffic_parent.add_argument(
        "--days",
        type=int,
        default=SALES_TRAFFIC_PARENT_DEFAULT_DAYS,
        help="回看天数，默认10天",
    )
    traffic_parent.add_argument("--initial", action="store_true", help="首次回溯最近90天")
    traffic_parent.add_argument("--store-name", action="append", help="只同步指定店铺，可重复传入")
    feishu_parent = subparsers.add_parser(
        "sync-feishu-parent-asins",
        help="将运营五部美国站父ASIN日/周报同步到飞书",
    )
    feishu_parent.add_argument("--targets-file", type=Path)
    feishu_parent.add_argument("--dry-run", action="store_true")
    feishu_advertising = subparsers.add_parser(
        "sync-feishu-advertising-parent-asins",
        help="将运营五部美国站父ASIN广告报告同步到飞书",
    )
    feishu_advertising.add_argument("--targets-file", type=Path)
    feishu_advertising.add_argument("--dry-run", action="store_true")
    feishu_fba = subparsers.add_parser(
        "sync-feishu-fba-shipments",
        help="把 FBA 货件已发货量按发货单/MSKU同步到五本独立飞书工作簿",
    )
    feishu_fba.add_argument("--targets-file", type=Path)
    feishu_fba.add_argument("--window-days", type=int, default=14)
    feishu_fba.add_argument(
        "--exclude-statuses", default="CANCELLED,CANCELED,DELETE,DELETED"
    )
    feishu_fba.add_argument("--dry-run", action="store_true")
    feishu_fba.add_argument("--preview-csv", type=Path)
    feishu_fba.add_argument(
        "--rebuild",
        action="store_true",
        help="整表重建：清空后按当前列顺序重写窗口内数据（丢弃窗口外历史行）",
    )
    probe_aba = subparsers.add_parser(
        "probe-aba-search-terms",
        help="探测领星 ABA 搜索词网页接口（登录态、字段、匹配档位）",
    )
    probe_aba.add_argument("--term", default="bathing suit")
    probe_aba.add_argument("--week", help="YYYY-MM-DD，吸附到所在 ABA 周")
    probe_aba.add_argument("--session-file", type=Path)
    probe_aba.add_argument("--modes", default="0,1,2,3")
    aba_sync = subparsers.add_parser(
        "sync-feishu-aba-search-terms",
        help="按词根抓取 ABA 搜索词排名并写入飞书排名表",
    )
    aba_sync.add_argument("--spreadsheet-token")
    aba_sync.add_argument("--session-file", type=Path)
    aba_week = aba_sync.add_mutually_exclusive_group()
    aba_week.add_argument("--report-week", help="YYYY-MM-DD，吸附到所在 ABA 周")
    aba_week.add_argument(
        "--backfill-year",
        type=int,
        help="回填某年全部已结束的 ABA 周（如 2026），第 1 周到最近完整周",
    )
    aba_sync.add_argument(
        "--backfill-from",
        help="回填恢复起点（YYYY-MM-DD）；只能与 --backfill-year 一起使用",
    )
    aba_sync.add_argument(
        "--backfill-until",
        help="回填结束周（YYYY-MM-DD）；只能与 --backfill-year 一起使用",
    )
    aba_sync.add_argument(
        "--target-sheet",
        help="把本次写入指定子表（历史归档用）",
    )
    aba_sync.add_argument(
        "--category",
        default=os.getenv("ABA_SEARCH_TERM_CATEGORY") or None,
        help="只同步“搜索词”子表中该品类的词根（如 泳衣）；默认全部",
    )
    aba_sync.add_argument(
        "--accurate",
        type=int,
        default=int(os.getenv("ABA_SEARCH_TERM_ACCURATE", "3")),
        help="seach_term_accurate 档位，默认3（以探针结果为准）",
    )
    aba_sync.add_argument("--page-size", type=int, default=200)
    aba_sync.add_argument("--force", action="store_true")
    aba_sync.add_argument("--skip-if-complete", action="store_true")
    aba_sync.add_argument(
        "--skip-if-no-roots",
        action="store_true",
        help="词根表为空时正常退出（部门工作簿尚未维护词根）",
    )
    aba_sync.add_argument(
        "--probe-empty",
        action="store_true",
        help="先用大词根探测目标周，未发布时跳过全量抓取（凌晨任务用）",
    )
    aba_sync.add_argument("--dry-run", action="store_true")

    aba_excel = subparsers.add_parser(
        "refresh-aba-excel-workbook",
        help="用最新 ABA 数据刷新飞书上的 aba搜索词.xlsx（Excel 版）",
    )
    aba_excel.add_argument("--spreadsheet-token")
    aba_excel.add_argument("--excel-token")
    aba_excel.add_argument("--verify", action="store_true")

    aba_excel_sync = subparsers.add_parser(
        "sync-aba-excel",
        help="按部门 Excel 直接读写 ABA 搜索词排名（Excel 单文件模式）",
    )
    aba_excel_sync.add_argument("--targets-file", type=Path)
    aba_excel_sync.add_argument("--department", help="只跑指定部门（名称包含匹配）")
    aba_excel_sync.add_argument("--week", help="指定周标签，默认自动取最近已发布周")
    aba_excel_sync.add_argument(
        "--backfill-from",
        help="从该周（如 2026-01-03）开始逐周回补到最近完整周",
    )
    aba_excel_sync.add_argument(
        "--reorder",
        action="store_true",
        help="只把周列按日期重排（最新在最左），不抓取数据",
    )
    aba_excel_sync.add_argument("--force", action="store_true")
    aba_excel_sync.add_argument("--verify", action="store_true")
    aba_excel_sync.add_argument("--dry-run", action="store_true")

    logistics_tracking = subparsers.add_parser(
        "sync-logistics-tracking",
        help="同步飞书物流跟踪多维表到 meta.logistics_tracking_lookup",
    )
    logistics_tracking.add_argument("--dry-run", action="store_true")

    store_departments = subparsers.add_parser(
        "sync-store-departments",
        help="同步「店铺部门归属」多维表到 mdm.store_department / mdm.style_department",
    )
    store_departments.add_argument("--dry-run", action="store_true")
    store_departments.add_argument(
        "--skip-styles", action="store_true", help="只同步店铺归属，不重算款号部门"
    )

    migrate = subparsers.add_parser("migrate", help="执行一个明确指定的向前迁移")
    migrate.add_argument(
        "--allow-rerun",
        action="store_true",
        help="已登记迁移的文件内容变化时仍执行（默认拒绝，见 AGENTS §10）",
    )
    subparsers.add_parser(
        "migrate-status", help="查看迁移台账：已执行/未登记"
    )
    migrate.add_argument("migration", help="迁移编号或 SQL 文件路径，如 020")

    for name, help_text in (
        ("sync-catalog", "同步商品目录链路"),
        ("daily-catalog", "同步商品目录，成功后创建每日快照"),
    ):
        command = subparsers.add_parser(name, help=help_text)
        command.add_argument(
            "--resources",
            type=_parse_resources,
            default=RESOURCE_ORDER,
            help="逗号分隔：stores,spus,products,listings",
        )
        command.add_argument("--max-pages", type=int, help="受控测试的最大页数")
        command.add_argument(
            "--full",
            action="store_true",
            help="忽略增量水位，执行全量对账并在成功后推进水位",
        )

    sales_start, sales_end = default_sales_window()
    sales = subparsers.add_parser("sync-sales", help="同步店铺/子ASIN/MSKU每日销量")
    sales.add_argument("--start-date", default=sales_start.isoformat())
    sales.add_argument("--end-date", default=sales_end.isoformat())
    sales.add_argument("--store-id", type=int, action="append")
    sales.add_argument("--max-pages", type=int)

    profit = subparsers.add_parser(
        "sync-profit", help="同步领星MSKU利润统计到DWD瘦身事实（逐自然日）"
    )
    profit.add_argument("--start-date")
    profit.add_argument("--end-date")
    profit.add_argument(
        "--resume",
        action="store_true",
        help="跳过已有成功 run 的 data_date，适合首次/补数断点续跑",
    )
    profit.add_argument(
        "--max-pages",
        type=int,
        help="受控采样页数；不推进成功断点、不执行质量规则",
    )

    advertising = subparsers.add_parser(
        "sync-advertising",
        help="同步领星Amazon广告活动和MSKU日报",
    )
    advertising.add_argument("--start-date")
    advertising.add_argument("--end-date", help="右边界，不含")
    advertising.add_argument("--reconcile", action="store_true")
    advertising.add_argument("--store-id", type=int, action="append")
    advertising.add_argument("--max-pages", type=int)

    fba = subparsers.add_parser(
        "sync-fba-shipments",
        help="同步领星FBA货件；默认一年创建范围+最近30天修改",
    )
    fba.add_argument(
        "--initial",
        action="store_true",
        help="首次回溯过去365天，不加修改日期过滤",
    )
    fba.add_argument("--start-date", help="货件创建开始日期")
    fba.add_argument("--end-date", help="货件创建截止日期（不含）")
    fba.add_argument("--updated-start-date", help="货件修改开始日期")
    fba.add_argument("--updated-end-date", help="货件修改截止日期（不含）")
    fba.add_argument("--store-id", type=int, action="append")
    fba.add_argument("--shipment-id", action="append")
    fba.add_argument("--shipment-status", action="append")
    fba.add_argument("--max-pages", type=int)
    fba.add_argument("--skip-readiness-check", action="store_true")

    inbound = subparsers.add_parser(
        "sync-inbound-shipments",
        help="同步领星发货单/系统TO及关联FBA号；默认最近4个月",
    )
    inbound.add_argument("--start-date")
    inbound.add_argument("--end-date")
    inbound.add_argument("--max-pages", type=int)

    purchase = subparsers.add_parser(
        "sync-purchase",
        help="同步领星采购单/采购计划/收货单/入库单/退货单；默认一年创建范围+最近30天更新",
    )
    purchase.add_argument(
        "--initial",
        action="store_true",
        help="首次回溯过去365天，不加更新日期过滤",
    )
    purchase.add_argument("--orders-only", action="store_true", help="仅同步采购单")
    purchase.add_argument("--plans-only", action="store_true", help="仅同步采购计划")
    purchase.add_argument("--receipts-only", action="store_true", help="仅同步收货单")
    purchase.add_argument("--inbound-only", action="store_true", help="仅同步入库单")
    purchase.add_argument("--qc-only", action="store_true", help="仅同步质检单")
    purchase.add_argument("--return-only", action="store_true", help="仅同步采购退货单")
    purchase.add_argument("--start-date", help="创建开始日期")
    purchase.add_argument("--end-date", help="创建截止日期（含）")
    purchase.add_argument("--updated-start-date", help="更新开始日期")
    purchase.add_argument("--updated-end-date", help="更新截止日期（含）")
    purchase.add_argument("--order-sn", action="append", help="指定采购单号")
    purchase.add_argument("--max-pages", type=int)
    purchase.add_argument(
        "--update-lookback-days",
        type=int,
        help=(
            "按更新时间回看的天数（默认 30）。高频 timer 用小区间："
            "收货/入库单 30 天内绝大多数记录不会变，而接口按更新窗口翻页，"
            "窗口越小请求越少"
        ),
    )

    supplier_shipments = subparsers.add_parser(
        "sync-supplier-shipments",
        help="从 company_bots 增量同步供应商送货单到 company_data",
    )
    supplier_shipments.add_argument("--overlap-minutes", type=int, default=10)
    supplier_shipments.add_argument("--batch-size", type=int, default=500)
    supplier_shipments.add_argument(
        "--full",
        action="store_true",
        help="忽略增量水位，全量核对送货单（用于历史状态/日期回填）",
    )

    reconcile_shipments = subparsers.add_parser(
        "reconcile-supplier-shipments",
        help="对账 company_bots 源库已删除的供应商送货单（默认 dry-run）",
    )
    reconcile_shipments.add_argument(
        "--apply",
        action="store_true",
        help="写入软删标记；默认只读预演",
    )
    reconcile_shipments.add_argument(
        "--allow-mass-delete",
        action="store_true",
        help="源库缺失比例超过阈值时仍允许写入（确认源库导出完整后使用）",
    )
    reconcile_shipments.add_argument(
        "--max-delete-ratio",
        type=float,
        default=0.25,
        help="单次软删占比上限（默认 0.25）",
    )
    reconcile_shipments.add_argument(
        "--target-profile",
        default="sync",
        choices=("sync", "all"),
        help="数仓连接身份：sync（生产写入）/ all（只读预演）",
    )
    reconcile_shipments.add_argument(
        "--limit",
        type=int,
        default=0,
        help="明细最多打印多少行，0 = 全部",
    )
    reconcile_shipments.add_argument(
        "--json",
        action="store_true",
        help="输出机器可读 JSON（含完整明细）",
    )

    group_ledger = subparsers.add_parser(
        "sync-group-ledger",
        help="从 company_bots 增量同步群台账订单日快照到 company_data",
    )
    group_ledger.add_argument(
        "--start-date",
        help="回填起始快照日期（含，YYYY-MM-DD）；指定后忽略增量水位",
    )
    group_ledger.add_argument(
        "--end-date",
        help="回填截止快照日期（含，YYYY-MM-DD）；默认到最新",
    )

    finish_reminders = subparsers.add_parser(
        "sync-finish-reminders",
        help=(
            "从 company_bots 全量镜像采购交期提醒任务到 company_data"
            "（群卡/跟单卡/主管卡进度与闭环结果，按 id upsert）"
        ),
    )
    finish_reminders.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="executemany 每批行数（默认 500）",
    )

    people = subparsers.add_parser(
        "sync-people",
        help="同步领星账号和Listing运营负责人历史",
    )
    people.add_argument(
        "--backfill-owner-history",
        action="store_true",
        help="首次上线时从ODS回建负责人观察历史，仅允许执行一次",
    )

    returns = subparsers.add_parser(
        "sync-returns",
        help="同步FBA订单商品和退货事件",
    )
    returns.add_argument(
        "--resources",
        type=_parse_return_resources,
        default=(ORDER_RESOURCE, RETURN_RESOURCE),
        help="逗号分隔：fba_order_item,fba_return",
    )
    returns.add_argument("--initial", action="store_true")
    returns.add_argument("--reconcile", action="store_true")
    returns.add_argument("--start-date")
    returns.add_argument("--end-date")
    returns.add_argument("--store-id", type=int, action="append")
    returns.add_argument("--max-pages", type=int)
    returns.add_argument("--skip-readiness-check", action="store_true")
    returns.add_argument("--checkpoint-shadow", action="store_true")
    returns.add_argument("--no-checkpoint", action="store_true")

    voc = subparsers.add_parser(
        "sync-voc",
        help="同步领星买家之声并生成每日NCX快照",
    )
    voc.add_argument("--snapshot-date", help="快照日期 YYYY-MM-DD")
    voc.add_argument("--store-id", type=int, action="append")
    voc.add_argument("--max-pages", type=int)
    voc.add_argument("--skip-readiness-check", action="store_true")

    inventory = subparsers.add_parser(
        "sync-inventory",
        help="同步领星本地/海外仓与FBA库存当前状态",
    )
    inventory.add_argument("--max-pages", type=int, help="受控测试页数；不完整时不发布")

    supplier = subparsers.add_parser(
        "sync-supplier",
        help="同步领星供应商列表到 DWD 维度（银行账户类信息隔离在受限子表）",
    )
    supplier.add_argument("--max-pages", type=int, help="受控测试页数")

    # 卖家精灵不是主流水线依赖，分支执行时才 import 模块；解析参数不触碰可选模块。
    sellersprite = subparsers.add_parser(
        "sync-sellersprite-market",
        help="同步卖家精灵外部类目趋势与竞品情报（不重复采集自家经营事实）",
    )
    sellersprite.add_argument(
        "--mode", choices=("discover", "monthly", "all"), default="monthly"
    )
    sellersprite.add_argument("--month", help="报告月份 YYYYMM；默认上一个自然月")
    sellersprite.add_argument("--top-parents", type=int, default=200)
    sellersprite.add_argument("--refresh-categories", action="store_true")
    sellersprite.add_argument("--max-nodes", type=int, default=45)
    sellersprite.add_argument("--direct-parents", type=int, default=200)
    sellersprite.add_argument("--deep-competitors", type=int, default=240)
    sellersprite.add_argument(
        "--monthly-budget", type=int,
        default=int(os.getenv("SELLERSPRITE_MONTHLY_BUDGET", "4000")),
    )
    sellersprite.add_argument(
        "--protected-reserve", type=int,
        default=int(os.getenv("SELLERSPRITE_PROTECTED_RESERVE", "200")),
    )
    sellersprite.add_argument(
        "--max-requests", type=int,
        default=int(os.getenv("SELLERSPRITE_MAX_REQUESTS_PER_RUN", "1800")),
    )
    sellersprite.add_argument(
        "--interval-seconds", type=float,
        default=float(os.getenv("SELLERSPRITE_MIN_INTERVAL", "1.55")),
    )
    sellersprite.add_argument("--dry-run", action="store_true")

    own_reviews = subparsers.add_parser(
        "sync-sellersprite-own-reviews",
        help="卖家精灵补充自家父ASIN近期评论（只到父ASIN维度，不并入领星Review）",
    )
    own_reviews.add_argument("--month", help="报告月份 YYYYMM；默认上一个自然月")
    own_reviews.add_argument(
        "--marketplace", choices=("US", "UK"), default="US",
        help="站点：US（默认）或 UK",
    )
    own_reviews.add_argument(
        "--max-parents",
        "--parents",
        dest="max_parents",
        type=int,
        default=None,
        help="最多抓取的父ASIN数；默认按剩余额度动态取，上限 40",
    )
    own_reviews.add_argument("--days", type=int, default=None, help="回看天数，默认 90")
    own_reviews.add_argument("--since", help="回看起始日 YYYY-MM-DD；与 --days 二选一")
    own_reviews.add_argument(
        "--max-pages-per-parent", type=int, default=10,
        help="单个父ASIN最多翻页数，默认 10",
    )
    own_reviews.add_argument(
        "--monthly-budget", type=int,
        default=int(os.getenv("SELLERSPRITE_MONTHLY_BUDGET", "4000")),
    )
    own_reviews.add_argument(
        "--protected-reserve", type=int,
        default=int(os.getenv("SELLERSPRITE_PROTECTED_RESERVE", "200")),
    )
    own_reviews.add_argument(
        "--max-requests", type=int,
        default=int(
            os.getenv("SELLERSPRITE_OWN_REVIEWS_MAX_REQUESTS_PER_RUN", "500")
        ),
    )
    own_reviews.add_argument(
        "--interval-seconds", type=float,
        default=float(os.getenv("SELLERSPRITE_MIN_INTERVAL", "1.55")),
    )
    own_reviews.add_argument("--dry-run", action="store_true")

    own_reviews_daily = subparsers.add_parser(
        "sync-sellersprite-own-reviews-daily",
        help="卖家精灵自家父ASIN评论每日同步（按跟踪清单，逐日状态与配额门禁）",
    )
    from sync_sellersprite_own_reviews_daily import add_arguments as add_daily_review_args

    add_daily_review_args(own_reviews_daily)

    own_reviews_backfill = subparsers.add_parser(
        "backfill-sellersprite-own-review-dates",
        help="从已落库 payload 回填卖家精灵自家评论日期派生列（不调接口）",
    )
    own_reviews_backfill.add_argument("--marketplace", choices=("US", "UK"))
    own_reviews_backfill.add_argument("--batch-size", type=int, default=500)
    own_reviews_backfill.add_argument("--limit", type=int, default=None)
    own_reviews_backfill.add_argument("--dry-run", action="store_true")

    own_reviews_targets = subparsers.add_parser(
        "sellersprite-own-review-targets",
        help="维护卖家精灵自家父ASIN评论跟踪清单（只读写数据库）",
    )
    target_action = own_reviews_targets.add_mutually_exclusive_group()
    target_action.add_argument("--list", action="store_true")
    target_action.add_argument("--add", action="store_true")
    target_action.add_argument("--enable", action="store_true")
    target_action.add_argument("--disable", action="store_true")
    target_action.add_argument("--import-candidates", action="store_true")
    own_reviews_targets.add_argument("--marketplace", choices=("US", "UK"), default="US")
    own_reviews_targets.add_argument("--parent-asin")
    own_reviews_targets.add_argument("--effective-from")
    own_reviews_targets.add_argument("--source", default="manual")
    own_reviews_targets.add_argument("--note")
    own_reviews_targets.add_argument("--limit", type=int, default=100)
    own_reviews_targets.add_argument("--all", action="store_true")
    own_reviews_targets.add_argument("--updated-by")
    own_reviews_targets.add_argument("--dry-run", action="store_true")

    generate_low_star_alerts = subparsers.add_parser(
        "generate-sellersprite-low-star-alerts",
        help="生成新品低星评论提醒待发清单（只写库，不发送消息）",
    )
    from generate_sellersprite_low_star_alerts import (
        add_arguments as add_low_star_alert_args,
    )

    add_low_star_alert_args(generate_low_star_alerts)

    manage_low_star_alerts = subparsers.add_parser(
        "manage-sellersprite-low-star-alerts",
        help="维护低星提醒的运营主管映射与站点生效日（只读写数据库）",
    )
    from manage_sellersprite_low_star_alerts import (
        add_arguments as add_manage_low_star_args,
    )

    add_manage_low_star_args(manage_low_star_alerts)

    reviews = subparsers.add_parser(
        "sync-reviews",
        help="同步Amazon商品Review明细",
    )
    reviews.add_argument("--initial", action="store_true")
    reviews.add_argument("--reconcile", action="store_true")
    reviews.add_argument("--start-date")
    reviews.add_argument("--end-date")
    reviews.add_argument(
        "--date-field",
        choices=("review_time", "create_time", "last_update_time"),
    )
    reviews.add_argument("--store-id", type=int, action="append")
    reviews.add_argument("--max-pages", type=int)
    reviews.add_argument("--checkpoint-shadow", action="store_true")
    reviews.add_argument("--no-checkpoint", action="store_true")

    snapshot = subparsers.add_parser("snapshot", help="创建每日快照")
    snapshot.add_argument(
        "--if-exists",
        choices=("skip", "replace", "fail"),
        default="skip",
    )
    snapshot.add_argument("--date", help="快照日期 (YYYY-MM-DD)，默认上海当天")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "check":
        with database_connection(profile="sync") as connection:
            database, user, now = connection.execute(
                "SELECT current_database(), current_user, now()"
            ).fetchone()
        print(f"Connection OK: database={database}, user={user}, time={now}")
    elif args.command == "selfcheck":
        raise SystemExit(
            run_selfcheck(skip_database=args.skip_database)
        )
    elif args.command == "status":
        show_status()
    elif args.command == "audit":
        if not audit_platform():
            raise SystemExit(1)
    elif args.command == "maintenance":
        print(f"已关闭超时 running 任务: {close_stale_runs()}")
    elif args.command == "usage-report":
        import sys

        from lingxing_usage_report import main as usage_report_main

        sys.argv = [
            "lingxing_usage_report",
            "--days",
            str(args.days),
            "--format",
            args.format,
        ]
        raise SystemExit(usage_report_main())
    elif args.command == "notify-test":
        send_ops_notification(
            "测试",
            "运维通知连通性测试",
            "公司数据平台统一任务入口配置有效。",
            required=True,
        )
    elif args.command == "publish-business":
        result = publish_business_data()
        print("中文业务层发布成功")
        print(f"商品销售库存总览_rows={result['rows']}")
        print(f"销量统计日期={result['sales_date']}")
        print(f"业务报告（父ASIN）_rows={result['daily']['rows']}")
        print(f"运营日报最新日期={result['daily']['max_date']}")
        print(f"广告报告（父ASIN）_rows={result['advertising']['rows']}")
        print(f"广告报告最新日期={result['advertising']['max_date']}")
        print(f"数据更新状态_rows={result['status_rows']}")
    elif args.command == "audit-business-inventory":
        if not audit_business_inventory_mapping():
            raise SystemExit(1)
    elif args.command == "publish-business-status":
        print(f"数据更新状态_rows={refresh_business_status()}")
    elif args.command == "check-sync-freshness":
        results = run_freshness_guard(notify=args.notify)
        # 已知上游停采（登记了到期日）只打印不失败，避免每天两次刷同一条告警；
        # 到期后自动恢复为正常断更并让流水线失败告警。
        budget_ok, budget_report = check_request_budget(
            budget=args.request_budget
        )
        print(budget_report, flush=True)
        if any(result.is_blocking for result in results) or not budget_ok:
            raise SystemExit(1)
    elif args.command == "sync-feishu-business-inventory":
        targets_file = args.targets_file or (
            Path(os.environ[FEISHU_BUSINESS_TARGETS_ENV])
            if os.getenv(FEISHU_BUSINESS_TARGETS_ENV)
            else None
        )
        if targets_file is None:
            raise SystemExit(
                f"缺少 --targets-file 或 {FEISHU_BUSINESS_TARGETS_ENV}"
            )
        targets = json.loads(targets_file.read_text(encoding="utf-8"))
        result = sync_feishu_business_inventory(
            targets,
            dry_run=args.dry_run,
        )
        print(
            "五部门飞书库存表同步完成: "
            f"departments={result['departments']}, "
            f"rows={result['published_rows']}"
        )
    elif args.command == "sync-sales-traffic-parent":
        result = asyncio.run(
            sync_sales_traffic_parent(
                days=args.days,
                initial=args.initial,
                store_names=tuple(args.store_name) if args.store_name else None,
            )
        )
        print(
            "美国站父ASIN销售与流量报告同步成功: "
            f"stores={result['stores']}, report_rows={result['report_rows']}, "
            f"stored_rows={result['stored_rows']}, days={result['days']}"
        )
    elif args.command == "sync-feishu-parent-asins":
        targets_file = args.targets_file or (
            Path(os.environ[FEISHU_BUSINESS_TARGETS_ENV])
            if os.getenv(FEISHU_BUSINESS_TARGETS_ENV)
            else None
        )
        if targets_file is None:
            raise SystemExit(
                f"缺少 --targets-file 或 {FEISHU_BUSINESS_TARGETS_ENV}"
            )
        targets = json.loads(targets_file.read_text(encoding="utf-8"))
        daily_result = sync_feishu_parent_asin_operations_daily(
            targets, dry_run=args.dry_run,
        )
        weekly_result = sync_feishu_parent_asin_operations_weekly(
            targets, dry_run=args.dry_run,
        )
        print(
            "运营五部父ASIN日/周报飞书同步完成: "
            f"daily_rows={daily_result['published_rows']}, "
            f"weekly_rows={weekly_result['published_rows']}, "
            f"dry_run={daily_result['dry_run']}"
        )
    elif args.command == "sync-feishu-advertising-parent-asins":
        targets_file = args.targets_file or (
            Path(os.environ[FEISHU_BUSINESS_TARGETS_ENV])
            if os.getenv(FEISHU_BUSINESS_TARGETS_ENV)
            else None
        )
        if targets_file is None:
            raise SystemExit(
                f"缺少 --targets-file 或 {FEISHU_BUSINESS_TARGETS_ENV}"
            )
        targets = json.loads(targets_file.read_text(encoding="utf-8"))
        result = sync_feishu_advertising_parent_asin_report(
            targets, dry_run=args.dry_run,
        )
        print(
            "运营五部父ASIN广告报告飞书同步完成: "
            f"rows={result['published_rows']}, dry_run={result['dry_run']}"
        )
    elif args.command == "sync-feishu-fba-shipments":
        targets_file = args.targets_file
        if targets_file is None:
            env_path = os.getenv(FEISHU_FBA_TARGETS_ENV)
            targets_file = Path(env_path) if env_path else FEISHU_FBA_DEFAULT_TARGETS
        if not targets_file.exists():
            raise SystemExit(
                f"缺少飞书目标配置: {targets_file}（可用 --targets-file 或 "
                f"{FEISHU_FBA_TARGETS_ENV}）"
            )
        targets = json.loads(targets_file.read_text(encoding="utf-8"))
        result = sync_feishu_fba_shipments(
            targets,
            window_days=args.window_days,
            excluded_statuses=tuple(
                item.strip().upper()
                for item in args.exclude_statuses.split(",")
                if item.strip()
            ),
            dry_run=args.dry_run,
            preview_csv=args.preview_csv,
            rebuild=getattr(args, "rebuild", False),
        )
        print(
            "五部门FBA发货飞书表同步完成: "
            f"departments={result['departments']}, new_rows={result['new_rows']}, "
            f"updated={result['rows_to_update']}, dry_run={result['dry_run']}"
        )
    elif args.command == "probe-aba-search-terms":
        from lingxing_ads_web import (
            AbaAuthError,
            AbaSessionError,
            probe_aba_search_terms,
        )

        try:
            probe_aba_search_terms(
                term=args.term,
                report_week=args.week,
                session_file=args.session_file,
                modes=args.modes,
            )
        except (AbaSessionError, AbaAuthError) as error:
            raise SystemExit(str(error))
    elif args.command == "sync-feishu-aba-search-terms":
        from lingxing_ads_web import AbaAuthError, AbaSessionError
        from sync_feishu_aba_search_terms import (
            AbaSyncError,
            SPREADSHEET_TOKEN_ENV as FEISHU_ABA_SEARCH_TERMS_ENV,
            sync_feishu_aba_search_terms,
        )

        token = args.spreadsheet_token or os.getenv(FEISHU_ABA_SEARCH_TERMS_ENV)
        if not token:
            raise SystemExit(
                f"缺少 --spreadsheet-token 或 {FEISHU_ABA_SEARCH_TERMS_ENV}"
            )
        try:
            result = sync_feishu_aba_search_terms(
                spreadsheet_token=token,
                session_file=args.session_file,
                report_week=args.report_week,
                backfill_year=args.backfill_year,
                backfill_from=args.backfill_from,
                backfill_until=args.backfill_until,
                category=args.category,
                target_sheet=args.target_sheet,
                accurate=args.accurate,
                page_size=args.page_size,
                force=args.force,
                skip_if_complete=args.skip_if_complete,
                skip_if_no_roots=args.skip_if_no_roots,
                probe_empty=args.probe_empty,
                dry_run=args.dry_run,
            )
        except (AbaSessionError, AbaAuthError, AbaSyncError) as error:
            raise SystemExit(str(error))
        if result.get("reason") == "no_roots":
            print(f"ABA 搜索词排名同步跳过: {token} 的“搜索词”表没有词根")
        elif "backfill_year" in result:
            print(
                f"ABA 搜索词排名回填完成: year={result['backfill_year']}, "
                f"weeks={result['weeks']}, written={result['written_weeks']}, "
                f"skipped={result['skipped_weeks']}, "
                f"new_terms={result['new_terms_total']}, "
                f"failed={len(result['failed_weeks'])}, "
                f"empty={len(result['empty_weeks'])}"
            )
            if result["failed_weeks"]:
                print(
                    "失败周: "
                    + ", ".join(
                        f"{item['week']}({item['error']})"
                        for item in result["failed_weeks"]
                    )
                )
        else:
            print(
                "ABA 搜索词排名飞书同步完成: "
                f"week={result['week']}, new={result['new_terms']}, "
                f"updated={result['updated_terms']}, skipped={result.get('skipped', False)}"
            )
    elif args.command == "sync-logistics-tracking":
        from sync_logistics_tracking import sync_logistics_tracking

        result = sync_logistics_tracking(dry_run=args.dry_run)
        print(
            "物流跟踪表同步完成: "
            f"records={result['records']}, classified={result['classified']}, "
            f"dry_run={result['dry_run']}"
        )
    elif args.command == "sync-store-departments":
        from sync_store_departments import sync_store_departments

        result = sync_store_departments(
            dry_run=args.dry_run, skip_styles=args.skip_styles
        )
        print(
            "店铺部门主数据同步完成: "
            f"stores={result['stores']}, confirmed={result['confirmed']}, "
            f"styles={result.get('computed_styles')}, "
            f"multi_department_styles={result.get('multi_department_styles')}, "
            f"dry_run={args.dry_run}"
        )
    elif args.command == "sync-aba-excel":
        from sync_aba_excel_workbook import main as sync_aba_excel_main

        argv = []
        if args.targets_file:
            argv += ["--targets-file", str(args.targets_file)]
        if args.department:
            argv += ["--department", args.department]
        if args.week:
            argv += ["--week", args.week]
        if getattr(args, "backfill_from", None):
            argv += ["--backfill-from", args.backfill_from]
        if getattr(args, "reorder", False):
            argv += ["--reorder"]
        if args.force:
            argv += ["--force"]
        if args.verify:
            argv += ["--verify"]
        if args.dry_run:
            argv += ["--dry-run"]
        code = sync_aba_excel_main(argv)
        if code:
            raise SystemExit(code)
        return
    elif args.command == "refresh-aba-excel-workbook":
        from refresh_aba_excel_workbook import (
            RefreshError,
            refresh_aba_excel_workbook,
        )

        try:
            result = refresh_aba_excel_workbook(
                spreadsheet_token=args.spreadsheet_token,
                excel_token=args.excel_token,
                verify=args.verify,
            )
        except RefreshError as error:
            raise SystemExit(str(error))
        print(
            "ABA Excel 工作簿刷新完成: "
            f"sheets={result['sheets']}, "
            f"weeks_added={result['dress']['weeks_added']}, "
            f"new_terms={result['dress']['new_terms']}, "
            f"size={result['size_bytes']}"
        )
    elif args.command == "migrate":
        run_migration(args.migration, allow_rerun=args.allow_rerun)
    elif args.command == "migrate-status":
        show_migration_status()
    elif args.command == "sync-catalog":
        run_catalog(args.resources, args.max_pages, full=args.full)
    elif args.command == "daily-catalog":
        run_daily(args.resources, args.max_pages, full=args.full)
    elif args.command == "sync-sales":
        run_sales(
            date.fromisoformat(args.start_date),
            date.fromisoformat(args.end_date),
            store_ids=tuple(args.store_id) if args.store_id else None,
            max_pages=args.max_pages,
        )
    elif args.command == "sync-profit":
        if bool(args.start_date) != bool(args.end_date):
            raise SystemExit(
                "--start-date and --end-date must be provided together"
            )
        if args.start_date:
            profit_start = date.fromisoformat(args.start_date)
            profit_end = date.fromisoformat(args.end_date)
        else:
            profit_start, profit_end = default_profit_window()
        run_profit(
            profit_start,
            profit_end,
            resume=args.resume,
            max_pages=args.max_pages,
        )
    elif args.command == "sync-advertising":
        if bool(args.start_date) != bool(args.end_date):
            raise SystemExit(
                "--start-date and --end-date must be provided together"
            )
        ad_start, ad_end = (
            (
                date.fromisoformat(args.start_date),
                date.fromisoformat(args.end_date),
            )
            if args.start_date
            else default_advertising_window(reconcile=args.reconcile)
        )
        run_advertising(
            ad_start,
            ad_end,
            store_ids=tuple(args.store_id) if args.store_id else None,
            max_pages=args.max_pages,
        )
    elif args.command == "sync-fba-shipments":
        if args.initial:
            default_start, default_end = default_fba_initial_window()
            default_updated_start = None
            default_updated_end = None
        else:
            (
                default_start,
                default_end,
                default_updated_start,
                default_updated_end,
            ) = default_fba_daily_windows()
        run_fba_shipments(
            (
                date.fromisoformat(args.start_date)
                if args.start_date
                else default_start
            ),
            (
                date.fromisoformat(args.end_date)
                if args.end_date
                else default_end
            ),
            updated_start_date=(
                date.fromisoformat(args.updated_start_date)
                if args.updated_start_date
                else default_updated_start
            ),
            updated_end_date=(
                date.fromisoformat(args.updated_end_date)
                if args.updated_end_date
                else default_updated_end
            ),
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
            enforce_readiness=not args.skip_readiness_check,
        )
    elif args.command == "sync-inbound-shipments":
        default_start, default_end = default_inbound_shipment_window()
        run_inbound_shipments(
            date.fromisoformat(args.start_date) if args.start_date else default_start,
            date.fromisoformat(args.end_date) if args.end_date else default_end,
            max_pages=args.max_pages,
        )
    elif args.command == "sync-purchase":
        if args.initial:
            default_start, default_end = default_purchase_initial_window()
            default_updated_start = None
            default_updated_end = None
        else:
            (
                default_start,
                default_end,
                default_updated_start,
                default_updated_end,
            ) = default_purchase_daily_windows(
                update_lookback_days=args.update_lookback_days
            )
        run_purchase(
            (
                date.fromisoformat(args.start_date)
                if args.start_date
                else default_start
            ),
            (
                date.fromisoformat(args.end_date)
                if args.end_date
                else default_end
            ),
            updated_start_date=(
                date.fromisoformat(args.updated_start_date)
                if args.updated_start_date
                else default_updated_start
            ),
            updated_end_date=(
                date.fromisoformat(args.updated_end_date)
                if args.updated_end_date
                else default_updated_end
            ),
            orders_only=args.orders_only,
            plans_only=args.plans_only,
            receipts_only=args.receipts_only,
            inbound_only=args.inbound_only,
            qc_only=args.qc_only,
            return_only=args.return_only,
            order_sns=tuple(args.order_sn) if args.order_sn else None,
            max_pages=args.max_pages,
        )
    elif args.command == "sync-supplier-shipments":
        with task_lock("supplier-shipments"):
            result = sync_supplier_shipments(
                overlap_minutes=args.overlap_minutes,
                batch_size=args.batch_size,
                full=args.full,
            )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    elif args.command == "reconcile-supplier-shipments":
        argv = [
            "--target-profile", args.target_profile,
            "--max-delete-ratio", str(args.max_delete_ratio),
            "--limit", str(args.limit),
        ]
        if args.apply:
            argv.append("--apply")
        if args.allow_mass_delete:
            argv.append("--allow-mass-delete")
        if args.json:
            argv.append("--json")
        with task_lock("supplier-shipments"):
            raise SystemExit(reconcile_supplier_shipments_main(argv))
    elif args.command == "sync-group-ledger":
        with task_lock("group-ledger"):
            result = sync_group_ledger(
                start_date=(
                    date.fromisoformat(args.start_date)
                    if args.start_date else None
                ),
                end_date=(
                    date.fromisoformat(args.end_date)
                    if args.end_date else None
                ),
            )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    elif args.command == "sync-finish-reminders":
        with task_lock("finish-reminders"):
            result = sync_finish_reminders(batch_size=args.batch_size)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    elif args.command == "sync-people":
        run_people(backfill_owner_history=args.backfill_owner_history)
    elif args.command == "sync-returns":
        if args.initial and args.reconcile:
            raise SystemExit("--initial and --reconcile cannot be combined")
        if bool(args.start_date) != bool(args.end_date):
            raise SystemExit(
                "--start-date and --end-date must be provided together"
            )
        run_returns(
            args.resources,
            initial=args.initial,
            start_date=(
                date.fromisoformat(args.start_date)
                if args.start_date
                else None
            ),
            end_date=(
                date.fromisoformat(args.end_date)
                if args.end_date
                else None
            ),
            store_ids=tuple(args.store_id) if args.store_id else None,
            max_pages=args.max_pages,
            enforce_readiness=not args.skip_readiness_check,
            use_checkpoint=(
                not args.no_checkpoint
                and _returns_checkpoint_enabled(args.resources)
            ),
            checkpoint_shadow=args.checkpoint_shadow,
            reconcile=args.reconcile,
        )
    elif args.command == "sync-voc":
        run_voice_of_buyer(
            snapshot_date=(
                date.fromisoformat(args.snapshot_date)
                if args.snapshot_date
                else None
            ),
            store_ids=tuple(args.store_id) if args.store_id else None,
            max_pages=args.max_pages,
            enforce_readiness=not args.skip_readiness_check,
        )
    elif args.command == "sync-supplier":
        result = asyncio.run(sync_suppliers(max_pages=args.max_pages))
        for key, value in result.items():
            print(f"{key}={value}")
        if args.max_pages is None:
            record_quality(("lingxing_supplier",))
    elif args.command == "sync-sellersprite-market":
        from sync_sellersprite_market import run_sync, validate_args

        validate_args(args)
        result = run_sync(args)
        for key, value in result.items():
            print(f"{key}={value}")
    elif args.command == "sync-sellersprite-own-reviews":
        from sync_sellersprite_own_reviews import run_sync, validate_args

        validate_args(args)
        result = run_sync(args)
        for key, value in result.items():
            print(f"{key}={value}")
    elif args.command == "sync-sellersprite-own-reviews-daily":
        from sync_sellersprite_own_reviews_daily import run_daily_sync, validate_args

        validate_args(args)
        result = run_daily_sync(args)
        for key, value in result.items():
            if key in ("targets", "deferred", "plan", "preview_targets"):
                continue
            print(f"{key}={value}")
    elif args.command == "backfill-sellersprite-own-review-dates":
        from backfill_sellersprite_own_review_dates import backfill_review_dates

        with database_connection(profile="sync") as connection:
            result = backfill_review_dates(
                connection,
                batch_size=args.batch_size,
                limit=args.limit,
                marketplace=args.marketplace,
                dry_run=args.dry_run,
            )
        for key, value in result.items():
            print(f"{key}={value}")
    elif args.command == "sellersprite-own-review-targets":
        from manage_sellersprite_own_review_targets import (
            execute,
            print_result,
            validate_args,
        )

        validate_args(args)
        with database_connection(profile="sync") as connection:
            result = execute(args, connection)
        print_result(result)
    elif args.command == "generate-sellersprite-low-star-alerts":
        from generate_sellersprite_low_star_alerts import generate_alerts

        with database_connection(profile="sync") as connection:
            result = generate_alerts(
                connection,
                marketplace=None if args.marketplace == "ALL" else args.marketplace,
                dry_run=args.dry_run,
            )
        for key, value in result.items():
            print(f"{key}={value}")
    elif args.command == "manage-sellersprite-low-star-alerts":
        from manage_sellersprite_low_star_alerts import execute as manage_low_star_execute

        with database_connection(profile="sync") as connection:
            result = manage_low_star_execute(args, connection)
        if isinstance(result, dict):
            for key, value in result.items():
                print(f"{key}={value}")
        else:
            for row in result:
                print(row)
    elif args.command == "sync-inventory":
        run_inventory(max_pages=args.max_pages)
    elif args.command == "sync-reviews":
        if args.initial and args.reconcile:
            raise SystemExit("--initial and --reconcile cannot be combined")
        if bool(args.start_date) != bool(args.end_date):
            raise SystemExit(
                "--start-date and --end-date must be provided together"
            )
        if args.start_date:
            review_window = (
                date.fromisoformat(args.start_date),
                date.fromisoformat(args.end_date),
            )
        elif args.initial:
            review_window = default_review_initial_window()
        elif args.reconcile:
            review_window = default_review_reconcile_window()
        else:
            review_window = default_review_update_window()
        run_product_reviews(
            *review_window,
            date_field=args.date_field or (
                "review_time"
                if args.initial or args.reconcile
                else "last_update_time"
            ),
            store_ids=tuple(args.store_id) if args.store_id else None,
            max_pages=args.max_pages,
            use_checkpoint=(
                not args.no_checkpoint
                and _enabled("REVIEW_INCREMENTAL_CHECKPOINT_ENABLED")
                and not args.reconcile
            ),
            checkpoint_shadow=args.checkpoint_shadow,
        )
    elif args.command == "snapshot":
        snapshot_date = (
            datetime.strptime(args.date, "%Y-%m-%d").date()
            if args.date
            else None
        )
        take_snapshot(
            snapshot_date,
            if_exists=args.if_exists,
            profile="sync",
        )


if __name__ == "__main__":
    main()
