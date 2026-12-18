-- 051_lingxing_purchase.sql
-- 领星【采购 > 采购单 / 采购计划】：
-- ODS 保存每次来源版本，STG 展开采购单头/明细/物流与采购计划，
-- DWD 保存当前原子事实，ADS 提供采购单、采购在途明细与采购计划查询视图。
-- 目的：补齐「工厂→本地仓」在途黑盒，为发货/补货计划提供到货时间与去重依据。

BEGIN;

-- ---------------------------------------------------------------------------
-- 来源与任务元数据
-- ---------------------------------------------------------------------------

INSERT INTO meta.source_resource (
    source_system_id,
    resource_code,
    resource_name,
    endpoint,
    source_key_fields,
    settings
)
SELECT
    source_system_id,
    'purchase_order',
    '领星采购单',
    '/erp/sc/routing/data/local_inventory/purchaseOrderList',
    ARRAY['order_sn'],
    '{
      "grain":"lingxing purchase order",
      "initial_backfill_days":365,
      "daily_update_lookback_days":30,
      "date_range_semantics":"double_closed",
      "token_bucket_capacity":1
    }'::jsonb
FROM meta.source_system
WHERE source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

INSERT INTO meta.source_resource (
    source_system_id,
    resource_code,
    resource_name,
    endpoint,
    source_key_fields,
    settings
)
SELECT
    source_system_id,
    'purchase_plan',
    '领星采购计划',
    '/erp/sc/routing/data/local_inventory/getPurchasePlans',
    ARRAY['plan_sn'],
    '{
      "grain":"lingxing purchase plan (one row per plan_sn/sku)",
      "initial_backfill_days":365,
      "daily_update_lookback_days":30,
      "date_range_semantics":"double_closed",
      "token_bucket_capacity":1
    }'::jsonb
FROM meta.source_system
WHERE source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

INSERT INTO meta.sync_job (
    source_code,
    job_code,
    job_name,
    endpoint,
    target_table,
    schedule_expression,
    settings
)
VALUES (
    'lingxing',
    'lingxing_purchase_order',
    '领星采购单同步',
    '/erp/sc/routing/data/local_inventory/purchaseOrderList',
    'dwd.fact_purchase_order',
    'daily 01:00 Asia/Shanghai',
    '{
      "mode":"rolling_update_window",
      "initial_backfill_days":365,
      "creation_scope_days":365,
      "update_lookback_days":30,
      "page_size":500,
      "end_exclusive":false
    }'::jsonb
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
    source_code,
    job_code,
    job_name,
    endpoint,
    target_table,
    schedule_expression,
    settings
)
VALUES (
    'lingxing',
    'lingxing_purchase_plan',
    '领星采购计划同步',
    '/erp/sc/routing/data/local_inventory/getPurchasePlans',
    'dwd.fact_purchase_plan',
    'daily 01:00 Asia/Shanghai',
    '{
      "mode":"rolling_update_window",
      "initial_backfill_days":365,
      "creation_scope_days":365,
      "update_lookback_days":30,
      "page_size":500,
      "end_exclusive":false
    }'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

