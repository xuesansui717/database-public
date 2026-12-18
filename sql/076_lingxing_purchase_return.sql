-- 076_lingxing_purchase_return.sql
-- 领星【采购 > 采购退货单列表】：
-- 采购退货单为主子表结构（PR 头 + item_list 明细），回指采购单 purchase_order_sn，
-- 补全采购链路的退货环节（计划→采购→收货→质检→入库→退货）。
-- status：5 待退货/10 已处理/20 已作废（单据作废）/121 待审批/122 已驳回/124 已作废（审批作废）。
-- 同步采用双窗口：创建时间（新单，含待审批）+ last_time（状态流转与金额修订）。
-- 注意来源字段名与业务语义：接口文档把明细 replenish_num 标注为"扣款数量"、
-- deduction_amount 标注为"退货金额"，实际按单据退货方式
-- （1 退货扣款 / 2 退货补货）分别取值，DWD 沿用来源字段名不重命名。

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
    'purchase_return',
    '领星采购退货单',
    '/erp/sc/routing/purchase/purchase_return_order/getPurchaseReturnOrderList',
    ARRAY['order_sn'],
    '{
      "grain":"lingxing purchase return order (one row per order_sn)",
      "initial_backfill_days":365,
      "daily_lookback_days":30,
      "date_range_semantics":"dual_lookback",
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
    'lingxing_purchase_return',
    '领星采购退货单同步',
    '/erp/sc/routing/purchase/purchase_return_order/getPurchaseReturnOrderList',
    'dwd.fact_purchase_return_order',
    'daily 01:00 Asia/Shanghai',
    '{
      "mode":"dual_lookback_window",
      "initial_backfill_days":365,
      "creation_lookback_days":30,
      "last_time_lookback_days":30,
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

