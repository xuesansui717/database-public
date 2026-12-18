BEGIN;

CREATE SCHEMA IF NOT EXISTS stg;
CREATE SCHEMA IF NOT EXISTS mdm;

CREATE TABLE IF NOT EXISTS meta.source_account (
    source_account_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_system_id smallint NOT NULL REFERENCES meta.source_system(source_system_id),
    account_code text NOT NULL,
    account_name text NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    settings jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_system_id, account_code)
);

CREATE TABLE IF NOT EXISTS meta.source_resource (
    source_resource_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_system_id smallint NOT NULL REFERENCES meta.source_system(source_system_id),
    resource_code text NOT NULL,
    resource_name text NOT NULL,
    endpoint text NOT NULL,
    source_key_fields text[] NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    settings jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_system_id, resource_code)
);

ALTER TABLE meta.sync_run
    ADD COLUMN IF NOT EXISTS source_account_id bigint REFERENCES meta.source_account(source_account_id),
    ADD COLUMN IF NOT EXISTS partition_key text;

CREATE TABLE IF NOT EXISTS meta.sync_job_partition (
    sync_job_partition_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_code text NOT NULL REFERENCES meta.sync_job(job_code),
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    partition_key text NOT NULL DEFAULT 'default',
    cursor_value text,
    source_updated_at timestamptz,
    last_success_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    enabled boolean NOT NULL DEFAULT true,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (job_code, source_account_id, partition_key)
);

CREATE TABLE IF NOT EXISTS meta.data_exception (
    data_exception_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exception_code text NOT NULL,
    severity text NOT NULL CHECK (severity IN ('info', 'warn', 'error')),
    status text NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'assigned', 'resolved', 'ignored')),
    source_account_id bigint REFERENCES meta.source_account(source_account_id),
    resource_code text,
    source_record_id text,
    entity_type text,
    entity_id bigint,
    fingerprint text NOT NULL,
    message text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uk_data_exception_active
    ON meta.data_exception (fingerprint)
    WHERE status IN ('open', 'assigned');

CREATE TABLE IF NOT EXISTS ods.source_api_raw (
    raw_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_system_id smallint NOT NULL REFERENCES meta.source_system(source_system_id),
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    resource_code text NOT NULL,
    source_record_id text NOT NULL,
    source_record_version text NOT NULL DEFAULT '',
    source_created_at timestamptz,
    source_updated_at timestamptz,
    operation_type text NOT NULL DEFAULT 'snapshot'
        CHECK (operation_type IN ('snapshot', 'insert', 'update', 'delete')),
    payload jsonb NOT NULL,
    payload_hash text NOT NULL,
    sync_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    ingested_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (
        source_account_id,
        resource_code,
        source_record_id,
        source_record_version,
        payload_hash
    )
);

CREATE INDEX IF NOT EXISTS idx_source_api_raw_resource_time
    ON ods.source_api_raw (source_account_id, resource_code, ingested_at DESC);

CREATE INDEX IF NOT EXISTS idx_source_api_raw_record
    ON ods.source_api_raw (source_account_id, resource_code, source_record_id);

CREATE TABLE IF NOT EXISTS stg.lingxing_store (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    sid bigint NOT NULL,
    mid bigint,
    store_name text NOT NULL,
    seller_id text,
    seller_account_id bigint,
    account_name text,
    region text,
    country text,
    marketplace_id text,
    has_ads_setting boolean,
    status integer,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, sid)
);

CREATE TABLE IF NOT EXISTS stg.lingxing_spu (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    ps_id bigint NOT NULL,
    spu text,
    spu_name text,
    model text,
    category_id bigint,
    brand_id bigint,
    developer_uid bigint,
    buyer_uid bigint,
    purchase_price numeric(20, 6),
    purchase_lead_time_days integer,
    status integer,
    source_created_at timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, ps_id)
);

CREATE TABLE IF NOT EXISTS stg.lingxing_product (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    product_id bigint NOT NULL,
    ps_id bigint,
    spu text,
    sku text NOT NULL,
    sku_identifier text,
    product_name text,
    category_id bigint,
    category_name text,
    brand_id bigint,
    brand_name text,
    status integer,
    status_text text,
    is_combo boolean,
    purchase_price numeric(20, 6),
    purchase_lead_time_days integer,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    attributes jsonb NOT NULL DEFAULT '[]'::jsonb,
    custom_fields jsonb NOT NULL DEFAULT '[]'::jsonb,
    supplier_quotes jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, product_id)
);

CREATE INDEX IF NOT EXISTS idx_lingxing_product_sku
    ON stg.lingxing_product (source_account_id, sku);

