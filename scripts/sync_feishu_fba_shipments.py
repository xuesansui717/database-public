#!/usr/bin/env python3
"""把 FBA 货件「已发货量」按部门同步到五本独立飞书工作簿。

每个部门工作簿包含子表「FBA发货」，字段固定为：
  月份 | 运营部门 | 店铺 | 创建日期 | 发货单号 | MSKU | SKU | 款号 |
  实际发货量 | 运营 | 物流方式 | 物流方式来源

与库存表/父ASIN报告的整表覆盖不同，本表含人工维护的「物流方式」：

1. 表只追加、不删除，历史人工值必须保留；
2. 已有行只更新「实际发货量 / 运营」，且仅在值变化时写；
3. 「物流方式」**人工值永不覆盖**：只在单元格为空时，用
   `derive_logistics_method()` 按「物流跟踪表 → 货件名/备注」级联判定后补空；
4. 一个发货单内同一 MSKU 对应多个 FBA 货件时，按发货量占比最高的物流方式判定；
5. 行身份 = 运营部门 + 创建日期 + 发货单号 + MSKU，禁止跨发货单合并数量或渠道。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from psycopg.types.json import Jsonb  # noqa: E402

from check_connection import database_connection  # noqa: E402
from sync_feishu_parent_asin_operations_daily import (  # noqa: E402
    _column_name,
    run_lark,
)

# 五部门各一本**独立**飞书工作簿（不是库存工作簿里的子表）。
ENV_TARGETS_FILE = "FEISHU_FBA_SHIPMENTS_TARGETS_FILE"
DEFAULT_TARGETS_PATH = Path("/opt/shujuku/shared/feishu-fba-shipments-targets.json")

SHEET_NAME = "FBA发货"
# 列顺序：月份/归属 → 时间 → 单据 → 商品 → 数量 → 人 → 判定。
# 2026-11-26 将旧「部门」明确命名为「运营部门」，并把发货单号纳入行身份。
COLUMNS = (
    "月份", "运营部门", "店铺", "创建日期", "发货单号", "MSKU",
    "SKU", "款号", "实际发货量", "运营", "运营来源", "物流方式", "物流方式来源",
)
LEGACY_COLUMNS = (
    "部门", "店铺", "创建日期", "发货单号", "MSKU", "SKU", "款号",
    "实际发货量", "运营", "物流方式", "物流方式来源",
)
# 上一版（12 列，无「运营来源」）也需在重建时放行，方便回滚动
PREVIOUS_COLUMNS = (
    "月份", "运营部门", "店铺", "创建日期", "发货单号", "MSKU",
    "SKU", "款号", "实际发货量", "运营", "物流方式", "物流方式来源",
)
DATE_COLUMNS = {"创建日期"}
INTEGER_COLUMNS = {"实际发货量"}
MANUAL_COLUMNS = {"物流方式"}
# 自动判定“物流方式”时写入的来源标记，供业务区分系统填的与人工填的
SOURCE_COLUMN = "物流方式来源"
# 运营列的取值来源，与物流方式来源同构，便于业务区分“Listing负责人/款号负责人”
OPERATOR_SOURCE_COLUMN = "运营来源"
OPERATOR_SOURCE_OPTIONS = (
    "Listing负责人", "款号负责人", "空-该款未配负责人",
)
# 由数据推导的只读列（脚本负责写入，人工改会被下一班纠正）。
# 这些列在表里不是一个连续块，写入时必须按真实连续区间拆分。
DERIVED_COLUMNS = (
    "月份", "运营部门", "店铺", "发货单号", "SKU", "款号", "运营来源",
)
ROW_KEY_COLUMNS = ("创建日期", "发货单号", "MSKU")
DROPDOWN_OPTIONS = ["快递", "空运", "快船", "慢船", "AGL"]

DEFAULT_WINDOW_DAYS = 14
DEFAULT_EXCLUDED_STATUSES = ("CANCELLED", "CANCELED", "DELETE", "DELETED")
CHUNK_ROWS = 1000
READ_CHUNK_ROWS = 1000
MAX_UPDATE_RUN = 5000

QUERY = """
WITH inbound AS (
    SELECT
        b.fba_number,
        string_agg(DISTINCT s.shipment_sn, '、' ORDER BY s.shipment_sn) AS shipment_sns,
        max(s.remark) AS inbound_remark
    FROM dwd.bridge_lingxing_inbound_shipment_fba AS b
    JOIN dwd.fact_lingxing_inbound_shipment AS s
      ON s.inbound_shipment_id = b.inbound_shipment_id
    GROUP BY 1
),
item_rows AS (
    SELECT
        f.store_id,
        s.store_name,
        f.source_created_at::date AS created_date,
        i.msku,
        f.shipment_number,
        f.shipment_status,
        f.shipment_name,
        sum(COALESCE(i.quantity_shipped_local, 0))::bigint AS quantity_shipped,
        ltl.carrier AS tracking_carrier,
        ltl.channel_type AS tracking_channel_type,
        ltl.delivery_mode AS tracking_delivery_mode,
        ib.inbound_remark,
        COALESCE(ib.shipment_sns, '') AS shipment_sns
    FROM dwd.fact_fba_shipment AS f
    JOIN dwd.fact_fba_shipment_item AS i
      ON i.fba_shipment_id = f.fba_shipment_id
    JOIN mdm.store AS s
      ON s.store_id = f.store_id
    LEFT JOIN meta.logistics_tracking_lookup AS ltl
      ON ltl.fba_number = f.shipment_number
    LEFT JOIN inbound AS ib
      ON ib.fba_number = f.shipment_number
    WHERE f.source_created_at >= now() - make_interval(days => %(window_days)s)
      AND NOT (f.shipment_status = ANY(%(excluded)s))
    GROUP BY 1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13
),
owner AS (
    SELECT
        cl.store_id,
        cl.seller_sku AS msku,
        string_agg(DISTINCT e.full_name, '、' ORDER BY e.full_name) AS operator_name
    FROM mdm.channel_listing_owner_assignment AS a
    JOIN mdm.channel_listing AS cl
      ON cl.channel_listing_id = a.channel_listing_id
    JOIN mdm.employee AS e
      ON e.employee_id = a.employee_id
    WHERE a.is_current
      AND a.role_code = 'operator'
    GROUP BY 1, 2
),
-- 款号级负责人并集：该款全部当前运营（2026-11-30 业务确认款号多人则全部写入）。
-- 同款多个负责人全部保留，用顿号拼起来。
style_owner AS (
    SELECT
        st.canonical_style_code AS style_code,
        string_agg(DISTINCT e.full_name, '、' ORDER BY e.full_name) AS operator_name
    FROM mdm.channel_listing_owner_assignment AS a
    JOIN mdm.channel_listing AS cl
      ON cl.channel_listing_id = a.channel_listing_id
    JOIN mdm.product_sku AS ps
      ON ps.product_sku_id = cl.product_sku_id
    JOIN mdm.product_style AS st
      ON st.product_style_id = ps.product_style_id
    JOIN mdm.employee AS e
      ON e.employee_id = a.employee_id
    WHERE a.is_current
      AND a.role_code = 'operator'
      AND st.canonical_style_code IS NOT NULL
    GROUP BY 1
),
shipment_min AS (
    SELECT
        f.shipment_number,
        min(f.fba_shipment_id) AS fba_shipment_id
    FROM dwd.fact_fba_shipment AS f
    WHERE f.source_created_at >= now() - make_interval(days => %(window_days)s)
    GROUP BY 1
),
sku_dim AS (
    SELECT
        f.fba_shipment_id,
        i.msku,
        min(ps.business_sku) AS business_sku,
        min(st.canonical_style_code) AS style_code
    FROM dwd.fact_fba_shipment_item AS i
    JOIN dwd.fact_fba_shipment AS f
      ON f.fba_shipment_id = i.fba_shipment_id
    LEFT JOIN mdm.product_sku AS ps
      ON ps.product_sku_id = i.product_sku_id
    LEFT JOIN mdm.product_style AS st
      ON st.product_style_id = ps.product_style_id
    WHERE f.source_created_at >= now() - make_interval(days => %(window_days)s)
    GROUP BY 1, 2
)
SELECT
    r.store_name,
    to_char(r.created_date, 'YYYY-MM-DD') AS created_date,
    r.msku,
    r.shipment_number,
    r.quantity_shipped,
    r.tracking_carrier,
    r.tracking_channel_type,
    r.tracking_delivery_mode,
    r.shipment_name,
    r.inbound_remark,
    r.shipment_sns,
    COALESCE(o.operator_name, '') AS operator_name,
    COALESCE(so.operator_name, '') AS style_operator_name,
    COALESCE(k.business_sku, '') AS business_sku,
    COALESCE(k.style_code, '') AS style_code