-- ---------------------------------------------------------------------------
-- STG：主子表结构，一行一个退货单 + item_list 明细。ODS 仍保留每次来源版本。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS stg.lingxing_purchase_return (
    purchase_return_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,           -- order_sn
    order_sn text NOT NULL,                   -- 退货单号 PR...
    purchase_order_sn text,                   -- 来源采购单号 PO...
    wid bigint,                               -- 仓库id
    supplier_id bigint,
    supplier_name text,
    status integer,                           -- 5待退货/10已处理/20单据作废/121待审批/122已驳回/124审批作废
    return_method integer,                    -- 退货方式：1退货扣款/2退货补货
    replenish_method integer,                 -- 补货方式：1源单补货
    return_reason text,                       -- 退货原因
    return_amount_total numeric,              -- 退货总金额
    shipping_price numeric,                   -- 退货运费
    other_fee numeric,                        -- 其他费用
    purchase_currency text,                   -- 采购币种
    remark text,                              -- 单据备注
    create_realname text,                     -- 创建人
    create_uid bigint,
    buyer_realname text,                      -- 采购员
    buyer_uid bigint,
    create_time timestamptz,
    last_time timestamptz,                    -- 更新时间（日常更新窗口维度）
    receipt_funds_order_sn text,              -- 收款单号
    fee_part_type integer,                    -- 费用分配方式：0不分配/1按金额/2按数量
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_pret_status_createtime
    ON stg.lingxing_purchase_return (status, create_time DESC);

CREATE INDEX IF NOT EXISTS idx_stg_pret_po_sn
    ON stg.lingxing_purchase_return (purchase_order_sn)
    WHERE NULLIF(purchase_order_sn, '') IS NOT NULL;

CREATE TABLE IF NOT EXISTS stg.lingxing_purchase_return_item (
    purchase_return_item_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    purchase_return_stg_id bigint NOT NULL
        REFERENCES stg.lingxing_purchase_return(purchase_return_stg_id)
        ON DELETE CASCADE,
    source_item_key text NOT NULL,            -- item_id 或业务回退键
    item_id bigint,                           -- 退货单子项id（唯一键 = 来源退货单 + item_id）
    purchase_order_sn text,                   -- 冗余自单头，便于按采购单+SKU聚合
    sku text,
    spu text,
    spu_name text,                            -- 款名
    product_name text,
    quantity_real numeric,                    -- 采购数量
    return_good_num numeric,                  -- 良品退货量
    return_bad_num numeric,                   -- 次品退货量
    replenish_num numeric,                    -- 接口文档标注"扣款数量"；退货补货时为补货数量
    deduction_amount numeric,                 -- 接口文档标注"退货金额"；退货扣款时为扣款金额
    price numeric,                            -- 含税单价
    expect_arrive_time date,                  -- 预计到货时间
    remark text,
    source_payload jsonb NOT NULL,
    UNIQUE (purchase_return_stg_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_stg_pret_item_sku
    ON stg.lingxing_purchase_return_item (sku);

CREATE INDEX IF NOT EXISTS idx_stg_pret_item_po_sn
    ON stg.lingxing_purchase_return_item (purchase_order_sn)
    WHERE NULLIF(purchase_order_sn, '') IS NOT NULL;

-- ---------------------------------------------------------------------------
-- DWD：内部稳定 ID + 来源唯一键。退货单为扁平单据（无行级 is_current），
-- 明细以 (来源退货单, item_id) 为键覆盖刷新。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_return_order (
    purchase_return_order_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    order_sn text NOT NULL,
    purchase_order_sn text,
    wid bigint,
    supplier_id bigint,
    supplier_name text,
    status integer,                           -- 5待退货/10已处理/20单据作废/121待审批/122已驳回/124审批作废
    return_method integer,                    -- 1退货扣款/2退货补货
    replenish_method integer,                 -- 1源单补货
    return_reason text,
    return_amount_total numeric,
    shipping_price numeric,
    other_fee numeric,
    purchase_currency text,
    remark text,
    create_realname text,
    create_uid bigint,
    buyer_realname text,
    buyer_uid bigint,
    create_time timestamptz,
    last_time timestamptz,
    receipt_funds_order_sn text,
    fee_part_type integer,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_pret_status_createtime
    ON dwd.fact_purchase_return_order (status, create_time DESC);

CREATE INDEX IF NOT EXISTS idx_fact_pret_po_sn
    ON dwd.fact_purchase_return_order (purchase_order_sn)
    WHERE NULLIF(purchase_order_sn, '') IS NOT NULL;

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_return_order_item (
    purchase_return_order_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    purchase_return_order_id bigint NOT NULL
        REFERENCES dwd.fact_purchase_return_order(purchase_return_order_id),
    source_item_key text NOT NULL,
    item_id bigint,
    purchase_order_sn text,
    sku text,
    spu text,
    spu_name text,
    product_name text,
    quantity_real numeric,
    return_good_num numeric,                  -- 良品退货量
    return_bad_num numeric,                   -- 次品退货量
    replenish_num numeric,                    -- 接口文档标注"扣款数量"；退货补货时为补货数量
    deduction_amount numeric,                 -- 接口文档标注"退货金额"；退货扣款时为扣款金额
    price numeric,
    expect_arrive_time date,
    remark text,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (purchase_return_order_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_fact_pret_item_sku
    ON dwd.fact_purchase_return_order_item (sku);

CREATE INDEX IF NOT EXISTS idx_fact_pret_item_po_sn
    ON dwd.fact_purchase_return_order_item (purchase_order_sn)
    WHERE NULLIF(purchase_order_sn, '') IS NOT NULL;

COMMENT ON TABLE dwd.fact_purchase_return_order IS
    '领星采购退货单原子事实（【采购>退货单列表】接口），一行一个order_sn，'
    '经purchase_order_sn回指采购单；'
    'status 5待退货/10已处理/20单据作废/121待审批/122已驳回/124审批作废';
COMMENT ON COLUMN dwd.fact_purchase_return_order.return_method IS
    '退货方式：1退货扣款/2退货补货';
COMMENT ON COLUMN dwd.fact_purchase_return_order.replenish_method IS
    '补货方式：1源单补货';
COMMENT ON COLUMN dwd.fact_purchase_return_order.fee_part_type IS
    '费用分配方式：0不分配/1按金额/2按数量';
COMMENT ON TABLE dwd.fact_purchase_return_order_item IS
    '领星采购退货单明细，唯一键为来源退货单+item_id；'
    'purchase_order_sn冗余自单头，便于按采购单+SKU聚合退货量';
COMMENT ON COLUMN dwd.fact_purchase_return_order_item.return_good_num IS
    '良品退货量';
COMMENT ON COLUMN dwd.fact_purchase_return_order_item.return_bad_num IS
    '次品退货量';
COMMENT ON COLUMN dwd.fact_purchase_return_order_item.replenish_num IS
    '接口文档标注"扣款数量"；退货方式为退货补货时为补货数量';
COMMENT ON COLUMN dwd.fact_purchase_return_order_item.deduction_amount IS
    '接口文档标注"退货金额"；退货方式为退货扣款时为扣款金额';

-- ---------------------------------------------------------------------------
-- 授权
-- ---------------------------------------------------------------------------

GRANT SELECT, INSERT, UPDATE, DELETE ON
    stg.lingxing_purchase_return,
    stg.lingxing_purchase_return_item,
    dwd.fact_purchase_return_order,
    dwd.fact_purchase_return_order_item
TO rw_sync;

GRANT SELECT ON
    stg.lingxing_purchase_return,
    stg.lingxing_purchase_return_item,
    dwd.fact_purchase_return_order,
    dwd.fact_purchase_return_order_item
TO ro_metabase, ro_ai;

-- ---------------------------------------------------------------------------
-- 数据质量规则：退货单事实非空（同步落库门禁）
-- ---------------------------------------------------------------------------

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code,
    query_key, comparison_operator, threshold_value, failure_severity,
    owner_role, details
)
VALUES (
    'purchase_return_fact_nonempty', '采购退货单事实非空',
    'dwd.fact_purchase_return_order', 'lingxing_purchase_return',
    'purchase_return_fact_count', 'gte', 1, 'fail', 'operations', '{}'::jsonb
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
