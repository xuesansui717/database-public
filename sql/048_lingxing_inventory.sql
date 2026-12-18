-- 048_lingxing_inventory.sql
-- 领星仓库库存明细 + FBA库存明细：当前状态、变化历史和SKU日汇总。
-- 两个接口均为全量当前状态接口；仅在完整分页成功后发布到DWD current。

BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint,
    source_key_fields, settings
)
SELECT
    source_system_id,
    r.resource_code,
    r.resource_name,
    r.endpoint,
    r.source_key_fields,
    r.settings
FROM meta.source_system
CROSS JOIN (
    VALUES
    (
        'local_inventory', '领星仓库库存明细',
        '/erp/sc/routing/data/local_inventory/inventoryDetails',
        ARRAY['wid','product_id','seller_id','fnsku']::text[],
        '{"grain":"warehouse + product_id + seller_id + fnsku","mode":"full_current_scan","page_size":800,"token_bucket_capacity":1}'::jsonb
    ),
    (
        'fba_inventory', '领星FBA库存明细',
        '/erp/sc/routing/fba/fbaStock/fbaList',
        ARRAY['sid','msku']::text[],
        '{"grain":"sid + msku","mode":"full_current_scan","page_size":1000,"token_bucket_capacity":3}'::jsonb
    )
) AS r(resource_code, resource_name, endpoint, source_key_fields, settings)
WHERE source_code = 'lingxing'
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
    'lingxing', 'lingxing_local_inventory', '领星本地/海外仓库存明细',
    '/erp/sc/routing/data/local_inventory/inventoryDetails',
    'dwd.fact_local_inventory_current', 'daily 01:15 Asia/Shanghai',
    '{"mode":"full_current_scan","page_size":800,"warehouse_scope":"all","publish_after_complete":true}'::jsonb
),
(
    'lingxing', 'lingxing_fba_inventory', '领星FBA库存明细',
    '/erp/sc/routing/fba/fbaStock/fbaList',
    'dwd.fact_fba_inventory_current', 'daily 01:15 Asia/Shanghai',
    '{"mode":"full_current_scan","page_size":1000,"store_scope":"all","publish_after_complete":true}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, settings
)
VALUES (
    'lingxing', 'lingxing_inventory_daily', '库存SKU日汇总',
    'internal://inventory_current', 'dws.sku_inventory_daily',
    'daily 01:20 Asia/Shanghai',
    '{"mode":"derived_daily_summary","upstream_jobs":["lingxing_local_inventory","lingxing_fba_inventory"]}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

CREATE TABLE IF NOT EXISTS mdm.warehouse (
    warehouse_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_warehouse_id bigint NOT NULL,
    warehouse_code text NOT NULL,
    warehouse_name text,
    warehouse_type text NOT NULL CHECK (warehouse_type IN ('local','overseas','fba','awd','unknown')),
    country_code text,
    is_active boolean NOT NULL DEFAULT true,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_warehouse_id)
);

