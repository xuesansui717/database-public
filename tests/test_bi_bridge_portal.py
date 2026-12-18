"""自建看板（驾驶舱 + 采购履约）的单元测试。

覆盖四类：
* 指标纯函数：空数据、全异常、边界日期、筛选口径；
* 图表与页面：空数据文案、转义、无任何外链；
* 权限：未授权 403、已授权 200、自建路径不被 Metabase 通配路由吃掉；
* 取数安全：示例数据不碰库、缓存命中/过期、取数失败不进缓存。
"""

from __future__ import annotations

import asyncio
import re
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from bi_bridge import charts, purchase_data, views
from bi_bridge.app import _dev_preview_allowed, create_app
from bi_bridge.config import Settings
from bi_bridge.dev_sample import sample_purchase_data
from bi_bridge.domain_registry import DOMAINS
from bi_bridge.purchase_filters import Filters
from bi_bridge.purchase_metrics import build_cockpit, build_purchase_dashboard
from bi_bridge.warehouse import (
    WarehouseUnavailable,
    cache_size,
    cached,
    clear_cache,
    discard,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
TODAY = date(2026, 12, 10)

DATASET_NAMES = (
    "shipments_window",
    "shipments_open",
    "ledger_active",
    "unlinked",
    "missing_shipment",
    "over_shipment",
    "logistics_overdue",
    "listing_active",
    "sync_health",
)


def settings(**overrides: object) -> Settings:
    values: dict[str, Any] = {
        "app_id": "app",
        "app_secret": "secret",
        "redirect_uri": "https://bi.example.com/feishu/oauth/callback",
        "session_secret": "session-secret",
        "metabase_url": "https://bi.example.com",
        "metabase_sso_mode": "login-page",
        "metabase_jwt_secret": "",
        "default_dashboard": "/dashboard/1",
        "allowed_open_ids": frozenset(),
        "allowed_email_domains": frozenset(),
        "admin_open_ids": frozenset(),
        "embedding_secret": "",
        "host": "127.0.0.1",
        "port": 8010,
    }
    values.update(overrides)
    return Settings(**values)


def empty_data() -> dict[str, list[dict[str, Any]]]:
    return {name: [] for name in DATASET_NAMES}


def shipment(
    *,
    group: str = "华盈协",
    status: str = "accepted",
    created: date | datetime | None = None,
    po: str = "PO1",
    rejected_no_followup: bool = False,
) -> dict[str, Any]:
    moment = created or datetime(2026, 12, 9, 10, 0, tzinfo=SHANGHAI)
    return {
        "supplier_shipment_id": f"{group}-{status}-{po}",
        "purchase_order_sn": po,
        "status": status,
        "ship_date": moment,
        "source_created_at": moment,
        "last_synced_at": datetime(2026, 12, 10, 8, 32, tzinfo=SHANGHAI),
        "group_name": group,
        "rejected_no_followup": rejected_no_followup,
    }


def ledger(
    *,
    group: str = "华盈协",
    po: str = "PO1",
    plan: date | None = None,
    status: str = "生产中",
    owner: str = "员工二",
    note: str = "已确认面料",
) -> dict[str, Any]:
    return {
        "purchase_order_sn": po,
        "group_name": group,
        "owner_name": owner,
        "production_status": status,
        "plan_ship_date": plan,
        "supplier_note": note,
        "captured_at": datetime(2026, 12, 10, 8, 30, tzinfo=SHANGHAI),
    }


def kpi(dashboard: dict[str, Any], key: str) -> dict[str, Any]:
    return next(item for item in dashboard["kpis"] if item["key"] == key)


# ---------------------------------------------------------------------------
# 筛选条件
# ---------------------------------------------------------------------------


class FiltersTests(unittest.TestCase):
    def test_defaults_and_invalid_values(self) -> None:
        filters = Filters.from_query({})
        self.assertEqual((filters.group, filters.days, filters.status), ("", 30, "all"))
        self.assertEqual(Filters.from_query({"days": "abc"}).days, 30)
        self.assertEqual(Filters.from_query({"days": "0"}).days, 30)
        self.assertEqual(Filters.from_query({"days": "365"}).days, 30)
        self.assertEqual(Filters.from_query({"days": "7"}).days, 7)
        self.assertEqual(Filters.from_query({"days": "90"}).days, 90)
        self.assertEqual(Filters.from_query({"status": "bogus"}).status, "all")

    def test_group_is_trimmed_and_capped(self) -> None:
        filters = Filters.from_query({"group": "  华盈协\n "})
        self.assertEqual(filters.group, "华盈协")
        long_name = "群" * 200
        self.assertEqual(len(Filters.from_query({"group": long_name}).group), 80)

    def test_status_expands_to_series_set(self) -> None:
        self.assertEqual(
            Filters(status="all").statuses, ("accepted", "needs_input", "rejected")
        )
        self.assertEqual(Filters(status="rejected").statuses, ("rejected",))
        self.assertEqual(Filters(status="rejected").status_label, "已拒收")

    def test_query_roundtrip_encodes_chinese(self) -> None:
        filters = Filters(group="华盈协", days=7, status="accepted")
        query = filters.query()
        self.assertIn("days=7", query)
        self.assertIn("status=accepted", query)
        self.assertNotIn("华盈协", query)  # 已 URL 编码
        parsed = Filters.from_query(
            {
                "group": "华盈协",
                "days": "7",
                "status": "accepted",
            }
        )
        self.assertEqual(parsed, filters)


# ---------------------------------------------------------------------------
# 指标：空数据 / 取数失败
# ---------------------------------------------------------------------------


class EmptyDataTests(unittest.TestCase):
    def test_empty_datasets_render_zeros_not_errors(self) -> None:
        dashboard = build_purchase_dashboard(empty_data(), Filters(), TODAY)
        self.assertTrue(all(dashboard["available"].values()))
        for item in dashboard["kpis"]:
            self.assertFalse(item["pending"], item["key"])
            self.assertEqual(item["value"], 0, item["key"])
        self.assertEqual(dashboard["trend"]["total"], 0)
        self.assertEqual(len(dashboard["trend"]["series"]), 30)
        self.assertEqual(dashboard["top_groups"], [])
        self.assertEqual(dashboard["fill_rates"], [])
        self.assertEqual(dashboard["status_dist"]["total"], 0)
        self.assertEqual(dashboard["exceptions"], [])

    def test_missing_datasets_show_pending(self) -> None:
        # 数据集缺失 = 取数失败，**每一个**相关 KPI 都必须「待接」，不能显示 0。
        dashboard = build_purchase_dashboard({}, Filters(), TODAY)
        self.assertFalse(dashboard["available"]["ledger"])
        self.assertFalse(dashboard["available"]["shipments"])
        self.assertTrue(all(item["pending"] for item in dashboard["kpis"]))
        for item in dashboard["kpis"]:
            self.assertEqual(item["foot"], "数据集暂不可用", item["key"])
            self.assertEqual(item["level"], "normal", item["key"])

    def test_missing_shipments_marks_trend_pending(self) -> None:
        # 送货单数据集缺失时趋势不能画成一条全 0 的假曲线。
        data = empty_data()
        data.pop("shipments_window")
        dashboard = build_purchase_dashboard(data, Filters(), TODAY)
        self.assertTrue(dashboard["trend"]["pending"])
        self.assertEqual(dashboard["trend"]["series"], [])
        self.assertTrue(kpi(dashboard, "collected_7d")["pending"])
        self.assertFalse(kpi(dashboard, "ledger_missing")["pending"])

    def test_pending_trend_is_not_drawn_as_zero(self) -> None:
        data = empty_data()
        data.pop("shipments_window")
        html = views.render_purchase(
            user={"name": "测试"},
            dashboard=build_purchase_dashboard(data, Filters(), TODAY),
            errors=["送货单窗口暂不可用：boom"],
            now=datetime(2026, 12, 10, 9, 0, tzinfo=SHANGHAI),
        )
        self.assertIn("趋势待接", html)
        self.assertNotIn("这段时间没有收单记录", html)
        self.assertNotIn("共 0 份", html)

    def test_cockpit_pending_when_warehouse_unavailable(self) -> None:
        cockpit = build_cockpit({}, TODAY)
        self.assertEqual(len(cockpit["kpis"]), 6)
        self.assertTrue(all(item["pending"] for item in cockpit["kpis"]))
        self.assertFalse(cockpit["sync"]["available"])
        self.assertEqual(cockpit["todo"], [])
        self.assertEqual(cockpit["exception_total"], 0)

    def test_sales_kpi_never_fakes_a_number(self) -> None:
        cockpit = build_cockpit(empty_data(), TODAY)
        sales = next(item for item in cockpit["kpis"] if item["key"] == "sales_30d")
        self.assertTrue(sales["pending"])
        self.assertIn("汇率", sales["foot"])


# ---------------------------------------------------------------------------
# 指标：边界日期
# ---------------------------------------------------------------------------


class BoundaryTests(unittest.TestCase):
    def test_seven_day_window_includes_today_minus_six(self) -> None:
        data = empty_data()
        data["shipments_window"] = [
            shipment(po="edge-in", created=TODAY - timedelta(days=6)),
            shipment(po="edge-out", created=TODAY - timedelta(days=7)),
        ]
        dashboard = build_purchase_dashboard(data, Filters(days=7), TODAY)
        self.assertEqual(kpi(dashboard, "collected_7d")["value"], 1)
        trend_days = [point["date"] for point in dashboard["trend"]["series"]]
        self.assertEqual(trend_days[0], TODAY - timedelta(days=6))
        self.assertEqual(trend_days[-1], TODAY)
        self.assertEqual(dashboard["trend"]["total"], 1)

    def test_previous_week_is_half_open(self) -> None:
        data = empty_data()
        data["shipments_window"] = [
            shipment(po="prev-edge", created=TODAY - timedelta(days=13)),
            shipment(po="too-old", created=TODAY - timedelta(days=14)),
        ]
        dashboard = build_purchase_dashboard(data, Filters(days=30), TODAY)
        # 上周区间 [today-13, today-6)，today-14 不计入
        self.assertIn("对比上周（1 份）", kpi(dashboard, "collected_7d")["foot"])
        self.assertEqual(kpi(dashboard, "collected_7d")["value"], 0)

    def test_week_over_week_arrows(self) -> None:
        data = empty_data()
        data["shipments_window"] = [
            shipment(po=f"now-{i}", created=TODAY - timedelta(days=1)) for i in range(10)
        ] + [
            shipment(po=f"prev-{i}", created=TODAY - timedelta(days=8)) for i in range(8)
        ]
        up = build_purchase_dashboard(data, Filters(days=30), TODAY)
        self.assertEqual(kpi(up, "collected_7d")["foot_lead"], "▲ 25%")
        self.assertEqual(kpi(up, "collected_7d")["foot_dir"], "up")

        data["shipments_window"] = [
            shipment(po=f"now-{i}", created=TODAY - timedelta(days=1)) for i in range(8)
        ] + [
            shipment(po=f"prev-{i}", created=TODAY - timedelta(days=8))
            for i in range(10)
        ]
        down = build_purchase_dashboard(data, Filters(days=30), TODAY)
        self.assertEqual(kpi(down, "collected_7d")["foot_lead"], "▼ 20%")
        self.assertEqual(kpi(down, "collected_7d")["foot_dir"], "down")

    def test_short_window_has_no_comparison(self) -> None:
        dashboard = build_purchase_dashboard(empty_data(), Filters(days=7), TODAY)
        self.assertIn("不足 14 天", kpi(dashboard, "collected_7d")["foot"])

    def test_stale_needs_input_boundary(self) -> None:
        data = empty_data()
        data["shipments_open"] = [
            shipment(po="d3", status="needs_input", created=TODAY - timedelta(days=3)),
            shipment(po="d2", status="needs_input", created=TODAY - timedelta(days=2)),
        ]
        dashboard = build_purchase_dashboard(data, Filters(), TODAY)
        self.assertEqual(kpi(dashboard, "needs_input")["value"], 2)
        self.assertIn("超 3 天未补 1 份", kpi(dashboard, "needs_input")["foot"])

    def test_deadline_boundaries(self) -> None:
        data = empty_data()
        data["ledger_active"] = [
            ledger(po="overdue", plan=TODAY - timedelta(days=1)),
            ledger(po="today", plan=TODAY),
            ledger(po="plus7", plan=TODAY + timedelta(days=7)),
            ledger(po="plus8", plan=TODAY + timedelta(days=8)),
            ledger(po="undated", plan=None),
        ]
        dashboard = build_purchase_dashboard(data, Filters(), TODAY)
        deadlines = dashboard["deadlines"]
        self.assertEqual(deadlines["overdue"], 1)
        self.assertEqual(deadlines["soon"], 2)  # 今天 + 7 天内（含第 7 天）
        self.assertEqual(deadlines["normal"], 1)
        self.assertEqual(deadlines["undated"], 1)
        self.assertEqual(deadlines["total"], 5)
        self.assertEqual(kpi(dashboard, "ledger_missing")["value"], 1)
        self.assertEqual(kpi(dashboard, "due_soon")["value"], 2)


# ---------------------------------------------------------------------------
# 指标：全异常与筛选
# ---------------------------------------------------------------------------


class ExceptionTests(unittest.TestCase):
    def build(self) -> dict[str, Any]:
        data = empty_data()
        data["missing_shipment"] = [
            {
                "group_name": "玖姿",
                "purchase_order_sn": "PO261201001",
                "item_count": 3,
                "inbound_qty": 500,
                "last_inbound_at": TODAY - timedelta(days=9),
            },
            {
                "group_name": "玖姿",
                "purchase_order_sn": "PO261202002",
                "item_count": 2,
                "inbound_qty": 300,
                "last_inbound_at": TODAY - timedelta(days=4),
            },
        ]
        data["shipments_open"] = [
            shipment(
                group="爱丽思",
                status="rejected",
                po="PO261206023",
                created=TODAY - timedelta(days=4),
                rejected_no_followup=True,
            )
        ]
        data["unlinked"] = [
            {
                "group_name": "欣轩",
                "purchase_order_sn": "PO261210012",
                "line_count": 5,
                "missing_sku_count": 5,
                "first_seen_at": TODAY - timedelta(days=9),
            },
            {
                "group_name": "鸿歌",
                "purchase_order_sn": "PO261210011",
                "line_count": 27,
                "missing_sku_count": 0,
                "first_seen_at": TODAY - timedelta(days=4),
            },
        ]
        data["over_shipment"] = [
            {
                "group_name": "燕华",
                "purchase_order_sn": "PO261208005",
                "po_overage_item_count": 1,
                "po_overage_qty": 1,
                "purchase_owner_name": "员工亿",
                "data_updated_at": TODAY,
            }
        ]
        data["ledger_active"] = [ledger(group="爱丽思", po="PO261206023", owner="员工四")]
        return data

    def test_all_four_categories_present_and_ranked(self) -> None:
        dashboard = build_purchase_dashboard(self.build(), Filters(), TODAY)
        labels = [row["status_label"] for row in dashboard["exceptions"]]
        self.assertEqual(labels[0], "货到没发单")
        self.assertIn("被拒没下文", labels)
        self.assertIn("形态不合规", labels)
        self.assertIn("挂不上明细", labels)
        self.assertEqual(labels[-1], "待核对")
        self.assertEqual(dashboard["counts"]["missing_shipment_orders"], 2)
        self.assertEqual(dashboard["counts"]["missing_shipment_groups"], 1)

    def test_missing_shipment_rows_merge_per_group(self) -> None:
        dashboard = build_purchase_dashboard(self.build(), Filters(), TODAY)
        first = dashboard["exceptions"][0]
        self.assertEqual(first["group"], "玖姿")
        self.assertEqual(first["po"], "PO261201001 等 2 单")
        self.assertEqual(first["duration_days"], 9)

    def test_rejected_row_uses_ledger_owner(self) -> None:
        dashboard = build_purchase_dashboard(self.build(), Filters(), TODAY)
        rejected = next(
            row for row in dashboard["exceptions"] if row["status_label"] == "被拒没下文"
        )
        self.assertEqual(rejected["assignee"], "员工四")

    def test_status_filter_only_affects_trend_and_groups(self) -> None:
        data = empty_data()
        data["shipments_window"] = [
            shipment(group="华盈协", status="accepted"),
            shipment(group="华盈协", status="accepted"),
            shipment(group="燕华", status="rejected"),
        ]
        filters = Filters(status="rejected", days=30)
        dashboard = build_purchase_dashboard(data, filters, TODAY)
        self.assertEqual(kpi(dashboard, "collected_7d")["value"], 2)  # KPI 不受状态影响
        self.assertEqual(dashboard["trend"]["total"], 1)
        self.assertEqual(
            dashboard["top_groups"], [{"group": "燕华", "count": 1, "missing": False}]
        )

    def test_group_filter_narrows_everything(self) -> None:
        data = empty_data()
        data["shipments_window"] = [
            shipment(group="华盈协"),
            shipment(group="燕华"),
            shipment(group="燕华"),
        ]
        data["ledger_active"] = [ledger(group="华盈协"), ledger(group="燕华", po="PO2")]
        dashboard = build_purchase_dashboard(data, Filters(group="燕华"), TODAY)
        self.assertEqual(dashboard["trend"]["total"], 2)
        self.assertEqual([row["group"] for row in dashboard["top_groups"]], ["燕华"])
        self.assertEqual(dashboard["status_dist"]["total"], 1)

    def test_missing_group_added_to_top8_with_red_stub(self) -> None:
        data = empty_data()
        data["shipments_window"] = [shipment(group="华盈协", po="PO1")]
        data["missing_shipment"] = [
            {
                "group_name": "致艺",
                "purchase_order_sn": "PO9",
                "item_count": 1,
                "inbound_qty": 100,
                "last_inbound_at": TODAY,
            }
        ]
        dashboard = build_purchase_dashboard(data, Filters(), TODAY)
        self.assertEqual(
            dashboard["top_groups"],
            [
                {"group": "华盈协", "count": 1, "missing": False},
                {"group": "致艺", "count": 0, "missing": True},
            ],
        )

    def test_fill_rate_levels(self) -> None:
        data = empty_data()
        data["ledger_active"] = (
            [ledger(group="刚好75", po=f"a{i}", plan=TODAY + timedelta(days=i)) for i in range(3)]
            + [ledger(group="刚好75", po="a-miss", plan=None)]
            + [ledger(group="74", po=f"b{i}", plan=TODAY) for i in range(37)]
            + [ledger(group="74", po=f"b-miss{i}", plan=None) for i in range(13)]
        )
        rates = {row["group"]: row for row in build_purchase_dashboard(
            data, Filters(), TODAY
        )["fill_rates"]}
        self.assertEqual(rates["刚好75"]["rate"], 75)
        self.assertEqual(rates["刚好75"]["level"], "good")
        self.assertEqual(rates["74"]["rate"], 74)
        self.assertEqual(rates["74"]["level"], "warn")

    def test_donut_keeps_blank_last_and_grey(self) -> None:
        data = empty_data()
        data["ledger_active"] = (
            [ledger(po=f"p{i}", status="生产中") for i in range(4)]
            + [ledger(po=f"b{i}", status="备料") for i in range(3)]
            + [ledger(po=f"t{i}", status="待检") for i in range(2)]
            + [ledger(po="blank", status="") for _ in range(5)]
        )
        dist = build_purchase_dashboard(data, Filters(), TODAY)["status_dist"]
        self.assertEqual(dist["total"], 14)
        self.assertEqual(dist["items"][-1]["label"], "未填")
        self.assertEqual(dist["items"][-1]["color"], "#9aa6b8")
        self.assertLessEqual(len(dist["items"]), 4)

    def test_donut_keeps_other_when_four_or_more_categories(self) -> None:
        # N2 回归：生产中5 / 备料4 / 待检3 / 已完成2 / 已取消1 / 未填6
        # 旧实现 `items[:3]` 会把「其他」切掉，图例合计 18、占比 90%。
        data = empty_data()
        data["ledger_active"] = (
            [ledger(po=f"a{i}", status="生产中") for i in range(5)]
            + [ledger(po=f"b{i}", status="备料") for i in range(4)]
            + [ledger(po=f"c{i}", status="待检") for i in range(3)]
            + [ledger(po=f"d{i}", status="已完成") for i in range(2)]
            + [ledger(po=f"e{i}", status="已取消") for i in range(1)]
            + [ledger(po=f"f{i}", status="") for i in range(6)]
        )
        dist = build_purchase_dashboard(data, Filters(), TODAY)["status_dist"]
        labels = [item["label"] for item in dist["items"]]
        self.assertEqual(dist["total"], 21)
        self.assertEqual(labels[:3], ["生产中", "备料", "待检"])
        self.assertIn("其他", labels)
        self.assertEqual(labels[-1], "未填")
        self.assertLessEqual(len(dist["items"]), 5)
        self.assertEqual(sum(item["count"] for item in dist["items"]), dist["total"])
        other = next(item for item in dist["items"] if item["label"] == "其他")
        self.assertEqual(other["count"], 3)  # 已完成 2 + 已取消 1
        self.assertEqual(dist["items"][-1]["count"], 6)

    def test_group_options_exclude_placeholder(self) -> None:
        data = empty_data()
        data["shipments_window"] = [
            shipment(group="华盈协"),
            shipment(group="未登记供应商群"),
        ]
        dashboard = build_purchase_dashboard(data, Filters(), TODAY)
        self.assertEqual(dashboard["groups"], ["华盈协"])


# ---------------------------------------------------------------------------
# 图表
# ---------------------------------------------------------------------------


class ChartTests(unittest.TestCase):
    def test_empty_charts_say_so_instead_of_drawing(self) -> None:
        self.assertIn("这段时间没有收单记录", charts.area_line_chart([]))
        self.assertIn("这段时间没有收单记录", charts.group_bar_chart([]))
        self.assertIn("没有在产单", charts.fill_rate_chart([]))
        self.assertIn("暂无在产单", charts.donut_chart([], total=0))
        for svg in (
            charts.area_line_chart([]),
            charts.group_bar_chart([]),
            charts.fill_rate_chart([]),
            charts.donut_chart([], total=0),
        ):
            self.assertNotIn("<path d=\"M", svg)

    def test_zero_filled_series_is_treated_as_empty(self) -> None:
        series = [{"date": TODAY - timedelta(days=i), "count": 0} for i in range(7)]
        self.assertIn("没有收单记录", charts.area_line_chart(series))

    def test_chart_text_is_escaped(self) -> None:
        svg = charts.group_bar_chart(
            [{"group": "<script>alert(1)</script>", "count": 3}]
        )
        self.assertNotIn("<script", svg)
        self.assertIn("&lt;script&gt;", svg)
        donut = charts.donut_chart(
            [{"label": "<b>x</b>", "count": 1, "color": "#257de0"}], total=1
        )
        self.assertNotIn("<b>x</b>", donut)

    def test_charts_have_no_external_references(self) -> None:
        svg = charts.area_line_chart(
            [{"date": TODAY, "count": 3}], label_format=lambda value: "12-10"
        )
        for needle in ("http://", "https://", "<image", "xlink:href"):
            self.assertNotIn(needle, svg)

    def test_donut_segments_sum_to_total(self) -> None:
        items = [
            {"label": "生产中", "count": 6, "color": "#257de0"},
            {"label": "备料", "count": 4, "color": "#00b894"},
        ]
        svg = charts.donut_chart(items, total=10)
        self.assertEqual(svg.count("<circle"), 3)  # 底环 + 2 段
        self.assertIn("10", svg)

    def test_donut_legend_covers_every_arc(self) -> None:
        # N2 图表层回归：指标层给出 5 段（前 3 + 其他 + 未填），图例必须逐段
        # 渲染；旧实现只取 4 项，「未填」有弧无图例、合计 15 ≠ 21。
        items = [
            {"label": "生产中", "count": 5, "color": "#257de0"},
            {"label": "备料", "count": 4, "color": "#00b894"},
            {"label": "待检", "count": 3, "color": "#f0a020"},
            {"label": "其他", "count": 3, "color": "#8e6fd8"},
            {"label": "未填", "count": 6, "color": "#9aa6b8"},
        ]
        svg = charts.donut_chart(items, total=21)
        rows = re.findall(
            r'<text x="218" y="\d+" font-size="12" fill="#3c4b63">([^<]*?) (\d+)</text>',
            svg,
        )
        self.assertEqual([label for label, _ in rows], [item["label"] for item in items])
        self.assertEqual(sum(int(count) for _, count in rows), 21)
        self.assertEqual(svg.count('<rect x="200"'), len(items))
        # 环图本身仍是 5 段弧 + 底环，图例与弧段一一对应。
        self.assertEqual(svg.count("<circle"), len(items) + 1)


# ---------------------------------------------------------------------------
# 页面渲染
# ---------------------------------------------------------------------------


class RenderTests(unittest.TestCase):
    def dashboard(self, data: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
        return build_purchase_dashboard(
            data if data is not None else sample_purchase_data(Filters(), TODAY)[0],
            Filters(),
            TODAY,
        )

    def test_purchase_page_contains_all_blocks(self) -> None:
        body = views.render_purchase(
            user={"name": "测试"},
            dashboard=self.dashboard(),
            errors=[],
            now=datetime(2026, 12, 10, 15, 0, tzinfo=SHANGHAI),
        )
        for needle in (
            "采购履约",
            "每日收单趋势",
            "按群收单",
            "按群填写率",
            "生产状态分布",
            "临期与超期",
            "异常清单",
            "近7天收单",
            "台账日期未填",
        ):
            self.assertIn(needle, body)

    def test_purchase_page_escapes_data(self) -> None:
        data = empty_data()
        data["shipments_window"] = [
            shipment(group="<img src=x onerror=alert(1)>", po="<script>x</script>")
        ]
        data["missing_shipment"] = [
            {
                "group_name": "<img src=x onerror=alert(1)>",
                "purchase_order_sn": "<svg onload=alert(1)>",
                "item_count": 1,
                "inbound_qty": 1,
                "last_inbound_at": TODAY,
            }
        ]
        body = views.render_purchase(
            user={"name": "<b>我</b>"},
            dashboard=self.dashboard(data),
            errors=[],
            now=datetime(2026, 12, 10, 15, 0, tzinfo=SHANGHAI),
        )
        self.assertNotIn("<img src=x", body)
        self.assertNotIn("<svg onload", body)
        self.assertNotIn("<script>x</script>", body)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", body)

    def test_purchase_nav_only_links_allowed_dashboards(self) -> None:
        # N4：导航必须收到 allowed，否则未授权域会被渲染成可点链接。
        permitted = views.render_purchase(
            user={"name": "测试"},
            dashboard=self.dashboard(),
            errors=[],
            now=datetime(2026, 12, 10, 15, 0, tzinfo=SHANGHAI),
            allowed={"purchase-fulfillment"},
        )
        self.assertIn('href="/feishu/dashboard/purchase-fulfillment"', permitted)

        denied = views.render_purchase(
            user={"name": "测试"},
            dashboard=self.dashboard(),
            errors=[],
            now=datetime(2026, 12, 10, 15, 0, tzinfo=SHANGHAI),
            allowed=set(),
        )
        self.assertNotIn('href="/feishu/dashboard/purchase-fulfillment"', denied)
        self.assertIn('<span class="off">采购履约</span>', denied)

    def test_pages_have_no_external_resources(self) -> None:
        body = views.render_purchase(
            user={"name": "测试"},
            dashboard=self.dashboard(),
            errors=[],
            now=datetime(2026, 12, 10, 15, 0, tzinfo=SHANGHAI),
        )
        for needle in ('<link', '@import', 'src="http', 'src="//', "cdn."):
            self.assertNotIn(needle, body)
        self.assertNotIn("<script", body)  # 看板不需要任何脚本

    def test_cockpit_marks_offline_domains(self) -> None:
        data = sample_purchase_data(Filters(), TODAY)[0]
        body = views.render_cockpit(
            user={"name": "测试"},
            cockpit=build_cockpit(data, TODAY),
            errors=[],
            dashboards=[],
            now=datetime(2026, 12, 10, 15, 0, tzinfo=SHANGHAI),
        )
        self.assertIn("今天要处理的", body)
        self.assertIn("数据已接入", body)
        self.assertEqual(body.count("即将上线"), sum(1 for d in DOMAINS if not d.online))
        self.assertIn("/feishu/dashboard/purchase-fulfillment", body)

    def test_cockpit_renders_errors_as_alert(self) -> None:
        body = views.render_cockpit(
            user={"name": "测试"},
            cockpit=None,
            errors=["送货单暂不可用：数仓视图尚未发布"],
            dashboards=[],
            now=datetime(2026, 12, 10, 15, 0, tzinfo=SHANGHAI),
        )
        self.assertIn("数据暂不可用", body)
        self.assertIn("数仓视图尚未发布", body)
        self.assertIn("当前账号还没有已上线看板的权限", body)

    def test_domain_card_hides_entry_without_permission(self) -> None:
        data = sample_purchase_data(Filters(), TODAY)[0]
        body = views.render_cockpit(
            user={"name": "测试"},
            cockpit=build_cockpit(data, TODAY),
            errors=[],
            dashboards=[],
            now=datetime(2026, 12, 10, 15, 0, tzinfo=SHANGHAI),
            allowed=set(),
        )
        self.assertIn("暂无权限", body)
        self.assertNotIn("/feishu/dashboard/purchase-fulfillment", body)


# ---------------------------------------------------------------------------
# 取数与缓存
# ---------------------------------------------------------------------------


class WarehouseSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_cache()

    def tearDown(self) -> None:
        clear_cache()

    def test_direct_settings_keep_warehouse_off(self) -> None:
        self.assertFalse(settings().warehouse_enabled)

    def test_sample_data_never_touches_database(self) -> None:
        with patch.object(
            purchase_data, "query", side_effect=AssertionError("不许连库")
        ):
            data, errors = purchase_data.load_purchase(
                Filters(), today=TODAY, sample=True
            )
        self.assertEqual(errors, [])
        self.assertEqual(set(data), set(DATASET_NAMES))

    def test_failed_dataset_returns_reason_and_skips_cache(self) -> None:
        with patch.object(
            purchase_data,
            "query",
            side_effect=WarehouseUnavailable("数仓视图尚未发布"),
        ):
            data, errors = purchase_data.load_purchase(
                Filters(), today=TODAY, refresh=True
            )
        self.assertEqual(data, {})
        self.assertEqual(len(errors), len(DATASET_NAMES))
        self.assertTrue(all("暂不可用" in item for item in errors))
        self.assertEqual(cache_size(), 0)

    def test_window_bounds_are_shanghai_midnight(self) -> None:
        start, end = purchase_data.window_bounds(TODAY, 7)
        self.assertEqual(start, datetime(2026, 12, 4, tzinfo=SHANGHAI))
        self.assertEqual(end, datetime(2026, 12, 11, tzinfo=SHANGHAI))

    def test_cache_hits_and_expires(self) -> None:
        calls: list[int] = []
        clock = {"now": 0.0}

        def loader() -> str:
            calls.append(1)
            return "payload"

        def fake_clock() -> float:
            return clock["now"]

        key = "test|hit"
        self.assertEqual(cached(key, loader, ttl=10, clock=fake_clock), "payload")
        clock["now"] = 9.0
        self.assertEqual(cached(key, loader, ttl=10, clock=fake_clock), "payload")
        self.assertEqual(len(calls), 1)
        clock["now"] = 11.0
        self.assertEqual(cached(key, loader, ttl=10, clock=fake_clock), "payload")
        self.assertEqual(len(calls), 2)

    def test_failed_loader_is_not_cached(self) -> None:
        def broken() -> str:
            raise WarehouseUnavailable("boom")

        key = "test|broken"
        with self.assertRaises(WarehouseUnavailable):
            cached(key, broken)
        self.assertEqual(cache_size(), 0)

    def test_cache_key_ignores_in_memory_filters(self) -> None:
        # N3：group / status 只做内存过滤，SQL 只按天数取数，不能进缓存 key。
        a = Filters(group="华盈协", days=7, status="rejected")
        b = Filters(group="另一群", days=7, status="all")
        self.assertEqual(a.cache_params(), b.cache_params())
        key = purchase_data.cache_key("purchase:2026-12-10", a.cache_params())
        self.assertNotIn("华盈协", key)
        self.assertNotIn("rejected", key)

    def test_cache_purges_expired_entries_on_miss(self) -> None:
        clock = {"now": 0.0}
        for index in range(3):
            cached(f"test|old{index}", lambda i=index: i, ttl=10, clock=lambda: clock["now"])
        self.assertEqual(cache_size(), 3)
        clock["now"] = 20.0
        cached("test|fresh", lambda: "v", ttl=10, clock=lambda: clock["now"])
        self.assertEqual(cache_size(), 1)

    def test_cache_is_capped(self) -> None:
        for index in range(5):
            cached(f"test|cap{index}", lambda i=index: i, max_entries=2)
        self.assertEqual(cache_size(), 2)
        # 保留的是最新的两条
        self.assertEqual(cached("test|cap4", lambda: "reloaded", max_entries=2), 4)

    def test_discard_removes_single_key(self) -> None:
        cached("test|keep", lambda: 1)
        cached("test|drop", lambda: 2)
        discard("test|drop")
        self.assertEqual(cache_size(), 1)


# ---------------------------------------------------------------------------
# 应用层：权限、路由、开发开关
# ---------------------------------------------------------------------------


class DevSwitchTests(unittest.TestCase):
    """开发开关的三层判据：双开关成对 + 回环对端 + **Host 头是本机**。

    第三层是真正的安全边界：生产 Caddy 反代到 127.0.0.1 后，``request.remote`` 与
    ``settings.host`` 恒为 127.0.0.1，只有 Host 头能区分「本机浏览器」与「公网访问」。
    """

    def request(self, remote: str, host: str | None = "127.0.0.1:8099") -> Any:
        """模拟 ``web.Request`` 的最小面：只提供对端地址与**原始 Host 头**。

        ``host=None`` 表示请求里根本没有 Host 头（HTTP/1.0），此时不能回退到
        ``request.host`` 的 socket 地址。
        """
        headers = {} if host is None else {"Host": host}
        return SimpleNamespace(remote=remote, headers=headers)

    def test_dev_preview_requires_flag_and_loopback(self) -> None:
        on = settings(dev_no_auth=True, dev_sample_data=True)
        self.assertTrue(_dev_preview_allowed(on, self.request("127.0.0.1")))
        self.assertFalse(_dev_preview_allowed(on, self.request("10.0.0.5")))
        self.assertFalse(_dev_preview_allowed(settings(), self.request("127.0.0.1")))
        self.assertFalse(
            _dev_preview_allowed(
                settings(dev_no_auth=True, dev_sample_data=True, host="0.0.0.0"),
                self.request("127.0.0.1"),
            )
        )

    def test_dev_preview_rejects_public_host_header(self) -> None:
        # 生产拓扑：绑定 127.0.0.1、对端 127.0.0.1（Caddy 反代），只有 Host 头不同。
        on = settings(dev_no_auth=True, dev_sample_data=True, host="127.0.0.1")
        self.assertFalse(
            _dev_preview_allowed(on, self.request("127.0.0.1", "bi.example.com"))
        )
        self.assertFalse(
            _dev_preview_allowed(on, self.request("127.0.0.1", "bi.example.com:443"))
        )
        self.assertFalse(_dev_preview_allowed(on, self.request("127.0.0.1", "")))
        self.assertTrue(
            _dev_preview_allowed(on, self.request("127.0.0.1", "localhost:8099"))
        )
        self.assertTrue(_dev_preview_allowed(on, self.request("::1", "[::1]:8099")))

    def test_dev_preview_rejects_missing_host_header(self) -> None:
        # R1：HTTP/1.0 可以不带 Host。aiohttp 的 request.host 会回退到 socket
        # 地址（Caddy 反代后就是 127.0.0.1），所以缺 Host 头必须直接拒绝。
        on = settings(dev_no_auth=True, dev_sample_data=True, host="127.0.0.1")
        self.assertFalse(_dev_preview_allowed(on, self.request("127.0.0.1", None)))
        self.assertFalse(_dev_preview_allowed(on, self.request("127.0.0.1", "")))
        self.assertFalse(_dev_preview_allowed(on, self.request("127.0.0.1", "   ")))

    def test_dev_preview_rejects_malformed_host_header(self) -> None:
        # R2：严格 host[:port]。下面每一条在旧实现里都会被宽松切分成 127.0.0.1。
        on = settings(dev_no_auth=True, dev_sample_data=True, host="127.0.0.1")
        malformed = (
            "127.0.0.1:80@evil.com",   # userinfo
            "127.0.0.1:8099:1",        # 多冒号
            "127.0.0.1:abc",           # 端口非数字
            "127.0.0.1:0",             # 端口越界
            "127.0.0.1:65536",         # 端口越界
            "127.0.0.1:8099evil.com",  # 端口后跟垃圾
            " 127.0.0.1",              # 前导空白
            "127.0.0.1 ",              # 尾随空白
            "localhost.evil.com",      # 只是前缀相同
            "127.0.0.1.evil.com",      # 只是前缀相同
            "127.0.0.1.",              # 尾点
            "::1",                     # 裸 IPv6 无方括号
            "[::1",                    # 方括号未闭合
            "[::1]:8099:1",            # 方括号后多冒号
            "[fe80::1]:8099",          # 非回环 IPv6
            "evil.com@127.0.0.1",      # userinfo（反向写法）
            "127.0.0.1\t",             # 控制字符
        )
        for host in malformed:
            with self.subTest(host=host):
                self.assertFalse(
                    _dev_preview_allowed(on, self.request("127.0.0.1", host))
                )

    def test_dev_preview_accepts_strict_loopback_forms(self) -> None:
        on = settings(dev_no_auth=True, dev_sample_data=True, host="127.0.0.1")
        for host in ("127.0.0.1", "127.0.0.1:8099", "localhost", "LOCALHOST:8099", "[::1]", "[::1]:8099"):
            with self.subTest(host=host):
                self.assertTrue(_dev_preview_allowed(on, self.request("127.0.0.1", host)))

    def test_dev_preview_needs_both_flags(self) -> None:
        for flags in ({"dev_no_auth": True}, {"dev_sample_data": True}):
            with self.subTest(flags=flags):
                self.assertFalse(
                    _dev_preview_allowed(settings(**flags), self.request("127.0.0.1"))
                )

    def test_settings_reject_unsafe_dev_combinations(self) -> None:
        with self.assertRaises(ValueError):
            settings(dev_no_auth=True, dev_sample_data=True, host="0.0.0.0").validate()
        # 双向成对：只有免登录（会拿真实数据免鉴权）或只有示例数据都不允许。
        with self.assertRaises(ValueError):
            settings(dev_no_auth=True).validate()
        with self.assertRaises(ValueError):
            settings(dev_sample_data=True).validate()
        settings(dev_no_auth=True, dev_sample_data=True).validate()


class AppRouteTests(unittest.IsolatedAsyncioTestCase):
    async def get(
        self, path: str, *, config: Settings | None = None
    ) -> tuple[int, str]:
        client = TestClient(TestServer(create_app(config or settings())))
        await client.start_server()
        try:
            response = await client.get(path, allow_redirects=False)
            return response.status, await response.text()
        finally:
            await client.close()

    def active_session(self, **overrides: Any) -> dict[str, Any]:
        return {
            "csrf": "csrf",
            "user": {
                "open_id": "ou_1",
                "name": "测试",
                "status": "active",
                "is_admin": False,
                **overrides,
            },
        }

    async def test_purchase_page_requires_permission(self) -> None:
        with patch("bi_bridge.app._session", return_value=self.active_session()), patch(
            "bi_bridge.app.get_allowed_dashboard", return_value=None
        ), patch("bi_bridge.app._load_warehouse", new=AsyncMock()) as loader:
            status, body = await self.get("/dashboard/purchase-fulfillment")
        self.assertEqual(status, 403)
        self.assertIn("采购履约看板的访问权限", body)
        loader.assert_not_called()

    async def test_purchase_page_renders_with_permission(self) -> None:
        sample = sample_purchase_data(Filters(), TODAY)[0]
        with patch("bi_bridge.app._session", return_value=self.active_session()), patch(
            "bi_bridge.app.get_allowed_dashboard",
            return_value={"dashboard_code": "purchase-fulfillment"},
        ), patch(
            "bi_bridge.app._load_warehouse", new=AsyncMock(return_value=(sample, []))
        ):
            status, body = await self.get(
                "/dashboard/purchase-fulfillment?days=7&status=accepted"
            )
        self.assertEqual(status, 200)
        self.assertIn("采购履约", body)
        self.assertIn("每日收单趋势", body)
        self.assertIn('value="7" selected', body)
        self.assertIn('value="accepted" selected', body)
        self.assertNotIn("<iframe", body)

    async def test_pending_user_is_forbidden(self) -> None:
        with patch(
            "bi_bridge.app._session",
            return_value={"csrf": "x", "user": {"open_id": "ou_1", "status": "pending"}},
        ):
            status, body = await self.get("/dashboard/purchase-fulfillment")
        self.assertEqual(status, 403)
        self.assertIn("尚未启用", body)

    async def test_native_path_is_not_metabase_viewer(self) -> None:
        sample = sample_purchase_data(Filters(), TODAY)[0]
        with patch("bi_bridge.app._session", return_value=self.active_session()), patch(
            "bi_bridge.app.get_allowed_dashboard",
            return_value={"dashboard_code": "purchase-fulfillment"},
        ) as allowed, patch(
            "bi_bridge.app._load_warehouse", new=AsyncMock(return_value=(sample, []))
        ):
            status, body = await self.get("/dashboard/purchase-fulfillment")
        self.assertEqual(status, 200)
        self.assertNotIn("dashboard-frame", body)
        # 走的是自建看板的权限校验，而不是 Metabase 嵌入
        allowed.assert_called_once_with("ou_1", "purchase-fulfillment")

    async def test_portal_without_permission_hides_entries(self) -> None:
        with patch("bi_bridge.app._session", return_value=self.active_session()), patch(
            "bi_bridge.app.list_user_dashboards", return_value=[]
        ):
            status, body = await self.get("/portal")
        self.assertEqual(status, 200)
        self.assertIn("当前账号还没有已上线看板的权限", body)
        self.assertNotIn("进入看板", body)

    async def test_portal_with_permission_shows_todo(self) -> None:
        sample = sample_purchase_data(Filters(), TODAY)[0]
        with patch("bi_bridge.app._session", return_value=self.active_session()), patch(
            "bi_bridge.app.list_user_dashboards",
            return_value=[
                {"dashboard_code": "purchase-fulfillment", "title": "采购履约", "description": ""}
            ],
        ), patch(
            "bi_bridge.app._load_warehouse", new=AsyncMock(return_value=(sample, []))
        ):
            status, body = await self.get("/portal")
        self.assertEqual(status, 200)
        self.assertIn("数据已接入", body)
        self.assertIn("今天要处理的", body)
        self.assertIn("进入看板", body)

    async def test_dev_preview_rejected_behind_proxy_host(self) -> None:
        """B1 回归：生产拓扑（绑定 127.0.0.1 + Caddy 反代）下，公网 Host 必须拒绝。

        ``settings.host`` 与 ``request.remote`` 都恒为 127.0.0.1，只有 Host 头能区分。
        """
        config = settings(
            dev_no_auth=True, dev_sample_data=True, warehouse_enabled=True
        )
        client = TestClient(TestServer(create_app(config)), headers={"Host": "bi.example.com"})
        await client.start_server()
        try:
            for path in ("/portal", "/dashboard/purchase-fulfillment"):
                response = await client.get(path, allow_redirects=False)
                self.assertEqual(response.status, 302, path)
                self.assertIn("/feishu/login", response.headers.get("Location", ""))
                body = await response.text()
                self.assertNotIn("本地预览模式", body)
        finally:
            await client.close()

    async def test_no_host_header_rejects_dev_preview(self) -> None:
        """R1 回归：HTTP/1.0 可以不带 Host 头。

        aiohttp 的 ``request.host`` 此时会回退到本地 socket 地址（127.0.0.1），
        若拿它做判据就会被误判成本机预览。这里用裸连接绕过 TestClient 自动补
        Host 的行为，断言仍然 302 到登录页。
        """
        config = settings(
            dev_no_auth=True, dev_sample_data=True, warehouse_enabled=True
        )
        server = TestServer(create_app(config))
        await server.start_server()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            try:
                writer.write(b"GET /portal HTTP/1.0\r\n\r\n")
                await writer.drain()
                head = await asyncio.wait_for(self._read_headers(reader), timeout=5)
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await server.close()
        status_line = head.split(b"\r\n", 1)[0]
        self.assertIn(b" 302 ", status_line)
        self.assertIn(b"/feishu/login", head)
        self.assertNotIn("本地预览模式".encode(), head)

    @staticmethod
    async def _read_headers(reader: asyncio.StreamReader) -> bytes:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = await reader.read(1024)
            if not chunk:
                break
            data += chunk
        return data

    async def test_purchase_nav_reads_allowed_when_second_domain_online(self) -> None:
        # N4：多域上线后导航只点亮用户确实有权限的域。
        from bi_bridge.domain_registry import DOMAINS as REAL_DOMAINS, Domain

        other = Domain(
            code="sales-analysis",
            title="销量分析",
            description="",
            entry="/feishu/dashboard/sales-analysis",
            icon="↗",
            accent="#f47230",
            online=True,
        )
        sample = sample_purchase_data(Filters(), TODAY)[0]
        with patch("bi_bridge.app._session", return_value=self.active_session()), patch(
            "bi_bridge.app.get_allowed_dashboard",
            return_value={"dashboard_code": "purchase-fulfillment"},
        ), patch("bi_bridge.app.DOMAINS", REAL_DOMAINS + (other,)), patch(
            "bi_bridge.views.DOMAINS", REAL_DOMAINS + (other,)
        ), patch(
            "bi_bridge.app.list_user_dashboards",
            return_value=[{"dashboard_code": "purchase-fulfillment"}],
        ), patch(
            "bi_bridge.app._load_warehouse", new=AsyncMock(return_value=(sample, []))
        ):
            status, body = await self.get("/dashboard/purchase-fulfillment")
        self.assertEqual(status, 200)
        self.assertIn('href="/feishu/dashboard/purchase-fulfillment"', body)
        self.assertIn('<span class="off">销量分析</span>', body)
        self.assertNotIn('href="/feishu/dashboard/sales-analysis"', body)

    async def test_dev_preview_renders_both_pages_without_login(self) -> None:
        config = settings(
            dev_no_auth=True,
            dev_sample_data=True,
            warehouse_enabled=True,
        )
        status, portal = await self.get("/portal", config=config)
        self.assertEqual(status, 200)
        self.assertIn("本地预览模式", portal)
        self.assertIn("示例数据", portal)
        self.assertIn("进入看板", portal)

        status, page = await self.get("/dashboard/purchase-fulfillment", config=config)
        self.assertEqual(status, 200)
        self.assertIn("每日收单趋势", page)
        self.assertIn("本地预览模式", page)


if __name__ == "__main__":
    unittest.main()
