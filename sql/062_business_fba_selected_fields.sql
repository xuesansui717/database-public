-- 062_business_fba_selected_fields.sql
-- 业务表只保留截图中勾选的 FBA 模块字段，并按领星字段/页面名称对应。
-- 非 FBA 模块字段不调整。

BEGIN;

ALTER TABLE "业务"."商品销售库存总览"
    ADD COLUMN IF NOT EXISTS "FBA ASIN" text,
    ADD COLUMN IF NOT EXISTS "FBA品名/SKU" text,
    ADD COLUMN IF NOT EXISTS "FBA负责人" text,
    ADD COLUMN IF NOT EXISTS "FBA图片" text,
    ADD COLUMN IF NOT EXISTS "FBA总库存" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA可用库存" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBM可售" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA待调仓" bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS "FBA预警状态" text;

-- 061 中为“全量透传”而增加、但未在截图中勾选的 FBA 字段不再作为业务表字段。
ALTER TABLE "业务"."商品销售库存总览"
    DROP COLUMN IF EXISTS "FBA原始SKU",
    DROP COLUMN IF EXISTS "FBA商品名称",
    DROP COLUMN IF EXISTS "FBA商品图片",
    DROP COLUMN IF EXISTS "FBA品牌",
    DROP COLUMN IF EXISTS "FBA品类",
    DROP COLUMN IF EXISTS "FBA配送渠道",
    DROP COLUMN IF EXISTS "FBA总可用库存",
    DROP COLUMN IF EXISTS "FBA中转",
    DROP COLUMN IF EXISTS "FBA0-90天库龄",
    DROP COLUMN IF EXISTS "FBA271-365天库龄",
    DROP COLUMN IF EXISTS "FBA库存成本",
    DROP COLUMN IF EXISTS "FBA单位成本",
    DROP COLUMN IF EXISTS "FBA预计冗余",
    DROP COLUMN IF EXISTS "FBA预计下月仓储费",
    DROP COLUMN IF EXISTS "FBA最低库存水平",
    DROP COLUMN IF EXISTS "FBA库存天数",
    DROP COLUMN IF EXISTS "FBA短期库存天数",
    DROP COLUMN IF EXISTS "FBA长期库存天数",
    DROP COLUMN IF EXISTS "FBA售罄率",
    DROP COLUMN IF EXISTS "FBA库存健康度",
    DROP COLUMN IF EXISTS "FBA低库存费状态",
    DROP COLUMN IF EXISTS "FBA建议动作",
    DROP COLUMN IF EXISTS "FBA共享库存明细";

COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA ASIN" IS
    '领星 FBA 库存接口 asin。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA品名/SKU" IS
    '领星 FBA product_name 与 sku，单元格内按品名换行 SKU。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA负责人" IS
    '按店铺+子ASIN+公司SKU关联的当前运营负责人。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA总库存" IS
    '领星 total_fulfillable_quantity，即可售+待调仓+调仓中。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA可用库存" IS
    '按当前业务默认口径计算：领星 total_fulfillable_quantity+待发货。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBM可售" IS
    'Listing 的 fbm_available_qty，按店铺+公司SKU+子ASIN汇总。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA待调仓" IS
    '领星 reserved_fc_transfers。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA预警状态" IS
    '领星 fba_inventory_level_health_status。';

COMMIT;
