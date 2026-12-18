-- 036_lingxing_voice_of_buyer.sql
-- 领星买家之声（Voice of Buyer / NCX）每日快照及退货分析补充指标。
-- 接口只读且不提供日期过滤，因此每日完整分页并保存当日快照。

BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint,
    source_key_fields, settings
)
SELECT
    ss.source_system_id,
    'voice_of_buyer',
    '领星买家之声列表',
    '/basicOpen/customerService/voiceOfBuyer/list',
    ARRAY['sid', 'msku', 'asin', 'fnsku']::text[],
    '{"grain":"store + msku + asin + fnsku current state","refresh":"daily full snapshot","page_size":200,"listing_exists_semantics":"true means listing exists (verified from live response)"}'::jsonb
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
    'lingxing_voice_of_buyer',
    '领星买家之声每日快照',
    '/basicOpen/customerService/voiceOfBuyer/list',
    'dwd.fact_customer_experience_snapshot',
    'daily 08:15 Asia/Shanghai',
    '{"frequency":"daily","mode":"full_snapshot","page_size":200}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

CREATE TABLE IF NOT EXISTS stg.lingxing_voice_of_buyer (
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    sid bigint NOT NULL,
    seller_name text,
    country text,
    image_url text,
    asin text,
    asin_url text,
    title text,
    msku text,
    fnsku text,
    fulfillment_channel text,
    ncx_rate numeric(12, 8),
    ncx_count integer,
    order_count integer,
    most_common_return_reason_bucket text,
    last_action_date date,
    event_date date,
    pcx_health_text text,
    product_name text,
    local_sku text,
    listing_exists boolean,
    star_rating numeric(7, 4),
    return_badge text,
    return_rate numeric(12, 8),
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    is_current boolean NOT NULL DEFAULT true,
    PRIMARY KEY (source_account_id, source_record_id),
    CHECK (ncx_rate IS NULL OR ncx_rate >= 0),
    CHECK (return_rate IS NULL OR return_rate >= 0)
);

CREATE INDEX IF NOT EXISTS idx_lingxing_vob_store_msku
    ON stg.lingxing_voice_of_buyer (sid, msku);
CREATE INDEX IF NOT EXISTS idx_lingxing_vob_event_date
    ON stg.lingxing_voice_of_buyer (event_date DESC);
CREATE INDEX IF NOT EXISTS idx_lingxing_vob_current
    ON stg.lingxing_voice_of_buyer (source_account_id, is_current)
    WHERE is_current;

CREATE TABLE IF NOT EXISTS dwd.fact_customer_experience_snapshot (
    customer_experience_snapshot_id bigint GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    snapshot_date date NOT NULL,
    store_id bigint REFERENCES mdm.store(store_id),
    channel_listing_id bigint
        REFERENCES mdm.channel_listing(channel_listing_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    sid bigint NOT NULL,
    seller_name text,
    country text,
    asin text,
    msku text,
    fnsku text,
    local_sku text,
    title text,
    product_name text,
    image_url text,
    asin_url text,
    fulfillment_channel text,
    ncx_rate numeric(12, 8),
    ncx_count integer,
    order_count integer,
    most_common_return_reason_bucket text,
    last_action_date date,
    event_date date,
    pcx_health_text text,
    listing_exists boolean,
    star_rating numeric(7, 4),
    return_badge text,
    return_rate numeric(12, 8),
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, snapshot_date, source_record_id),
    CHECK (ncx_rate IS NULL OR ncx_rate >= 0),
    CHECK (return_rate IS NULL OR return_rate >= 0)
);

CREATE INDEX IF NOT EXISTS idx_customer_experience_snapshot_listing_date
    ON dwd.fact_customer_experience_snapshot
       (channel_listing_id, snapshot_date DESC);
CREATE INDEX IF NOT EXISTS idx_customer_experience_snapshot_product_date
    ON dwd.fact_customer_experience_snapshot
       (product_sku_id, snapshot_date DESC);
