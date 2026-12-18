-- 136_sku_master_view.sql
--
-- 业务诉求（2026-11-19）：「想看 SKU 的款号、色号、尺码，看哪张表？」
-- 此前没有 SKU 粒度的现成入口 —— `ads.product_listing_overview` 是 Listing 粒度
-- （一个 SKU 多行）、`业务."商品销售库存总览"` 是 店铺×SKU×子ASIN 粒度，
-- 查三要素都得自己 join `mdm.product_sku` + `product_style` + `product_colorway`。
--
-- 本迁移建 **SKU 粒度** 的唯一入口：
--   `ads.sku_master`（英文）/ `ads_cn."SKU三要素"`（中文）
-- 一行一个公司 SKU，带三要素、在售标记、销量、编码来源与冲突提示。

BEGIN;

CREATE OR REPLACE VIEW ads.sku_master AS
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
LEFT JOIN mdm.size_code AS sc ON sc.size_code = s.size_code
LEFT JOIN mdm.sku_style_override AS o
       ON o.business_sku = s.business_sku AND o.enabled
LEFT JOIN sales AS sa ON sa.product_sku_id = s.product_sku_id
LEFT JOIN listing AS l ON l.product_sku_id = s.product_sku_id;

COMMENT ON VIEW ads.sku_master IS
    'SKU 三要素唯一入口（一行一个公司 SKU）：款号取 canonical_style_code、色号/尺码取 mdm 结论、带在售标记与近 90 天销量。查 SKU 的款号/颜色/尺码请用本视图，不要用 Listing 粒度的 product_listing_overview';
COMMENT ON COLUMN ads.sku_master.sku IS '公司 SKU（= 领星产品管理「产品 SKU」）';
COMMENT ON COLUMN ads.sku_master.sku_name IS '商品名称';
COMMENT ON COLUMN ads.sku_master.sku_identifier IS '领星识别码（工厂码-色号-尺码），编码解析权威来源';
COMMENT ON COLUMN ads.sku_master.style_code IS '款号（canonical_style_code = 领星 model 优先）**对外用这个**';
COMMENT ON COLUMN ads.sku_master.stored_style_code IS '库内 style_code 原值（可能仍是 SPU 码/工厂码，仅排查用）';
COMMENT ON COLUMN ads.sku_master.colorway_code IS '花色编码（规范为 款号-两位色号），判颜色用这个';
COMMENT ON COLUMN ads.sku_master.colorway_name IS '花色名称（领星 spu_name）';
COMMENT ON COLUMN ads.sku_master.color_code IS '色号：作用域是工厂码不是款号，同款多工厂会重号';
COMMENT ON COLUMN ads.sku_master.size_code IS '尺码码（已归一 8Y→08Y）';
COMMENT ON COLUMN ads.sku_master.size_name IS '尺码名称（查 mdm.size_code）';
COMMENT ON COLUMN ads.sku_master.lifecycle_status IS 'active / discontinued / developing / clearance / unknown';
COMMENT ON COLUMN ads.sku_master.style_override_to IS '款号归位覆盖到的目标款号（NULL 表示无覆盖）';
COMMENT ON COLUMN ads.sku_master.is_active_90d IS '近 90 天是否有销量（在售）';
COMMENT ON COLUMN ads.sku_master.units_90d IS '近 90 天销量（件）';
COMMENT ON COLUMN ads.sku_master.amount_90d IS '近 90 天销售额（原币种，跨币种不可相加）';
COMMENT ON COLUMN ads.sku_master.listing_count IS '关联 Listing 数（0 表示还没配对）';
COMMENT ON COLUMN ads.sku_master.code_source IS '色号/尺码来源：空=识别码，sku_name=从 SKU 名补齐';
COMMENT ON COLUMN ads.sku_master.duplicate_of IS '若为重复建档，指向保留的那条 SKU';
COMMENT ON COLUMN ads.sku_master.product_sku_id IS 'SKU 内部 ID';
COMMENT ON COLUMN ads.sku_master.product_style_id IS '款号内部 ID';
COMMENT ON COLUMN ads.sku_master.product_colorway_id IS '花色内部 ID';

GRANT SELECT ON ads.sku_master TO rw_sync, rw_app, ro_metabase, ro_ai, ro_all;

-- 中文视图
CREATE OR REPLACE VIEW ads_cn."SKU三要素" AS
SELECT
    sku AS "公司SKU",
    sku_name AS "商品名称",
    style_code AS "款号",
    colorway_code AS "花色",
    colorway_name AS "花色名称",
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

COMMENT ON VIEW ads_cn."SKU三要素" IS
    '中文：一行一个公司 SKU，含款号/花色/色号/尺码/识别码/在售/销量。查 SKU 三要素请用本视图';

GRANT SELECT ON ads_cn."SKU三要素" TO rw_sync, rw_app, ro_metabase, ro_ai, ro_all;

COMMIT;
