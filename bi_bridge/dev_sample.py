"""仅本地预览用的示例数据（``BI_DEV_SAMPLE_DATA=1``）。

用途：在没有生产库连接的机器上把页面渲染出来做视觉验收。数据按日期确定性生成，
每次刷新结果一致；页面顶部会显示「本地预览 · 示例数据」横幅，不会被误当成生产数字。
"""

from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from .purchase_filters import Filters

SHANGHAI = ZoneInfo("Asia/Shanghai")

GROUPS = ("华盈协", "乐佳衣", "燕华", "鸿歌", "海缘", "玖姿", "爱丽思", "明仕达", "致艺", "欣轩")
# 收单量按群加权，让「按群收单 Top 8」有高低差，而不是十根一样长的条。
WEIGHTED_GROUPS = (
    "华盈协", "华盈协", "华盈协", "华盈协",
    "乐佳衣", "乐佳衣", "乐佳衣",
    "燕华", "燕华", "燕华",
    "鸿歌", "鸿歌",
    "海缘", "海缘",
    "玖姿", "爱丽思", "明仕达", "致艺", "欣轩",
)
# 台账「预计全部送出日期」的填写率档位，覆盖绿 / 黄 / 红三档便于视觉验收。
FILL_PROFILE = {
    "华盈协": 0.97,
    "乐佳衣": 0.92,
    "燕华": 0.85,
    "鸿歌": 0.70,
    "海缘": 0.55,
    "玖姿": 0.40,
    "爱丽思": 0.30,
    "明仕达": 0.62,
    "致艺": 0.15,
    "欣轩": 0.25,
}
STATUSES = ("生产中", "备料", "待检", "", "")


def _at(day: date, hour: int = 10, minute: int = 30) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=SHANGHAI)


def sample_purchase_data(
    filters: Filters, today: date
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    rng = random.Random(today.toordinal())
    synced = _at(today, 8, 32)

    window: list[dict[str, Any]] = []
    for offset in range(89, -1, -1):
        day = today - timedelta(days=offset)
        weekday = day.weekday()
        base = 3 if weekday >= 5 else 8
        count = base + rng.randint(0, 6)
        for index in range(count):
            group = WEIGHTED_GROUPS[(offset * 3 + index) % len(WEIGHTED_GROUPS)]
            roll = rng.random()
            status = "accepted"
            if roll > 0.94:
                status = "rejected"
            elif roll > 0.88:
                status = "needs_input"
            window.append(
                {
                    "supplier_shipment_id": f"sample-{offset}-{index}",
                    "purchase_order_sn": f"PO{day:%y%m%d}{index + 1:03d}",
                    "status": status,
                    "ship_date": day,
                    "shipped_qty": 120 + rng.randint(0, 900),
                    "item_count": 1 + rng.randint(0, 12),
                    "source_created_at": _at(day, 9 + index % 8, (index * 7) % 60),
                    "last_synced_at": synced,
                    "group_name": group,
                }
            )

    open_rows = []
    for index in range(9):
        day = today - timedelta(days=index % 6)
        open_rows.append(
            {
                "supplier_shipment_id": f"sample-open-{index}",
                "purchase_order_sn": f"PO{day:%y%m%d}{index + 1:03d}",
                "status": "needs_input",
                "ship_date": day,
                "source_created_at": _at(day, 11, index * 5),
                "last_synced_at": synced,
                "rejected_no_followup": False,
                "group_name": GROUPS[index % len(GROUPS)],
            }
        )
    for index in range(4):
        day = today - timedelta(days=index + 1)
        open_rows.append(
            {
                "supplier_shipment_id": f"sample-rejected-{index}",
                "purchase_order_sn": f"PO{day:%y%m%d}{index + 20:03d}",
                "status": "rejected",
                "ship_date": day,
                "source_created_at": _at(day, 15, index * 9),
                "last_synced_at": synced,
                "rejected_no_followup": True,
                "group_name": GROUPS[(index + 3) % len(GROUPS)],
            }
        )

    ledger = []
    for index in range(120):
        day = today - timedelta(days=index % 9)
        group = GROUPS[index % len(GROUPS)]
        offset = rng.choice([-6, -3, -1, 0, 2, 4, 6, 9, 12, 18, 25, 33, 40])
        plan = None if rng.random() > FILL_PROFILE[group] else today + timedelta(days=offset)
        ledger.append(
            {
                "purchase_order_sn": f"PO{day:%y%m%d}{index + 1:03d}",
                "group_name": group,
                "owner_name": ("员工二", "员工亿", "员工四", "")[index % 4],
                "production_status": STATUSES[index % len(STATUSES)],
                "plan_ship_date": plan,
                "supplier_note": "" if index % 7 == 0 else "已确认面料",
                "captured_at": synced,
            }
        )

    unlinked = [
        {
            "group_name": "鸿歌",
            "purchase_order_sn": f"PO{today:%y%m%d}011",
            "line_count": 27,
            "missing_sku_count": 0,
            "first_seen_at": today - timedelta(days=4),
            "link_statuses": ["unlinked_sku_not_in_po"],
        },
        {
            "group_name": "欣轩",
            "purchase_order_sn": f"PO{today:%y%m%d}012",
            "line_count": 5,
            "missing_sku_count": 5,
            "first_seen_at": today - timedelta(days=9),
            "link_statuses": ["unlinked_missing_sku"],
        },
    ]

    missing = [
        {
            "group_name": group,
            "purchase_order_sn": f"PO{(today - timedelta(days=days)):%y%m%d}00{index + 1}",
            "item_count": 2 + index,
            "inbound_qty": 300 + index * 120,
            "last_inbound_at": today - timedelta(days=days),
        }
        for index, (group, days) in enumerate(
            (("玖姿", 9), ("爱丽思", 7), ("明仕达", 6), ("璟裕", 4), ("欣轩", 3), ("海之广", 2), ("致艺", 1))
        )
    ]

    over = [
        {
            "group_name": "燕华",
            "purchase_order_sn": f"PO{(today - timedelta(days=2)):%y%m%d}005",
            "po_overage_item_count": 1,
            "po_overage_qty": 1,
            "purchase_owner_name": "员工亿",
            "data_updated_at": synced,
        }
    ]

    data: Mapping[str, list[dict[str, Any]]] = {
        "shipments_window": window,
        "shipments_open": open_rows,
        "ledger_active": ledger,
        "unlinked": unlinked,
        "missing_shipment": missing,
        "over_shipment": over,
        "logistics_overdue": [{"overdue_count": 12}],
        "listing_active": [{"listing_count": 144656}],
        "sync_health": [
            {
                "job_count": 21,
                "success_count": 21,
                "failed_count": 0,
                "last_finished_at": synced,
            }
        ],
    }
    return dict(data), []
