-- 138_sku_master_colorway_mismatch.sql
--
-- 136 建好 sku_master 后发现一个隐性不一致：`MJT-YSS670-06-12Y` 的款号已经归到
-- `YSS670`，但它挂的花色仍是 `YSS508-27`（花色的 product_style_id 没跟着改）。
-- 这类「SKU 款号 ≠ 花色所属款号」如果不标出来，按花色汇总时会串到别的款。
--
-- 增加两列：
--   colorway_style_code          花色所属款号
--   colorway_style_mismatch      两者是否不一致（true 需处理）

BEGIN;

-- CREATE OR REPLACE 不能改列名/插列，必须 DROP 重建（中文视图先删，依赖它）
DROP VIEW IF EXISTS ads_cn."SKU三要素";
DROP VIEW IF EXISTS ads.sku_master;

CREATE VIEW ads.sku_master AS
WITH sales AS (
    SELECT product_sku_id, sum(units_sold) AS units_90d, sum(sales_amount) AS amount_90d
    FROM dws.msku_sales_daily
    WHERE sales_date >= current_date - 90 AND product_sku_id IS NOT NULL
    GROUP BY 1
),
listing AS (
    SELECT product_sku_id, count(*) AS listing_count
    FROM mdm.channel_listing WHERE product_sku_id IS NOT NULL GROUP BY 1
)
SELECT
    s.business_sku AS sku,
    s.sku_name,
    s.sku_identifier,
    st.canonical_style_code AS style_code,
    st.style_code AS stored_style_code,
    cw.colorway_code,
    cw.colorway_name,
    cw_st.canonical_style_code AS colorway_style_code,
    (cw_st.product_style_id IS DISTINCT FROM st.product_style_id) AS colorway_style_mismatch,
    s.color_code,
    s.size_code,
    sc.size_name,
    s.lifecycle_status,
    o.canonical_style_code AS style_override_to,
    (coalesce(sa.units_90d, 0) > 0) AS is_active_90d,
    coalesce(sa.units_90d, 0) AS units_90d,
    coalesce(sa.amount_90d, 0) AS amount_90d,
    coalesce(l.listing_count, 0) AS listing_count,
    coalesce(s.attributes ->> 'code_source', '') AS code_source,
    coalesce(s.attributes ->> 'duplicate_of', '') AS duplicate_of,
    s.product_sku_id,
    s.product_style_id,
    s.product_colorway_id
FROM mdm.product_sku AS s
LEFT JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
LEFT JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = s.product_colorway_id
LEFT JOIN mdm.product_style AS cw_st ON cw_st.product_style_id = cw.product_style_id
LEFT JOIN mdm.size_code AS sc ON sc.size_code = s.size_code
LEFT JOIN mdm.sku_style_override AS o
       ON o.business_sku = s.business_sku AND o.enabled
LEFT JOIN sales AS sa ON sa.product_sku_id = s.product_sku_id
LEFT JOIN listing AS l ON l.product_sku_id = s.product_sku_id;

COMMENT ON COLUMN ads.sku_master.colorway_style_code IS 'SKU 所挂花色自身的款号';
COMMENT ON COLUMN ads.sku_master.colorway_style_mismatch IS 'true = SKU 款号与花色所属款号不一致，按花色汇总会串款，需调整花色归属';

CREATE VIEW ads_cn."SKU三要素" AS
SELECT
    sku AS "公司SKU",
    sku_name AS "商品名称",
    style_code AS "款号",
    colorway_code AS "花色",
    colorway_name AS "花色名称",
    colorway_style_code AS "花色所属款号",
    colorway_style_mismatch AS "花色款号不一致",
    color_code AS "色号",
    size_code AS "尺码码",
    size_name AS "尺码名",
    sku_identifier AS "识别码",
    lifecycle_status AS "生命周期",
    is_active_90d AS "近90天在售",
    units_90d AS "近90天销量",
    amount_90d AS "近90天销售额",
    listing_count AS "Listing数",
    code_source AS "编码来源",
    duplicate_of AS "重复建档指向"
FROM ads.sku_master;

COMMENT ON COLUMN ads_cn."SKU三要素"."花色款号不一致" IS 'true = SKU 款号与花色所属款号不一致，按花色汇总会串款';

GRANT SELECT ON ads.sku_master TO rw_sync, rw_app, ro_metabase, ro_ai, ro_all;
GRANT SELECT ON ads_cn."SKU三要素" TO rw_sync, rw_app, ro_metabase, ro_ai, ro_all;

COMMIT;
