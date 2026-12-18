-- 071_lingxing_purchase_documents.sql
-- 领星【采购收货单 / 仓储入库单】：
-- 补齐采购四级单据链 采购计划 → 采购单 → 收货单 → 入库单。
-- 收货单明细经 business_order_sn + order_item_id 解析到采购单明细；
-- 入库单明细经 purchase_order_sn + purchase_item_id 解析到采购单明细。
-- 注意命名：本迁移的「入库单」(inbound_order) 是仓储入库单据，
-- 与既有「发货单」(lingxing_inbound_shipment, ads_cn."发货单列表") 完全无关。
-- 同步所有单据类型（含委外收货、调拨/退货入库），视图层负责标注与过滤。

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
    'purchase_receipt',
    '领星采购收货单',
    '/erp/sc/routing/deliveryReceipt/PurchaseReceiptOrder/getOrderList',
    ARRAY['order_sn'],
    '{
      "grain":"lingxing purchase receipt (head+item)",
      "initial_backfill_days":365,
      "daily_update_lookback_days":30,
      "date_range_semantics":"double_closed",
      "token_bucket_capacity":1,
      "page_size":200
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
    'inbound_order',
    '领星入库单',
    '/erp/sc/routing/storage/inbound/getOrders',
    ARRAY['order_sn'],
    '{
      "grain":"lingxing inbound order (head+item)",
      "initial_backfill_days":365,
      "daily_update_lookback_days":30,
      "date_range_semantics":"double_closed",
      "token_bucket_capacity":1,
      "page_size":100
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
    'lingxing_purchase_receipt',
    '领星采购收货单同步',
    '/erp/sc/routing/deliveryReceipt/PurchaseReceiptOrder/getOrderList',
    'dwd.fact_purchase_receipt',
    'daily 01:00 Asia/Shanghai',
    '{
      "mode":"rolling_update_window",
      "initial_backfill_days":365,
      "creation_scope_days":365,
      "update_lookback_days":30,
      "page_size":200,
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
    'lingxing_inbound_order',
    '领星入库单同步',
    '/erp/sc/routing/storage/inbound/getOrders',
    'dwd.fact_inbound_order',
    'daily 01:00 Asia/Shanghai',
    '{
      "mode":"rolling_update_window",
      "initial_backfill_days":365,
      "creation_scope_days":365,
      "update_lookback_days":30,
      "page_size":100,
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

