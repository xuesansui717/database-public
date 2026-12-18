BEGIN;

-- Add broad Listing-level rating/review signals to the AI return worklist.
-- These are current Listing aggregates, not individual Review text and not a
-- substitute for Amazon VOC/NCX.
CREATE OR REPLACE VIEW ads.return_owner_worklist AS
WITH sales_30d AS (
    SELECT channel_listing_id, sum(units_sold) AS units_sold_30d
    FROM dws.msku_sales_daily
    WHERE sales_date >= CURRENT_DATE - 29
    GROUP BY channel_listing_id
),
returns_30d AS (
    SELECT
        d.store_id, d.store_name, d.current_operator,
        d.channel_listing_id, d.product_sku_id, d.msku, d.sku,
        d.sku_name, d.style_code, d.colorway_code, d.size_code,
        COALESCE(d.ai_reason_category, d.return_reason, 'UNKNOWN')
            AS analysis_reason,
        count(*) AS return_event_count_30d,
        sum(COALESCE(d.quantity, 0)) AS returned_units_30d,
        count(DISTINCT d.amazon_order_id) AS returned_orders_30d,
        count(*) FILTER (
            WHERE NULLIF(trim(d.customer_comment), '') IS NOT NULL
        ) AS comment_count_30d,
        max(d.return_local_date) AS latest_return_date
    FROM ads.return_analysis_detail AS d
    WHERE d.return_local_date >= CURRENT_DATE - 29
    GROUP BY
        d.store_id, d.store_name, d.current_operator,
        d.channel_listing_id, d.product_sku_id, d.msku, d.sku,
        d.sku_name, d.style_code, d.colorway_code, d.size_code,
        COALESCE(d.ai_reason_category, d.return_reason, 'UNKNOWN')
),
review_sku AS (
    SELECT DISTINCT
        b.product_sku_id,
        r.product_review_id,
        r.review_date,
        r.star
    FROM dwd.bridge_product_review_listing AS b
    JOIN dwd.fact_product_review AS r
      ON r.product_review_id = b.product_review_id
    WHERE b.product_sku_id IS NOT NULL
      AND COALESCE(r.review_modified_status, 0) <> -1
),
review_metrics AS (
    SELECT
        product_sku_id,
        count(*) FILTER (
            WHERE review_date >= CURRENT_DATE - 89
        ) AS product_review_count_90d,
        count(*) FILTER (
            WHERE review_date >= CURRENT_DATE - 89 AND star <= 3
        ) AS low_rating_review_count_90d,
        avg(star) FILTER (
            WHERE review_date >= CURRENT_DATE - 89
        ) AS product_review_average_star_90d,
        max(review_date) AS latest_product_review_date
    FROM review_sku
    GROUP BY product_sku_id
)
SELECT
    r.*,
    COALESCE(s.units_sold_30d, 0) AS units_sold_30d,
    CASE WHEN COALESCE(s.units_sold_30d, 0) > 0
         THEN round(r.returned_units_30d * 100.0 / s.units_sold_30d, 4)
    END AS period_return_to_sales_percent,
    v.pcx_health_text AS voc_health,
    v.ncx_rate AS voc_ncx_rate,
    v.ncx_count AS voc_ncx_count,
    v.order_count AS voc_order_count,
    v.most_common_return_reason_bucket AS voc_primary_return_reason,
    v.return_badge AS voc_return_badge,
    v.return_rate AS voc_return_rate,
    v.risk_level AS voc_risk_level,
    v.event_date AS voc_event_date,
    COALESCE(rv.product_review_count_90d, 0) AS product_review_count_90d,
    COALESCE(rv.low_rating_review_count_90d, 0)
        AS low_rating_review_count_90d,
    rv.product_review_average_star_90d,
    rv.latest_product_review_date,
    cl.review_count AS listing_review_count,
    cl.rating_score AS listing_rating_score
FROM returns_30d AS r
LEFT JOIN sales_30d AS s ON s.channel_listing_id = r.channel_listing_id
LEFT JOIN ads.voc_risk_monitor AS v
  ON v.channel_listing_id = r.channel_listing_id
LEFT JOIN review_metrics AS rv ON rv.product_sku_id = r.product_sku_id
LEFT JOIN mdm.channel_listing AS cl
  ON cl.channel_listing_id = r.channel_listing_id;

CREATE OR REPLACE VIEW ads_cn."运营退货问题清单" AS
SELECT
    current_operator AS "当前运营负责人", store_name AS "店铺名称",
    msku AS "MSKU", sku AS "SKU", sku_name AS "商品名称",
    style_code AS "款号Model", colorway_code AS "SPU花色",
    size_code AS "尺码码", analysis_reason AS "退货原因",
    return_event_count_30d AS "近30天退货记录数",
    returned_units_30d AS "近30天退货数量",
    returned_orders_30d AS "近30天退货订单数",
    comment_count_30d AS "近30天有评论记录数",
    units_sold_30d AS "近30天销量",
    period_return_to_sales_percent AS "同期退货量销量比_百分比",
    latest_return_date AS "最近退货日期",
    voc_health AS "买家之声满意度",
    voc_ncx_rate * 100 AS "买家之声不满意率_百分比",
    voc_ncx_count AS "买家之声不满意订单数",
    voc_order_count AS "买家之声订单数",
    voc_primary_return_reason AS "买家之声主要退货原因",
    voc_return_badge AS "买家之声退货标记",
    voc_return_rate * 100 AS "买家之声退货率_百分比",
    voc_risk_level AS "买家之声风险等级",
    voc_event_date AS "买家之声更新日期",
    product_review_count_90d AS "近90天商品评价数",
    low_rating_review_count_90d AS "近90天1至3星评价数",
    product_review_average_star_90d AS "近90天商品评价平均星级",
    latest_product_review_date AS "最近商品评价日期",
    listing_review_count AS "Listing累计评论数",
    listing_rating_score AS "Listing当前评分"
FROM ads.return_owner_worklist;

COMMENT ON COLUMN ads.return_owner_worklist.listing_review_count IS
    'Listing当前累计评论数，仅作广覆盖趋势信号';
COMMENT ON COLUMN ads.return_owner_worklist.listing_rating_score IS
    'Listing当前评分，不是单条Review星级';

GRANT SELECT ON ads.return_owner_worklist
    TO ro_metabase, ro_ai, rw_sync;
GRANT SELECT ON ads_cn."运营退货问题清单"
    TO ro_metabase, ro_ai, rw_sync;

COMMIT;
