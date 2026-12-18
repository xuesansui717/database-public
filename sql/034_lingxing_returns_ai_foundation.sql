-- 034_lingxing_returns_ai_foundation.sql
-- AI退货分析基础：FBA订单商品、FBA退货事件、AI分类版本和运营查询视图。
-- 不复用001中的旧订单维度模型；全部事实直接关联新MDM内部ID。

BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint,
    source_key_fields, settings
)
SELECT ss.source_system_id, resource.resource_code, resource.resource_name,
       resource.endpoint, resource.source_key_fields, resource.settings
FROM meta.source_system AS ss
CROSS JOIN (
    VALUES
      (
        'fba_order_item',
        '领星FBA订单商品',
        '/erp/sc/data/mws_report/fbaOrders',
        ARRAY['sid', 'amazon_order_item_id', 'shipment_item_id']::text[],
        '{"grain":"amazon fulfilled shipment item","initial_backfill_days":365,"daily_lookback_days":14}'::jsonb
      ),
      (
        'fba_return',
        '领星FBA退货商品',
        '/erp/sc/data/mws_report/refundOrders',
        ARRAY['sid', 'order_id', 'sku', 'return_date', 'license_plate_number']::text[],
        '{"grain":"fba customer return event","initial_backfill_days":365,"daily_update_lookback_days":7}'::jsonb
      )
) AS resource(resource_code, resource_name, endpoint, source_key_fields, settings)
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
VALUES
  (
    'lingxing',
    'lingxing_fba_order_item',
    '领星FBA订单商品同步',
    '/erp/sc/data/mws_report/fbaOrders',
    'dwd.fact_sales_order_item',
    'hourly at minute 10 Asia/Shanghai',
    '{"date_type":1,"lookback_days":14,"page_size":1000}'::jsonb
  ),
  (
    'lingxing',
    'lingxing_fba_return',
    '领星FBA退货商品同步',
    '/erp/sc/data/mws_report/refundOrders',
    'dwd.fact_return_event',
    'every 2 hours at minute 25 Asia/Shanghai',
    '{"date_type":2,"update_lookback_days":7,"page_size":1000}'::jsonb
  )
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

