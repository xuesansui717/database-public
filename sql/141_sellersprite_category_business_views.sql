-- 141_sellersprite_category_business_views.sql
--
-- 140 先保证原始市场指标完整落库；本迁移把最常用的类目规模、价格带和每日需求
-- 从 JSON 展开为可直接查询的 ADS/中文视图。只增/替换视图，不改任何采集事实。

BEGIN;

CREATE OR REPLACE VIEW ads.sellersprite_category_summary_monthly AS
WITH research AS (
    SELECT
        m.report_month,
        m.marketplace,
        m.node_id_path,
        n.node_label_path,
        n.node_label_path_locale,
        m.payload->'items'->0 AS item,
        m.ingested_at
    FROM stg.sellersprite_market_monthly AS m
    LEFT JOIN meta.sellersprite_category_node AS n
      ON n.marketplace=m.marketplace AND n.node_id_path=m.node_id_path
    WHERE m.metric_code='market_research'
), demand AS (
    SELECT
        m.report_month,
        m.marketplace,
        m.node_id_path,
        NULLIF(m.payload->>'asinCount','')::bigint AS demand_asin_count,
        NULLIF(m.payload->>'returnRatio','')::numeric AS return_ratio,
        NULLIF(m.payload->>'avgReturnRatio','')::numeric AS avg_return_ratio,
        NULLIF(m.payload->>'searchToPurchaseRatio','')::numeric AS search_to_purchase_ratio,
        NULLIF(m.payload->>'avgSearchToPurchaseRatio','')::numeric AS avg_search_to_purchase_ratio
    FROM stg.sellersprite_market_monthly AS m
    WHERE m.metric_code='market_product_demand_trend'
), trend AS (
    SELECT
        m.report_month,
        m.marketplace,
        m.node_id_path,
        min((x->>'date')::date) AS trend_start_date,
        max((x->>'date')::date) AS trend_end_date,
        avg(NULLIF(x->>'glanceViews','')::numeric) AS avg_daily_glance_views,
        min(NULLIF(x->>'glanceViews','')::bigint) AS min_daily_glance_views,
        max(NULLIF(x->>'glanceViews','')::bigint) AS max_daily_glance_views,
        (array_agg(NULLIF(x->>'glanceViews','')::bigint ORDER BY (x->>'date')::date))[1]
            AS start_glance_views,
        (array_agg(NULLIF(x->>'glanceViews','')::bigint ORDER BY (x->>'date')::date DESC))[1]
            AS end_glance_views
    FROM stg.sellersprite_market_monthly AS m
    CROSS JOIN LATERAL jsonb_array_elements(COALESCE(m.payload->'items','[]'::jsonb)) AS x
    WHERE m.metric_code='market_product_demand_trend'
    GROUP BY m.report_month,m.marketplace,m.node_id_path
)
SELECT
    r.report_month,
    r.marketplace,
    r.node_id_path,
    r.node_label_path,
    r.node_label_path_locale,
    NULLIF(r.item->>'currency','') AS currency_code,
    NULLIF(r.item->>'totalProducts','')::bigint AS total_products,
    NULLIF(r.item->>'totalUnits','')::bigint AS estimated_total_units,
    NULLIF(r.item->>'totalRevenue','')::numeric AS estimated_total_revenue,
    NULLIF(r.item->>'avgPrice','')::numeric AS average_price,
    NULLIF(r.item->>'avgUnits','')::numeric AS average_units,
    NULLIF(r.item->>'avgRevenue','')::numeric AS average_revenue,
    NULLIF(r.item->>'avgBsr','')::numeric AS average_bsr,
    NULLIF(r.item->>'avgRating','')::numeric AS average_rating,
    NULLIF(r.item->>'avgRatings','')::numeric AS average_ratings_count,
    NULLIF(r.item->>'avgProfit','')::numeric AS average_profit_rate,
    NULLIF(r.item->>'brands','')::bigint AS brand_count,
    NULLIF(r.item->>'sellers','')::bigint AS seller_count,
    NULLIF(r.item->>'fbaProportion','')::numeric AS fba_proportion,
    NULLIF(r.item->>'fbmProportion','')::numeric AS fbm_proportion,
    NULLIF(r.item->>'amazonSelfProportion','')::numeric AS amazon_self_proportion,
    NULLIF(r.item->>'ebcProportion','')::numeric AS ebc_proportion,
    NULLIF(r.item->>'l1NewRatio','')::numeric AS new_1m_ratio,
    NULLIF(r.item->>'l3NewRatio','')::numeric AS new_3m_ratio,
    NULLIF(r.item->>'l6NewRatio','')::numeric AS new_6m_ratio,
    NULLIF(r.item->>'l12NewRatio','')::numeric AS new_12m_ratio,
    NULLIF(r.item->>'top10ProductCrn','')::numeric AS top10_product_concentration,
    NULLIF(r.item->>'top10BrandCrn','')::numeric AS top10_brand_concentration,
    NULLIF(r.item->>'top10SellerCrn','')::numeric AS top10_seller_concentration,
    COALESCE(d.return_ratio, NULLIF(r.item->>'returnRatio','')::numeric) AS return_ratio,
    COALESCE(d.avg_return_ratio, NULLIF(r.item->>'avgReturnRatio','')::numeric) AS average_return_ratio,
    COALESCE(d.search_to_purchase_ratio,
             NULLIF(r.item->>'searchToPurchaseRatio','')::numeric) AS search_to_purchase_ratio,
    d.avg_search_to_purchase_ratio,
    d.demand_asin_count,
    t.trend_start_date,
    t.trend_end_date,
    t.avg_daily_glance_views,
    t.min_daily_glance_views,
    t.max_daily_glance_views,
    t.start_glance_views,
    t.end_glance_views,
    CASE WHEN t.start_glance_views > 0
         THEN (t.end_glance_views-t.start_glance_views)::numeric/t.start_glance_views
    END AS glance_views_change_rate,
    r.ingested_at
