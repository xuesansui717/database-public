-- 015_refactor_to_listing_centric_architecture.sql
-- 重构：以 Listing 为数据基层，而不是以 product_sku 为中心
-- 原因：数据最小颗粒度是 MSKU+店铺（Listing），不是 SKU

BEGIN;

-- ============================================================================
-- Part 1: 删除并重建视图，改为以 channel_listing 为基础
-- ============================================================================

-- 删除旧视图
DROP VIEW IF EXISTS ads_cn."商品Listing总览" CASCADE;
DROP VIEW IF EXISTS ads.product_listing_overview CASCADE;

-- 重建：以 channel_listing 为基础的视图
CREATE VIEW ads.product_listing_overview AS
SELECT
    -- 店铺信息
    s.store_name,
    s.country_name,

    -- Listing 基本信息（主键）
    cl.seller_sku as msku,
    cl.asin,
    cl.parent_asin,
    cl.fnsku,

    -- 从 listing 的 local_sku 提取的信息（优先级最高）
    cl.attributes->>'local_sku' as sku,

    -- 如果有关联的 product_sku，获取更详细的信息
    ps.business_sku,
    ps.sku_name,
    ps.color_code,
    ps.size_code,
    sc.size_name,

    -- 款号和花色（来自 product_sku 关联）
    pst.style_code,
    pst.style_name,
    cw.colorway_code,
    cw.colorway_name,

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

-- 左关联 product_sku（可能不存在）
LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = cl.product_sku_id

-- 左关联维度表（可能不存在）
LEFT JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN mdm.product_style AS pst ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.size_code AS sc ON sc.size_code = ps.size_code;

COMMENT ON VIEW ads.product_listing_overview IS
    '以 Listing 为基础的商品总览：每个 MSKU+店铺 为一条记录，SKU 信息来自 local_sku';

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

    -- SKU 信息（优先使用 local_sku）
    COALESCE(sku, business_sku) AS "SKU",
    sku_name AS "商品名称",

    -- 款号花色尺码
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
    '运营视图：以 Listing 为基础，每个 MSKU 为一条记录，包含 SKU/款号/花色/尺码/主图等完整信息';

-- ============================================================================
-- Part 2: 补充缺失的 SKU 信息（从 listing 的 local_sku 创建 product_sku）
-- ============================================================================

-- 2.1 从 stg.lingxing_listing 中提取所有唯一的 local_sku
-- 只要 listing 中有 local_sku，就创建对应的 product_sku

INSERT INTO mdm.product_sku (
    business_sku,
    sku_name,
    brand_id,
    product_category_id,
    product_style_id,
    product_colorway_id,
    color_code,
    size_code,
    lifecycle_status,
    source_updated_at,
    attributes
)
SELECT DISTINCT ON (l.local_sku)
    l.local_sku AS business_sku,
    l.local_name AS sku_name,

    -- 品牌和分类（从已有的 product 表关联，如果有的话）
    (SELECT product_sku_id FROM mdm.product_sku WHERE business_sku = l.local_sku LIMIT 1) AS existing_id,

    NULL AS brand_id,  -- 暂时为空，后续可以补充
    NULL AS product_category_id,

    -- 款号（通过 style_code 查找）
    (SELECT product_style_id
     FROM mdm.product_style
     WHERE style_code = extract_style_code_from_sku(l.local_sku)
     LIMIT 1) AS product_style_id,

    -- 花色（通过 colorway_code 查找）
    (SELECT product_colorway_id
     FROM mdm.product_colorway
     WHERE colorway_code = extract_style_code_from_sku(l.local_sku) || '-' || extract_color_code_from_sku(l.local_sku)
     LIMIT 1) AS product_colorway_id,

    -- 颜色和尺码
    extract_color_code_from_sku(l.local_sku) AS color_code,
    extract_size_from_sku(l.local_sku) AS size_code,

    CASE
        WHEN l.is_deleted THEN 'deleted'
        WHEN l.status = 1 THEN 'active'
        WHEN l.status = 0 THEN 'inactive'
        ELSE 'unknown'
    END AS lifecycle_status,

    l.source_updated_at,

    jsonb_build_object(
        'source', 'listing',
        'lingxing_sid', l.sid,
        'first_seen_at', l.first_seen_at
    ) AS attributes

FROM stg.lingxing_listing AS l
WHERE l.local_sku IS NOT NULL
  AND l.local_sku != ''
  AND NOT EXISTS (
      SELECT 1 FROM mdm.product_sku ps WHERE ps.business_sku = l.local_sku
  )
ORDER BY l.local_sku, l.last_seen_at DESC;

-- 2.2 更新 channel_listing 的 product_sku_id（重新关联）
UPDATE mdm.channel_listing cl
SET
    product_sku_id = ps.product_sku_id,
    updated_at = NOW()
FROM mdm.product_sku ps
WHERE ps.business_sku = cl.attributes->>'local_sku'
  AND cl.product_sku_id IS NULL;

-- ============================================================================
-- Part 3: 统计和验证
-- ============================================================================

-- 创建统计视图（可选）
CREATE OR REPLACE VIEW ads.data_quality_report AS
SELECT
    'channel_listing' AS table_name,
    COUNT(*) AS total_records,
    COUNT(product_sku_id) AS has_sku_link,
    COUNT(main_image_url) AS has_image,
    COUNT(item_title) AS has_title,
    COUNT(CASE WHEN attributes->>'local_sku' IS NOT NULL THEN 1 END) AS has_local_sku
FROM mdm.channel_listing

UNION ALL

SELECT
    'product_sku' AS table_name,
    COUNT(*) AS total_records,
    COUNT(product_style_id) AS has_style,
    COUNT(product_colorway_id) AS has_colorway,
    COUNT(size_code) AS has_size,
    COUNT(brand_id) AS has_brand
FROM mdm.product_sku;

COMMIT;