CREATE TABLE IF NOT EXISTS stg.lingxing_listing (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    sid bigint NOT NULL,
    seller_sku text NOT NULL,
    listing_id text,
    local_sku text,
    local_name text,
    asin text,
    parent_asin text,
    fnsku text,
    marketplace text,
    currency_code text,
    price numeric(20, 6),
    status integer,
    is_deleted boolean NOT NULL DEFAULT false,
    fulfillment_channel_type text,
    source_opened_at timestamptz,
    source_updated_at timestamptz,
    pair_updated_at timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, sid, seller_sku)
);

CREATE INDEX IF NOT EXISTS idx_lingxing_listing_local_sku
    ON stg.lingxing_listing (source_account_id, local_sku);

CREATE TABLE IF NOT EXISTS mdm.brand (
    brand_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    brand_name text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'active',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mdm.product_category (
    product_category_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    category_name text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'active',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mdm.product_style (
    product_style_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    style_code text NOT NULL UNIQUE,
    style_name text,
    model text,
    brand_id bigint REFERENCES mdm.brand(brand_id),
    product_category_id bigint REFERENCES mdm.product_category(product_category_id),
    lifecycle_status text,
    source_updated_at timestamptz,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mdm.product_sku (
    product_sku_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    business_sku text NOT NULL UNIQUE,
    sku_name text,
    product_style_id bigint REFERENCES mdm.product_style(product_style_id),
    brand_id bigint REFERENCES mdm.brand(brand_id),
    product_category_id bigint REFERENCES mdm.product_category(product_category_id),
    color_code text,
    color_name text,
    size_code text,
    size_name text,
    lifecycle_status text,
    is_combo boolean NOT NULL DEFAULT false,
    source_updated_at timestamptz,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mdm.channel (
    channel_id smallint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_code text NOT NULL UNIQUE,
    channel_name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mdm.marketplace (
    marketplace_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_id smallint NOT NULL REFERENCES mdm.channel(channel_id),
    external_marketplace_id text NOT NULL,
    marketplace_name text,
    country_code text,
    currency_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (channel_id, external_marketplace_id)
);

CREATE TABLE IF NOT EXISTS mdm.store (
    store_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_id smallint NOT NULL REFERENCES mdm.channel(channel_id),
    store_code text NOT NULL UNIQUE,
    store_name text NOT NULL,
    external_seller_id text,
    marketplace_id bigint REFERENCES mdm.marketplace(marketplace_id),
    region_code text,
    country_name text,
    status text,
    source_updated_at timestamptz,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mdm.channel_listing (
    channel_listing_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store_id bigint NOT NULL REFERENCES mdm.store(store_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    seller_sku text NOT NULL,
    listing_id text,
    asin text,
    parent_asin text,
    fnsku text,
    listing_name text,
    currency_code text,
    current_price numeric(20, 6),
    fulfillment_type text,
    status text,
    source_updated_at timestamptz,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (store_id, seller_sku)
);

CREATE TABLE IF NOT EXISTS mdm.entity_xref (
    entity_xref_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entity_type text NOT NULL,
    entity_id bigint NOT NULL,
    source_system_id smallint NOT NULL REFERENCES meta.source_system(source_system_id),
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_entity_type text NOT NULL,
    source_record_id text NOT NULL,
    source_business_code text,
    valid_from timestamptz NOT NULL DEFAULT now(),
    valid_to timestamptz,
    is_current boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (valid_to IS NULL OR valid_to > valid_from)
);

CREATE UNIQUE INDEX IF NOT EXISTS uk_entity_xref_current
    ON mdm.entity_xref (source_account_id, source_entity_type, source_record_id)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_entity_xref_internal
    ON mdm.entity_xref (entity_type, entity_id)
    WHERE is_current;

CREATE TABLE IF NOT EXISTS dws.catalog_mapping_daily (
    metric_date date NOT NULL,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    store_count bigint NOT NULL DEFAULT 0,
    style_count bigint NOT NULL DEFAULT 0,
    sku_count bigint NOT NULL DEFAULT 0,
    listing_count bigint NOT NULL DEFAULT 0,
    mapped_listing_count bigint NOT NULL DEFAULT 0,
    unmapped_listing_count bigint NOT NULL DEFAULT 0,
    missing_style_sku_count bigint NOT NULL DEFAULT 0,
    calculated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (metric_date, source_account_id)
);

CREATE OR REPLACE VIEW ads.product_listing_overview AS
SELECT
    s.store_name,
    s.country_name,
    ps.business_sku,
    ps.sku_name,
    pst.style_code,
    cl.seller_sku,
    cl.asin,
    cl.fnsku,
    cl.status AS listing_status,
    cl.current_price,
    cl.currency_code,
    cl.source_updated_at
FROM mdm.channel_listing AS cl
JOIN mdm.store AS s ON s.store_id = cl.store_id
LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = cl.product_sku_id
LEFT JOIN mdm.product_style AS pst ON pst.product_style_id = ps.product_style_id;

CREATE OR REPLACE VIEW ads.catalog_mapping_exception AS
SELECT
    data_exception_id,
    severity,
    status,
    resource_code,
    source_record_id,
    message,
    details,
    first_seen_at,
    last_seen_at,
    exception_code
FROM meta.data_exception
WHERE exception_code = 'listing_product_unmapped'
  AND status IN ('open', 'assigned');

INSERT INTO meta.source_account (source_system_id, account_code, account_name)
SELECT source_system_id, 'primary', '领星主账号'
FROM meta.source_system
WHERE source_code = 'lingxing'
ON CONFLICT (source_system_id, account_code) DO UPDATE
SET account_name = EXCLUDED.account_name,
    updated_at = now();

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint, source_key_fields, settings
)
SELECT
    ss.source_system_id,
    r.resource_code,
    r.resource_name,
    r.endpoint,
    r.source_key_fields,
    r.settings
FROM meta.source_system AS ss
CROSS JOIN (
    VALUES
        ('store', 'Amazon 店铺', '/erp/sc/data/seller/lists', ARRAY['sid'], '{"method":"GET"}'::jsonb),
        ('spu', '领星 SPU', '/erp/sc/routing/storage/spu/spuList', ARRAY['ps_id'], '{"method":"POST","page_size":200}'::jsonb),
        ('product', '领星本地产品', '/erp/sc/routing/data/local_inventory/productList', ARRAY['id'], '{"method":"POST","page_size":1000}'::jsonb),
        ('listing', 'Amazon Listing', '/erp/sc/data/mws/listing', ARRAY['sid','seller_sku'], '{"method":"POST","page_size":1000,"serial":true}'::jsonb)
) AS r(resource_code, resource_name, endpoint, source_key_fields, settings)
WHERE ss.source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    settings = EXCLUDED.settings,
    updated_at = now();

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table, schedule_expression, settings
)
VALUES
    ('lingxing', 'lingxing_store', '同步领星 Amazon 店铺', '/erp/sc/data/seller/lists', 'stg.lingxing_store', '0 3 * * *', '{"mode":"full"}'),
    ('lingxing', 'lingxing_spu', '同步领星 SPU', '/erp/sc/routing/storage/spu/spuList', 'stg.lingxing_spu', '15 3 * * *', '{"mode":"full","page_size":200}'),
    ('lingxing', 'lingxing_product', '同步领星本地产品', '/erp/sc/routing/data/local_inventory/productList', 'stg.lingxing_product', '30 3 * * *', '{"mode":"incremental","page_size":1000}'),
    ('lingxing', 'lingxing_listing', '同步领星 Amazon Listing', '/erp/sc/data/mws/listing', 'stg.lingxing_listing', '0 4 * * *', '{"mode":"incremental","page_size":1000,"serial":true}')
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    updated_at = now();

INSERT INTO mdm.channel (channel_code, channel_name)
VALUES ('amazon', 'Amazon')
ON CONFLICT (channel_code) DO UPDATE
SET channel_name = EXCLUDED.channel_name,
    updated_at = now();

GRANT USAGE ON SCHEMA meta, ods, stg, mdm, dwd, dws, ads TO rw_sync;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA meta, ods, stg, mdm, dwd, dws TO rw_sync;
GRANT SELECT ON ALL TABLES IN SCHEMA ads TO rw_sync;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA meta, ods, stg, mdm, dwd, dws TO rw_sync;

GRANT USAGE ON SCHEMA ads TO ro_metabase, ro_ai;
GRANT SELECT ON ALL TABLES IN SCHEMA ads TO ro_metabase, ro_ai;

GRANT USAGE ON SCHEMA ads TO rw_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ads TO rw_app;

ALTER DEFAULT PRIVILEGES IN SCHEMA meta, ods, stg, mdm, dwd, dws
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO rw_sync;
ALTER DEFAULT PRIVILEGES IN SCHEMA meta, ods, stg, mdm, dwd, dws
    GRANT USAGE, SELECT ON SEQUENCES TO rw_sync;
ALTER DEFAULT PRIVILEGES IN SCHEMA ads
    GRANT SELECT ON TABLES TO ro_metabase, ro_ai;

COMMENT ON SCHEMA stg IS '按来源展开并标准化字段类型的数据层';
COMMENT ON SCHEMA mdm IS '公司统一主数据与跨系统标识映射';
COMMENT ON TABLE ods.source_api_raw IS '所有 API 来源共用的不可变原始记录信封';
COMMENT ON TABLE mdm.entity_xref IS '来源实体到公司内部稳定实体 ID 的跨系统映射';

COMMIT;
