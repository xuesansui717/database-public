-- 011_rename_company_sku_and_sync_missing_skus.sql
-- 1. 重命名：公司SKU → SKU（更简洁）
-- 2. 从 STG 同步缺失的 SKU 到 MDM

BEGIN;

-- ========================================
-- Part 1: 重命名中文字段"公司SKU" → "SKU"
-- ========================================

DROP VIEW IF EXISTS ads_cn."商品Listing总览";

CREATE VIEW ads_cn."商品Listing总览" AS
SELECT
    store_name AS "店铺名称",
    country_name AS "国家或站点",
    style_code AS "款号Model",
    colorway_code AS "SPU花色",
    color_code AS "颜色码",
    size_code AS "尺码码",
    size_name AS "尺码名",
    business_sku AS "SKU",                    -- 改名：公司SKU → SKU
    sku_name AS "商品名称",
    seller_sku AS "亚马逊SKU_MSKU",
    parent_asin AS "父ASIN",
    asin AS "ASIN",
    fnsku AS "FNSKU",
    amazon_url AS "Amazon商品链接",
    amazon_main_image AS "Amazon主图",
    CASE listing_status
        WHEN 'active' THEN '在售'
        WHEN 'inactive' THEN '停售'
        WHEN 'deleted' THEN '已删除'
        ELSE '未知'
    END AS "Listing状态",
    current_price AS "当前售价",
    currency_code AS "币种",
    source_updated_at AS "来源更新时间"
FROM ads.product_listing_overview;

COMMENT ON VIEW ads_cn."商品Listing总览" IS
    '运营查看 款号→SPU花色→SKU→MSKU/ASIN 完整链路的中文对照表(含颜色/尺码/Amazon链接/主图)';

-- ========================================
-- Part 2: 从 STG 同步缺失的 SKU 到 MDM
-- ========================================

-- 从 stg.lingxing_product 同步所有 SKU 到 mdm.product_sku
INSERT INTO mdm.product_sku (
    business_sku,
    sku_name,
    brand_id,
    product_category_id,
    lifecycle_status,
    is_combo,
    source_updated_at,
    attributes,
    image_url,
    enabled,
    global_tags,
    purchase_shipping
)
SELECT DISTINCT ON (p.sku)
    p.sku AS business_sku,
    p.product_name AS sku_name,

    -- 品牌ID（通过 entity_xref 映射）
    (SELECT entity_id
     FROM mdm.entity_xref
     WHERE source_account_id = p.source_account_id
       AND source_entity_type = 'brand'
       AND source_record_id = p.brand_id::text
       AND is_current
     LIMIT 1) AS brand_id,

    -- 分类ID（通过 entity_xref 映射）
    (SELECT entity_id
     FROM mdm.entity_xref
     WHERE source_account_id = p.source_account_id
       AND source_entity_type = 'category'
       AND source_record_id = p.category_id::text
       AND is_current
     LIMIT 1) AS product_category_id,

    CASE
        WHEN p.status = 1 THEN 'active'
        WHEN p.status = 0 THEN 'inactive'
        ELSE 'unknown'
    END AS lifecycle_status,

    p.is_combo,
    p.source_updated_at,

    jsonb_build_object(
        'lingxing_product_id', p.product_id,
        'lingxing_ps_id', p.ps_id,
        'spu', p.spu,
        'category_name', p.category_name,
        'brand_name', p.brand_name,
        'developer_uid', p.developer_uid,
        'buyer_uid', p.buyer_uid,
        'purchase_price', p.purchase_price,
        'purchase_lead_time_days', p.purchase_lead_time_days
    ) AS attributes,

    p.image_url,
    p.enabled,
    p.global_tags,
    p.purchase_shipping

FROM stg.lingxing_product AS p
WHERE p.sku IS NOT NULL
  AND p.sku != ''
ON CONFLICT (business_sku) DO UPDATE
SET
    sku_name = EXCLUDED.sku_name,
    brand_id = COALESCE(EXCLUDED.brand_id, mdm.product_sku.brand_id),
    product_category_id = COALESCE(EXCLUDED.product_category_id, mdm.product_sku.product_category_id),
    lifecycle_status = EXCLUDED.lifecycle_status,
    is_combo = EXCLUDED.is_combo,
    source_updated_at = EXCLUDED.source_updated_at,
    attributes = mdm.product_sku.attributes || EXCLUDED.attributes,
    image_url = COALESCE(EXCLUDED.image_url, mdm.product_sku.image_url),
    enabled = COALESCE(EXCLUDED.enabled, mdm.product_sku.enabled),
    global_tags = COALESCE(EXCLUDED.global_tags, mdm.product_sku.global_tags),
    purchase_shipping = COALESCE(EXCLUDED.purchase_shipping, mdm.product_sku.purchase_shipping),
    updated_at = now();

COMMIT;
