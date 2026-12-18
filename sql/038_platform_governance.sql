BEGIN;

-- ---------------------------------------------------------------------------
-- 数据质量规则：规则配置与执行结果分离。执行SQL由受控Python映射维护，
-- 数据库中只保存阈值、严重度、适用任务和责任角色，不执行任意动态SQL。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS meta.data_quality_rule (
    data_quality_rule_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rule_code text NOT NULL UNIQUE,
    rule_name text NOT NULL,
    checked_table text NOT NULL,
    scope_job_code text NOT NULL DEFAULT '*',
    query_key text NOT NULL,
    comparison_operator text NOT NULL
        CHECK (comparison_operator IN ('eq', 'gte', 'lte')),
    threshold_value numeric NOT NULL,
    failure_severity text NOT NULL
        CHECK (failure_severity IN ('warn', 'fail')),
    owner_role text NOT NULL DEFAULT 'data',
    enabled boolean NOT NULL DEFAULT true,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE meta.data_quality_result
    ADD COLUMN IF NOT EXISTS data_quality_rule_id bigint
        REFERENCES meta.data_quality_rule(data_quality_rule_id),
    ADD COLUMN IF NOT EXISTS job_code text,
    ADD COLUMN IF NOT EXISTS sync_run_id bigint
        REFERENCES meta.sync_run(sync_run_id),
    ADD COLUMN IF NOT EXISTS metric_value numeric,
    ADD COLUMN IF NOT EXISTS threshold_value numeric;

CREATE INDEX IF NOT EXISTS idx_quality_result_job_checked
    ON meta.data_quality_result (job_code, checked_at DESC);

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code, query_key,
    comparison_operator, threshold_value, failure_severity, owner_role, details
)
VALUES
    (
        'sync_run_completed', '同步任务成功完成', 'meta.sync_run', '*',
        'sync_run_completed', 'eq', 1, 'fail', 'data',
        '{"description":"每个生产同步任务至少写入一条质量结果"}'::jsonb
    ),
    (
        'catalog_listing_volume', 'Listing基线数量', 'stg.lingxing_listing',
        'lingxing_listing', 'catalog_listing_volume', 'gte', 100000, 'fail',
        'data', '{"baseline":"2026-08"}'::jsonb
    ),
    (
        'catalog_listing_sku_mapping_rate', 'Listing公司SKU映射率',
        'mdm.channel_listing', 'lingxing_listing',
        'catalog_listing_sku_mapping_rate', 'gte', 89, 'warn', 'operations',
        '{"unit":"percent"}'::jsonb
    ),
    (
        'fba_shipment_fact_nonempty', 'FBA货件事实非空',
        'dwd.fact_fba_shipment', 'lingxing_fba_shipment',
        'fba_shipment_fact_count', 'gte', 1, 'fail', 'logistics', '{}'::jsonb
    ),
    (
        'order_fact_nonempty', 'FBA订单事实非空',
        'dwd.fact_sales_order_item', 'lingxing_fba_order_item',
        'order_fact_count', 'gte', 1, 'fail', 'operations', '{}'::jsonb
    ),
    (
        'return_fact_nonempty', '退货事实非空',
        'dwd.fact_return_event', 'lingxing_fba_return',
        'return_fact_count', 'gte', 1, 'fail', 'operations', '{}'::jsonb
    ),
    (
        'voc_snapshot_nonempty', '买家之声当日快照非空',
        'dwd.fact_customer_experience_snapshot', 'lingxing_voice_of_buyer',
        'voc_today_count', 'gte', 1, 'fail', 'operations', '{}'::jsonb
    ),
    (
        'review_listing_mapping_rate', '商品评论Listing关联率',
        'dwd.fact_product_review', 'lingxing_product_review',
        'review_listing_mapping_rate', 'gte', 99, 'warn', 'operations',
        '{"unit":"percent"}'::jsonb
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

-- ---------------------------------------------------------------------------
-- Listing缺SKU运营处理清单：直接关联店铺、当前Listing和当前运营负责人。
-- 异常状态仍以meta.data_exception为唯一事实，本视图只负责安全展示。
-- ---------------------------------------------------------------------------

CREATE OR REPLACE VIEW ads.listing_sku_exception_worklist AS
SELECT
    exception.data_exception_id,
    exception.status AS exception_status,
    exception.severity,
    CASE
        WHEN COALESCE(listing.is_deleted, false) = false
         AND COALESCE(listing.status, 0) = 1 THEN 'P0_ON_SALE'
        WHEN COALESCE(listing.is_deleted, false) = false THEN 'P1_NOT_DELETED'
        ELSE 'P2_DELETED'
    END AS priority_code,
    listing.sid AS lingxing_store_id,
    store.store_id,
    store.store_name,
    listing.seller_sku AS msku,
    listing.asin,
    listing.fnsku,
    listing.item_title,
    listing.status AS listing_status,
    listing.is_deleted,
    owner.employee_id AS operator_employee_id,
    owner.operator_name,
    exception.first_seen_at,
    exception.last_seen_at,
    GREATEST(
        (CURRENT_DATE - exception.first_seen_at::date),
        0
    ) AS open_days,
    exception.source_record_id,
    'PAIR_LOCAL_SKU_IN_LINGXING'::text AS recommended_action,
    exception.message,
    exception.details
FROM meta.data_exception AS exception
LEFT JOIN stg.lingxing_listing AS listing
  ON listing.source_account_id = exception.source_account_id
 AND (listing.sid::text || ':' || listing.seller_sku) = exception.source_record_id
LEFT JOIN mdm.entity_xref AS store_xref
  ON store_xref.source_account_id = listing.source_account_id
 AND store_xref.source_entity_type = 'store'
 AND store_xref.source_record_id = listing.sid::text
 AND store_xref.is_current
LEFT JOIN mdm.store AS store
  ON store.store_id = store_xref.entity_id
LEFT JOIN mdm.channel_listing AS channel_listing
  ON channel_listing.store_id = store.store_id
 AND channel_listing.seller_sku = listing.seller_sku
LEFT JOIN ads.listing_owner_current AS owner
  ON owner.channel_listing_id = channel_listing.channel_listing_id
WHERE exception.exception_code = 'listing_local_sku_missing'
  AND exception.status IN ('open', 'assigned');

CREATE OR REPLACE VIEW ads_cn."Listing缺SKU运营处理清单" AS
SELECT
    data_exception_id AS "异常ID",
    CASE exception_status
        WHEN 'open' THEN '待处理'
        WHEN 'assigned' THEN '处理中'
        ELSE exception_status
    END AS "处理状态",
    CASE priority_code
        WHEN 'P0_ON_SALE' THEN 'P0-在售'
        WHEN 'P1_NOT_DELETED' THEN 'P1-未删除'
        ELSE 'P2-已删除'
    END AS "优先级",
    lingxing_store_id AS "领星店铺ID",
    store_name AS "店铺",
    operator_name AS "运营负责人",
    msku AS "MSKU",
    asin AS "ASIN",
    fnsku AS "FNSKU",
    item_title AS "商品标题",
    listing_status AS "Listing状态",
    is_deleted AS "是否删除",
    first_seen_at AS "首次发现时间",
    last_seen_at AS "最近发现时间",
    open_days AS "待处理天数",
    '在领星Listing中配对正确的公司SKU；同步后异常会自动关闭'::text AS "处理建议",
    message AS "异常说明"
FROM ads.listing_sku_exception_worklist;

COMMENT ON TABLE meta.data_quality_rule IS
    '数据质量规则配置；SQL实现由受控代码query_key映射维护，禁止存放任意执行SQL';
COMMENT ON VIEW ads.listing_sku_exception_worklist IS
    'Listing缺公司SKU运营处理清单，关联店铺、MSKU和当前运营负责人';
COMMENT ON VIEW ads_cn."Listing缺SKU运营处理清单" IS
    '运营处理领星Listing未配对公司SKU的中文清单';

GRANT SELECT ON meta.data_quality_rule TO rw_sync;
GRANT SELECT, INSERT ON meta.data_quality_result TO rw_sync;
GRANT USAGE, SELECT ON SEQUENCE meta.data_quality_result_quality_result_id_seq
    TO rw_sync;
GRANT SELECT ON ads.listing_sku_exception_worklist TO rw_sync, ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."Listing缺SKU运营处理清单" TO rw_sync, ro_metabase, ro_ai;

UPDATE meta.sync_job
SET schedule_expression = '0 4 * * *',
    settings = settings || jsonb_build_object(
        'mode', 'incremental',
        'checkpoint_table', 'meta.sync_job_partition',
        'lookback_hours', 24,
        'weekly_full_reconciliation', 'Sunday 02:00 Asia/Shanghai'
    ),
    updated_at = now()
WHERE job_code IN ('lingxing_product', 'lingxing_listing');

UPDATE meta.source_resource
SET settings = settings || jsonb_build_object(
        'checkpoint_enabled', true,
        'lookback_hours', 24
    ),
    updated_at = now()
WHERE resource_code IN ('product', 'listing');

COMMIT;
