-- 016_rebuild_views_from_listing_local_sku.sql
-- 重建视图：直接从 listing 的 local_sku 获取 SKU 信息
-- 原因：listing 的 local_sku 覆盖率 87.6%，比 product_sku 关联 (74.7%) 更完整

BEGIN;

-- 删除旧视图
DROP VIEW IF EXISTS ads_cn."商品Listing总览" CASCADE;
DROP VIEW IF EXISTS ads.product_listing_overview CASCADE;

-- 重建：直接使用 listing 的 local_sku
CREATE VIEW ads.product_listing_overview AS
SELECT
    -- 店铺信息
    s.store_name,
    s.country_name,

    -- Listing 主键
    cl.seller_sku as msku,
    cl.asin,
    cl.parent_asin,
    cl.fnsku,

    -- SKU：优先使用 listing 的 local_sku，其次才用 product_sku 关联
    COALESCE(
        cl.attributes->>'local_sku',
        ps.business_sku
    ) AS sku,

    ps.sku_name,

    -- 从 SKU 实时提取款号/花色/尺码（如果没有关联）
    COALESCE(
        pst.style_code,
        extract_style_code_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku))
    ) AS style_code,

    COALESCE(
        cw.colorway_code,
        extract_style_code_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku)) ||
        '-' ||
        extract_color_code_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku))
    ) AS colorway_code,

    COALESCE(
        ps.color_code,
        extract_color_code_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku))
    ) AS color_code,

    COALESCE(
        ps.size_code,
        extract_size_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku))
    ) AS size_code,

    sc.size_name,

    -- Listing 状态和价格
    CASE cl.status
        WHEN 'active' THEN 'active'
        WHEN 'inactive' THEN 'inactive'
        WHEN 'deleted' THEN 'deleted'
        ELSE 'unknown'
    END AS listing_status,
    cl.current_price,
    cl.currency_code,

    -- 图片和标题（直接来自 listing）
    cl.main_image_url AS amazon_main_image,
    CASE
        WHEN cl.asin IS NOT NULL
        THEN 'https://www.amazon.com/dp/' || cl.asin
        ELSE NULL
    END AS amazon_url,
    cl.item_title,

    -- 时间戳
    cl.source_updated_at

FROM mdm.channel_listing AS cl
JOIN mdm.store AS s ON s.store_id = cl.store_id
LEFT JOIN mdm.marketplace AS mp ON mp.marketplace_id = s.marketplace_id

-- 左关联 product_sku（仅作为补充信息）
LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = cl.product_sku_id

-- 左关联维度表
LEFT JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN mdm.product_style AS pst ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.size_code AS sc ON sc.size_code = COALESCE(
    ps.size_code,
    extract_size_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku))
);

COMMENT ON VIEW ads.product_listing_overview IS
    '以 Listing 为基础的商品总览：SKU/款号/花色/尺码 优先从 local_sku 实时提取，其次才用 product_sku 关联';

-- 中文视图
CREATE VIEW ads_cn."商品Listing总览" AS
SELECT
    store_name AS "店铺名称",
    country_name AS "国家或站点",

    -- Listing 主键
    msku AS "亚马逊SKU_MSKU",
    asin AS "ASIN",
    parent_asin AS "父ASIN",
    fnsku AS "FNSKU",

    -- SKU 信息
    sku AS "SKU",
    sku_name AS "商品名称",

    -- 款号花色尺码（实时提取）
    style_code AS "款号Model",
    colorway_code AS "SPU花色",
    color_code AS "颜色码",
    size_code AS "尺码码",
    size_name AS "尺码名",

    -- 状态和价格
    CASE listing_status
        WHEN 'active' THEN '在售'
        WHEN 'inactive' THEN '停售'
        WHEN 'deleted' THEN '已删除'
        ELSE '未知'
    END AS "Listing状态",
    current_price AS "当前售价",
    currency_code AS "币种",

    -- 图片和链接
    amazon_main_image AS "Amazon主图",
    amazon_url AS "Amazon商品链接",
    item_title AS "商品标题",

    source_updated_at AS "来源更新时间"

FROM ads.product_listing_overview;

COMMENT ON VIEW ads_cn."商品Listing总览" IS
    '运营视图：以 Listing 为基础，SKU/款号/花色/尺码 直接从 local_sku 提取，数据最完整';

COMMIT;
