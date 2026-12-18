#!/usr/bin/env python3
"""把打版款号在开发各阶段的价格与领星采购单真实单价汇总到一个飞书 Base。

款号范围以源 Base「打版、核价、下单」为准（排除“废止”留存行，当前 270 款）。
数据来源：
- 源 Base「选品确认」：预估成本、采购预估价
- 源 Base「打版、核价、下单」：头版核价、供应商报价、采购核价金额、最终价格
- 源 Base「退改流程」：复核成本
- RDS：dwd.fact_purchase_order_item.price（含税单价，CNY）

输出到「款号全周期价格对比」Base 的唯一表「款号价格对比」：
一行一个打版款号，只保留款号和 9 个成本/价格数值列。

2026-11-10：业务方把「预估成本」列改名为「开发预估成本」，以飞书现名为准，
脚本同步改名；启动前用 `+field-list` 校验目标表结构，字段被改名/删除时
在读取数据库之前就失败，不再等到 `+record-upsert` 才报 not_found。

脚本按业务键做增量 diff：新增批量创建、变化记录逐条更新、无变化跳过；
不做删除。运行失败会通过 notify_ops 发飞书告警。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from check_connection import database_connection
from lark_cli_runner import (
    LARK_RETRY_DELAYS,
    RETRYABLE_MARKERS,
    is_retryable_lark_error,
    parse_lark_envelope,
    run_lark_cli,
)
from notify_ops import send_ops_notification

# 源 Base：商品开发流程
SOURCE_BASE_TOKEN = "YOURa27cf242844223c637ddfc5"
SOURCE_XUANPIN_TABLE = "tblf11f85b3ceda8"
SOURCE_DABAN_TABLE = "tblfb974569c3d77"
SOURCE_TUIGAI_TABLE = "tblfeacea22445e7"

# 目标 Base：款号全周期价格对比
TARGET_BASE_TOKEN = os.getenv("STYLE_PRICE_BASE_TOKEN", "YOUR7377ed67aac1f22dc5e4506")
T1_TABLE_ID = os.getenv("STYLE_PRICE_T1_TABLE_ID", "tblfdc784d1970fb")

XP_FIELDS = ["款号", "预估成本（人民币）", "采购预估价（±10%浮动）"]
DB_FIELDS = ["款号", "头版核价（预估价）", "供应商报价", "采购核价金额", "最终价格"]
TG_FIELDS = ["退改款号", "复核成本"]

T1_FIELDS = [
    "款号",
    "开发预估成本",
    "采购预估价",
    "头版核价",
    "供应商报价",
    "采购核价",
    "最终价格",
    "领星最低单价",
    "领星最高单价",
    "复核成本",
]
T1_KEY_FIELD = "款号"

VERIFY_RETRY_DELAYS = (5.0, 15.0, 30.0)
PAGE_SIZE = 200
CREATE_BATCH_SIZE = 200
REFRESH_FIELD = "数据刷新时间"
PRICE_NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
RANGE_SEPARATOR_PATTERN = re.compile(r"\d\s*[-~—–至到]\s*\d")
CONSISTENT_KEYWORDS = ("一致", "不变", "相同")

# 字段类型用于读回比较
T1_TYPES = {name: "text" if name == "款号" else "number" for name in T1_FIELDS}


def assert_target_schema(table_id: str) -> None:
    """写入前校验目标表字段，字段改名/删除时立刻失败并列出真实字段。

    2026-11-10 事故：「预估成本」被业务方改成「开发预估成本」，脚本读完了源表和
    数据库、到第一条 `+record-upsert` 才回 not_found。前置校验把失败提前到入口，
    且不自动创建字段（避免往错误的列里写数据）。
    """
    data = run_lark([
        "base", "+field-list",
        "--base-token", TARGET_BASE_TOKEN,
        "--table-id", table_id,
    ]).get("data") or {}
    fields = data.get("fields") or []
    if not fields:
        raise RuntimeError(f"目标表 {table_id} 未返回字段，拒绝写入")
    actual = {
        cell_text(item.get("name")).strip(): str(item.get("type") or "")
        for item in fields
        if cell_text(item.get("name")).strip()
    }
    missing = [name for name in T1_FIELDS if name not in actual]
    if missing:
        raise RuntimeError(
            f"目标表 {table_id} 缺少字段: {'、'.join(missing)}；"
            f"当前实际字段: {'、'.join(actual)}。"
            "字段被业务方改名时请同步修改 T1_FIELDS，脚本不自动创建字段。"
        )
    wrong_type = [
        f"{name}(实际 {actual[name]}，应为 {expected})"
        for name, expected in T1_TYPES.items()
        if actual[name] != expected
    ]
    if wrong_type:
        raise RuntimeError(f"目标表 {table_id} 字段类型不符: {'、'.join(wrong_type)}")
    print(f"目标表结构校验通过：{len(T1_FIELDS)} 个字段齐全", flush=True)


def _is_retryable(message: str) -> bool:
    return is_retryable_lark_error(message)


def _parse_lark_json(stdout: str) -> dict[str, Any]:
    return parse_lark_envelope(stdout)


# Base 读写统一用生产应用「多维表编辑机器人」（app cli_YOURe59c1b6b32300）的租户身份。
# 此前默认 user 身份，依赖个人登录态：令牌文件一旦损坏/属主被改，任务在字段校验阶段
# 直接失败（2026-11-21 起的连续失败实例）。bot 身份不依赖个人令牌，长期稳定。
# 前提：该应用需在目标 Base「款号全周期价格对比」被授予**可编辑**权限，否则
# +record-upsert 会返回 91403 Forbidden。
BASE_IDENTITY = os.getenv("STYLE_PRICE_BASE_IDENTITY", "bot")


def run_lark(args: list[str], identity: str = BASE_IDENTITY) -> dict[str, Any]:
    return run_lark_cli(
        args,
        identity=identity,
        protocol="envelope",
        option_order="format_first",
    )


def cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "".join(cell_text(part) for part in value)
    if isinstance(value, dict):
        for key in ("text", "name", "value"):
            if key in value:
                return cell_text(value[key])
        return ""
    return str(value)


def normalize_style(value: Any) -> str:
    return unicodedata.normalize("NFKC", cell_text(value)).strip().upper()


def normalize_datetime(value: Any) -> str:
    text = cell_text(value).strip()
    if not text:
        return ""
    return text.replace("T", " ")[:19]


def parse_price(value: Any) -> float | None:
    """从杂乱报价文本中取一个代表数值。

    规则：提取全部数字；a-b / a~b / a—b / a至b 这类两数区间取中值；
    其余取第一个数字。原文列始终保留，数值列只服务对比与看板。
    """
    text = unicodedata.normalize("NFKC", cell_text(value)).strip()
    if not text:
        return None
    numbers = [float(item.replace(",", "")) for item in PRICE_NUMBER_PATTERN.findall(text.replace(",", ""))]
    if not numbers:
        return None
    if len(numbers) == 2 and RANGE_SEPARATOR_PATTERN.search(text):
        parsed = (numbers[0] + numbers[1]) / 2
    else:
        parsed = numbers[0]
    if not (0 < parsed < 100000):
        return None
    return round(parsed, 4)


def list_source_rows(table_id: str, field_names: Iterable[str]) -> list[dict[str, Any]]:
    fields = list(field_names)
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        args = [
            "base", "+record-list",
            "--base-token", SOURCE_BASE_TOKEN,
            "--table-id", table_id,
            "--offset", str(offset),
            "--limit", str(PAGE_SIZE),
        ]
        for name in fields:
            args.extend(("--field-id", name))
        data = run_lark(args).get("data") or {}
        values = data.get("data") or []
        header = data.get("fields") or fields
        for row in values:
            rows.append(dict(zip(header, row)))
        if not data.get("has_more"):
            break
        if not values:
            raise RuntimeError(f"来源表 {table_id} has_more=true 但本页为空")
        offset += len(values)
    return rows


def list_target_records(
    table_id: str, field_names: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """返回业务键 -> {record_id, fields}；键取款号。"""
    fields = list(field_names)
    key_field = T1_KEY_FIELD
    result: dict[str, dict[str, Any]] = {}
    offset = 0
    while True:
        args = [
            "base", "+record-list",
            "--base-token", TARGET_BASE_TOKEN,
            "--table-id", table_id,
            "--offset", str(offset),
            "--limit", str(PAGE_SIZE),
        ]
        for name in fields:
            args.extend(("--field-id", name))
        data = run_lark(args).get("data") or {}
        values = data.get("data") or []
        record_ids = data.get("record_id_list") or []
        header = data.get("fields") or fields
        if len(values) != len(record_ids):
            raise RuntimeError(
                f"目标表 {table_id} 行与 record_id 数量不一致: {len(values)} vs {len(record_ids)}"
            )
        for record_id, row in zip(record_ids, values):
            current = dict(zip(header, row))
            key = cell_text(current.get(key_field)).strip()
            if key:
                result[key] = {"record_id": record_id, "fields": current}
        if not data.get("has_more"):
            break
        if not values:
            raise RuntimeError(f"目标表 {table_id} has_more=true 但本页为空")
        offset += len(values)
    return result


def merge_first_non_empty(rows: list[dict[str, Any]], fields: Iterable[str]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for name in fields:
        merged[name] = None
        for row in rows:
            value = row.get(name)
            if cell_text(value).strip():
                merged[name] = value
                break
    return merged


def fetch_purchase_details() -> list[dict[str, Any]]:
    sql = """
    WITH item AS (
      SELECT
        upper(btrim(st.style_code)) AS style_code,
        p.order_sn,
        COALESCE(p.order_time, p.create_time) AS effective_time,
        p.order_time,
        p.supplier_name,
        p.status_text,
        i.sku,
        i.price,
        COALESCE(i.quantity_real, 0) AS quantity_real,
        COALESCE(i.quantity_real, 0) * i.price AS line_amount
      FROM dwd.fact_purchase_order_item AS i
      JOIN dwd.fact_purchase_order AS p
        ON p.purchase_order_id = i.purchase_order_id
      LEFT JOIN mdm.product_sku AS ps
        ON ps.product_sku_id = i.product_sku_id
      LEFT JOIN mdm.product_style AS st
        ON st.product_style_id = ps.product_style_id
      WHERE i.is_current
        AND COALESCE(i.is_delete, 0) = 0
        AND COALESCE(p.status, 0) <> -1
        AND i.price IS NOT NULL
        AND st.style_code IS NOT NULL
    )
    SELECT
      style_code,
      order_sn,
      min(effective_time) AS effective_time,
      min(order_time) AS order_time,
      max(supplier_name) AS supplier_name,
      max(status_text) AS status_text,
      array_agg(DISTINCT sku) FILTER (WHERE sku IS NOT NULL) AS skus,
      sum(quantity_real) AS quantity,
      sum(line_amount) AS amount,
      sum(line_amount) / NULLIF(sum(quantity_real), 0) AS weighted_price,
      min(price) AS min_price,
      max(price) AS max_price
    FROM item
    GROUP BY style_code, order_sn
    ORDER BY style_code, min(effective_time), order_sn
    """
    with database_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql)
            rows = cursor.fetchall()
            columns = [item.name for item in cursor.description or []]
    return [dict(zip(columns, row)) for row in rows]


def summarize_purchase(
    details: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for detail in details:
        grouped.setdefault(str(detail.get("style_code") or "").strip().upper(), []).append(detail)

    summary: dict[str, dict[str, Any]] = {}
    for style, orders in grouped.items():
        if not style:
            continue
        orders = sorted(
            orders,
            key=lambda item: (
                item.get("effective_time") is None,
                item.get("effective_time") or datetime.min,
                str(item.get("order_sn") or ""),
            ),
        )
        item_min_prices = [
            float(item["min_price"])
            for item in orders
            if item.get("min_price") is not None
        ]
        item_max_prices = [
            float(item["max_price"])
            for item in orders
            if item.get("max_price") is not None
        ]
        quantities = [float(item.get("quantity") or 0) for item in orders]
        total_quantity = sum(quantities)
        weighted_total = sum(
            float(item["weighted_price"]) * float(item.get("quantity") or 0)
            for item in orders
            if item.get("weighted_price") is not None
        )
        skus: set[str] = set()
        for item in orders:
            for sku in item.get("skus") or []:
                if sku:
                    skus.add(str(sku))
        dates = [
            normalize_datetime(item.get("effective_time"))
            for item in orders
            if normalize_datetime(item.get("effective_time"))
        ]
        summary[style] = {
            "order_count": len(orders),
            "sku_count": len(skus),
            "quantity": round(total_quantity, 4),
            "weighted_avg": round(weighted_total / total_quantity, 4) if total_quantity else None,
            "min_price": round(min(item_min_prices), 4) if item_min_prices else None,
            "max_price": round(max(item_max_prices), 4) if item_max_prices else None,
            "first_price": round(float(orders[0]["weighted_price"]), 4) if orders and orders[0].get("weighted_price") is not None else None,
            "last_price": round(float(orders[-1]["weighted_price"]), 4) if orders and orders[-1].get("weighted_price") is not None else None,
            "first_order_date": dates[0] if dates else None,
            "last_order_date": dates[-1] if dates else None,
        }
    return summary


def build_style_rows(
    xp_rows: list[dict[str, Any]],
    db_rows: list[dict[str, Any]],
    tg_rows: list[dict[str, Any]],
    purchase_summary: dict[str, dict[str, Any]],
) -> list[tuple[str, dict[str, Any]]]:
    xp_by_style: dict[str, list[dict[str, Any]]] = {}
    for row in xp_rows:
        style = normalize_style(row.get("款号"))
        if style:
            xp_by_style.setdefault(style, []).append(row)

    db_by_style: dict[str, list[dict[str, Any]]] = {}
    for row in db_rows:
        style = normalize_style(row.get("款号"))
        if style:
            db_by_style.setdefault(style, []).append(row)

    tg_by_style: dict[str, list[dict[str, Any]]] = {}
    for row in tg_rows:
        style = normalize_style(row.get("退改款号"))
        if style:
            tg_by_style.setdefault(style, []).append(row)

    all_styles = set(xp_by_style) | set(db_by_style) | set(tg_by_style) | set(purchase_summary)
    output: list[tuple[str, dict[str, Any]]] = []

    for style in sorted(all_styles):
        xp = merge_first_non_empty(xp_by_style.get(style, []), XP_FIELDS)
        # 打版表同款多版次：优先取价格字段最全的一行，再按字段补空
        db_group = sorted(
            db_by_style.get(style, []),
            key=lambda row: sum(
                1 for name in ("头版核价（预估价）", "供应商报价", "采购核价金额", "最终价格")
                if cell_text(row.get(name)).strip()
            ),
            reverse=True,
        )
        db = merge_first_non_empty(db_group, DB_FIELDS)
        tg = merge_first_non_empty(tg_by_style.get(style, []), TG_FIELDS)
        purchase = purchase_summary.get(style)

        has_source = bool(xp_by_style.get(style) or db_by_style.get(style) or tg_by_style.get(style))
        has_purchase = purchase is not None
        status = "完整" if has_source and has_purchase else ("待采购" if has_source else "历史采购款")

        final_price_text = cell_text(db.get("最终价格"))
        review_cost_text = cell_text(tg.get("复核成本"))
        final_value = parse_price(final_price_text)
        review_value = parse_price(review_cost_text)
        if review_value is None and any(word in review_cost_text for word in CONSISTENT_KEYWORDS):
            review_value = final_value

        notes: list[str] = []
        if not has_source:
            notes.append("仅领星采购历史")
        if not has_purchase:
            notes.append("暂无领星采购价")
        if cell_text(db.get("最终价格")).strip() and final_value is None:
            notes.append("最终价格为非数值文本")
        if purchase and purchase.get("order_count", 0) > 1:
            notes.append(f"共{purchase['order_count']}张采购单")

        row = {
            "款号": style,
            "开发预估成本": parse_price(xp.get("预估成本（人民币）")),
            "采购预估价": parse_price(xp.get("采购预估价（±10%浮动）")),
            "头版核价": parse_price(db.get("头版核价（预估价）")),
            "供应商报价": parse_price(db.get("供应商报价")),
            "采购核价": parse_price(db.get("采购核价金额")),
            "最终价格": final_value,
            "领星最低单价": (purchase or {}).get("min_price"),
            "领星最高单价": (purchase or {}).get("max_price"),
            "复核成本": review_value,
            "数据状态": status,
            "数据说明": "；".join(notes) or None,
        }
        output.append((style, row))
    return output


def _canonical(field_type: str, value: Any) -> str:
    if value is None or value == "":
        return ""
    if field_type == "number":
        try:
            return f"{float(value):.6f}"
        except (TypeError, ValueError):
            return cell_text(value).strip()
    if field_type == "datetime":
        return normalize_datetime(value)
    if field_type == "checkbox":
        return "1" if value else "0"
    return cell_text(value).strip()


def diff_row(
    types: dict[str, str],
    current: dict[str, Any] | None,
    wanted: dict[str, Any],
    *,
    key_field: str,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """返回需要写入的字段（不含业务键）；无变化返回空字典。

    数据刷新时间本身不作为变化依据，否则每轮都会把全表重写一遍；
    只有其他字段变化或 force_refresh=True 时才一并刷新时间戳。
    """
    if current is None:
        return {name: value for name, value in wanted.items() if name != key_field}
    patch: dict[str, Any] = {}
    for name, value in wanted.items():
        if name == key_field or name == REFRESH_FIELD:
            continue
        if _canonical(types.get(name, "text"), current.get(name)) != _canonical(
            types.get(name, "text"), value
        ):
            patch[name] = value
    if (patch or force_refresh) and REFRESH_FIELD in wanted:
        patch[REFRESH_FIELD] = wanted[REFRESH_FIELD]
    return patch


def _chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for index in range(0, len(items), size):
        yield items[index:index + size]


def batch_create(
    table_id: str, field_names: list[str], records: list[dict[str, Any]]
) -> list[str]:
    created_ids: list[str] = []
    for chunk in _chunks(records, CREATE_BATCH_SIZE):
        payload = {
            "fields": field_names,
            "rows": [[record.get(name) for name in field_names] for record in chunk],
        }
        data = run_lark([
            "base", "+record-batch-create",
            "--base-token", TARGET_BASE_TOKEN,
            "--table-id", table_id,
            "--json", json.dumps(payload, ensure_ascii=False),
        ]).get("data") or {}
        ids = data.get("record_id_list") or []
        if len(ids) != len(chunk):
            raise RuntimeError(f"批量创建返回 record_id 数量异常: {len(ids)} vs {len(chunk)}")
        created_ids.extend(str(item) for item in ids)
    return created_ids


def update_one(table_id: str, record_id: str, patch: dict[str, Any]) -> None:
    run_lark([
        "base", "+record-upsert",
        "--base-token", TARGET_BASE_TOKEN,
        "--table-id", table_id,
        "--record-id", record_id,
        "--json", json.dumps(patch, ensure_ascii=False),
    ])


def sync_table(
    table_id: str,
    field_names: list[str],
    types: dict[str, str],
    key_field: str,
    wanted_rows: list[tuple[str, dict[str, Any]]],
    *,
    dry_run: bool,
    force_refresh: bool = False,
) -> dict[str, Any]:
    existing = list_target_records(table_id, field_names)
    to_create = [row for key, row in wanted_rows if key not in existing]
    to_update: list[tuple[str, str, dict[str, Any]]] = []
    for key, row in wanted_rows:
        current = existing.get(key)
        if current is None:
            continue
        patch = diff_row(
            types,
            current["fields"],
            {name: row.get(name) for name in field_names},
            key_field=key_field,
            force_refresh=force_refresh,
        )
        if patch:
            to_update.append((key, current["record_id"], patch))

    stats = {
        "table_id": table_id,
        "existing": len(existing),
        "wanted": len(wanted_rows),
        "create": len(to_create),
        "update": len(to_update),
        "skip": len(wanted_rows) - len(to_create) - len(to_update),
    }
    if dry_run:
        return stats

    created_id_by_key: dict[str, str] = {}
    if to_create:
        created_ids = batch_create(table_id, field_names, to_create)
        created_id_by_key = {
            key: record_id
            for key, record_id in zip([key for key, _ in wanted_rows if key not in existing], created_ids)
        }
    for key, record_id, patch in to_update:
        update_one(table_id, record_id, patch)

    expected: dict[str, dict[str, Any]] = {}
    for key, row in wanted_rows:
        if key in created_id_by_key or any(key == item[0] for item in to_update):
            expected[key] = {name: row.get(name) for name in field_names}
    if expected:
        verify_written(table_id, field_names, types, key_field, expected, existing, created_id_by_key)
    stats["created_ids"] = len(created_id_by_key)
    return stats


def verify_written(
    table_id: str,
    field_names: list[str],
    types: dict[str, str],
    key_field: str,
    expected: dict[str, dict[str, Any]],
    existing: dict[str, dict[str, Any]],
    created_id_by_key: dict[str, str],
) -> None:
    problems: list[str] = []
    for attempt in range(len(VERIFY_RETRY_DELAYS) + 1):
        current = list_target_records(table_id, field_names)
        problems = []
        for key, row in expected.items():
            record = current.get(key)
            if record is None:
                problems.append(f"{key} 回读缺失")
                continue
            for name, value in row.items():
                if name == key_field:
                    continue
                if _canonical(types.get(name, "text"), record["fields"].get(name)) != _canonical(
                    types.get(name, "text"), value
                ):
                    problems.append(
                        f"{key} {name} 回读={cell_text(record['fields'].get(name))!r} 预期={value!r}"
                    )
        if not problems:
            if attempt:
                print(f"回读重试第{attempt}次后对账通过", flush=True)
            return
        if attempt < len(VERIFY_RETRY_DELAYS):
            print(f"写后回读不一致({len(problems)}项)，{VERIFY_RETRY_DELAYS[attempt]:.0f}秒后重读", flush=True)
            time.sleep(VERIFY_RETRY_DELAYS[attempt])
    raise RuntimeError("写后回读校验失败: " + "; ".join(problems[:20]))


def print_sample(style_rows: list[tuple[str, dict[str, Any]]], style: str = "YSS622") -> None:
    for key, row in style_rows:
        if key == style:
            print(
                f"样例 {style}: 采购预估价={row.get('采购预估价')} "
                f"最终价格={row.get('最终价格')} "
                f"领星最低价={row.get('领星最低单价')} "
                f"领星最高价={row.get('领星最高单价')} "
                f"状态={row.get('数据状态')}",
                flush=True,
            )
            return
    print(f"样例 {style}: 未在汇总结果中找到", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="同步款号全周期价格对比 Base")
    parser.add_argument("--dry-run", action="store_true", help="只计算并打印差异，不写飞书")
    parser.add_argument("--no-notify", action="store_true", help="失败时不发飞书通知")
    args = parser.parse_args()

    try:
        assert_target_schema(T1_TABLE_ID)
        print("读取源 Base：选品确认 / 打版核价下单 / 退改流程", flush=True)
        xp_rows = list_source_rows(SOURCE_XUANPIN_TABLE, XP_FIELDS)
        db_rows = list_source_rows(SOURCE_DABAN_TABLE, DB_FIELDS)
        tg_rows = list_source_rows(SOURCE_TUIGAI_TABLE, TG_FIELDS)
        print(f"源表行数：选品 {len(xp_rows)} / 打版 {len(db_rows)} / 退改 {len(tg_rows)}", flush=True)

        print("查询领星采购价格", flush=True)
        purchase_details = fetch_purchase_details()
        purchase_summary = summarize_purchase(purchase_details)
        print(
            f"领星采购：{len(purchase_details)} 个款号×采购单，{len(purchase_summary)} 个款号",
            flush=True,
        )

        style_rows = build_style_rows(xp_rows, db_rows, tg_rows, purchase_summary)
        # 只保留打版表里的款号；排除“废止”留存行
        daban_keys = {
            normalize_style(row.get("款号"))
            for row in db_rows
            if normalize_style(row.get("款号")) and "废止" not in normalize_style(row.get("款号"))
        }
        style_rows = [(key, row) for key, row in style_rows if key in daban_keys]
        status_counts: dict[str, int] = {}
        for _, row in style_rows:
            status_counts[row["数据状态"]] = status_counts.get(row["数据状态"], 0) + 1
        print(
            f"汇总：T1 {len(style_rows)} 款（" + "，".join(f"{k} {v}" for k, v in sorted(status_counts.items())) + "）",
            flush=True,
        )
        print_sample(style_rows)

        stats_t1 = sync_table(
            T1_TABLE_ID, T1_FIELDS, T1_TYPES, T1_KEY_FIELD, style_rows, dry_run=args.dry_run
        )
        print(
            f"T1 款号价格对比: 现有 {stats_t1['existing']} / 目标 {stats_t1['wanted']} / "
            f"新增 {stats_t1['create']} / 更新 {stats_t1['update']} / 跳过 {stats_t1['skip']}",
            flush=True,
        )
        print("DRY-RUN 完成，未写入飞书" if args.dry_run else "同步完成", flush=True)
        return 0
    except Exception as error:  # noqa: BLE001 - 统一告警后退出非 0
        message = f"{type(error).__name__}: {error}"
        print(f"同步失败: {message}", file=sys.stderr, flush=True)
        if not args.no_notify:
            send_ops_notification(
                "ERROR",
                "款号价格对比同步失败",
                message[:1500] + "\n如为 lark-cli 认证问题，请先检查 auth status。",
            )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
