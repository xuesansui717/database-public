-- 032_fba_shipment_msku_view.sql
-- FBA货件按「店铺 + FBA货件 + MSKU」聚合，保留原始商品最低粒度明细。

BEGIN;

CREATE INDEX IF NOT EXISTS idx_fact_fba_item_shipment_msku
    ON dwd.fact_fba_shipment_item (fba_shipment_id, msku)
    WHERE is_current;

CREATE OR REPLACE VIEW ads.fba_shipment_msku_detail AS
WITH item_rollup AS (
    SELECT
        i.fba_shipment_id,
        i.msku,
        string_agg(
            DISTINCT NULLIF(btrim(i.fnsku), ''),
            ', ' ORDER BY NULLIF(btrim(i.fnsku), '')
        ) AS fnsku_list,
        string_agg(
            DISTINCT COALESCE(
                NULLIF(btrim(i.sku), ''),
                NULLIF(btrim(ps.business_sku), '')
            ),
            ', ' ORDER BY COALESCE(
                NULLIF(btrim(i.sku), ''),
                NULLIF(btrim(ps.business_sku), '')
            )
        ) AS sku_list,
        string_agg(
            DISTINCT NULLIF(btrim(ps.sku_name), ''),
            '; ' ORDER BY NULLIF(btrim(ps.sku_name), '')
        ) AS product_name_list,
        count(*) AS source_item_count,
        sum(COALESCE(i.initial_quantity_shipped, 0))
            AS initial_quantity_shipped,
        sum(COALESCE(i.quantity_shipped, 0)) AS quantity_shipped,
        sum(COALESCE(i.quantity_shipped_local, 0))
            AS quantity_shipped_local,
        sum(COALESCE(i.quantity_received, 0)) AS quantity_received,
        max(i.last_seen_at) AS item_synced_at
    FROM dwd.fact_fba_shipment_item AS i
    LEFT JOIN mdm.product_sku AS ps
      ON ps.product_sku_id = i.product_sku_id
    WHERE i.is_current
    GROUP BY i.fba_shipment_id, i.msku
),
plan_rollup AS (
    SELECT
        i.fba_shipment_id,
        i.msku,
        string_agg(
            DISTINCT NULLIF(btrim(plan.plan_number), ''),
            ', ' ORDER BY NULLIF(btrim(plan.plan_number), '')
        ) AS shipment_plan_numbers
    FROM dwd.fact_fba_shipment_item AS i
    CROSS JOIN LATERAL unnest(i.shipment_plan_numbers)
        AS plan(plan_number)
    WHERE i.is_current
    GROUP BY i.fba_shipment_id, i.msku
),
tracking_rollup AS (
    SELECT
        fba_shipment_id,
        string_agg(
            CASE
                WHEN box_id <> '' THEN box_id || ': ' || tracking_number
                ELSE tracking_number
            END,
            E'\n' ORDER BY box_id, tracking_number
        ) AS tracking_numbers
    FROM dwd.fact_fba_shipment_tracking_number
    WHERE is_current
    GROUP BY fba_shipment_id
)
SELECT
    f.fba_shipment_id,
    f.store_id,
    s.store_name,
    s.country_name,
    f.shipment_number,
    f.shipment_name,
    f.shipment_status,
    f.is_closed,
    f.destination_fulfillment_center_id,
    f.shipping_mode,
    f.shipping_solution,
    f.shipment_date,
    f.source_created_at,
    f.source_updated_at,
    f.working_at,
    f.shipped_at,
    f.receiving_at,
    f.closed_at,
    i.msku,
    i.fnsku_list,
    i.sku_list,
    i.product_name_list,
    i.source_item_count,
    i.initial_quantity_shipped,
    i.quantity_shipped,
    i.quantity_shipped_local,
    i.quantity_received,
    i.quantity_shipped - i.quantity_received AS quantity_outstanding,
    CASE
        WHEN i.quantity_shipped > 0
        THEN round(
            100.0 * i.quantity_received / i.quantity_shipped,
            2
        )
    END AS receipt_rate_percent,
    p.shipment_plan_numbers,
    t.tracking_numbers,
    l.provider_name AS freight_provider_name,
    l.carrier_tracking_no AS freight_tracking_numbers,
    l.latest_tracking AS freight_latest_tracking,
    l.latest_tracking_at AS freight_latest_tracking_at,
    GREATEST(f.last_seen_at, i.item_synced_at) AS synced_at
