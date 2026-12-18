#!/usr/bin/env python3
"""把已通过质量检查的内部事实原子发布到中文物理业务表。"""
from __future__ import annotations

from typing import Any

from check_connection import database_connection
from publish_parent_asin_operations_daily import (
    publish_parent_asin_operations_daily,
)
from publish_advertising_parent_asin_report import (
    publish_advertising_parent_asin_report,
)


BUSINESS_TABLE = '"业务"."商品销售库存总览"'
TEMP_TABLE = 'tmp_商品销售库存总览'

COLUMNS = (
    "店铺", "SKU", "子ASIN", "父ASIN", "国内库存口径", "款号", "花色", "运营（创建人）", "图片",
    "销量统计日期", "今天销量", "近3天销量", "近7天销量",
    "近14天销量", "近30天销量", "历史销量", "未质检", "次品量", "国内库存",
    "可用锁定量", "在途库存", "国内0-15天库龄", "国内16-30天库龄",
    "国内31-90天库龄", "国内91天以上库龄",
    "FBA ASIN", "FBA品名/SKU", "FBA仓库", "FBA MSKU", "FBA负责人", "FBA图片", "FBA FNSKU",
    "FBA总库存", "FBA可用库存", "FBA可售", "FBM可售", "FBA调仓中", "FBA待发货", "FBA预留",
    "FBA待调仓", "FBA计划入库", "FBA标发在途", "FBA实际在途", "FBA入库中", "FBA不可售", "FBA调查中",
    "FBA预警状态", "FBA0-30天库龄", "FBA31-60天库龄", "FBA61-90天库龄", "FBA91-180天库龄",
    "FBA181-270天库龄", "FBA271-330天库龄", "FBA331-365天库龄", "FBA365天以上库龄",
    "数据更新时间", "业务表发布时间",
)

QUOTED_COLUMNS = ", ".join(f'"{column}"' for column in COLUMNS)