FROM research AS r
LEFT JOIN demand AS d USING(report_month,marketplace,node_id_path)
LEFT JOIN trend AS t USING(report_month,marketplace,node_id_path);

COMMENT ON VIEW ads.sellersprite_category_summary_monthly IS
    '卖家精灵外部类目月度摘要：一行一个月份×站点×末级类目；销量/销售额均为市场估算';
COMMENT ON COLUMN ads.sellersprite_category_summary_monthly.estimated_total_units IS
    '卖家精灵估算的类目月销量，不是公司自家实绩';
COMMENT ON COLUMN ads.sellersprite_category_summary_monthly.estimated_total_revenue IS
    '卖家精灵估算的类目月销售额，金额按currency_code，不得跨币种相加';
COMMENT ON COLUMN ads.sellersprite_category_summary_monthly.glance_views_change_rate IS
    '需求趋势窗口首末日glanceViews变化率，0~1比率；不是销量增长率';

CREATE OR REPLACE VIEW ads.sellersprite_category_demand_daily AS
SELECT
    m.report_month,
    m.marketplace,
    m.node_id_path,
    n.node_label_path,
    (x->>'date')::date AS demand_date,
    NULLIF(x->>'glanceViews','')::bigint AS glance_views,
    m.ingested_at
FROM stg.sellersprite_market_monthly AS m
LEFT JOIN meta.sellersprite_category_node AS n
  ON n.marketplace=m.marketplace AND n.node_id_path=m.node_id_path
CROSS JOIN LATERAL jsonb_array_elements(COALESCE(m.payload->'items','[]'::jsonb)) AS x
WHERE m.metric_code='market_product_demand_trend';

COMMENT ON VIEW ads.sellersprite_category_demand_daily IS
    '卖家精灵类目需求日趋势：报告月份×类目×日期的glanceViews；用于判断市场热度变化';

CREATE OR REPLACE VIEW ads.sellersprite_category_price_distribution_monthly AS
SELECT
    m.report_month,
    m.marketplace,
    m.node_id_path,
    n.node_label_path,
    x->>'label' AS price_range,
    NULLIF(x->>'products','')::bigint AS product_count,
    NULLIF(x->>'units','')::bigint AS estimated_units,
    NULLIF(x->>'revenue','')::numeric AS estimated_revenue,
    NULLIF(x->>'unitsRatio','')::numeric AS units_ratio,
    m.ingested_at
