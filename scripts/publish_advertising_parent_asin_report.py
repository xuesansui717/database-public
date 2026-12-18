#!/usr/bin/env python3
"""发布广告组合+父ASIN+广告活动+广告组维度的广告业务报告。

覆盖 SP/SD 商品级归因（挂父ASIN）与 SB 活动级汇总（父ASIN留空，
不做分摊），保证报告花费/销售总量与广告总账一致。
"""
from __future__ import annotations

from typing import Any


BUSINESS_TABLE = '"业务"."广告报告（父ASIN）"'
TEMP_TABLE = "tmp_广告报告_父ASIN"

COLUMNS = (
    "日期", "父ASIN", "店铺", "站点", "广告组合ID", "广告类型", "货币",
    "广告活动ID", "广告活动名称", "国家/地区", "广告组ID", "广告组名称",
    "零售商", "投放", "匹配类型", "展示量", "搜索结果首页首位展示量份额",
    "点击量", "点击率(CTR)", "每次点击成本(CPC)", "花费",
    "广告投入产出比 (ACOS) 总计", "总广告投资回报率 (ROAS)", "7天总销售额",
    "7天总订单数(#)", "7天总销售量(#)", "7天的转化率",
    "7天内广告SKU销售量(#)", "7天内其他SKU销售量(#)", "7天内广告SKU销售额",
    "7天内其他SKU销售额", "数据更新时间", "业务表发布时间",
)
QUOTED_COLUMNS = ", ".join(f'"{column}"' for column in COLUMNS)

