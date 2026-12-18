-- 008_fix_parent_asin_chinese.sql
-- 修复：将 Parent_ASIN 改为中文"父ASIN"

BEGIN;

-- 先删除旧视图
DROP VIEW IF EXISTS ads_cn."商品Listing总览";

-- 重新创建视图，修正 Parent_ASIN → 父ASIN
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
    parent_asin AS "父ASIN",           -- 改为中文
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
