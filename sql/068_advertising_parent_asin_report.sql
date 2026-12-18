-- 补齐广告7天广告SKU指标，并创建父ASIN广告业务报告。
-- 现有广告原始响应已包含 same_*_7d，本迁移从ODS回填，不重新请求领星历史接口。
BEGIN;

ALTER TABLE stg.lingxing_ad_campaign_daily
    ADD COLUMN IF NOT EXISTS same_orders_7d numeric(20,6),
    ADD COLUMN IF NOT EXISTS same_sales_7d numeric(20,6),
    ADD COLUMN IF NOT EXISTS same_units_7d numeric(20,6);
ALTER TABLE stg.lingxing_ad_product_daily
    ADD COLUMN IF NOT EXISTS same_orders_7d numeric(20,6),
    ADD COLUMN IF NOT EXISTS same_sales_7d numeric(20,6),
    ADD COLUMN IF NOT EXISTS same_units_7d numeric(20,6);
ALTER TABLE dwd.fact_ad_campaign_daily
    ADD COLUMN IF NOT EXISTS same_orders_7d numeric(20,6),
    ADD COLUMN IF NOT EXISTS same_sales_7d numeric(20,6),
    ADD COLUMN IF NOT EXISTS same_units_7d numeric(20,6);
ALTER TABLE dwd.fact_ad_product_daily
    ADD COLUMN IF NOT EXISTS same_orders_7d numeric(20,6),
    ADD COLUMN IF NOT EXISTS same_sales_7d numeric(20,6),
    ADD COLUMN IF NOT EXISTS same_units_7d numeric(20,6);

UPDATE stg.lingxing_ad_campaign_daily AS target
SET same_orders_7d = CASE WHEN raw.payload->>'same_orders_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                          THEN (raw.payload->>'same_orders_7d')::numeric END,
    same_sales_7d = CASE WHEN raw.payload->>'same_sales_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                         THEN (raw.payload->>'same_sales_7d')::numeric END,
    same_units_7d = CASE WHEN raw.payload->>'same_units_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                         THEN (raw.payload->>'same_units_7d')::numeric END
FROM ods.source_api_raw AS raw
WHERE raw.raw_id = target.raw_id
  AND raw.resource_code = 'ad_campaign_daily';

UPDATE stg.lingxing_ad_product_daily AS target
SET same_orders_7d = CASE WHEN raw.payload->>'same_orders_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                          THEN (raw.payload->>'same_orders_7d')::numeric END,
    same_sales_7d = CASE WHEN raw.payload->>'same_sales_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                         THEN (raw.payload->>'same_sales_7d')::numeric END,
    same_units_7d = CASE WHEN raw.payload->>'same_units_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                         THEN (raw.payload->>'same_units_7d')::numeric END
FROM ods.source_api_raw AS raw
WHERE raw.raw_id = target.raw_id
  AND raw.resource_code = 'ad_product_daily';

UPDATE dwd.fact_ad_campaign_daily AS target
SET same_orders_7d = CASE WHEN raw.payload->>'same_orders_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                          THEN (raw.payload->>'same_orders_7d')::numeric END,
    same_sales_7d = CASE WHEN raw.payload->>'same_sales_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                         THEN (raw.payload->>'same_sales_7d')::numeric END,
    same_units_7d = CASE WHEN raw.payload->>'same_units_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                         THEN (raw.payload->>'same_units_7d')::numeric END
FROM ods.source_api_raw AS raw
WHERE raw.raw_id = target.raw_id
  AND raw.resource_code = 'ad_campaign_daily';

UPDATE dwd.fact_ad_product_daily AS target
SET same_orders_7d = CASE WHEN raw.payload->>'same_orders_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                          THEN (raw.payload->>'same_orders_7d')::numeric END,
    same_sales_7d = CASE WHEN raw.payload->>'same_sales_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                         THEN (raw.payload->>'same_sales_7d')::numeric END,
    same_units_7d = CASE WHEN raw.payload->>'same_units_7d' ~ '^-?[0-9]+([.][0-9]+)?$'
                         THEN (raw.payload->>'same_units_7d')::numeric END
FROM ods.source_api_raw AS raw
WHERE raw.raw_id = target.raw_id
  AND raw.resource_code = 'ad_product_daily';

CREATE TABLE IF NOT EXISTS "业务"."广告报告（父ASIN）" (
    "日期" date NOT NULL,
    "店铺" text NOT NULL,
    "站点" text NOT NULL,
    "父ASIN" text NOT NULL,
    "广告组合ID" text NOT NULL DEFAULT '',
    "广告类型" text NOT NULL DEFAULT '',
    "货币" text NOT NULL DEFAULT '',
    "广告活动ID" text NOT NULL DEFAULT '',
    "广告活动名称" text,
    "国家/地区" text,
    "广告组ID" text NOT NULL DEFAULT '',
    "广告组名称" text,
    "零售商" text,
    "投放" text,
    "匹配类型" text,
    "展示量" bigint NOT NULL DEFAULT 0,
    "搜索结果首页首位展示量份额" numeric(12,8),
    "点击量" bigint NOT NULL DEFAULT 0,
    "点击率(CTR)" numeric(12,8),
    "每次点击成本(CPC)" numeric(20,6),
    "花费" numeric(20,6) NOT NULL DEFAULT 0,
    "广告投入产出比 (ACOS) 总计" numeric(20,8),
    "总广告投资回报率 (ROAS)" numeric(20,8),
    "7天总销售额" numeric(20,6) NOT NULL DEFAULT 0,
    "7天总订单数(#)" numeric(20,6) NOT NULL DEFAULT 0,
    "7天总销售量(#)" numeric(20,6) NOT NULL DEFAULT 0,
    "7天的转化率" numeric(12,8),
    "7天内广告SKU销售量(#)" numeric(20,6) NOT NULL DEFAULT 0,
    "7天内其他SKU销售量(#)" numeric(20,6) NOT NULL DEFAULT 0,
    "7天内广告SKU销售额" numeric(20,6) NOT NULL DEFAULT 0,
    "7天内其他SKU销售额" numeric(20,6) NOT NULL DEFAULT 0,
    "数据更新时间" timestamptz,
    "业务表发布时间" timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY ("日期", "店铺", "站点", "货币", "广告组合ID", "广告类型",
                 "父ASIN", "广告活动ID", "广告组ID")
);

CREATE INDEX IF NOT EXISTS "idx_广告报告_父ASIN"
    ON "业务"."广告报告（父ASIN）" ("父ASIN");
CREATE INDEX IF NOT EXISTS "idx_广告报告_广告组合"
    ON "业务"."广告报告（父ASIN）" ("广告组合ID", "日期");
CREATE INDEX IF NOT EXISTS "idx_广告报告_店铺日期"
    ON "业务"."广告报告（父ASIN）" ("店铺", "日期");

GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE
    ON "业务"."广告报告（父ASIN）" TO rw_sync;
GRANT SELECT ON "业务"."广告报告（父ASIN）" TO ro_metabase, ro_ai;

COMMENT ON TABLE "业务"."广告报告（父ASIN）" IS
    '广告组合+父ASIN+广告活动+广告组维度的美国及其他站点广告业务报告；金额保留广告账号原币种';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."7天内其他SKU销售量(#)" IS
    '7天总销售量减7天内广告SKU销售量，负值按0处理';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."7天内其他SKU销售额" IS
    '7天总销售额减7天内广告SKU销售额，负值按0处理';

COMMIT;
