-- 029_sales_operator_dimension.sql
-- 将 Listing 运营负责人带入销量 ADS，支持按运营/店铺/MSKU 联合筛选。

BEGIN;

CREATE OR REPLACE VIEW ads.sales_daily AS
SELECT
    d.sales_date,
    s.store_name,
    s.country_name,
    d.msku,
    d.asin,
    COALESCE(cl.attributes->>'local_sku', ps.business_sku) AS sku,
    ps.sku_name,
    d.currency_code,
    d.order_item_count,
    d.units_sold,
    d.sales_amount,
    CASE
        WHEN d.units_sold <> 0
        THEN d.sales_amount / d.units_sold
    END AS average_selling_price,
    d.calculated_at,
    NULLIF(
        cl.attributes->'operator_info'->0->>'principal_name',
        ''
    ) AS operator_name
FROM dws.msku_sales_daily AS d
JOIN mdm.store AS s ON s.store_id = d.store_id
LEFT JOIN mdm.channel_listing AS cl
  ON cl.channel_listing_id = d.channel_listing_id
LEFT JOIN mdm.product_sku AS ps
  ON ps.product_sku_id = d.product_sku_id;

CREATE OR REPLACE VIEW ads_cn."销售日报" AS
SELECT
    sales_date AS "销售日期",
    store_name AS "店铺名称",
    country_name AS "国家或站点",
    msku AS "MSKU",
    asin AS "ASIN",
    sku AS "SKU",
    sku_name AS "商品名称",
    currency_code AS "币种",
    order_item_count AS "订单项数",
    units_sold AS "销量",
    sales_amount AS "销售额",
    average_selling_price AS "平均售价",
    calculated_at AS "数据刷新时间",
    operator_name AS "运营负责人"
FROM ads.sales_daily;

COMMENT ON COLUMN ads.sales_daily.operator_name
IS 'Listing运营负责人姓名，来源于channel_listing.attributes.operator_info';

COMMENT ON VIEW ads_cn."销售日报"
IS '日期+店铺+子ASIN+MSKU+币种每日销售数据，支持按运营负责人筛选；金额不可跨币种直接相加';

COMMIT;
