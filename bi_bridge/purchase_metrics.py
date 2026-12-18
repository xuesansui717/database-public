"""采购履约看板的指标计算：纯函数，只吃「已取到的行」和「今天」，不碰数据库与 HTTP。

输入行字段见 ``purchase_data`` 里的 SQL；这里对类型做宽松解析（date / datetime /
ISO 字符串都接受），便于单测用构造数据直接覆盖空数据、全异常、边界日期。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

from .purchase_filters import Filters

Rows = Sequence[Mapping[str, Any]]

STATUS_LABELS = {
    "accepted": "已收下",
    "needs_input": "待补资料",
    "rejected": "已拒收",
}

LEVEL_COLORS = {
    "good": "#00b894",
    "warn": "#f79009",
    "bad": "#f04438",
}

# 生产状态环图只用设计稿的三色 + 两级灰（前 3 名 + 其他 + 未填，最多 5 段）。
DONUT_COLORS = ("#257de0", "#00b894", "#f79009", "#c9d3e3")
DONUT_BLANK = "#9aa6b8"

PENDING = "待接"
# 取数失败时卡片副标题的统一说明：比重复「待接」更能说明原因，也不显示任何假 0。
PENDING_FOOT = "数据集暂不可用"


# ---------------------------------------------------------------------------
# 宽松取值
# ---------------------------------------------------------------------------


def _as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _as_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _rate(part: int, total: int) -> int:
    if total <= 0:
        return 0
    return int(round(100.0 * part / total))


def _rows(data: Mapping[str, Rows], name: str) -> Rows | None:
    """数据集不存在 = 取数失败（页面显示待接）；存在但为空 = 确实没有数据。"""
    return data.get(name)


def _matches(row: Mapping[str, Any], filters: Filters) -> bool:
    if not filters.group:
        return True
    return _text(row.get("group_name")) == filters.group


# ---------------------------------------------------------------------------
# 采购履约看板
# ---------------------------------------------------------------------------


def build_purchase_dashboard(
    data: Mapping[str, Rows],
    filters: Filters,
    today: date,
) -> dict[str, Any]:
    shipments_window = _rows(data, "shipments_window")
    shipments_open = _rows(data, "shipments_open")
    ledger = _rows(data, "ledger_active")
    unlinked = _rows(data, "unlinked")
    missing = _rows(data, "missing_shipment")
    over = _rows(data, "over_shipment")

    window = [row for row in (shipments_window or ()) if _matches(row, filters)]
    open_rows = [row for row in (shipments_open or ()) if _matches(row, filters)]
    ledger_rows = [row for row in (ledger or ()) if _matches(row, filters)]
    missing_rows = [row for row in (missing or ()) if _matches(row, filters)]
    unlinked_rows = [row for row in (unlinked or ()) if _matches(row, filters)]
    over_rows = [row for row in (over or ()) if _matches(row, filters)]

    accepted = [row for row in window if _text(row.get("status")) == "accepted"]
    rejected = [row for row in window if _text(row.get("status")) == "rejected"]
    needs_input = [row for row in open_rows if _text(row.get("status")) == "needs_input"]
    rejected_open = [
        row
        for row in open_rows
        if _text(row.get("status")) == "rejected" and row.get("rejected_no_followup")
    ]

    missing_groups = sorted(
        {_text(row.get("group_name")) or "未登记供应商群" for row in missing_rows}
    )
    overage_pos = {
        _text(row.get("purchase_order_sn")) for row in over_rows
    }

    # -- KPI 固定口径（状态筛选不改变 KPI，避免「选拒收后收单变 0」的误读）
    week_start = today - timedelta(days=6)
    prev_week_start = today - timedelta(days=13)
    last7 = [
        row
        for row in accepted
        if (_as_date(row.get("source_created_at")) or today) >= week_start
    ]
    prev7 = [
        row
        for row in accepted
        if prev_week_start
        <= (_as_date(row.get("source_created_at")) or today)
        < week_start
    ]
    last7_rejected = [
        row
        for row in rejected
        if (_as_date(row.get("source_created_at")) or today) >= week_start
    ]
    last7_needs_input = [
        row
        for row in needs_input
        if (_as_date(row.get("source_created_at")) or today) >= week_start
    ]
    stale_needs_input = [
        row
        for row in needs_input
        if (_as_date(row.get("source_created_at")) or today)
        <= today - timedelta(days=3)
    ]

    plan_dates = [_as_date(row.get("plan_ship_date")) for row in ledger_rows]
    ledger_filled = sum(1 for value in plan_dates if value is not None)
    ledger_missing = len(plan_dates) - ledger_filled
    overdue = sum(1 for value in plan_dates if value is not None and value < today)
    soon = sum(
        1
        for value in plan_dates
        if value is not None and today <= value <= today + timedelta(days=7)
    )
    normal = sum(
        1 for value in plan_dates if value is not None and value > today + timedelta(days=7)
    )
    undated = ledger_missing

    week_foot_text, week_foot_lead, week_foot_dir = _week_foot(
        len(last7), len(prev7), filters.days
    )
    # 数据集缺失（取数失败）时显示「待接」，不能把取不到数据画成业务归零。
    window_pending = shipments_window is None
    open_pending = shipments_open is None
    missing_pending = missing is None
    kpis = [
        _kpi(
            "collected_7d",
            "近7天收单",
            len(last7),
            unit="份",
            foot=week_foot_text if not window_pending else PENDING_FOOT,
            foot_lead=week_foot_lead,
            foot_dir=week_foot_dir,
            pending=window_pending,
        ),
        _kpi(
            "rejected_7d",
            "近7天拒收",
            len(last7_rejected),
            unit="份",
            foot=PENDING_FOOT if window_pending else f"同期待补 {len(last7_needs_input)} 份",
            level="normal" if window_pending else ("warn" if last7_rejected else "normal"),
            pending=window_pending,
        ),
        _kpi(
            "needs_input",
            "待补滞留",
            len(needs_input),
            unit="份",
            foot=PENDING_FOOT if open_pending else f"超 3 天未补 {len(stale_needs_input)} 份",
            level="normal" if open_pending else ("warn" if needs_input else "normal"),
            pending=open_pending,
        ),
        _kpi(
            "missing_shipment_groups",
            "货到没发单的群",
            len(missing_groups),
            unit="个",
            foot=PENDING_FOOT if missing_pending else "入库有货、无送货单",
            level="normal" if missing_pending else ("bad" if missing_groups else "normal"),
            pending=missing_pending,
        ),
        _kpi(
            "ledger_missing",
            "台账日期未填",
            ledger_missing,
            unit="单",
            foot=(
                f"{len({_text(r.get('group_name')) for r in ledger_rows if _as_date(r.get('plan_ship_date')) is None})} 个群"
                f" · 已填率 {_rate(ledger_filled, len(plan_dates))}%"
            )
            if ledger is not None
            else PENDING_FOOT,
            level="warn" if ledger_missing else "normal",
            pending=ledger is None,
        ),
        _kpi(
            "due_soon",
            "7 天内临期",
            soon,
            unit="单",
            foot=(
                f"预计送出 ≤ {(today + timedelta(days=7)).isoformat()}"
                if ledger is not None
                else PENDING_FOOT
            ),
            level="warn" if soon else "normal",
            pending=ledger is None,
        ),
    ]

    return {
        "filters": filters,
        "today": today,
        "groups": _group_options(data),
        "kpis": kpis,
        "trend": _trend(window, filters, today, pending=window_pending),
        "top_groups": _top_groups(window, filters, missing_groups),
        "fill_rates": _fill_rates(ledger_rows),
        "status_dist": _status_dist(ledger_rows),
        "deadlines": {
            "overdue": overdue,
            "soon": soon,
            "normal": normal,
            "undated": undated,
            "total": len(ledger_rows),
            "available": ledger is not None,
        },
        "exceptions": _exceptions(
            missing_rows=missing_rows,
            rejected_rows=rejected_open,
            unlinked_rows=unlinked_rows,
            over_rows=over_rows,
            ledger_rows=ledger_rows,
            today=today,
        ),
        "counts": {
            "missing_shipment_groups": len(missing_groups),
            "missing_shipment_orders": len(missing_rows),
            "ledger_missing": ledger_missing,
            "ledger_total": len(ledger_rows),
            "needs_input": len(needs_input),
            "over_shipment_orders": len(overage_pos),
            "unlinked_orders": len(unlinked_rows),
        },
        "data_updated_at": _data_updated_at(data),
        "available": {
            "shipments": shipments_window is not None,
            "ledger": ledger is not None,
            "exceptions": unlinked is not None,
            "missing_shipment": missing is not None,
        },
    }


def _kpi(
    key: str,
    label: str,
    value: int,
    *,
    unit: str,
    foot: str,
    level: str = "normal",
    pending: bool = False,
    foot_lead: str = "",
    foot_dir: str = "",
) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "value": value,
        "unit": unit,
        "foot": foot,
        "foot_lead": foot_lead,
        "foot_dir": foot_dir,
        "level": level,
        "pending": pending,
    }


def _week_foot(current: int, previous: int, days: int) -> tuple[str, str, str]:
    """返回 ``(整段说明, 前半段高亮文本, up/down)``。"""
    if days < 14:
        return "时间范围不足 14 天，无上周可比数据", "", ""
    if previous <= 0:
        return f"上周同期 {previous} 份 · 无法计算环比", "", ""
    change = (current - previous) * 100.0 / previous
    lead = f"{'▲' if change >= 0 else '▼'} {abs(change):.0f}%"
    return f"{lead} 对比上周（{previous} 份）", lead, "up" if change >= 0 else "down"


def _trend(
    window: Rows, filters: Filters, today: date, *, pending: bool = False
) -> dict[str, Any]:
    wanted = set(filters.statuses)
    counts: Counter[date] = Counter()
    for row in window:
        if _text(row.get("status")) not in wanted:
            continue
        day = _as_date(row.get("source_created_at"))
        if day is not None:
            counts[day] += 1
    if pending:
        # 数据集缺失 = 取数失败，交给页面显示「待接」，不要画一条全 0 的假曲线。
        return {
            "series": [],
            "total": 0,
            "max": 0,
            "status_label": filters.status_label,
            "pending": True,
        }
    start = today - timedelta(days=filters.days - 1)
    series = [
        {"date": start + timedelta(days=offset), "count": counts[start + timedelta(days=offset)]}
        for offset in range(filters.days)
    ]
    total = sum(point["count"] for point in series)
    return {
        "series": series,
        "total": total,
        "max": max((point["count"] for point in series), default=0),
        "status_label": filters.status_label,
        "pending": False,
    }


def _top_groups(
    window: Rows,
    filters: Filters,
    missing_groups: Sequence[str],
    limit: int = 8,
) -> list[dict[str, Any]]:
    wanted = set(filters.statuses)
    counts: Counter[str] = Counter()
    for row in window:
        if _text(row.get("status")) not in wanted:
            continue
        counts[_text(row.get("group_name")) or "未登记供应商群"] += 1
    missing_set = set(missing_groups)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    rows = [
        {"group": name, "count": count, "missing": name in missing_set}
        for name, count in ranked[:limit]
    ]
    present = {row["group"] for row in rows}
    for name in missing_groups:
        if len(rows) >= limit:
            break
        if name not in present:
            rows.append({"group": name, "count": 0, "missing": True})
    rows.sort(key=lambda row: (-row["count"], row["group"]))
    return rows


def _fill_rates(ledger_rows: Rows, limit: int = 6) -> list[dict[str, Any]]:
    buckets: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for row in ledger_rows:
        name = _text(row.get("group_name")) or "未登记供应商群"
        if _as_date(row.get("plan_ship_date")) is None:
            buckets[name][1] += 1
        else:
            buckets[name][0] += 1
    items = []
    for name, (filled, missing) in buckets.items():
        total = filled + missing
        rate = _rate(filled, total)
        items.append(
            {
                "group": name,
                "filled": filled,
                "missing": missing,
                "total": total,
                "rate": rate,
                "level": "good" if rate >= 75 else "warn" if rate >= 45 else "bad",
            }
        )
    items.sort(key=lambda item: (-item["total"], item["group"]))
    items = items[:limit]
    items.sort(key=lambda item: (-item["rate"], -item["total"], item["group"]))
    return items


def _status_dist(ledger_rows: Rows) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    for row in ledger_rows:
        label = _text(row.get("production_status")) or "未填"
        counts[label] += 1
    total = sum(counts.values())
    items: list[dict[str, Any]] = []
    blank = counts.pop("未填", 0)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    head, rest = ranked[:3], ranked[3:]
    for index, (label, count) in enumerate(head):
        items.append(
            {
                "label": label,
                "count": count,
                "percent": _rate(count, total),
                "color": DONUT_COLORS[index],
            }
        )
    if rest:
        other = sum(count for _, count in rest)
        items.append(
            {
                "label": "其他",
                "count": other,
                "percent": _rate(other, total),
                "color": DONUT_COLORS[3],
            }
        )
    if blank:
        # 「未填」是异常态，固定灰色并排最后，不占用前三的分类颜色。
        # 保留「其他」：items 最多是「前三 + 其他」，截到 4 位再加「未填」，
        # 否则 4 类以上时会把刚合并出的「其他」切掉、图例合计对不上总数。
        items = items[:4]
        items.append(
            {
                "label": "未填",
                "count": blank,
                "percent": _rate(blank, total),
                "color": DONUT_BLANK,
            }
        )
    return {"total": total, "items": items}


_ISSUE_PRIORITY = {"bad": 0, "warn": 1, "info": 2}


def _exceptions(
    *,
    missing_rows: Rows,
    rejected_rows: Rows,
    unlinked_rows: Rows,
    over_rows: Rows,
    ledger_rows: Rows,
    today: date,
) -> list[dict[str, Any]]:
    owners = {
        _text(row.get("purchase_order_sn")): _text(row.get("owner_name"))
        for row in ledger_rows
        if _text(row.get("purchase_order_sn"))
    }
    items: list[dict[str, Any]] = []

    # 1) 货到没发单：按群汇总（同一群多张采购单合成一行）
    by_group: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in missing_rows:
        by_group[_text(row.get("group_name")) or "未登记供应商群"].append(row)
    for group, rows in by_group.items():
        pos = sorted({_text(row.get("purchase_order_sn")) for row in rows if row.get("purchase_order_sn")})
        # 同一群有多张单时，问题从「最早那票到货没发单」算起；
        # 取 max 会被后来新到的货刷新，把长期挂着的群显示成刚发生。
        first_inbound = min(
            (_as_date(row.get("last_inbound_at")) for row in rows if row.get("last_inbound_at")),
            default=None,
        )
        items.append(
            {
                "group": group,
                "issue": "入库有货，群里无送货单",
                "po": _po_summary(pos),
                "duration_days": _days_since(first_inbound, today),
                "status_label": "货到没发单",
                "status_level": "bad",
                "assignee": _first_owner(pos, owners),
            }
        )

    # 2) 被拒收后群里没有再补发
    for row in rejected_rows:
        po = _text(row.get("purchase_order_sn"))
        items.append(
            {
                "group": _text(row.get("group_name")) or "未登记供应商群",
                "issue": "送货单被拒收，群里未再补发",
                "po": po or "未填采购单号",
                "duration_days": _days_since(_as_date(row.get("source_created_at")), today),
                "status_label": "被拒没下文",
                "status_level": "warn",
                "assignee": owners.get(po, ""),
            }
        )

    # 3) 未关联采购明细：整单都缺 SKU 记「形态不合规」，其余记「挂不上明细」
    for row in unlinked_rows:
        po = _text(row.get("purchase_order_sn"))
        line_count = _int(row.get("line_count"))
        missing_sku = _int(row.get("missing_sku_count"))
        malformed = line_count > 0 and missing_sku >= line_count
        items.append(
            {
                "group": _text(row.get("group_name")) or "未登记供应商群",
                "issue": (
                    f"{line_count} 行明细都没有 SKU，未按标准行登记"
                    if malformed
                    else f"{line_count} 行明细匹配不到采购单"
                ),
                "po": po or "未填采购单号",
                "duration_days": _days_since(_as_date(row.get("first_seen_at")), today),
                "status_label": "形态不合规" if malformed else "挂不上明细",
                "status_level": "warn",
                "assignee": owners.get(po, ""),
            }
        )

    # 4) 重复记录 / 超发
    for row in over_rows:
        po = _text(row.get("purchase_order_sn"))
        overage = _int(row.get("po_overage_qty"))
        items.append(
            {
                "group": _text(row.get("group_name")) or "未登记供应商群",
                "issue": (
                    f"送货量比采购量多 {overage} 件（疑似重复收货）"
                    if overage
                    else "送货量超过采购量（疑似重复收货）"
                ),
                "po": po or "未填采购单号",
                "duration_days": _days_since(_as_date(row.get("data_updated_at")), today),
                "status_label": "待核对",
                "status_level": "info",
                "assignee": _text(row.get("purchase_owner_name")) or owners.get(po, ""),
            }
        )

    items.sort(
        key=lambda item: (
            _ISSUE_PRIORITY.get(item["status_level"], 9),
            -(item["duration_days"] or 0),
            item["group"],
        )
    )
    return items


def _po_summary(pos: Sequence[str]) -> str:
    if not pos:
        return "未填采购单号"
    if len(pos) == 1:
        return pos[0]
    return f"{pos[0]} 等 {len(pos)} 单"


def _first_owner(pos: Iterable[str], owners: Mapping[str, str]) -> str:
    for po in pos:
        name = owners.get(po)
        if name:
            return name
    return ""


def _days_since(day: date | None, today: date) -> int | None:
    if day is None:
        return None
    return max((today - day).days, 0)


def _group_options(data: Mapping[str, Rows]) -> list[str]:
    names: set[str] = set()
    for rows in data.values():
        for row in rows or ():
            name = _text(row.get("group_name"))
            if name and name != "未登记供应商群":
                names.add(name)
    return sorted(names)


def _data_updated_at(data: Mapping[str, Rows]) -> datetime | None:
    candidates: list[datetime] = []
    for name in ("shipments_window", "shipments_open"):
        for row in data.get(name) or ():
            value = _as_datetime(row.get("last_synced_at"))
            if value:
                candidates.append(value)
    for row in data.get("ledger_active") or ():
        value = _as_datetime(row.get("captured_at"))
        if value:
            candidates.append(value)
    for row in data.get("over_shipment") or ():
        value = _as_datetime(row.get("data_updated_at"))
        if value:
            candidates.append(value)
    for row in data.get("sync_health") or ():
        value = _as_datetime(row.get("last_finished_at"))
        if value:
            candidates.append(value)
    if not candidates:
        return None
    # 视图里同一列可能混着 date / 带时区 / 不带时区的时间戳，排序前统一成可比口径，
    # 否则一个 date 列就会让整页 500。展示仍用原值。
    return max(
        candidates,
        key=lambda value: (
            value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        ),
    )


# ---------------------------------------------------------------------------
# 驾驶舱
# ---------------------------------------------------------------------------


def build_cockpit(data: Mapping[str, Rows], today: date) -> dict[str, Any]:
    filters = Filters(days=30)
    purchase = build_purchase_dashboard(data, filters, today)

    listing_rows = _rows(data, "listing_active")
    listing_count = _int(listing_rows[0].get("listing_count")) if listing_rows else 0
    overdue_rows = _rows(data, "logistics_overdue")
    overdue_count = _int(overdue_rows[0].get("overdue_count")) if overdue_rows else 0
    sync_rows = _rows(data, "sync_health")
    sync = sync_rows[0] if sync_rows else None

    ledger_rows = [row for row in (data.get("ledger_active") or ())]
    ledger_pending = sum(
        1
        for row in ledger_rows
        if _as_date(row.get("plan_ship_date")) is None or not _text(row.get("supplier_note"))
    )
    ledger_groups = {
        _text(row.get("group_name")) for row in ledger_rows if _text(row.get("group_name"))
    }

    accepted = [
        row
        for row in (data.get("shipments_window") or ())
        if _text(row.get("status")) == "accepted"
        and _as_date(row.get("source_created_at")) == today
    ]
    rejected_today = [
        row
        for row in (data.get("shipments_window") or ())
        if _text(row.get("status")) == "rejected"
        and _as_date(row.get("source_created_at")) == today
    ]
    needs_today = [
        row
        for row in (data.get("shipments_open") or ())
        if _text(row.get("status")) == "needs_input"
        and _as_date(row.get("source_created_at")) == today
    ]

    kpis = [
        _kpi(
            "sales_30d",
            "近30天销售额",
            0,
            unit="",
            foot="多币种金额未按汇率折算，口径确认前不合并",
            pending=True,
        ),
        _kpi(
            "active_listing",
            "在售 Listing",
            listing_count,
            unit="条",
            foot="店铺在售 Listing 数",
            pending=listing_rows is None,
        ),
        _kpi(
            "overdue_logistics",
            "逾期未签收货件",
            overdue_count,
            unit="件",
            foot="预计到港已过、仍未签收",
            level="bad" if overdue_count else "normal",
            pending=overdue_rows is None,
        ),
        _kpi(
            "ledger_pending",
            "台账待填（日期/备注）",
            ledger_pending,
            unit="单",
            foot=(
                f"涉及 {len(ledger_groups)} 个供应商群"
                if _rows(data, "ledger_active") is not None
                else PENDING_FOOT
            ),
            level="warn" if ledger_pending else "normal",
            pending=_rows(data, "ledger_active") is None,
        ),
        _kpi(
            "missing_shipment_groups",
            "货到没发单的群",
            purchase["counts"]["missing_shipment_groups"],
            unit="个",
            foot="入库有货、无送货单",
            level="bad" if purchase["counts"]["missing_shipment_groups"] else "normal",
            pending=_rows(data, "missing_shipment") is None,
        ),
        _kpi(
            "collected_today",
            "今日收单",
            len(accepted),
            unit="份",
            foot=f"拒收 {len(rejected_today)} · 待补 {len(needs_today)}",
            pending=_rows(data, "shipments_window") is None,
        ),
    ]

    return {
        "today": today,
        "purchase": purchase,
        "kpis": kpis,
        "todo": purchase["exceptions"][:5],
        "exception_total": len(purchase["exceptions"]),
        "sync": {
            "available": sync is not None,
            "job_count": _int(sync.get("job_count")) if sync else 0,
            "success_count": _int(sync.get("success_count")) if sync else 0,
            "failed_count": _int(sync.get("failed_count")) if sync else 0,
            "last_finished_at": _as_datetime(sync.get("last_finished_at")) if sync else None,
        },
        "data_updated_at": _data_updated_at(data),
        "available": purchase["available"],
    }