CREATE TABLE IF NOT EXISTS stg.lingxing_purchase_receipt (
    purchase_receipt_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,           -- order_sn
    order_sn text NOT NULL,                   -- 收货单号 CR...
    status integer,                           -- 10待收货/40已完成
    create_uid bigint,
    create_realname text,
    create_time timestamptz,
    receive_time timestamptz,                 -- 收货时间
    receive_uid bigint,
    receive_realname text,
    wid bigint,                               -- 仓库id
    order_type integer,                       -- 1采购订单/2委外订单
    qc_type integer,                          -- 1仓库质检/2预检/3免检
    business_order_sn text,                   -- 来源采购单号 PO...
    inbound_order_sns text[] NOT NULL DEFAULT '{}'::text[],  -- 关联入库单号
    supplier_id bigint,
    logistics_company text,
    logistics_order_no text,
    expect_arrival_time date,                 -- 预计到货时间
    shipping_currency text,
    shipping_cost numeric,
    other_currency text,
    other_fee numeric,
    opt_uid bigint,                           -- 采购员id
    opt_realname text,
    remark text,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_prcpt_status_receive
    ON stg.lingxing_purchase_receipt (status, receive_time DESC);

CREATE INDEX IF NOT EXISTS idx_stg_prcpt_business_sn
    ON stg.lingxing_purchase_receipt (business_order_sn)
    WHERE NULLIF(business_order_sn, '') IS NOT NULL;

CREATE TABLE IF NOT EXISTS stg.lingxing_purchase_receipt_item (
    purchase_receipt_item_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    purchase_receipt_stg_id bigint NOT NULL
        REFERENCES stg.lingxing_purchase_receipt(purchase_receipt_stg_id)
        ON DELETE CASCADE,
    source_item_key text NOT NULL,            -- item_id 或业务回退键
    item_id bigint,                           -- 收货单子项id
    order_item_id bigint,                     -- 采购单子项id（对应 fact_purchase_order_item.source_item_id）
    product_name text,
    sku text,
    fnsku text,
    seller_id text,
    notice_num_total numeric,                 -- 通知收货量
    product_receive_num numeric,              -- 收货量
    quantity_qc_prepare numeric,              -- 待检量
    quantity_qc_already numeric,              -- 已检量
    quality_examine_status integer,           -- 0未质检/1部分质检/2完成质检
    qc_sn text[] NOT NULL DEFAULT '{}'::text[],  -- 关联质检单号
    remark text,
    source_payload jsonb NOT NULL,
    UNIQUE (purchase_receipt_stg_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_stg_prcpt_item_sku
    ON stg.lingxing_purchase_receipt_item (sku);

CREATE INDEX IF NOT EXISTS idx_stg_prcpt_item_order_item
    ON stg.lingxing_purchase_receipt_item (order_item_id)
    WHERE order_item_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS stg.lingxing_inbound_order (
    inbound_order_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,           -- order_sn
    order_sn text NOT NULL,                   -- 入库单号 IB...
    status integer,                           -- 10待提交/20待入库/40已完成/50已取消/121待审核/122已驳回
    status_text text,
    type integer,                             -- -1其他/1其他(非自定义)/2采购入库/3调拨/4赠品/26退货/27移除
    type_text text,
    custom_type_id bigint,
    custom_type_name text,
    wid bigint,
    ware_house_name text,                     -- 来源字段名即 ware_house_name，可能为空
    purchase_order_sn text,                   -- 采购单号 PO...
    custom_purchase_order_sn text,
    receipt_order_sn text,                    -- 收货单号 CR...
    opt_uid bigint,
    opt_time timestamptz,                     -- 入库时间
    opt_realname text,                        -- 入库人
    inbound_time timestamptz,                 -- 自定义入库时间
    commit_uid bigint,
    commit_realname text,
    commit_time timestamptz,
    revoke_uid bigint,
    revoke_realname text,
    revoke_time timestamptz,
    create_uid bigint,
    create_realname text,
    create_time timestamptz,
    supplier_id bigint,
    supplier_name text,
    source_sn text,                           -- 关联单号
    order_amount numeric,                     -- 单据入库成本（随币种）
    cg_uid bigint,
    cg_realname text,
    return_price numeric,                     -- 来源字段名即 return_price，语义为运费
    currency text,                            -- 运费币种
    other_fee numeric,
    fee_part_type text,                       -- 费用分配方式
    fee_part_type_text text,
    inbound_idempotent_code text,             -- 客户参考单号
    increment_time timestamptz,               -- 单据数据更新时间
    origin_purchase_rate numeric,             -- 采购汇率（来源原值）
    origin_shipping_currency text,
    origin_shipping_fee numeric,
    custom_fields jsonb NOT NULL DEFAULT '{}'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_ibo_status_incr
    ON stg.lingxing_inbound_order (status, increment_time DESC);

CREATE INDEX IF NOT EXISTS idx_stg_ibo_po_sn
    ON stg.lingxing_inbound_order (purchase_order_sn)
    WHERE NULLIF(purchase_order_sn, '') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_stg_ibo_receipt_sn
    ON stg.lingxing_inbound_order (receipt_order_sn)
    WHERE NULLIF(receipt_order_sn, '') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_stg_ibo_type
    ON stg.lingxing_inbound_order (type);

CREATE TABLE IF NOT EXISTS stg.lingxing_inbound_order_item (
    inbound_order_item_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    inbound_order_stg_id bigint NOT NULL
        REFERENCES stg.lingxing_inbound_order(inbound_order_stg_id)
        ON DELETE CASCADE,
    source_item_key text NOT NULL,            -- purchase_item_id 或业务回退键
    purchase_item_id bigint,                  -- 采购单子项id（对应 fact_purchase_order_item.source_item_id）
    sku text,
    product_name text,
    fnsku text,
    seller_id text,
    price numeric,                            -- 采购单价
    amount numeric,                           -- 入库成本
    fee_cost numeric,                         -- 费用
    product_good_num numeric,                 -- 良品量
    product_bad_num numeric,                  -- 次品量
    product_qc_num numeric,                   -- 待检量
    product_total numeric,                    -- 入库量
    product_amounts numeric,                  -- 货值
    product_onshelf_num numeric,              -- 上架量
    product_shelf_num numeric,                -- 货架量
    single_fee numeric,                       -- 单位费用
    single_stock_cost numeric,                -- 单位入库成本
    unit_head_fee numeric,                    -- 头程单位费用
    head_way_fee numeric,                     -- 头程费用
    product_remark text,
    custom_fields jsonb NOT NULL DEFAULT '{}'::jsonb,
    source_payload jsonb NOT NULL,
    UNIQUE (inbound_order_stg_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_stg_ibo_item_sku
    ON stg.lingxing_inbound_order_item (sku);

CREATE INDEX IF NOT EXISTS idx_stg_ibo_item_purchase_item
    ON stg.lingxing_inbound_order_item (purchase_item_id)
    WHERE purchase_item_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- DWD：内部稳定 ID + 来源唯一键；解析到采购单明细的外键允许 NULL（不拒收）。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_receipt (
    purchase_receipt_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    order_sn text NOT NULL,
    status integer,
    create_uid bigint,
    create_realname text,
    create_time timestamptz,
    receive_time timestamptz,
    receive_uid bigint,
    receive_realname text,
    wid bigint,
    order_type integer,
    qc_type integer,
    business_order_sn text,
    inbound_order_sns text[] NOT NULL DEFAULT '{}'::text[],
    supplier_id bigint,
    logistics_company text,
    logistics_order_no text,
    expect_arrival_time date,
    shipping_currency text,
    shipping_cost numeric,
    other_currency text,
    other_fee numeric,
    opt_uid bigint,
    opt_realname text,
    remark text,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_prcpt_status_receive
    ON dwd.fact_purchase_receipt (status, receive_time DESC);

CREATE INDEX IF NOT EXISTS idx_fact_prcpt_business_sn
    ON dwd.fact_purchase_receipt (business_order_sn)
    WHERE NULLIF(business_order_sn, '') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_fact_prcpt_order_sn
    ON dwd.fact_purchase_receipt (order_sn);

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_receipt_item (
    purchase_receipt_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    purchase_receipt_id bigint NOT NULL
        REFERENCES dwd.fact_purchase_receipt(purchase_receipt_id),
    source_item_key text NOT NULL,
    item_id bigint,
    order_item_id bigint,
    purchase_order_item_id bigint
        REFERENCES dwd.fact_purchase_order_item(purchase_order_item_id),
        -- 经 business_order_sn→order_sn + order_item_id→source_item_id 解析；
        -- 未解析保持 NULL，不拒收（raw-data-first）
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    product_name text,
    sku text,
    fnsku text,
    seller_id text,
    notice_num_total numeric,
    product_receive_num numeric,
    quantity_qc_prepare numeric,
    quantity_qc_already numeric,
    quality_examine_status integer,
    qc_sn text[] NOT NULL DEFAULT '{}'::text[],
    remark text,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    is_current boolean NOT NULL DEFAULT true,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (purchase_receipt_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_fact_prcpt_item_sku
    ON dwd.fact_purchase_receipt_item (sku)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_prcpt_item_product
    ON dwd.fact_purchase_receipt_item (product_sku_id)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_prcpt_item_poi
    ON dwd.fact_purchase_receipt_item (purchase_order_item_id)
    WHERE is_current AND purchase_order_item_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS dwd.fact_inbound_order (
    inbound_order_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    order_sn text NOT NULL,
    status integer,
    status_text text,
    type integer,
    type_text text,
    custom_type_id bigint,
    custom_type_name text,
    wid bigint,
    ware_house_name text,
    purchase_order_sn text,
    custom_purchase_order_sn text,
    receipt_order_sn text,
    opt_uid bigint,
    opt_time timestamptz,
    opt_realname text,
    inbound_time timestamptz,
    commit_time timestamptz,
    revoke_time timestamptz,
    create_time timestamptz,
    supplier_id bigint,
    supplier_name text,
    source_sn text,
    order_amount numeric,
    cg_uid bigint,
    cg_realname text,
    return_price numeric,                     -- 来源字段名 return_price，语义为运费
    currency text,
    other_fee numeric,
    fee_part_type text,
    fee_part_type_text text,
    inbound_idempotent_code text,
    increment_time timestamptz,
    origin_purchase_rate numeric,
    origin_shipping_currency text,
    origin_shipping_fee numeric,
    custom_fields jsonb NOT NULL DEFAULT '{}'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_ibo_status_incr
    ON dwd.fact_inbound_order (status, increment_time DESC);

CREATE INDEX IF NOT EXISTS idx_fact_ibo_po_sn
    ON dwd.fact_inbound_order (purchase_order_sn)
    WHERE NULLIF(purchase_order_sn, '') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_fact_ibo_receipt_sn
    ON dwd.fact_inbound_order (receipt_order_sn)
    WHERE NULLIF(receipt_order_sn, '') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_fact_ibo_order_sn
    ON dwd.fact_inbound_order (order_sn);

CREATE INDEX IF NOT EXISTS idx_fact_ibo_type
    ON dwd.fact_inbound_order (type);

CREATE TABLE IF NOT EXISTS dwd.fact_inbound_order_item (
    inbound_order_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    inbound_order_id bigint NOT NULL
        REFERENCES dwd.fact_inbound_order(inbound_order_id),
    source_item_key text NOT NULL,
    purchase_item_id bigint,
    purchase_order_item_id bigint
        REFERENCES dwd.fact_purchase_order_item(purchase_order_item_id),
        -- 经 purchase_order_sn→order_sn + purchase_item_id→source_item_id 解析；
        -- 调拨/退货/移除等非采购入库天然为 NULL
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    sku text,
    product_name text,
    fnsku text,
    seller_id text,
    price numeric,
    amount numeric,
    fee_cost numeric,
    product_good_num numeric,
    product_bad_num numeric,
    product_qc_num numeric,
    product_total numeric,
    product_amounts numeric,
    product_onshelf_num numeric,
    product_shelf_num numeric,
    single_fee numeric,
    single_stock_cost numeric,
    unit_head_fee numeric,
    head_way_fee numeric,
    product_remark text,
    custom_fields jsonb NOT NULL DEFAULT '{}'::jsonb,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    is_current boolean NOT NULL DEFAULT true,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (inbound_order_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_fact_ibo_item_sku
    ON dwd.fact_inbound_order_item (sku)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_ibo_item_product
    ON dwd.fact_inbound_order_item (product_sku_id)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_ibo_item_poi
    ON dwd.fact_inbound_order_item (purchase_order_item_id)
    WHERE is_current AND purchase_order_item_id IS NOT NULL;

COMMENT ON TABLE dwd.fact_purchase_receipt IS
    '领星采购收货单原子事实（【采购>收货单列表】接口），一条来源收货单一个内部稳定ID；注意与仓储入库单区分';
COMMENT ON TABLE dwd.fact_purchase_receipt_item IS
    '收货单商品明细；purchase_order_item_id为解析到采购单明细的外键，未解析为NULL';
COMMENT ON COLUMN dwd.fact_purchase_receipt_item.order_item_id IS
    '来源采购单子项id，对应 dwd.fact_purchase_order_item.source_item_id（单内唯一，须经单头限定解析）';
COMMENT ON TABLE dwd.fact_inbound_order IS
    '领星仓储入库单原子事实（【仓储>入库单列表】接口），含采购/调拨/退货等全部类型；注意与发货单 fact_lingxing_inbound_shipment 无关';
COMMENT ON TABLE dwd.fact_inbound_order_item IS
    '入库单商品明细；product_good_num/product_bad_num/product_qc_num/product_total 分别为良品/次品/待检/入库量';
COMMENT ON COLUMN dwd.fact_inbound_order.return_price IS
    '来源字段名即 return_price，语义为运费，金额随 currency 币种，不跨币种汇总';
COMMENT ON COLUMN dwd.fact_inbound_order.order_amount IS
    '单据入库成本（含分摊费用），金额随 currency 币种，不跨币种汇总';

-- ---------------------------------------------------------------------------
-- ADS：收货单列表、入库单列表、采购全链路明细（PO明细粒度）。
-- ---------------------------------------------------------------------------

CREATE OR REPLACE VIEW ads.purchase_receipt_overview AS
WITH item_rollup AS (
    SELECT
        purchase_receipt_id,
        count(*) AS item_count,
        count(DISTINCT NULLIF(sku, '')) AS sku_count,
        sum(COALESCE(notice_num_total, 0)) AS notice_qty,
        sum(COALESCE(product_receive_num, 0)) AS received_qty,
        sum(COALESCE(quantity_qc_prepare, 0)) AS qc_pending_qty,
        sum(COALESCE(quantity_qc_already, 0)) AS qc_done_qty
    FROM dwd.fact_purchase_receipt_item
    WHERE is_current
    GROUP BY purchase_receipt_id
)
SELECT
    p.purchase_receipt_id,
    p.order_sn,
    p.status,
    p.status_label,
    p.order_type,
    p.order_type_label,
    p.qc_type,
    p.qc_type_label,
    p.business_order_sn,
    po.order_sn AS purchase_order_order_sn,
    po.supplier_name,
    p.inbound_order_sns,
    p.supplier_id,
    p.receive_time,
    p.receive_realname,
    p.wid,
    w.warehouse_name,
    p.expect_arrival_time,
    p.logistics_company,
    p.logistics_order_no,
    p.shipping_currency,
    p.shipping_cost,
    p.other_currency,
    p.other_fee,
    p.opt_realname,
    p.remark,
    COALESCE(i.item_count, 0) AS item_count,
    COALESCE(i.sku_count, 0) AS sku_count,
    i.notice_qty,
    i.received_qty,
    i.qc_pending_qty,
    i.qc_done_qty,
    CASE
        WHEN COALESCE(i.notice_qty, 0) > 0
        THEN round(100.0 * COALESCE(i.received_qty, 0) / i.notice_qty, 2)
    END AS receipt_rate_percent,
    p.create_time,
    p.last_seen_at AS synced_at
FROM (
    SELECT
        r.*,
        CASE r.status WHEN 10 THEN '待收货' WHEN 40 THEN '已完成' ELSE r.status::text END AS status_label,
        CASE r.order_type WHEN 1 THEN '采购订单' WHEN 2 THEN '委外订单' ELSE r.order_type::text END AS order_type_label,
        CASE r.qc_type WHEN 1 THEN '仓库质检' WHEN 2 THEN '预检' WHEN 3 THEN '免检' ELSE r.qc_type::text END AS qc_type_label
    FROM dwd.fact_purchase_receipt AS r
) AS p
LEFT JOIN item_rollup AS i ON i.purchase_receipt_id = p.purchase_receipt_id
LEFT JOIN dwd.fact_purchase_order AS po
  ON po.source_account_id = p.source_account_id
 AND po.order_sn = p.business_order_sn
LEFT JOIN mdm.warehouse AS w
  ON w.source_warehouse_id = p.wid
 AND w.source_account_id = p.source_account_id;

CREATE OR REPLACE VIEW ads.inbound_order_overview AS
WITH item_rollup AS (
    SELECT
        inbound_order_id,
        count(*) AS item_count,
        count(DISTINCT NULLIF(sku, '')) AS sku_count,
        sum(COALESCE(product_total, 0)) AS inbound_qty,
        sum(COALESCE(product_good_num, 0)) AS good_qty,
        sum(COALESCE(product_bad_num, 0)) AS bad_qty,
        sum(COALESCE(product_qc_num, 0)) AS qc_qty,
        sum(COALESCE(amount, 0)) AS inbound_cost,
        sum(COALESCE(product_amounts, 0)) AS goods_value
    FROM dwd.fact_inbound_order_item
    WHERE is_current
    GROUP BY inbound_order_id
)
SELECT
    p.inbound_order_id,
    p.order_sn,
    p.status,
    p.status_text,
    p.type,
    p.type_text,
    p.custom_type_name,
    p.wid,
    COALESCE(w.warehouse_name, p.ware_house_name) AS warehouse_name,
    p.ware_house_name AS source_warehouse_name,
    p.purchase_order_sn,
    p.custom_purchase_order_sn,
    p.receipt_order_sn,
    p.supplier_id,
    p.supplier_name,
    p.source_sn,
    p.inbound_time,
    p.opt_time,
    p.opt_realname,
    p.cg_realname,
    p.order_amount,
    p.currency,
    p.return_price AS freight_fee,
    p.other_fee,
    p.fee_part_type_text,
    p.inbound_idempotent_code,
    COALESCE(i.item_count, 0) AS item_count,
    COALESCE(i.sku_count, 0) AS sku_count,
    i.inbound_qty,
    i.good_qty,
    i.bad_qty,
    i.qc_qty,
    i.inbound_cost,
    i.goods_value,
    p.create_time,
    p.increment_time,
    p.last_seen_at AS synced_at
FROM dwd.fact_inbound_order AS p
LEFT JOIN item_rollup AS i ON i.inbound_order_id = p.inbound_order_id
LEFT JOIN mdm.warehouse AS w
  ON w.source_warehouse_id = p.wid
 AND w.source_account_id = p.source_account_id;

CREATE OR REPLACE VIEW ads.purchase_chain_trace AS
-- 采购全链路（PO明细粒度）：计划量/实采量 + 下游收货与入库聚合量。
-- 下游按 purchase_order_item_id 聚合后再连接，避免单据扇出导致数量重复计数。
WITH receipt_agg AS (
    SELECT
        ri.purchase_order_item_id,
        count(*) AS receipt_item_count,
        array_agg(DISTINCT r.order_sn ORDER BY r.order_sn)
            FILTER (WHERE r.order_sn IS NOT NULL) AS receipt_order_sns,
        max(r.receive_time) AS last_receive_time,
        sum(COALESCE(ri.notice_num_total, 0)) AS notice_qty,
        sum(COALESCE(ri.product_receive_num, 0)) AS received_qty
    FROM dwd.fact_purchase_receipt_item AS ri
    JOIN dwd.fact_purchase_receipt AS r
      ON r.purchase_receipt_id = ri.purchase_receipt_id
    WHERE ri.is_current AND ri.purchase_order_item_id IS NOT NULL
    GROUP BY ri.purchase_order_item_id
),
inbound_agg AS (
    SELECT
        ii.purchase_order_item_id,
        count(*) AS inbound_item_count,
        array_agg(DISTINCT o.order_sn ORDER BY o.order_sn)
            FILTER (WHERE o.order_sn IS NOT NULL) AS inbound_order_sns,
        max(o.inbound_time) AS last_inbound_time,
        sum(COALESCE(ii.product_total, 0)) AS inbound_qty,
        sum(COALESCE(ii.product_good_num, 0)) AS good_qty,
        sum(COALESCE(ii.product_bad_num, 0)) AS bad_qty,
        sum(COALESCE(ii.product_qc_num, 0)) AS qc_qty,
        sum(COALESCE(ii.amount, 0)) AS inbound_cost,
        max(o.currency) AS currency
    FROM dwd.fact_inbound_order_item AS ii
    JOIN dwd.fact_inbound_order AS o
      ON o.inbound_order_id = ii.inbound_order_id
    WHERE ii.is_current AND ii.purchase_order_item_id IS NOT NULL
    GROUP BY ii.purchase_order_item_id
)
SELECT
    poi.purchase_order_item_id,
    poi.plan_sn,
    po.order_sn,
    po.status_text,
    po.status_shipped_text,
    poi.sku,
    ps.sku_name,
    poi.product_name,
    poi.quantity_plan,
    poi.quantity_real,
    poi.expect_arrive_time,
    COALESCE(ra.receipt_item_count, 0) AS receipt_item_count,
    ra.receipt_order_sns,
    ra.last_receive_time,
    ra.notice_qty,
    ra.received_qty,
    COALESCE(ia.inbound_item_count, 0) AS inbound_item_count,
    ia.inbound_order_sns,
    ia.last_inbound_time,
    ia.inbound_qty,
    ia.good_qty,
    ia.bad_qty,
    ia.qc_qty,
    ia.inbound_cost,
    ia.currency,
    COALESCE(poi.quantity_real, 0) - COALESCE(ia.inbound_qty, 0) AS pending_inbound_qty,
    poi.last_seen_at AS synced_at
FROM dwd.fact_purchase_order_item AS poi
JOIN dwd.fact_purchase_order AS po
  ON po.purchase_order_id = poi.purchase_order_id
LEFT JOIN mdm.product_sku AS ps
  ON ps.product_sku_id = poi.product_sku_id
LEFT JOIN receipt_agg AS ra
  ON ra.purchase_order_item_id = poi.purchase_order_item_id
LEFT JOIN inbound_agg AS ia
  ON ia.purchase_order_item_id = poi.purchase_order_item_id
WHERE poi.is_current
  AND COALESCE(poi.is_delete, 0) = 0;

CREATE OR REPLACE VIEW ads_cn."收货单列表" AS
SELECT
    order_sn AS "收货单号",
    business_order_sn AS "采购单号",
    status_label AS "收货状态",
    order_type_label AS "收货类型",
    qc_type_label AS "质检类型",
    array_to_string(inbound_order_sns, ',') AS "入库单号",
    COALESCE(supplier_name, supplier_id::text) AS "供应商",
    receive_time AS "收货时间",
    receive_realname AS "收货人",
    COALESCE(warehouse_name, wid::text) AS "仓库",
    expect_arrival_time AS "预计到货时间",
    notice_qty AS "通知收货量",
    received_qty AS "实收数量",
    receipt_rate_percent AS "收货率_百分比",
    qc_pending_qty AS "待检量",
    qc_done_qty AS "已检量",
    item_count AS "商品行数",
    sku_count AS "SKU数",
    logistics_company AS "物流公司",
    logistics_order_no AS "物流单号",
    shipping_currency AS "运费币种",
    shipping_cost AS "运费",
    other_currency AS "其他费用币种",
    other_fee AS "其他费用",
    opt_realname AS "采购员",
    remark AS "备注",
    create_time AS "创建时间",
    synced_at AS "数据刷新时间"
FROM ads.purchase_receipt_overview;

CREATE OR REPLACE VIEW ads_cn."入库单列表" AS
SELECT
    order_sn AS "入库单号",
    status_text AS "入库状态",
    type_text AS "入库类型",
    custom_type_name AS "自定义类型",
    warehouse_name AS "仓库",
    purchase_order_sn AS "采购单号",
    custom_purchase_order_sn AS "自定义采购单号",
    receipt_order_sn AS "收货单号",
    source_sn AS "来源单号",
    supplier_name AS "供应商",
    inbound_time AS "入库时间",
    opt_time AS "操作时间",
    opt_realname AS "入库人",
    cg_realname AS "采购员",
    order_amount AS "入库成本",
    currency AS "币种",
    freight_fee AS "运费",
    other_fee AS "其他费用",
    fee_part_type_text AS "费用分摊方式",
    inbound_qty AS "入库量",
    good_qty AS "良品数",
    bad_qty AS "次品数",
    qc_qty AS "待检数",
    goods_value AS "货值",
    item_count AS "商品行数",
    sku_count AS "SKU数",
    inbound_idempotent_code AS "客户参考单号",
    create_time AS "创建时间",
    increment_time AS "更新时间",
    synced_at AS "数据刷新时间"
FROM ads.inbound_order_overview;

CREATE OR REPLACE VIEW ads_cn."采购全链路明细" AS
SELECT
    plan_sn AS "采购计划号",
    order_sn AS "采购单号",
    status_text AS "采购单状态",
    status_shipped_text AS "到货状态",
    sku AS "SKU",
    sku_name AS "商品名称",
    product_name AS "品名",
    quantity_plan AS "计划采购量",
    quantity_real AS "实际采购量",
    pending_inbound_qty AS "待入库量",
    expect_arrive_time AS "期待到货时间",
    array_to_string(receipt_order_sns, ',') AS "收货单号",
    last_receive_time AS "最近收货时间",
    notice_qty AS "通知收货量",
    received_qty AS "实收数量",
    array_to_string(inbound_order_sns, ',') AS "入库单号",
    last_inbound_time AS "最近入库时间",
    inbound_qty AS "入库量",
    good_qty AS "良品数",
    bad_qty AS "次品数",
    qc_qty AS "待检数",
    inbound_cost AS "入库成本",
    currency AS "币种",
    synced_at AS "数据刷新时间"
FROM ads.purchase_chain_trace;

COMMENT ON VIEW ads.purchase_receipt_overview IS
    '领星收货单总览：单头+明细聚合，供应商名经来源采购单号关联补齐';
COMMENT ON VIEW ads.inbound_order_overview IS
    '领星仓储入库单总览：全部入库类型，含采购入库成本与良次品量；与发货单无关';
COMMENT ON VIEW ads.purchase_chain_trace IS
    '采购全链路（PO明细粒度）：计划/实采 + 收货/入库聚合量与单号，待入库量=实采-入库';
COMMENT ON VIEW ads_cn."收货单列表" IS
    '领星【采购 > 收货单列表】业务查询视图，日期采用上海时区来源语义';
COMMENT ON VIEW ads_cn."入库单列表" IS
    '领星【仓储 > 入库单列表】业务查询视图；注意与「发货单列表」完全不同，发货单见 ads_cn."发货单列表"';
COMMENT ON VIEW ads_cn."采购全链路明细" IS
    '采购计划→采购单→收货单→入库单四级链路的行级对账视图，量纲为采购单明细行';

-- ---------------------------------------------------------------------------
-- 授权（069 起的显式授权约定）
-- ---------------------------------------------------------------------------

GRANT SELECT, INSERT, UPDATE, DELETE ON
    stg.lingxing_purchase_receipt,
    stg.lingxing_purchase_receipt_item,
    stg.lingxing_inbound_order,
    stg.lingxing_inbound_order_item,
    dwd.fact_purchase_receipt,
    dwd.fact_purchase_receipt_item,
    dwd.fact_inbound_order,
    dwd.fact_inbound_order_item
TO rw_sync;

GRANT SELECT ON
    stg.lingxing_purchase_receipt,
    stg.lingxing_purchase_receipt_item,
    stg.lingxing_inbound_order,
    stg.lingxing_inbound_order_item,
    dwd.fact_purchase_receipt,
    dwd.fact_purchase_receipt_item,
    dwd.fact_inbound_order,
    dwd.fact_inbound_order_item
TO ro_metabase, ro_ai;

GRANT SELECT ON
    ads.purchase_receipt_overview,
    ads.inbound_order_overview,
    ads.purchase_chain_trace
TO ro_metabase, ro_ai;

GRANT SELECT ON
    ads_cn."收货单列表",
    ads_cn."入库单列表",
    ads_cn."采购全链路明细"
TO ro_metabase, ro_ai;

-- ---------------------------------------------------------------------------
-- 数据质量规则：收货单/入库单事实非空（同步落库门禁）
-- ---------------------------------------------------------------------------

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code,
    query_key, comparison_operator, threshold_value, failure_severity,
    owner_role, details
)
VALUES (
    'purchase_receipt_fact_nonempty', '收货单事实非空',
    'dwd.fact_purchase_receipt', 'lingxing_purchase_receipt',
    'purchase_receipt_fact_count', 'gte', 1, 'fail', 'operations', '{}'::jsonb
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

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code,
    query_key, comparison_operator, threshold_value, failure_severity,
    owner_role, details
)
VALUES (
    'inbound_order_fact_nonempty', '入库单事实非空',
    'dwd.fact_inbound_order', 'lingxing_inbound_order',
    'inbound_order_fact_count', 'gte', 1, 'fail', 'operations', '{}'::jsonb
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
