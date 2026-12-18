#!/usr/bin/env python3
"""幂等配置公司第一版实用 Metabase 看板。

仅使用已治理的 ads/ads_cn 与 meta.sync_run；金额始终按币种分组，不跨币种相加。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


BASE_URL = os.getenv("METABASE_INTERNAL_URL", "http://127.0.0.1:3000").rstrip("/")
DATABASE_ID = int(os.getenv("METABASE_BUSINESS_DATABASE_ID", "2"))
PREFIX = "[公司BI]"


@dataclass(frozen=True)
class Card:
    dashboard_id: int
    name: str
    sql: str
    display: str
    row: int
    col: int
    size_x: int
    size_y: int
    description: str = ""
    filters: tuple[str, ...] = ()


@dataclass(frozen=True)
class Heading:
    dashboard_id: int
    key: str
    title: str
    row: int
    col: int = 0
    size_x: int = 24
    size_y: int = 1


FILTERS = {
    "catalog_store": ("店铺", "ads_cn", "商品Listing总览", "店铺名称", "category"),
    "catalog_operator": (
        "运营负责人", "ads_cn", "商品Listing总览", "运营负责人", "category"
    ),
    "catalog_msku": (
        "MSKU", "ads_cn", "商品Listing总览", "亚马逊SKU_MSKU", "category"
    ),
    "catalog_sku": ("SKU", "ads_cn", "商品Listing总览", "SKU", "category"),
    "listing_status": (
        "Listing状态", "ads_cn", "商品Listing总览", "Listing状态", "category"
    ),
    "sales_date": ("销售日期", "ads", "sales_daily", "sales_date", "date/all-options"),
    "sales_operator": (
        "运营负责人", "ads", "sales_daily", "operator_name", "category"
    ),
    "sales_store": ("店铺", "ads", "sales_daily", "store_name", "category"),
    "sales_msku": ("MSKU", "ads", "sales_daily", "msku", "category"),
    "logistics_provider": (
        "货代", "ads", "logistics_shipment_overview", "provider_name", "category"
    ),
    "sync_job": ("同步任务", "ads", "sync_run_health", "job_code", "category"),
}

CATALOG_FILTERS = (
    "catalog_operator",
    "catalog_store",
    "listing_status",
    "catalog_msku",
    "catalog_sku",
)
SALES_FILTERS = (
    "sales_date",
    "sales_operator",
    "sales_store",
    "sales_msku",
)

DASHBOARD_FILTERS = {
    4: CATALOG_FILTERS,
    5: SALES_FILTERS,
    6: ("logistics_provider",),
    7: ("sync_job",),
}

FILTER_PARENTS = {
    4: {
        "catalog_store": ("catalog_operator",),
        "catalog_msku": ("catalog_operator", "catalog_store"),
        "catalog_sku": ("catalog_operator", "catalog_store"),
    },
    5: {
        "sales_store": ("sales_operator",),
        "sales_msku": ("sales_operator", "sales_store"),
    },
}

FILTER_FIELD_MODES = {
    "catalog_operator": "list",
    "catalog_store": "list",
    "catalog_msku": "search",
    "catalog_sku": "search",
    "sales_operator": "list",
    "sales_store": "list",
    "sales_msku": "search",
}

CHART_SERIES = {
    (3, "近30天每日销量趋势"): ("日期", "销量", "#2F6FED", False),
    (3, "近30天店铺销量Top10"): ("店铺", "销量", "#5B8FF9", True),
    (4, "运营Listing分布"): ("运营负责人", "Listing数", "#5B8FF9", True),
    (5, "每日销量趋势"): ("日期", "销量", "#2F6FED", False),
    (5, "分币种销售额"): ("币种", "销售额", "#18A875", True),
    (5, "运营销量排名"): ("运营负责人", "销量", "#5B8FF9", True),
    (5, "店铺销量排名"): ("店铺", "销量", "#7A6FF0", True),
    (6, "货代货件分布"): ("货代", "货件数", "#10A6A6", True),
}

SCALAR_FIELDS = {
    (3, "近30天销量"): "近30天销量",
    (3, "在售Listing"): "在售Listing",
    (3, "未配对Listing"): "未配对Listing",
    (3, "逾期未签收货件"): "逾期未签收货件",
    (4, "Listing总数"): "Listing总数",
    (4, "在售Listing"): "在售Listing",
    (4, "商品映射率"): "映射率%",
    (4, "可售库存"): "可售库存",
    (5, "筛选期销量"): "销量",
    (5, "筛选期订单项数"): "订单项数",
    (5, "有销量MSKU数"): "MSKU数",
    (5, "有销量店铺数"): "有销量店铺数",
    (6, "货件总数"): "货件总数",
    (6, "已签收货件"): "已签收货件",
    (6, "运输中货件"): "运输中货件",
    (6, "逾期未签收"): "逾期未签收",
    (7, "近24小时失败任务"): "失败任务",
    (7, "近24小时成功任务"): "成功任务",
    (7, "运行中任务"): "运行中任务",
}

TABLE_NUMBER_COLUMNS = {
    (5, "MSKU销量明细"): {
        "订单项数": 0,
        "销量": 0,
        "销售额": 2,
        "平均售价": 2,
    },
    (7, "各任务最新状态"): {
        "读取": 0,
        "新增": 0,
        "失败行": 0,
    },
    (7, "最近30次同步"): {
        "耗时分钟": 1,
        "读取": 0,
        "新增": 0,
        "失败行": 0,
    },
}

DASHBOARD_SETTINGS = {
    3: {
        "description": "公司级经营概览，保持固定全公司口径。",
        "auto_apply_filters": True,
    },
    4: {
        "description": "按运营负责人、店铺、Listing状态、MSKU和SKU定位商品与映射问题。",
        "auto_apply_filters": False,
    },
    5: {
        "description": "按日期、运营负责人、店铺和MSKU组合分析销量；金额始终按币种分别展示。",
        "auto_apply_filters": False,
    },
    6: {
        "description": "按货代查看在途、逾期和待签收货件。",
        "auto_apply_filters": True,
    },
    7: {
        "description": "按同步任务查看最新状态、耗时和失败明细。",
        "auto_apply_filters": True,
    },
}


def visualization_settings(card: Card) -> dict[str, Any]:
    key = (card.dashboard_id, card.name)
    settings: dict[str, Any] = {
        "card.title": card.name,
        "card.background": True,
    }
    if card.description:
        settings["card.description"] = card.description
    if card.display == "scalar":
        settings.update(
            {
                "scalar.field": SCALAR_FIELDS[key],
                "scalar.decimals": 1 if key == (4, "商品映射率") else 0,
            }
        )
        if key == (4, "商品映射率"):
            settings["scalar.suffix"] = "%"
    elif key == (4, "Listing状态分布"):
        settings.update(
            {
                "pie.dimension": "状态",
                "pie.metric": "数量",
                "pie.show_legend": True,
                "pie.slice_threshold": 0.02,
                "pie.colors": {
                    "在售": "#18A875",
                    "停售": "#F3A712",
                    "删除": "#E25555",
                    "未知": "#A5B0C2",
                },
            }
        )
    elif key in CHART_SERIES:
        dimension, metric, color, show_values = CHART_SERIES[key]
        settings.update(
            {
                "graph.dimensions": [dimension],
                "graph.metrics": [metric],
                "graph.show_values": show_values,
                "graph.label_value_frequency": "fit",
                "graph.label_value_formatting": "auto",
                "graph.x_axis.title_text": "",
                "graph.y_axis.title_text": "",
                "series_settings": {metric: {"color": color}},
            }
        )
    elif card.display == "table":
        settings.update(
            {
                "table.pivot_column": None,
                "table.cell_column": None,
                "table.column_formatting": [],
            }
        )
        columns = TABLE_NUMBER_COLUMNS.get(key, {})
        if columns:
            settings["column_settings"] = {
                json.dumps(["name", name], ensure_ascii=False): {
                    "number_style": "decimal",
                    "decimals": decimals,
                    **({"show_mini_bar": True} if name == "销量" else {}),
                }
                for name, decimals in columns.items()
            }
    return settings


def api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    key = os.getenv("METABASE_AUTOMATION_API_KEY", "").strip()
    if not key:
        raise SystemExit("缺少 METABASE_AUTOMATION_API_KEY")
    request = urllib.request.Request(
        BASE_URL + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-API-Key": key, "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:500]
        raise RuntimeError(f"{method} {path}: HTTP {error.code}: {detail}") from error
    return json.loads(raw) if raw else None


def payload(
    card: Card,
    *,
    include_dashboard: bool,
    field_ids: dict[str, int],
) -> dict[str, Any]:
    tags = {}
    for tag in card.filters:
        label, _schema, _table, _field, widget = FILTERS[tag]
        tags[tag] = {
            "id": tag,
            "name": tag,
            "display-name": label,
            "type": "dimension",
            "dimension": ["field", field_ids[tag], None],
            "widget-type": widget,
            "required": False,
        }
    value: dict[str, Any] = {
        "name": f"{PREFIX} {card.name}",
        "description": card.description or None,
        "display": card.display,
        "dataset_query": {
            "database": DATABASE_ID,
            "type": "native",
            "native": {"query": card.sql.strip(), "template-tags": tags},
        },
        "visualization_settings": visualization_settings(card),
        "type": "question",
    }
    if include_dashboard:
        value["dashboard_id"] = card.dashboard_id
        value["size"] = {"size_x": card.size_x, "size_y": card.size_y}
    return value


CARDS = (
    # 经营总览
    Card(3, "近30天销量", """
        SELECT COALESCE(SUM(units_sold), 0) AS "近30天销量"
        FROM ads.sales_daily
        WHERE sales_date > (SELECT MAX(sales_date) - 30 FROM ads.sales_daily)
    """, "scalar", 1, 0, 6, 3),
    Card(3, "在售Listing", """
        SELECT COUNT(*) AS "在售Listing"
        FROM ads_cn."商品Listing总览" WHERE "Listing状态" = '在售'
    """, "scalar", 1, 6, 6, 3),
    Card(3, "未配对Listing", """
        SELECT COUNT(*) AS "未配对Listing"
        FROM ads_cn."商品Listing总览" WHERE NULLIF("SKU", '') IS NULL
    """, "scalar", 1, 12, 6, 3),
    Card(3, "逾期未签收货件", """
        SELECT COUNT(*) AS "逾期未签收货件"
        FROM ads.logistics_shipment_overview
        WHERE expected_arrival_at < now() AND delivered_at IS NULL
    """, "scalar", 1, 18, 6, 3),
    Card(3, "近30天每日销量趋势", """
        SELECT sales_date AS "日期", SUM(units_sold) AS "销量"
        FROM ads.sales_daily
        WHERE sales_date > (SELECT MAX(sales_date) - 30 FROM ads.sales_daily)
        GROUP BY sales_date ORDER BY sales_date
    """, "line", 5, 0, 15, 7),
    Card(3, "近30天店铺销量Top10", """
        SELECT store_name AS "店铺", SUM(units_sold) AS "销量"
        FROM ads.sales_daily
        WHERE sales_date > (SELECT MAX(sales_date) - 30 FROM ads.sales_daily)
        GROUP BY store_name ORDER BY "销量" DESC LIMIT 10
    """, "row", 5, 15, 9, 7),

    # 商品与 Listing
    Card(4, "Listing总数", """
        SELECT COUNT(*) AS "Listing总数" FROM ads_cn."商品Listing总览"
        WHERE {{catalog_operator}} AND {{catalog_store}} AND {{listing_status}}
          AND {{catalog_msku}} AND {{catalog_sku}}
    """, "scalar", 1, 0, 6, 3, filters=CATALOG_FILTERS),
    Card(4, "在售Listing", """
        SELECT COUNT(*) AS "在售Listing" FROM ads_cn."商品Listing总览"
        WHERE {{catalog_operator}} AND {{catalog_store}} AND {{listing_status}}
          AND {{catalog_msku}} AND {{catalog_sku}} AND "Listing状态" = '在售'
    """, "scalar", 1, 6, 6, 3, filters=CATALOG_FILTERS),
    Card(4, "商品映射率", """
        SELECT ROUND(
          100.0 * COUNT(*) FILTER (WHERE NULLIF("SKU", '') IS NOT NULL)
          / NULLIF(COUNT(*), 0), 2
        ) AS "映射率%"
        FROM ads_cn."商品Listing总览"
        WHERE {{catalog_operator}} AND {{catalog_store}} AND {{listing_status}}
          AND {{catalog_msku}} AND {{catalog_sku}}
    """, "scalar", 1, 12, 6, 3, filters=CATALOG_FILTERS),
    Card(4, "可售库存", """
        SELECT COALESCE(SUM("可售库存"), 0) AS "可售库存"
        FROM ads_cn."商品Listing总览"
        WHERE {{catalog_operator}} AND {{catalog_store}} AND {{listing_status}}
          AND {{catalog_msku}} AND {{catalog_sku}}
    """, "scalar", 1, 18, 6, 3, filters=CATALOG_FILTERS),
    Card(4, "Listing状态分布", """
        SELECT COALESCE("Listing状态", '未知') AS "状态", COUNT(*) AS "数量"
        FROM ads_cn."商品Listing总览"
        WHERE {{catalog_operator}} AND {{catalog_store}} AND {{listing_status}}
          AND {{catalog_msku}} AND {{catalog_sku}}
        GROUP BY 1 ORDER BY 2 DESC
    """, "pie", 5, 0, 8, 7, filters=CATALOG_FILTERS),
    Card(4, "运营Listing分布", """
        SELECT COALESCE("运营负责人", '未分配') AS "运营负责人", COUNT(*) AS "Listing数"
        FROM ads_cn."商品Listing总览"
        WHERE {{catalog_operator}} AND {{catalog_store}} AND {{listing_status}}
          AND {{catalog_msku}} AND {{catalog_sku}}
        GROUP BY 1 ORDER BY 2 DESC LIMIT 20
    """, "row", 5, 8, 16, 7, filters=CATALOG_FILTERS),
    Card(4, "未配对Listing明细", """
        SELECT "运营负责人", "店铺名称", "亚马逊SKU_MSKU", "ASIN",
               "商品标题", "Listing状态", "来源更新时间"
        FROM ads_cn."商品Listing总览"
        WHERE {{catalog_operator}} AND {{catalog_store}} AND {{listing_status}}
          AND {{catalog_msku}} AND {{catalog_sku}} AND NULLIF("SKU", '') IS NULL
        ORDER BY "来源更新时间" DESC NULLS LAST LIMIT 200
    """, "table", 13, 0, 24, 8, filters=CATALOG_FILTERS),

    # 销量分析
    Card(5, "筛选期销量", """
        SELECT COALESCE(SUM(units_sold), 0) AS "销量"
        FROM ads.sales_daily
        WHERE {{sales_date}} AND {{sales_operator}} AND {{sales_store}}
          AND {{sales_msku}}
    """, "scalar", 1, 0, 6, 3, "当前筛选范围内的总销量。", SALES_FILTERS),
    Card(5, "筛选期订单项数", """
        SELECT COALESCE(SUM(order_item_count), 0) AS "订单项数"
        FROM ads.sales_daily
        WHERE {{sales_date}} AND {{sales_operator}} AND {{sales_store}}
          AND {{sales_msku}}
    """, "scalar", 1, 6, 6, 3, filters=SALES_FILTERS),
    Card(5, "有销量MSKU数", """
        SELECT COUNT(DISTINCT msku) AS "MSKU数"
        FROM ads.sales_daily
        WHERE {{sales_date}} AND {{sales_operator}} AND {{sales_store}}
          AND {{sales_msku}} AND units_sold > 0
    """, "scalar", 1, 12, 6, 3, filters=SALES_FILTERS),
    Card(5, "有销量店铺数", """
        SELECT COUNT(DISTINCT store_name) AS "有销量店铺数"
        FROM ads.sales_daily
        WHERE {{sales_date}} AND {{sales_operator}} AND {{sales_store}}
          AND {{sales_msku}} AND units_sold > 0
    """, "scalar", 1, 18, 6, 3, filters=SALES_FILTERS),
    Card(5, "每日销量趋势", """
        SELECT sales_date AS "日期", SUM(units_sold) AS "销量"
        FROM ads.sales_daily
        WHERE {{sales_date}} AND {{sales_operator}} AND {{sales_store}}
          AND {{sales_msku}}
        GROUP BY sales_date ORDER BY sales_date
    """, "line", 5, 0, 16, 7, filters=SALES_FILTERS),
    Card(5, "分币种销售额", """
        SELECT currency_code AS "币种", ROUND(SUM(sales_amount), 2) AS "销售额"
        FROM ads.sales_daily
        WHERE {{sales_date}} AND {{sales_operator}} AND {{sales_store}}
          AND {{sales_msku}}
        GROUP BY currency_code ORDER BY "销售额" DESC
    """, "bar", 5, 16, 8, 7,
         "不同币种独立展示，严禁直接相加。",
         SALES_FILTERS),
    Card(5, "运营销量排名", """
        SELECT COALESCE(operator_name, '未分配') AS "运营负责人",
               SUM(units_sold) AS "销量"
        FROM ads.sales_daily
        WHERE {{sales_date}} AND {{sales_operator}} AND {{sales_store}}
          AND {{sales_msku}}
        GROUP BY 1 ORDER BY 2 DESC LIMIT 20
    """, "row", 13, 0, 12, 7, filters=SALES_FILTERS),
    Card(5, "店铺销量排名", """
        SELECT store_name AS "店铺", SUM(units_sold) AS "销量"
        FROM ads.sales_daily
        WHERE {{sales_date}} AND {{sales_operator}} AND {{sales_store}}
          AND {{sales_msku}}
        GROUP BY store_name ORDER BY "销量" DESC LIMIT 20
    """, "row", 13, 12, 12, 7, filters=SALES_FILTERS),
    Card(5, "MSKU销量明细", """
        SELECT COALESCE(operator_name, '未分配') AS "运营负责人",
               store_name AS "店铺", msku AS "MSKU", sku AS "SKU",
               sku_name AS "商品名称", asin AS "ASIN", currency_code AS "币种",
               SUM(order_item_count) AS "订单项数",
               SUM(units_sold) AS "销量",
               ROUND(SUM(sales_amount), 2) AS "销售额",
               ROUND(
                   SUM(sales_amount) / NULLIF(SUM(units_sold), 0), 2
               ) AS "平均售价"
        FROM ads.sales_daily
        WHERE {{sales_date}} AND {{sales_operator}} AND {{sales_store}}
          AND {{sales_msku}}
        GROUP BY operator_name, store_name, msku, sku, sku_name, asin, currency_code
        ORDER BY "销量" DESC LIMIT 300
    """, "table", 21, 0, 24, 10,
         "销售额按币种分行，不跨币种相加。", SALES_FILTERS),

    # 物流履约
    Card(6, "货件总数", """
        SELECT COUNT(*) AS "货件总数" FROM ads.logistics_shipment_overview
        WHERE {{logistics_provider}}
    """, "scalar", 1, 0, 6, 3, filters=("logistics_provider",)),
    Card(6, "已签收货件", """
        SELECT COUNT(*) AS "已签收货件" FROM ads.logistics_shipment_overview
        WHERE {{logistics_provider}} AND delivered_at IS NOT NULL
    """, "scalar", 1, 6, 6, 3, filters=("logistics_provider",)),
    Card(6, "运输中货件", """
        SELECT COUNT(*) AS "运输中货件" FROM ads.logistics_shipment_overview
        WHERE {{logistics_provider}}
          AND shipping_at IS NOT NULL AND delivered_at IS NULL
    """, "scalar", 1, 12, 6, 3, filters=("logistics_provider",)),
    Card(6, "逾期未签收", """
        SELECT COUNT(*) AS "逾期未签收"
        FROM ads.logistics_shipment_overview
        WHERE {{logistics_provider}}
          AND expected_arrival_at < now() AND delivered_at IS NULL
    """, "scalar", 1, 18, 6, 3, filters=("logistics_provider",)),
    Card(6, "货代货件分布", """
        SELECT COALESCE(provider_name, '未填写') AS "货代", COUNT(*) AS "货件数"
        FROM ads.logistics_shipment_overview
        WHERE {{logistics_provider}}
        GROUP BY 1 ORDER BY 2 DESC LIMIT 15
    """, "row", 5, 0, 10, 7, filters=("logistics_provider",)),
    Card(6, "待签收货件明细", """
        SELECT fba_no AS "FBA单号", provider_name AS "货代",
               carrier_tracking_no AS "跟踪单号", shipping_at AS "发货时间",
               expected_arrival_at AS "预计到达", latest_tracking AS "最新轨迹",
               latest_tracking_at AS "轨迹时间"
        FROM ads.logistics_shipment_overview
        WHERE {{logistics_provider}} AND delivered_at IS NULL
        ORDER BY expected_arrival_at NULLS LAST LIMIT 200
    """, "table", 5, 10, 14, 7, filters=("logistics_provider",)),

    # 同步健康
    Card(7, "近24小时失败任务", """
        SELECT COUNT(*) AS "失败任务"
        FROM ads.sync_run_health
        WHERE {{sync_job}}
          AND started_at >= now() - interval '24 hours' AND status = 'failed'
    """, "scalar", 1, 0, 8, 3, filters=("sync_job",)),
    Card(7, "近24小时成功任务", """
        SELECT COUNT(*) AS "成功任务"
        FROM ads.sync_run_health
        WHERE {{sync_job}}
          AND started_at >= now() - interval '24 hours' AND status = 'success'
    """, "scalar", 1, 8, 8, 3, filters=("sync_job",)),
    Card(7, "运行中任务", """
        SELECT COUNT(*) AS "运行中任务"
        FROM ads.sync_run_health
        WHERE {{sync_job}} AND status = 'running'
    """, "scalar", 1, 16, 8, 3, filters=("sync_job",)),
    Card(7, "各任务最新状态", """
        SELECT DISTINCT ON (job_code) job_code AS "任务", status AS "状态",
               started_at AS "开始时间", finished_at AS "完成时间",
               rows_read AS "读取", rows_inserted AS "新增",
               rows_failed AS "失败行", error_message AS "错误"
        FROM ads.sync_run_health
        WHERE {{sync_job}}
        ORDER BY job_code, started_at DESC
    """, "table", 5, 0, 24, 7, filters=("sync_job",)),
    Card(7, "最近30次同步", """
        SELECT job_code AS "任务", status AS "状态", started_at AS "开始时间",
               ROUND(EXTRACT(EPOCH FROM (finished_at-started_at))/60, 1) AS "耗时分钟",
               rows_read AS "读取", rows_inserted AS "新增", rows_failed AS "失败行"
        FROM ads.sync_run_health
        WHERE {{sync_job}}
        ORDER BY started_at DESC LIMIT 30
    """, "table", 13, 0, 24, 8, filters=("sync_job",)),
)


HEADING_PREFIX = "[公司BI] heading:"
HEADINGS = (
    Heading(3, "snapshot", "经营快照", 0),
    Heading(3, "trend", "近30天趋势", 4),
    Heading(4, "metrics", "核心指标", 0),
    Heading(4, "structure", "结构分布", 4),
    Heading(4, "exceptions", "异常明细", 12),
    Heading(5, "metrics", "筛选范围核心指标", 0),
    Heading(5, "trend", "销量趋势与金额结构", 4),
    Heading(5, "ranking", "运营与店铺排名", 12),
    Heading(5, "detail", "MSKU销量明细", 20),
    Heading(6, "metrics", "履约概览", 0),
    Heading(6, "detail", "货代分布与待签收明细", 4),
    Heading(7, "metrics", "同步状态概览", 0),
    Heading(7, "detail", "任务状态与运行记录", 4),
)


def heading_visualization_settings(heading: Heading) -> dict[str, Any]:
    return {
        "virtual_card": {
            "name": f"{HEADING_PREFIX}{heading.key}",
            "display": "heading",
            "visualization_settings": {},
            "dataset_query": {},
            "archived": False,
        },
        "text": heading.title,
        "card.background": False,
    }


def resolve_field_ids() -> dict[str, int]:
    metadata = api("GET", f"/api/database/{DATABASE_ID}/metadata")
    lookup: dict[tuple[str, str, str], int] = {}
    for table in metadata.get("tables", []):
        for field in table.get("fields", []):
            lookup[(table.get("schema"), table.get("name"), field.get("name"))] = int(
                field["id"]
            )
    resolved = {}
    for tag, (_label, schema, table, field, _widget) in FILTERS.items():
        key = (schema, table, field)
        if key not in lookup:
            raise RuntimeError(f"Metabase元数据缺少筛选字段: {'.'.join(key)}")
        resolved[tag] = lookup[key]
    return resolved


def configure_filter_field_modes(field_ids: dict[str, int]) -> None:
    configured: set[int] = set()
    for tag, mode in FILTER_FIELD_MODES.items():
        field_id = field_ids[tag]
        if field_id in configured:
            continue
        api("PUT", f"/api/field/{field_id}", {"has_field_values": mode})
        configured.add(field_id)
        print(f"筛选字段模式: {tag} -> {mode} (field={field_id})")


def dashboard_parameters(dashboard_id: int) -> list[dict[str, Any]]:
    values = []
    for tag in DASHBOARD_FILTERS.get(dashboard_id, ()):
        label, _schema, _table, _field, widget = FILTERS[tag]
        parameter = {
            "id": tag,
            "name": label,
            "slug": tag,
            "type": "date/all-options" if widget.startswith("date/") else "string/=",
            "sectionId": "date" if widget.startswith("date/") else "string",
        }
        parents = FILTER_PARENTS.get(dashboard_id, {}).get(tag, ())
        if parents:
            parameter["filteringParameters"] = list(parents)
        if dashboard_id == 5 and tag == "sales_date":
            parameter["default"] = "past30days"
        values.append(parameter)
    return values


def validate_definitions() -> None:
    identities: set[tuple[int, str]] = set()
    layout_items: dict[int, list[tuple[str, int, int, int, int]]] = {}
    for card in CARDS:
        identity = (card.dashboard_id, card.name)
        if identity in identities:
            raise RuntimeError(f"重复卡片定义: dashboard={card.dashboard_id} {card.name}")
        identities.add(identity)
        if (
            card.row < 0
            or card.col < 0
            or card.size_x <= 0
            or card.size_y <= 0
            or card.col + card.size_x > 24
        ):
            raise RuntimeError(f"卡片布局越界: dashboard={card.dashboard_id} {card.name}")
        layout_items.setdefault(card.dashboard_id, []).append(
            (card.name, card.row, card.col, card.size_x, card.size_y)
        )
        unknown_filters = set(card.filters) - set(
            DASHBOARD_FILTERS.get(card.dashboard_id, ())
        )
        if unknown_filters:
            raise RuntimeError(
                f"卡片使用未登记的看板筛选: {card.name} {sorted(unknown_filters)}"
            )
    heading_identities: set[tuple[int, str]] = set()
    for heading in HEADINGS:
        identity = (heading.dashboard_id, heading.key)
        if identity in heading_identities:
            raise RuntimeError(
                f"重复标题定义: dashboard={heading.dashboard_id} {heading.key}"
            )
        heading_identities.add(identity)
        if (
            heading.row < 0
            or heading.col < 0
            or heading.size_x <= 0
            or heading.size_y <= 0
            or heading.col + heading.size_x > 24
        ):
            raise RuntimeError(
                f"标题布局越界: dashboard={heading.dashboard_id} {heading.key}"
            )
        layout_items.setdefault(heading.dashboard_id, []).append(
            (
                f"heading:{heading.key}",
                heading.row,
                heading.col,
                heading.size_x,
                heading.size_y,
            )
        )
    for dashboard_id, items in layout_items.items():
        for index, first in enumerate(items):
            name_a, row_a, col_a, width_a, height_a = first
            for second in items[index + 1:]:
                name_b, row_b, col_b, width_b, height_b = second
                overlaps = (
                    col_a < col_b + width_b
                    and col_b < col_a + width_a
                    and row_a < row_b + height_b
                    and row_b < row_a + height_a
                )
                if overlaps:
                    raise RuntimeError(
                        f"看板布局重叠: dashboard={dashboard_id} "
                        f"{name_a} / {name_b}"
                    )


def main() -> None:
    validate_definitions()
    field_ids = resolve_field_ids()
    configure_filter_field_modes(field_ids)
    existing_cards = api("GET", "/api/card")
    existing = {
        (int(item.get("dashboard_id") or 0), item["name"]): item
        for item in existing_cards
        if str(item.get("name", "")).startswith(PREFIX)
    }
    managed_dashboard_ids = {card.dashboard_id for card in CARDS}
    desired_keys = {
        (card.dashboard_id, f"{PREFIX} {card.name}") for card in CARDS
    }
    obsolete = [
        item
        for item in existing_cards
        if str(item.get("name", "")).startswith(PREFIX)
        and int(item.get("dashboard_id") or 0) in managed_dashboard_ids
        and (int(item.get("dashboard_id") or 0), item["name"]) not in desired_keys
    ]
    obsolete_ids = {int(item["id"]) for item in obsolete}
    card_ids: dict[tuple[int, str], int] = {}
    for card in CARDS:
        full_name = f"{PREFIX} {card.name}"
        found = existing.get((card.dashboard_id, full_name))
        if found:
            api(
                "PUT",
                f"/api/card/{int(found['id'])}",
                payload(card, include_dashboard=False, field_ids=field_ids),
            )
            card_id = int(found["id"])
            action = "更新"
        else:
            created = api(
                "POST",
                "/api/card",
                payload(card, include_dashboard=True, field_ids=field_ids),
            )
            card_id = int(created["id"])
            action = "创建"
        card_ids[(card.dashboard_id, full_name)] = card_id
        print(f"{action}: {full_name} (card={card_id})")

    for dashboard_id in sorted({card.dashboard_id for card in CARDS}):
        dashboard = api("GET", f"/api/dashboard/{dashboard_id}")
        configured = {
            card_ids[(dashboard_id, f"{PREFIX} {card.name}")]: card
            for card in CARDS
            if card.dashboard_id == dashboard_id
        }
        configured_headings = {
            f"{HEADING_PREFIX}{heading.key}": heading
            for heading in HEADINGS
            if heading.dashboard_id == dashboard_id
        }
        dashcards = []
        seen: set[int] = set()
        seen_headings: set[str] = set()
        for item in dashboard.get("dashcards", []):
            item_settings = item.get("visualization_settings") or {}
            virtual_card = item_settings.get("virtual_card") or {}
            heading_name = str(virtual_card.get("name") or "")
            if heading_name.startswith(HEADING_PREFIX):
                heading = configured_headings.get(heading_name)
                if not heading:
                    continue
                item.update(
                    row=heading.row,
                    col=heading.col,
                    size_x=heading.size_x,
                    size_y=heading.size_y,
                    visualization_settings=heading_visualization_settings(heading),
                    parameter_mappings=[],
                    series=[],
                )
                seen_headings.add(heading_name)
                dashcards.append(item)
                continue
            saved_card = item.get("card") or {}
            card_id = int(saved_card.get("id") or 0)
            if card_id in obsolete_ids:
                continue
            definition = configured.get(card_id)
            if definition:
                item.update(
                    row=definition.row,
                    col=definition.col,
                    size_x=definition.size_x,
                    size_y=definition.size_y,
                    visualization_settings=visualization_settings(definition),
                    parameter_mappings=[
                        {
                            "parameter_id": tag,
                            "card_id": card_id,
                            "target": ["dimension", ["template-tag", tag]],
                        }
                        for tag in definition.filters
                    ],
                )
                seen.add(card_id)
            dashcards.append(item)
        missing = set(configured) - seen
        if missing:
            raise RuntimeError(
                f"dashboard {dashboard_id} 未自动挂载 cards: {sorted(missing)}"
            )
        temporary_id = -1
        for heading_name, heading in configured_headings.items():
            if heading_name in seen_headings:
                continue
            dashcards.append(
                {
                    "id": temporary_id,
                    "card_id": None,
                    "dashboard_id": dashboard_id,
                    "row": heading.row,
                    "col": heading.col,
                    "size_x": heading.size_x,
                    "size_y": heading.size_y,
                    "parameter_mappings": [],
                    "series": [],
                    "visualization_settings": heading_visualization_settings(heading),
                }
            )
            temporary_id -= 1
        dashcards.sort(key=lambda item: (int(item["row"]), int(item["col"])))
        api(
            "PUT",
            f"/api/dashboard/{dashboard_id}",
            {
                "dashcards": dashcards,
                "width": "full",
                "enable_embedding": True,
                "embedding_params": {
                    tag: "enabled"
                    for tag in DASHBOARD_FILTERS.get(dashboard_id, ())
                },
                "parameters": dashboard_parameters(dashboard_id),
                **DASHBOARD_SETTINGS.get(dashboard_id, {}),
            },
        )
        print(
            f"布局完成: dashboard={dashboard_id}, cards={len(configured)}, "
            f"headings={len(configured_headings)}"
        )

    for item in obsolete:
        api("DELETE", f"/api/card/{int(item['id'])}")
        print(f"归档旧卡片: {item['name']} (card={int(item['id'])})")


if __name__ == "__main__":
    main()
