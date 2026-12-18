-- 061_expand_business_fba_fields.sql
-- 将领星 FBA 当前库存的业务字段完整透传到中文商品销售库存总览。
-- 业务表粒度仍为：店铺 + 公司 SKU + 子 ASIN。

BEGIN;

ALTER TABLE "业务"."商品销售库存总览"
    ADD COLUMN IF NOT EXISTS "FBA仓库" text,
    ADD COLUMN IF NOT EXISTS "FBA MSKU" text,
    ADD COLUMN IF NOT EXISTS "FBA FNSKU" text,
    ADD COLUMN IF NOT EXISTS "FBA原始SKU" text,
    ADD COLUMN IF NOT EXISTS "FBA商品名称" text,
    ADD COLUMN IF NOT EXISTS "FBA商品图片" text,
    ADD COLUMN IF NOT EXISTS "FBA品牌" text,
    ADD COLUMN IF NOT EXISTS "FBA品类" text,
    ADD COLUMN IF NOT EXISTS "FBA配送渠道" text,
    ADD COLUMN IF NOT EXISTS "FBA总可用库存" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA中转" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA待发货" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA不可售" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA调查中" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA0-90天库龄" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA271-365天库龄" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA库存成本" numeric(20,6),
    ADD COLUMN IF NOT EXISTS "FBA单位成本" numeric(20,6),
    ADD COLUMN IF NOT EXISTS "FBA预计冗余" numeric(20,6),
    ADD COLUMN IF NOT EXISTS "FBA预计下月仓储费" numeric(20,6),
    ADD COLUMN IF NOT EXISTS "FBA最低库存水平" numeric(20,6),
    ADD COLUMN IF NOT EXISTS "FBA库存天数" numeric(20,8),
    ADD COLUMN IF NOT EXISTS "FBA短期库存天数" numeric(20,8),
    ADD COLUMN IF NOT EXISTS "FBA长期库存天数" numeric(20,8),
    ADD COLUMN IF NOT EXISTS "FBA售罄率" numeric(20,8),
    ADD COLUMN IF NOT EXISTS "FBA库存健康度" text,
    ADD COLUMN IF NOT EXISTS "FBA低库存费状态" text,
    ADD COLUMN IF NOT EXISTS "FBA建议动作" text,
    ADD COLUMN IF NOT EXISTS "FBA共享库存明细" text;

COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA总可用库存" IS
    '领星 total_fulfillable_quantity，按店铺+公司SKU+子ASIN汇总。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA库存成本" IS
    '领星 stock_cost_total，按业务粒度汇总。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA单位成本" IS
    '领星 cost，业务粒度内取最大非空值。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA库存天数" IS
    '领星 historical_days_of_supply，业务粒度内取最大非空值。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA短期库存天数" IS
    '领星 short_term_historical_days_of_supply，业务粒度内取最大非空值。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA长期库存天数" IS
    '领星 long_term_historical_days_of_supply，业务粒度内取最大非空值。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA售罄率" IS
    '领星 sell_through；按FBA可售库存加权，库存为零时取最大非空值。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA共享库存明细" IS
    '按FBA仓库、MSKU、FNSKU保留领星 shared_inventory 原始明细的JSON文本。';

COMMIT;