CREATE INDEX IF NOT EXISTS idx_customer_experience_snapshot_risk
    ON dwd.fact_customer_experience_snapshot
       (snapshot_date DESC, pcx_health_text, return_badge);

CREATE OR REPLACE VIEW dws.msku_voc_daily AS
SELECT
    x.snapshot_date,
    x.store_id,
    x.channel_listing_id,
    x.product_sku_id,
    x.sid,
    x.seller_name AS source_store_name,
    x.country AS source_country,
    x.msku,
    x.local_sku,
    x.asin,
    x.fnsku,
    x.fulfillment_channel,
    x.ncx_rate,
    x.ncx_count,
    x.order_count,
    x.most_common_return_reason_bucket,
    x.last_action_date,
    x.event_date,
    x.pcx_health_text,
    x.listing_exists,
    x.star_rating,
    x.return_badge,
    x.return_rate,
    x.sync_run_id,
    x.updated_at
FROM dwd.fact_customer_experience_snapshot AS x;

CREATE OR REPLACE VIEW ads.voc_risk_monitor AS
WITH latest AS (
    SELECT max(snapshot_date) AS snapshot_date
    FROM dws.msku_voc_daily
),
owner AS (
    SELECT
        a.channel_listing_id,
        string_agg(DISTINCT e.full_name, ', ' ORDER BY e.full_name)
            AS current_operator
    FROM mdm.channel_listing_owner_assignment AS a
    JOIN mdm.employee AS e ON e.employee_id = a.employee_id
    WHERE a.role_code = 'operator' AND a.is_current
    GROUP BY a.channel_listing_id
)
SELECT
    v.snapshot_date,
    v.store_id,
    COALESCE(s.store_name, v.source_store_name) AS store_name,
    COALESCE(s.country_name, v.source_country) AS country_name,
    o.current_operator,
    v.channel_listing_id,
    v.product_sku_id,
    v.msku,
    COALESCE(ps.business_sku, v.local_sku) AS sku,
    ps.sku_name,
    pst.style_code,
    cw.colorway_code,
    ps.color_code,
    ps.size_code,
    v.asin,
    v.fnsku,
    v.fulfillment_channel,
    v.ncx_rate,
    v.ncx_count,
    v.order_count,
    v.most_common_return_reason_bucket,
    v.pcx_health_text,
    v.return_badge,
    v.return_rate,
    v.star_rating,
    v.event_date,
    v.last_action_date,
    v.listing_exists,
    CASE
        WHEN v.pcx_health_text = '极差' OR v.return_badge = 'Yes'
            THEN 'critical'
        WHEN v.pcx_health_text = '不合格' OR v.return_badge = 'At_Risk'
            THEN 'high'
        WHEN v.pcx_health_text = '一般' THEN 'medium'
        ELSE 'normal'
    END AS risk_level,
    (v.store_id IS NOT NULL) AS store_mapped,
    (v.channel_listing_id IS NOT NULL) AS listing_mapped,
    (v.product_sku_id IS NOT NULL) AS sku_mapped,
    v.sync_run_id,
    v.updated_at AS synced_at
FROM dws.msku_voc_daily AS v
JOIN latest AS l ON l.snapshot_date = v.snapshot_date
LEFT JOIN mdm.store AS s ON s.store_id = v.store_id
LEFT JOIN mdm.channel_listing AS cl
  ON cl.channel_listing_id = v.channel_listing_id
LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = v.product_sku_id
LEFT JOIN mdm.product_style AS pst
  ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.product_colorway AS cw
  ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN owner AS o ON o.channel_listing_id = v.channel_listing_id;

