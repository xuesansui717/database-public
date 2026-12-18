-- 业务."商品运营日报"：店铺+MSKU+子ASIN+日期 粒度的运营日报自动化。
-- 数据来源：dws.msku_sales_daily（销量/销售额/订单量）、
-- dws.msku_advertising_daily（广告曝光/点击/花费/归因，跨ad_type汇总）、
-- dws.listing_daily_snapshot（售价/小类排名/Review数量与星级）、
-- dwd.fact_product_review（当日新增好评/差评）。
-- 保留最近90天滚动窗口。
-- 口径说明：
--   自然单 = 订单量 - 广告单（14天归因口径）；广告归因有滞后，可能为负或与
--   亚马逊后台当日口径有偏差，展示时需同时说明口径。
--   点击率=点击/曝光，CPC=花费/点击，ACOS=花费/广告销售额，
--   单件广告费=花费/广告销量，广告费占比=花费/销售额，广告单占比=广告单/订单量。
BEGIN;

CREATE TABLE IF NOT EXISTS "业务"."商品运营日报" (
    "日期" date NOT NULL,
    "店铺" text NOT NULL,
    "SKU" text NOT NULL,
    "MSKU" text,
    "子ASIN" text,
    "款号" text,
    "花色" text,
    "运营（创建人）" text,
    "图片" text,
    "币种" text,
    "售价" numeric(12,2),
    "销量" bigint NOT NULL DEFAULT 0,
    "销售额" numeric(14,2),
    "订单量" bigint NOT NULL DEFAULT 0,
    "自然单" bigint,
    "广告单" bigint NOT NULL DEFAULT 0,
    "广告销量" bigint NOT NULL DEFAULT 0,
    "广告销售额" numeric(14,2),
    "广告花费" numeric(14,2) NOT NULL DEFAULT 0,
    "曝光量" bigint NOT NULL DEFAULT 0,
    "点击量" bigint NOT NULL DEFAULT 0,
    "点击率" numeric(8,6),
    "CPC" numeric(12,4),
    "ACOS" numeric(8,6),
    "单件广告费" numeric(12,4),
    "广告费占比" numeric(8,6),
    "广告单占比" numeric(8,6),
    "小类排名" bigint,
    "Review数量" bigint,
    "Review星级" numeric(4,2),
    "新增好评" bigint NOT NULL DEFAULT 0,
    "新增差评" bigint NOT NULL DEFAULT 0,
    "数据更新时间" timestamptz,
    "业务表发布时间" timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY ("日期", "店铺", "SKU", "子ASIN")
);

CREATE INDEX IF NOT EXISTS "idx_商品运营日报_款号"
    ON "业务"."商品运营日报" ("款号");
CREATE INDEX IF NOT EXISTS "idx_商品运营日报_子ASIN"
    ON "业务"."商品运营日报" ("子ASIN");
CREATE INDEX IF NOT EXISTS "idx_商品运营日报_日期"
    ON "业务"."商品运营日报" ("日期");

GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE
    ON "业务"."商品运营日报" TO rw_sync;
GRANT SELECT ON "业务"."商品运营日报" TO ro_metabase, ro_ai;

COMMENT ON TABLE "业务"."商品运营日报" IS
    '运营日报自动化（店铺+MSKU+子ASIN+日期，最近90天滚动）；广告为14天归因口径，自然单=订单量-广告单，可能因归因滞后为负；会话/流量/Coupon数据源未接入，暂不包含';
COMMENT ON COLUMN "业务"."商品运营日报"."点击率" IS '点击量/曝光量，0曝光时为空';
COMMENT ON COLUMN "业务"."商品运营日报"."ACOS" IS '广告花费/广告销售额(14天归因)，0销售额时为空';
COMMENT ON COLUMN "业务"."商品运营日报"."自然单" IS '订单量-广告单(14天归因)，可能为负，展示时需说明口径';

COMMIT;
