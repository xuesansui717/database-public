-- 037_lingxing_product_reviews.sql
-- Amazon商品Review明细、Listing/SKU多值关联、评价分析及AI退货证据。
-- 买家邮箱/订单号/作者等字段仅保留在受限ODS原始信封，不进入STG/DWD/ADS。

BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint,
    source_key_fields, settings
)
SELECT
    ss.source_system_id,
    'product_review',
    '领星商品Review明细',
    '/basicOpen/openapi/service/v3/data/mws/reviews',
    ARRAY['review_id']::text[],
    '{"grain":"amazon review","initial_backfill_days":365,"daily_update_lookback_days":7,"page_size":200,"pii_policy":"buyer/order fields remain ODS-only"}'::jsonb
FROM meta.source_system AS ss
WHERE ss.source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, settings
)
VALUES (
    'lingxing',
    'lingxing_product_review',
    '领星商品Review明细同步',
    '/basicOpen/openapi/service/v3/data/mws/reviews',
    'dwd.fact_product_review',
    'daily 09:00 Asia/Shanghai',
    '{"frequency":"daily","date_field":"last_update_time","lookback_days":7,"page_size":200}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

CREATE TABLE IF NOT EXISTS stg.lingxing_product_review (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    review_id text,
    asin text,
    seller_skus text[] NOT NULL DEFAULT '{}',
    parent_asins text[] NOT NULL DEFAULT '{}',
    seller_names text[] NOT NULL DEFAULT '{}',
    item_names text[] NOT NULL DEFAULT '{}',
    local_skus text[] NOT NULL DEFAULT '{}',
    local_info jsonb NOT NULL DEFAULT '[]'::jsonb,
    marketplace text,
    star numeric(3, 1),
    review_title text,
    review_content text,
    review_likes integer,
    review_url text,
    small_image_url text,
    image_urls jsonb NOT NULL DEFAULT '[]'::jsonb,
    video_urls jsonb NOT NULL DEFAULT '[]'::jsonb,
    review_date date,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    crawled_at timestamptz,
    review_modified_status integer,
    processing_status integer,
    is_verified_purchase boolean,
    is_early_reviewer boolean,
    is_top_contributor boolean,
    is_top_reviewer boolean,
    is_vine boolean,
    tags jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_lingxing_review_date
    ON stg.lingxing_product_review (review_date DESC);
CREATE INDEX IF NOT EXISTS idx_lingxing_review_asin
    ON stg.lingxing_product_review (asin);
CREATE INDEX IF NOT EXISTS idx_lingxing_review_updated
    ON stg.lingxing_product_review (source_updated_at DESC);

CREATE TABLE IF NOT EXISTS dwd.fact_product_review (
    product_review_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    review_id text,
    primary_product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    asin text,
    parent_asins text[] NOT NULL DEFAULT '{}',
    seller_skus text[] NOT NULL DEFAULT '{}',
    local_skus text[] NOT NULL DEFAULT '{}',
    marketplace text,
    star numeric(3, 1),
    review_title text,
    review_content text,
    review_likes integer,
    review_url text,
    small_image_url text,
    image_urls jsonb NOT NULL DEFAULT '[]'::jsonb,
    video_urls jsonb NOT NULL DEFAULT '[]'::jsonb,
    review_date date,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    crawled_at timestamptz,
    review_modified_status integer,
    processing_status integer,
    is_verified_purchase boolean,
    is_early_reviewer boolean,
    is_top_contributor boolean,
    is_top_reviewer boolean,
    is_vine boolean,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_product_review_date
    ON dwd.fact_product_review (review_date DESC);
CREATE INDEX IF NOT EXISTS idx_product_review_asin
    ON dwd.fact_product_review (asin, review_date DESC);
CREATE INDEX IF NOT EXISTS idx_product_review_primary_sku
    ON dwd.fact_product_review (primary_product_sku_id, review_date DESC);

CREATE TABLE IF NOT EXISTS dwd.bridge_product_review_listing (
    product_review_id bigint NOT NULL
        REFERENCES dwd.fact_product_review(product_review_id) ON DELETE CASCADE,
    channel_listing_id bigint NOT NULL
        REFERENCES mdm.channel_listing(channel_listing_id),
    store_id bigint NOT NULL REFERENCES mdm.store(store_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    match_method text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (product_review_id, channel_listing_id)
);

CREATE INDEX IF NOT EXISTS idx_review_listing_listing
    ON dwd.bridge_product_review_listing (channel_listing_id, product_review_id);
CREATE INDEX IF NOT EXISTS idx_review_listing_product
    ON dwd.bridge_product_review_listing (product_sku_id, product_review_id);

CREATE OR REPLACE VIEW dws.product_review_daily AS
SELECT
    r.review_date,
    b.product_sku_id,
    b.store_id,
    b.channel_listing_id,
    r.asin,
    count(DISTINCT r.product_review_id) AS review_count,
    count(DISTINCT r.product_review_id) FILTER (WHERE r.star <= 3)
        AS low_rating_review_count,
    avg(r.star) AS average_star,
    count(DISTINCT r.product_review_id) FILTER (WHERE r.star = 1) AS one_star_count,
    count(DISTINCT r.product_review_id) FILTER (WHERE r.star = 2) AS two_star_count,
    count(DISTINCT r.product_review_id) FILTER (WHERE r.star = 3) AS three_star_count,
    count(DISTINCT r.product_review_id) FILTER (WHERE r.star = 4) AS four_star_count,
    count(DISTINCT r.product_review_id) FILTER (WHERE r.star = 5) AS five_star_count
FROM dwd.fact_product_review AS r
JOIN dwd.bridge_product_review_listing AS b
  ON b.product_review_id = r.product_review_id
WHERE COALESCE(r.review_modified_status, 0) <> -1
GROUP BY
    r.review_date, b.product_sku_id, b.store_id,
    b.channel_listing_id, r.asin;

CREATE OR REPLACE VIEW ads.product_review_detail AS
SELECT
    r.product_review_id,
    r.review_id,
    r.review_date,
    r.asin,
    r.parent_asins,
    r.seller_skus,
    r.local_skus,
    r.marketplace,
    r.star,
    r.review_title,
    r.review_content,
    r.review_likes,
    r.review_url,
    r.image_urls,
    r.video_urls,
    r.is_verified_purchase,
    r.is_vine,
    r.review_modified_status,
    COALESCE(r.review_modified_status, 0) <> -1 AS is_active,
    linked.channel_listing_ids,
    linked.store_names,
    linked.mskus,
    linked.product_sku_ids,
    linked.skus,
    linked.current_operators,
    r.source_updated_at,
    r.last_seen_at AS synced_at
FROM dwd.fact_product_review AS r
LEFT JOIN LATERAL (
    SELECT
        array_agg(DISTINCT b.channel_listing_id ORDER BY b.channel_listing_id)
            AS channel_listing_ids,
        array_agg(DISTINCT s.store_name ORDER BY s.store_name)
            FILTER (WHERE s.store_name IS NOT NULL) AS store_names,
        array_agg(DISTINCT cl.seller_sku ORDER BY cl.seller_sku)
            FILTER (WHERE cl.seller_sku IS NOT NULL) AS mskus,
        array_agg(DISTINCT b.product_sku_id ORDER BY b.product_sku_id)
            FILTER (WHERE b.product_sku_id IS NOT NULL) AS product_sku_ids,
        array_agg(DISTINCT ps.business_sku ORDER BY ps.business_sku)
            FILTER (WHERE ps.business_sku IS NOT NULL) AS skus,
        array_agg(DISTINCT e.full_name ORDER BY e.full_name)
            FILTER (WHERE e.full_name IS NOT NULL) AS current_operators
    FROM dwd.bridge_product_review_listing AS b
    JOIN mdm.channel_listing AS cl
      ON cl.channel_listing_id = b.channel_listing_id
    JOIN mdm.store AS s ON s.store_id = b.store_id
    LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = b.product_sku_id
    LEFT JOIN mdm.channel_listing_owner_assignment AS a
      ON a.channel_listing_id = b.channel_listing_id
     AND a.role_code = 'operator' AND a.is_current
    LEFT JOIN mdm.employee AS e ON e.employee_id = a.employee_id
    WHERE b.product_review_id = r.product_review_id
) AS linked ON true;

CREATE OR REPLACE VIEW ads.product_review_monitor AS
WITH review_sku AS (
    SELECT DISTINCT
        b.product_sku_id,
        r.product_review_id,
        r.review_date,
        r.star
    FROM dwd.fact_product_review AS r
    JOIN dwd.bridge_product_review_listing AS b
      ON b.product_review_id = r.product_review_id
    WHERE b.product_sku_id IS NOT NULL
      AND COALESCE(r.review_modified_status, 0) <> -1
)
SELECT
    x.product_sku_id,
    ps.business_sku AS sku,
    ps.sku_name,
    pst.style_code,
    cw.colorway_code,
    ps.color_code,
    ps.size_code,
    count(*) FILTER (WHERE x.review_date >= CURRENT_DATE - 29)
        AS review_count_30d,
    count(*) FILTER (
        WHERE x.review_date >= CURRENT_DATE - 29 AND x.star <= 3
    ) AS low_rating_review_count_30d,
    avg(x.star) FILTER (WHERE x.review_date >= CURRENT_DATE - 29)
        AS average_star_30d,
    count(*) FILTER (WHERE x.review_date >= CURRENT_DATE - 89)
        AS review_count_90d,
    count(*) FILTER (
        WHERE x.review_date >= CURRENT_DATE - 89 AND x.star <= 3
    ) AS low_rating_review_count_90d,
    avg(x.star) FILTER (WHERE x.review_date >= CURRENT_DATE - 89)
        AS average_star_90d,
    count(*) AS review_count_loaded,
    count(*) FILTER (WHERE x.star <= 3) AS low_rating_review_count_loaded,
    avg(x.star) AS average_star_loaded,
    max(x.review_date) AS latest_review_date
FROM review_sku AS x
JOIN mdm.product_sku AS ps ON ps.product_sku_id = x.product_sku_id
LEFT JOIN mdm.product_style AS pst
  ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.product_colorway AS cw
  ON cw.product_colorway_id = ps.product_colorway_id
GROUP BY
    x.product_sku_id, ps.business_sku, ps.sku_name,
    pst.style_code, cw.colorway_code, ps.color_code, ps.size_code;

CREATE OR REPLACE VIEW ads_cn."商品评价明细" AS
SELECT
    review_date AS "评价日期",
    star AS "星级",
    review_title AS "评价标题",
    review_content AS "评价内容",
    asin AS "ASIN",
    marketplace AS "国家",
    array_to_string(mskus, ', ') AS "MSKU",
    array_to_string(skus, ', ') AS "SKU",
    array_to_string(store_names, ', ') AS "店铺",
    array_to_string(current_operators, ', ') AS "当前运营负责人",
    is_verified_purchase AS "VP评价",
    is_vine AS "Vine评价",
    jsonb_array_length(image_urls) AS "图片数",
    jsonb_array_length(video_urls) AS "视频数",
    review_url AS "评价链接",
    is_active AS "评价仍有效",
    synced_at AS "同步时间"
FROM ads.product_review_detail;

CREATE OR REPLACE VIEW ads_cn."商品评价分析" AS
SELECT
    sku AS "SKU",
    sku_name AS "商品名称",
    style_code AS "款号Model",
    colorway_code AS "SPU花色",
    color_code AS "颜色码",
    size_code AS "尺码码",
    review_count_30d AS "近30天评价数",
    low_rating_review_count_30d AS "近30天1至3星评价数",
    average_star_30d AS "近30天平均星级",
    review_count_90d AS "近90天评价数",
    low_rating_review_count_90d AS "近90天1至3星评价数",
    average_star_90d AS "近90天平均星级",
    review_count_loaded AS "已加载评价数",
    low_rating_review_count_loaded AS "已加载1至3星评价数",
    average_star_loaded AS "已加载平均星级",
    latest_review_date AS "最近评价日期"
FROM ads.product_review_monitor;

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
        count(*) FILTER (WHERE NULLIF(trim(d.customer_comment), '') IS NOT NULL)
            AS comment_count_30d,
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
    rv.latest_product_review_date
FROM returns_30d AS r
LEFT JOIN sales_30d AS s ON s.channel_listing_id = r.channel_listing_id
LEFT JOIN ads.voc_risk_monitor AS v
  ON v.channel_listing_id = r.channel_listing_id
LEFT JOIN review_metrics AS rv ON rv.product_sku_id = r.product_sku_id;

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
    latest_product_review_date AS "最近商品评价日期"
FROM ads.return_owner_worklist;

COMMENT ON TABLE stg.lingxing_product_review IS
    '领星商品Review结构化明细；source_payload已剔除买家/订单等敏感字段，完整原始响应仅在ODS';
COMMENT ON TABLE dwd.fact_product_review IS
    'Amazon商品Review最低粒度事实，以review_id幂等更新并保留改评/删评状态';
COMMENT ON TABLE dwd.bridge_product_review_listing IS
    '一个Review到多个店铺Listing/SKU的关系，避免把ASIN级评价误当成单一MSKU评价';
COMMENT ON VIEW ads.product_review_detail IS
    '不含买家身份、邮箱和订单号的商品评价分析明细';

GRANT SELECT, INSERT, UPDATE, DELETE
    ON stg.lingxing_product_review,
       dwd.fact_product_review,
       dwd.bridge_product_review_listing
    TO rw_sync;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA stg, dwd TO rw_sync;
GRANT SELECT ON dws.product_review_daily TO rw_sync, ro_ai;
GRANT SELECT ON ads.product_review_detail,
                ads.product_review_monitor,
                ads.return_owner_worklist
    TO rw_sync, ro_ai;
GRANT SELECT ON ads.product_review_monitor,
                ads_cn."商品评价分析",
                ads_cn."商品评价明细",
                ads_cn."运营退货问题清单"
    TO ro_metabase;
GRANT SELECT ON ads_cn."商品评价分析",
                ads_cn."商品评价明细",
                ads_cn."运营退货问题清单"
    TO rw_sync, ro_ai;

COMMIT;