POPULATE_SQL = f"""
WITH sales_anchor AS (
    SELECT max(sales_date) AS sales_date
    FROM dws.msku_sales_daily
),
source_freshness AS (
    SELECT
        (SELECT max(finished_at) FROM meta.sync_run
         WHERE job_code = 'lingxing_sales_daily' AND status = 'success') AS sales_updated_at,
        (SELECT max(finished_at) FROM meta.sync_run
         WHERE job_code = 'lingxing_inventory_daily' AND status = 'success') AS inventory_updated_at
),
data_anchor AS (
    SELECT CASE
        WHEN sales_updated_at IS NULL THEN inventory_updated_at
        WHEN inventory_updated_at IS NULL THEN sales_updated_at
        WHEN sales_updated_at >= inventory_updated_at THEN sales_updated_at
        ELSE inventory_updated_at
    END AS data_updated_at
    FROM source_freshness
),
sales AS (
    SELECT
        d.store_id,
        d.product_sku_id,
        COALESCE(d.asin, '') AS child_asin,
        sum(d.units_sold) FILTER (
            WHERE d.sales_date = a.sales_date
        )::bigint AS sales_today,
        sum(d.units_sold) FILTER (
            WHERE d.sales_date >= a.sales_date - 2
        )::bigint AS sales_3d,
        sum(d.units_sold) FILTER (
            WHERE d.sales_date >= a.sales_date - 6
        )::bigint AS sales_7d,
        sum(d.units_sold) FILTER (
            WHERE d.sales_date >= a.sales_date - 13
        )::bigint AS sales_14d,
        sum(d.units_sold)::bigint AS sales_30d
    FROM dws.msku_sales_daily AS d
    CROSS JOIN sales_anchor AS a
    WHERE d.product_sku_id IS NOT NULL
      AND a.sales_date IS NOT NULL
      AND d.sales_date BETWEEN a.sales_date - 29 AND a.sales_date
    GROUP BY d.store_id, d.product_sku_id, COALESCE(d.asin, '')
),
sales_history AS (
    SELECT
        d.store_id,
        d.product_sku_id,
        COALESCE(d.asin, '') AS child_asin,
        sum(COALESCE(d.units_sold, 0))::bigint AS historical_units
    FROM dws.msku_sales_daily AS d
    WHERE d.product_sku_id IS NOT NULL
    GROUP BY d.store_id, d.product_sku_id, COALESCE(d.asin, '')
),
listing_dimension AS (
    SELECT
        cl.store_id,
        cl.product_sku_id,
        COALESCE(NULLIF(cl.asin, ''), '') AS child_asin,
        string_agg(
            DISTINCT NULLIF(cl.parent_asin, ''), '、'
            ORDER BY NULLIF(cl.parent_asin, '')
        ) AS parent_asins,
        COALESCE(
            string_agg(DISTINCT e.full_name, '、' ORDER BY e.full_name),
            max(NULLIF(cl.attributes->'operator_info'->0->>'principal_name', ''))
        ) AS operator_name,
        max(NULLIF(cl.main_image_url, '')) AS image_url,
        sum(COALESCE(cl.fbm_available_qty, 0))::bigint AS fbm_available_qty
    FROM mdm.channel_listing AS cl
    LEFT JOIN mdm.channel_listing_owner_assignment AS oa
      ON oa.channel_listing_id = cl.channel_listing_id
     AND oa.is_current
    LEFT JOIN mdm.employee AS e ON e.employee_id = oa.employee_id
    WHERE cl.product_sku_id IS NOT NULL
      AND COALESCE(cl.status, 'unknown') <> 'deleted'
    GROUP BY cl.store_id, cl.product_sku_id, COALESCE(NULLIF(cl.asin, ''), '')
),
local_inventory AS (
    SELECT
        f.product_sku_id,
        sum(COALESCE(f.product_qc_num, 0))::bigint AS uninspected_qty,
        sum(COALESCE(f.product_bad_num, 0))::bigint AS bad_qty,
        -- 国内库存口径=领星“可用量”，不包含锁定、待检和待到货数量。
        sum(COALESCE(f.product_valid_num, 0))::bigint AS total_qty,
        sum(COALESCE(f.good_lock_num, 0))::bigint AS good_locked_qty,
        sum(
            COALESCE(f.quantity_receive, 0) + COALESCE(f.product_onway, 0)
        )::bigint AS onway_qty,
        sum(COALESCE(age.age_0_15, 0))::bigint AS age_0_15,
        sum(COALESCE(age.age_16_30, 0))::bigint AS age_16_30,
        sum(COALESCE(age.age_31_90, 0))::bigint AS age_31_90,
        sum(COALESCE(age.age_91_plus, 0))::bigint AS age_91_plus
    FROM dwd.fact_local_inventory_current AS f
    JOIN mdm.warehouse AS w ON w.warehouse_id = f.warehouse_id
    LEFT JOIN LATERAL (
        SELECT
            sum(CASE WHEN item->>'name' = '0-15天库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age_0_15,
            sum(CASE WHEN item->>'name' = '16-30天库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age_16_30,
            sum(CASE WHEN item->>'name' = '31-90天库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age_31_90,
            sum(CASE WHEN item->>'name' = '91天以上库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age_91_plus
        FROM jsonb_array_elements(COALESCE(f.stock_age_list, '[]'::jsonb)) AS item
    ) AS age ON true
    WHERE f.product_sku_id IS NOT NULL
      -- 国内业务库存目前只认领星佛山仓。不要用 warehouse_type='local'：
      -- 其他来源/未知仓库后续被识别为 local 时，会把它们误并入国内库存。
      AND w.source_warehouse_id = 7386
    GROUP BY f.product_sku_id
),
fba_inventory AS (
    SELECT
        f.store_id,
        f.product_sku_id,
        COALESCE(f.asin, '') AS child_asin,
        string_agg(DISTINCT NULLIF(f.asin, ''), '、' ORDER BY NULLIF(f.asin, '')) AS fba_asin,
        string_agg(DISTINCT NULLIF(f.wname, ''), '、' ORDER BY NULLIF(f.wname, '')) AS fba_warehouses,
        string_agg(DISTINCT NULLIF(f.msku, ''), '、' ORDER BY NULLIF(f.msku, '')) AS fba_mskus,
        string_agg(DISTINCT NULLIF(f.fnsku, ''), '、' ORDER BY NULLIF(f.fnsku, '')) AS fba_fnskus,
        string_agg(
            DISTINCT NULLIF(concat_ws(E'\\n', NULLIF(f.product_name, ''), NULLIF(f.sku, '')), ''),
            E'\\n---\\n'
        ) AS fba_product_sku,
        max(NULLIF(f.product_image, '')) AS fba_image,
        sum(COALESCE(f.afn_fulfillable_quantity, 0))::bigint AS available_qty,
        sum(COALESCE(f.reserved_fc_processing, 0))::bigint AS transfer_processing_qty,
        sum(COALESCE(f.afn_inbound_working_quantity, 0))::bigint AS inbound_working_qty,
        sum(COALESCE(f.afn_reserved_quantity, 0))::bigint AS reserved_qty,
        sum(COALESCE(f.afn_inbound_shipped_quantity, 0))::bigint AS inbound_shipped_qty,
        sum(COALESCE(f.afn_erp_real_shipped_quantity, 0))::bigint AS actual_onway_qty,
        sum(COALESCE(f.afn_inbound_receiving_quantity, 0))::bigint AS inbound_receiving_qty,
        sum(COALESCE(f.total_fulfillable_quantity, 0))::bigint AS total_stock_qty,
        sum(COALESCE(f.total_fulfillable_quantity, 0) + COALESCE(f.reserved_customerorders, 0))::bigint AS available_stock_qty,
        sum(COALESCE(f.reserved_fc_transfers, 0))::bigint AS pending_transfer_qty,
        sum(COALESCE(f.reserved_customerorders, 0))::bigint AS customer_orders_qty,
        sum(COALESCE(f.afn_unsellable_quantity, 0))::bigint AS unsellable_qty,
        sum(COALESCE(f.afn_researching_quantity, 0))::bigint AS researching_qty,
        sum(COALESCE(f.inv_age_0_to_30_days, 0))::bigint AS age_0_30,
        sum(COALESCE(f.inv_age_31_to_60_days, 0))::bigint AS age_31_60,
        sum(COALESCE(f.inv_age_61_to_90_days, 0))::bigint AS age_61_90,
        sum(COALESCE(f.inv_age_91_to_180_days, 0))::bigint AS age_91_180,
        sum(COALESCE(f.inv_age_181_to_270_days, 0))::bigint AS age_181_270,
        sum(COALESCE(f.inv_age_271_to_330_days, 0))::bigint AS age_271_330,
        sum(COALESCE(f.inv_age_331_to_365_days, 0))::bigint AS age_331_365,
        sum(COALESCE(f.inv_age_365_plus_days, 0))::bigint AS age_365_plus,
        string_agg(DISTINCT NULLIF(f.fba_inventory_level_health_status, ''), '、' ORDER BY NULLIF(f.fba_inventory_level_health_status, '')) AS health_status
    FROM dwd.fact_fba_inventory_current AS f
    WHERE f.store_id IS NOT NULL
      AND f.product_sku_id IS NOT NULL
    GROUP BY f.store_id, f.product_sku_id, COALESCE(f.asin, '')
),
business_keys AS (
    SELECT store_id, product_sku_id, child_asin FROM listing_dimension
    UNION
    SELECT store_id, product_sku_id, child_asin FROM sales
    UNION
    SELECT store_id, product_sku_id, child_asin FROM fba_inventory
)
INSERT INTO {TEMP_TABLE} ({QUOTED_COLUMNS})
SELECT
    s.store_name,
    ps.business_sku,
    k.child_asin,
    ld.parent_asins,
    '公司SKU共享',
    COALESCE(NULLIF(ps.attributes->>'legacy_style_code', ''), pst.style_code),
    COALESCE(NULLIF(ps.attributes->>'legacy_colorway_code', ''), cw.colorway_code),
    ld.operator_name,
    ld.image_url,
    a.sales_date,
    COALESCE(sa.sales_today, 0),
    COALESCE(sa.sales_3d, 0),
    COALESCE(sa.sales_7d, 0),
    COALESCE(sa.sales_14d, 0),
    COALESCE(sa.sales_30d, 0),
    COALESCE(sh.historical_units, 0),
    COALESCE(li.uninspected_qty, 0),
    COALESCE(li.bad_qty, 0),
    COALESCE(li.total_qty, 0),
    COALESCE(li.good_locked_qty, 0),
    COALESCE(li.onway_qty, 0),
    COALESCE(li.age_0_15, 0),
    COALESCE(li.age_16_30, 0),
    COALESCE(li.age_31_90, 0),
    COALESCE(li.age_91_plus, 0),
    fi.fba_asin,
    fi.fba_product_sku,
    fi.fba_warehouses,
    fi.fba_mskus,
    ld.operator_name,
    fi.fba_image,
    fi.fba_fnskus,
    COALESCE(fi.total_stock_qty, 0),
    COALESCE(fi.available_stock_qty, 0),
    COALESCE(fi.available_qty, 0),
    COALESCE(ld.fbm_available_qty, 0),
    COALESCE(fi.transfer_processing_qty, 0),
    COALESCE(fi.customer_orders_qty, 0),
    COALESCE(fi.reserved_qty, 0),
    COALESCE(fi.pending_transfer_qty, 0),
    COALESCE(fi.inbound_working_qty, 0),
    COALESCE(fi.inbound_shipped_qty, 0),
    COALESCE(fi.actual_onway_qty, 0),
    COALESCE(fi.inbound_receiving_qty, 0),
    COALESCE(fi.unsellable_qty, 0),
    COALESCE(fi.researching_qty, 0),
    fi.health_status,
    COALESCE(fi.age_0_30, 0),
    COALESCE(fi.age_31_60, 0),
    COALESCE(fi.age_61_90, 0),
    COALESCE(fi.age_91_180, 0),
    COALESCE(fi.age_181_270, 0),
    COALESCE(fi.age_271_330, 0),
    COALESCE(fi.age_331_365, 0),
    COALESCE(fi.age_365_plus, 0),
    da.data_updated_at,
    now()
FROM business_keys AS k
JOIN mdm.store AS s ON s.store_id = k.store_id
JOIN mdm.product_sku AS ps ON ps.product_sku_id = k.product_sku_id
LEFT JOIN mdm.product_style AS pst
  ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.product_colorway AS cw
  ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN listing_dimension AS ld
  ON ld.store_id = k.store_id
 AND ld.product_sku_id = k.product_sku_id
 AND ld.child_asin = k.child_asin
LEFT JOIN sales AS sa
  ON sa.store_id = k.store_id
 AND sa.product_sku_id = k.product_sku_id
 AND sa.child_asin = k.child_asin
LEFT JOIN sales_history AS sh
  ON sh.store_id = k.store_id
 AND sh.product_sku_id = k.product_sku_id
 AND sh.child_asin = k.child_asin
LEFT JOIN local_inventory AS li ON li.product_sku_id = k.product_sku_id
LEFT JOIN fba_inventory AS fi
  ON fi.store_id = k.store_id
 AND fi.product_sku_id = k.product_sku_id
 AND fi.child_asin = k.child_asin
CROSS JOIN sales_anchor AS a
CROSS JOIN data_anchor AS da
"""