-- ---------------------------------------------------------------------------
-- STG：当前标准化状态。ODS 中仍保留每次来源版本。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS stg.lingxing_purchase_order (
    purchase_order_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,          -- order_sn
    order_sn text NOT NULL,
    custom_order_sn text,
    supplier_id bigint,
    supplier_name text,
    opt_uid bigint,                           -- 采购员id
    opt_realname text,
    auditor_uid bigint,
    auditor_realname text,
    last_uid bigint,
    last_realname text,
    status integer,                           -- -1作废/3待提交/1待下单/2待签收/9完成/121-124审批流
    status_text text,
    status_shipped integer,                   -- 1未到货/2部分到货/3全部到货
    status_shipped_text text,
    pay_status integer,
    pay_status_text text,
    is_tax integer,
    wid bigint,                               -- 仓库id
    ware_house_name text,
    quantity_total numeric,                   -- 采购总量
    quantity_real numeric,                    -- 实际采购量
    quantity_entry numeric,                   -- 入库量
    quantity_receive numeric,                 -- 待到货量（对齐本地仓 quantity_receive）
    amount_total numeric,
    total_price numeric,
    payment numeric,
    other_fee numeric,
    shipping_price numeric,
    purchase_currency text,
    purchase_rate numeric,
    icon text,
    purchase_type integer,
    purchase_type_text text,
    alibaba_order_sn text,
    settlement_method integer,
    settlement_description text,
    remark text,
    reason text,
    order_time timestamptz,                   -- 下单时间
    create_time timestamptz,
    auditor_time timestamptz,
    last_time timestamptz,
    update_time timestamptz,
    principal_uids jsonb NOT NULL DEFAULT '[]'::jsonb,
    custom_fields jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_po_status_updated
    ON stg.lingxing_purchase_order (status, update_time DESC);

CREATE INDEX IF NOT EXISTS idx_stg_po_supplier
    ON stg.lingxing_purchase_order (supplier_id);

CREATE TABLE IF NOT EXISTS stg.lingxing_purchase_order_item (
    purchase_order_item_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    purchase_order_stg_id bigint NOT NULL
        REFERENCES stg.lingxing_purchase_order(purchase_order_stg_id)
        ON DELETE CASCADE,
    source_item_key text NOT NULL,            -- item id
    source_item_id bigint,
    plan_sn text,                             -- 采购计划号
    relation_purchase_plan text[] NOT NULL DEFAULT '{}'::text[],
    product_id bigint,
    product_name text,
    sku text,
    fnsku text,
    msku jsonb NOT NULL DEFAULT '[]'::jsonb,
    sid bigint,
    model text,
    spu text,
    spu_name text,
    price numeric,                            -- 含税单价
    amount numeric,                           -- 价税合计
    tax_rate text,
    quantity_plan numeric,                    -- 计划采购量
    quantity_real numeric,                    -- 实际采购量
    quantity_entry numeric,                   -- 到货入库量
    quantity_receive numeric,                 -- 待到货量
    quantity_qc numeric,
    quantity_qc_prepare numeric,
    quantity_return numeric,
    quantity_exchange numeric,
    quantity_per_case numeric,
    cases_num numeric,
    wid bigint,
    ware_house_name text,
    expect_arrive_time date,                  -- 期待到货时间
    attribute text,
    remark text,
    is_delete integer,
    custom_fields jsonb NOT NULL DEFAULT '[]'::jsonb,
    source_payload jsonb NOT NULL,
    UNIQUE (purchase_order_stg_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_stg_po_item_sku
    ON stg.lingxing_purchase_order_item (sku);

CREATE INDEX IF NOT EXISTS idx_stg_po_item_plan
    ON stg.lingxing_purchase_order_item (plan_sn)
    WHERE NULLIF(plan_sn, '') IS NOT NULL;

CREATE TABLE IF NOT EXISTS stg.lingxing_purchase_order_logistics (
    purchase_order_logistics_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    purchase_order_stg_id bigint NOT NULL
        REFERENCES stg.lingxing_purchase_order(purchase_order_stg_id)
        ON DELETE CASCADE,
    source_logistics_key text NOT NULL,       -- pol_id 或 序号回退
    pol_id text,
    logistics_company text,
    logistics_order_no text,
    source_payload jsonb NOT NULL,
    UNIQUE (purchase_order_stg_id, source_logistics_key)
);

CREATE TABLE IF NOT EXISTS stg.lingxing_purchase_plan (
    purchase_plan_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,           -- plan_sn
    plan_sn text NOT NULL,
    ppg_sn text,                              -- 采购计划批次号
    status integer,
    status_text text,
    product_id bigint,
    product_name text,
    sku text,
    fnsku text,
    msku jsonb NOT NULL DEFAULT '[]'::jsonb,
    spu text,
    spu_name text,
    sid bigint,
    seller_name text,
    marketplace text,
    supplier_id bigint,
    supplier_name text,
    purchaser_id bigint,
    purchaser_name text,
    wid bigint,
    warehouse_name text,
    cg_uid bigint,                            -- 采购员id
    cg_opt_username text,
    creator_uid bigint,
    creator_real_name text,
    cg_box_pcs numeric,
    quantity_plan numeric,
    expect_arrive_time date,
    is_combo integer,
    is_aux integer,
    is_related_process_plan integer,
    plan_remark text,
    remark text,
    pic_url text,
    attribute jsonb NOT NULL DEFAULT '[]'::jsonb,
    custom_fields jsonb NOT NULL DEFAULT '[]'::jsonb,
    file jsonb NOT NULL DEFAULT '[]'::jsonb,
    create_time timestamptz,
    update_time timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_plan_status
    ON stg.lingxing_purchase_plan (status);

CREATE INDEX IF NOT EXISTS idx_stg_plan_sku
    ON stg.lingxing_purchase_plan (sku);

CREATE INDEX IF NOT EXISTS idx_stg_plan_ppg
    ON stg.lingxing_purchase_plan (ppg_sn)
    WHERE NULLIF(ppg_sn, '') IS NOT NULL;

-- ---------------------------------------------------------------------------
-- DWD：内部稳定 ID + 来源唯一键；仓库/采购员以来源原值软关联（视图层 JOIN）。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_order (
    purchase_order_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    order_sn text NOT NULL,
    custom_order_sn text,
    supplier_id bigint,
    supplier_name text,
    opt_uid bigint,
    opt_realname text,
    status integer,
    status_text text,
    status_shipped integer,
    status_shipped_text text,
    pay_status integer,
    pay_status_text text,
    wid bigint,
    ware_house_name text,
    quantity_total numeric,
    quantity_real numeric,
    quantity_entry numeric,
    quantity_receive numeric,
    amount_total numeric,
    total_price numeric,
    purchase_currency text,
    purchase_rate numeric,
    purchase_type integer,
    purchase_type_text text,
    remark text,
    order_time timestamptz,
    create_time timestamptz,
    update_time timestamptz,
    principal_uids jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_po_status_updated
    ON dwd.fact_purchase_order (status, update_time DESC);

CREATE INDEX IF NOT EXISTS idx_fact_po_supplier
    ON dwd.fact_purchase_order (supplier_id);

CREATE INDEX IF NOT EXISTS idx_fact_po_order_sn
    ON dwd.fact_purchase_order (order_sn);

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_order_item (
    purchase_order_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    purchase_order_id bigint NOT NULL
        REFERENCES dwd.fact_purchase_order(purchase_order_id),
    source_item_key text NOT NULL,
    source_item_id bigint,
    plan_sn text,
    relation_purchase_plan text[] NOT NULL DEFAULT '{}'::text[],
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    product_id bigint,
    product_name text,
    sku text,
    fnsku text,
    msku jsonb NOT NULL DEFAULT '[]'::jsonb,
    spu text,
    spu_name text,
    price numeric,
    amount numeric,
    quantity_plan numeric,
    quantity_real numeric,
    quantity_entry numeric,
    quantity_receive numeric,
    quantity_qc numeric,
    quantity_per_case numeric,
    cases_num numeric,
    wid bigint,
    expect_arrive_time date,
    remark text,
    is_delete integer,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    is_current boolean NOT NULL DEFAULT true,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (purchase_order_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_fact_po_item_product
    ON dwd.fact_purchase_order_item (product_sku_id)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_po_item_sku
    ON dwd.fact_purchase_order_item (sku)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_po_item_arrive
    ON dwd.fact_purchase_order_item (expect_arrive_time)
    WHERE is_current;

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_plan (
    purchase_plan_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    plan_sn text NOT NULL,
    ppg_sn text,
    status integer,
    status_text text,
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    product_id bigint,
    product_name text,
    sku text,
    fnsku text,
    msku jsonb NOT NULL DEFAULT '[]'::jsonb,
    spu text,
    spu_name text,
    sid bigint,
    seller_name text,
    marketplace text,
    supplier_id bigint,
    supplier_name text,
    purchaser_id bigint,
    purchaser_name text,
    wid bigint,
    warehouse_name text,
    cg_uid bigint,
    cg_opt_username text,
    cg_box_pcs numeric,
    quantity_plan numeric,
    expect_arrive_time date,
    is_combo integer,
    is_aux integer,
    plan_remark text,
    create_time timestamptz,
    update_time timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    is_current boolean NOT NULL DEFAULT true,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_plan_status
    ON dwd.fact_purchase_plan (status)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_plan_product
    ON dwd.fact_purchase_plan (product_sku_id)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_plan_ppg
    ON dwd.fact_purchase_plan (ppg_sn)
    WHERE is_current AND NULLIF(ppg_sn, '') IS NOT NULL;

COMMENT ON TABLE dwd.fact_purchase_order IS
    '领星采购单原子事实，一条来源采购单一个内部稳定ID';
COMMENT ON TABLE dwd.fact_purchase_order_item IS
    '采购单商品明细；is_current标识来源当前返回的明细行；quantity_receive为该行待到货量';
COMMENT ON TABLE dwd.fact_purchase_plan IS
    '领星采购计划原子事实，一行一个plan_sn（一SKU一计划）';
COMMENT ON COLUMN dwd.fact_purchase_order.quantity_receive IS
    '采购单头待到货量；全量在途汇总应约等于本地仓 fact_local_inventory_current.quantity_receive';
COMMENT ON COLUMN dwd.fact_purchase_order_item.expect_arrive_time IS
    '该采购明细的期待到货时间，供发货/补货计划推算断货点';

-- ---------------------------------------------------------------------------
-- ADS：采购单列表、采购在途明细、采购计划查询视图。
-- ---------------------------------------------------------------------------

CREATE OR REPLACE VIEW ads.purchase_order_overview AS
WITH item_rollup AS (
    SELECT
        purchase_order_id,
        count(*) AS item_count,
        count(DISTINCT NULLIF(sku, '')) AS sku_count,
        sum(COALESCE(quantity_plan, 0)) AS quantity_plan,
        sum(COALESCE(quantity_real, 0)) AS quantity_real,
        sum(COALESCE(quantity_entry, 0)) AS quantity_entry,
        sum(COALESCE(quantity_receive, 0)) AS quantity_receive,
        min(expect_arrive_time) FILTER (
            WHERE COALESCE(quantity_receive, 0) > 0
        ) AS earliest_pending_arrival,
        max(expect_arrive_time) AS latest_expect_arrival
    FROM dwd.fact_purchase_order_item
    WHERE is_current
    GROUP BY purchase_order_id
)
SELECT
    p.purchase_order_id,
    p.order_sn,
    p.custom_order_sn,
    p.supplier_id,
    p.supplier_name,
    p.opt_realname,
    p.status,
    p.status_text,
    p.status_shipped,
    p.status_shipped_text,
    p.pay_status_text,
    p.wid,
    w.warehouse_name,
    p.ware_house_name AS source_warehouse_name,
    p.quantity_total,
    p.quantity_real,
    p.quantity_entry,
    p.quantity_receive,
    p.amount_total,
    p.total_price,
    p.purchase_currency,
    p.purchase_type_text,
    p.order_time,
    p.create_time,
    p.update_time,
    COALESCE(i.item_count, 0) AS item_count,
    COALESCE(i.sku_count, 0) AS sku_count,
    i.earliest_pending_arrival,
    i.latest_expect_arrival,
    CASE
        WHEN COALESCE(p.quantity_total, 0) > 0
        THEN round(
            100.0 * COALESCE(p.quantity_entry, 0) / p.quantity_total, 2
        )
    END AS receipt_rate_percent,
    p.last_seen_at AS synced_at
FROM dwd.fact_purchase_order AS p
LEFT JOIN item_rollup AS i ON i.purchase_order_id = p.purchase_order_id
LEFT JOIN mdm.warehouse AS w
  ON w.source_warehouse_id = p.wid
 AND w.source_account_id = p.source_account_id;

CREATE OR REPLACE VIEW ads.purchase_inbound_pipeline AS
-- 采购在途明细：仅未到货完成的明细行，供补货计划判断「货在路上、何时到」
SELECT
    p.order_sn,
    p.supplier_name,
    p.status_text,
    p.status_shipped_text,
    i.purchase_order_item_id,
    i.plan_sn,
    i.product_sku_id,
    COALESCE(i.sku, ps.business_sku) AS sku,
    ps.sku_name,
    i.product_name,
    i.quantity_plan,
    i.quantity_real,
    i.quantity_entry,
    i.quantity_receive,
    i.expect_arrive_time,
    p.order_time,
    p.create_time,
    i.last_seen_at AS synced_at
FROM dwd.fact_purchase_order_item AS i
JOIN dwd.fact_purchase_order AS p
  ON p.purchase_order_id = i.purchase_order_id
LEFT JOIN mdm.product_sku AS ps
  ON ps.product_sku_id = i.product_sku_id
WHERE i.is_current
  AND COALESCE(i.is_delete, 0) = 0
  AND COALESCE(i.quantity_receive, 0) > 0
  AND COALESCE(p.status, 0) NOT IN (-1);

CREATE OR REPLACE VIEW ads.purchase_plan_overview AS
SELECT
    pp.purchase_plan_id,
    pp.plan_sn,
    pp.ppg_sn,
    pp.status,
    pp.status_text,
    pp.product_sku_id,
    COALESCE(pp.sku, ps.business_sku) AS sku,
    ps.sku_name,
    pp.product_name,
    pp.spu_name,
    pp.supplier_name,
    pp.purchaser_name,
    pp.cg_opt_username,
    pp.wid,
    pp.warehouse_name,
    pp.quantity_plan,
    pp.expect_arrive_time,
    pp.create_time,
    pp.update_time,
    pp.last_seen_at AS synced_at
FROM dwd.fact_purchase_plan AS pp
LEFT JOIN mdm.product_sku AS ps
  ON ps.product_sku_id = pp.product_sku_id
WHERE pp.is_current;

CREATE OR REPLACE VIEW ads_cn."采购单列表" AS
SELECT
    order_sn AS "采购单号",
    custom_order_sn AS "自定义单号",
    supplier_name AS "供应商",
    opt_realname AS "采购员",
    status_text AS "采购单状态",
    status_shipped_text AS "到货状态",
    pay_status_text AS "付款状态",
    COALESCE(warehouse_name, source_warehouse_name) AS "仓库",
    quantity_total AS "采购总量",
    quantity_entry AS "已入库量",
    quantity_receive AS "待到货量",
    amount_total AS "货物总价",
    total_price AS "总金额",
    purchase_currency AS "采购币种",
    purchase_type_text AS "采购类型",
    item_count AS "商品行数",
    sku_count AS "SKU数",
    earliest_pending_arrival AS "最早待到货日期",
    latest_expect_arrival AS "最晚期待到货日期",
    receipt_rate_percent AS "入库率_百分比",
    order_time AS "下单时间",
    create_time AS "创建时间",
    update_time AS "更新时间",
    synced_at AS "数据刷新时间"
FROM ads.purchase_order_overview;

CREATE OR REPLACE VIEW ads_cn."采购在途明细" AS
SELECT
    order_sn AS "采购单号",
    supplier_name AS "供应商",
    status_text AS "采购单状态",
    status_shipped_text AS "到货状态",
    plan_sn AS "采购计划号",
    sku AS "SKU",
    sku_name AS "商品名称",
    product_name AS "品名",
    quantity_plan AS "计划采购量",
    quantity_real AS "实际采购量",
    quantity_entry AS "已入库量",
    quantity_receive AS "待到货量",
    expect_arrive_time AS "期待到货时间",
    order_time AS "下单时间",
    create_time AS "创建时间",
    synced_at AS "数据刷新时间"
FROM ads.purchase_inbound_pipeline;

CREATE OR REPLACE VIEW ads_cn."采购计划列表" AS
SELECT
    plan_sn AS "采购计划号",
    ppg_sn AS "计划批次号",
    status_text AS "计划状态",
    sku AS "SKU",
    sku_name AS "商品名称",
    product_name AS "品名",
    spu_name AS "款名",
    supplier_name AS "供应商",
    purchaser_name AS "采购方",
    cg_opt_username AS "采购员",
    warehouse_name AS "仓库",
    quantity_plan AS "计划采购量",
    expect_arrive_time AS "期望到货时间",
    create_time AS "创建时间",
    update_time AS "更新时间",
    synced_at AS "数据刷新时间"
FROM ads.purchase_plan_overview;

COMMENT ON VIEW ads.purchase_inbound_pipeline IS
    '采购在途明细（quantity_receive>0 且未作废），发货/补货计划的到货时间来源';
COMMENT ON VIEW ads_cn."采购单列表" IS
    '领星【采购 > 采购单】业务查询视图，日期采用上海时区来源语义';
COMMENT ON VIEW ads_cn."采购在途明细" IS
    '在途采购明细，逐SKU给出待到货量与期待到货时间，不丢弃未映射SKU';
COMMENT ON VIEW ads_cn."采购计划列表" IS
    '领星【采购 > 采购计划】业务查询视图，一行一个采购计划号';

GRANT SELECT ON ads.purchase_order_overview TO ro_metabase, ro_ai;
GRANT SELECT ON ads.purchase_inbound_pipeline TO ro_metabase, ro_ai;
GRANT SELECT ON ads.purchase_plan_overview TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."采购单列表" TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."采购在途明细" TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."采购计划列表" TO ro_metabase, ro_ai;

-- ---------------------------------------------------------------------------
-- 数据质量规则：确保采购单事实非空（同步落库门禁）
-- ---------------------------------------------------------------------------

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code,
    query_key, comparison_operator, threshold_value, failure_severity,
    owner_role, details
)
VALUES (
    'purchase_order_fact_nonempty', '采购单事实非空',
    'dwd.fact_purchase_order', 'lingxing_purchase_order',
    'purchase_order_fact_count', 'gte', 1, 'fail', 'operations', '{}'::jsonb
)
ON CONFLICT (rule_code) DO UPDATE
SET rule_name = EXCLUDED.rule_name,
    checked_table = EXCLUDED.checked_table,
    scope_job_code = EXCLUDED.scope_job_code,
    query_key = EXCLUDED.query_key,
    comparison_operator = EXCLUDED.comparison_operator,
    threshold_value = EXCLUDED.threshold_value,
    failure_severity = EXCLUDED.failure_severity,
    owner_role = EXCLUDED.owner_role,
    details = EXCLUDED.details,
    updated_at = now();

COMMIT;