FROM item_rollup AS i
JOIN dwd.fact_fba_shipment AS f
  ON f.fba_shipment_id = i.fba_shipment_id
LEFT JOIN mdm.store AS s
  ON s.store_id = f.store_id
LEFT JOIN plan_rollup AS p
  ON p.fba_shipment_id = i.fba_shipment_id
 AND p.msku IS NOT DISTINCT FROM i.msku
LEFT JOIN tracking_rollup AS t
  ON t.fba_shipment_id = i.fba_shipment_id
LEFT JOIN ads.logistics_shipment_overview AS l
  ON l.fba_no = NULLIF(f.shipment_number, '');

CREATE OR REPLACE VIEW ads_cn."FBA货件MSKU明细" AS
SELECT
    store_name AS "店铺名称",
    country_name AS "国家或站点",
    shipment_number AS "FBA货件编号",
    shipment_name AS "货件名称",
    CASE shipment_status
        WHEN 'UNCONFIRMED' THEN '未确认'
        WHEN 'WORKING' THEN '工作中'
        WHEN 'READY_TO_SHIP' THEN '待发货'
        WHEN 'SHIPPED' THEN '已发货'
        WHEN 'IN_TRANSIT' THEN '运输中'
        WHEN 'DELIVERED' THEN '已送达'
        WHEN 'CHECK_IN' THEN '已登记'
        WHEN 'CHECKED_IN' THEN '已登记'
        WHEN 'RECEIVING' THEN '接收中'
        WHEN 'CLOSED' THEN '已完成'
        WHEN 'CANCELLED' THEN '已取消'
        WHEN 'DELETE' THEN '已删除'
        WHEN 'DELETED' THEN '已删除'
        WHEN 'ABANDONED' THEN '已放弃'
        WHEN 'ERROR' THEN '异常'
        ELSE shipment_status
    END AS "货件状态",
    is_closed AS "是否完成",
    destination_fulfillment_center_id AS "亚马逊物流中心",
    shipment_date AS "发货日期",
    source_created_at AS "货件创建时间",
    source_updated_at AS "货件更新时间",
    shipped_at AS "SHIPPED时间",
    receiving_at AS "RECEIVING时间",
    closed_at AS "CLOSED时间",
    msku AS "MSKU",
    fnsku_list AS "FNSKU",
    sku_list AS "SKU",
    product_name_list AS "商品名称",
    source_item_count AS "来源商品行数",
    initial_quantity_shipped AS "初始申报量",
    quantity_shipped AS "当前申报量",
    quantity_shipped_local AS "本地已发货量",
    quantity_received AS "亚马逊签收量",
    quantity_outstanding AS "未签收量",
    receipt_rate_percent AS "签收率_百分比",
    shipment_plan_numbers AS "关联发货计划单号",
    tracking_numbers AS "领星追踪编号",
    freight_provider_name AS "货代",
    freight_tracking_numbers AS "货代跟踪单号",
    freight_latest_tracking AS "货代最新轨迹",
    freight_latest_tracking_at AS "货代轨迹时间",
    synced_at AS "数据刷新时间"
FROM ads.fba_shipment_msku_detail;

COMMENT ON VIEW ads.fba_shipment_msku_detail IS
    '粒度：店铺 + FBA货件 + MSKU；同货件内重复商品行汇总数量';
COMMENT ON VIEW ads_cn."FBA货件MSKU明细" IS
    'FBA货件按MSKU汇总，粒度为店铺+FBA货件编号+MSKU';

GRANT SELECT ON ads.fba_shipment_msku_detail TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."FBA货件MSKU明细" TO ro_metabase, ro_ai;

COMMIT;