STATUS_MODULES_SQL = """
WITH modules(module_name, job_code, description) AS (
    VALUES
        ('店铺资料', 'lingxing_store', '领星店铺清单'),
        ('SPU/花色资料', 'lingxing_spu', '领星SPU与model'),
        ('产品SKU资料', 'lingxing_product', '领星产品管理SKU'),
        ('Listing资料', 'lingxing_listing', 'Amazon Listing与SKU映射'),
        ('销售日报', 'lingxing_sales_daily', '店铺+子ASIN+MSKU日销量'),
        ('美国站父ASIN业务报告', 'lingxing_sales_traffic_parent', '美国站点+店铺+父ASIN销售与流量报告'),
        ('本地仓库存', 'lingxing_local_inventory', '本地仓当前库存'),
        ('FBA库存', 'lingxing_fba_inventory', 'FBA当前库存与库龄'),
        ('SKU库存日汇总', 'lingxing_inventory_daily', '本地仓+FBA的SKU共享快照'),
        ('货代物流轨迹', 'logistics_shipment', '货代货件与轨迹事件')
),
latest_run AS (
    SELECT m.*, r.status, r.started_at, r.finished_at,
           r.rows_read, r.rows_inserted, r.rows_updated
    FROM modules AS m
    LEFT JOIN LATERAL (
        SELECT status, started_at, finished_at,
               rows_read, rows_inserted, rows_updated
        FROM meta.sync_run
        WHERE job_code = m.job_code
        ORDER BY started_at DESC, sync_run_id DESC
        LIMIT 1
    ) AS r ON true
),
latest_success AS (
    SELECT m.job_code, r.finished_at
    FROM modules AS m
    LEFT JOIN LATERAL (
        SELECT finished_at
        FROM meta.sync_run
        WHERE job_code = m.job_code AND status = 'success'
        ORDER BY finished_at DESC NULLS LAST, sync_run_id DESC
        LIMIT 1
    ) AS r ON true
),
cutoffs AS (
    SELECT
        (SELECT max(sales_date) FROM dws.msku_sales_daily) AS sales_date,
        (SELECT max(snapshot_date) FROM dws.sku_inventory_daily) AS inventory_date,
        (SELECT max(report_date) FROM stg.lingxing_sales_traffic_parent) AS traffic_date
)
INSERT INTO "业务"."数据更新状态" (
    "数据模块", "任务代码", "最近运行状态",
    "最近运行开始时间", "最近运行完成时间", "最近成功时间",
    "读取行数", "新增或变化行数", "数据截至日期", "说明", "状态表更新时间"
)
SELECT
    lr.module_name,
    lr.job_code,
    CASE COALESCE(lr.status, 'missing')
        WHEN 'success' THEN '成功'
        WHEN 'failed' THEN '失败'
        WHEN 'partial' THEN '部分成功'
        WHEN 'running' THEN '运行中'
        ELSE '暂无运行记录'
    END,
    lr.started_at,
    lr.finished_at,
    ls.finished_at,
    COALESCE(lr.rows_read, 0),
    COALESCE(lr.rows_inserted, 0) + COALESCE(lr.rows_updated, 0),
    CASE lr.job_code
        WHEN 'lingxing_sales_daily' THEN c.sales_date
        WHEN 'lingxing_local_inventory' THEN c.inventory_date
        WHEN 'lingxing_fba_inventory' THEN c.inventory_date
        WHEN 'lingxing_inventory_daily' THEN c.inventory_date
        WHEN 'lingxing_sales_traffic_parent' THEN c.traffic_date
        ELSE NULL
    END,
    lr.description,
    now()
FROM latest_run AS lr
JOIN latest_success AS ls USING (job_code)
CROSS JOIN cutoffs AS c
ON CONFLICT ("数据模块") DO UPDATE SET
    "任务代码" = EXCLUDED."任务代码",
    "最近运行状态" = EXCLUDED."最近运行状态",
    "最近运行开始时间" = EXCLUDED."最近运行开始时间",
    "最近运行完成时间" = EXCLUDED."最近运行完成时间",
    "最近成功时间" = EXCLUDED."最近成功时间",
    "读取行数" = EXCLUDED."读取行数",
    "新增或变化行数" = EXCLUDED."新增或变化行数",
    "数据截至日期" = EXCLUDED."数据截至日期",
    "说明" = EXCLUDED."说明",
    "状态表更新时间" = EXCLUDED."状态表更新时间"
"""

