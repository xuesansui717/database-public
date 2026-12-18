#!/usr/bin/env python3
"""按「设计需求登记总表」料号回填领星发货信息。

两个视图串行处理：

- 「表格」视图：回填发货时间、发货方式、派送方式、预计到仓时间四个字段。
- 「自动化」视图：按料号查已发货单中美西/美中/美南仓（邮编首位 7/8/9）的
  FBA 货件，选一票发货单内 FBA 号最大者，只补「已发货件-美西」；空值填不上时
  按款号汇总原因，清单变化才私聊员工庚。

料号先经主数据消歧，再沿 FBA 货件全量商品明细关联回系统 TO；
发货单渠道为空时，依次用货代渠道、发货单备注、FBA 货件名称补快船/慢船/派送方式。
托管字段默认只补空；若同款后续出现已发货快递，则快递优先，并用同一票快递的
发货时间、方式、派送方式、预计到仓时间和美西 FBA 整体替换旧的 AGL/海运值。

「已发货件-美西」已有人工值时，四个托管字段锚定到该 FBA 号所属的发货单
（同一行只反映一票货），不再跨票取预计到仓最早的那一票。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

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

SHANGHAI = ZoneInfo("Asia/Shanghai")

BASE_TOKEN = "YOURb7afdf1e5bee104eb8d00bf"
TABLE_ID = "tblfd8925f1caa1f"
VIEW_ID = "vewff21a19"
AUTO_VIEW_ID = "vewf0823ba"

FIELD_PART = "fldf543a5e"
FIELD_SHIPPED_AT = "fldf2e75a6"
FIELD_METHOD = "fldf7dd71e"
FIELD_DELIVERY = "fldf10b5fc"
FIELD_ARRIVAL = "fldfd5c09b"
FIELD_FBA_WEST = "fldf9418df"

FIELD_NAMES = {
    FIELD_PART: "料号",
    FIELD_SHIPPED_AT: "发货时间",
    FIELD_METHOD: "发货方式",
    FIELD_DELIVERY: "派送方式",
    FIELD_ARRIVAL: "预计到仓时间",
    FIELD_FBA_WEST: "已发货件-美西",
}
READ_FIELD_ORDER = [
    FIELD_PART, FIELD_SHIPPED_AT, FIELD_METHOD, FIELD_DELIVERY, FIELD_ARRIVAL,
    # FIELD_FBA_WEST 只用于锚定：已有人工值时托管字段跟随该 FBA 所属发货单。
    FIELD_FBA_WEST,
]
AUTO_READ_FIELD_ORDER = [FIELD_PART, FIELD_FBA_WEST]
EXPECTED_FIELD_TYPES = {
    FIELD_PART: "text",
    FIELD_SHIPPED_AT: "datetime",
    FIELD_METHOD: "select",
    FIELD_DELIVERY: "select",
    FIELD_ARRIVAL: "datetime",
    FIELD_FBA_WEST: "text",
}
# 同一票发货单内存在多个美西 FBA 时取编号最大；需要改成最小时改为 "min"。
FBA_NUMBER_ORDER = "max"
# 未匹配款号通知：员工庚（内部账号，user@example.com）。
# open_id 是应用级标识，必须使用生产 lark-cli app cli_YOURe59c1b6b32300 下的值；
# 本地另一个 app 下的 open_id 会报 99992361 open_id cross app。
ZHAO_OPEN_ID = "ou_fc8b3be2cf593f4a0d417d0e918fe8b2"
UNMATCHED_STATE_PATH_ENV = "DESIGN_SHIPPING_UNMATCHED_STATE_PATH"
DEFAULT_UNMATCHED_STATE_PATH = Path(
    "/opt/shujuku/shared/run/company-feishu-design-shipping-unmatched.json"
)
INBOUND_STATUS_NAMES = {
    "-1": "待配货",
    "0": "待发货",
    "1": "已发货",
    "3": "已作废",
}

SEA_KEYWORDS = (
    "海运", "海派", "海卡", "海铁", "美森", "普船", "以星", "EXX",
    "合德", "盐田", "船", "卡派", "直送",
)
FAST_BOAT_KEYWORDS = ("美森", "以星", "EXX", "限时达", "定提", "CLX", "快船", "加班")
SLOW_BOAT_KEYWORDS = ("普船", "盐田", "海铁", "海卡", "慢船")
EXPRESS_KEYWORDS = ("UPS", "FEDEX", "DHL", "快递")
NON_SEA_INBOUND = {"AWD", "AGL", "空运", "铁路", "快递"}
AGL_PATTERN = re.compile(r"(?<![A-Z])AGL(?![A-Z])")
RECOGNIZED_METHODS = {
    "海运-快船", "海运-慢船", "海运", "空运", "铁路", "快递", "AWD", "AGL",
}
SPECIFIC_SEA_METHODS = {"海运-快船", "海运-慢船"}
# 写后回读退避：2026-10-24/10-30 两次写成功但紧随回读为 None（飞书 Base 写后
# 视图索引短暂返回旧值），整视图重读即可穿透；持续不一致仍按失败告警。
VERIFY_RETRY_DELAYS = (5.0, 15.0, 30.0)
PAGE_SIZE = 200
FIELD_PAGE_SIZE = 200
DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
STYLE_CANDIDATE_PATTERN = re.compile(r"(?<![A-Z0-9])([A-Z]{1,8}[-_]?\d{3,7})(?!\d)")
TOKEN_SPLIT_PATTERN = re.compile(r"[\s,，;；、|]+")
SAFE_PREFIX_PATTERN = re.compile(r"^[A-Z0-9_-]+$")


@dataclass(frozen=True)
class Shipment:
    style_id: int
    shipment_sn: str | None
    shipment_time: datetime | None
    update_time: datetime | None
    inbound_shipment_id: int
    logistics_channel_name: str | None
    remark: str | None = None

    def sort_key(self) -> tuple[Any, ...]:
        return (
            self.shipment_time is None,
            self.shipment_time or datetime.min.replace(tzinfo=SHANGHAI),
            self.update_time or datetime.min.replace(tzinfo=SHANGHAI),
            self.inbound_shipment_id,
        )


@dataclass(frozen=True)
class ChannelInfo:
    method: str | None
    delivery: str | None
    transit_days: int | None
    raw: str | None = None
    source: str = ""


@dataclass(frozen=True)
class ChannelCandidate:
    info: ChannelInfo
    fba_count: int
    raw: str


@dataclass(frozen=True)
class ShipmentChoice:
    shipment: Shipment
    candidates: tuple[ChannelCandidate, ...]
    channel: ChannelInfo | None
    eta: datetime | None


@dataclass(frozen=True)
class WestFbaCandidate:
    style_id: int
    inbound_shipment_id: int
    shipment_time: datetime | None
    update_time: datetime | None
    fba_shipment_id: int
    shipment_number: str
    postal_code: str | None


@dataclass(frozen=True)
class FbaAvailability:
    style_id: int
    fba_count: int
    shipped_count: int
    shipped_postal_count: int
    shipped_west_count: int
    shipped_west_number_count: int
    postals: tuple[str, ...]
    statuses: tuple[str, ...]


@dataclass
class CellResolution:
    styles: set[int] = field(default_factory=set)
    ambiguous_digits: list[str] = field(default_factory=list)
    ambiguous_prefix: list[str] = field(default_factory=list)


@dataclass
class Stats:
    scanned: int = 0
    resolved: int = 0
    unmatched: int = 0
    missing_in_db: int = 0
    changed: int = 0
    unchanged: int = 0
    written: int = 0
    verified: int = 0
    empty_channel: int = 0
    unknown_channel: int = 0
    forwarder_channel: int = 0
    hint_channel: int = 0
    multi_channel: int = 0
    delivery_filled: int = 0
    ambiguous_digits: int = 0
    kept_specific: int = 0
    multi_shipment: int = 0
    arrival_reordered: int = 0
    anchored_to_fba: int = 0
    auto_scanned: int = 0
    auto_resolved: int = 0
    auto_unmatched: int = 0
    auto_no_candidate: int = 0
    auto_has_candidate: int = 0
    auto_existing: int = 0
    auto_changed: int = 0
    auto_unchanged: int = 0
    auto_written: int = 0
    auto_verified: int = 0


def _is_retryable(message: str) -> bool:
    return is_retryable_lark_error(message)


def _parse_lark_json(stdout: str) -> dict[str, Any]:
    return parse_lark_envelope(stdout)


def _run_lark(args: list[str], identity: str) -> dict[str, Any]:
    return run_lark_cli(
        args,
        identity=identity,
        protocol="envelope",
        option_order="format_first",
    )


# Base 读写统一用多维表编辑机器人（应用身份）。2026-11-24 起该应用在 Base
# 「设计需求汇总表」被授予可管理权限；此前用个人 user 身份，登录态过期（约 7 天）
# 会让整个任务在字段校验阶段失败（2026-11-24 09:00 实例）。
# 未匹配私聊本来就是 bot 身份，不受影响。
BASE_IDENTITY = "bot"


def run_lark(args: list[str]) -> dict[str, Any]:
    return _run_lark(args, BASE_IDENTITY)


def list_target_fields() -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    offset = 0
    while True:
        payload = run_lark([
            "base", "+field-list",
            "--base-token", BASE_TOKEN,
            "--table-id", TABLE_ID,
            "--offset", str(offset),
            "--limit", str(FIELD_PAGE_SIZE),
        ])
        data = payload.get("data") or {}
        page = data.get("fields") or []
        fields.extend(item for item in page if isinstance(item, dict))
        try:
            total = int(data.get("total"))
        except (TypeError, ValueError):
            total = None
        if total is not None and len(fields) >= total:
            break
        if not page:
            if total is not None and len(fields) < total:
                raise RuntimeError("Base 字段分页未完成但返回空页")
            break
        if len(page) < FIELD_PAGE_SIZE:
            break
        offset += len(page)
    return fields


def validate_target_schema() -> None:
    fields = {
        str(item.get("id")): item
        for item in list_target_fields()
    }
    problems = []
    for field_id, name in FIELD_NAMES.items():
        item = fields.get(field_id)
        if item is None:
            problems.append(f"缺少字段 {name}({field_id})")
            continue
        if item.get("name") != name:
            problems.append(f"字段 {field_id} 名称为 {item.get('name')!r}，预期 {name!r}")
        if item.get("type") != EXPECTED_FIELD_TYPES[field_id]:
            problems.append(
                f"字段 {name} 类型为 {item.get('type')!r}，预期 {EXPECTED_FIELD_TYPES[field_id]!r}"
            )
    if problems:
        raise RuntimeError("目标 Base 字段校验失败: " + "; ".join(problems))


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_cell_text(part) for part in value)
    if isinstance(value, dict):
        if "text" in value:
            return str(value.get("text") or "")
        if "name" in value:
            return str(value.get("name") or "")
    return str(value)


def list_view_rows(
    view_id: str = VIEW_ID,
    field_order: Iterable[str] = READ_FIELD_ORDER,
) -> list[tuple[str, dict[str, Any]]]:
    fields = list(field_order)
    rows: list[tuple[str, dict[str, Any]]] = []
    offset = 0
    while True:
        args = [
            "base", "+record-list",
            "--base-token", BASE_TOKEN,
            "--table-id", TABLE_ID,
            "--view-id", view_id,
            "--offset", str(offset),
            "--limit", str(PAGE_SIZE),
        ]
        for field_id in fields:
            args.extend(("--field-id", field_id))
        data = run_lark(args).get("data") or {}
        values = data.get("data") or []
        record_ids = data.get("record_id_list") or []
        if len(record_ids) != len(values):
            raise RuntimeError(
                f"Base 返回行与 record_id 数量不一致: {len(values)} vs {len(record_ids)}"
            )
        for record_id, row in zip(record_ids, values):
            current = dict(zip(fields, row))
            current[FIELD_PART] = _cell_text(current.get(FIELD_PART))
            rows.append((str(record_id), current))
        if not data.get("has_more"):
            break
        if not values:
            raise RuntimeError("Base 分页 has_more=true 但本页为空，终止以避免漏读")
        offset += len(values)
    return rows


def normalize_text(value: Any) -> str:
    return unicodedata.normalize("NFKC", _cell_text(value)).strip().upper()


def _tokens(text: str) -> list[str]:
    return [token for token in TOKEN_SPLIT_PATTERN.split(text) if token]


def resolve_styles(
    connection: Any,
    cells: Iterable[str],
) -> dict[str, CellResolution]:
    cell_list = list(cells)
    token_map: dict[str, list[str]] = {}
    digit_tokens: set[str] = set()
    prefix_candidates: set[str] = set()
    style_candidates: set[str] = set()
    sku_candidates: set[str] = set()

    for text in cell_list:
        normalized = normalize_text(text)
        tokens = _tokens(normalized)
        token_map[text] = tokens
        for token in tokens:
            sku_candidates.add(token)
            style_candidates.add(token)
            stripped = re.sub(r"-FBA$", "", token)
            if stripped:
                sku_candidates.add(stripped)
        for candidate in STYLE_CANDIDATE_PATTERN.findall(normalized):
            sku_candidates.add(candidate)
            style_candidates.add(candidate)
        for token in tokens:
            if token.isdigit() and 3 <= len(token) <= 7:
                digit_tokens.add(token)
                style_candidates.add(token)
            else:
                # Rich-text cells can contain a full Markdown link such as
                # ``[HZ5020-...](https://...)``. Only use the actual code
                # fragments as prefixes; the full token may contain regex
                # metacharacters and must never become a SQL regex pattern.
                if SAFE_PREFIX_PATTERN.fullmatch(token):
                    prefix_candidates.add(token)
                else:
                    prefix_candidates.update(STYLE_CANDIDATE_PATTERN.findall(token))

    sku_to_styles: dict[str, set[str]] = {}
    style_map: dict[str, str] = {}
    prefix_to_styles: dict[str, set[str]] = {}

    if sku_candidates:
        rows = connection.execute(
            """SELECT upper(ps.business_sku), pst.style_code
            FROM mdm.product_sku ps
            JOIN mdm.product_style pst ON pst.product_style_id = ps.product_style_id
            WHERE upper(ps.business_sku) = ANY(%s)""",
            (sorted(sku_candidates),),
        ).fetchall()
        for sku, style_code in rows:
            sku_to_styles.setdefault(str(sku), set()).add(str(style_code))
    if style_candidates:
        rows = connection.execute(
            """SELECT upper(style_code), style_code
            FROM mdm.product_style
            WHERE upper(style_code) = ANY(%s)""",
            (sorted(style_candidates),),
        ).fetchall()
        for upper_code, style_code in rows:
            style_map[str(upper_code)] = str(style_code)

    digit_styles: dict[str, set[str]] = {}
    if digit_tokens:
        rows = connection.execute(
            """SELECT style_code
            FROM mdm.product_style
            WHERE regexp_replace(upper(style_code), '[^A-Z0-9]', '', 'g') ~ ANY(%s)""",
            ([f"{token}$" for token in sorted(digit_tokens)],),
        ).fetchall()
        for token in digit_tokens:
            for (style_code,) in rows:
                normalized_code = re.sub(r"[^A-Z0-9]", "", str(style_code).upper())
                if normalized_code.endswith(token):
                    digit_styles.setdefault(token, set()).add(str(style_code))

    prefix_codes: set[str] = set()
    if prefix_candidates:
        rows = connection.execute(
            """SELECT upper(ps.business_sku), pst.style_code
            FROM mdm.product_sku ps
            JOIN mdm.product_style pst ON pst.product_style_id = ps.product_style_id
            WHERE EXISTS (
                SELECT 1
                FROM unnest(%s::text[]) AS candidate(prefix)
                WHERE left(upper(ps.business_sku), length(prefix)) = prefix
            )""",
            (sorted(prefix_candidates),),
        ).fetchall()
        for sku, style_code in rows:
            for prefix in prefix_candidates:
                if str(sku).startswith(prefix):
                    prefix_to_styles.setdefault(prefix, set()).add(str(style_code))
                    prefix_codes.add(str(style_code))

    style_ids_by_code = _style_ids_for_codes(
        connection, {code for codes in sku_to_styles.values() for code in codes}
        | set(style_map.values())
        | {code for codes in digit_styles.values() for code in codes}
        | prefix_codes
    )

    results: dict[str, CellResolution] = {}
    for text in cell_list:
        resolution = CellResolution()
        for token in token_map[text]:
            stripped = re.sub(r"-FBA$", "", token)
            styles = sku_to_styles.get(token) or sku_to_styles.get(stripped, set())
            if styles:
                resolution.styles.update(style_ids_by_code.get(code, 0) for code in styles)
            elif token in style_map:
                resolution.styles.add(style_ids_by_code.get(style_map[token], 0))
            elif token.isdigit() and 3 <= len(token) <= 7:
                matches = digit_styles.get(token, set())
                if len(matches) == 1:
                    resolution.styles.add(style_ids_by_code.get(next(iter(matches)), 0))
                elif len(matches) > 1:
                    resolution.ambiguous_digits.append(token)
            elif token in prefix_to_styles:
                matches = prefix_to_styles[token]
                if len(matches) == 1:
                    resolution.styles.add(style_ids_by_code.get(next(iter(matches)), 0))
                elif len(matches) > 1:
                    resolution.ambiguous_prefix.append(token)
        for candidate in STYLE_CANDIDATE_PATTERN.findall(normalize_text(text)):
            if candidate in style_map:
                resolution.styles.add(style_ids_by_code.get(style_map[candidate], 0))
            for code in sku_to_styles.get(candidate, set()):
                resolution.styles.add(style_ids_by_code.get(code, 0))
        resolution.styles.discard(0)
        results[text] = resolution
    return results


def _style_ids_for_codes(connection: Any, codes: set[str]) -> dict[str, int]:
    if not codes:
        return {}
    rows = connection.execute(
        """SELECT style_code, product_style_id
        FROM mdm.product_style
        WHERE style_code = ANY(%s)""",
        (sorted(codes),),
    ).fetchall()
    return {str(code): int(style_id) for code, style_id in rows}


def fetch_shipments(
    connection: Any,
    style_ids: set[int],
) -> dict[int, list[Shipment]]:
    if not style_ids:
        return {}
    rows = connection.execute(
        """SELECT DISTINCT ON (ps.product_style_id, i.inbound_shipment_id)
            ps.product_style_id,
            i.inbound_shipment_id,
            i.shipment_sn,
            i.shipment_time,
            i.update_time,
            i.logistics_channel_name,
            i.remark
        FROM mdm.product_sku ps
        JOIN dwd.fact_fba_shipment_item fi
          ON fi.product_sku_id = ps.product_sku_id AND fi.is_current
        JOIN dwd.fact_fba_shipment f
          ON f.fba_shipment_id = fi.fba_shipment_id
        JOIN dwd.bridge_lingxing_inbound_shipment_fba b
          ON b.fba_shipment_id = f.fba_shipment_id
        JOIN dwd.fact_lingxing_inbound_shipment i
          ON i.inbound_shipment_id = b.inbound_shipment_id
        WHERE ps.product_style_id = ANY(%s)
          AND i.shipment_status = '1'
        ORDER BY ps.product_style_id, i.inbound_shipment_id,
            i.shipment_time ASC NULLS LAST,
            i.update_time ASC NULLS LAST""",
        (sorted(style_ids),),
    ).fetchall()
    shipments: dict[int, list[Shipment]] = {}
    for (
        style_id, shipment_id, shipment_sn, shipment_time, update_time,
        channel, remark,
    ) in rows:
        shipments.setdefault(int(style_id), []).append(
            Shipment(
                style_id=int(style_id),
                shipment_sn=shipment_sn,
                shipment_time=shipment_time,
                update_time=update_time,
                inbound_shipment_id=int(shipment_id),
                logistics_channel_name=(channel or "").strip() or None,
                remark=(remark or "").strip() or None,
            )
        )
    for style_shipments in shipments.values():
        style_shipments.sort(key=Shipment.sort_key)
    return shipments


def is_west_postal_code(value: Any) -> bool:
    text = _cell_text(value).strip()
    return text[:1] in ("7", "8", "9")


def fetch_west_fba_candidates(
    connection: Any,
    style_ids: set[int],
) -> dict[int, list[WestFbaCandidate]]:
    """查已发货单下收货邮编首位为 7/8/9 的 FBA 货件。"""
    if not style_ids:
        return {}
    rows = connection.execute(
        """SELECT DISTINCT ON (
                ps.product_style_id, i.inbound_shipment_id, f.fba_shipment_id
            )
            ps.product_style_id,
            i.inbound_shipment_id,
            i.shipment_time,
            i.update_time,
            f.fba_shipment_id,
            f.shipment_number,
            btrim(f.ship_to_address->>'postal_code') AS postal_code
        FROM mdm.product_sku ps
        JOIN dwd.fact_fba_shipment_item fi
          ON fi.product_sku_id = ps.product_sku_id AND fi.is_current
        JOIN dwd.fact_fba_shipment f
          ON f.fba_shipment_id = fi.fba_shipment_id
        JOIN dwd.bridge_lingxing_inbound_shipment_fba b
          ON b.fba_shipment_id = f.fba_shipment_id
        JOIN dwd.fact_lingxing_inbound_shipment i
          ON i.inbound_shipment_id = b.inbound_shipment_id
        WHERE ps.product_style_id = ANY(%s)
          AND i.shipment_status = '1'
          AND left(btrim(coalesce(f.ship_to_address->>'postal_code', '')), 1)
              IN ('7', '8', '9')
        ORDER BY ps.product_style_id, i.inbound_shipment_id, f.fba_shipment_id,
            i.shipment_time ASC NULLS LAST""",
        (sorted(style_ids),),
    ).fetchall()
    candidates: dict[int, list[WestFbaCandidate]] = {}
    for (
        style_id, inbound_id, shipment_time, update_time,
        fba_shipment_id, shipment_number, postal_code,
    ) in rows:
        if not is_west_postal_code(postal_code):
            continue
        candidates.setdefault(int(style_id), []).append(
            WestFbaCandidate(
                style_id=int(style_id),
                inbound_shipment_id=int(inbound_id),
                shipment_time=shipment_time,
                update_time=update_time,
                fba_shipment_id=int(fba_shipment_id),
                shipment_number=(shipment_number or "").strip(),
                postal_code=(postal_code or "").strip() or None,
            )
        )
    return candidates


def fetch_fba_availability(
    connection: Any,
    style_ids: set[int],
) -> dict[int, FbaAvailability]:
    """按款号汇总 FBA 货件，用于解释未匹配原因。"""
    if not style_ids:
        return {}
    rows = connection.execute(
        """SELECT ps.product_style_id,
            count(DISTINCT f.fba_shipment_id) AS fba_count,
            count(DISTINCT f.fba_shipment_id) FILTER (
                WHERE i.shipment_status = '1'
            ) AS shipped_count,
            count(DISTINCT f.fba_shipment_id) FILTER (
                WHERE i.shipment_status = '1'
                  AND nullif(btrim(f.ship_to_address->>'postal_code'), '')
                      IS NOT NULL
            ) AS shipped_postal_count,
            count(DISTINCT f.fba_shipment_id) FILTER (
                WHERE i.shipment_status = '1'
                  AND left(
                      btrim(coalesce(f.ship_to_address->>'postal_code', '')), 1
                  ) IN ('7', '8', '9')
            ) AS shipped_west_count,
            count(DISTINCT f.fba_shipment_id) FILTER (
                WHERE i.shipment_status = '1'
                  AND left(
                      btrim(coalesce(f.ship_to_address->>'postal_code', '')), 1
                  ) IN ('7', '8', '9')
                  AND nullif(btrim(f.shipment_number), '') IS NOT NULL
            ) AS shipped_west_number_count,
            array_agg(DISTINCT nullif(
                btrim(f.ship_to_address->>'postal_code'), ''
            )) FILTER (
                WHERE i.shipment_status = '1'
            ) AS shipped_postals,
            array_agg(DISTINCT i.shipment_status) FILTER (
                WHERE i.shipment_status IS NOT NULL
            ) AS statuses
        FROM mdm.product_sku ps
        JOIN dwd.fact_fba_shipment_item fi
          ON fi.product_sku_id = ps.product_sku_id AND fi.is_current
        JOIN dwd.fact_fba_shipment f
          ON f.fba_shipment_id = fi.fba_shipment_id
        LEFT JOIN dwd.bridge_lingxing_inbound_shipment_fba b
          ON b.fba_shipment_id = f.fba_shipment_id
        LEFT JOIN dwd.fact_lingxing_inbound_shipment i
          ON i.inbound_shipment_id = b.inbound_shipment_id
        WHERE ps.product_style_id = ANY(%s)
        GROUP BY ps.product_style_id""",
        (sorted(style_ids),),
    ).fetchall()
    availability: dict[int, FbaAvailability] = {}
    for (
        style_id, fba_count, shipped_count, shipped_postal_count,
        shipped_west_count, shipped_west_number_count, postals, statuses,
    ) in rows:
        availability[int(style_id)] = FbaAvailability(
            style_id=int(style_id),
            fba_count=int(fba_count or 0),
            shipped_count=int(shipped_count or 0),
            shipped_postal_count=int(shipped_postal_count or 0),
            shipped_west_count=int(shipped_west_count or 0),
            shipped_west_number_count=int(shipped_west_number_count or 0),
            postals=tuple(
                sorted(
                    {
                        str(postal).strip()
                        for postal in (postals or [])
                        if postal is not None and str(postal).strip()
                    }
                )
            ),
            statuses=tuple(
                sorted(
                    {
                        str(status)
                        for status in (statuses or [])
                        if status is not None
                    }
                )
            ),
        )
    return availability


def fetch_forwarder_channels(
    connection: Any,
    style_ids: set[int],
) -> dict[tuple[int, int], list[ChannelCandidate]]:
    if not style_ids:
        return {}
    rows = connection.execute(
        """SELECT ps.product_style_id,
            b.inbound_shipment_id,
            l.service_channel,
            count(DISTINCT f.fba_shipment_id) AS fba_count
        FROM mdm.product_sku ps
        JOIN dwd.fact_fba_shipment_item fi
          ON fi.product_sku_id = ps.product_sku_id AND fi.is_current
        JOIN dwd.fact_fba_shipment f
          ON f.fba_shipment_id = fi.fba_shipment_id
        JOIN dwd.bridge_lingxing_inbound_shipment_fba b
          ON b.fba_shipment_id = f.fba_shipment_id
        JOIN dwd.fact_logistics_shipment l
          ON l.fba_no = f.shipment_number
        WHERE ps.product_style_id = ANY(%s)
          AND l.service_channel IS NOT NULL
          AND btrim(l.service_channel) <> ''
        GROUP BY 1, 2, 3
        ORDER BY 1, 2, fba_count DESC, 3""",
        (sorted(style_ids),),
    ).fetchall()
    channels: dict[tuple[int, int], list[ChannelCandidate]] = {}
    for style_id, inbound_id, raw, fba_count in rows:
        raw_text = str(raw).strip()
        info = classify_channel(raw_text, source="forwarder")
        if info is None:
            continue
        key = (int(style_id), int(inbound_id))
        channels.setdefault(key, []).append(
            ChannelCandidate(info=info, fba_count=int(fba_count), raw=raw_text)
        )
    return channels


def fetch_fba_name_hints(
    connection: Any,
    style_ids: set[int],
) -> dict[tuple[int, int], list[ChannelCandidate]]:
    if not style_ids:
        return {}
    rows = connection.execute(
        """SELECT ps.product_style_id,
            b.inbound_shipment_id,
            f.shipment_name,
            count(DISTINCT f.fba_shipment_id) AS fba_count
        FROM mdm.product_sku ps
        JOIN dwd.fact_fba_shipment_item fi
          ON fi.product_sku_id = ps.product_sku_id AND fi.is_current
        JOIN dwd.fact_fba_shipment f
          ON f.fba_shipment_id = fi.fba_shipment_id
        JOIN dwd.bridge_lingxing_inbound_shipment_fba b
          ON b.fba_shipment_id = f.fba_shipment_id
        WHERE ps.product_style_id = ANY(%s)
          AND f.shipment_name IS NOT NULL
          AND btrim(f.shipment_name) <> ''
        GROUP BY 1, 2, 3
        ORDER BY 1, 2, fba_count DESC, 3""",
        (sorted(style_ids),),
    ).fetchall()
    hints: dict[tuple[int, int], list[ChannelCandidate]] = {}
    for style_id, inbound_id, raw, fba_count in rows:
        raw_text = str(raw).strip()
        info = classify_channel(raw_text, source="fba_name")
        if info is None or info.method not in RECOGNIZED_METHODS:
            continue
        key = (int(style_id), int(inbound_id))
        hints.setdefault(key, []).append(
            ChannelCandidate(info=info, fba_count=int(fba_count), raw=raw_text)
        )
    return hints


def build_shipment_hints(
    shipment: Shipment,
    name_hints: dict[tuple[int, int], list[ChannelCandidate]],
    style_ids: Iterable[int],
) -> list[ChannelCandidate]:
    hints: list[ChannelCandidate] = []
    remark_info = classify_channel(shipment.remark, source="remark")
    if remark_info is not None and remark_info.method in RECOGNIZED_METHODS:
        hints.append(
            ChannelCandidate(remark_info, 0, remark_info.raw or shipment.remark or "")
        )
    hints.extend(
        aggregate_forwarder_candidates(
            name_hints, style_ids, shipment.inbound_shipment_id
        )
    )
    return hints


def build_shipment_choices(
    style_ids: Iterable[int],
    shipments_by_style: dict[int, list[Shipment]],
    forwarder: dict[tuple[int, int], list[ChannelCandidate]],
    name_hints: dict[tuple[int, int], list[ChannelCandidate]],
    existing: dict[str, Any] | None = None,
) -> list[ShipmentChoice]:
    by_inbound: dict[int, Shipment] = {}
    styles_by_inbound: dict[int, set[int]] = {}
    for style_id in style_ids:
        for item in shipments_by_style.get(style_id, []):
            by_inbound.setdefault(item.inbound_shipment_id, item)
            styles_by_inbound.setdefault(item.inbound_shipment_id, set()).add(style_id)

    choices: list[ShipmentChoice] = []
    for inbound_id, item in by_inbound.items():
        candidates = aggregate_forwarder_candidates(
            forwarder, styles_by_inbound[inbound_id], inbound_id
        )
        hints = build_shipment_hints(
            item, name_hints, styles_by_inbound[inbound_id]
        )
        channel = channel_for_shipment(item, candidates, hints)
        if existing is not None:
            channel = keep_specific_existing_method(item, channel, existing)
        choices.append(
            ShipmentChoice(
                item, tuple(candidates), channel, shipment_eta(item, channel)
            )
        )
    return choices


def select_earliest(shipments: Iterable[Shipment]) -> Shipment | None:
    return min(shipments, key=Shipment.sort_key, default=None)


def shipment_eta(
    shipment: Shipment,
    channel: ChannelInfo | None,
) -> datetime | None:
    if (
        shipment.shipment_time is None
        or channel is None
        or channel.transit_days is None
    ):
        return None
    return _shanghai(shipment.shipment_time) + timedelta(days=channel.transit_days)


def is_later_express_choice(
    selected: ShipmentChoice | None,
    choices: Iterable[ShipmentChoice],
) -> bool:
    """所选快递是否晚于同款至少一票非快递，用于受控覆盖旧值。"""
    if (
        selected is None
        or selected.channel is None
        or selected.channel.method != "快递"
        or selected.shipment.shipment_time is None
    ):
        return False
    selected_time = _shanghai(selected.shipment.shipment_time)
    return any(
        choice.shipment.inbound_shipment_id
        != selected.shipment.inbound_shipment_id
        and (choice.channel is None or choice.channel.method != "快递")
        and choice.shipment.shipment_time is not None
        and _shanghai(choice.shipment.shipment_time) < selected_time
        for choice in choices
    )


def select_earliest_arrival(
    choices: Iterable[ShipmentChoice],
) -> ShipmentChoice | None:
    """后续快递优先；没有快递时仍取预计最早到仓的一票。"""
    choice_list = list(choices)
    express = [
        choice
        for choice in choice_list
        if choice.channel is not None and choice.channel.method == "快递"
    ]
    if express:
        def express_key(choice: ShipmentChoice) -> tuple[Any, ...]:
            shipment = choice.shipment
            return (
                shipment.shipment_time is not None,
                _shanghai(shipment.shipment_time)
                if shipment.shipment_time is not None
                else datetime.min.replace(tzinfo=SHANGHAI),
                shipment.update_time is not None,
                _shanghai(shipment.update_time)
                if shipment.update_time is not None
                else datetime.min.replace(tzinfo=SHANGHAI),
                shipment.inbound_shipment_id,
            )

        return max(express, key=express_key)

    def sort_key(choice: ShipmentChoice) -> tuple[Any, ...]:
        shipment = choice.shipment
        return (
            choice.eta is None,
            choice.eta or datetime.max.replace(tzinfo=SHANGHAI),
            shipment.shipment_time is None,
            shipment.shipment_time or datetime.max.replace(tzinfo=SHANGHAI),
            shipment.update_time is None,
            shipment.update_time or datetime.min.replace(tzinfo=SHANGHAI),
            shipment.inbound_shipment_id,
        )

    return min(choice_list, key=sort_key, default=None)


def _fba_number_key(value: str) -> tuple[tuple[int, Any], ...]:
    """FBA 号自然排序键，兼容固定长度编号和带数字后缀的编号。"""
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in re.split(r"(\d+)", value.strip().upper())
        if part
    )


def select_west_fba(
    candidates: Iterable[WestFbaCandidate],
    *,
    preferred_inbound_id: int | None = None,
) -> WestFbaCandidate | None:
    """快递优先时取指定发货单；否则沿用最早发货单，再选 FBA 号。"""
    deduped: dict[tuple[int, int, str], WestFbaCandidate] = {}
    for candidate in candidates:
        number = normalize_text(candidate.shipment_number)
        if not number:
            continue
        key = (
            candidate.inbound_shipment_id,
            candidate.fba_shipment_id,
            number,
        )
        deduped.setdefault(key, candidate)
    if not deduped:
        return None

    by_inbound: dict[int, list[WestFbaCandidate]] = {}
    for candidate in deduped.values():
        by_inbound.setdefault(candidate.inbound_shipment_id, []).append(candidate)

    def shipment_key(item: tuple[int, list[WestFbaCandidate]]) -> tuple[Any, ...]:
        group = item[1]
        shipment_time = group[0].shipment_time
        update_time = group[0].update_time
        return (
            shipment_time is None,
            _shanghai(shipment_time)
            if shipment_time is not None
            else datetime.max.replace(tzinfo=SHANGHAI),
            update_time is None,
            _shanghai(update_time)
            if update_time is not None
            else datetime.min.replace(tzinfo=SHANGHAI),
            item[0],
        )

    if preferred_inbound_id in by_inbound:
        group = by_inbound[preferred_inbound_id]
    else:
        _, group = min(by_inbound.items(), key=shipment_key)

    def fba_key(candidate: WestFbaCandidate) -> tuple[Any, ...]:
        return (_fba_number_key(candidate.shipment_number), candidate.fba_shipment_id)

    if FBA_NUMBER_ORDER == "min":
        return min(group, key=fba_key)
    return max(group, key=fba_key)


def aggregate_forwarder_candidates(
    forwarder: dict[tuple[int, int], list[ChannelCandidate]],
    style_ids: Iterable[int],
    inbound_shipment_id: int,
) -> list[ChannelCandidate]:
    by_raw: dict[str, tuple[ChannelInfo, int]] = {}
    for style_id in style_ids:
        for candidate in forwarder.get((style_id, inbound_shipment_id), []):
            existing = by_raw.get(candidate.raw)
            if existing is None or candidate.fba_count > existing[1]:
                by_raw[candidate.raw] = (candidate.info, candidate.fba_count)
    return [
        ChannelCandidate(info=info, fba_count=count, raw=raw)
        for raw, (info, count) in by_raw.items()
    ]


def classify_delivery(text: str) -> str | None:
    normalized = text.upper()
    if "整柜直送" in normalized:
        return "直送"
    if "卡派" in normalized or "海卡" in normalized:
        return "卡派"
    if "直送" in normalized:
        return "直送"
    # 海派按行业习惯指海运尾程快递派送
    if "海派" in normalized:
        return "快递"
    if any(keyword in normalized for keyword in EXPRESS_KEYWORDS):
        return "快递"
    return None


def classify_channel(channel: str | None, source: str = "inbound") -> ChannelInfo | None:
    if not channel:
        return None
    raw = unicodedata.normalize("NFKC", channel).strip()
    text = raw.upper()
    if not text:
        return None
    delivery = classify_delivery(text)
    if "AWD" in text:
        return ChannelInfo("AWD", delivery, 30, raw, source)
    if AGL_PATTERN.search(text):
        return ChannelInfo("AGL", delivery, 10, raw, source)
    if "铁路" in text:
        return ChannelInfo("铁路", delivery, 35, raw, source)
    if "卡航" in text:
        return ChannelInfo("卡航", delivery, None, raw, source)
    if any(keyword in text for keyword in ("空运", "空派", "空加派")):
        return ChannelInfo("空运", delivery, 10, raw, source)
    if any(keyword in text for keyword in SEA_KEYWORDS):
        if any(keyword in text for keyword in FAST_BOAT_KEYWORDS):
            return ChannelInfo("海运-快船", delivery, 25, raw, source)
        if any(keyword in text for keyword in SLOW_BOAT_KEYWORDS):
            return ChannelInfo("海运-慢船", delivery, 35, raw, source)
        return ChannelInfo("海运", delivery, 30, raw, source)
    if any(keyword in text for keyword in EXPRESS_KEYWORDS):
        return ChannelInfo("快递", delivery, 10, raw, source)
    return ChannelInfo(raw, delivery, None, raw, source)


def select_forwarder_channel(
    candidates: Iterable[ChannelCandidate],
    shipment_time: datetime | None,
) -> ChannelInfo | None:
    candidate_list = list(candidates)
    if not candidate_list:
        return None

    def sort_key(candidate: ChannelCandidate) -> tuple[Any, ...]:
        if candidate.info.transit_days is None:
            eta = datetime.max.replace(tzinfo=SHANGHAI)
        elif shipment_time is not None:
            eta = _shanghai(shipment_time) + timedelta(days=candidate.info.transit_days)
        else:
            eta = datetime.min.replace(tzinfo=SHANGHAI) + timedelta(
                days=candidate.info.transit_days
            )
        return (eta, -candidate.fba_count, candidate.raw)

    return min(candidate_list, key=sort_key).info


def channel_for_shipment(
    shipment: Shipment,
    candidates: Iterable[ChannelCandidate],
    hints: Iterable[ChannelCandidate] = (),
) -> ChannelInfo | None:
    inbound = classify_channel(shipment.logistics_channel_name)
    forward = select_forwarder_channel(candidates, shipment.shipment_time)
    hint = select_forwarder_channel(hints, shipment.shipment_time)
    if inbound is not None and inbound.method in NON_SEA_INBOUND:
        delivery = inbound.delivery
        for refinement in (forward, hint):
            if refinement is None:
                continue
            same_mode = {
                "AWD": True,
                "AGL": refinement.method == "AGL",
                "空运": refinement.method in ("空运", "快递"),
                "快递": refinement.method in ("空运", "快递"),
                "铁路": refinement.method == "铁路",
            }
            if same_mode.get(inbound.method, False):
                delivery = refinement.delivery or delivery
        return ChannelInfo(
            inbound.method, delivery, inbound.transit_days, inbound.raw, "inbound"
        )
    if forward is not None and (
        inbound is None or forward.method in RECOGNIZED_METHODS
    ):
        return forward
    if hint is not None and (
        inbound is None
        or inbound.method not in RECOGNIZED_METHODS
        or inbound.method == "海运"
    ):
        return hint
    if inbound is not None:
        return inbound
    return forward or hint


def transit_days(channel: str | None) -> int | None:
    info = classify_channel(channel)
    return info.transit_days if info else None


def _shanghai(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=SHANGHAI)
    return value.astimezone(SHANGHAI)


def build_managed_values(
    shipment: Shipment,
    channel: ChannelInfo | None = None,
) -> dict[str, str]:
    if channel is None:
        channel = classify_channel(shipment.logistics_channel_name)
    values: dict[str, str] = {}
    shipped_at = _shanghai(shipment.shipment_time) if shipment.shipment_time else None
    if shipped_at is not None:
        values[FIELD_SHIPPED_AT] = shipped_at.strftime(DATETIME_FORMAT)
    if channel is None or not channel.method:
        return values
    values[FIELD_METHOD] = channel.method
    if channel.delivery:
        values[FIELD_DELIVERY] = channel.delivery
    if channel.transit_days is not None and shipped_at is not None:
        values[FIELD_ARRIVAL] = (
            shipped_at + timedelta(days=channel.transit_days)
        ).strftime(DATETIME_FORMAT)
    return values


def build_fba_managed_values(fba_number: Any) -> dict[str, str]:
    number = normalize_text_cell(fba_number)
    return {FIELD_FBA_WEST: number} if number else {}


def parse_datetime_cell(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value) / 1000, tz=SHANGHAI)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for fmt in (DATETIME_FORMAT, "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=SHANGHAI)
            except ValueError:
                continue
        return None
    return _shanghai(parsed)


def normalize_datetime_cell(value: Any) -> str | None:
    parsed = parse_datetime_cell(value)
    return parsed.strftime(DATETIME_FORMAT) if parsed else None


def normalize_select_cell(value: Any) -> str | None:
    text = _cell_text(value).strip()
    return text or None


def normalize_text_cell(value: Any) -> str | None:
    text = normalize_text(value)
    return text or None


def preserve_existing_values(
    managed: dict[str, str],
    existing: dict[str, Any],
) -> dict[str, str]:
    """托管字段只补空，已有值一律不覆盖。"""
    return {
        field_id: value
        for field_id, value in managed.items()
        if _normalize_for(field_id, existing.get(field_id)) is None
    }


def keep_specific_existing_method(
    shipment: Shipment,
    channel: ChannelInfo | None,
    existing: dict[str, Any],
) -> ChannelInfo | None:
    """同一票货仅由泛化海运或备注/货件名推断时，保留已人工细化的快船/慢船。"""
    if channel is None:
        return channel
    unreliable = channel.source in ("remark", "fba_name") or (
        channel.source == "inbound" and channel.method == "海运"
    )
    if not unreliable:
        return channel
    method = normalize_select_cell(existing.get(FIELD_METHOD))
    if method not in SPECIFIC_SEA_METHODS:
        return channel
    shipped_at = (
        _shanghai(shipment.shipment_time).strftime(DATETIME_FORMAT)
        if shipment.shipment_time
        else None
    )
    if normalize_datetime_cell(existing.get(FIELD_SHIPPED_AT)) != shipped_at:
        return channel
    days = transit_days(method)
    if days is None:
        return channel
    return ChannelInfo(
        method,
        normalize_select_cell(existing.get(FIELD_DELIVERY)) or channel.delivery,
        days,
        channel.raw,
        "existing",
    )


def _normalize_for(field_id: str, value: Any) -> str | None:
    if field_id in (FIELD_METHOD, FIELD_DELIVERY):
        return normalize_select_cell(value)
    if EXPECTED_FIELD_TYPES.get(field_id) == "text":
        return normalize_text_cell(value)
    return normalize_datetime_cell(value)


def build_patch(current: dict[str, Any], managed: dict[str, str]) -> dict[str, str]:
    patch: dict[str, str] = {}
    for field_id, new_value in managed.items():
        if new_value is None or new_value == "":
            continue
        if _normalize_for(field_id, current.get(field_id)) != _normalize_for(field_id, new_value):
            patch[field_id] = new_value
    return patch


def write_patch(record_id: str, patch: dict[str, str]) -> None:
    payload = {FIELD_NAMES[field_id]: value for field_id, value in patch.items()}
    run_lark([
        "base", "+record-upsert",
        "--base-token", BASE_TOKEN,
        "--table-id", TABLE_ID,
        "--record-id", record_id,
        "--json", json.dumps(payload, ensure_ascii=False),
    ])


def _verify_problems(
    expected: dict[str, dict[str, str]],
    current_rows: dict[str, dict[str, Any]],
) -> list[str]:
    problems: list[str] = []
    for record_id, patch in expected.items():
        row = current_rows.get(record_id)
        if row is None:
            problems.append(f"{record_id} 回读缺失")
            continue
        for field_id, value in patch.items():
            actual = _normalize_for(field_id, row.get(field_id))
            wanted = _normalize_for(field_id, value)
            if actual != wanted:
                problems.append(
                    f"{record_id} {FIELD_NAMES[field_id]} 回读为 {actual!r}，预期 {wanted!r}"
                )
    return problems


def verify_updates(
    expected: dict[str, dict[str, str]],
    *,
    view_id: str = VIEW_ID,
    field_order: Iterable[str] = READ_FIELD_ORDER,
) -> None:
    if not expected:
        return
    problems: list[str] = []
    for attempt in range(len(VERIFY_RETRY_DELAYS) + 1):
        current_rows = {
            record_id: row
            for record_id, row in list_view_rows(
                view_id=view_id, field_order=field_order
            )
        }
        problems = _verify_problems(expected, current_rows)
        if not problems:
            if attempt:
                print(f"回读重试第{attempt}次后对账通过", flush=True)
            return
        if attempt < len(VERIFY_RETRY_DELAYS):
            print(
                f"写后回读不一致({len(problems)}项)，"
                f"{VERIFY_RETRY_DELAYS[attempt]:.0f}秒后重读: {problems[0]}",
                flush=True,
            )
            time.sleep(VERIFY_RETRY_DELAYS[attempt])
    raise RuntimeError("写后回读校验失败: " + "; ".join(problems[:20]))


def fetch_inbound_id_by_fba_number(
    connection: Any,
    fba_numbers: Iterable[Any],
) -> dict[str, int]:
    """FBA 号 → 所属发货单，用于把托管字段锚定到同一票。"""
    numbers = sorted({
        normalize_text_cell(number)
        for number in fba_numbers
        if normalize_text_cell(number)
    })
    if not numbers:
        return {}
    rows = connection.execute(
        """SELECT DISTINCT ON (upper(btrim(f.shipment_number)))
            upper(btrim(f.shipment_number)) AS number,
            b.inbound_shipment_id
        FROM dwd.fact_fba_shipment f
        JOIN dwd.bridge_lingxing_inbound_shipment_fba b
          ON b.fba_shipment_id = f.fba_shipment_id
        WHERE upper(btrim(f.shipment_number)) = ANY(%s)
        ORDER BY upper(btrim(f.shipment_number)), b.inbound_shipment_id""",
        (numbers,),
    ).fetchall()
    return {str(number): int(inbound_id) for number, inbound_id in rows}


def select_choice_for_inbound(
    choices: Iterable[ShipmentChoice],
    inbound_id: int | None,
) -> ShipmentChoice | None:
    """把已填的「已发货件-美西」锚定到所属发货单，避免同一行混用两票数据。"""
    if inbound_id is None:
        return None
    for choice in choices:
        if choice.shipment.inbound_shipment_id == inbound_id:
            return choice
    return None


def _style_ids_for_cells(
    resolutions: dict[str, CellResolution],
    cells: Iterable[str],
) -> set[int]:
    style_ids: set[int] = set()
    for text in cells:
        resolution = resolutions.get(text)
        if resolution is not None:
            style_ids.update(resolution.styles)
    return style_ids


def _format_inbound_statuses(statuses: Iterable[str]) -> str:
    return "、".join(
        INBOUND_STATUS_NAMES.get(str(status), str(status)) for status in statuses
    )


def classify_unmatched_reason(
    availability: FbaAvailability | None,
    *,
    part_text: str,
    resolution_failed: bool = False,
) -> str:
    """解释某一行「已发货件-美西」为空且没有可填 FBA 的原因。"""
    if not part_text.strip():
        return "料号为空"
    if resolution_failed:
        return "料号无法解析到款号"
    if availability is None or availability.fba_count == 0:
        return "无FBA货件"
    if availability.shipped_count == 0:
        if not availability.statuses:
            return "FBA货件未关联发货单"
        return (
            "发货单未发货（状态："
            f"{_format_inbound_statuses(availability.statuses)}）"
        )
    if availability.shipped_west_number_count > 0:
        return "有7/8/9候选但未选出FBA（数据异常）"
    if availability.shipped_west_count > 0:
        return "7/8/9候选FBA号为空"
    if availability.shipped_postal_count == 0:
        return "已发货FBA收货邮编缺失"
    shown = "、".join(availability.postals[:8])
    if len(availability.postals) > 8:
        shown += f" 等 {len(availability.postals)} 个"
    return f"已发货FBA收货邮编无7/8/9（实际：{shown}）"


def format_unmatched_message(
    unmatched: dict[str, str],
    *,
    generated_at: datetime | None = None,
    limit: int = 100,
) -> str:
    now = _shanghai(generated_at or datetime.now(SHANGHAI))
    groups: dict[str, list[str]] = {}
    for part, reason in unmatched.items():
        groups.setdefault(reason, []).append(part)
    lines = [
        f"设计需求「已发货件-美西」未匹配清单（{now:%Y-%m-%d %H:%M}）",
        f"共 {len(unmatched)} 条：料号无法匹配到邮编首位 7/8/9 的已发货 FBA。",
        "已有人工值的行不在清单内；清单有变化时才会再次通知。",
    ]
    shown = 0
    for reason in sorted(groups, key=lambda item: (-len(groups[item]), item)):
        lines.append("")
        lines.append(f"【{reason}】{len(groups[reason])} 条")
        for part in sorted(groups[reason]):
            if shown >= limit:
                break
            lines.append(part)
            shown += 1
        if shown >= limit:
            break
    remaining = len(unmatched) - shown
    if remaining > 0:
        lines.append("")
        lines.append(f"另有 {remaining} 条未在消息中列出。")
    return "\n".join(lines)


def _unmatched_state_path() -> Path:
    override = os.environ.get(UNMATCHED_STATE_PATH_ENV, "").strip()
    return Path(override) if override else DEFAULT_UNMATCHED_STATE_PATH


def load_unmatched_state() -> dict[str, str]:
    path = _unmatched_state_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        print(f"未匹配通知状态读取失败，按首次运行处理: {error}", flush=True)
        return {}
    items = payload.get("unmatched") if isinstance(payload, dict) else None
    if not isinstance(items, dict):
        return {}
    return {
        str(key).strip(): str(value)
        for key, value in items.items()
        if str(key).strip()
    }


def save_unmatched_state(unmatched: dict[str, str]) -> None:
    path = _unmatched_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = {
        "version": 1,
        "updated_at": _shanghai(datetime.now(SHANGHAI)).strftime(DATETIME_FORMAT),
        "unmatched": dict(sorted(unmatched.items())),
    }
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temp, path)


def send_unmatched_message(text: str) -> None:
    # 内容含时间戳，同一分钟内重试可被幂等键去重；状态写失败重跑也不会重复打扰。
    idempotency_key = hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
    _run_lark(
        [
            "im", "+messages-send",
            "--user-id", ZHAO_OPEN_ID,
            "--text", text,
            "--idempotency-key", idempotency_key,
        ],
        "bot",
    )


def notify_unmatched_if_changed(unmatched: dict[str, str]) -> bool:
    """清单变化时私聊员工庚；首次非空也发送，清单恢复为空时发一次解除通知。"""
    previous = load_unmatched_state()
    current = {
        str(part).strip(): str(reason)
        for part, reason in unmatched.items()
        if str(part).strip()
    }
    if current == previous:
        print(
            f"未匹配清单无变化，不发送通知: count={len(current)}",
            flush=True,
        )
        return False
    if current:
        text = format_unmatched_message(current)
    else:
        text = "\n".join((
            "设计需求「已发货件-美西」已全部匹配",
            "上一期未匹配清单中的款号现在都能匹配到邮编首位 7/8/9 的已发货 FBA。",
        ))
    send_unmatched_message(text)
    save_unmatched_state(current)
    print(
        "未匹配清单已变化并通知员工庚: "
        f"previous={len(previous)} current={len(current)}",
        flush=True,
    )
    return True


def sync(*, dry_run: bool = False, connection_factory: Any = database_connection) -> Stats:
    stats = Stats()
    validate_target_schema()
    rows = list_view_rows()
    stats.scanned = len(rows)
    print(f"Base 读取完成: records={len(rows)}", flush=True)

    auto_rows = list_view_rows(
        view_id=AUTO_VIEW_ID, field_order=AUTO_READ_FIELD_ORDER
    )
    auto_enabled = any(FIELD_FBA_WEST in row for _, row in auto_rows)
    if auto_enabled:
        stats.auto_scanned = len(auto_rows)
        print(f"自动化视图读取完成: records={len(auto_rows)}", flush=True)
    elif auto_rows:
        print(
            "自动化视图未返回「已发货件-美西」字段，跳过 FBA 阶段",
            flush=True,
        )

    cells = [row[FIELD_PART] for _, row in rows if row[FIELD_PART].strip()]
    auto_cells = (
        [
            row[FIELD_PART]
            for _, row in auto_rows
            if row.get(FIELD_PART, "").strip()
        ]
        if auto_enabled
        else []
    )
    all_cells = list(dict.fromkeys([*cells, *auto_cells]))

    with connection_factory(profile="sync") as connection:
        resolutions = resolve_styles(connection, all_cells)
        style_ids = _style_ids_for_cells(resolutions, cells)
        auto_style_ids = _style_ids_for_cells(resolutions, auto_cells)
        operational_style_ids = style_ids | auto_style_ids
        shipments_by_style = fetch_shipments(connection, operational_style_ids)
        forwarder = fetch_forwarder_channels(connection, operational_style_ids)
        name_hints = fetch_fba_name_hints(connection, operational_style_ids)
        west_candidates = (
            fetch_west_fba_candidates(connection, auto_style_ids)
            if auto_enabled
            else {}
        )
        fba_availability = (
            fetch_fba_availability(connection, auto_style_ids)
            if auto_enabled
            else {}
        )

    # 已有人工「已发货件-美西」的行，其托管字段必须来自该 FBA 花属的发货单。
    existing_fba_by_record = {
        record_id: normalize_text_cell(row.get(FIELD_FBA_WEST))
        for record_id, row in rows
    }
    with connection_factory(profile="sync") as anchor_connection:
        inbound_by_fba = fetch_inbound_id_by_fba_number(
            anchor_connection,
            [number for number in existing_fba_by_record.values() if number],
        )

    plans: list[tuple[str, dict[str, str]]] = []
    expected: dict[str, dict[str, str]] = {}
    for record_id, row in rows:
        text = row[FIELD_PART]
        if not text.strip():
            stats.unmatched += 1
            continue
        resolution = resolutions.get(text)
        if resolution is None or not resolution.styles:
            stats.unmatched += 1
            if resolution and resolution.ambiguous_digits:
                stats.ambiguous_digits += 1
            continue
        stats.resolved += 1
        choices = build_shipment_choices(
            resolution.styles,
            shipments_by_style,
            forwarder,
            name_hints,
            row,
        )
        if not choices:
            stats.missing_in_db += 1
            continue
        anchored = select_choice_for_inbound(
            choices,
            inbound_by_fba.get(
                existing_fba_by_record.get(record_id) or ""
            ),
        )
        if anchored is not None:
            stats.anchored_to_fba += 1
        choice = anchored or select_earliest_arrival(choices)
        if choice is None:
            stats.missing_in_db += 1
            continue
        shipment = choice.shipment
        candidates = list(choice.candidates)
        channel = choice.channel
        if len(choices) > 1:
            stats.multi_shipment += 1
            earliest_by_time = select_earliest(
                item.shipment for item in choices
            )
            if shipment.inbound_shipment_id != earliest_by_time.inbound_shipment_id:
                stats.arrival_reordered += 1
        if channel is not None and channel.source == "existing":
            stats.kept_specific += 1
        if len(candidates) > 1:
            stats.multi_channel += 1
        if channel is None:
            stats.empty_channel += 1
        else:
            if channel.transit_days is None:
                stats.unknown_channel += 1
            if channel.source == "forwarder":
                stats.forwarder_channel += 1
            if channel.source in ("remark", "fba_name"):
                stats.hint_channel += 1
            if channel.delivery:
                stats.delivery_filled += 1
        managed = build_managed_values(shipment, channel)
        if not is_later_express_choice(choice, choices):
            managed = preserve_existing_values(managed, row)
        patch = build_patch(row, managed)
        if patch:
            stats.changed += 1
            plans.append((record_id, patch))
            expected[record_id] = patch
        else:
            stats.unchanged += 1

    auto_plans: list[tuple[str, dict[str, str]]] = []
    auto_expected: dict[str, dict[str, str]] = {}
    unmatched_blank: dict[str, str] = {}
    if auto_enabled:
        for record_id, row in auto_rows:
            text = row.get(FIELD_PART, "")
            existing = normalize_text_cell(row.get(FIELD_FBA_WEST))
            if existing is not None:
                stats.auto_existing += 1
            if not text.strip():
                stats.auto_unmatched += 1
                if existing is None:
                    unmatched_blank.setdefault(
                        f"（空料号 {record_id}）",
                        classify_unmatched_reason(
                            None, part_text=text, resolution_failed=False
                        ),
                    )
                continue
            resolution = resolutions.get(text)
            if resolution is None or not resolution.styles:
                stats.auto_unmatched += 1
                if existing is None:
                    unmatched_blank.setdefault(
                        text.strip(),
                        classify_unmatched_reason(
                            None, part_text=text, resolution_failed=True
                        ),
                    )
                continue
            stats.auto_resolved += 1
            candidates = [
                candidate
                for style_id in resolution.styles
                for candidate in west_candidates.get(style_id, [])
            ]
            auto_choices = build_shipment_choices(
                resolution.styles,
                shipments_by_style,
                forwarder,
                name_hints,
            )
            preferred_choice = select_earliest_arrival(auto_choices)
            preferred_express_id = (
                preferred_choice.shipment.inbound_shipment_id
                if is_later_express_choice(preferred_choice, auto_choices)
                else None
            )
            chosen = select_west_fba(
                candidates,
                preferred_inbound_id=preferred_express_id,
            )
            if chosen is None:
                stats.auto_no_candidate += 1
                if existing is not None:
                    stats.auto_unchanged += 1
                else:
                    availability = next(
                        (
                            fba_availability[style_id]
                            for style_id in sorted(resolution.styles)
                            if style_id in fba_availability
                        ),
                        None,
                    )
                    unmatched_blank.setdefault(
                        text.strip(),
                        classify_unmatched_reason(
                            availability,
                            part_text=text,
                            resolution_failed=False,
                        ),
                    )
                continue
            stats.auto_has_candidate += 1
            managed = build_fba_managed_values(chosen.shipment_number)
            express_selected = (
                preferred_express_id is not None
                and chosen.inbound_shipment_id == preferred_express_id
            )
            if not express_selected:
                managed = preserve_existing_values(managed, row)
            patch = build_patch(row, managed)
            if patch:
                stats.auto_changed += 1
                auto_plans.append((record_id, patch))
                auto_expected[record_id] = patch
            else:
                stats.auto_unchanged += 1

    print(
        "差异计算完成: "
        f"resolved={stats.resolved} unmatched={stats.unmatched} "
        f"missing_in_db={stats.missing_in_db} changed={stats.changed} "
        f"unchanged={stats.unchanged} empty_channel={stats.empty_channel} "
        f"unknown_channel={stats.unknown_channel} "
        f"forwarder_channel={stats.forwarder_channel} "
        f"hint_channel={stats.hint_channel} "
        f"multi_channel={stats.multi_channel} "
        f"delivery_filled={stats.delivery_filled} "
        f"kept_specific={stats.kept_specific} "
        f"multi_shipment={stats.multi_shipment} "
        f"arrival_reordered={stats.arrival_reordered}",
        flush=True,
    )
    for record_id, patch in plans[:5]:
        readable = ", ".join(f"{FIELD_NAMES[k]}={v}" for k, v in patch.items())
        print(f"样例 {record_id}: {readable}", flush=True)

    if auto_enabled:
        print(
            "FBA 差异计算完成: "
            f"scanned={stats.auto_scanned} resolved={stats.auto_resolved} "
            f"unmatched={stats.auto_unmatched} "
            f"no_candidate={stats.auto_no_candidate} "
            f"has_candidate={stats.auto_has_candidate} "
            f"existing={stats.auto_existing} "
            f"changed={stats.auto_changed} unchanged={stats.auto_unchanged}",
            flush=True,
        )
        for record_id, patch in auto_plans[:5]:
            readable = ", ".join(
                f"{FIELD_NAMES[k]}={v}" for k, v in patch.items()
            )
            print(f"FBA 样例 {record_id}: {readable}", flush=True)
        print(
            f"未匹配空值统计: count={len(unmatched_blank)}",
            flush=True,
        )
        for part, reason in list(unmatched_blank.items())[:5]:
            print(f"未匹配样例: {part} -> {reason}", flush=True)

    if dry_run:
        if auto_enabled:
            print(
                "dry-run: 不发送未匹配通知、不更新通知状态",
                flush=True,
            )
        print("dry-run: 未写入 Base", flush=True)
        return stats

    for index, (record_id, patch) in enumerate(plans, start=1):
        write_patch(record_id, patch)
        stats.written += 1
        if index % 50 == 0 or index == len(plans):
            print(f"写入进度: {index}/{len(plans)}", flush=True)

    verify_updates(expected)
    stats.verified = len(expected)
    print(f"回读校验通过: verified={stats.verified}", flush=True)

    if auto_plans:
        for index, (record_id, patch) in enumerate(auto_plans, start=1):
            write_patch(record_id, patch)
            stats.auto_written += 1
            if index % 50 == 0 or index == len(auto_plans):
                print(f"FBA 写入进度: {index}/{len(auto_plans)}", flush=True)

        verify_updates(
            auto_expected,
            view_id=AUTO_VIEW_ID,
            field_order=AUTO_READ_FIELD_ORDER,
        )
        stats.auto_verified = len(auto_expected)
        print(
            f"FBA 回读校验通过: verified={stats.auto_verified}",
            flush=True,
        )

    if auto_enabled:
        notify_unmatched_if_changed(unmatched_blank)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="回填设计需求登记表的领星发货信息")
    parser.add_argument("--dry-run", action="store_true", help="只读取和计算，不写 Base")
    args = parser.parse_args()

    try:
        stats = sync(dry_run=args.dry_run)
    except Exception as error:
        send_ops_notification(
            "失败",
            "设计需求发货信息同步失败",
            "\n".join((
                "任务: sync-feishu-design-shipping-info",
                f"Base: {BASE_TOKEN}/{TABLE_ID} view={VIEW_ID}",
                f"自动化视图: {AUTO_VIEW_ID}",
                f"错误类型: {type(error).__name__}",
                f"错误详情: {error}",
                "排查命令: journalctl -u company-feishu-design-shipping.service -n 200 --no-pager",
            )),
        )
        raise
    print(
        "同步完成: "
        f"scanned={stats.scanned} resolved={stats.resolved} "
        f"missing_in_db={stats.missing_in_db} written={stats.written} "
        f"unchanged={stats.unchanged} verified={stats.verified} "
        f"auto_scanned={stats.auto_scanned} "
        f"auto_changed={stats.auto_changed} "
        f"auto_written={stats.auto_written} "
        f"auto_verified={stats.auto_verified}",
        flush=True,
    )


if __name__ == "__main__":
    main()
