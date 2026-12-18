-- 057_business_data_freshness.sql
-- 分离业务表发布时间与底层数据截止时间，并提供中文更新状态表。

BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = '业务' AND table_name = '商品销售库存总览'
          AND column_name = '数据更新时间'
    ) AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = '业务' AND table_name = '商品销售库存总览'
          AND column_name = '业务表发布时间'
    ) THEN
        ALTER TABLE "业务"."商品销售库存总览"
            RENAME COLUMN "数据更新时间" TO "业务表发布时间";
    END IF;
END
$$;

ALTER TABLE "业务"."商品销售库存总览"
    ADD COLUMN IF NOT EXISTS "库存快照时间" timestamptz;

UPDATE "业务"."商品销售库存总览"
SET "库存快照时间" = (
    SELECT max(finished_at) FROM meta.sync_run
    WHERE job_code = 'lingxing_inventory_daily' AND status = 'success'
)
WHERE "库存快照时间" IS NULL;

COMMENT ON COLUMN "业务"."商品销售库存总览"."业务表发布时间" IS
    '该中文业务表本次整体发布时间，不代表领星源数据在此时发生变化。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."库存快照时间" IS
    '本地仓与FBA库存完整扫描并生成SKU日汇总的最近成功完成时间。';

CREATE TABLE IF NOT EXISTS "业务"."数据更新状态" (
    "数据模块" text PRIMARY KEY,
    "任务代码" text,
    "最近运行状态" text NOT NULL,
    "最近运行开始时间" timestamptz,
    "最近运行完成时间" timestamptz,
    "最近成功时间" timestamptz,
    "读取行数" bigint NOT NULL DEFAULT 0,
    "新增或变化行数" bigint NOT NULL DEFAULT 0,
    "数据截至日期" date,
    "说明" text,
    "状态表更新时间" timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE "业务"."数据更新状态" IS
    '各业务数据依赖模块的最近运行、最近成功和数据截止时间。';

GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE
    ON "业务"."数据更新状态" TO rw_sync;
GRANT SELECT ON "业务"."数据更新状态" TO ro_metabase, ro_ai;

COMMIT;
