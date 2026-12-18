-- 领星产品表现（业务报告）：会话/页面浏览量/转化率/BuyBox 的标准化层，
-- 并为 业务."商品运营日报" 增加流量与转化字段。
-- 接口: POST /bd/productPerformance/openApi/asinList（按天调用，行按 sid+asin 聚合）
BEGIN;

CREATE TABLE IF NOT EXISTS stg.lingxing_product_performance (
    source_account_id bigint NOT NULL,
    performance_date date NOT NULL,
    sid bigint NOT NULL,
    asin text NOT NULL,
    volume bigint,
    order_items bigint,
    amount numeric(14,2),
    net_amount numeric(14,2),
    sessions bigint,
    sessions_mobile bigint,
    sessions_total bigint,
    page_views bigint,
    page_views_mobile bigint,
    page_views_total bigint,
    cvr numeric(10,6),
    volume_cvr numeric(10,6),
    ad_cvr numeric(10,6),
    buy_box_percentage numeric(10,6),
    impressions bigint,
    clicks bigint,
    spend numeric(14,2),
    ad_sales_amount numeric(14,2),
    ad_order_quantity bigint,
    cate_rank bigint,
    avg_star numeric(4,2),
    raw_id bigint,
    sync_run_id bigint,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (performance_date, source_account_id, sid, asin)
);

CREATE INDEX IF NOT EXISTS idx_product_performance_date_asin
    ON stg.lingxing_product_performance (performance_date, asin);

GRANT SELECT, INSERT, UPDATE, DELETE ON stg.lingxing_product_performance TO rw_sync;
GRANT SELECT ON stg.lingxing_product_performance TO ro_metabase, ro_ai;

COMMENT ON TABLE stg.lingxing_product_performance IS
    '领星产品表现（亚马逊业务报告口径）：会话/页面浏览量/转化率/BuyBox，按天+店铺+子ASIN';

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, settings
)
VALUES (
    'lingxing',
    'lingxing_product_performance',
    '领星产品表现（业务报告流量与转化）',
    '/bd/productPerformance/openApi/asinList',
    'stg.lingxing_product_performance',
    'daily 08:30/15:30 Asia/Shanghai',
    '{"lookback_days": 7, "date_semantics": "marketplace_local", "per_day_call": true}'::jsonb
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
    'product_performance',
    '领星产品表现（业务报告流量与转化）',
    '/bd/productPerformance/openApi/asinList',
    ARRAY['performance_date', 'sid', 'asin'],
    '{"grain": "performance_date+store+child_asin"}'::jsonb
FROM meta.source_system
WHERE source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    settings = EXCLUDED.settings,
    updated_at = now();

ALTER TABLE "业务"."商品运营日报"
    ADD COLUMN IF NOT EXISTS "会话-浏览器" integer,
    ADD COLUMN IF NOT EXISTS "会话-移动" integer,
    ADD COLUMN IF NOT EXISTS "会话-总量" integer,
    ADD COLUMN IF NOT EXISTS "页面浏览量" integer,
    ADD COLUMN IF NOT EXISTS "综合转化率" numeric(8,6),
    ADD COLUMN IF NOT EXISTS "广告转化率" numeric(8,6),
    ADD COLUMN IF NOT EXISTS "BuyBox占有率" numeric(8,6);

COMMENT ON COLUMN "业务"."商品运营日报"."会话-浏览器" IS '领星产品表现 Sessions-Browser（亚马逊业务报告口径）';
COMMENT ON COLUMN "业务"."商品运营日报"."综合转化率" IS '领星产品表现 CVR，订单量/会话数';
COMMENT ON COLUMN "业务"."商品运营日报"."BuyBox占有率" IS '领星产品表现 Buybox 赢得率';

COMMIT;
