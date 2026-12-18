-- 052_logistics_bi_dimensions.sql
-- 为物流轨迹 BI 看板添加店铺和负责人筛选维度

BEGIN;

-- ============================================================================
-- Part A: 为物流总览视图添加店铺维度
-- ============================================================================

-- 需要级联删除依赖视图，然后按正确顺序重建
DROP VIEW IF EXISTS ads_cn."FBA货件MSKU明细" CASCADE;
DROP VIEW IF EXISTS ads_cn."FBA货件列表" CASCADE;
DROP VIEW IF EXISTS ads.fba_shipment_msku_detail CASCADE;
DROP VIEW IF EXISTS ads.fba_shipment_overview CASCADE;
DROP VIEW IF EXISTS ads_cn."物流货件总览" CASCADE;
DROP VIEW IF EXISTS ads.logistics_shipment_overview CASCADE;

CREATE VIEW ads.logistics_shipment_overview AS
WITH active AS (
    SELECT *
    FROM dwd.fact_logistics_shipment
    WHERE NOT is_cancelled
),
store_info AS (
    -- 通过 fba_no 反查店铺信息
    SELECT DISTINCT ON (shipment_number)
        shipment_number,
        store_id
    FROM dwd.fact_fba_shipment
    WHERE shipment_number IS NOT NULL
      AND shipment_number ~ '^FBA[A-Z0-9]+$'
    ORDER BY shipment_number, source_created_at DESC
),
tracking_ranked AS (
    SELECT
        fba_no,
        latest_tracking,
        latest_tracking_at,
        latest_tracking_source,
        last_seen_at,
        row_number() OVER (
            PARTITION BY fba_no
            ORDER BY
                (latest_tracking_at IS NOT NULL) DESC,
                latest_tracking_at DESC NULLS LAST,
                last_seen_at DESC,
                logistics_fact_id DESC
        ) AS tracking_rank
    FROM active
    WHERE NULLIF(btrim(latest_tracking), '') IS NOT NULL
),
tracking_numbers AS (
    SELECT
        f.fba_no,
        string_agg(
            DISTINCT n.tracking_number,
            E'\n' ORDER BY n.tracking_number
        ) AS carrier_tracking_no
    FROM active AS f
    JOIN dwd.fact_logistics_tracking_number AS n
      ON n.logistics_fact_id = f.logistics_fact_id
    GROUP BY f.fba_no
)
SELECT
    f.fba_no,
    -- 新增：店铺维度
    si.store_id,
    s.store_name,
    s.country_name,
    -- 原有字段
    max(f.shipping_at) AS shipping_at,
    string_agg(
        DISTINCT NULLIF(btrim(f.service_channel), ''),
        '; ' ORDER BY NULLIF(btrim(f.service_channel), '')
    ) AS service_channel,
    tr.latest_tracking,
    tr.latest_tracking_at,
    string_agg(
        DISTINCT f.provider_name,
        '; ' ORDER BY f.provider_name
    ) AS provider_name,
    tn.carrier_tracking_no,
    max(f.expected_arrival_at) AS expected_arrival_at,
    max(f.delivered_at) AS delivered_at,
    'automatic'::text AS input_method,
    count(*) AS source_record_count,
    max(f.last_seen_at) AS last_synced_at,
    tr.latest_tracking_source AS tracking_source
FROM active AS f
LEFT JOIN store_info AS si
  ON si.shipment_number = f.fba_no
LEFT JOIN mdm.store AS s
  ON s.store_id = si.store_id
LEFT JOIN tracking_ranked AS tr
  ON tr.fba_no = f.fba_no
 AND tr.tracking_rank = 1
LEFT JOIN tracking_numbers AS tn
  ON tn.fba_no = f.fba_no
GROUP BY
    f.fba_no,
    si.store_id,
    s.store_name,
    s.country_name,
    tr.latest_tracking,
    tr.latest_tracking_at,
    tr.latest_tracking_source,
    tn.carrier_tracking_no;

CREATE VIEW ads_cn."物流货件总览" AS
SELECT
    fba_no AS "FBA单号",
    store_name AS "店铺名称",
    country_name AS "国家或站点",
    to_char(shipping_at AT TIME ZONE 'Asia/Shanghai', 'YYYY/MM/DD') AS "发货时间",
    service_channel AS "收货渠道",
    latest_tracking AS "轨迹信息",
    provider_name AS "货代",
    carrier_tracking_no AS "跟踪单号",
    to_char(expected_arrival_at AT TIME ZONE 'Asia/Shanghai', 'YYYY/MM/DD') AS "到港时间",
    to_char(delivered_at AT TIME ZONE 'Asia/Shanghai', 'YYYY/MM/DD') AS "签收时间",
    '自动录入'::text AS "录入方式",
    CASE
        WHEN tracking_source IS NULL THEN NULL
        WHEN tracking_source = 'ups_tail_windows' THEN 'UPS尾程（Windows）'
        WHEN tracking_source = '17track_frontend' THEN '17TRACK前端'
        ELSE '货代轨迹'
    END AS "轨迹来源"