POPULATE_SQL = f"""
WITH anchor AS (
    SELECT max(report_date) AS max_date
    FROM dwd.fact_ad_product_daily
), freshness AS (
    SELECT max(finished_at) AS data_updated_at
    FROM meta.sync_run
    WHERE job_code = 'lingxing_advertising_daily'
      AND status = 'success'
), base AS (
    SELECT
        f.report_date,
        cl.parent_asin,
        COALESCE(ms.store_name, '') AS store_name,
        CASE COALESCE(ls.marketplace_id, '')
            WHEN 'ATVPDKIKX0DER' THEN 'US'
            WHEN 'A2EUQ1WTGCTBG2' THEN 'CA'
            WHEN 'A1AM78C64UM0Y8' THEN 'MX'
            WHEN 'A2Q3Y263D00KWC' THEN 'BR'
            ELSE COALESCE(ls.marketplace_id, '')
        END AS site_code,
        COALESCE(c.portfolio_id, '') AS portfolio_id,
        COALESCE(f.ad_type, '') AS ad_type,
        COALESCE(f.currency_code, acct.currency_code, '') AS currency_code,
        COALESCE(f.campaign_id, '') AS campaign_id,
        c.campaign_name,
        COALESCE(ms.country_name, acct.country_code) AS country_code,
        COALESCE(f.ad_group_id, '') AS ad_group_id,
        ag.ad_group_name,
        NULL::text AS retailer,
        c.targeting_type,
        NULL::text AS match_type,
        f.impressions,
        f.clicks,
        f.cost,
        f.sales_7d,
        f.orders_7d,
        f.units_7d,
        f.same_sales_7d,
        f.same_units_7d
    FROM dwd.fact_ad_product_daily AS f
    LEFT JOIN mdm.store AS ms ON ms.store_id = f.store_id
    LEFT JOIN mdm.channel_listing AS cl
      ON cl.channel_listing_id = f.channel_listing_id
    LEFT JOIN stg.lingxing_store AS ls
      ON ls.source_account_id = f.source_account_id
     AND ls.sid = f.sid
    LEFT JOIN stg.lingxing_ad_campaign_current AS c
      ON c.source_account_id = f.source_account_id
     AND c.sid = f.sid
     AND c.ad_type = f.ad_type
     AND c.campaign_id = f.campaign_id
    LEFT JOIN stg.lingxing_ad_group_current AS ag
      ON ag.source_account_id = f.source_account_id
     AND ag.sid = f.sid
     AND ag.campaign_id = f.campaign_id
     AND ag.ad_group_id = f.ad_group_id
    LEFT JOIN LATERAL (
        SELECT a.country_code, a.currency_code
        FROM stg.lingxing_ad_account_current AS a
        WHERE a.source_account_id = f.source_account_id
          AND a.sid = f.sid
          AND a.account_type = 'seller'
        ORDER BY (a.status = 1) DESC, a.profile_id
        LIMIT 1
    ) AS acct ON true
    CROSS JOIN anchor AS a
    WHERE a.max_date IS NOT NULL
      AND f.report_date BETWEEN a.max_date - 89 AND a.max_date
      AND f.ad_type IN ('SP', 'SD')
      AND cl.parent_asin IS NOT NULL
      AND cl.parent_asin <> ''
), base_sb AS (
    -- SB 领星仅提供活动级报表（无SKU级归因），以活动汇总行并入：
    -- 父ASIN/广告组留空，保证报告花费与销售总量能对上总账，不做分摊。
    -- 领星SB的 sales/orders 即其提供的归因口径，映射到7天归因列。
    SELECT
        c.report_date,
        ''::text AS parent_asin,
        COALESCE(ms.store_name, '') AS store_name,
        CASE COALESCE(ls.marketplace_id, '')
            WHEN 'ATVPDKIKX0DER' THEN 'US'
            WHEN 'A2EUQ1WTGCTBG2' THEN 'CA'
            WHEN 'A1AM78C64UM0Y8' THEN 'MX'
            WHEN 'A2Q3Y263D00KWC' THEN 'BR'
            ELSE COALESCE(ls.marketplace_id, '')
        END AS site_code,
        COALESCE(cc.portfolio_id, '') AS portfolio_id,
        c.ad_type,
        COALESCE(acct.currency_code, '') AS currency_code,
        COALESCE(c.campaign_id, '') AS campaign_id,
        COALESCE(cc.campaign_name, '') AS campaign_name,
        COALESCE(ms.country_name, acct.country_code) AS country_code,
        ''::text AS ad_group_id,
        ''::text AS ad_group_name,
        NULL::text AS retailer,
        cc.targeting_type,
        NULL::text AS match_type,
        c.impressions,
        c.clicks,
        c.cost,
        c.sales AS sales_7d,
        c.orders AS orders_7d,
        COALESCE(c.units, 0) AS units_7d,
        0::numeric AS same_units_7d,
        0::numeric AS same_sales_7d
    FROM dwd.fact_ad_campaign_daily AS c
    LEFT JOIN mdm.store AS ms ON ms.store_id = c.store_id
    LEFT JOIN stg.lingxing_store AS ls
      ON ls.source_account_id = c.source_account_id
     AND ls.sid = c.sid
    LEFT JOIN stg.lingxing_ad_campaign_current AS cc
      ON cc.source_account_id = c.source_account_id
     AND cc.sid = c.sid
     AND cc.ad_type = c.ad_type
     AND cc.campaign_id = c.campaign_id
    LEFT JOIN LATERAL (
        SELECT a.country_code, a.currency_code
        FROM stg.lingxing_ad_account_current AS a
        WHERE a.source_account_id = c.source_account_id
          AND a.sid = c.sid
          AND a.account_type = 'seller'
        ORDER BY (a.status = 1) DESC, a.profile_id
        LIMIT 1
    ) AS acct ON true
    CROSS JOIN anchor AS a
    WHERE a.max_date IS NOT NULL
      AND c.report_date BETWEEN a.max_date - 89 AND a.max_date
      AND c.ad_type = 'SB'
), aggregated AS (
    SELECT
        report_date, parent_asin, store_name, site_code, portfolio_id, ad_type,
        currency_code, campaign_id, campaign_name, country_code, ad_group_id,
        ad_group_name, retailer, targeting_type, match_type,
        SUM(COALESCE(impressions, 0))::bigint AS impressions,
        SUM(COALESCE(clicks, 0))::bigint AS clicks,
        SUM(COALESCE(cost, 0))::numeric(20,6) AS cost,
        SUM(COALESCE(sales_7d, 0))::numeric(20,6) AS sales_7d,
        SUM(COALESCE(orders_7d, 0))::numeric(20,6) AS orders_7d,
        SUM(COALESCE(units_7d, 0))::numeric(20,6) AS units_7d,
        SUM(COALESCE(same_units_7d, 0))::numeric(20,6) AS same_units_7d,
        SUM(COALESCE(same_sales_7d, 0))::numeric(20,6) AS same_sales_7d
    FROM (
        SELECT * FROM base
        UNION ALL
        SELECT * FROM base_sb
    ) AS u
    GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15
)
INSERT INTO {TEMP_TABLE} ({QUOTED_COLUMNS})
SELECT
    report_date,
    parent_asin,
    store_name,
    site_code,
    portfolio_id,
    ad_type,
    currency_code,
    campaign_id,
    campaign_name,
    country_code,
    ad_group_id,
    ad_group_name,
    retailer,
    targeting_type,
    match_type,
    impressions,
    NULL::numeric,
    clicks,
    CASE WHEN impressions > 0 THEN clicks::numeric / impressions END,
    CASE WHEN clicks > 0 THEN cost / clicks END,
    cost,
    CASE WHEN sales_7d > 0 THEN cost / sales_7d END,
    CASE WHEN cost > 0 THEN sales_7d / cost END,
    sales_7d,
    orders_7d,
    units_7d,
    CASE WHEN clicks > 0 THEN orders_7d / clicks END,
    same_units_7d,
    GREATEST(units_7d - same_units_7d, 0),
    same_sales_7d,
    GREATEST(sales_7d - same_sales_7d, 0),
    f.data_updated_at,
    now()
FROM aggregated
CROSS JOIN freshness AS f
"""


def publish_advertising_parent_asin_report(connection: Any) -> dict[str, Any]:
    connection.execute(
        f"CREATE TEMP TABLE {TEMP_TABLE} "
        f"(LIKE {BUSINESS_TABLE} INCLUDING DEFAULTS) ON COMMIT DROP"
    )
    connection.execute(POPULATE_SQL)
    row_count, max_date, data_updated_at = connection.execute(
        f'SELECT count(*), max("日期"), max("数据更新时间") FROM {TEMP_TABLE}'
    ).fetchone()
    if row_count <= 0:
        raise RuntimeError("广告报告（父ASIN）发布结果为空，保留上一成功版本")

    connection.execute(f"TRUNCATE TABLE {BUSINESS_TABLE}")
    connection.execute(
        f"INSERT INTO {BUSINESS_TABLE} ({QUOTED_COLUMNS}) "
        f"SELECT {QUOTED_COLUMNS} FROM {TEMP_TABLE}"
    )
    published_count = connection.execute(
        f"SELECT count(*) FROM {BUSINESS_TABLE}"
    ).fetchone()[0]
    if published_count != row_count:
        raise RuntimeError(
            f"广告报告（父ASIN）发布行数不一致: staged={row_count}, "
            f"published={published_count}"
        )
    return {
        "rows": int(row_count),
        "max_date": max_date,
        "data_updated_at": data_updated_at,
    }