CREATE OR REPLACE VIEW ads_cn."买家之声风险清单" AS
SELECT
    snapshot_date AS "快照日期",
    current_operator AS "当前运营负责人",
    store_name AS "店铺名称",
    country_name AS "国家",
    msku AS "MSKU",
    sku AS "SKU",
    sku_name AS "商品名称",
    style_code AS "款号Model",
    colorway_code AS "SPU花色",
    size_code AS "尺码码",
    asin AS "ASIN",
    fnsku AS "FNSKU",
    pcx_health_text AS "满意度状况",
    ncx_rate * 100 AS "不满意率_百分比",
    ncx_count AS "不满意订单数",
    order_count AS "订单总数",
    most_common_return_reason_bucket AS "主要退货原因",
    return_badge AS "退货标记",
    return_rate * 100 AS "退货率_百分比",
    star_rating AS "星级评分",
    event_date AS "来源更新日期",
    listing_exists AS "Listing仍存在",
    risk_level AS "风险等级",
    listing_mapped AS "已关联Listing",
    sku_mapped AS "已关联SKU"
FROM ads.voc_risk_monitor;

CREATE OR REPLACE VIEW ads.return_owner_worklist AS
WITH sales_30d AS (
    SELECT channel_listing_id, sum(units_sold) AS units_sold_30d
    FROM dws.msku_sales_daily
    WHERE sales_date >= CURRENT_DATE - 29
    GROUP BY channel_listing_id
),
returns_30d AS (
    SELECT
        d.store_id,
        d.store_name,
        d.current_operator,
        d.channel_listing_id,
        d.product_sku_id,
        d.msku,
        d.sku,
        d.sku_name,
        d.style_code,
        d.colorway_code,
        d.size_code,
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
voc AS (
    SELECT * FROM ads.voc_risk_monitor
)
SELECT
    r.*,
    COALESCE(s.units_sold_30d, 0) AS units_sold_30d,
    CASE
        WHEN COALESCE(s.units_sold_30d, 0) > 0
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
    v.event_date AS voc_event_date
FROM returns_30d AS r
LEFT JOIN sales_30d AS s
  ON s.channel_listing_id = r.channel_listing_id
LEFT JOIN voc AS v
  ON v.channel_listing_id = r.channel_listing_id;

CREATE OR REPLACE VIEW ads_cn."运营退货问题清单" AS
SELECT
    current_operator AS "当前运营负责人",
    store_name AS "店铺名称",
    msku AS "MSKU",
    sku AS "SKU",
    sku_name AS "商品名称",
    style_code AS "款号Model",
    colorway_code AS "SPU花色",
    size_code AS "尺码码",
    analysis_reason AS "退货原因",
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
    voc_event_date AS "买家之声更新日期"
FROM ads.return_owner_worklist;

COMMENT ON TABLE stg.lingxing_voice_of_buyer IS
    '领星买家之声当前状态；每日全量同步，历史由DWD快照保留';
COMMENT ON TABLE dwd.fact_customer_experience_snapshot IS
    '店铺+MSKU+ASIN+FNSKU粒度的买家之声每日快照，NCX/退货率均按0~1比率保存';
COMMENT ON VIEW ads.voc_risk_monitor IS
    '最新买家之声快照的运营风险清单，保留样本订单数避免小样本率值误导';
COMMENT ON COLUMN stg.lingxing_voice_of_buyer.listing_exists IS
    '是否仍存在Listing；实测接口true表示存在，与领星文档文字说明相反';
COMMENT ON COLUMN dwd.fact_customer_experience_snapshot.ncx_rate IS
    '不满意率，0~1比率；展示百分比时乘100';

GRANT SELECT, INSERT, UPDATE, DELETE
    ON stg.lingxing_voice_of_buyer,
       dwd.fact_customer_experience_snapshot
    TO rw_sync;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA stg, dwd TO rw_sync;
GRANT SELECT ON dws.msku_voc_daily TO rw_sync, ro_ai;
GRANT SELECT ON ads.voc_risk_monitor TO ro_metabase, ro_ai, rw_sync;
GRANT SELECT ON ads_cn."买家之声风险清单" TO ro_metabase, ro_ai, rw_sync;
GRANT SELECT ON ads.return_owner_worklist TO ro_metabase, ro_ai, rw_sync;
GRANT SELECT ON ads_cn."运营退货问题清单" TO ro_metabase, ro_ai, rw_sync;

COMMIT;