BUSINESS_STATUS_SQL = """
WITH current_business AS (
    SELECT count(*) AS row_count,
           max("销量统计日期") AS sales_date,
           max("业务表发布时间") AS published_at
    FROM "业务"."商品销售库存总览"
)
INSERT INTO "业务"."数据更新状态" (
    "数据模块", "任务代码", "最近运行状态",
    "最近运行开始时间", "最近运行完成时间", "最近成功时间",
    "读取行数", "新增或变化行数", "数据截至日期", "说明", "状态表更新时间"
)
SELECT '中文业务表', 'publish-business',
       CASE
           WHEN published_at IS NULL THEN '尚未发布'
           WHEN published_at::date = CURRENT_DATE THEN '成功'
           ELSE '今日未发布'
       END,
       published_at, published_at, published_at,
       row_count, row_count, sales_date,
       '商品销售库存总览的整体事务发布', now()
FROM current_business
ON CONFLICT ("数据模块") DO UPDATE SET
    "最近运行状态" = EXCLUDED."最近运行状态",
    "最近运行开始时间" = EXCLUDED."最近运行开始时间",
    "最近运行完成时间" = EXCLUDED."最近运行完成时间",
    "最近成功时间" = EXCLUDED."最近成功时间",
    "读取行数" = EXCLUDED."读取行数",
    "新增或变化行数" = EXCLUDED."新增或变化行数",
    "数据截至日期" = EXCLUDED."数据截至日期",
    "说明" = EXCLUDED."说明",
    "状态表更新时间" = EXCLUDED."状态表更新时间"
"""


