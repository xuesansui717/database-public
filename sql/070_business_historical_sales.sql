-- 070_business_historical_sales.sql
-- 在商品销售库存总览中增加已同步范围内的累计历史销量。

BEGIN;

ALTER TABLE "业务"."商品销售库存总览"
    ADD COLUMN IF NOT EXISTS "历史销量" bigint NOT NULL DEFAULT 0;

COMMENT ON COLUMN "业务"."商品销售库存总览"."历史销量" IS
    '按店铺+公司SKU+子ASIN汇总dws.msku_sales_daily当前已同步范围内全部units_sold；不是领星直接返回的全生命周期累计字段。';

COMMIT;