FROM item_rows AS r
LEFT JOIN owner AS o
  ON o.store_id = r.store_id
 AND o.msku = r.msku
LEFT JOIN shipment_min AS sm
  ON sm.shipment_number = r.shipment_number
LEFT JOIN sku_dim AS k
  ON k.msku = r.msku
 AND k.fba_shipment_id = sm.fba_shipment_id
LEFT JOIN style_owner AS so
  ON so.style_code = k.style_code
ORDER BY r.store_name, r.created_date, r.shipment_sns, r.msku, r.shipment_number
"""


# ------------------------------------------------- 物流方式自动判定
# 规则唯一实现在 scripts/logistics_method_rules.py（业务 2026-11-24 给定）。
# 数据来源：meta.logistics_tracking_lookup（物流跟踪多维表快照，按 FBA 号关联）。
# 旧的关键词匹配（美森/以星/EXX/普船…）已被结构化三字段规则取代。

from logistics_method_rules import (  # noqa: E402
    classify as classify_logistics_method,
    classify_text_only as classify_text_methods,
)

SOURCE_TRACKING = "自动-物流跟踪表"
SOURCE_TEXT = "自动-货件名/备注"
AUTO_SOURCES = frozenset({SOURCE_TRACKING, SOURCE_TEXT})
# 物流方式判不出时的原因标记（写入来源列），以「空-」开头与人工/自动来源区分
EMPTY_REASON_PREFIX = "空-"
LEGACY_AUTO_SOURCES = frozenset({
    "自动-货代渠道", "自动-货件名", "自动-发货单备注",
})

# 下拉里没有的判定结果（业务明确：铁路→慢船 已包含在规则内，这里只兜底）
UNSUPPORTED_METHODS = frozenset()


def derive_logistics_method(
    carrier: Any,
    channel_type: Any,
    delivery_mode: Any,
    shipment_name: Any = None,
    inbound_remark: Any = None,
) -> tuple[str, str] | None:
    """两级判定，返回 (方式, 来源)；判不出返回 None。

    1. 物流跟踪表三字段（权威口径，业务 2026-11-24 给定）；
    2. 三字段为空时，从货件名/发货单备注做文本兜底；
       一条文本命中多个方式时**全部保留**（写成 "慢船、AGL"），不猜不挑。
    """
    method = classify_logistics_method(carrier, channel_type, delivery_mode)
    if method and method not in UNSUPPORTED_METHODS:
        return method, SOURCE_TRACKING
    text_methods = classify_text_methods(shipment_name, inbound_remark)
    if text_methods:
        return text_methods, SOURCE_TEXT
    return None


def _valid_logistics_method(value: Any) -> bool:
    """物流方式可为单选，也可为文本兜底产生的多个合法选项。"""
    text = str(value or "").strip()
    if not text:
        return True
    return all(part in DROPDOWN_OPTIONS for part in text.split("、"))


def _row_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(row.get("创建日期") or ""),
        str(row.get("发货单号") or ""),
        str(row.get("MSKU") or ""),
    )


def _preferred_operator(names: Iterable[str]) -> str:
    parts: list[str] = []
    for name in names:
        for piece in str(name or "").split("、"):
            piece = piece.strip()
            if piece and piece not in parts:
                parts.append(piece)
    return "、".join(sorted(parts))


def load_store_departments(connection) -> dict[str, str | None]:
    """店铺 → 部门，来自 mdm.store_department（迁移 143）。

    业务口径（2026-11-26 确认）：FBA货件自带 store_id → 店铺 → 公司运营部门，
    **不**从 MSKU 反推店铺（全库 28,649 个 MSKU 跨店铺重名）。

    返回值里，`已确认` 店铺映射到部门名；`已忽略/待确认` 映射到 None，
    调用方据此跳过并计数告警，不得静默丢掉有部门的店铺。
    表不存在时直接报错，避免无提示回退到过时常量。
    """
    exists = connection.execute(
        "SELECT to_regclass('mdm.store_department') IS NOT NULL"
    ).fetchone()[0]
    if not exists:
        raise RuntimeError(
            "mdm.store_department 不存在，请先执行迁移 "
            "sql/143_store_department_master.sql 并跑 sync-store-departments"
        )
    rows = connection.execute(
        """SELECT store_name,
                  CASE WHEN status = '已确认' THEN department ELSE NULL END AS department
             FROM mdm.store_department"""
    ).fetchall()
    if not rows:
        raise RuntimeError(
            "mdm.store_department 为空，请先执行 data_platform.py sync-store-departments"
        )
    return {str(store): (department or None) for store, department in rows}


def list_company_departments(connection=None) -> list[str]:
    """公司全部运营部门（主数据里出现的去重部门名）。"""
    if connection is not None:
        rows = connection.execute(
            """SELECT DISTINCT department FROM mdm.store_department
                WHERE status = '已确认' AND department IS NOT NULL
                ORDER BY department"""
        ).fetchall()
        return [str(row[0]) for row in rows]
    with database_connection(profile="sync") as own:
        return list_company_departments(own)


def fetch_rows_by_department(
    *, window_days: int, excluded_statuses: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """按店铺固定归属拆部门；只在同一发货单内合并同日同 MSKU 的 FBA 货件。"""
    with database_connection(profile="sync") as connection:
        store_departments = load_store_departments(connection)
        records = connection.execute(
            QUERY,
            {"window_days": window_days, "excluded": list(excluded_statuses)},
        ).fetchall()

    def _store_department(store_name: str) -> str | None:
        """店铺 → 部门；主数据里没有的店铺直接报错，不猜。"""
        if store_name not in store_departments:
            raise RuntimeError(
                f"FBA发货出现主数据未登记的店铺，拒绝静默丢行: {store_name}"
            )
        return store_departments[store_name]

    unknown_stores = sorted({
        str(store_name) for store_name, *_rest in records
        if str(store_name) not in store_departments
    })
    if unknown_stores:
        raise RuntimeError(
            "FBA发货出现主数据未登记的店铺，拒绝静默丢行: " + ", ".join(unknown_stores)
        )

    departments = sorted({d for d in store_departments.values() if d})
    merged: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    unassigned_rows = 0
    for (
        store_name, created_date, msku, _shipment_number, quantity,
        tracking_carrier, tracking_channel_type, tracking_delivery_mode,
        shipment_name, inbound_remark,
        shipment_sns, operator_name, style_operator_name, business_sku, style_code,
    ) in records:
        department = _store_department(str(store_name))
        if department is None:
            # 无部门归属的店铺：不写任何飞书表，但记录行数供末端提示
            unassigned_rows += 1
            continue
        shipment_sn = str(shipment_sns or "")
        key = (department, str(created_date), shipment_sn, str(msku))
        row = merged.get(key)
        derived = derive_logistics_method(
            tracking_carrier, tracking_channel_type, tracking_delivery_mode,
            shipment_name, inbound_remark,
        )
        # 区分「物流方式判不出」的三种原因，供空值行写入原因列：
        #   跟踪表无此 FBA 号（三字段均为 NULL）→ 未登记；
        #   跟踪表有行但三字段全为空串 → 字段不全；
        #   有字段值但规则/文本兑底都判不出 → 无匹配规则。
        tracking_missing = (
            tracking_carrier is None
            and tracking_channel_type is None
            and tracking_delivery_mode is None
        )
        fields_incomplete = (
            not tracking_missing
            and not str(tracking_carrier or "").strip()
            and not str(tracking_channel_type or "").strip()
            and not str(tracking_delivery_mode or "").strip()
        )
        fields_present = not tracking_missing and not fields_incomplete
        if row is None:
            merged[key] = {
                "创建日期": str(created_date),
                "发货单号": shipment_sn,
                "MSKU": str(msku),
                "实际发货量": int(quantity or 0),
                "运营": [operator_name] if operator_name else [],
                "款号运营": [style_operator_name] if style_operator_name else [],
                "方式": {derived[0]: int(quantity or 0)} if derived else {},
                "方式来源": {derived[0]: derived[1]} if derived else {},
                "跟踪缺失": int(tracking_missing),
                "字段不全": int(fields_incomplete),
                "字段有值": int(fields_present),
                "店铺": {store_name} if store_name else set(),
                "SKU": {business_sku} if business_sku else set(),
                "款号": {style_code} if style_code else set(),
            }
        else:
            row["实际发货量"] += int(quantity or 0)
            if operator_name:
                row["运营"].append(operator_name)
            if style_operator_name:
                row["款号运营"].append(style_operator_name)
            if derived:
                value, src = derived
                row["方式"][value] = row["方式"].get(value, 0) + int(quantity or 0)
                row["方式来源"].setdefault(value, src)
            row["跟踪缺失"] += int(tracking_missing)
            row["字段不全"] += int(fields_incomplete)
            row["字段有值"] += int(fields_present)
            if store_name:
                row["店铺"].add(store_name)
            if business_sku:
                row["SKU"].add(business_sku)
            if style_code:
                row["款号"].add(style_code)

    def _join(values: set[str]) -> str:
        """同一发货单内多个店铺/SKU/款号值去重后用顿号拼接。"""
        parts: list[str] = []
        for value in values:
            for piece in str(value).split("、"):
                piece = piece.strip()
                if piece and piece not in parts:
                    parts.append(piece)
        return "、".join(sorted(parts))

    result: dict[str, list[dict[str, Any]]] = {department: [] for department in departments}
    for (department, _created, _shipment_sn, _msku), row in merged.items():
        # 一个表行可能合并同一发货单的多个 FBA 货件：按「发货量占比最高」的方式胜出，
        # 占比相同时留空交人工（不靠字母序等任意规则决定）。
        # 值可能是 "慢船" 也可能是 "AGL、慢船"（一条文本命中多个方式时全部保留），
        # 按整串做加权投票；来源取该串对应的来源（跟踪表 / 文本兜底）。
        weights = row["方式"]
        sources = row["方式来源"]
        method, source = "", ""
        if weights:
            top = max(weights.values())
            winners = [m for m, weight in weights.items() if weight == top]
            if len(winners) == 1:
                method = winners[0]
                source = sources.get(method, "")
            else:
                # 多方式占比打平：留空交人工，但把并列方式写进原因列
                source = "空-多渠道并列（" + "、".join(sorted(winners)) + "）"
        elif row["字段有值"]:
            source = "空-无匹配规则"
        elif row["字段不全"]:
            source = "空-物流跟踪表字段不全"
        else:
            source = "空-物流跟踪表未登记"
        # 运营：款号配了多个运营就全部写入（业务 2026-11-30 确认）——
        # 取该款全部当前负责人（款号级并集 ∪ 本行 Listing 负责人），
        # 不再只显示本行 MSKU 那一位；款号维度取不到时才保留 Listing 级。
        listing_operator = _preferred_operator(row["运营"])
        style_operator = _preferred_operator(row["款号运营"])
        operator = _preferred_operator([listing_operator, style_operator])
        if operator:
            operator_source = "款号负责人" if style_operator else "Listing负责人"
        else:
            operator, operator_source = "", "空-该款未配负责人"
        result[department].append({
            "月份": row["创建日期"][:7],
            "运营部门": department,
            "店铺": _join(row["店铺"]),
            "创建日期": row["创建日期"],
            "发货单号": row["发货单号"],
            "MSKU": row["MSKU"],
            "SKU": _join(row["SKU"]),
            "款号": _join(row["款号"]),
            "实际发货量": row["实际发货量"],
            "运营": operator,
            "运营来源": operator_source,
            "自动物流方式": method,
            "自动物流方式来源": source,
        })
    for rows in result.values():
        rows.sort(key=lambda item: (
            item["创建日期"], item["发货单号"], item["MSKU"],
        ))
    if unassigned_rows:
        skipped = sorted(
            store for store, department in store_departments.items() if not department
        )
        print(
            f"  [提示] 无部门归属店铺的 {unassigned_rows} 条货件明细未写入飞书"
            f"（主数据状态为已忽略/待确认：{', '.join(skipped)[:120]}…）",
            flush=True,
        )
    return result



def _col(column: str) -> str:
    """列名 → A1 列字母（列顺序调整后仍能定位，禁止硬编码列号）。"""
    return _column_name(COLUMNS.index(column) + 1)


def _workbook_info(token: str) -> dict[str, Any]:
    result = run_lark([
        "sheets", "+workbook-info", "--spreadsheet-token", token,
    ])
    return result.get("data", {})


def _sheet_info(token: str) -> dict[str, Any] | None:
    return next(
        (
            sheet for sheet in _workbook_info(token).get("sheets", [])
            if sheet.get("sheet_name") == SHEET_NAME
        ),
        None,
    )


def _ensure_sheet(token: str) -> None:
    """缺子表时创建表头；已有子表必须严格校验当前列结构。"""
    if _sheet_info(token) is None:
        payload = {
            "sheets": [{
                "name": SHEET_NAME,
                "mode": "overwrite",
                "header": True,
                "allow_overwrite": True,
                "columns": list(COLUMNS),
                "data": [],
                "dtypes": _payload(COLUMNS)["dtypes"],
                "formats": _payload(COLUMNS)["formats"],
            }]
        }
        run_lark(
            ["sheets", "+table-put", "--spreadsheet-token", token, "--sheets", "-"],
            payload,
        )
    _upgrade_header(token)
    _validate_header(token)


def _norm_header(text: Any) -> str:
    """表头比较用的归一化：去空白、忽略大小写（`sku` / `SKU ` 视为同一列）。"""
    return str(text or "").strip().replace(" ", "").upper()


def _present_columns(header: list[str]) -> int:
    """返回表头与 COLUMNS 前缀一致的长度（0 表示完全不匹配）。

    比较时忽略大小写与空格：业务曾在飞书里手工加过 `sku` 列，
    严格比较会把它当成"非预期内容"而整步失败。
    """
    actual = [_norm_header(value) for value in header]
    count = 0
    for expected, got in zip(COLUMNS, actual):
        if _norm_header(expected) != got:
            break
        count += 1
    return count


def _contiguous_index_groups(indices: Sequence[int]) -> list[list[int]]:
    """把列索引拆成连续区间，防止不相邻列被当作一个矩形覆盖。"""
    groups: list[list[int]] = []
    for index in sorted(set(indices)):
        if not groups or index != groups[-1][-1] + 1:
            groups.append([index])
        else:
            groups[-1].append(index)
    return groups


def _contiguous_column_groups(columns: Sequence[str]) -> list[list[str]]:
    indices = [COLUMNS.index(column) for column in columns]
    return [[COLUMNS[index] for index in group] for group in _contiguous_index_groups(indices)]


def _upgrade_header(token: str) -> None:
    """补齐当前结构的尾部表头；结构性变更必须使用 --rebuild。"""
    header = _cells(token, f"A1:{_column_name(max(len(COLUMNS), 1))}1")
    actual = [str(value or "") for value in (header[0] if header else [])]
    present = _present_columns(actual)
    if present == 0:
        return  # 让 _validate_header 报出真实差异
    # 写法不同的已有列（如 `sku` vs `SKU`）统一成标准表头，否则按列名写入会匹配不到。
    # 注意：这段必须放在“列已齐全”的提前返回之前，否则列数齐全但大小写不一致的
    # 表永远不会被修正。用“原值 != 标准值”判断，不能只比归一化结果。
    rewritten = [
        index for index in range(present)
        if str(actual[index] or "").strip() != COLUMNS[index]
    ]
    if rewritten:
        for group in _contiguous_index_groups(rewritten):
            names = [COLUMNS[index] for index in group]
            _write_header_cells(token, group[0] + 1, names)
        print(
            f"  {SHEET_NAME}: 统一表头写法 "
            f"{[actual[index] for index in rewritten]} -> "
            f"{[COLUMNS[index] for index in rewritten]}",
            flush=True,
        )
    if present == len(COLUMNS):
        return
    # 缺失列若已被写入其它内容，说明表结构被手工改过，拒绝猜测
    leftover = [v for v in actual[present:len(COLUMNS)] if v]
    if leftover:
        raise RuntimeError(
            f"飞书 {SHEET_NAME} 第 {present + 1} 列起已有非预期内容，拒绝覆盖: {leftover}"
        )
    missing = list(COLUMNS[present:])
    if missing:
        _write_header_cells(token, present + 1, missing)
        print(
            f"  {SHEET_NAME}: 已补表头 {_column_name(present + 1)}1.."
            f"{_column_name(len(COLUMNS))}1 = {missing}",
            flush=True,
        )


def _write_header_cells(token: str, start_column: int, names: Sequence[str]) -> None:
    """写表头（纯文本）。不能复用 _write_block：它按列类型转换，
    日期列会把 "创建日期" 当日期解析并报错。"""
    if not names:
        return
    last = _column_name(start_column + len(names) - 1)
    run_lark([
        "sheets", "+cells-set", "--spreadsheet-token", token,
        "--sheet-name", SHEET_NAME,
        "--range", f"{_column_name(start_column)}1:{last}1",
        "--cells", json.dumps(
            [[{"value": name} for name in names]], ensure_ascii=False
        ),
    ])


def _header_matches(actual: Sequence[str]) -> bool:
    return list(actual[: len(COLUMNS)]) == list(COLUMNS)


def _validate_header(
    token: str, *, require_source: bool = True, allow_reorder: bool = False
) -> None:
    """校验表头。

    `allow_reorder=True` 用于重建模式：列顺序会变，此时只要"列集合一致、
    只是顺序不同"即可放行（重建会按新顺序重写整表）。
    """
    header = _cells(token, f"A1:{_column_name(len(COLUMNS))}1")
    actual = [str(value or "") for value in (header[0] if header else [])]
    if allow_reorder:
        # 重建模式：列集合一致（顺序可变）或表头为空（上一次重建中断）都放行，
        # 重建会按新顺序重写整表，不需要旧表头作为前提。
        if not any(actual[: len(COLUMNS)]):
            return
        normalized = [_norm_header(value) for value in actual if str(value or "").strip()]
        if sorted(normalized) == sorted(_norm_header(value) for value in COLUMNS):
            return
        if sorted(normalized) == sorted(_norm_header(value) for value in LEGACY_COLUMNS):
            return
        if sorted(normalized) == sorted(_norm_header(value) for value in PREVIOUS_COLUMNS):
            return
    present = _present_columns(actual)
    expected_len = len(COLUMNS) if require_source else len(COLUMNS) - len(DERIVED_COLUMNS)
    # 大小写/空格差异（如 `sku`）已在 _upgrade_header 里统一成标准写法，
    # 这里只校验"列数与顺序是否匹配 COLUMNS 前缀"。
    if present < expected_len:
        raise RuntimeError(
            f"飞书 {SHEET_NAME} 表头不一致: expected={list(COLUMNS)}, actual={actual}"
        )


def _read_sheet(
    token: str, *, allow_missing: bool = False, allow_reorder: bool = False
) -> list[dict[str, Any]]:
    info = _sheet_info(token)
    if info is None:
        if allow_missing:
            return []
        raise RuntimeError(f"飞书工作簿缺少子表 {SHEET_NAME!r}")
    _validate_header(
        token, require_source=not allow_missing, allow_reorder=allow_reorder
    )
    row_count = int(info.get("row_count") or 0)
    if row_count <= 1:
        return []

    header_cells = _cells(token, f"A1:{_column_name(len(COLUMNS))}1")
    header_names = [
        str(value or "") for value in (header_cells[0] if header_cells else [])
    ]
    values = _read_data_rows(token, 2, row_count)
    rows: list[dict[str, Any]] = []
    for offset, cells in enumerate(values):
        padded = list(cells) + [None] * (len(COLUMNS) - len(cells))
        record = {"row": offset + 2}
        # 按**表头实际顺序**取值：重建前老表的列顺序可能不同，按 COLUMNS 位置取会错位
        for index, name in enumerate(header_names):
            if index < len(padded):
                record[name] = _text_value(padded[index])
        for column in COLUMNS:
            record.setdefault(column, "")
        if not record["创建日期"] and not record["MSKU"]:
            continue
        rows.append(record)
    return rows


def _read_data_rows(token: str, first_row: int, last_row: int) -> list[list[Any]]:
    """`+cells-get` 会截断，按 1000 行分页读全表。"""
    values: list[list[Any]] = []
    start = first_row
    while start <= last_row:
        end = min(start + READ_CHUNK_ROWS - 1, last_row)
        values.extend(_cells(token, f"A{start}:{_column_name(len(COLUMNS))}{end}"))
        start = end + 1
    return values


def _cells(token: str, cell_range: str) -> list[list[Any]]:
    result = run_lark([
        "sheets", "+cells-get", "--spreadsheet-token", token,
        "--sheet-name", SHEET_NAME, "--range", cell_range, "--include", "value",
    ])
    data = result.get("data", {})
    if data.get("has_more"):
        raise RuntimeError(
            f"+cells-get 返回被截断且未分页读取: range={cell_range}; "
            "请用 _read_data_rows 分页读取"
        )
    ranges = data.get("ranges", [])
    cells = ranges[0].get("cells", []) if ranges else []
    return [
        [cell.get("value") if isinstance(cell, dict) else cell for cell in row]
        for row in cells
    ]


def _text_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        text = format(value.normalize(), "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _same_number(expected: Any, actual: Any) -> bool:
    try:
        left = Decimal(str(expected).replace(",", "").strip() or 0)
        right = Decimal(str(actual).replace(",", "").strip() or 0)
        return left == right
    except (InvalidOperation, ValueError):
        return False


def _payload(columns: Sequence[str]) -> dict[str, Any]:
    dtypes = {
        name: (
            "datetime64[ns]" if name in DATE_COLUMNS
            else "int64" if name in INTEGER_COLUMNS
            else "object"
        )
        for name in columns
    }
    formats = {name: "yyyy-mm-dd" for name in columns if name in DATE_COLUMNS}
    return {"dtypes": dtypes, "formats": formats}


def _write_block(
    token: str,
    *,
    start_cell: str,
    columns: Sequence[str],
    rows: Sequence[dict[str, Any]],
) -> None:
    if not rows:
        return
    sheet: dict[str, Any] = {
        "name": SHEET_NAME,
        "mode": "overwrite",
        "header": False,
        "allow_overwrite": True,
        "columns": list(columns),
        "data": [[row.get(column, "") for column in columns] for row in rows],
        "start_cell": start_cell,
        **_payload(columns),
    }
    run_lark(
        ["sheets", "+table-put", "--spreadsheet-token", token, "--sheets", "-"],
        {"sheets": [sheet]},
    )


def _write_sparse_block(
    token: str,
    *,
    start_row: int,
    columns: Sequence[str],
    rows: Sequence[dict[str, Any]],
) -> None:
    """按真实列位置拆成连续区间写，禁止把稀疏字段压成一个矩形。"""
    for group in _contiguous_column_groups(columns):
        _write_block(
            token,
            start_cell=f"{_col(group[0])}{start_row}",
            columns=group,
            rows=rows,
        )


def _apply_column_formats(token: str, last_row: int) -> None:
    """给日期/数值列设置格式，避免显示成序列号或文本。

    重建时用了 --scope all，格式被清空；这里按列类型重新设置。
    """
    if last_row < 2:
        return
    date_col = _col("创建日期")
    qty_col = _col("实际发货量")
    try:
        run_lark([
            "sheets", "+cells-set-style", "--spreadsheet-token", token,
            "--sheet-name", SHEET_NAME,
            "--range", f"{date_col}2:{date_col}{last_row}",
            "--number-format", "yyyy-mm-dd",
        ])
        run_lark([
            "sheets", "+cells-set-style", "--spreadsheet-token", token,
            "--sheet-name", SHEET_NAME,
            "--range", f"{qty_col}2:{qty_col}{last_row}",
            "--number-format", "0",
        ])
    except Exception as error:  # noqa: BLE001 - 格式失败不影响数据
        print(f"  [提示] 设置列格式失败: {str(error)[:120]}", flush=True)


def _apply_dropdown(token: str, first_row: int, last_row: int) -> None:
    if last_row < first_row:
        return
    run_lark([
        "sheets", "+dropdown-set", "--spreadsheet-token", token,
        "--sheet-name", SHEET_NAME,
        "--range", f"{_col('物流方式')}{first_row}:{_col('物流方式')}{last_row}",
        "--options", json.dumps(DROPDOWN_OPTIONS, ensure_ascii=False),
    ])


def _contiguous_runs(
    updates: Sequence[tuple[int, int, str]]
) -> list[list[tuple[int, int, str]]]:
    runs: list[list[tuple[int, int, str]]] = []
    current: list[tuple[int, int, str]] = []
    for item in updates:
        if current and (item[0] != current[-1][0] + 1 or len(current) >= MAX_UPDATE_RUN):
            runs.append(current)
            current = []
        current.append(item)
    if current:
        runs.append(current)
    return runs


BACKFILL_QUERY = """
-- 按表内已有行回填派生列：不受日常窗口限制，且严格保持发货单粒度。
WITH want AS (
    SELECT DISTINCT created_date, shipment_sn, msku
    FROM jsonb_to_recordset(%(pairs)s::jsonb)
         AS t(created_date date, shipment_sn text, msku text)
),
inbound AS (
    SELECT b.fba_number,
           string_agg(DISTINCT s.shipment_sn, '、' ORDER BY s.shipment_sn) AS shipment_sns
    FROM dwd.bridge_lingxing_inbound_shipment_fba AS b
    JOIN dwd.fact_lingxing_inbound_shipment AS s
      ON s.inbound_shipment_id = b.inbound_shipment_id
    GROUP BY 1
),
items AS (
    SELECT
        f.source_created_at::date AS created_date,
        COALESCE(ib.shipment_sns, '') AS shipment_sns,
        i.msku,
        s.store_name,
        min(ps.business_sku) AS business_sku,
        min(st.canonical_style_code) AS style_code
    FROM dwd.fact_fba_shipment AS f
    JOIN dwd.fact_fba_shipment_item AS i
      ON i.fba_shipment_id = f.fba_shipment_id
    JOIN mdm.store AS s
      ON s.store_id = f.store_id
    LEFT JOIN inbound AS ib
      ON ib.fba_number = f.shipment_number
    LEFT JOIN mdm.product_sku AS ps
      ON ps.product_sku_id = i.product_sku_id
    LEFT JOIN mdm.product_style AS st
      ON st.product_style_id = ps.product_style_id
    JOIN want AS w
      ON w.created_date = f.source_created_at::date
     AND w.shipment_sn = COALESCE(ib.shipment_sns, '')
     AND w.msku = i.msku
    WHERE NOT (f.shipment_status = ANY(%(excluded)s))
    GROUP BY 1, 2, 3, 4
)
SELECT
    to_char(created_date, 'YYYY-MM-DD') AS created_date,
    shipment_sns,
    msku,
    string_agg(DISTINCT store_name, '、' ORDER BY store_name) AS stores,
    string_agg(DISTINCT business_sku, '、' ORDER BY business_sku) AS skus,
    string_agg(DISTINCT style_code, '、' ORDER BY style_code) AS styles
