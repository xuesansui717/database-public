-- 023_msku_daily_sales.sql
-- 领星店铺/MSKU 每日销量：ODS 原始信封沿用 ods.source_api_raw。

BEGIN;

CREATE TABLE IF NOT EXISTS stg.lingxing_sales_daily (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    sid bigint NOT NULL,
    sales_date date NOT NULL,
    seller_sku text NOT NULL,
    asin text NOT NULL DEFAULT '',
    product_name text,
    currency_code text NOT NULL DEFAULT '',
    order_item_count integer,
    units_sold integer,
    sales_amount numeric(20, 6),
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (
        source_account_id, sid, sales_date, seller_sku, asin, currency_code
    )
);

CREATE INDEX IF NOT EXISTS idx_lingxing_sales_daily_date
    ON stg.lingxing_sales_daily (sales_date DESC, sid);

CREATE TABLE IF NOT EXISTS dws.msku_sales_daily (
    sales_date date NOT NULL,
    store_id bigint NOT NULL REFERENCES mdm.store(store_id),
    channel_listing_id bigint REFERENCES mdm.channel_listing(channel_listing_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    msku text NOT NULL,
    asin text NOT NULL DEFAULT '',
    currency_code text NOT NULL,
    order_item_count integer NOT NULL DEFAULT 0,
    units_sold integer NOT NULL DEFAULT 0,
    sales_amount numeric(20, 6) NOT NULL DEFAULT 0,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    calculated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sales_date, store_id, msku, asin, currency_code)
);

CREATE INDEX IF NOT EXISTS idx_msku_sales_daily_store_date
    ON dws.msku_sales_daily (store_id, sales_date DESC);

CREATE INDEX IF NOT EXISTS idx_msku_sales_daily_sku_date
    ON dws.msku_sales_daily (product_sku_id, sales_date DESC);

COMMENT ON TABLE stg.lingxing_sales_daily IS '领星店铺/MSKU每日销量标准化层';
COMMENT ON TABLE dws.msku_sales_daily IS '日期+店铺+子ASIN+MSKU+币种每日销售指标，不跨币种汇总';
COMMENT ON COLUMN dws.msku_sales_daily.sales_amount IS '原币销售额，必须结合currency_code使用';

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, settings
)
VALUES (
    'lingxing',
    'lingxing_sales_daily',
    '领星MSKU每日销量',
    '/erp/sc/data/sales_report/sales',
    'dws.msku_sales_daily',
    'daily 05:00 Asia/Shanghai',
    '{"lookback_days": 7, "date_semantics": "marketplace_local"}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    updated_at = now();

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint, source_key_fields,
    settings
)
SELECT
    source_system_id,
    'sales_daily',
    '领星MSKU每日销量',
    '/erp/sc/data/sales_report/sales',
    ARRAY['sid', 'r_date', 'seller_sku', 'asin', 'currency_code'],
    '{"grain": "sales_date+store+child_asin+msku+currency"}'::jsonb
FROM meta.source_system
WHERE source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    settings = EXCLUDED.settings,
    updated_at = now();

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
    d.calculated_at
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
    calculated_at AS "数据刷新时间"
FROM ads.sales_daily;

COMMENT ON VIEW ads_cn."销售日报" IS '日期+店铺+子ASIN+MSKU+币种每日销售数据，金额不可跨币种直接相加';

COMMIT;