DAILY_STATUS_SQL = """
WITH current_daily AS (
    SELECT count(*) AS row_count,
           max("日期") AS max_date,
           max("业务表发布时间") AS published_at
    FROM "业务"."业务报告（父ASIN）"
)
INSERT INTO "业务"."数据更新状态" (
    "数据模块", "任务代码", "最近运行状态",
    "最近运行开始时间", "最近运行完成时间", "最近成功时间",
    "读取行数", "新增或变化行数", "数据截至日期", "说明", "状态表更新时间"
)
SELECT '中文业务日报表', 'publish-business',
       CASE
           WHEN published_at IS NULL THEN '尚未发布'
           WHEN published_at::date = CURRENT_DATE THEN '成功'
           ELSE '今日未发布'
       END,
       published_at, published_at, published_at,
       row_count, row_count, max_date,
       '美国站父ASIN销售与流量日报的整体事务发布（最近90天）', now()
FROM current_daily
ON CONFLICT ("数据模块") DO UPDATE SET
    "最近运行状态" = EXCLUDED."最近运行状态",
    "最近运行开始时间" = EXCLUDED."最近运行开始时间",
    "最近运行完成时间" = EXCLUDED."最近运行完成时间",
    "最近成功时间" = EXCLUDED."最近成功时间",
    "读取行数" = EXCLUDED."读取行数",
    "新增或变化行数" = EXCLUDED."新增或变化行数",
    "数据截至日期" = EXCLUDED."数据截至日期",
    "说明" = EXCLUDED."说明",
    "状态表更新时间" = EXCLUDED."状态表更新时间"
"""


