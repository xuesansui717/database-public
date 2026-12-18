-- 009_fix_amazon_url_remove_www.sql
-- 修复：去掉 Amazon 商品链接中的 www
-- 原因：amazon.com.mx 等站点的 www 子域名有问题

BEGIN;

-- 重新创建 ads.product_listing_overview 视图，去掉 www
DROP VIEW IF EXISTS ads.product_listing_overview CASCADE;

CREATE VIEW ads.product_listing_overview AS
SELECT
    s.store_name,
    s.country_name,
    pst.style_code,
    cw.colorway_code,
    ps.color_code,
    ps.size_code,
    sc.size_name,
    ps.business_sku,
    ps.sku_name,
    cl.seller_sku,
    cl.parent_asin,
    cl.asin,
    cl.fnsku,
    CASE cl.status
        WHEN 'active' THEN 'active'
        WHEN 'inactive' THEN 'inactive'
        WHEN 'deleted' THEN 'deleted'
        ELSE 'unknown'
    END AS listing_status,
    cl.current_price,
    cl.currency_code,
    CASE
        WHEN mp.domain IS NOT NULL AND cl.asin IS NOT NULL
        THEN 'https://' || mp.domain || '/dp/' || cl.asin
        ELSE NULL
    END AS amazon_url,
    cl.main_image_url AS amazon_main_image,
    cl.source_updated_at
FROM mdm.channel_listing AS cl
JOIN mdm.store AS s ON s.store_id = cl.store_id
LEFT JOIN mdm.marketplace AS mp ON mp.marketplace_id = s.marketplace_id
LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = cl.product_sku_id
LEFT JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN mdm.product_style AS pst ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.size_code AS sc ON sc.size_code = ps.size_code;

COMMENT ON VIEW ads.product_listing_overview IS
    '标准商品与 Amazon Listing 关系总览,含商品详情页链接(amazon_url)与主图 URL(amazon_main_image)';

-- 重新创建 ads_cn 中文视图（因为它依赖 ads.product_listing_overview）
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
    business_sku AS "公司SKU",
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

COMMIT;
