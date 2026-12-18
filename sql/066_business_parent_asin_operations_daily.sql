-- 美国站点父 ASIN 业务运营日报。
-- 来源为亚马逊 GET_SALES_AND_TRAFFIC_REPORT，按店铺+站点+父 ASIN+日期落库。
BEGIN;

CREATE TABLE IF NOT EXISTS stg.lingxing_sales_traffic_parent (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    report_date date NOT NULL,
    sid bigint NOT NULL,
    seller_id text NOT NULL,
    marketplace_id text NOT NULL,
    site_code text NOT NULL,
    parent_asin text NOT NULL,
    title text,
    sessions_mobile_app bigint NOT NULL DEFAULT 0,
    sessions_mobile_app_b2b bigint NOT NULL DEFAULT 0,
    sessions_browser bigint NOT NULL DEFAULT 0,
    sessions_browser_b2b bigint NOT NULL DEFAULT 0,
    sessions_total bigint NOT NULL DEFAULT 0,
    sessions_total_b2b bigint NOT NULL DEFAULT 0,
    session_percentage_mobile_app numeric(12,8) NOT NULL DEFAULT 0,
    session_percentage_mobile_app_b2b numeric(12,8) NOT NULL DEFAULT 0,
    session_percentage_browser numeric(12,8) NOT NULL DEFAULT 0,
    session_percentage_browser_b2b numeric(12,8) NOT NULL DEFAULT 0,
    session_percentage_total numeric(12,8) NOT NULL DEFAULT 0,
    session_percentage_total_b2b numeric(12,8) NOT NULL DEFAULT 0,
    page_views_mobile_app bigint NOT NULL DEFAULT 0,
    page_views_mobile_app_b2b bigint NOT NULL DEFAULT 0,
    page_views_browser bigint NOT NULL DEFAULT 0,
    page_views_browser_b2b bigint NOT NULL DEFAULT 0,
    page_views_total bigint NOT NULL DEFAULT 0,
    page_views_total_b2b bigint NOT NULL DEFAULT 0,
    page_views_percentage_mobile_app numeric(12,8) NOT NULL DEFAULT 0,
    page_views_percentage_mobile_app_b2b numeric(12,8) NOT NULL DEFAULT 0,
    page_views_percentage_browser numeric(12,8) NOT NULL DEFAULT 0,
    page_views_percentage_browser_b2b numeric(12,8) NOT NULL DEFAULT 0,
    page_views_percentage_total numeric(12,8) NOT NULL DEFAULT 0,
    page_views_percentage_total_b2b numeric(12,8) NOT NULL DEFAULT 0,
    buy_box_percentage numeric(12,8) NOT NULL DEFAULT 0,
    buy_box_percentage_b2b numeric(12,8) NOT NULL DEFAULT 0,
    units_ordered bigint NOT NULL DEFAULT 0,
    units_ordered_b2b bigint NOT NULL DEFAULT 0,
    unit_session_percentage numeric(12,8) NOT NULL DEFAULT 0,
    unit_session_percentage_b2b numeric(12,8) NOT NULL DEFAULT 0,
    ordered_product_sales numeric(18,2) NOT NULL DEFAULT 0,
    ordered_product_sales_b2b numeric(18,2) NOT NULL DEFAULT 0,
    total_order_items bigint NOT NULL DEFAULT 0,
    total_order_items_b2b bigint NOT NULL DEFAULT 0,
    raw_id bigint REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (report_date, sid, parent_asin)
);

CREATE INDEX IF NOT EXISTS idx_sales_traffic_parent_date
    ON stg.lingxing_sales_traffic_parent (report_date, parent_asin);
CREATE INDEX IF NOT EXISTS idx_sales_traffic_parent_store
    ON stg.lingxing_sales_traffic_parent (sid, report_date);

