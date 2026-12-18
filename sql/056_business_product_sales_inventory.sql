-- 056_business_product_sales_inventory.sql
-- 第一张中文物理业务表：店铺 + 公司SKU + 子ASIN 粒度的销量与库存总览。

BEGIN;

CREATE SCHEMA IF NOT EXISTS "业务";

CREATE TABLE IF NOT EXISTS "业务"."商品销售库存总览" (
    "店铺" text NOT NULL,
    "SKU" text NOT NULL,
    "子ASIN" text,
    "父ASIN" text,
    "国内库存口径" text NOT NULL DEFAULT '公司SKU共享',
    "款号" text,
    "花色" text,
    "运营（创建人）" text,
    "图片" text,
    "销量统计日期" date,
    "今天销量" bigint NOT NULL DEFAULT 0,
    "近3天销量" bigint NOT NULL DEFAULT 0,
    "近7天销量" bigint NOT NULL DEFAULT 0,
    "近14天销量" bigint NOT NULL DEFAULT 0,
    "近30天销量" bigint NOT NULL DEFAULT 0,
    "未质检" bigint NOT NULL DEFAULT 0,
    "次品量" bigint NOT NULL DEFAULT 0,
    "国内库存" bigint NOT NULL DEFAULT 0,
    "可用锁定量" bigint NOT NULL DEFAULT 0,
    "在途库存" bigint NOT NULL DEFAULT 0,
    "国内0-15天库龄" bigint NOT NULL DEFAULT 0,
    "国内16-30天库龄" bigint NOT NULL DEFAULT 0,
    "国内31-90天库龄" bigint NOT NULL DEFAULT 0,
    "国内91天以上库龄" bigint NOT NULL DEFAULT 0,
    "FBA可售" bigint NOT NULL DEFAULT 0,
    "FBA调仓中" bigint NOT NULL DEFAULT 0,
    "FBA计划入库" bigint NOT NULL DEFAULT 0,
    "FBA预留" bigint NOT NULL DEFAULT 0,
    "FBA标发在途" bigint NOT NULL DEFAULT 0,
    "FBA实际在途" bigint NOT NULL DEFAULT 0,
    "FBA入库中" bigint NOT NULL DEFAULT 0,
    "FBA0-30天库龄" bigint NOT NULL DEFAULT 0,
    "FBA31-60天库龄" bigint NOT NULL DEFAULT 0,
    "FBA61-90天库龄" bigint NOT NULL DEFAULT 0,
    "FBA91-180天库龄" bigint NOT NULL DEFAULT 0,
    "FBA181-270天库龄" bigint NOT NULL DEFAULT 0,
    "FBA271-330天库龄" bigint NOT NULL DEFAULT 0,
    "FBA331-365天库龄" bigint NOT NULL DEFAULT 0,
    "FBA365天以上库龄" bigint NOT NULL DEFAULT 0,
    "库存快照时间" timestamptz,
    "业务表发布时间" timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY ("店铺", "SKU", "子ASIN")
);

CREATE INDEX IF NOT EXISTS "idx_商品销售库存总览_款号"
    ON "业务"."商品销售库存总览" ("款号");
CREATE INDEX IF NOT EXISTS "idx_商品销售库存总览_花色"
    ON "业务"."商品销售库存总览" ("花色");
CREATE INDEX IF NOT EXISTS "idx_商品销售库存总览_运营"
    ON "业务"."商品销售库存总览" ("运营（创建人）");

COMMENT ON TABLE "业务"."商品销售库存总览" IS
    '中文物理业务表；一行=店铺+公司SKU+子ASIN。销量与FBA库存按子ASIN，国内库存按公司SKU共享并在子ASIN行重复展示。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."今天销量" IS
    '最新已同步销售日期当天销量，不代表尚未完整同步的自然日实时销量；日期见销量统计日期。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."在途库存" IS
    '国内待到货量quantity_receive与调拨在途product_onway之和。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA标发在途" IS
    '领星afn_inbound_shipped_quantity，Amazon标准已发货在途。';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA实际在途" IS
    '领星afn_erp_real_shipped_quantity，ERP口径实际发货在途。';

GRANT USAGE ON SCHEMA "业务" TO rw_sync, ro_metabase, ro_ai;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE
    ON "业务"."商品销售库存总览" TO rw_sync;
GRANT SELECT ON "业务"."商品销售库存总览" TO ro_metabase, ro_ai;

COMMIT;
