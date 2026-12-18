#!/usr/bin/env python3
"""发布美国站点父 ASIN 维度的销售与流量业务日报。"""
from __future__ import annotations

from typing import Any


BUSINESS_TABLE = '"业务"."业务报告（父ASIN）"'
TEMP_TABLE = "tmp_业务报告_父ASIN"

COLUMNS = (
    "日期", "店铺", "站点", "父ASIN", "标题",
    "会话次数 – 移动应用", "会话次数 – 移动应用 – B2B", "会话次数 – 浏览器",
    "会话次数 – 浏览器 – B2B", "会话次数 – 总计", "会话次数 – 总计 – B2B",
    "会话百分比 – 移动应用 – B2B", "会话百分比 – 移动应用", "会话百分比 – 浏览器",
    "会话百分比 – 浏览器 – B2B", "会话百分比 – 总计", "会话百分比 – 总计 – B2B",
    "页面浏览量 – 移动应用", "页面浏览量 – 移动应用 – B2B", "页面浏览量 – 浏览器",
    "页面浏览量 – 浏览器 – B2B", "页面浏览量 – 总计", "页面浏览量 – 总计 – B2B",
    "页面浏览量百分比 – 移动应用", "页面浏览量百分比 – 移动应用 – B2B",
    "页面浏览量百分比 – 浏览器", "页面浏览量百分比 – 浏览器 – B2B",
    "页面浏览量百分比 – 总计", "页面浏览量百分比 – 总计 – B2B",
    "推荐报价（购买按钮）百分比", "推荐报价（购买按钮）百分比 – B2B",
    "已订购商品数量", "已订购商品数量 - B2B", "商品会话百分比", "商品会话百分比 - B2B",
    "已订购商品销售额", "已订购商品销售额 - B2B", "订单商品总数", "订单商品总数 - B2B",
    "数据更新时间", "业务表发布时间",
)

QUOTED_COLUMNS = ", ".join(f'"{column}"' for column in COLUMNS)

# 只从新报告事实发布；报告的最大日期作为当前回溯窗口锚点，避免销售/库存日期
# 不一致时把日报窗口错误地截断。百分比在内部和业务表中均按 0~1 保存。
POPULATE_SQL = f"""
WITH anchor AS (
    SELECT max(report_date) AS max_date
    FROM stg.lingxing_sales_traffic_parent
    WHERE marketplace_id = 'ATVPDKIKX0DER'
      AND site_code = 'US'
), freshness AS (
    SELECT max(finished_at) AS data_updated_at
    FROM meta.sync_run
    WHERE job_code = 'lingxing_sales_traffic_parent'
      AND status = 'success'
), source AS (
    SELECT
        p.*,
        s.store_name,
        COALESCE(
            p.title,
            (
                SELECT max(cl.item_title)
                FROM mdm.channel_listing AS cl
                JOIN mdm.store AS ms ON ms.store_id = cl.store_id
                WHERE ms.store_name = s.store_name
                  AND cl.parent_asin = p.parent_asin
                  AND COALESCE(cl.status, 'unknown') <> 'deleted'
            )
        ) AS report_title
    FROM stg.lingxing_sales_traffic_parent AS p
    JOIN stg.lingxing_store AS s
      ON s.source_account_id = p.source_account_id
     AND s.sid = p.sid
     AND s.marketplace_id = p.marketplace_id
    CROSS JOIN anchor AS a
    WHERE p.marketplace_id = 'ATVPDKIKX0DER'
      AND p.site_code = 'US'
      AND a.max_date IS NOT NULL
      AND p.report_date BETWEEN a.max_date - 89 AND a.max_date
)
INSERT INTO {TEMP_TABLE} ({QUOTED_COLUMNS})
SELECT
    p.report_date,
    p.store_name,
    p.site_code,
    p.parent_asin,
    p.report_title,
    p.sessions_mobile_app,
    p.sessions_mobile_app_b2b,
    p.sessions_browser,
    p.sessions_browser_b2b,
    p.sessions_total,
    p.sessions_total_b2b,
    p.session_percentage_mobile_app_b2b,
    p.session_percentage_mobile_app,
    p.session_percentage_browser,
    p.session_percentage_browser_b2b,
    p.session_percentage_total,
    p.session_percentage_total_b2b,
    p.page_views_mobile_app,
    p.page_views_mobile_app_b2b,
    p.page_views_browser,
    p.page_views_browser_b2b,
    p.page_views_total,
    p.page_views_total_b2b,
    p.page_views_percentage_mobile_app,
    p.page_views_percentage_mobile_app_b2b,
    p.page_views_percentage_browser,
    p.page_views_percentage_browser_b2b,
    p.page_views_percentage_total,
    p.page_views_percentage_total_b2b,
    p.buy_box_percentage,
    p.buy_box_percentage_b2b,
    p.units_ordered,
    p.units_ordered_b2b,
    p.unit_session_percentage,
    p.unit_session_percentage_b2b,
    p.ordered_product_sales,
    p.ordered_product_sales_b2b,
    p.total_order_items,
    p.total_order_items_b2b,
    f.data_updated_at,
    now()
FROM source AS p
CROSS JOIN freshness AS f
"""


def publish_parent_asin_operations_daily(connection: Any) -> dict[str, Any]:
    connection.execute(
        f"CREATE TEMP TABLE {TEMP_TABLE} "
        f"(LIKE {BUSINESS_TABLE} INCLUDING DEFAULTS) ON COMMIT DROP"
    )
    connection.execute(POPULATE_SQL)
    row_count, max_date, data_updated_at = connection.execute(
        f'SELECT count(*), max("日期"), max("数据更新时间") FROM {TEMP_TABLE}'
    ).fetchone()
    if row_count <= 0:
        raise RuntimeError("美国站父ASIN业务日报发布结果为空，保留上一成功版本")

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
            f"美国站父ASIN业务日报发布行数不一致: staged={row_count}, "
            f"published={published_count}"
        )
    return {
        "rows": int(row_count),
        "max_date": max_date,
        "data_updated_at": data_updated_at,
    }
