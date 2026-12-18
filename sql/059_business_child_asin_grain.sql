-- 059_business_child_asin_grain.sql
-- 中文业务表调整为：店铺 + 公司SKU + 子ASIN；国内库存按公司SKU共享重复展示。

BEGIN;

ALTER TABLE "业务"."商品销售库存总览"
    ADD COLUMN IF NOT EXISTS "国内库存口径" text;

UPDATE "业务"."商品销售库存总览"
SET "子ASIN" = COALESCE("子ASIN", ''),
    "国内库存口径" = COALESCE(NULLIF("国内库存口径", ''), '公司SKU共享');

ALTER TABLE "业务"."商品销售库存总览"
    ALTER COLUMN "子ASIN" SET DEFAULT '',
    ALTER COLUMN "子ASIN" SET NOT NULL,
    ALTER COLUMN "国内库存口径" SET DEFAULT '公司SKU共享',
    ALTER COLUMN "国内库存口径" SET NOT NULL;

ALTER TABLE "业务"."商品销售库存总览"
    DROP CONSTRAINT IF EXISTS "商品销售库存总览_pkey";

ALTER TABLE "业务"."商品销售库存总览"
    ADD PRIMARY KEY ("店铺", "SKU", "子ASIN");

CREATE INDEX IF NOT EXISTS "idx_商品销售库存总览_子ASIN"
    ON "业务"."商品销售库存总览" ("子ASIN");

COMMENT ON TABLE "业务"."商品销售库存总览" IS
    '中文物理业务表；一行=店铺+公司SKU+子ASIN。销量与FBA库存按子ASIN，国内库存按公司SKU共享并在子ASIN行重复展示。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."子ASIN" IS
    '一行对应的Amazon子ASIN；空值表示来源未提供子ASIN。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."国内库存口径" IS
    '公司SKU共享库存；数值会在同一SKU的多个子ASIN行重复展示，不得按子ASIN求和。';

COMMIT;