CREATE TABLE IF NOT EXISTS stg.lingxing_fba_order_item (
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    sid bigint NOT NULL,
    amazon_order_id text,
    amazon_order_item_id text,
    shipment_id text,
    shipment_item_id text,
    msku text NOT NULL,
    product_name text,
    purchase_at timestamptz,
    payment_at timestamptz,
    shipment_at timestamptz,
    reporting_at timestamptz,
    estimated_arrival_at timestamptz,
    quantity_shipped integer,
    currency_code text,
    item_price numeric(20, 6),
    item_tax numeric(20, 6),
    shipping_price numeric(20, 6),
    shipping_tax numeric(20, 6),
    gift_wrap_price numeric(20, 6),
    gift_wrap_tax numeric(20, 6),
    item_promotion_discount numeric(20, 6),
    shipping_promotion_discount numeric(20, 6),
    fulfillment_channel text,
    ship_service_level text,
    carrier text,
    tracking_number text,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_lingxing_fba_order_store_date
    ON stg.lingxing_fba_order_item (sid, purchase_at DESC);
CREATE INDEX IF NOT EXISTS idx_lingxing_fba_order_amazon_order
    ON stg.lingxing_fba_order_item (sid, amazon_order_id, msku);

CREATE TABLE IF NOT EXISTS stg.lingxing_fba_return (
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    sid bigint NOT NULL,
    amazon_order_id text,
    msku text NOT NULL,
    local_sku text,
    asin text,
    fnsku text,
    product_name text,
    quantity integer,
    return_at timestamptz,
    return_local_date date,
    purchase_at timestamptz,
    purchase_local_date date,
    source_updated_at timestamptz,
    fulfillment_center_id text,
    detailed_disposition text,
    return_reason text,
    return_status text,
    license_plate_number text,
    customer_comment text,
    remark text,
    tags jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_lingxing_fba_return_store_date
    ON stg.lingxing_fba_return (sid, return_local_date DESC);
CREATE INDEX IF NOT EXISTS idx_lingxing_fba_return_updated
    ON stg.lingxing_fba_return (source_updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_lingxing_fba_return_order
    ON stg.lingxing_fba_return (sid, amazon_order_id, msku);

CREATE TABLE IF NOT EXISTS dwd.fact_sales_order_item (
    sales_order_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    store_id bigint REFERENCES mdm.store(store_id),
    channel_listing_id bigint REFERENCES mdm.channel_listing(channel_listing_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    sid bigint NOT NULL,
    amazon_order_id text,
    amazon_order_item_id text,
    shipment_id text,
    shipment_item_id text,
    msku text NOT NULL,
    product_name text,
    purchase_at timestamptz,
    payment_at timestamptz,
    shipment_at timestamptz,
    reporting_at timestamptz,
    estimated_arrival_at timestamptz,
    quantity_shipped integer,
    currency_code text,
    item_price numeric(20, 6),
    item_tax numeric(20, 6),
    shipping_price numeric(20, 6),
    shipping_tax numeric(20, 6),
    gift_wrap_price numeric(20, 6),
    gift_wrap_tax numeric(20, 6),
    item_promotion_discount numeric(20, 6),
    shipping_promotion_discount numeric(20, 6),
    fulfillment_channel text,
    ship_service_level text,
    carrier text,
    tracking_number text,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_sales_order_item_store_purchase
    ON dwd.fact_sales_order_item (store_id, purchase_at DESC);
CREATE INDEX IF NOT EXISTS idx_sales_order_item_amazon_order
    ON dwd.fact_sales_order_item (store_id, amazon_order_id, msku);
CREATE INDEX IF NOT EXISTS idx_sales_order_item_product
    ON dwd.fact_sales_order_item (product_sku_id, purchase_at DESC);

CREATE TABLE IF NOT EXISTS dwd.fact_return_event (
    return_event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    store_id bigint REFERENCES mdm.store(store_id),
    channel_listing_id bigint REFERENCES mdm.channel_listing(channel_listing_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    sales_order_item_id bigint
        REFERENCES dwd.fact_sales_order_item(sales_order_item_id),
    sid bigint NOT NULL,
    amazon_order_id text,
    msku text NOT NULL,
    local_sku text,
    asin text,
    fnsku text,
    product_name text,
    quantity integer,
    return_at timestamptz,
    return_local_date date,
    purchase_at timestamptz,
    purchase_local_date date,
    source_updated_at timestamptz,
    fulfillment_center_id text,
    detailed_disposition text,
    return_reason text,
    return_status text,
    license_plate_number text,
    customer_comment text,
    remark text,
    tags jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_return_event_store_date
    ON dwd.fact_return_event (store_id, return_local_date DESC);
CREATE INDEX IF NOT EXISTS idx_return_event_listing_date
    ON dwd.fact_return_event (channel_listing_id, return_local_date DESC);
CREATE INDEX IF NOT EXISTS idx_return_event_product_date
    ON dwd.fact_return_event (product_sku_id, return_local_date DESC);
CREATE INDEX IF NOT EXISTS idx_return_event_reason
    ON dwd.fact_return_event (return_reason, return_local_date DESC);
CREATE INDEX IF NOT EXISTS idx_return_event_order
    ON dwd.fact_return_event (store_id, amazon_order_id, msku);

CREATE TABLE IF NOT EXISTS dws.return_ai_classification (
    return_ai_classification_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    return_event_id bigint NOT NULL
        REFERENCES dwd.fact_return_event(return_event_id),
    model_provider text NOT NULL,
    model_name text NOT NULL,
    model_version text NOT NULL,
    taxonomy_version text NOT NULL,
    reason_category text NOT NULL,
    reason_subcategory text,
    size_issue text,
    quality_issue boolean,
    color_issue boolean,
    material_issue boolean,
    sentiment text,
    confidence numeric(7, 6),
    explanation text,
    input_hash text NOT NULL,
    prompt_hash text,
    is_current boolean NOT NULL DEFAULT true,
    classified_at timestamptz NOT NULL DEFAULT now(),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1))
);

CREATE UNIQUE INDEX IF NOT EXISTS uk_return_ai_classification_current
    ON dws.return_ai_classification (return_event_id, taxonomy_version)
    WHERE is_current;

CREATE OR REPLACE VIEW ads.return_analysis_detail AS
SELECT
    r.return_event_id,
    r.return_local_date,
    r.return_at,
    r.purchase_local_date,
    r.amazon_order_id,
    r.store_id,
    s.store_name,
    s.country_name,
    r.channel_listing_id,
    r.product_sku_id,
    r.msku,
    r.local_sku,
    COALESCE(ps.business_sku, r.local_sku) AS sku,
    ps.sku_name,
    pst.style_code,
    cw.colorway_code,
    ps.color_code,
    ps.size_code,
    r.asin,
    r.fnsku,
    r.quantity,
    r.return_reason,
    r.detailed_disposition,
    r.return_status,
    r.customer_comment,
    r.tags,
    history_owner.operator_at_return,
    current_owner.current_operator,
    ai.reason_category AS ai_reason_category,
    ai.reason_subcategory AS ai_reason_subcategory,
    ai.size_issue AS ai_size_issue,
    ai.quality_issue AS ai_quality_issue,
    ai.color_issue AS ai_color_issue,
    ai.material_issue AS ai_material_issue,
    ai.confidence AS ai_confidence,
    ai.model_name AS ai_model_name,
    ai.model_version AS ai_model_version,
    ai.taxonomy_version AS ai_taxonomy_version,
    r.source_updated_at,
    r.last_seen_at AS synced_at
FROM dwd.fact_return_event AS r
LEFT JOIN mdm.store AS s ON s.store_id = r.store_id
LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = r.product_sku_id
LEFT JOIN mdm.product_style AS pst
  ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.product_colorway AS cw
  ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN LATERAL (
    SELECT string_agg(DISTINCT e.full_name, ', ' ORDER BY e.full_name)
        AS operator_at_return
    FROM mdm.channel_listing_owner_assignment AS a
    JOIN mdm.employee AS e ON e.employee_id = a.employee_id
    WHERE a.channel_listing_id = r.channel_listing_id
      AND a.role_code = 'operator'
      AND a.valid_from <= COALESCE(r.return_at, r.return_local_date::timestamptz)
      AND (
          a.valid_to IS NULL
          OR a.valid_to > COALESCE(r.return_at, r.return_local_date::timestamptz)
      )
) AS history_owner ON true
LEFT JOIN LATERAL (
    SELECT string_agg(DISTINCT e.full_name, ', ' ORDER BY e.full_name)
        AS current_operator
    FROM mdm.channel_listing_owner_assignment AS a
    JOIN mdm.employee AS e ON e.employee_id = a.employee_id
    WHERE a.channel_listing_id = r.channel_listing_id
      AND a.role_code = 'operator'
      AND a.is_current
) AS current_owner ON true
LEFT JOIN LATERAL (
    SELECT c.*
    FROM dws.return_ai_classification AS c
    WHERE c.return_event_id = r.return_event_id
      AND c.is_current
    ORDER BY c.classified_at DESC, c.return_ai_classification_id DESC
    LIMIT 1
) AS ai ON true;

CREATE OR REPLACE VIEW ads.return_owner_worklist AS
WITH sales_30d AS (
    SELECT
        channel_listing_id,
        sum(units_sold) AS units_sold_30d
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
)
SELECT
    r.*,
    COALESCE(s.units_sold_30d, 0) AS units_sold_30d,
    CASE
        WHEN COALESCE(s.units_sold_30d, 0) > 0
        THEN round(r.returned_units_30d * 100.0 / s.units_sold_30d, 4)
    END AS period_return_to_sales_percent
FROM returns_30d AS r
LEFT JOIN sales_30d AS s
  ON s.channel_listing_id = r.channel_listing_id;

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
    latest_return_date AS "最近退货日期"
FROM ads.return_owner_worklist;

COMMENT ON TABLE dwd.fact_sales_order_item IS
    '来源无关内部ID的FBA订单商品事实；不保存买家姓名、地址、电话等PII字段';
COMMENT ON TABLE dwd.fact_return_event IS
    '一条FBA customer return商品事件；保留来源键和MDM关联，映射失败也不丢原始数据';
COMMENT ON TABLE dws.return_ai_classification IS
    '退货AI分类版本表；模型、提示和分类体系版本必须可追溯';
COMMENT ON VIEW ads.return_analysis_detail IS
    'AI退货分析受控明细，包含客户原话，仅授权ro_ai，不直接开放给Metabase';
COMMENT ON VIEW ads.return_owner_worklist IS
    '按当前运营、店铺、MSKU、SKU和原因汇总的近30天退货整改清单';
COMMENT ON COLUMN ads.return_owner_worklist.period_return_to_sales_percent IS
    '同期退货量/同期销量，仅作监控比值，不是按原订单cohort计算的正式退货率';

GRANT SELECT, INSERT, UPDATE, DELETE
    ON stg.lingxing_fba_order_item,
       stg.lingxing_fba_return,
       dwd.fact_sales_order_item,
       dwd.fact_return_event,
       dws.return_ai_classification
    TO rw_sync;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA stg, dwd, dws TO rw_sync;

GRANT SELECT ON ads.return_analysis_detail TO ro_ai, rw_sync;
REVOKE SELECT ON ads.return_analysis_detail FROM ro_metabase;
GRANT SELECT ON ads.return_owner_worklist TO ro_metabase, ro_ai, rw_sync;
GRANT SELECT ON ads_cn."运营退货问题清单" TO ro_metabase, ro_ai, rw_sync;

COMMIT;