AD_STATUS_SQL = """
WITH current_ad AS (
    SELECT count(*) AS row_count,
           max("日期") AS max_date,
           max("业务表发布时间") AS published_at
    FROM "业务"."广告报告（父ASIN）"
)
INSERT INTO "业务"."数据更新状态" (
    "数据模块", "任务代码", "最近运行状态",
    "最近运行开始时间", "最近运行完成时间", "最近成功时间",
    "读取行数", "新增或变化行数", "数据截至日期", "说明", "状态表更新时间"
)
SELECT '中文广告报告（父ASIN）', 'publish-business',
       CASE
           WHEN published_at IS NULL THEN '尚未发布'
           WHEN published_at::date = CURRENT_DATE THEN '成功'
           ELSE '今日未发布'
       END,
       published_at, published_at, published_at,
       row_count, row_count, max_date,
       '广告组合+父ASIN+广告活动+广告组报告的整体事务发布（最近90天）', now()
FROM current_ad
ON CONFLICT ("数据模块") DO UPDATE SET
    "最近运行状态" = EXCLUDED."最近运行状态",
    "最近运行开始时间" = EXCLUDED."最近运行开始时间",
    "最近运行完成时间" = EXCLUDED."最近运行完成时间",
    "最近成功时间" = EXCLUDED."最近成功时间",
    "读取行数" = EXCLUDED."读取行数",
    "新增或变化行数" = EXCLUDED."新增或变化行数",
    "数据截至日期" = EXCLUDED."数据截至日期",
    "说明" = EXCLUDED."说明",
    "状态表更新时间" = EXCLUDED."状态表更新时间"
"""


