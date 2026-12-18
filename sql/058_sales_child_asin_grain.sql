-- 058_sales_child_asin_grain.sql
-- 销量最低粒度调整为：日期 + 店铺 + 子ASIN + MSKU + 币种。

BEGIN;

UPDATE stg.lingxing_sales_daily
SET asin = COALESCE(asin, '');

ALTER TABLE stg.lingxing_sales_daily
    ALTER COLUMN asin SET DEFAULT '',
    ALTER COLUMN asin SET NOT NULL;

ALTER TABLE stg.lingxing_sales_daily
    DROP CONSTRAINT lingxing_sales_daily_pkey;

ALTER TABLE stg.lingxing_sales_daily
    ADD PRIMARY KEY (
        source_account_id, sid, sales_date, seller_sku, asin, currency_code
    );

UPDATE dws.msku_sales_daily
SET asin = COALESCE(asin, '');

ALTER TABLE dws.msku_sales_daily
    ALTER COLUMN asin SET DEFAULT '',
    ALTER COLUMN asin SET NOT NULL;

ALTER TABLE dws.msku_sales_daily
    DROP CONSTRAINT msku_sales_daily_pkey;

ALTER TABLE dws.msku_sales_daily
    ADD PRIMARY KEY (sales_date, store_id, msku, asin, currency_code);

ALTER TABLE "业务"."商品销售库存总览"
    ADD COLUMN IF NOT EXISTS "子ASIN" text,
    ADD COLUMN IF NOT EXISTS "父ASIN" text;

CREATE INDEX IF NOT EXISTS "idx_商品销售库存总览_子ASIN"
    ON "业务"."商品销售库存总览" ("子ASIN");
CREATE INDEX IF NOT EXISTS "idx_商品销售库存总览_父ASIN"
    ON "业务"."商品销售库存总览" ("父ASIN");

COMMENT ON COLUMN stg.lingxing_sales_daily.asin IS
    'Amazon子ASIN；空值规范化为空字符串并参与销量唯一键。';
COMMENT ON COLUMN dws.msku_sales_daily.asin IS
    'Amazon子ASIN；参与日期+店铺+子ASIN+MSKU+币种的销量唯一键。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."子ASIN" IS
    '该业务行对应的Amazon子ASIN；同一店铺+公司SKU+子ASIN为唯一业务行。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."父ASIN" IS
    '该子ASIN关联的去重父ASIN集合，多个值以、拼接。';

UPDATE meta.source_resource
SET source_key_fields = ARRAY['sid', 'r_date', 'seller_sku', 'asin', 'currency_code'],
    settings = COALESCE(settings, '{}'::jsonb)
        || '{"grain": "sales_date+store+child_asin+msku+currency"}'::jsonb,
    updated_at = now()
WHERE resource_code = 'sales_daily';

UPDATE meta.sync_job
SET settings = COALESCE(settings, '{}'::jsonb)
        || '{"grain": "sales_date+store+child_asin+msku+currency"}'::jsonb,
    updated_at = now()
WHERE job_code = 'lingxing_sales_daily';

COMMIT;
