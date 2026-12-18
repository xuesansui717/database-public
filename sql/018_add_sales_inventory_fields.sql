-- 018_add_sales_inventory_fields.sql
-- 添加销量、库存、评论、品牌等运营关键字段

BEGIN;

-- 1. 添加字段到 channel_listing
ALTER TABLE mdm.channel_listing
ADD COLUMN IF NOT EXISTS fba_available_qty INTEGER,
ADD COLUMN IF NOT EXISTS fba_reserved_qty INTEGER,
ADD COLUMN IF NOT EXISTS sales_30d_qty INTEGER,
ADD COLUMN IF NOT EXISTS sales_30d_amount NUMERIC(12,2),
ADD COLUMN IF NOT EXISTS review_count INTEGER,
ADD COLUMN IF NOT EXISTS rating_score NUMERIC(3,1),
ADD COLUMN IF NOT EXISTS brand_name TEXT,
ADD COLUMN IF NOT EXISTS category_name TEXT,
ADD COLUMN IF NOT EXISTS best_seller_rank INTEGER;

-- category_rank 已存在为 jsonb 类型，重命名为 best_seller_rank

-- 2. 从 stg 更新数据（处理空字符串）
UPDATE mdm.channel_listing cl
SET
    fba_available_qty = CASE
        WHEN l.source_payload->>'afn_fulfillable_quantity' IS NOT NULL
             AND l.source_payload->>'afn_fulfillable_quantity' != ''
        THEN (l.source_payload->>'afn_fulfillable_quantity')::INTEGER
        ELSE NULL
    END,
    fba_reserved_qty = CASE
        WHEN l.source_payload->>'afn_reserved_quantity' IS NOT NULL
             AND l.source_payload->>'afn_reserved_quantity' != ''
        THEN (l.source_payload->>'afn_reserved_quantity')::INTEGER
        ELSE NULL
    END,
    sales_30d_qty = CASE
        WHEN l.source_payload->>'thirty_volume' IS NOT NULL
             AND l.source_payload->>'thirty_volume' != ''
        THEN (l.source_payload->>'thirty_volume')::INTEGER
        ELSE NULL
    END,
    sales_30d_amount = CASE
        WHEN l.source_payload->>'thirty_amount' IS NOT NULL
             AND l.source_payload->>'thirty_amount' != ''
        THEN (l.source_payload->>'thirty_amount')::NUMERIC
        ELSE NULL
    END,
    review_count = CASE
        WHEN l.source_payload->>'review_num' IS NOT NULL
             AND l.source_payload->>'review_num' != ''
        THEN (l.source_payload->>'review_num')::INTEGER
        ELSE NULL
    END,
    rating_score = CASE
        WHEN l.source_payload->>'last_star' IS NOT NULL
             AND l.source_payload->>'last_star' != ''
        THEN (l.source_payload->>'last_star')::NUMERIC
        ELSE NULL
    END,
    brand_name = NULLIF(l.source_payload->>'seller_brand', ''),
    category_name = l.source_payload->'seller_category'->0,
    best_seller_rank = CASE
        WHEN l.source_payload->>'seller_rank' IS NOT NULL
             AND l.source_payload->>'seller_rank' != ''
        THEN (l.source_payload->>'seller_rank')::INTEGER
        ELSE NULL
    END,
    updated_at = NOW()
FROM stg.lingxing_listing l
JOIN mdm.store s ON s.attributes->>'lingxing_sid' = l.sid::text
WHERE cl.store_id = s.store_id
  AND cl.seller_sku = l.seller_sku;

-- 3. 重建视图
DROP VIEW IF EXISTS ads_cn."商品Listing总览" CASCADE;
DROP VIEW IF EXISTS ads.product_listing_overview CASCADE;

CREATE VIEW ads.product_listing_overview AS
SELECT
    s.store_name,
    s.country_name,
    cl.seller_sku as msku,
    cl.asin,
    cl.parent_asin,
    COALESCE(cl.attributes->>'local_sku', ps.business_sku) AS sku,
    ps.sku_name,

    COALESCE(pst.style_code, extract_style_code_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku))) AS style_code,
    COALESCE(cw.colorway_code, extract_style_code_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku)) || '-' || extract_color_code_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku))) AS colorway_code,
    COALESCE(ps.color_code, extract_color_code_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku))) AS color_code,
    COALESCE(ps.size_code, extract_size_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku))) AS size_code,
    sc.size_name,

    CASE WHEN jsonb_array_length(COALESCE(cl.attributes->'operator_info', '[]'::jsonb)) > 0
         THEN cl.attributes->'operator_info'->0->>'principal_name' END AS operator_name,

    cl.brand_name,
    cl.category_name,
    cl.best_seller_rank,
    cl.fba_available_qty,
    cl.fba_reserved_qty,
    cl.sales_30d_qty,
    cl.sales_30d_amount,
    cl.review_count,
    cl.rating_score,

    cl.current_price,
    cl.currency_code,
    CASE cl.status WHEN 'active' THEN 'active' WHEN 'inactive' THEN 'inactive' WHEN 'deleted' THEN 'deleted' ELSE 'unknown' END AS listing_status,

    cl.main_image_url AS amazon_main_image,
    CASE WHEN cl.asin IS NOT NULL THEN 'https://www.amazon.com/dp/' || cl.asin END AS amazon_url,
    cl.item_title,
    cl.source_updated_at

FROM mdm.channel_listing cl
JOIN mdm.store s ON s.store_id = cl.store_id
LEFT JOIN mdm.product_sku ps ON ps.product_sku_id = cl.product_sku_id
LEFT JOIN mdm.product_colorway cw ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN mdm.product_style pst ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.size_code sc ON sc.size_code = COALESCE(ps.size_code, extract_size_from_sku(COALESCE(cl.attributes->>'local_sku', ps.business_sku)));

-- 中文视图
CREATE VIEW ads_cn."商品Listing总览" AS
SELECT
    store_name AS "店铺名称",
    country_name AS "国家或站点",
    msku AS "亚马逊SKU_MSKU",
    asin AS "ASIN",
    parent_asin AS "父ASIN",
    sku AS "SKU",
    sku_name AS "商品名称",
    style_code AS "款号Model",
    colorway_code AS "SPU花色",
    color_code AS "颜色码",
    size_code AS "尺码码",
    size_name AS "尺码名",
    operator_name AS "运营负责人",
    brand_name AS "品牌",
    category_name AS "分类",
    best_seller_rank AS "类目排名",
    fba_available_qty AS "可售库存",
    fba_reserved_qty AS "预留库存",
    sales_30d_qty AS "30天销量",
    sales_30d_amount AS "30天销售额",
    review_count AS "评论数",
    rating_score AS "评分",
    current_price AS "当前售价",
    currency_code AS "币种",
    CASE listing_status WHEN 'active' THEN '在售' WHEN 'inactive' THEN '停售' WHEN 'deleted' THEN '已删除' ELSE '未知' END AS "Listing状态",
    amazon_main_image AS "Amazon主图",
    amazon_url AS "Amazon商品链接",
    item_title AS "商品标题",
    source_updated_at AS "来源更新时间"
FROM ads.product_listing_overview;

COMMIT;
