BEGIN;

CREATE SCHEMA IF NOT EXISTS meta;
CREATE SCHEMA IF NOT EXISTS ods;
CREATE SCHEMA IF NOT EXISTS dwd;
CREATE SCHEMA IF NOT EXISTS dws;
CREATE SCHEMA IF NOT EXISTS ads;

CREATE TABLE IF NOT EXISTS meta.source_system (
    source_system_id smallint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_code text NOT NULL UNIQUE,
    source_name text NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO meta.source_system (source_code, source_name)
VALUES ('lingxing', '领星 ERP')
ON CONFLICT (source_code) DO UPDATE
SET source_name = EXCLUDED.source_name,
    updated_at = now();

CREATE TABLE IF NOT EXISTS meta.sync_job (
    sync_job_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_code text NOT NULL,
    job_code text NOT NULL UNIQUE,
    job_name text NOT NULL,
    endpoint text NOT NULL,
    target_table text,
    schedule_expression text,
    enabled boolean NOT NULL DEFAULT true,
    settings jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS meta.sync_run (
    sync_run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_code text NOT NULL,
    status text NOT NULL CHECK (status IN ('running', 'success', 'failed', 'partial')),
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    window_start timestamptz,
    window_end timestamptz,
    rows_read bigint NOT NULL DEFAULT 0,
    rows_inserted bigint NOT NULL DEFAULT 0,
    rows_updated bigint NOT NULL DEFAULT 0,
    rows_skipped bigint NOT NULL DEFAULT 0,
    rows_failed bigint NOT NULL DEFAULT 0,
    request_count integer NOT NULL DEFAULT 0,
    error_message text,
    details jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_sync_run_job_started
    ON meta.sync_run (job_code, started_at DESC);

CREATE TABLE IF NOT EXISTS meta.sync_checkpoint (
    job_code text PRIMARY KEY,
    cursor_value text,
    source_updated_at timestamptz,
    last_success_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    updated_at timestamptz NOT NULL DEFAULT now(),
    details jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS meta.data_quality_result (
    quality_result_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    check_code text NOT NULL,
    checked_table text NOT NULL,
    status text NOT NULL CHECK (status IN ('pass', 'warn', 'fail')),
    checked_at timestamptz NOT NULL DEFAULT now(),
    affected_rows bigint,
    message text,
    details jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_quality_result_checked_at
    ON meta.data_quality_result (checked_at DESC, status);

CREATE TABLE IF NOT EXISTS ods.lingxing_api_raw (
    raw_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sync_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    endpoint text NOT NULL,
    resource_name text NOT NULL,
    source_record_id text,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    request_window_start timestamptz,
    request_window_end timestamptz,
    page_number integer,
    payload jsonb NOT NULL,
    ingested_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_lingxing_raw_resource_updated
    ON ods.lingxing_api_raw (resource_name, source_updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_lingxing_raw_record
    ON ods.lingxing_api_raw (endpoint, source_record_id);

CREATE INDEX IF NOT EXISTS idx_lingxing_raw_payload_gin
    ON ods.lingxing_api_raw USING gin (payload);

CREATE UNIQUE INDEX IF NOT EXISTS uk_lingxing_raw_idempotent
    ON ods.lingxing_api_raw (
        endpoint,
        COALESCE(source_record_id, ''),
        COALESCE(source_updated_at, '1970-01-01 00:00:00+00'::timestamptz),
        md5(payload::text)
    );

CREATE TABLE IF NOT EXISTS dwd.dim_shop (
    shop_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_shop_id text NOT NULL UNIQUE,
    shop_code text,
    shop_name text NOT NULL,
    platform text,
    marketplace text,
    region_code text,
    default_currency_code text,
    status text,
    source_updated_at timestamptz,
    raw_id bigint REFERENCES ods.lingxing_api_raw(raw_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_dim_shop_platform
    ON dwd.dim_shop (platform, marketplace);

CREATE TABLE IF NOT EXISTS dwd.dim_sku (
    sku_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_sku_id text NOT NULL UNIQUE,
    seller_sku text,
    fnsku text,
    asin text,
    product_name text,
    parent_sku text,
    brand text,
    category_name text,
    status text,
    source_updated_at timestamptz,
    raw_id bigint REFERENCES ods.lingxing_api_raw(raw_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_dim_sku_seller_sku
    ON dwd.dim_sku (seller_sku);

CREATE INDEX IF NOT EXISTS idx_dim_sku_asin
    ON dwd.dim_sku (asin);

CREATE TABLE IF NOT EXISTS dwd.fact_order (
    order_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_order_id text NOT NULL UNIQUE,
    platform_order_no text,
    shop_id bigint REFERENCES dwd.dim_shop(shop_id),
    order_status text,
    fulfillment_type text,
    currency_code text NOT NULL,
    item_amount numeric(20, 6) NOT NULL DEFAULT 0,
    shipping_amount numeric(20, 6) NOT NULL DEFAULT 0,
    discount_amount numeric(20, 6) NOT NULL DEFAULT 0,
    tax_amount numeric(20, 6) NOT NULL DEFAULT 0,
    refund_amount numeric(20, 6) NOT NULL DEFAULT 0,
    order_total numeric(20, 6) NOT NULL DEFAULT 0,
    ordered_at timestamptz,
    paid_at timestamptz,
    shipped_at timestamptz,
    cancelled_at timestamptz,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    raw_id bigint REFERENCES ods.lingxing_api_raw(raw_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_fact_order_shop_ordered
    ON dwd.fact_order (shop_id, ordered_at DESC);

CREATE INDEX IF NOT EXISTS idx_fact_order_platform_no
    ON dwd.fact_order (platform_order_no);

CREATE INDEX IF NOT EXISTS idx_fact_order_source_updated
    ON dwd.fact_order (source_updated_at DESC);

CREATE TABLE IF NOT EXISTS dwd.fact_order_item (
    order_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_order_item_id text NOT NULL UNIQUE,
    order_id bigint NOT NULL REFERENCES dwd.fact_order(order_id),
    sku_id bigint REFERENCES dwd.dim_sku(sku_id),
    quantity numeric(20, 6) NOT NULL DEFAULT 0,
    currency_code text NOT NULL,
    unit_price numeric(20, 6) NOT NULL DEFAULT 0,
    item_amount numeric(20, 6) NOT NULL DEFAULT 0,
    discount_amount numeric(20, 6) NOT NULL DEFAULT 0,
    tax_amount numeric(20, 6) NOT NULL DEFAULT 0,
    refund_amount numeric(20, 6) NOT NULL DEFAULT 0,
    source_updated_at timestamptz,
    raw_id bigint REFERENCES ods.lingxing_api_raw(raw_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_fact_order_item_order
    ON dwd.fact_order_item (order_id);

CREATE INDEX IF NOT EXISTS idx_fact_order_item_sku
    ON dwd.fact_order_item (sku_id);

CREATE TABLE IF NOT EXISTS dwd.fact_inventory_snapshot (
    inventory_snapshot_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_at timestamptz NOT NULL,
    shop_id bigint REFERENCES dwd.dim_shop(shop_id),
    sku_id bigint NOT NULL REFERENCES dwd.dim_sku(sku_id),
    source_warehouse_id text NOT NULL DEFAULT '',
    warehouse_name text,
    fulfillment_type text,
    available_quantity numeric(20, 6) NOT NULL DEFAULT 0,
    reserved_quantity numeric(20, 6) NOT NULL DEFAULT 0,
    inbound_quantity numeric(20, 6) NOT NULL DEFAULT 0,
    defective_quantity numeric(20, 6) NOT NULL DEFAULT 0,
    total_quantity numeric(20, 6) NOT NULL DEFAULT 0,
    source_updated_at timestamptz,
    raw_id bigint REFERENCES ods.lingxing_api_raw(raw_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (snapshot_at, shop_id, sku_id, source_warehouse_id)
);

CREATE INDEX IF NOT EXISTS idx_inventory_snapshot_sku_time
    ON dwd.fact_inventory_snapshot (sku_id, snapshot_at DESC);

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_order (
    purchase_order_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_purchase_order_id text NOT NULL UNIQUE,
    purchase_order_no text,
    supplier_id text,
    supplier_name text,
    warehouse_id text,
    warehouse_name text,
    status text,
    currency_code text NOT NULL,
    purchase_amount numeric(20, 6) NOT NULL DEFAULT 0,
    shipping_amount numeric(20, 6) NOT NULL DEFAULT 0,
    other_amount numeric(20, 6) NOT NULL DEFAULT 0,
    ordered_at timestamptz,
    expected_at timestamptz,
    received_at timestamptz,
    source_updated_at timestamptz,
    raw_id bigint REFERENCES ods.lingxing_api_raw(raw_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_order_item (
    purchase_order_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_purchase_order_item_id text NOT NULL UNIQUE,
    purchase_order_id bigint NOT NULL REFERENCES dwd.fact_purchase_order(purchase_order_id),
    sku_id bigint REFERENCES dwd.dim_sku(sku_id),
    ordered_quantity numeric(20, 6) NOT NULL DEFAULT 0,
    received_quantity numeric(20, 6) NOT NULL DEFAULT 0,
    unit_cost numeric(20, 6) NOT NULL DEFAULT 0,
    currency_code text NOT NULL,
    source_updated_at timestamptz,
    raw_id bigint REFERENCES ods.lingxing_api_raw(raw_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_purchase_order_item_order
    ON dwd.fact_purchase_order_item (purchase_order_id);

CREATE INDEX IF NOT EXISTS idx_purchase_order_item_sku
    ON dwd.fact_purchase_order_item (sku_id);

CREATE TABLE IF NOT EXISTS dwd.fact_fee_detail (
    fee_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_fee_id text NOT NULL UNIQUE,
    shop_id bigint REFERENCES dwd.dim_shop(shop_id),
    order_id bigint REFERENCES dwd.fact_order(order_id),
    order_item_id bigint REFERENCES dwd.fact_order_item(order_item_id),
    sku_id bigint REFERENCES dwd.dim_sku(sku_id),
    settlement_no text,
    fee_type text NOT NULL,
    fee_name text,
    currency_code text NOT NULL,
    amount numeric(20, 6) NOT NULL,
    occurred_at timestamptz NOT NULL,
    source_updated_at timestamptz,
    raw_id bigint REFERENCES ods.lingxing_api_raw(raw_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_fee_detail_order
    ON dwd.fact_fee_detail (order_id, fee_type);

CREATE INDEX IF NOT EXISTS idx_fee_detail_shop_occurred
    ON dwd.fact_fee_detail (shop_id, occurred_at DESC);

CREATE TABLE IF NOT EXISTS dwd.fact_sku_cost (
    sku_cost_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sku_id bigint NOT NULL REFERENCES dwd.dim_sku(sku_id),
    cost_type text NOT NULL,
    currency_code text NOT NULL,
    unit_cost numeric(20, 6) NOT NULL,
    effective_from timestamptz NOT NULL,
    effective_to timestamptz,
    source_updated_at timestamptz,
    raw_id bigint REFERENCES ods.lingxing_api_raw(raw_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sku_id, cost_type, effective_from),
    CHECK (effective_to IS NULL OR effective_to > effective_from)
);

CREATE INDEX IF NOT EXISTS idx_sku_cost_effective
    ON dwd.fact_sku_cost (sku_id, cost_type, effective_from DESC);

CREATE TABLE IF NOT EXISTS dwd.dim_exchange_rate (
    rate_date date NOT NULL,
    from_currency_code text NOT NULL,
    to_currency_code text NOT NULL,
    exchange_rate numeric(24, 10) NOT NULL CHECK (exchange_rate > 0),
    rate_source text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (rate_date, from_currency_code, to_currency_code, rate_source)
);

CREATE TABLE IF NOT EXISTS dws.shop_sku_day (
    metric_date date NOT NULL,
    shop_id bigint NOT NULL REFERENCES dwd.dim_shop(shop_id),
    sku_id bigint NOT NULL REFERENCES dwd.dim_sku(sku_id),
    currency_code text NOT NULL,
    order_count bigint NOT NULL DEFAULT 0,
    units_sold numeric(20, 6) NOT NULL DEFAULT 0,
    gross_sales numeric(20, 6) NOT NULL DEFAULT 0,
    shipping_revenue numeric(20, 6) NOT NULL DEFAULT 0,
    discount_amount numeric(20, 6) NOT NULL DEFAULT 0,
    refund_amount numeric(20, 6) NOT NULL DEFAULT 0,
    platform_fee numeric(20, 6) NOT NULL DEFAULT 0,
    logistics_fee numeric(20, 6) NOT NULL DEFAULT 0,
    product_cost numeric(20, 6) NOT NULL DEFAULT 0,
    other_fee numeric(20, 6) NOT NULL DEFAULT 0,
    profit_amount numeric(20, 6) NOT NULL DEFAULT 0,
    calculated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (metric_date, shop_id, sku_id, currency_code)
);

CREATE TABLE IF NOT EXISTS dws.shop_day (
    metric_date date NOT NULL,
    shop_id bigint NOT NULL REFERENCES dwd.dim_shop(shop_id),
    currency_code text NOT NULL,
    order_count bigint NOT NULL DEFAULT 0,
    units_sold numeric(20, 6) NOT NULL DEFAULT 0,
    gross_sales numeric(20, 6) NOT NULL DEFAULT 0,
    refund_amount numeric(20, 6) NOT NULL DEFAULT 0,
    total_fee numeric(20, 6) NOT NULL DEFAULT 0,
    product_cost numeric(20, 6) NOT NULL DEFAULT 0,
    profit_amount numeric(20, 6) NOT NULL DEFAULT 0,
    profit_margin numeric(12, 6),
    calculated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (metric_date, shop_id, currency_code)
);

CREATE OR REPLACE VIEW ads.shop_daily_profit AS
SELECT
    d.metric_date,
    s.source_shop_id,
    s.shop_code,
    s.shop_name,
    s.platform,
    s.marketplace,
    d.currency_code,
    d.order_count,
    d.units_sold,
    d.gross_sales,
    d.refund_amount,
    d.total_fee,
    d.product_cost,
    d.profit_amount,
    d.profit_margin,
    d.calculated_at
FROM dws.shop_day AS d
JOIN dwd.dim_shop AS s ON s.shop_id = d.shop_id;

COMMENT ON SCHEMA meta IS '同步任务、运行日志、断点和数据质量元数据';
COMMENT ON SCHEMA ods IS '领星 API 原始数据层';
COMMENT ON SCHEMA dwd IS '清洗后的业务明细层';
COMMENT ON SCHEMA dws IS '按业务主题汇总的数据服务层';
COMMENT ON SCHEMA ads IS '报表和 BI 直接使用的数据应用层';

COMMIT;