FROM items
GROUP BY 1, 2, 3
"""


def _backfill_derived_columns(
    *, department: str, token: str, existing: Sequence[dict[str, Any]]
) -> int:
    """把表内已有但派生列为空的行补齐（历史行已滑出 14 天窗口也要补）。

    只补空值，不覆盖已有内容；不动物流方式（那是人工/自动判定的结果）。
    """
    missing = [
        row for row in existing
        if row.get("创建日期") and row.get("MSKU")
        and not (
            row.get("月份") and row.get("运营部门") and row.get("店铺")
            and row.get("SKU") and row.get("款号")
        )
    ]
    if not missing:
        return 0
    pairs = sorted({_row_key(row) for row in missing})
    payload = [
        {"created_date": created_date, "shipment_sn": shipment_sn, "msku": msku}
        for created_date, shipment_sn, msku in pairs
    ]
    with database_connection(profile="sync") as connection:
        records = connection.execute(
            BACKFILL_QUERY,
            {"pairs": Jsonb(payload), "excluded": list(DEFAULT_EXCLUDED_STATUSES)},
        ).fetchall()
    if not records:
        return 0
    by_key = {(r[0], r[1], r[2]): r for r in records}
    updates: list[tuple[int, dict[str, str]]] = []
    for row in missing:
        found = by_key.get(_row_key(row))
        if not found:
            continue
        patch = {
            "月份": str(found[0])[:7],
            "运营部门": department,
            "店铺": found[3] or "",
            "发货单号": found[1] or "",
            "SKU": found[4] or "",
            "款号": found[5] or "",
        }
        # 只补空的，已有值不动
        patch = {k: v for k, v in patch.items() if v and not row.get(k)}
        if patch:
            updates.append((int(row["row"]), patch))
    if not updates:
        return 0

    columns = list(DERIVED_COLUMNS)
    updates.sort()
    rows_by_number = {int(row["row"]): row for row in existing}
    start_row = updates[0][0]
    end_row = updates[-1][0]
    patch_map = dict(updates)
    for start in range(start_row, end_row + 1, CHUNK_ROWS):
        end = min(start + CHUNK_ROWS - 1, end_row)
        block = []
        for row_number in range(start, end + 1):
            current = rows_by_number.get(row_number, {})
            patch = patch_map.get(row_number, {})
            block.append({
                column: patch.get(column, current.get(column, "")) for column in columns
            })
        _write_sparse_block(
            token,
            start_row=start,
            columns=columns,
            rows=block,
        )
        time.sleep(0.35)
    return len(updates)


def _clear_dropdowns(token: str, last_row: int) -> None:
    """清掉子表里残留的下拉校验（cells-clear 不保证清除 data_validation）。

    重建是列顺序重构，旧列上的下拉若不清掉，会“漂移”到新列（实测 C 列
    创建日期出现物流方式下拉）。这里对全部列各清一次，失败不阻断——
    后续 _apply_dropdown 只会在正确的物流方式列重新加。
    """
    if last_row < 2:
        return
    # +dropdown-delete 要求每项带 sheet 前缀（用子表显示名，不是 sheet_id）
    ranges = [
        f"{SHEET_NAME}!{_column_name(index)}2:{_column_name(index)}{last_row}"
        for index in range(1, len(COLUMNS) + 1)
    ]
    try:
        for start in range(0, len(ranges), 100):  # 单次上限 100 个 range
            run_lark([
                "sheets", "+dropdown-delete", "--spreadsheet-token", token,
                "--ranges", json.dumps(ranges[start:start + 100], ensure_ascii=False),
                "--yes",
            ])
    except Exception as error:  # noqa: BLE001 - 清不掉不是致命错误
        print(f"  [提示] 清理旧下拉失败（不影响数据）: {str(error)[:120]}", flush=True)


def _rebuild_sheet(
    *,
    department: str,
    token: str,
    desired: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """整表重建：清空 → 按当前 COLUMNS 顺序重写表头与全部窗口内行。

    与增量不同的是：**不再保留窗口外的历史行**（业务 2026-11-24 要求
    “超过 14 天的先清理，然后先清理再写入”）。窗口内已有的
    `物流方式` 人工值会先读出来、重建后原样写回，绝不因为重建而丢失。
    """
    existing = (
        _read_sheet(token, allow_missing=True, allow_reorder=True)
        if _sheet_info(token) else []
    )
    manual: dict[tuple[str, str, str], tuple[str, str]] = {}
    for row in existing:
        key = _row_key(row)
        method = str(row.get("物流方式") or "").strip()
        source = str(row.get(SOURCE_COLUMN) or "").strip()
        # 只有“合法单选 + 来源为空”才是人工值。SKU/款号等串列污染不得保留。
        if method in DROPDOWN_OPTIONS and not source:
            manual[key] = (method, source)

    info = _sheet_info(token) or {}
    grid_rows = int(info.get("row_count") or 0)

    # 1) 清空整表内容**与格式**（保留子表本身）
    #    必须包含 formats：列顺序重构后，旧列上的下拉校验/数值格式会残留在
    #    新列下面（实测 C 列“创建日期”继承了物流方式下拉），只清 content 不够。
    if grid_rows >= 1:
        run_lark([
            "sheets", "+cells-clear", "--spreadsheet-token", token,
            "--sheet-name", SHEET_NAME,
            "--range", f"A1:{_column_name(max(len(COLUMNS), 1))}{grid_rows}",
            "--scope", "all", "--yes",
        ])
        # 数据校验不在 cells-clear 的 formats 覆盖范围内时，单独清一次
        _clear_dropdowns(token, grid_rows)

    # 2) 写表头（纯文本写入，不能用 _write_block：它按列类型转换，
    #    日期列会把 "创建日期" 当日期解析并报错）
    _write_header_cells(token, 1, COLUMNS)

    # 3) 按窗口内数据写入
    payload_rows = []
    for row in desired:
        method = row.get("自动物流方式") or ""
        source = row.get("自动物流方式来源") or ""
        manual_pair = manual.get(_row_key(row))
        if manual_pair:
            method, source = manual_pair
        payload = {}
        for column in COLUMNS:
            if column == "物流方式":
                payload[column] = method
            elif column == SOURCE_COLUMN:
                payload[column] = source
            elif column in INTEGER_COLUMNS:
                # 数值列必须是 int，空值用空串会被飞书校验拒
                payload[column] = int(row.get(column) or 0)
            else:
                payload[column] = row.get(column) or ""
        payload_rows.append(payload)

    written = 0
    for start in range(0, len(payload_rows), CHUNK_ROWS):
        chunk = payload_rows[start:start + CHUNK_ROWS]
        block_start = 2 + start
        _write_block(
            token, start_cell=f"A{block_start}", columns=COLUMNS, rows=chunk
        )
        _apply_dropdown(token, block_start, block_start + len(chunk) - 1)
        written += len(chunk)
        time.sleep(0.35)

    _apply_column_formats(token, written + 1)
    _validate_synced_rows(token, department=department, desired=desired)
    print(
        f"  {department}: 重建完成 写入={written} 保留人工物流方式={len(manual)}",
        flush=True,
    )
    return {
        "department": department,
        "rebuilt_rows": written,
        "kept_manual": len(manual),
    }


def _sync_one_department(
    *,
    department: str,
    token: str,
    desired: Sequence[dict[str, Any]],
    dry_run: bool,
) -> dict[str, Any]:
    if not dry_run:
        _ensure_sheet(token)
    existing = _read_sheet(token, allow_missing=dry_run)
    existing_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    duplicate_keys: list[tuple[str, str, str]] = []
    for row in existing:
        key = _row_key(row)
        if key in existing_by_key:
            duplicate_keys.append(key)
        else:
            existing_by_key[key] = row
    if duplicate_keys:
        raise RuntimeError(
            f"{department} 的 {SHEET_NAME} 存在重复业务键，拒绝继续写: "
            f"count={len(duplicate_keys)}, sample={duplicate_keys[:5]}"
        )

    updates: list[tuple[int, int, str]] = []
    # 物流方式只补空：人工填过的绝不覆盖，来源列用于区分系统判定与人工
    fills: list[tuple[int, str, str]] = []
    derived_updates: list[tuple[int, dict[str, str]]] = []
    for row in desired:
        found = existing_by_key.get(_row_key(row))
        if found is None:
            continue
        if (
            not _same_number(found["实际发货量"], row["实际发货量"])
            or found["运营"] != row["运营"]
        ):
            updates.append((found["row"], row["实际发货量"], row["运营"]))
        auto_method = row.get("自动物流方式") or ""
        current_method = found["物流方式"]
        current_source = found[SOURCE_COLUMN]
        # 只补空；旧自动来源或非法来源按当前规则纠正，合法人工值不覆盖。
        expected_source = row.get("自动物流方式来源") or ""
        is_legacy_auto = current_source in LEGACY_AUTO_SOURCES
        is_invalid_source = (
            bool(current_source)
            and current_source not in AUTO_SOURCES
            and not current_source.startswith(EMPTY_REASON_PREFIX)
        )
        is_current_auto = current_source in AUTO_SOURCES
        is_current_reason = current_source.startswith(EMPTY_REASON_PREFIX)
        should_fill_blank = bool(auto_method) and not current_method
        should_refresh_auto = (
            (is_current_auto or is_legacy_auto or is_invalid_source)
            and (current_method != auto_method or current_source != expected_source)
        )
        # 判不出的行：物流方式保持空，但原因要写上/纠正（人工填过方式的除外）
        should_write_reason = (
            not auto_method
            and not current_method
            and current_source != expected_source
        )
        # 原因行后来能判出了：把原因标记替换成自动判定值
        should_replace_reason = (
            bool(auto_method)
            and is_current_reason
        )
        if (
            should_fill_blank
            or should_refresh_auto
            or should_write_reason
            or should_replace_reason
        ):
            fills.append((found["row"], auto_method, expected_source))
        if any(found.get(column, "") != str(row.get(column) or "") for column in DERIVED_COLUMNS):
            derived_updates.append(
                (found["row"], {column: str(row.get(column) or "") for column in DERIVED_COLUMNS})
            )
    new_rows = [row for row in desired if _row_key(row) not in existing_by_key]

    summary = {
        "department": department,
        "desired_rows": len(desired),
        "existing_rows": len(existing),
        "new_rows": len(new_rows),
        "rows_to_update": len(updates),
        "rows_to_fill_method": len(fills),
        "rows_to_fill_derived": len(derived_updates),
        "dry_run": dry_run,
    }
    print(
        f"  {department}: 目标={len(desired)} 已有={len(existing)} "
        f"新增={len(new_rows)} 更新={len(updates)} 补物流方式={len(fills)} "
        f"补派生列={len(derived_updates)}",
        flush=True,
    )
    if dry_run:
        return summary

    for run in _contiguous_runs(updates):
        _write_block(
            token,
            start_cell=f"{_col('实际发货量')}{run[0][0]}",
            columns=["实际发货量", "运营"],
            rows=[{"实际发货量": qty, "运营": operator} for _r, qty, operator in run],
        )
        time.sleep(0.35)

    if fills:
        # 稀疏行逐段写会产生上千次 API 调用。改为分别覆盖物流方式/来源两列的连续区间。
        # 未命中的行写回单元格**当前值**：不能用开头读到的 existing，否则它会用旧值
        # （可能为空串）覆盖本轮前面段落刚写入的原因/判定值。
        fill_by_row = {row_number: (method, source) for row_number, method, source in fills}
        existing_by_row = {int(row["row"]): row for row in existing}
        first_fill = min(fill_by_row)
        last_fill = max(fill_by_row)
        for start in range(first_fill, last_fill + 1, CHUNK_ROWS):
            end = min(start + CHUNK_ROWS - 1, last_fill)
            # 每块单独读回当前 K/L，保证未命中行保留最近一次写入的结果
            live = _cells(
                token,
                f"{_col('物流方式')}{start}:{_col(SOURCE_COLUMN)}{end}",
            )
            method_rows = []
            source_rows = []
            for offset, row_number in enumerate(range(start, end + 1)):
                live_row = live[offset] if offset < len(live) else []
                live_method = _text_value(live_row[0]) if len(live_row) > 0 else ""
                live_source = _text_value(live_row[1]) if len(live_row) > 1 else ""
                if row_number in fill_by_row:
                    method, source = fill_by_row[row_number]
                else:
                    # 优先用刚读回的实时值，干净地保留既有内容
                    current = existing_by_row.get(row_number, {})
                    method = live_method or current.get("物流方式", "")
                    source = live_source or current.get(SOURCE_COLUMN, "")
                method_rows.append({"物流方式": method})
                source_rows.append({SOURCE_COLUMN: source})
            _write_block(
                token, start_cell=f"{_col('物流方式')}{start}", columns=["物流方式"], rows=method_rows
            )
            _write_block(
                token, start_cell=f"{_col(SOURCE_COLUMN)}{start}", columns=[SOURCE_COLUMN], rows=source_rows
            )
            time.sleep(0.35)

    if derived_updates:
        fill_map = {row_number: patch for row_number, patch in derived_updates}
        existing_by_row = {int(row["row"]): row for row in existing}
        first = min(fill_map)
        last = max(fill_map)
        columns = list(DERIVED_COLUMNS)
        for start in range(first, last + 1, CHUNK_ROWS):
            end = min(start + CHUNK_ROWS - 1, last)
            block_rows = []
            for row_number in range(start, end + 1):
                current = existing_by_row.get(row_number, {})
                patch = fill_map.get(row_number, {})
                block_rows.append({
                    column: patch.get(column, current.get(column, "")) for column in columns
                })
            _write_sparse_block(
                token,
                start_row=start,
                columns=columns,
                rows=block_rows,
            )
            time.sleep(0.35)

    last_row = max([row["row"] for row in existing], default=1)
    appended_rows = 0
    for start in range(0, len(new_rows), CHUNK_ROWS):
        chunk = new_rows[start : start + CHUNK_ROWS]
        block_start = last_row + 1 + start
        _write_block(
            token,
            start_cell=f"A{block_start}",
            columns=COLUMNS,
            rows=[{
                **row,
                "物流方式": row.get("自动物流方式") or "",
                SOURCE_COLUMN: row.get("自动物流方式来源") or "",
                **{column: row.get(column) or "" for column in DERIVED_COLUMNS},
            } for row in chunk],
        )
        _apply_dropdown(token, block_start, block_start + len(chunk) - 1)
        appended_rows += len(chunk)
        time.sleep(0.35)

    # 历史行（已滑出窗口）的派生列回填：只补空，不动人工值
    backfilled = _backfill_derived_columns(
        department=department, token=token, existing=existing
    )
    _validate(token, new_rows, appended_start=last_row + 1)
    _validate_synced_rows(token, department=department, desired=desired)
    if not existing:
        # 空部门（例如二部当前无货件）：把现有空白行也铺上下拉，
        # 业务日后手工补行时不用再配数据验证。
        info = _sheet_info(token) or {}
        dropdown_rows = int(info.get("row_count") or 0)
        if dropdown_rows >= 2:
            _apply_dropdown(token, 2, dropdown_rows)
    summary.update({
        "appended_rows": appended_rows,
        "total_rows": last_row + appended_rows,
        "backfilled_derived": backfilled,
    })
    return summary


def _validate(
    token: str,
    appended: Sequence[dict[str, Any]],
    *,
    appended_start: int,
) -> None:
    _validate_header(token)
    if not appended:
        return
    last_appended = appended_start + len(appended) - 1
    for row_number, expected in (
        (appended_start, appended[0]),
        (last_appended, appended[-1]),
    ):
        cells = _cells(token, f"A{row_number}:{_column_name(len(COLUMNS))}{row_number}")
        actual = [str(value or "") for value in (cells[0] if cells else [])]
        date_col = COLUMNS.index("创建日期")
        shipment_col = COLUMNS.index("发货单号")
        msku_col = COLUMNS.index("MSKU")
        actual_key = (actual[date_col][:10], actual[shipment_col], actual[msku_col])
        if actual_key != _row_key(expected):
            raise RuntimeError(
                f"飞书抽样对账失败 row={row_number}: "
                f"expected={_row_key(expected)} actual={actual_key}"
            )
        qty_col = COLUMNS.index("实际发货量")
        if not _same_number(expected["实际发货量"], actual[qty_col]):
            raise RuntimeError(
                f"飞书抽样对账失败 row={row_number} 实际发货量: "
                f"expected={expected['实际发货量']} actual={actual[qty_col]!r}"
            )


def _validate_synced_rows(
    token: str,
    *,
    department: str,
    desired: Sequence[dict[str, Any]],
) -> None:
    """全量回读当前窗口，阻断串列、重复键和静默字段错位。"""
    actual_rows = _read_sheet(token)
    actual_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in actual_rows:
        key = _row_key(row)
        if key in actual_by_key:
            raise RuntimeError(f"飞书回读发现重复业务键: {key}")
        actual_by_key[key] = row

        method = str(row.get("物流方式") or "").strip()
        source = str(row.get(SOURCE_COLUMN) or "").strip()
        if not _valid_logistics_method(method):
            raise RuntimeError(
                f"飞书回读发现非法物流方式 row={row['row']}: {method!r}"
            )
        is_reason = source.startswith(EMPTY_REASON_PREFIX)
        if source and source not in AUTO_SOURCES and not is_reason:
            raise RuntimeError(
                f"飞书回读发现非法物流方式来源 row={row['row']}: {source!r}"
            )
        if is_reason and method:
            raise RuntimeError(
                f"飞书回读发现原因标记与物流方式并存 row={row['row']}: "
                f"method={method!r} source={source!r}"
            )
        if source and not method and not is_reason:
            raise RuntimeError(
                f"飞书回读发现有来源但物流方式为空 row={row['row']}"
            )
        if row.get("月份") != str(row.get("创建日期") or "")[:7]:
            raise RuntimeError(
                f"飞书回读发现月份错位 row={row['row']}: "
                f"month={row.get('月份')!r} date={row.get('创建日期')!r}"
            )
        if row.get("运营部门") != department:
            raise RuntimeError(
                f"飞书回读发现运营部门错位 row={row['row']}: "
                f"expected={department!r} actual={row.get('运营部门')!r}"
            )
        if method and method == row.get("SKU") and source == row.get("款号"):
            raise RuntimeError(f"飞书回读发现 SKU/款号串入物流列 row={row['row']}")
        # 运营来源必须与运营列互斥：无负责人时必须写明原因
        operator = str(row.get("运营") or "").strip()
        operator_source = str(row.get(OPERATOR_SOURCE_COLUMN) or "").strip()
        if operator_source and operator_source not in OPERATOR_SOURCE_OPTIONS:
            raise RuntimeError(
                f"飞书回读发现非法运营来源 row={row['row']}: {operator_source!r}"
            )
        if operator_source.startswith(EMPTY_REASON_PREFIX) and operator:
            raise RuntimeError(
                f"飞书回读发现运营原因与运营并存 row={row['row']}: "
                f"operator={operator!r} source={operator_source!r}"
            )
        if operator and not operator_source:
            raise RuntimeError(
                f"飞书回读发现运营无来源标记 row={row['row']}: {operator!r}"
            )

    compare_columns = (
        "月份", "运营部门", "店铺", "创建日期", "发货单号", "MSKU",
        "SKU", "款号", "运营", OPERATOR_SOURCE_COLUMN,
    )
    for expected in desired:
        key = _row_key(expected)
        actual = actual_by_key.get(key)
        if actual is None:
            raise RuntimeError(f"飞书回读缺少目标业务键: {key}")
        for column in compare_columns:
            if str(actual.get(column) or "") != str(expected.get(column) or ""):
                raise RuntimeError(
                    f"飞书回读字段不一致 key={key} column={column}: "
                    f"expected={expected.get(column)!r} actual={actual.get(column)!r}"
                )
        if not _same_number(actual.get("实际发货量"), expected.get("实际发货量")):
            raise RuntimeError(
                f"飞书回读发货量不一致 key={key}: "
                f"expected={expected.get('实际发货量')!r} "
                f"actual={actual.get('实际发货量')!r}"
            )
        actual_source = str(actual.get(SOURCE_COLUMN) or "")
        actual_is_reason = actual_source.startswith(EMPTY_REASON_PREFIX)
        if actual_source in AUTO_SOURCES or actual_is_reason:
            expected_method = str(expected.get("自动物流方式") or "")
            expected_source = str(expected.get("自动物流方式来源") or "")
            if (
                str(actual.get("物流方式") or "") != expected_method
                or actual_source != expected_source
            ):
                raise RuntimeError(
                    f"飞书回读自动物流方式不一致 key={key}: "
                    f"expected=({expected_method},{expected_source}) "
                    f"actual=({actual.get('物流方式')},{actual_source})"
                )


def sync_feishu_fba_shipments(
    targets: dict[str, dict[str, Any]],
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    excluded_statuses: Sequence[str] = DEFAULT_EXCLUDED_STATUSES,
    dry_run: bool = False,
    preview_csv: Path | None = None,
    rebuild: bool = False,
) -> dict[str, Any]:
    all_departments = list_company_departments()
    # 允许只传部分部门（人工补跑某几本），此时只处理传入的那些
    expected_departments = (
        [d for d in all_departments if d in targets] if targets else all_departments
    )
    missing = [
        department for department in expected_departments
        if not isinstance(targets.get(department), dict)
        or not str(targets[department].get("token", ""))
    ]
    if missing:
        raise RuntimeError("飞书目标配置缺少部门/token: " + ", ".join(missing))

    rows_by_department = fetch_rows_by_department(
        window_days=window_days,
        excluded_statuses=excluded_statuses,
    )
    if preview_csv is not None:
        with preview_csv.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(COLUMNS)
            for department in expected_departments:
                for row in rows_by_department[department]:
                    preview = {
                        **row,
                        "物流方式": row.get("自动物流方式") or "",
                        SOURCE_COLUMN: row.get("自动物流方式来源") or "",
                    }
                    writer.writerow([preview.get(column) or "" for column in COLUMNS])

    mode = "重建(先清理再写入)" if rebuild else "增量"
    print(
        f"FBA发货：模式={mode} 窗口={window_days}天 目标部门={len(expected_departments)}",
        flush=True,
    )
    department_results = []
    for department in expected_departments:
        token = str(targets[department]["token"])
        if rebuild:
            if dry_run:
                print(
                    f"  {department}: [重建预演] 将清空并按新列顺序写入 "
                    f"{len(rows_by_department[department])} 行",
                    flush=True,
                )
                department_results.append({
                    "department": department,
                    "desired_rows": len(rows_by_department[department]),
                    "rebuilt_rows": 0,
                    "dry_run": True,
                })
                continue
            department_results.append({
                **_rebuild_sheet(
                    department=department,
                    token=token,
                    desired=rows_by_department[department],
                ),
                "desired_rows": len(rows_by_department[department]),
                "dry_run": False,
            })
            continue
        department_results.append(_sync_one_department(
            department=department,
            token=token,
            desired=rows_by_department[department],
            dry_run=dry_run,
        ))

    return {
        "window_days": window_days,
        "departments": len(department_results),
        "desired_rows": sum(item["desired_rows"] for item in department_results),
        "new_rows": sum(item.get("new_rows", 0) for item in department_results),
        "rows_to_update": sum(item.get("rows_to_update", 0) for item in department_results),
        "rebuilt_rows": sum(item.get("rebuilt_rows", 0) for item in department_results),
        "dry_run": dry_run,
        "department_results": department_results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="把 FBA 货件已发货量按部门追加到五本独立飞书工作簿"
    )
    parser.add_argument("--targets-file", type=Path)
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)
    parser.add_argument(
        "--exclude-statuses", default=",".join(DEFAULT_EXCLUDED_STATUSES),
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--preview-csv", type=Path)
    args = parser.parse_args()

    targets_file = args.targets_file
    if targets_file is None:
        env_path = os.getenv(ENV_TARGETS_FILE)
        targets_file = Path(env_path) if env_path else DEFAULT_TARGETS_PATH
    if not targets_file.exists():
        parser.error(
            f"缺少飞书目标配置: {targets_file}（可用 --targets-file 或 {ENV_TARGETS_FILE}）"
        )
    targets = json.loads(targets_file.read_text(encoding="utf-8"))
    result = sync_feishu_fba_shipments(
        targets,
        window_days=args.window_days,
        excluded_statuses=tuple(
            item.strip().upper()
            for item in args.exclude_statuses.split(",")
            if item.strip()
        ),
        dry_run=args.dry_run,
        preview_csv=args.preview_csv,
    )
    for key in ("window_days", "departments", "desired_rows", "new_rows", "rows_to_update", "dry_run"):
        print(f"{key}={result[key]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