CREATE TABLE IF NOT EXISTS stg.lingxing_local_inventory_current (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    wid bigint NOT NULL,
    product_id bigint NOT NULL,
    sku text NOT NULL DEFAULT '',
    seller_id text NOT NULL DEFAULT '',
    fnsku text NOT NULL DEFAULT '',
    product_total integer,
    product_valid_num integer,
    expect_valid_num integer,
    product_bad_num integer,
    product_qc_num integer,
    product_lock_num integer,
    good_lock_num integer,
    bad_lock_num integer,
    quantity_receive integer,
    expect_pending_num integer,
    product_onway integer,
    available_inventory_box_qty integer,
    stock_cost_total numeric(20,6),
    stock_cost numeric(20,6),
    purchase_price numeric(20,6),
    price numeric(20,6),
    head_stock_price numeric(20,6),
    stock_price numeric(20,6),
    transit_head_cost numeric(20,6),
    average_age integer,
    stock_age_list jsonb NOT NULL DEFAULT '[]'::jsonb,
    third_inventory jsonb NOT NULL DEFAULT '{}'::jsonb,
    state_hash text NOT NULL,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_local_inventory_run
    ON stg.lingxing_local_inventory_current (source_account_id, sync_run_id);

CREATE TABLE IF NOT EXISTS stg.lingxing_fba_inventory_current (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    sid bigint NOT NULL,
    msku text NOT NULL DEFAULT '',
    fnsku text NOT NULL DEFAULT '',
    asin text NOT NULL DEFAULT '',
    sku text NOT NULL DEFAULT '',
    wname text,
    name text,
    product_name text,
    product_image text,
    brand_id bigint,
    brand_name text,
    category_id bigint,
    category_name text,
    share_type integer,
    fulfillment_channel_name text,
    stock_cost_total numeric(20,6),
    cost numeric(20,6),
    afn_fulfillable_quantity integer,
    reserved_fc_transfers integer,
    reserved_fc_processing integer,
    reserved_customerorders integer,
    total_fulfillable_quantity integer,
    afn_reserved_quantity integer,
    afn_unsellable_quantity integer,
    afn_inbound_working_quantity integer,
    afn_inbound_shipped_quantity integer,
    afn_inbound_receiving_quantity integer,
    afn_erp_real_shipped_quantity integer,
    afn_researching_quantity integer,
    inv_age_0_to_30_days integer,
    inv_age_31_to_60_days integer,
    inv_age_61_to_90_days integer,
    inv_age_0_to_90_days integer,
    inv_age_91_to_180_days integer,
    inv_age_181_to_270_days integer,
    inv_age_271_to_330_days integer,
    inv_age_331_to_365_days integer,
    inv_age_271_to_365_days integer,
    inv_age_365_plus_days integer,
    estimated_excess_quantity numeric(20,6),
    estimated_storage_cost_next_month numeric(20,6),
    fba_minimum_inventory_level numeric(20,6),
    historical_days_of_supply numeric(20,6),
    short_term_historical_days_of_supply numeric(20,6),
    long_term_historical_days_of_supply numeric(20,6),
    sell_through numeric(20,8),
    fba_inventory_level_health_status text,
    low_inventory_level_fee_applied text,
    recommended_action text,
    shared_inventory jsonb NOT NULL DEFAULT '[]'::jsonb,
    state_hash text NOT NULL,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_fba_inventory_run
    ON stg.lingxing_fba_inventory_current (source_account_id, sync_run_id);
CREATE INDEX IF NOT EXISTS idx_stg_fba_inventory_sid_msku
    ON stg.lingxing_fba_inventory_current (sid, msku);

CREATE TABLE IF NOT EXISTS dwd.fact_local_inventory_current (
    local_inventory_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    warehouse_id bigint REFERENCES mdm.warehouse(warehouse_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    source_product_id bigint NOT NULL,
    wid bigint NOT NULL,
    sku text NOT NULL,
    seller_id text NOT NULL,
    fnsku text NOT NULL,
    product_total integer,
    product_valid_num integer,
    expect_valid_num integer,
    product_bad_num integer,
    product_qc_num integer,
    product_lock_num integer,
    good_lock_num integer,
    bad_lock_num integer,
    quantity_receive integer,
    expect_pending_num integer,
    product_onway integer,
    available_inventory_box_qty integer,
    stock_cost_total numeric(20,6),
    stock_cost numeric(20,6),
    purchase_price numeric(20,6),
    price numeric(20,6),
    head_stock_price numeric(20,6),
    stock_price numeric(20,6),
    transit_head_cost numeric(20,6),
    average_age integer,
    stock_age_list jsonb NOT NULL DEFAULT '[]'::jsonb,
    third_inventory jsonb NOT NULL DEFAULT '{}'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    state_hash text NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now(),
    data_updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_local_inventory_sku
    ON dwd.fact_local_inventory_current (product_sku_id, wid);

CREATE TABLE IF NOT EXISTS dwd.fact_fba_inventory_current (
    fba_inventory_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    store_id bigint REFERENCES mdm.store(store_id),
    channel_listing_id bigint REFERENCES mdm.channel_listing(channel_listing_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    sid bigint NOT NULL,
    msku text NOT NULL,
    fnsku text NOT NULL,
    asin text NOT NULL,
    sku text NOT NULL,
    wname text,
    name text,
    product_name text,
    product_image text,
    brand_id bigint,
    brand_name text,
    category_id bigint,
    category_name text,
    share_type integer,
    fulfillment_channel_name text,
    stock_cost_total numeric(20,6),
    cost numeric(20,6),
    afn_fulfillable_quantity integer,
    reserved_fc_transfers integer,
    reserved_fc_processing integer,
    reserved_customerorders integer,
    total_fulfillable_quantity integer,
    afn_reserved_quantity integer,
    afn_unsellable_quantity integer,
    afn_inbound_working_quantity integer,
    afn_inbound_shipped_quantity integer,
    afn_inbound_receiving_quantity integer,
    afn_erp_real_shipped_quantity integer,
    afn_researching_quantity integer,
    inv_age_0_to_30_days integer,
    inv_age_31_to_60_days integer,
    inv_age_61_to_90_days integer,
    inv_age_0_to_90_days integer,
    inv_age_91_to_180_days integer,
    inv_age_181_to_270_days integer,
    inv_age_271_to_330_days integer,
    inv_age_331_to_365_days integer,
    inv_age_271_to_365_days integer,
    inv_age_365_plus_days integer,
    estimated_excess_quantity numeric(20,6),
    estimated_storage_cost_next_month numeric(20,6),
    fba_minimum_inventory_level numeric(20,6),
    historical_days_of_supply numeric(20,6),
    short_term_historical_days_of_supply numeric(20,6),
    long_term_historical_days_of_supply numeric(20,6),
    sell_through numeric(20,8),
    fba_inventory_level_health_status text,
    low_inventory_level_fee_applied text,
    recommended_action text,
    shared_inventory jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    state_hash text NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now(),
    data_updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_fba_inventory_store_msku
    ON dwd.fact_fba_inventory_current (store_id, msku);
CREATE INDEX IF NOT EXISTS idx_fact_fba_inventory_sku
    ON dwd.fact_fba_inventory_current (product_sku_id);

CREATE TABLE IF NOT EXISTS dwd.fact_inventory_balance_change (
    inventory_change_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    inventory_domain text NOT NULL CHECK (inventory_domain IN ('local','fba')),
    source_record_id text NOT NULL,
    change_type text NOT NULL CHECK (change_type IN ('initial','changed','removed')),
    previous_raw_id bigint REFERENCES ods.source_api_raw(raw_id),
    current_raw_id bigint REFERENCES ods.source_api_raw(raw_id),
    previous_values jsonb NOT NULL DEFAULT '{}'::jsonb,
    current_values jsonb NOT NULL DEFAULT '{}'::jsonb,
    changed_at timestamptz NOT NULL DEFAULT now(),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id)
);

CREATE INDEX IF NOT EXISTS idx_inventory_change_record_time
    ON dwd.fact_inventory_balance_change (inventory_domain, source_record_id, changed_at DESC);

CREATE TABLE IF NOT EXISTS dws.sku_inventory_daily (
    snapshot_date date NOT NULL,
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    business_sku text NOT NULL,
    local_available_qty bigint NOT NULL DEFAULT 0,
    local_bad_qty bigint NOT NULL DEFAULT 0,
    local_qc_qty bigint NOT NULL DEFAULT 0,
    local_locked_qty bigint NOT NULL DEFAULT 0,
    local_pending_qty bigint NOT NULL DEFAULT 0,
    local_onway_qty bigint NOT NULL DEFAULT 0,
    fba_available_qty bigint NOT NULL DEFAULT 0,
    fba_reserved_qty bigint NOT NULL DEFAULT 0,
    fba_unsellable_qty bigint NOT NULL DEFAULT 0,
    fba_inbound_working_qty bigint NOT NULL DEFAULT 0,
    fba_inbound_shipped_qty bigint NOT NULL DEFAULT 0,
    fba_inbound_receiving_qty bigint NOT NULL DEFAULT 0,
    fba_actual_onway_qty bigint NOT NULL DEFAULT 0,
    fba_researching_qty bigint NOT NULL DEFAULT 0,
    local_stock_cost numeric(20,6) NOT NULL DEFAULT 0,
    fba_stock_cost numeric(20,6) NOT NULL DEFAULT 0,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    calculated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (snapshot_date, source_account_id, business_sku)
);

CREATE OR REPLACE VIEW ads.local_inventory_current AS
SELECT f.*, w.warehouse_code, w.warehouse_name, ps.sku_name
FROM dwd.fact_local_inventory_current f
LEFT JOIN mdm.warehouse w ON w.warehouse_id = f.warehouse_id
LEFT JOIN mdm.product_sku ps ON ps.product_sku_id = f.product_sku_id;

CREATE OR REPLACE VIEW ads.fba_inventory_current AS
SELECT f.*, s.store_name, ps.sku_name
FROM dwd.fact_fba_inventory_current f
LEFT JOIN mdm.store s ON s.store_id = f.store_id
LEFT JOIN mdm.product_sku ps ON ps.product_sku_id = f.product_sku_id;

CREATE OR REPLACE VIEW ads.inventory_overview AS
SELECT d.*, ps.sku_name,
       d.local_available_qty + d.fba_available_qty AS immediately_sellable_qty,
       d.local_pending_qty + d.local_onway_qty + d.fba_inbound_working_qty
         + d.fba_inbound_shipped_qty + d.fba_inbound_receiving_qty
         + d.fba_actual_onway_qty AS future_supply_qty,
       d.local_bad_qty + d.local_qc_qty + d.fba_unsellable_qty AS risk_qty
FROM dws.sku_inventory_daily d
LEFT JOIN mdm.product_sku ps ON ps.product_sku_id = d.product_sku_id;

CREATE OR REPLACE VIEW ads.inventory_change AS
SELECT * FROM dwd.fact_inventory_balance_change;

CREATE OR REPLACE VIEW ads_cn."本地仓库存明细" AS
SELECT warehouse_code AS "仓库编码", warehouse_name AS "仓库名称",
       sku AS "SKU", seller_id AS "店铺ID", fnsku AS "FNSKU",
       product_total AS "实际库存", product_valid_num AS "可用量",
       product_bad_num AS "次品量", product_qc_num AS "待检量",
       product_lock_num AS "锁定量", quantity_receive AS "待到货量",
       product_onway AS "调拨在途", average_age AS "平均库龄",
       stock_cost_total AS "库存成本", data_updated_at AS "数据更新时间"
FROM ads.local_inventory_current;

CREATE OR REPLACE VIEW ads_cn."FBA库存明细" AS
SELECT store_name AS "店铺", wname AS "FBA仓库", msku AS "MSKU",
       sku AS "SKU", fnsku AS "FNSKU", asin AS "ASIN",
       afn_fulfillable_quantity AS "FBA可售",
       afn_reserved_quantity AS "FBA预留",
       afn_unsellable_quantity AS "FBA不可售",
       afn_inbound_working_quantity AS "计划入库",
       afn_inbound_shipped_quantity AS "FBA在途",
       afn_inbound_receiving_quantity AS "入库中",
       afn_erp_real_shipped_quantity AS "实际在途",
       inv_age_365_plus_days AS "365天以上库龄",
       estimated_excess_quantity AS "预计冗余",
       estimated_storage_cost_next_month AS "预计下月仓储费",
       fba_inventory_level_health_status AS "库存健康度",
       data_updated_at AS "数据更新时间"
FROM ads.fba_inventory_current;

CREATE OR REPLACE VIEW ads_cn."全仓库存总览" AS
SELECT business_sku AS "SKU", sku_name AS "品名",
       local_available_qty AS "本地可用", local_pending_qty AS "本地待到货",
       local_onway_qty AS "本地调拨在途", fba_available_qty AS "FBA可售",
       fba_reserved_qty AS "FBA预留", fba_unsellable_qty AS "FBA不可售",
       fba_inbound_working_qty AS "FBA计划入库",
       fba_inbound_shipped_qty AS "FBA在途",
       fba_inbound_receiving_qty AS "FBA入库中",
       immediately_sellable_qty AS "立即可售总量",
       future_supply_qty AS "未来供给量", risk_qty AS "风险库存",
       snapshot_date AS "快照日期"
FROM ads.inventory_overview;

CREATE OR REPLACE VIEW ads_cn."库存余额变化" AS
SELECT inventory_domain AS "库存类型", source_record_id AS "来源记录",
       change_type AS "变化类型", changed_at AS "变化时间",
       previous_values AS "变化前", current_values AS "变化后"
FROM ads.inventory_change;

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code, query_key,
    comparison_operator, threshold_value, failure_severity, owner_role, details
)
VALUES
    ('local_inventory_current_nonempty', '本地仓库存当前表非空',
     'dwd.fact_local_inventory_current', 'lingxing_local_inventory',
     'local_inventory_current_count', 'gte', 1, 'fail', 'warehouse', '{}'::jsonb),
    ('fba_inventory_current_nonempty', 'FBA库存当前表非空',
     'dwd.fact_fba_inventory_current', 'lingxing_fba_inventory',
     'fba_inventory_current_count', 'gte', 1, 'fail', 'warehouse', '{}'::jsonb),
    ('inventory_daily_nonempty', '库存SKU日汇总非空',
     'dws.sku_inventory_daily', 'lingxing_inventory_daily',
     'inventory_daily_count', 'gte', 1, 'fail', 'warehouse', '{}'::jsonb)
ON CONFLICT (rule_code) DO UPDATE
SET rule_name=EXCLUDED.rule_name, checked_table=EXCLUDED.checked_table,
    scope_job_code=EXCLUDED.scope_job_code, query_key=EXCLUDED.query_key,
    comparison_operator=EXCLUDED.comparison_operator, threshold_value=EXCLUDED.threshold_value,
    failure_severity=EXCLUDED.failure_severity, owner_role=EXCLUDED.owner_role,
    updated_at=now();

COMMENT ON TABLE dwd.fact_local_inventory_current IS '领星本地/海外仓库存当前状态；来源完整扫描成功后发布';
COMMENT ON TABLE dwd.fact_fba_inventory_current IS '领星FBA库存当前状态；唯一业务粒度为sid+msku';
COMMENT ON TABLE dwd.fact_inventory_balance_change IS '库存状态变化历史，仅保存变化版本，原始响应通过raw_id追溯';
COMMENT ON TABLE dws.sku_inventory_daily IS '公司SKU级本地仓+FBA库存日汇总';

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA mdm, stg, dwd, dws TO rw_sync;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA mdm, stg, dwd, dws TO rw_sync;
GRANT SELECT ON ads.local_inventory_current, ads.fba_inventory_current,
    ads.inventory_overview, ads.inventory_change TO ro_metabase, ro_ai, rw_sync;
GRANT SELECT ON ads_cn."本地仓库存明细", ads_cn."FBA库存明细",
    ads_cn."全仓库存总览", ads_cn."库存余额变化" TO ro_metabase, ro_ai, rw_sync;

COMMIT;