def publish_product_sales_inventory(connection: Any) -> dict[str, Any]:
    connection.execute(
        f"CREATE TEMP TABLE {TEMP_TABLE} "
        f"(LIKE {BUSINESS_TABLE} INCLUDING DEFAULTS) ON COMMIT DROP"
    )
    connection.execute(POPULATE_SQL)
    row_count, sales_date, data_updated_at = connection.execute(
        f'SELECT count(*), max("销量统计日期"), max("数据更新时间") FROM {TEMP_TABLE}'
    ).fetchone()
    if row_count <= 0:
        raise RuntimeError("中文业务表发布结果为空，保留上一成功版本")

    connection.execute(f"TRUNCATE TABLE {BUSINESS_TABLE}")
    connection.execute(
        f"INSERT INTO {BUSINESS_TABLE} ({QUOTED_COLUMNS}) "
        f"SELECT {QUOTED_COLUMNS} FROM {TEMP_TABLE}"
    )
    published_count = connection.execute(
        f"SELECT count(*) FROM {BUSINESS_TABLE}"
    ).fetchone()[0]
    if published_count != row_count:
        raise RuntimeError(
            f"中文业务表发布行数不一致: staged={row_count}, "
            f"published={published_count}"
        )
    return {
        "rows": row_count,
        "sales_date": sales_date,
        "data_updated_at": data_updated_at,
    }


def publish_business_status(connection: Any) -> int:
    connection.execute(STATUS_MODULES_SQL)
    connection.execute(BUSINESS_STATUS_SQL)
    connection.execute(DAILY_STATUS_SQL)
    connection.execute(AD_STATUS_SQL)
    return int(
        connection.execute(
            'SELECT count(*) FROM "业务"."数据更新状态"'
        ).fetchone()[0]
    )


def publish_business_data() -> dict[str, Any]:
    with database_connection(profile="sync") as connection:
        result = publish_product_sales_inventory(connection)
        result["daily"] = publish_parent_asin_operations_daily(connection)
        result["advertising"] = publish_advertising_parent_asin_report(connection)
        result["status_rows"] = publish_business_status(connection)
        return result


def refresh_business_status() -> int:
    with database_connection(profile="sync") as connection:
        return publish_business_status(connection)


def main() -> None:
    result = publish_business_data()
    print("中文业务层发布成功")
    print(f"商品销售库存总览_rows={result['rows']}")
    print(f"销量统计日期={result['sales_date']}")
    print(f"业务报告（父ASIN）_rows={result['daily']['rows']}")
    print(f"运营日报最新日期={result['daily']['max_date']}")
    print(f"广告报告（父ASIN）_rows={result['advertising']['rows']}")
    print(f"广告报告最新日期={result['advertising']['max_date']}")
    print(f"数据更新时间={result['data_updated_at']}")
    print(f"数据更新状态_rows={result['status_rows']}")


if __name__ == "__main__":
    main()
