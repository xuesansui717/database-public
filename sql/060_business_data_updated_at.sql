-- 060_business_data_updated_at.sql
-- 统一业务表的底层数据更新时间口径，替代有歧义的“库存快照时间”。

BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = '业务' AND table_name = '商品销售库存总览'
          AND column_name = '库存快照时间'
    ) AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = '业务' AND table_name = '商品销售库存总览'
          AND column_name = '数据更新时间'
    ) THEN
        ALTER TABLE "业务"."商品销售库存总览"
            RENAME COLUMN "库存快照时间" TO "数据更新时间";
    END IF;
END
$$;

ALTER TABLE "业务"."商品销售库存总览"
    ADD COLUMN IF NOT EXISTS "数据更新时间" timestamptz;

UPDATE "业务"."商品销售库存总览"
SET "数据更新时间" = (
    SELECT CASE
        WHEN sales_updated_at IS NULL THEN inventory_updated_at
        WHEN inventory_updated_at IS NULL THEN sales_updated_at
        WHEN sales_updated_at >= inventory_updated_at THEN sales_updated_at
        ELSE inventory_updated_at
    END
    FROM (
        SELECT
            (SELECT max(finished_at) FROM meta.sync_run
             WHERE job_code = 'lingxing_sales_daily' AND status = 'success') AS sales_updated_at,
            (SELECT max(finished_at) FROM meta.sync_run
             WHERE job_code = 'lingxing_inventory_daily' AND status = 'success') AS inventory_updated_at
    ) AS freshness
);

COMMENT ON COLUMN "业务"."商品销售库存总览"."数据更新时间" IS
    '销量与库存来源中最近一次成功同步完成的时间，取销量同步和库存同步两者较新值。';

COMMIT;
