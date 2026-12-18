BEGIN;

CREATE SCHEMA IF NOT EXISTS ads_cn;

COMMENT ON SCHEMA ads_cn IS
    '面向运营、财务和管理人员的中文业务视图层；底层英文对象保持稳定，供同步程序和数据工程使用';

CREATE OR REPLACE VIEW ads_cn."商品Listing总览" AS
SELECT
    store_name AS "店铺名称",
    country_name AS "国家或站点",
    style_code AS "款号Model",
    colorway_code AS "SPU花色",
    color_code AS "颜色码",
    size_code AS "尺码码",
    size_name AS "尺码名",
    business_sku AS "公司SKU",
    sku_name AS "商品名称",
    seller_sku AS "亚马逊SKU_MSKU",
    parent_asin AS "Parent_ASIN",
    asin AS "ASIN",
    fnsku AS "FNSKU",
    amazon_url AS "Amazon商品链接",
    amazon_main_image AS "Amazon主图",
    CASE listing_status
        WHEN 'active' THEN '在售'
        WHEN 'inactive' THEN '停售'
        WHEN 'deleted' THEN '已删除'
        ELSE '未知'
    END AS "Listing状态",
    current_price AS "当前售价",
    currency_code AS "币种",
    source_updated_at AS "来源更新时间"
FROM ads.product_listing_overview;

COMMENT ON VIEW ads_cn."商品Listing总览" IS
    '运营查看 款号→SPU花色→SKU→MSKU/ASIN 完整链路的中文对照表(含颜色/尺码/Amazon链接/主图)';

CREATE OR REPLACE VIEW ads_cn."未配对Listing异常" AS
SELECT
    data_exception_id AS "异常编号",
    CASE severity
        WHEN 'error' THEN '错误'
        WHEN 'warn' THEN '警告'
        WHEN 'info' THEN '提示'
        ELSE severity
    END AS "严重程度",
    CASE status
        WHEN 'open' THEN '待处理'
        WHEN 'assigned' THEN '处理中'
        WHEN 'resolved' THEN '已解决'
        WHEN 'ignored' THEN '已忽略'
        ELSE status
    END AS "处理状态",
    details ->> 'sid' AS "领星店铺ID",
    details ->> 'seller_sku' AS "亚马逊SKU_MSKU",
    details ->> 'asin' AS "ASIN",
    details ->> 'local_sku' AS "领星本地SKU",
    message AS "异常说明",
    first_seen_at AS "首次发现时间",
    last_seen_at AS "最后发现时间",
    exception_code AS "异常代码",
    source_record_id AS "来源记录标识",
    details AS "异常详情"
FROM ads.catalog_mapping_exception;

CREATE OR REPLACE VIEW ads_cn."商品映射日报" AS
SELECT
    d.metric_date AS "统计日期",
    a.account_name AS "数据源账号",
    d.store_count AS "店铺数",
    d.style_count AS "SPU数",
    d.sku_count AS "产品SKU数",
    d.listing_count AS "Listing数",
    d.mapped_listing_count AS "已映射Listing数",
    d.unmapped_listing_count AS "未映射Listing数",
    CASE
        WHEN d.listing_count = 0 THEN 0::numeric
        ELSE round(
            d.mapped_listing_count::numeric / d.listing_count::numeric * 100,
            2
        )
    END AS "映射率_百分比",
    d.missing_style_sku_count AS "缺少SPU关系的SKU数",
    d.calculated_at AS "计算时间"
FROM dws.catalog_mapping_daily AS d
JOIN meta.source_account AS a
  ON a.source_account_id = d.source_account_id;

COMMENT ON VIEW ads.product_listing_overview IS
    '标准商品与 Amazon Listing 关系总览，供程序和英文分析字段使用';
COMMENT ON VIEW ads.catalog_mapping_exception IS
    '当前待处理的 Listing 与产品管理 SKU 映射异常';
COMMENT ON TABLE dws.catalog_mapping_daily IS
    '按日期和来源账号统计店铺、SPU、SKU、Listing 及映射覆盖情况';
COMMENT ON TABLE mdm.product_style IS
    '公司统一产品款式主数据，style_code 对应稳定款号或 SPU';
COMMENT ON TABLE mdm.product_sku IS
    '公司统一产品 SKU 主数据，business_sku 对应领星产品管理 SKU';
COMMENT ON TABLE mdm.channel_listing IS
    '渠道 Listing 主数据，保存店铺、MSKU、ASIN、FNSKU 与公司 SKU 的关系';

COMMENT ON VIEW ads_cn."商品Listing总览" IS
    '运营查看 款号→SPU花色→SKU→MSKU/ASIN 完整链路的中文对照表(含颜色/尺码)';
COMMENT ON VIEW ads_cn."未配对Listing异常" IS
    '需要运营确认或补充领星 local_sku 配对的 Listing 异常';
COMMENT ON VIEW ads_cn."商品映射日报" IS
    '每日商品、Listing 数量和 SKU 映射覆盖率汇总';

GRANT USAGE ON SCHEMA ads_cn TO ro_metabase, ro_ai, rw_sync;
GRANT SELECT ON ALL TABLES IN SCHEMA ads_cn TO ro_metabase, ro_ai, rw_sync;

ALTER DEFAULT PRIVILEGES IN SCHEMA ads_cn
    GRANT SELECT ON TABLES TO ro_metabase, ro_ai, rw_sync;

COMMIT;