GRANT SELECT, INSERT, UPDATE, DELETE ON stg.lingxing_sales_traffic_parent TO rw_sync;
GRANT SELECT ON stg.lingxing_sales_traffic_parent TO ro_metabase, ro_ai;

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, settings
)
VALUES (
    'lingxing',
    'lingxing_sales_traffic_parent',
    '亚马逊销售与流量报告（美国站父ASIN）',
    '/basicOpen/report/create/reportExportTask',
    'stg.lingxing_sales_traffic_parent',
    'daily 08:30/15:30 Asia/Shanghai',
    '{"report_type":"GET_SALES_AND_TRAFFIC_REPORT","asinGranularity":"PARENT","dateGranularity":"DAY","site":"US"}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    updated_at = now();

-- 原日报的粒度和字段已经废弃，使用同名业务表承载新的美国父 ASIN 版本。
DROP TABLE IF EXISTS "业务"."商品运营日报";

CREATE TABLE "业务"."商品运营日报" (
    "日期" date NOT NULL,
    "店铺" text NOT NULL,
    "站点" text NOT NULL,
    "父ASIN" text NOT NULL,
    "标题" text,
    "会话次数 – 移动应用" bigint NOT NULL DEFAULT 0,
    "会话次数 – 移动应用 – B2B" bigint NOT NULL DEFAULT 0,
    "会话次数 – 浏览器" bigint NOT NULL DEFAULT 0,
    "会话次数 – 浏览器 – B2B" bigint NOT NULL DEFAULT 0,
    "会话次数 – 总计" bigint NOT NULL DEFAULT 0,
    "会话次数 – 总计 – B2B" bigint NOT NULL DEFAULT 0,
    "会话百分比 – 移动应用 – B2B" numeric(12,8) NOT NULL DEFAULT 0,
    "会话百分比 – 移动应用" numeric(12,8) NOT NULL DEFAULT 0,
    "会话百分比 – 浏览器" numeric(12,8) NOT NULL DEFAULT 0,
    "会话百分比 – 浏览器 – B2B" numeric(12,8) NOT NULL DEFAULT 0,
    "会话百分比 – 总计" numeric(12,8) NOT NULL DEFAULT 0,
    "会话百分比 – 总计 – B2B" numeric(12,8) NOT NULL DEFAULT 0,
    "页面浏览量 – 移动应用" bigint NOT NULL DEFAULT 0,
    "页面浏览量 – 移动应用 – B2B" bigint NOT NULL DEFAULT 0,
    "页面浏览量 – 浏览器" bigint NOT NULL DEFAULT 0,
    "页面浏览量 – 浏览器 – B2B" bigint NOT NULL DEFAULT 0,
    "页面浏览量 – 总计" bigint NOT NULL DEFAULT 0,
    "页面浏览量 – 总计 – B2B" bigint NOT NULL DEFAULT 0,
    "页面浏览量百分比 – 移动应用" numeric(12,8) NOT NULL DEFAULT 0,
    "页面浏览量百分比 – 移动应用 – B2B" numeric(12,8) NOT NULL DEFAULT 0,
    "页面浏览量百分比 – 浏览器" numeric(12,8) NOT NULL DEFAULT 0,
    "页面浏览量百分比 – 浏览器 – B2B" numeric(12,8) NOT NULL DEFAULT 0,
    "页面浏览量百分比 – 总计" numeric(12,8) NOT NULL DEFAULT 0,
    "页面浏览量百分比 – 总计 – B2B" numeric(12,8) NOT NULL DEFAULT 0,
    "推荐报价（购买按钮）百分比" numeric(12,8) NOT NULL DEFAULT 0,
    "推荐报价（购买按钮）百分比 – B2B" numeric(12,8) NOT NULL DEFAULT 0,
    "已订购商品数量" bigint NOT NULL DEFAULT 0,
    "已订购商品数量 - B2B" bigint NOT NULL DEFAULT 0,
    "商品会话百分比" numeric(12,8) NOT NULL DEFAULT 0,
    "商品会话百分比 - B2B" numeric(12,8) NOT NULL DEFAULT 0,
    "已订购商品销售额" numeric(18,2) NOT NULL DEFAULT 0,
    "已订购商品销售额 - B2B" numeric(18,2) NOT NULL DEFAULT 0,
    "订单商品总数" bigint NOT NULL DEFAULT 0,
    "订单商品总数 - B2B" bigint NOT NULL DEFAULT 0,
    "数据更新时间" timestamptz,
    "业务表发布时间" timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY ("日期", "店铺", "站点", "父ASIN")
);

CREATE INDEX IF NOT EXISTS "idx_商品运营日报_父ASIN"
    ON "业务"."商品运营日报" ("父ASIN");
CREATE INDEX IF NOT EXISTS "idx_商品运营日报_店铺日期"
    ON "业务"."商品运营日报" ("店铺", "日期");

GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE
    ON "业务"."商品运营日报" TO rw_sync;
GRANT SELECT ON "业务"."商品运营日报" TO ro_metabase, ro_ai;

COMMENT ON TABLE "业务"."商品运营日报" IS
    '美国站点亚马逊销售与流量业务报告，粒度为日期+店铺+站点+父ASIN；百分比字段按0到1保存，销售额为USD';
COMMENT ON COLUMN "业务"."商品运营日报"."数据更新时间" IS
    '最近一次成功完成美国站点销售与流量报告同步的时间';

COMMIT;