FROM ads.logistics_shipment_overview;

COMMENT ON VIEW ads.logistics_shipment_overview IS
    '按 FBA 汇总的物流当前状态，含店铺和轨迹来源，供 BI 筛选使用';
COMMENT ON VIEW ads_cn."物流货件总览" IS
    '多货代物流当前状态中文视图，含店铺、货代/UPS尾程轨迹来源';

-- ════════════════════════════════════════════════════════════════════════════
-- Part B: 为 FBA货件MSKU视图添加负责人维度
-- ════════════════════════════════════════════════════════════════════════════

-- 先删除中文视图，因为底层视图要重建
DROP VIEW IF EXISTS ads_cn."FBA货件MSKU明细";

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
),
operator_info AS (
    -- 获取 MSKU 当前负责人
    SELECT
        o.store_id,
        o.msku,
        string_agg(
            DISTINCT o.operator_name,
            ', ' ORDER BY o.operator_name
        ) AS operator_names,
        array_agg(DISTINCT o.employee_id ORDER BY o.employee_id) AS operator_employee_ids
    FROM ads.listing_owner_current AS o
    WHERE o.role_code = 'operator'
    GROUP BY o.store_id, o.msku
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
    -- 新增：负责人维度
    op.operator_names,
    op.operator_employee_ids,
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
LEFT JOIN operator_info AS op
  ON op.store_id = f.store_id
 AND op.msku = i.msku
LEFT JOIN plan_rollup AS p
  ON p.fba_shipment_id = i.fba_shipment_id
 AND p.msku IS NOT DISTINCT FROM i.msku
LEFT JOIN tracking_rollup AS t
  ON t.fba_shipment_id = i.fba_shipment_id
LEFT JOIN ads.logistics_shipment_overview AS l
  ON l.fba_no = NULLIF(f.shipment_number, '');

CREATE VIEW ads_cn."FBA货件MSKU明细" AS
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
    operator_names AS "运营负责人",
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
    '粒度：店铺 + FBA货件 + MSKU；含负责人维度，支持按运营筛选';
COMMENT ON VIEW ads_cn."FBA货件MSKU明细" IS
    'FBA货件按MSKU汇总，粒度为店铺+FBA货件编号+MSKU，含运营负责人';

-- ════════════════════════════════════════════════════════════════════════════
-- Part C: 重建依赖视图 ads.fba_shipment_overview（来自 030）
-- ════════════════════════════════════════════════════════════════════════════

CREATE VIEW ads.fba_shipment_overview AS
WITH item_rollup AS (
    SELECT
        fba_shipment_id,
        count(*) AS item_count,
        count(DISTINCT NULLIF(msku, '')) AS msku_count,
        sum(COALESCE(initial_quantity_shipped, 0)) AS initial_quantity_shipped,
        sum(COALESCE(quantity_shipped, 0)) AS quantity_shipped,
        sum(COALESCE(quantity_shipped_local, 0)) AS quantity_shipped_local,
        sum(COALESCE(quantity_received, 0)) AS quantity_received
    FROM dwd.fact_fba_shipment_item
    WHERE is_current
    GROUP BY fba_shipment_id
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
    f.source_record_id,
    f.lingxing_shipment_id,
    f.store_id,
    s.store_name,
    s.country_name,
    f.sid,
    f.seller,
    f.shipment_number,
    f.shipment_name,
    f.shipment_status,
    f.is_closed,
    f.created_by_user_id,
    f.created_by_username,
    f.destination_fulfillment_center_id,
    f.is_synchronous,
    f.is_uploaded_box,
    f.is_sta,
    f.sta_shipment_id,
    f.sta_inbound_plan_id,
    f.sta_plan_name,
    f.shipping_mode,
    f.shipping_solution,
    f.alpha_code,
    f.alpha_name,
    f.shipment_date,
    f.delivery_window_start,
    f.delivery_window_end,
    f.bill_of_lading_number,
    f.freight_bill_number,
    f.working_at,
    f.shipped_at,
    f.receiving_at,
    f.closed_at,
    f.reference_id,
    f.ship_from_address,
    f.ship_to_address,
    COALESCE(i.item_count, 0) AS item_count,
    COALESCE(i.msku_count, 0) AS msku_count,
    COALESCE(i.initial_quantity_shipped, 0) AS initial_quantity_shipped,
    COALESCE(i.quantity_shipped, 0) AS quantity_shipped,
    COALESCE(i.quantity_shipped_local, 0) AS quantity_shipped_local,
    COALESCE(i.quantity_received, 0) AS quantity_received,
    COALESCE(i.quantity_shipped, 0) -
        COALESCE(i.quantity_received, 0) AS quantity_outstanding,
    CASE
        WHEN COALESCE(i.quantity_shipped, 0) > 0
        THEN round(
            100.0 * COALESCE(i.quantity_received, 0) /
            i.quantity_shipped,
            2
        )
    END AS receipt_rate_percent,
    t.tracking_numbers,
    l.provider_name AS freight_provider_name,
    l.carrier_tracking_no AS freight_tracking_numbers,
    l.latest_tracking AS freight_latest_tracking,
    l.latest_tracking_at AS freight_latest_tracking_at,
    l.expected_arrival_at AS freight_expected_arrival_at,
    l.delivered_at AS freight_delivered_at,
    f.source_created_at,
    f.source_updated_at,
    f.last_seen_at AS synced_at
FROM dwd.fact_fba_shipment AS f
LEFT JOIN mdm.store AS s ON s.store_id = f.store_id
LEFT JOIN item_rollup AS i ON i.fba_shipment_id = f.fba_shipment_id
LEFT JOIN tracking_rollup AS t ON t.fba_shipment_id = f.fba_shipment_id
LEFT JOIN ads.logistics_shipment_overview AS l
  ON l.fba_no = NULLIF(f.shipment_number, '');

CREATE VIEW ads_cn."FBA货件列表" AS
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
    created_by_username AS "创建人",
    destination_fulfillment_center_id AS "亚马逊物流中心",
    CASE shipping_mode
        WHEN 'GROUND_SMALL_PARCEL' THEN '小包裹快递_SPD'
        WHEN 'FREIGHT_LTL' THEN '汽运零担_LTL'
        ELSE shipping_mode
    END AS "货件类型",
    CASE shipping_solution
        WHEN 'USE_YOUR_OWN_CARRIER' THEN '其他承运人'
        WHEN 'AMAZON_PARTNERED_CARRIER' THEN '亚马逊合作承运人'
        ELSE shipping_solution
    END AS "承运方案",
    alpha_name AS "承运方式",
    shipment_date AS "发货日期",
    source_created_at AS "货件创建时间",
    source_updated_at AS "货件更新时间",
    working_at AS "WORKING时间",
    shipped_at AS "SHIPPED时间",
    receiving_at AS "RECEIVING时间",
    closed_at AS "CLOSED时间",
    item_count AS "商品行数",
    msku_count AS "MSKU数",
    initial_quantity_shipped AS "初始申报量",
    quantity_shipped AS "当前申报量",
    quantity_shipped_local AS "本地已发货量",
    quantity_received AS "亚马逊签收量",
    quantity_outstanding AS "未签收量",
    receipt_rate_percent AS "签收率_百分比",
    tracking_numbers AS "领星追踪编号",
    bill_of_lading_number AS "提货单号_BOL",
    freight_bill_number AS "跟踪编号_PRO",
    ship_from_address->>'country_code' AS "发货国家",
    ship_from_address->>'city' AS "发货城市",
    ship_to_address->>'country_code' AS "收货国家",
    ship_to_address->>'city' AS "收货城市",
    freight_provider_name AS "货代",
    freight_tracking_numbers AS "货代跟踪单号",
    freight_latest_tracking AS "货代最新轨迹",
    freight_latest_tracking_at AS "货代轨迹时间",
    freight_expected_arrival_at AS "货代预计到达时间",
    freight_delivered_at AS "货代送达时间",
    synced_at AS "数据刷新时间"
FROM ads.fba_shipment_overview;

COMMENT ON VIEW ads.fba_shipment_overview IS
    '领星FBA货件列表；按FBA货件编号关联货代物流当前状态';
COMMENT ON VIEW ads_cn."FBA货件列表" IS
    '领星【FBA > FBA货件】业务查询视图，日期字段采用上海时区来源语义';

-- ════════════════════════════════════════════════════════════════════════════
-- 权限和索引
-- ════════════════════════════════════════════════════════════════════════════

GRANT SELECT ON ads.logistics_shipment_overview TO ro_metabase, ro_ai;
GRANT SELECT ON ads.fba_shipment_overview TO ro_metabase, ro_ai;
GRANT SELECT ON ads.fba_shipment_msku_detail TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."物流货件总览" TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."FBA货件列表" TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."FBA货件MSKU明细" TO ro_metabase, ro_ai;

COMMIT;
