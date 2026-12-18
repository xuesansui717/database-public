-- 049_lingxing_advertising.sql
-- 领星 Amazon 广告：广告账号/活动当前状态、活动日报、SP/SD商品广告日报。
-- 活动与商品是两种粒度，不得直接相加；金额保留原币种。

BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint,
    source_key_fields, settings
)
SELECT source_system_id, r.resource_code, r.resource_name, r.endpoint,
       r.source_key_fields, r.settings
FROM meta.source_system
CROSS JOIN (
    VALUES
      ('ad_account', '领星广告账号', '/basicOpen/baseData/account/list',
       ARRAY['profile_id']::text[], '{"mode":"full_current_scan","page_size":200,"token_bucket_capacity":10}'::jsonb),
      ('ad_campaign', '领星广告活动当前状态', '/pb/openapi/newad/*Campaigns',
       ARRAY['sid','ad_type','campaign_id']::text[], '{"ad_types":["SP","SB","SD"],"mode":"full_current_scan","page_size":1000,"api_version":2}'::jsonb),
      ('ad_campaign_daily', '领星广告活动日报', '/pb/openapi/newad/*CampaignReports',
       ARRAY['sid','ad_type','report_date','campaign_id']::text[], '{"ad_types":["SP","SB","SD"],"lookback_days":14,"weekly_reconcile_days":30,"page_size":1000,"api_version":2}'::jsonb),
      ('ad_product_daily', '领星商品广告日报', '/pb/openapi/newad/*ProductAdReports',
       ARRAY['sid','ad_type','report_date','ad_id']::text[], '{"ad_types":["SP","SD"],"lookback_days":14,"weekly_reconcile_days":30,"page_size":1000,"api_version":2}'::jsonb)
) AS r(resource_code, resource_name, endpoint, source_key_fields, settings)
WHERE source_code='lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name=EXCLUDED.resource_name, endpoint=EXCLUDED.endpoint,
    source_key_fields=EXCLUDED.source_key_fields, settings=EXCLUDED.settings,
    enabled=true, updated_at=now();

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, settings
) VALUES (
    'lingxing', 'lingxing_advertising_daily', '领星Amazon广告日报',
    '/pb/openapi/newad/*Reports', 'dwd.fact_ad_campaign_daily,dwd.fact_ad_product_daily',
    'nightly pipeline after sales',
    '{"daily_lookback_days":14,"sunday_reconcile_days":30,"initial_days":365,"currency_policy":"original_currency","grains":["campaign","product_ad"]}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name=EXCLUDED.job_name, endpoint=EXCLUDED.endpoint,
    target_table=EXCLUDED.target_table,
    schedule_expression=EXCLUDED.schedule_expression,
    settings=EXCLUDED.settings, enabled=true, updated_at=now();

CREATE TABLE IF NOT EXISTS stg.lingxing_ad_account_current (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    profile_id text NOT NULL,
    sid bigint,
    account_type text NOT NULL,
    account_name text,
    country_code text,
    currency_code text,
    status integer,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, profile_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_ad_account_sid
    ON stg.lingxing_ad_account_current (source_account_id, sid);

CREATE TABLE IF NOT EXISTS stg.lingxing_ad_campaign_current (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    sid bigint NOT NULL,
    profile_id text,
    ad_type text NOT NULL CHECK (ad_type IN ('SP','SB','SD')),
    campaign_id text NOT NULL,
    campaign_name text,
    state text,
    serving_status text,
    targeting_type text,
    tactic text,
    budget numeric(20,6),
    budget_type text,
    portfolio_id text,
    start_date date,
    end_date date,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_ad_campaign_lookup
    ON stg.lingxing_ad_campaign_current (source_account_id, sid, ad_type, campaign_id);

CREATE TABLE IF NOT EXISTS stg.lingxing_ad_campaign_daily (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    sid bigint NOT NULL,
    report_date date NOT NULL,
    ad_type text NOT NULL CHECK (ad_type IN ('SP','SB','SD')),
    profile_id text,
    campaign_id text NOT NULL,
    impressions bigint,
    view_impressions bigint,
    clicks bigint,
    cost numeric(20,6),
    orders numeric(20,6),
    sales numeric(20,6),
    units numeric(20,6),
    same_orders numeric(20,6),
    same_sales numeric(20,6),
    same_units numeric(20,6),
    orders_1d numeric(20,6), orders_7d numeric(20,6),
    orders_14d numeric(20,6), orders_30d numeric(20,6),
    sales_1d numeric(20,6), sales_7d numeric(20,6),
    sales_14d numeric(20,6), sales_30d numeric(20,6),
    units_1d numeric(20,6), units_7d numeric(20,6),
    units_14d numeric(20,6), units_30d numeric(20,6),
    new_to_brand_orders numeric(20,6),
    new_to_brand_sales numeric(20,6),
    new_to_brand_units numeric(20,6),
    targeting_type text,
    tactic text,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, sid, report_date, ad_type, campaign_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_ad_campaign_daily_date
    ON stg.lingxing_ad_campaign_daily (report_date, sid, ad_type);

CREATE TABLE IF NOT EXISTS stg.lingxing_ad_product_daily (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    sid bigint NOT NULL,
    report_date date NOT NULL,
    ad_type text NOT NULL CHECK (ad_type IN ('SP','SD')),
    profile_id text,
    campaign_id text NOT NULL,
    ad_group_id text,
    ad_id text,
    msku text NOT NULL DEFAULT '',
    asin text NOT NULL DEFAULT '',
    impressions bigint,
    view_impressions bigint,
    clicks bigint,
    cost numeric(20,6),
    orders numeric(20,6),
    sales numeric(20,6),
    units numeric(20,6),
    same_orders numeric(20,6),
    same_sales numeric(20,6),
    same_units numeric(20,6),
    orders_1d numeric(20,6), orders_7d numeric(20,6),
    orders_14d numeric(20,6), orders_30d numeric(20,6),
    sales_1d numeric(20,6), sales_7d numeric(20,6),
    sales_14d numeric(20,6), sales_30d numeric(20,6),
    units_1d numeric(20,6), units_7d numeric(20,6),
    units_14d numeric(20,6), units_30d numeric(20,6),
    new_to_brand_orders numeric(20,6),
    new_to_brand_sales numeric(20,6),
    new_to_brand_units numeric(20,6),
    tactic text,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_ad_product_daily_lookup
    ON stg.lingxing_ad_product_daily (report_date, sid, msku, ad_type);

CREATE TABLE IF NOT EXISTS dwd.fact_ad_campaign_daily (
    ad_campaign_daily_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    store_id bigint REFERENCES mdm.store(store_id),
    report_date date NOT NULL,
    sid bigint NOT NULL,
    profile_id text,
    ad_type text NOT NULL CHECK (ad_type IN ('SP','SB','SD')),
    campaign_id text NOT NULL,
    currency_code text,
    impressions bigint,
    view_impressions bigint,
    clicks bigint,
    cost numeric(20,6),
    orders numeric(20,6), sales numeric(20,6), units numeric(20,6),
    same_orders numeric(20,6), same_sales numeric(20,6), same_units numeric(20,6),
    orders_1d numeric(20,6), orders_7d numeric(20,6), orders_14d numeric(20,6), orders_30d numeric(20,6),
    sales_1d numeric(20,6), sales_7d numeric(20,6), sales_14d numeric(20,6), sales_30d numeric(20,6),
    units_1d numeric(20,6), units_7d numeric(20,6), units_14d numeric(20,6), units_30d numeric(20,6),
    new_to_brand_orders numeric(20,6), new_to_brand_sales numeric(20,6), new_to_brand_units numeric(20,6),
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    data_updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, sid, report_date, ad_type, campaign_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_ad_campaign_daily_date
    ON dwd.fact_ad_campaign_daily (report_date, store_id, ad_type);

CREATE TABLE IF NOT EXISTS dwd.fact_ad_product_daily (
    ad_product_daily_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    store_id bigint REFERENCES mdm.store(store_id),
    channel_listing_id bigint REFERENCES mdm.channel_listing(channel_listing_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    source_record_id text NOT NULL,
    report_date date NOT NULL,
    sid bigint NOT NULL,
    profile_id text,
    ad_type text NOT NULL CHECK (ad_type IN ('SP','SD')),
    campaign_id text NOT NULL,
    ad_group_id text,
    ad_id text,
    msku text NOT NULL,
    asin text NOT NULL,
    currency_code text,
    impressions bigint,
    view_impressions bigint,
    clicks bigint,
    cost numeric(20,6),
    orders numeric(20,6), sales numeric(20,6), units numeric(20,6),
    same_orders numeric(20,6), same_sales numeric(20,6), same_units numeric(20,6),
    orders_1d numeric(20,6), orders_7d numeric(20,6), orders_14d numeric(20,6), orders_30d numeric(20,6),
    sales_1d numeric(20,6), sales_7d numeric(20,6), sales_14d numeric(20,6), sales_30d numeric(20,6),
    units_1d numeric(20,6), units_7d numeric(20,6), units_14d numeric(20,6), units_30d numeric(20,6),
    new_to_brand_orders numeric(20,6), new_to_brand_sales numeric(20,6), new_to_brand_units numeric(20,6),
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    data_updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_ad_product_daily_msku
    ON dwd.fact_ad_product_daily (report_date, store_id, msku, ad_type);
CREATE INDEX IF NOT EXISTS idx_fact_ad_product_daily_sku
    ON dwd.fact_ad_product_daily (product_sku_id, report_date);

CREATE TABLE IF NOT EXISTS dws.msku_advertising_daily (
    report_date date NOT NULL,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    store_id bigint REFERENCES mdm.store(store_id),
    channel_listing_id bigint REFERENCES mdm.channel_listing(channel_listing_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    ad_type text NOT NULL CHECK (ad_type IN ('SP','SD')),
    msku text NOT NULL,
    asin text NOT NULL,
    currency_code text NOT NULL DEFAULT '',
    impressions bigint NOT NULL DEFAULT 0,
    view_impressions bigint NOT NULL DEFAULT 0,
    clicks bigint NOT NULL DEFAULT 0,
    cost numeric(20,6) NOT NULL DEFAULT 0,
    attributed_orders_14d numeric(20,6) NOT NULL DEFAULT 0,
    attributed_sales_14d numeric(20,6) NOT NULL DEFAULT 0,
    attributed_units_14d numeric(20,6) NOT NULL DEFAULT 0,
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    calculated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (report_date, source_account_id, store_id, ad_type, msku, asin, currency_code)
);

CREATE OR REPLACE VIEW ads.advertising_campaign_daily AS
SELECT f.report_date, f.ad_type, f.sid, s.store_name, f.profile_id,
       f.campaign_id, c.campaign_name, c.state AS campaign_state,
       c.serving_status, c.budget, c.budget_type, f.currency_code,
       f.impressions, f.view_impressions, f.clicks, f.cost,
       COALESCE(f.orders_14d, f.orders) AS attributed_orders_14d,
       COALESCE(f.sales_14d, f.sales) AS attributed_sales_14d,
       COALESCE(f.units_14d, f.units) AS attributed_units_14d,
       CASE WHEN f.impressions > 0 THEN f.clicks::numeric / f.impressions END AS ctr,
       CASE WHEN f.clicks > 0 THEN f.cost / f.clicks END AS cpc,
       CASE WHEN COALESCE(f.orders_14d, f.orders) > 0 THEN f.clicks::numeric / COALESCE(f.orders_14d, f.orders) END AS clicks_per_order,
       CASE WHEN COALESCE(f.sales_14d, f.sales) > 0 THEN f.cost / COALESCE(f.sales_14d, f.sales) END AS acos,
       CASE WHEN f.cost > 0 THEN COALESCE(f.sales_14d, f.sales) / f.cost END AS roas,
       f.data_updated_at
FROM dwd.fact_ad_campaign_daily f
LEFT JOIN mdm.store s ON s.store_id=f.store_id
LEFT JOIN stg.lingxing_ad_campaign_current c
  ON c.source_account_id=f.source_account_id AND c.sid=f.sid
 AND c.ad_type=f.ad_type AND c.campaign_id=f.campaign_id;

CREATE OR REPLACE VIEW ads.advertising_msku_daily AS
SELECT d.report_date, d.ad_type, d.store_id, s.store_name,
       d.channel_listing_id, d.product_sku_id, d.msku, d.asin,
       ps.business_sku, ps.sku_name, d.currency_code,
       d.impressions, d.view_impressions, d.clicks, d.cost,
       d.attributed_orders_14d, d.attributed_sales_14d, d.attributed_units_14d,
       CASE WHEN d.impressions > 0 THEN d.clicks::numeric / d.impressions END AS ctr,
       CASE WHEN d.clicks > 0 THEN d.cost / d.clicks END AS cpc,
       CASE WHEN d.clicks > 0 THEN d.attributed_orders_14d / d.clicks END AS conversion_rate,
       CASE WHEN d.attributed_sales_14d > 0 THEN d.cost / d.attributed_sales_14d END AS acos,
       CASE WHEN d.cost > 0 THEN d.attributed_sales_14d / d.cost END AS roas,
       d.calculated_at AS data_updated_at
FROM dws.msku_advertising_daily d
LEFT JOIN mdm.store s ON s.store_id=d.store_id
LEFT JOIN mdm.product_sku ps ON ps.product_sku_id=d.product_sku_id;

CREATE OR REPLACE VIEW ads_cn."广告活动日报" AS
SELECT report_date AS "日期", ad_type AS "广告类型", store_name AS "店铺",
       campaign_id AS "广告活动ID", campaign_name AS "广告活动名称",
       campaign_state AS "活动状态", serving_status AS "投放状态",
       budget AS "预算", currency_code AS "币种", impressions AS "展示量",
       clicks AS "点击量", cost AS "广告花费",
       attributed_orders_14d AS "14天归因订单",
       attributed_sales_14d AS "14天归因销售额",
       attributed_units_14d AS "14天归因销量",
       ctr AS "点击率", cpc AS "平均点击成本", acos AS "ACOS", roas AS "ROAS",
       data_updated_at AS "数据更新时间"
FROM ads.advertising_campaign_daily;

CREATE OR REPLACE VIEW ads_cn."广告商品日报" AS
SELECT report_date AS "日期", ad_type AS "广告类型", store_name AS "店铺",
       msku AS "MSKU", asin AS "ASIN", business_sku AS "SKU", sku_name AS "品名",
       currency_code AS "币种", impressions AS "展示量", clicks AS "点击量",
       cost AS "广告花费", attributed_orders_14d AS "14天归因订单",
       attributed_sales_14d AS "14天归因销售额",
       attributed_units_14d AS "14天归因销量", ctr AS "点击率",
       cpc AS "平均点击成本", conversion_rate AS "转化率",
       acos AS "ACOS", roas AS "ROAS", data_updated_at AS "数据更新时间"
FROM ads.advertising_msku_daily;

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code, query_key,
    comparison_operator, threshold_value, failure_severity, owner_role, details
) VALUES
  ('ad_campaign_daily_nonempty', '广告活动日报非空', 'dwd.fact_ad_campaign_daily',
   'lingxing_advertising_daily', 'ad_campaign_daily_count', 'gte', 1, 'fail', 'advertising', '{}'::jsonb),
  ('ad_product_listing_mapping_rate', '商品广告Listing映射率', 'dwd.fact_ad_product_daily',
   'lingxing_advertising_daily', 'ad_product_listing_mapping_rate', 'gte', 95, 'warn', 'advertising', '{}'::jsonb)
ON CONFLICT (rule_code) DO UPDATE
SET rule_name=EXCLUDED.rule_name, checked_table=EXCLUDED.checked_table,
    scope_job_code=EXCLUDED.scope_job_code, query_key=EXCLUDED.query_key,
    comparison_operator=EXCLUDED.comparison_operator, threshold_value=EXCLUDED.threshold_value,
    failure_severity=EXCLUDED.failure_severity, owner_role=EXCLUDED.owner_role,
    details=EXCLUDED.details, enabled=true, updated_at=now();

COMMENT ON TABLE dwd.fact_ad_campaign_daily IS '广告活动日报原子事实；SP/SB/SD，不与商品广告事实重复相加';
COMMENT ON TABLE dwd.fact_ad_product_daily IS 'SP/SD商品广告日报原子事实；通过店铺+MSKU关联Listing与公司SKU';
COMMENT ON TABLE dws.msku_advertising_daily IS '店铺+日期+广告类型+MSKU+币种粒度的广告汇总';

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA stg, dwd, dws TO rw_sync;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA stg, dwd, dws TO rw_sync;
GRANT SELECT ON ads.advertising_campaign_daily, ads.advertising_msku_daily TO rw_sync, ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."广告活动日报", ads_cn."广告商品日报" TO rw_sync, ro_metabase, ro_ai;

COMMIT;