FROM stg.sellersprite_market_monthly AS m
LEFT JOIN meta.sellersprite_category_node AS n
  ON n.marketplace=m.marketplace AND n.node_id_path=m.node_id_path
CROSS JOIN LATERAL jsonb_array_elements(COALESCE(m.payload,'[]'::jsonb)) AS x
WHERE m.metric_code='market_price_distribution';

COMMENT ON VIEW ads.sellersprite_category_price_distribution_monthly IS
    '卖家精灵类目价格带月报：月份×末级类目×价格区间，销量和销售额为市场估算';

DROP VIEW ads_cn."类目市场月报";
CREATE VIEW ads_cn."类目市场月报" AS
SELECT
    report_month AS "月份",
    marketplace AS "站点",
    node_id_path AS "类目节点路径",
    node_label_path AS "类目路径",
    node_label_path_locale AS "中文类目路径",
    currency_code AS "币种",
    total_products AS "商品数",
    estimated_total_units AS "市场估算月销量",
    estimated_total_revenue AS "市场估算月销售额",
    average_price AS "平均价格",
    average_units AS "商品平均月销量",
    average_revenue AS "商品平均月销售额",
    average_bsr AS "平均BSR",
    average_rating AS "平均评分",
    average_ratings_count AS "平均评分数",
    average_profit_rate AS "平均毛利率",
    brand_count AS "品牌数",
    seller_count AS "卖家数",
    fba_proportion AS "FBA占比",
    fbm_proportion AS "FBM占比",
    amazon_self_proportion AS "Amazon自营占比",
    ebc_proportion AS "A+占比",
    new_1m_ratio AS "近1月新品占比",
    new_3m_ratio AS "近3月新品占比",
    new_6m_ratio AS "近6月新品占比",
    new_12m_ratio AS "近12月新品占比",
    top10_product_concentration AS "Top10商品集中度",
    top10_brand_concentration AS "Top10品牌集中度",
    top10_seller_concentration AS "Top10卖家集中度",
    return_ratio AS "退货率",
    search_to_purchase_ratio AS "搜索购买比",
    avg_daily_glance_views AS "日均市场热度",
    glance_views_change_rate AS "市场热度首末变化率",
    ingested_at AS "采集时间"
FROM ads.sellersprite_category_summary_monthly;

COMMENT ON VIEW ads_cn."类目市场月报" IS
    '外部类目月报：一行一个末级类目；销量/销售额为卖家精灵估算，不得与公司实绩混算';

CREATE OR REPLACE VIEW ads_cn."类目需求趋势日表" AS
SELECT
    report_month AS "报告月份",
    marketplace AS "站点",
    node_id_path AS "类目节点路径",
    node_label_path AS "类目路径",
    demand_date AS "日期",
    glance_views AS "市场热度",
    ingested_at AS "采集时间"
FROM ads.sellersprite_category_demand_daily;

CREATE OR REPLACE VIEW ads_cn."类目价格带月报" AS
SELECT
    report_month AS "月份",
    marketplace AS "站点",
    node_id_path AS "类目节点路径",
    node_label_path AS "类目路径",
    price_range AS "价格区间",
    product_count AS "商品数",
    estimated_units AS "市场估算月销量",
    estimated_revenue AS "市场估算月销售额",
    units_ratio AS "销量占比",
    ingested_at AS "采集时间"
FROM ads.sellersprite_category_price_distribution_monthly;

GRANT SELECT ON
    ads.sellersprite_category_summary_monthly,
    ads.sellersprite_category_demand_daily,
    ads.sellersprite_category_price_distribution_monthly
TO ro_metabase, ro_codex, ro_all;
GRANT SELECT ON
    ads_cn."类目市场月报",
    ads_cn."类目需求趋势日表",
    ads_cn."类目价格带月报"
TO ro_metabase, ro_codex, ro_all;

COMMIT;
