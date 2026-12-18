-- 073_lingxing_purchase_qc.sql
-- 领星【采购 > 质检单列表】：
-- 把采购单据链补成五级 采购计划 → 采购单 → 收货单 → 质检单 → 入库单。
-- 质检记录为扁平结构（一行一个 qc_sn），经 order_sn+order_item_id 解析到采购单明细，
-- 经 delivery_order_sn+delivery_item_id 解析到收货单明细。
-- 注意来源实际字段名与接口文档中文翻译不一致：收货单号为 delivery_order_sn/
-- delivery_item_id，总良品/次品量为 product_good_num/product_bad_num。
-- 百分比字段（qc_rate/qc_rate_pass）来源为 '100%' 形式文本，DWD 转数值(0~100)。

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
    'purchase_qc',
    '领星采购质检单',
    '/erp/sc/routing/deliveryReceipt/ReceiptOrderQc/getOrderList',
    ARRAY['qc_sn'],
    '{
      "grain":"lingxing purchase qc record (one row per qc_sn)",
      "initial_backfill_days":365,
      "daily_lookback_days":30,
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
    'lingxing_purchase_qc',
    '领星采购质检单同步',
    '/erp/sc/routing/deliveryReceipt/ReceiptOrderQc/getOrderList',
    'dwd.fact_purchase_qc',
    'daily 01:00 Asia/Shanghai',
    '{
      "mode":"dual_lookback_window",
      "initial_backfill_days":365,
      "creation_lookback_days":30,
      "qc_time_lookback_days":30,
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
-- STG：扁平结构，一行一个质检记录。ODS 仍保留每次来源版本。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS stg.lingxing_purchase_qc (
    purchase_qc_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,           -- qc_sn
    qc_sn text NOT NULL,                      -- 质检单号 QC...
    status integer,                           -- 0待质检/1已质检/2已免检/10已质检撤销/20已免检撤销
    order_type integer,                       -- 1采购订单/2委外订单
    qc_type integer,                          -- 1仓库质检/2预检/3免检
    qc_method integer,                        -- 1抽检/2全检
    order_sn text,                            -- 来源采购单号 PO...
    custom_order_sn text,
    order_item_id text,                       -- 采购单子项id（来源为文本）
    delivery_order_sn text,                   -- 收货单号 CR...（来源字段名即 delivery_*）
    delivery_item_id text,                    -- 收货单子项id（来源为文本）
    opt_uid bigint,
    opt_realname text,                        -- 采购员
    receive_uid bigint,
    receive_realname text,                    -- 收货人
    receive_time timestamptz,                 -- 到货时间
    qc_uid bigint,
    qc_realname text,                         -- 质检人
    qc_time timestamptz,                      -- 质检时间（待质检为空）
    wid bigint,
    supplier_id bigint,
    sku text,
    product_name text,
    fnsku text,
    seller_id text,
    product_receive_num numeric,              -- 质检量
    qc_num numeric,                           -- 抽检量
    qc_bad_num numeric,                       -- 抽检次品量
    qc_rate text,                             -- 抽检比例（'100%'文本）
    qc_rate_pass text,                        -- 抽检合格率（'100%'文本）
    product_good_num numeric,                 -- 总良品量
    product_bad_num numeric,                  -- 总次品量
    not_qc_num numeric,                       -- 未检量
    product_entry_total numeric,              -- 已入库总量
    product_box_good_num numeric,             -- 装箱良品量
    whb_code_good text,                       -- 可用仓位
    whb_code_bad text,                        -- 次品仓位
    qc_remark text,
    create_time timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_pqc_status_qctime
    ON stg.lingxing_purchase_qc (status, qc_time DESC);

CREATE INDEX IF NOT EXISTS idx_stg_pqc_order_sn
    ON stg.lingxing_purchase_qc (order_sn)
    WHERE NULLIF(order_sn, '') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_stg_pqc_sku
    ON stg.lingxing_purchase_qc (sku);

-- ---------------------------------------------------------------------------
-- DWD：内部稳定 ID + 来源唯一键 + 双解析外键（未解析保持 NULL，不拒收）。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_qc (
    purchase_qc_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    qc_sn text NOT NULL,
    status integer,
    order_type integer,
    qc_type integer,
    qc_method integer,
    order_sn text,
    custom_order_sn text,
    order_item_id text,
    purchase_order_item_id bigint
        REFERENCES dwd.fact_purchase_order_item(purchase_order_item_id),
        -- 经 order_sn→order_sn + order_item_id→source_item_id 解析
    purchase_receipt_item_id bigint
        REFERENCES dwd.fact_purchase_receipt_item(purchase_receipt_item_id),
        -- 经 delivery_order_sn→order_sn + delivery_item_id→source_item_id 解析
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    delivery_order_sn text,
    delivery_item_id text,
    opt_uid bigint,
    opt_realname text,
    receive_uid bigint,
    receive_realname text,
    receive_time timestamptz,
    qc_uid bigint,
    qc_realname text,
    qc_time timestamptz,
    wid bigint,
    supplier_id bigint,
    sku text,
    product_name text,
    fnsku text,
    seller_id text,
    product_receive_num numeric,
    qc_num numeric,
    qc_bad_num numeric,
    qc_rate numeric,                          -- 抽检比例 0~100（来源'100%'转数值）
    qc_rate_pass numeric,                     -- 抽检合格率 0~100（来源'100%'转数值）
    product_good_num numeric,
    product_bad_num numeric,
    not_qc_num numeric,
    product_entry_total numeric,
    product_box_good_num numeric,
    whb_code_good text,
    whb_code_bad text,
    qc_remark text,
    create_time timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_pqc_status_qctime
    ON dwd.fact_purchase_qc (status, qc_time DESC);

CREATE INDEX IF NOT EXISTS idx_fact_pqc_order_sn
    ON dwd.fact_purchase_qc (order_sn)
    WHERE NULLIF(order_sn, '') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_fact_pqc_sku
    ON dwd.fact_purchase_qc (sku);

CREATE INDEX IF NOT EXISTS idx_fact_pqc_poi
    ON dwd.fact_purchase_qc (purchase_order_item_id)
    WHERE purchase_order_item_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_fact_pqc_product
    ON dwd.fact_purchase_qc (product_sku_id)
    WHERE product_sku_id IS NOT NULL;

COMMENT ON TABLE dwd.fact_purchase_qc IS
    '领星采购质检单原子事实（【采购>质检单列表】接口），一行一个qc_sn；'
    'status 0待质检/1已质检/2已免检/10已质检撤销/20已免检撤销';
COMMENT ON COLUMN dwd.fact_purchase_qc.qc_rate IS
    '抽检比例0~100数值；来源为''100%''形式文本，DWD已转换';
COMMENT ON COLUMN dwd.fact_purchase_qc.qc_rate_pass IS
    '抽检合格率0~100数值；来源为''100%''形式文本，DWD已转换';
COMMENT ON COLUMN dwd.fact_purchase_qc.purchase_receipt_item_id IS
    '经delivery_order_sn+delivery_item_id解析到收货明细的外键；待质检记录可能为NULL';

-- ---------------------------------------------------------------------------
-- ADS：质检单列表 + 全链路视图追加质检聚合。
-- ---------------------------------------------------------------------------

CREATE OR REPLACE VIEW ads.purchase_qc_overview AS
SELECT
    q.purchase_qc_id,
    q.qc_sn,
    q.status,
    CASE q.status WHEN 0 THEN '待质检' WHEN 1 THEN '已质检' WHEN 2 THEN '已免检'
        WHEN 10 THEN '已质检（撤销）' WHEN 20 THEN '已免检（撤销）'
        ELSE q.status::text END AS status_label,
    q.order_type,
    q.order_type_label,
    q.qc_type,
    q.qc_type_label,
    q.qc_method,
    q.qc_method_label,
    q.order_sn,
    po.supplier_name,
    q.supplier_id,
    q.custom_order_sn,
    q.delivery_order_sn,
    q.sku,
    ps.sku_name,
    q.product_name,
    q.product_receive_num,
    q.qc_num,
    q.qc_bad_num,
    q.qc_rate,
    q.qc_rate_pass,
    q.product_good_num,
    q.product_bad_num,
    q.not_qc_num,
    q.product_entry_total,
    q.qc_time,
    q.qc_realname,
    q.receive_time,
    q.receive_realname,
    q.opt_realname,
    q.wid,
    w.warehouse_name,
    q.whb_code_good,
    q.whb_code_bad,
    q.qc_remark,
    q.create_time,
    q.last_seen_at AS synced_at
FROM (
    SELECT
        f.*,
        CASE f.order_type WHEN 1 THEN '采购订单' WHEN 2 THEN '委外订单'
            ELSE f.order_type::text END AS order_type_label,
        CASE f.qc_type WHEN 1 THEN '仓库质检' WHEN 2 THEN '预检' WHEN 3 THEN '免检'
            ELSE f.qc_type::text END AS qc_type_label,
        CASE f.qc_method WHEN 1 THEN '抽检' WHEN 2 THEN '全检'
            ELSE f.qc_method::text END AS qc_method_label
    FROM dwd.fact_purchase_qc AS f
) AS q
LEFT JOIN dwd.fact_purchase_order AS po
  ON po.source_account_id = q.source_account_id
 AND po.order_sn = q.order_sn
LEFT JOIN mdm.product_sku AS ps
  ON ps.product_sku_id = q.product_sku_id
LEFT JOIN mdm.warehouse AS w
  ON w.source_warehouse_id = q.wid
 AND w.source_account_id = q.source_account_id;

-- 全链路视图升级：在原四级链路上追加质检聚合（单号/最近质检/合格率加权）。
-- 质检列插入在既有列之间，CREATE OR REPLACE 不允许改列序，需级联重建。
DROP VIEW IF EXISTS ads_cn."采购全链路明细";
DROP VIEW IF EXISTS ads.purchase_chain_trace CASCADE;

CREATE VIEW ads.purchase_chain_trace AS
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
qc_agg AS (
    SELECT
        qc.purchase_order_item_id,
        count(*) AS qc_record_count,
        array_agg(DISTINCT qc.qc_sn ORDER BY qc.qc_sn)
            FILTER (WHERE qc.qc_sn IS NOT NULL) AS qc_order_sns,
        max(qc.qc_time) AS last_qc_time,
        sum(COALESCE(qc.product_receive_num, 0)) AS qc_inspected_qty,
        sum(COALESCE(qc.product_bad_num, 0)) AS qc_bad_qty,
        sum(COALESCE(qc.product_good_num, 0)) AS qc_good_qty
    FROM dwd.fact_purchase_qc AS qc
    WHERE qc.purchase_order_item_id IS NOT NULL
    GROUP BY qc.purchase_order_item_id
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
    COALESCE(qa.qc_record_count, 0) AS qc_record_count,
    qa.qc_order_sns,
    qa.last_qc_time,
    qa.qc_inspected_qty,
    qa.qc_good_qty,
    qa.qc_bad_qty,
    CASE
        WHEN COALESCE(qa.qc_inspected_qty, 0) > 0
        THEN round(100.0 * qa.qc_bad_qty / qa.qc_inspected_qty, 2)
    END AS qc_bad_rate_percent,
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
LEFT JOIN qc_agg AS qa
  ON qa.purchase_order_item_id = poi.purchase_order_item_id
LEFT JOIN inbound_agg AS ia
  ON ia.purchase_order_item_id = poi.purchase_order_item_id
WHERE poi.is_current
  AND COALESCE(poi.is_delete, 0) = 0;

CREATE OR REPLACE VIEW ads_cn."质检单列表" AS
SELECT
    qc_sn AS "质检单号",
    status_label AS "质检状态",
    order_type_label AS "订单类型",
    qc_type_label AS "质检类型",
    qc_method_label AS "质检方式",
    order_sn AS "采购单号",
    delivery_order_sn AS "收货单号",
    COALESCE(supplier_name, supplier_id::text) AS "供应商",
    sku AS "SKU",
    sku_name AS "商品名称",
    product_name AS "品名",
    product_receive_num AS "质检量",
    qc_num AS "抽检量",
    qc_bad_num AS "抽检次品量",
    qc_rate AS "抽检比例_百分比",
    qc_rate_pass AS "抽检合格率_百分比",
    product_good_num AS "总良品量",
    product_bad_num AS "总次品量",
    not_qc_num AS "未检量",
    product_entry_total AS "已入库总量",
    qc_time AS "质检时间",
    qc_realname AS "质检人",
    receive_time AS "到货时间",
    receive_realname AS "收货人",
    opt_realname AS "采购员",
    COALESCE(warehouse_name, wid::text) AS "仓库",
    whb_code_good AS "可用仓位",
    whb_code_bad AS "次品仓位",
    qc_remark AS "备注",
    create_time AS "创建时间",
    synced_at AS "数据刷新时间"
FROM ads.purchase_qc_overview;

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
    array_to_string(qc_order_sns, ',') AS "质检单号",
    last_qc_time AS "最近质检时间",
    qc_inspected_qty AS "质检量",
    qc_good_qty AS "质检良品数",
    qc_bad_qty AS "质检次品数",
    qc_bad_rate_percent AS "质检次品率_百分比",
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

COMMENT ON VIEW ads.purchase_qc_overview IS
    '领星质检单总览：扁平一行一个qc_sn，供应商名经采购单关联补齐';
COMMENT ON VIEW ads_cn."质检单列表" IS
    '领星【采购 > 质检单列表】业务查询视图，含抽检/全检合格率与良次品量';
COMMENT ON VIEW ads_cn."采购全链路明细" IS
    '采购五级链路（计划→采购→收货→质检→入库）行级对账视图，量纲为采购单明细行';

-- ---------------------------------------------------------------------------
-- 授权
-- ---------------------------------------------------------------------------

GRANT SELECT, INSERT, UPDATE, DELETE ON
    stg.lingxing_purchase_qc,
    dwd.fact_purchase_qc
TO rw_sync;

GRANT SELECT ON
    stg.lingxing_purchase_qc,
    dwd.fact_purchase_qc
TO ro_metabase, ro_ai;

GRANT SELECT ON
    ads.purchase_qc_overview
TO ro_metabase, ro_ai;

GRANT SELECT ON
    ads_cn."质检单列表"
TO ro_metabase, ro_ai;

-- 全链路视图被级联重建，补回授权
GRANT SELECT ON
    ads.purchase_chain_trace,
    ads_cn."采购全链路明细"
TO ro_metabase, ro_ai;

-- ---------------------------------------------------------------------------
-- 数据质量规则：质检单事实非空（同步落库门禁）
-- ---------------------------------------------------------------------------

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code,
    query_key, comparison_operator, threshold_value, failure_severity,
    owner_role, details
)
VALUES (
    'purchase_qc_fact_nonempty', '质检单事实非空',
    'dwd.fact_purchase_qc', 'lingxing_purchase_qc',
    'purchase_qc_fact_count', 'gte', 1, 'fail', 'operations', '{}'::jsonb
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
