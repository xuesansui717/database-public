#!/usr/bin/env python3
"""
同步FBA货件数据到飞书Base
将数据库中的FBA货件列表和物流轨迹整合后同步到飞书多维表格
数据范围：默认近4个月货件创建时间；发货日期取物流侧 shipping_at
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

# 添加scripts目录到路径
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from check_connection import database_connection
from notify_ops import send_ops_notification


# 飞书Base配置
FEISHU_BASE_TOKEN = "YOURc4568a787ac219abd161770"
FEISHU_TABLE_ID = "tblf8a41f60a13f1"

# 同步完成后，把来源表的物流信息补到旧的「发货计划+物流跟踪」表；
# 该表的物流商/物流渠道/发货日期是普通字段，不是新版轨迹的 lookup。
TRACKING_BASE_TOKEN = "YOUR4a5d4b0071f1a86be7232fe"
TRACKING_TABLE_ID = "tblffc2209e312b5"
TRACKING_FIELD_MAPPING = {
    "fba_no": "fldfb96de7",
    "provider": "fldf898ad7",
    "service_channel": "fldf266abf",
    "channel_type": "fldffb8f93",
    "delivery_method": "fldfcdc20c",
    "ship_date": "fldf98b8a5",
    "country": "fldf7692e2",
    "system_to": "fldfb9d9d3",
    "store": "fldf98a37c",
    "operator": "fldf180469",
    "operator_name": "fldfa49b11",
    "department": "fldf09cee4",
    "warehouse_code": "fldf84f5c9",
    "box_count": "fldfcbd483",
    "total_quantity": "fldfda60ee",
    "postal_code": "fldf5b7e69",
    "tracking_no": "跟踪单号",
    "shipment_status": "fldfee75cd",
    "delivery_window_start": "fldf9368a5",
    "delivery_window_end": "fldf47a100",
    # 收发差异：领星发货数 - 已收货数。原先只有物流发货仓库的
    # sync_fba_shipments_to_base.py 写它，该 cron 已不在生产运行（最后写入
    # 2026-08-21），字段自 2026-08-21 起长期为空。现改由本脚本按数据库
    # ads.fba_shipment_overview 维护，跟随 07:00/13:00/17:00 出口刷新。
    "shipment_difference": "fldfa36b29",
}
TRACKING_FIELD_NAMES = {
    TRACKING_FIELD_MAPPING["fba_no"]: "FBA号",
    TRACKING_FIELD_MAPPING["provider"]: "物流商",
    TRACKING_FIELD_MAPPING["service_channel"]: "物流渠道",
    TRACKING_FIELD_MAPPING["channel_type"]: "渠道类型",
    TRACKING_FIELD_MAPPING["delivery_method"]: "派送方式",
    TRACKING_FIELD_MAPPING["ship_date"]: "发货日期",
    TRACKING_FIELD_MAPPING["country"]: "国家",
    TRACKING_FIELD_MAPPING["operator"]: "运营",
    TRACKING_FIELD_MAPPING["operator_name"]: "运营姓名",
    TRACKING_FIELD_MAPPING["department"]: "运营.部门",
    TRACKING_FIELD_MAPPING["box_count"]: "箱数",
    TRACKING_FIELD_MAPPING["total_quantity"]: "总数量",
    TRACKING_FIELD_MAPPING["postal_code"]: "邮编",
    TRACKING_FIELD_MAPPING["tracking_no"]: "跟踪单号",
    TRACKING_FIELD_MAPPING["shipment_status"]: "货件状态",
    TRACKING_FIELD_MAPPING["delivery_window_start"]: "开始送达时间",
    TRACKING_FIELD_MAPPING["delivery_window_end"]: "结束送达时间",
    TRACKING_FIELD_MAPPING["shipment_difference"]: "收发差异",
}

# 字段ID映射（从飞书Base获取）
FIELD_MAPPING = {
    "fba_no": "fldf8d827c",          # FBA单号
    "shipment_status": "fldf8179c6",  # 货件状态
    "store": "fldf121a29",            # 店铺
    "service_channel": "fldf6aa80c",  # 收货渠道
    "operator": "fldf64ce76",         # 运营（用户字段）
    "operator_name": "fldf937305",    # 运营姓名（用户不存在时的文字兜底）
    "provider": "fldf85a1a8",         # 货代
    "tracking_no": "fldfbe470e",      # 跟踪单号
    "tracking_info": "fldf318069",    # 轨迹信息
    "system_to": "fldfaf7f50",        # 系统TO（SP发货单号）
    "delivery_time": "fldf3e0197",    # 送达时间
    "country": "fldf52db78",          # 国家
    "ship_date": "fldf1f2343",        # 发货日期
    "warehouse_code": "fldf92b0dc",   # 仓库代码
    "department": "fldfab8f8f",      # 部门（来源表已有字段）
    "arrival_time": "fldfca30aa",     # 到港时间（物流侧预计到港）
    "signed_time": "fldfeeb14d",      # 签收时间（物流侧实际签收）
    "box_count": "fldf2c6eea",         # 箱数（领星箱号数量）
    "total_quantity": "fldf0c486b",    # 总数量（领星当前发货数量）
    "postal_code": "fldf9c130d",       # 邮编（领星收货地址邮编）
}

FIELD_NAMES = {
    FIELD_MAPPING["fba_no"]: "FBA单号",
    FIELD_MAPPING["shipment_status"]: "货件状态",
    FIELD_MAPPING["store"]: "店铺",
    FIELD_MAPPING["service_channel"]: "收货渠道",
    FIELD_MAPPING["operator"]: "运营",
    FIELD_MAPPING["operator_name"]: "运营姓名",
    FIELD_MAPPING["provider"]: "货代",
    FIELD_MAPPING["tracking_no"]: "跟踪单号",
    FIELD_MAPPING["tracking_info"]: "轨迹信息",
    FIELD_MAPPING["system_to"]: "系统TO",
    FIELD_MAPPING["delivery_time"]: "送达时间",
    FIELD_MAPPING["country"]: "国家",
    FIELD_MAPPING["ship_date"]: "发货日期",
    FIELD_MAPPING["warehouse_code"]: "仓库代码",
    FIELD_MAPPING["department"]: "部门",
    FIELD_MAPPING["arrival_time"]: "到港时间",
    FIELD_MAPPING["signed_time"]: "签收时间",
    FIELD_MAPPING["box_count"]: "箱数",
    FIELD_MAPPING["total_quantity"]: "总数量",
    FIELD_MAPPING["postal_code"]: "邮编",
}

FEISHU_APP_ID = os.getenv("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.getenv("FEISHU_APP_SECRET", "")
FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
_token_cache: dict[str, Any] = {"token": "", "expiry": 0.0}
_user_directory_cache: dict[str, str] | None = None
_operator_resolution_errors: dict[str, str] = {}
_unresolved_operator_names: set[str] = set()
_fallback_operator_names: set[str] = set()

# 数据库仍保留这些货件，但飞书物流表不新增、不更新这三类状态。
EXCLUDED_FEISHU_STATUSES = frozenset({"CANCELLED", "DELETED", "DELETE"})

# 物流渠道字段本身没有单独的运输方式/派送方式列，目标表历史口径中
# 「大陆UPS」固定对应「红单 / 快递」。只有明确配置的渠道才自动补写，
# 其他渠道不猜测、不覆盖人工值。
TRACKING_CHANNEL_DEFAULTS = {
    "大陆UPS": {"channel_type": "红单", "delivery_method": "快递"},
}

# 物流跟踪-v2「货件状态」下拉选项。只写已存在的选项，避免自动新增未知状态。
TRACKING_STATUS_OPTIONS = frozenset({
    "CLOSED",
    "RECEIVING",
    "CHECKED_IN",
    "IN_TRANSIT",
    "SHIPPED",
    "DELIVERED",
    "WORKING",
    "READY_TO_SHIP",
    "CANCELLED",
})


def _count_tracking_numbers(value: Any) -> int:
    """统计领星当前箱号聚合文本中的箱号行数。"""
    if value in (None, ""):
        return 0
    if isinstance(value, (list, tuple)):
        return sum(bool(str(item).strip()) for item in value)
    return sum(bool(line.strip()) for line in str(value).splitlines())


def _positive_int(value: Any) -> int | None:
    """箱数/数量的有效值。

    领星对 AGL 等渠道完全没有箱号数据时，接口字段为空、聚合结果是 0；
    0 表示“来源没有数据”，不是“真的 0 箱”，因此统一返回 None，
    避免把 0 当成真实值写进飞书覆盖人工填写的箱数。
    """
    if value is None or value == "":
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


_PLACEHOLDER_TRACKING_NUMBERS = {"", "-", "--", "—"}


def _shipment_difference(
    quantity_shipped: Any,
    quantity_received: Any,
    item_count: Any = None,
) -> int | None:
    """领星口径的「收发差异」：发货总数 - 已收货总数。

    正数=发货多于收货，负数=收货多于发货（亚马逊多收），0=已收齐。

    返回 None 的情况（宁可不写，也不能写错误的值）：

    * 货件还没有任何商品明细（item_count 为 0）：库里总览对这类货件兜底
      成 0/0，直接相减会把“还没数据”写成“差异 0”，而那恰恰是最需要提醒
      运营的一种状态；
    * 货件还在途中（已发货但一件都没收到）：这类差异恒等于发货量，写进去
      会把整表刷成上万条伪差异（实测 695 条 SHIPPED 全部 recv=0），与业务
      理解的“收发差异”不是一回事，等亚马逊开始收货后再由下一班写入。

    判断“已开始收货”必须看总数量，不能看单行：店铺 4424 有 2000 行
    quantity_received=0 但其它行已收，按单行判断会把整货件的差异写成发货量。
    """
    shipped = _positive_int(quantity_shipped)
    if shipped is None:
        return None
    if item_count is not None and _positive_int(item_count) is None:
        return None
    received = quantity_received
    if received is None or received == "":
        received = 0
    try:
        received_value = int(float(received))
    except (TypeError, ValueError):
        return None
    if received_value <= 0:
        return None
    return shipped - received_value


def _split_tracking_numbers(value: Any) -> list[str]:
    """拆分跟踪号文本，过滤占位符并保持首次出现的顺序。

    表里既有换行分隔也有空格/逗号分隔，统一按空白和常见分隔符拆开；
    不含数字的 token（如 UPS/FedEx 标签）直接忽略。
    """
    if value in (None, ""):
        return []
    if isinstance(value, (list, tuple)):
        raw = [str(item) for item in value]
    else:
        raw = (
            str(value)
            .replace("\r", "")
            .replace(",", " ")
            .replace(";", " ")
            .split("\n")
        )
    numbers: list[str] = []
    for line in raw:
        for item in line.split():
            clean = item.strip()
            if (
                clean
                and clean not in _PLACEHOLDER_TRACKING_NUMBERS
                and any(char.isdigit() for char in clean)
                and clean not in numbers
            ):
                numbers.append(clean)
    return numbers


def _tracking_key(number: str) -> str:
    """同一单号用于比较的归一化 key。

    聆风系统单号有 LF0010004290US 和 LF0010004290 两种写法，
    必须视为同一个号，否则合并时会追加出重复行。
    """
    text = number.strip().upper()
    if (
        text.startswith("LF")
        and text.endswith("US")
        and text[2:-2].isdigit()
    ):
        return text[:-2]
    return text


def _looks_like_system_number(number: str) -> bool:
    """识别常见货代系统单号，避免把它们追加到已有真实快递号后面。

    STG 里 shipment_no 和 carrier_tracking_no 相同的行无法通过对比识别，
    这里按已知格式兜底：聆风 LF.../LF...US、方拓 FT...、斑马/深鑫通 SHW...、
    WOS 系 8 位数字（如 10000977）。
    """
    text = number.strip().upper()
    if not text:
        return False
    if text.startswith("LF") and text[2:].isdigit():
        return True
    if text.startswith("LF") and text.endswith("US") and text[2:-2].isdigit():
        return True
    if text.startswith("FT") and any(char.isdigit() for char in text):
        return True
    if text.startswith("SHW") and text[3:].isdigit():
        return True
    if text.isdigit() and len(text) <= 8:
        return True
    return False


def _dedupe_tracking_numbers(numbers: list[str]) -> list[str]:
    """按单号 key 去重；同号的两种写法优先保留带 US 后缀的完整形式。"""
    result: list[str] = []
    positions: dict[str, int] = {}
    for number in numbers:
        key = _tracking_key(number)
        if key not in positions:
            positions[key] = len(result)
            result.append(number)
            continue
        index = positions[key]
        if number.upper().endswith("US") and not result[index].upper().endswith("US"):
            result[index] = number
    return result


def _system_numbers(
    shipment_nos: Any,
    carrier_numbers: Any,
) -> list[str]:
    """只把从未作为 carrier_tracking_no 出现过的 shipment_no 当系统单号。

    很多货代（zebra/chhto/聆风等）的 shipment_no 本身就是快递号，
    直接按 shipment_no 剔除会把真实 UPS 号从目标表里删掉。
    """
    carrier_keys = {
        _tracking_key(number)
        for number in _split_tracking_numbers(carrier_numbers)
    }
    return [
        number
        for number in _split_tracking_numbers(shipment_nos)
        if _tracking_key(number) not in carrier_keys
    ]


def _select_source_tracking(
    ads_value: Any,
    stg_value: Any,
    system_numbers: Any,
) -> tuple[str, list[str]]:
    """优先使用 STG 当前跟踪号，并在有真实号时剔除货代系统单号。"""
    system_nos = _split_tracking_numbers(system_numbers)
    numbers = _dedupe_tracking_numbers(
        _split_tracking_numbers(stg_value)
        or _split_tracking_numbers(ads_value)
    )
    system_keys = {_tracking_key(number) for number in system_nos}
    carrier_numbers = [
        number for number in numbers if _tracking_key(number) not in system_keys
    ]
    # 同一字段里既有系统单号又有真实快递号时，只保留真实快递号；
    # 只有系统单号（卡派）时仍保留兜底。
    real_numbers = [
        number
        for number in carrier_numbers
        if not _looks_like_system_number(number)
    ]
    selected = real_numbers or carrier_numbers or numbers
    return "\n".join(selected), system_nos


def _merge_tracking_numbers(
    target_value: Any,
    source_value: Any,
    system_numbers: Any,
) -> str | None:
    """安全合并跟踪号：只补空/替换系统号，不覆盖已有真实号，永不写空。"""
    source_numbers = _split_tracking_numbers(source_value)
    if not source_numbers:
        return None
    system_keys = {
        _tracking_key(number)
        for number in _split_tracking_numbers(system_numbers)
    }
    source_carrier = [
        number
        for number in source_numbers
        if _tracking_key(number) not in system_keys
    ]
    target_numbers = _split_tracking_numbers(target_value)
    if not target_numbers:
        return "\n".join(source_carrier or source_numbers)

    target_carrier = [
        number
        for number in target_numbers
        if _tracking_key(number) not in system_keys
        and not _looks_like_system_number(number)
    ]
    if not target_carrier:
        # 目标只有系统单号：拿到真实号才替换，否则保持原值。
        # 用单号 key 比较，LF.../LF...US 视为同一个号，避免纯格式改写。
        replacement_keys = {_tracking_key(number) for number in source_carrier}
        target_keys = {_tracking_key(number) for number in target_numbers}
        if (
            source_carrier
            and len(source_carrier) == len(target_numbers)
            and replacement_keys == target_keys
        ):
            return None
        return "\n".join(source_carrier) if source_carrier else None

    merged = list(target_carrier)
    merged_keys = {_tracking_key(number) for number in merged}
    for number in source_carrier:
        if _looks_like_system_number(number):
            continue
        key = _tracking_key(number)
        if key not in merged_keys:
            merged.append(number)
            merged_keys.add(key)
    merged_text = "\n".join(merged)
    if merged_text == "\n".join(target_numbers):
        return None
    return merged_text


def _use_app_identity() -> bool:
    return bool(FEISHU_APP_ID and FEISHU_APP_SECRET)


def _app_token() -> str:
    if _token_cache["token"] and time.time() < _token_cache["expiry"] - 300:
        return str(_token_cache["token"])
    last_error = ""
    response: dict[str, Any] = {}
    for attempt in range(3):
        try:
            response = requests.post(
                f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
                json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
                timeout=15,
            ).json()
            break
        except requests.exceptions.RequestException as error:
            last_error = f"{type(error).__name__}: {error}"
            if attempt < 2:
                time.sleep(min(0.8 * (2**attempt), 8.0))
    if not response:
        raise RuntimeError(f"飞书应用 token 获取失败: {last_error}")
    if response.get("code") != 0:
        raise RuntimeError(f"飞书应用 token 获取失败: {response}")
    _token_cache["token"] = response["tenant_access_token"]
    _token_cache["expiry"] = time.time() + response.get("expire", 7200)
    return str(_token_cache["token"])


def _bitable_request(
    method: str,
    suffix: str = "",
    *,
    retries: int = 4,
    **kwargs: Any,
) -> dict[str, Any]:
    return _bitable_request_for(
        FEISHU_BASE_TOKEN, FEISHU_TABLE_ID, method, suffix,
        retries=retries, **kwargs,
    )


def _bitable_request_for(
    base_token: str,
    table_id: str,
    method: str,
    suffix: str = "",
    *,
    retries: int = 4,
    **kwargs: Any,
) -> dict[str, Any]:
    url = (
        f"{FEISHU_API_BASE}/bitable/v1/apps/{base_token}"
        f"/tables/{table_id}/records{suffix}"
    )
    last_error = ""
    for attempt in range(retries):
        try:
            response = requests.request(
                method,
                url,
                headers={
                    "Authorization": f"Bearer {_app_token()}",
                    "Content-Type": "application/json",
                },
                timeout=30,
                **kwargs,
            )
        except requests.exceptions.RequestException as error:
            # 2026-11-03 17:00 open.feishu.cn 读超时导致整步失败；
            # 网络类异常与业务错误一样纳入同一套退避重试。
            last_error = f"{type(error).__name__}: {error}"
            if attempt < retries - 1:
                time.sleep(min(0.8 * (2**attempt), 8.0))
                continue
            break
        try:
            payload = response.json()
        except ValueError:
            payload = {}
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
        if payload.get("code") == 0:
            return payload
        if payload.get("code") in (99991661, 99991663):
            _token_cache["token"] = ""
        last_error = f"code={payload.get('code')} {payload.get('msg', '')}"
        if attempt < retries - 1:
            time.sleep(min(0.8 * (2**attempt), 8.0))
    raise RuntimeError(f"飞书 Bitable 请求失败: {last_error}")


def _field_names(fields: dict[str, Any]) -> dict[str, Any]:
    return {FIELD_NAMES[field_id]: value for field_id, value in fields.items()}


def fetch_shipments_from_db(months: int = 3) -> list[dict[str, Any]]:
    """从数据库获取指定月数内的FBA货件数据（含物流轨迹）。"""
    if months <= 0:
        raise ValueError("months must be positive")

    with database_connection() as conn:
        cursor = conn.cursor()

        cursor.execute('''
            SELECT
                f.shipment_number AS fba_no,
                f.shipment_status,
                f.store_name,
                f.created_by_username AS created_by,
                l.service_channel,
                f.freight_provider_name AS provider,
                f.freight_tracking_numbers AS tracking_no,
                f.tracking_numbers AS lingxing_tracking_numbers,
                lingxing_boxes.box_count,
                f.quantity_shipped AS total_quantity,
                f.freight_latest_tracking AS tracking_info,
                f.source_created_at AS created_at,
                f.delivery_window_start,
                f.country_name,
                f.ship_to_address->>'postal_code' AS postal_code,
                f.destination_fulfillment_center_id AS warehouse_code,
                l.shipping_at,
                it.shipment_sn,
                l.expected_arrival_at,
                l.delivered_at,
                stg_track.current_tracking_nos,
                stg_track.shipment_nos,
                f.delivery_window_end,
                f.quantity_received,
                f.item_count
            FROM ads.fba_shipment_overview f
            LEFT JOIN ads.logistics_shipment_overview l
              ON l.fba_no = f.shipment_number
            LEFT JOIN ads.fba_shipment_inbound_number it
              ON it.fba_number = f.shipment_number
            LEFT JOIN (
                SELECT
                    d.fba_shipment_id,
                    CASE
                        WHEN jsonb_typeof(s.source_payload->'tracking_number_list') = 'array'
                        THEN jsonb_array_length(s.source_payload->'tracking_number_list')
                    END AS box_count
                FROM dwd.fact_fba_shipment d
                LEFT JOIN stg.lingxing_fba_shipment s
                  ON s.source_account_id = d.source_account_id
                 AND s.source_record_id = d.source_record_id
            ) AS lingxing_boxes
              ON lingxing_boxes.fba_shipment_id = f.fba_shipment_id
            LEFT JOIN (
                SELECT
                    fba_no,
                    string_agg(
                        DISTINCT NULLIF(btrim(shipment_no), ''), E'\n'
                    ) AS shipment_nos,
                    string_agg(
                        DISTINCT NULLIF(btrim(carrier_tracking_no), ''), E'\n'
                    ) AS current_tracking_nos
                FROM stg.logistics_shipment
                WHERE COALESCE(is_cancelled, FALSE) = FALSE
                  AND NULLIF(btrim(fba_no), '') IS NOT NULL
                GROUP BY fba_no
            ) AS stg_track
              ON stg_track.fba_no = f.shipment_number
            WHERE f.source_created_at >= CURRENT_DATE - (%s * INTERVAL '1 month')
              AND COALESCE(f.shipment_status, '') <> ALL(%s)
              AND f.shipment_number IS NOT NULL
            ORDER BY f.source_created_at DESC
        ''', (months, list(EXCLUDED_FEISHU_STATUSES)))

        rows = cursor.fetchall()

        shipments = []
        for row in rows:
            tracking_no, system_numbers = _select_source_tracking(
                row[6], row[20], _system_numbers(row[21], row[20])
            )
            shipments.append({
                "fba_no": row[0],
                "shipment_status": row[1],
                "store_name": row[2],
                "created_by": row[3],  # 运营负责人
                "service_channel": row[4],
                "provider": row[5],
                "tracking_no": tracking_no,
                "system_numbers": system_numbers,
                # 领星箱号即使尚未分配 1Z 跟踪号，也必须计入箱数；
                # 领星没有箱数据（AGL 等）时保持 None，不得用 0 覆盖人工值。
                "box_count": _positive_int(
                    int(row[8])
                    if row[8] is not None
                    else _count_tracking_numbers(row[7])
                ),
                "total_quantity": _positive_int(row[9]),
                "tracking_info": row[10],
                "created_at": row[11],
                "delivery_window_start": row[12],
                "delivery_window_end": row[22],
                "country_name": row[13],
                "postal_code": row[14],  # 领星收货地址邮编
                "warehouse_code": row[15],  # 领星目标亚马逊仓库代码
                "shipping_at": row[16],  # 物流侧实际发货时间
                "system_to": row[17],  # 数据库正式同步的系统TO/SP发货单号
                "expected_arrival_at": row[18],  # 物流侧预计到港时间
                "delivered_at": row[19],  # 物流侧实际签收时间
                "shipment_difference": _shipment_difference(
                    row[9], row[23], row[24]
                ),
            })

        return shipments


def fetch_all_postal_codes_from_db() -> list[dict[str, Any]]:
    """读取数据库总览中的全部 FBA 邮编，供历史补录使用。"""
    with database_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT
                shipment_number AS fba_no,
                ship_to_address->>'postal_code' AS postal_code
            FROM ads.fba_shipment_overview
            WHERE shipment_number IS NOT NULL
        ''')
        return [
            {"fba_no": row[0], "postal_code": row[1]}
            for row in cursor.fetchall()
        ]


def fetch_all_shipment_differences_from_db() -> list[dict[str, Any]]:
    """读取数据库全部 FBA 的收发差异，供物流跟踪历史回填使用。

    不能复用 fetch_shipments_from_db(months=3)：那张表只覆盖最近 3 个月，
    而物流跟踪表里大量历史货件要一次性回填（字段自 2026-08-21 起未更新）。
    """
    with database_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT
                shipment_number AS fba_no,
                quantity_shipped,
                quantity_received,
                item_count
            FROM ads.fba_shipment_overview
            WHERE NULLIF(btrim(shipment_number), '') IS NOT NULL
        ''')
        result = []
        for row in cursor.fetchall():
            difference = _shipment_difference(row[1], row[2], row[3])
            if difference is None:
                continue
            result.append({
                "fba_no": row[0],
                "shipment_difference": difference,
            })
        return result


def fetch_all_tracking_numbers_from_db() -> list[dict[str, Any]]:
    """读取数据库全部的 FBA 当前跟踪号，供物流跟踪历史回填使用。"""
    with database_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT
                fba_no,
                string_agg(
                    DISTINCT NULLIF(btrim(shipment_no), ''), E'\n'
                ) AS shipment_nos,
                string_agg(
                    DISTINCT NULLIF(btrim(carrier_tracking_no), ''), E'\n'
                ) AS current_tracking_nos
            FROM stg.logistics_shipment
            WHERE COALESCE(is_cancelled, FALSE) = FALSE
              AND NULLIF(btrim(fba_no), '') IS NOT NULL
            GROUP BY fba_no
        ''')
        result = []
        for row in cursor.fetchall():
            tracking_no, system_numbers = _select_source_tracking(
                None, row[2], _system_numbers(row[1], row[2])
            )
            result.append({
                "fba_no": row[0],
                "tracking_no": tracking_no,
                "system_numbers": system_numbers,
            })
        return result


# 用户名缓存，避免重复查询
_user_cache: dict[str, str | None] = {}


# 货件状态映射（根据领星FBA系统状态说明）
STATUS_MAPPING = {
    "WORKING": "卖家已创建货件，但尚未发货",
    "READY_TO_SHIP": "货件已就绪，等待承运人取件",
    "SHIPPED": "承运人已取件",
    "IN_TRANSIT": "承运人已通知亚马逊配送中心，如既货件的存在",
    "DELIVERED": "承运人已将货件配送至亚马逊配送中心",
    "CHECK_IN": "货件已在亚马逊配送中心的收货区域登记",
    "RECEIVING": "货件已到达亚马逊配送中心，但有部分商品尚未标记为已收到",
    "CLOSED": "货件已到达亚马逊配送中心，且所有商品已标记为已收到",
    "CANCELLED": "卖家在将货件发送至亚马逊配送中心后取消了货件",
    "DELETED": "卖家在将货件发送至亚马逊配送中心前取消了货件",
    "DELETE": "卖家在将货件发送至亚马逊配送中心前取消了货件",
    "ERROR": "货件出错，但其并非亚马逊处理",
}


def _contact_request(
    method: str,
    suffix: str,
    *,
    retries: int = 3,
    **kwargs: Any,
) -> dict[str, Any]:
    """用企业应用身份访问通讯录接口。"""
    url = f"{FEISHU_API_BASE}{suffix}"
    last_error = ""
    for attempt in range(retries):
        try:
            response = requests.request(
                method,
                url,
                headers={
                    "Authorization": f"Bearer {_app_token()}",
                    "Content-Type": "application/json",
                },
                timeout=30,
                **kwargs,
            )
        except requests.exceptions.RequestException as error:
            last_error = f"{type(error).__name__}: {error}"
            if attempt < retries - 1:
                time.sleep(min(0.8 * (2**attempt), 8.0))
                continue
            break
        try:
            payload = response.json()
        except ValueError:
            payload = {}
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
        if payload.get("code") == 0:
            return payload
        if payload.get("code") in (99991661, 99991663):
            _token_cache["token"] = ""
        last_error = f"code={payload.get('code')} {payload.get('msg', '')}"
        if attempt < retries - 1:
            time.sleep(min(0.8 * (2**attempt), 8.0))
    raise RuntimeError(f"飞书通讯录请求失败: {last_error}")


def _load_user_directory() -> dict[str, str]:
    """读取企业通讯录并建立精确姓名到 open_id 的索引。"""
    global _user_directory_cache
    if _user_directory_cache is not None:
        return _user_directory_cache

    directory: dict[str, str] = {}

    # ``/contact/v3/users`` 的 department_id=0 兼容行为并不是企业根部门，
    # 在当前租户下只会返回应用自身用户。先读取企业根部门，再用每个部门返回的
    # open_department_id 查询用户，才能覆盖应用权限范围内的全部员工。
    department_ids: list[str] = []
    department_page_token: str | None = None
    while True:
        params: dict[str, Any] = {
            "parent_department_id": "0",
            "fetch_child": True,
            "page_size": 50,
            "department_id_type": "open_department_id",
        }
        if department_page_token:
            params["page_token"] = department_page_token
        payload = _contact_request(
            "GET", "/contact/v3/departments", params=params,
        )
        data = payload.get("data") or {}
        for department in data.get("items") or []:
            department_id = department.get("open_department_id")
            if department_id and department_id not in department_ids:
                department_ids.append(str(department_id))
        if not data.get("has_more"):
            break
        department_page_token = (
            data.get("page_token") or data.get("next_page_token")
        )
        if not department_page_token:
            raise RuntimeError("飞书部门接口返回 has_more，但没有下一页 token")

    for department_id in department_ids:
        page_token: str | None = None
        while True:
            params = {
                "department_id": department_id,
                "department_id_type": "open_department_id",
                "fetch_child": True,
                "page_size": 50,
                "user_id_type": "open_id",
            }
            if page_token:
                params["page_token"] = page_token
            payload = _contact_request(
                "GET", "/contact/v3/users", params=params,
            )
            data = payload.get("data") or {}
            for user in data.get("items") or []:
                if user.get("is_frozen") or user.get("is_activated") is False:
                    continue
                user_id = user.get("open_id")
                if not user_id:
                    continue
                for display_name in (
                    user.get("name"),
                    user.get("en_name"),
                    user.get("nickname"),
                ):
                    normalized_name = str(display_name or "").strip()
                    if normalized_name and normalized_name not in directory:
                        directory[normalized_name] = str(user_id)
            if not data.get("has_more"):
                break
            page_token = data.get("page_token") or data.get("next_page_token")
            if not page_token:
                raise RuntimeError("飞书通讯录返回 has_more，但没有下一页 token")

    _user_directory_cache = directory
    print(
        f"✓ 企业应用通讯录加载完成: {len(directory)} 个姓名映射，"
        f"覆盖 {len(department_ids)} 个部门"
    )
    return directory


def _resolve_user_with_cli(name: str) -> str | None:
    """本地人工运行的兼容路径；生产企业应用路径不依赖个人授权。"""
    result = subprocess.run(
        ["lark-cli", "contact", "+search-user", "--query", name, "--as", "user"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"exit={result.returncode}")
    data = json.loads(result.stdout)
    users = data.get("data", {}).get("users", []) if data.get("ok") else []
    if not users:
        return None
    return users[0].get("open_id")


def resolve_user_by_name(name: str) -> str | None:
    """通过姓名解析飞书用户ID；生产使用企业应用通讯录，结果带缓存。"""
    name = str(name).strip() if name else ""
    if not name:
        return None

    # 检查缓存
    if name in _user_cache:
        return _user_cache[name]

    try:
        if _use_app_identity():
            user_id = _load_user_directory().get(name)
        else:
            user_id = _resolve_user_with_cli(name)
        if user_id:
            _user_cache[name] = user_id
            print(f"✓ 解析用户: {name} -> {user_id}")
            return user_id
        _unresolved_operator_names.add(name)
        print(f"警告: 飞书通讯录中找不到运营: {name}", file=sys.stderr)
    except Exception as exc:
        _operator_resolution_errors[name] = str(exc)
        _unresolved_operator_names.add(name)
        print(f"警告: 解析用户 {name} 失败: {exc}", file=sys.stderr)

    # 缓存失败结果，避免重复查询；同步结束时会汇总告警。
    _user_cache[name] = None
    return None


def _reset_operator_resolution_state() -> None:
    _user_cache.clear()
    _operator_resolution_errors.clear()
    _unresolved_operator_names.clear()
    _fallback_operator_names.clear()


def build_cell_value(field_name: str, value: Any) -> dict[str, Any]:
    """构建飞书Base单元格值"""
    if value is None or value == "":
        return None

    # 运营字段是用户类型
    if field_name == "operator":
        user_id = resolve_user_by_name(value)
        if user_id:
            return [{"id": user_id}]
        return None

    # 其他都是文本字段
    return str(value)


def _normalize_cell(field_id: str, value: Any) -> Any:
    """将飞书读取值和待写值归一化，避免无变化记录重复更新。"""
    if value is None or value == "":
        return None
    if field_id in {
        FIELD_MAPPING["delivery_time"],
        FIELD_MAPPING["ship_date"],
        FIELD_MAPPING["arrival_time"],
        FIELD_MAPPING["signed_time"],
        TRACKING_FIELD_MAPPING["ship_date"],
        TRACKING_FIELD_MAPPING["delivery_window_start"],
        TRACKING_FIELD_MAPPING["delivery_window_end"],
    }:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return int(parsed.timestamp() * 1000)
        return int(value)
    if field_id == FIELD_MAPPING["operator"] and isinstance(value, list):
        return tuple(sorted(str(item.get("id")) for item in value if item.get("id")))
    if field_id in {
        FIELD_MAPPING["box_count"],
        FIELD_MAPPING["total_quantity"],
        TRACKING_FIELD_MAPPING["box_count"],
        TRACKING_FIELD_MAPPING["total_quantity"],
        TRACKING_FIELD_MAPPING["shipment_difference"],
    }:
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return value
    return value


def list_existing_fba_records() -> dict[str, tuple[str, dict[str, Any]]]:
    """读取目标 Base 的 FBA 单号、record_id 和当前可写字段值。"""
    records: dict[str, tuple[str, dict[str, Any]]] = {}
    if _use_app_identity():
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"page_size": 500}
            if page_token:
                params["page_token"] = page_token
            payload = _bitable_request("GET", params=params).get("data", {})
            for item in payload.get("items") or []:
                source = item.get("fields") or {}
                current = {
                    field_id: source.get(field_name)
                    for field_id, field_name in FIELD_NAMES.items()
                }
                fba_no = current.get(FIELD_MAPPING["fba_no"])
                if isinstance(fba_no, list):
                    fba_no = "".join(
                        part.get("text", "")
                        for part in fba_no
                        if isinstance(part, dict)
                    )
                if fba_no:
                    records.setdefault(
                        str(fba_no).strip(),
                        (str(item["record_id"]), current),
                    )
            if not payload.get("has_more"):
                break
            page_token = payload.get("page_token")
        return records

    offset = 0

    while True:
        command = [
            "lark-cli", "base", "+record-list",
            "--base-token", FEISHU_BASE_TOKEN,
            "--table-id", FEISHU_TABLE_ID,
            "--offset", str(offset),
            "--limit", "200",
            "--format", "json",
            "--as", "user",
        ]
        for field_id in FEISHU_READ_FIELD_ORDER:
            command.extend(("--field-id", field_id))
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
        )
        start = result.stdout.find("{")
        if start < 0:
            break

        payload = json.loads(result.stdout[start:]).get("data", {})
        rows = payload.get("data") or []
        record_ids = payload.get("record_id_list") or []
        for record_id, row in zip(record_ids, rows, strict=False):
            current = dict(zip(FEISHU_READ_FIELD_ORDER, row, strict=False))
            fba_no = current.get(FIELD_MAPPING["fba_no"])
            if fba_no:
                records.setdefault(str(fba_no), (str(record_id), current))

        if not payload.get("has_more") or not rows:
            break
        offset += len(rows)

    return records


FEISHU_FIELD_ORDER = [
    FIELD_MAPPING["fba_no"],
    FIELD_MAPPING["shipment_status"],
    FIELD_MAPPING["store"],
    FIELD_MAPPING["service_channel"],
    FIELD_MAPPING["operator"],
    FIELD_MAPPING["provider"],
    FIELD_MAPPING["tracking_no"],
    FIELD_MAPPING["tracking_info"],
    FIELD_MAPPING["delivery_time"],
    FIELD_MAPPING["system_to"],
    FIELD_MAPPING["country"],
    FIELD_MAPPING["ship_date"],
    FIELD_MAPPING["warehouse_code"],
    FIELD_MAPPING["department"],
    FIELD_MAPPING["arrival_time"],
    FIELD_MAPPING["signed_time"],
    FIELD_MAPPING["box_count"],
    FIELD_MAPPING["total_quantity"],
    FIELD_MAPPING["postal_code"],
]
FEISHU_READ_FIELD_ORDER = [
    *FEISHU_FIELD_ORDER,
    FIELD_MAPPING["operator_name"],
]


def build_feishu_row(
    shipment: dict[str, Any],
    *,
    resolve_operator: bool = True,
) -> list[Any]:
    """把数据库货件转换为飞书字段顺序对应的一行。"""
    status = shipment.get("shipment_status")
    if status:
        status = STATUS_MAPPING.get(status, status)

    user_value = None
    if resolve_operator and shipment.get("created_by"):
        user_value = build_cell_value("operator", shipment["created_by"])

    tracking_no = shipment.get("tracking_no")

    tracking_info = shipment.get("tracking_info")
    if tracking_info:
        tracking_info = tracking_info[:500]

    delivery_time = None
    if shipment.get("delivery_window_start"):
        value = shipment["delivery_window_start"]
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        delivery_time = int(value.timestamp() * 1000)

    # 业务口径：只使用物流侧 shipping_at。没有物流发货时间时保持为空。
    ship_date = None
    if shipment.get("shipping_at"):
        value = shipment["shipping_at"]
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        elif not isinstance(value, datetime):
            value = datetime(value.year, value.month, value.day)
        ship_date = int(value.timestamp() * 1000)

    arrival_time = None
    if shipment.get("expected_arrival_at"):
        value = shipment["expected_arrival_at"]
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        elif not isinstance(value, datetime):
            value = datetime(value.year, value.month, value.day)
        arrival_time = int(value.timestamp() * 1000)

    signed_time = None
    if shipment.get("delivered_at"):
        value = shipment["delivered_at"]
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        elif not isinstance(value, datetime):
            value = datetime(value.year, value.month, value.day)
        signed_time = int(value.timestamp() * 1000)

    return [
        shipment.get("fba_no") or None,
        status or None,
        shipment.get("store_name") or None,
        shipment.get("service_channel") or None,
        user_value,
        shipment.get("provider") or None,
        tracking_no or None,
        tracking_info or None,
        delivery_time,
        shipment.get("system_to") or None,
        shipment.get("country_name") or None,
        ship_date,
        shipment.get("warehouse_code") or None,
        shipment.get("department") or None,
        arrival_time,
        signed_time,
        shipment.get("box_count")
        if shipment.get("box_count") is not None else None,
        shipment.get("total_quantity")
        if shipment.get("total_quantity") is not None else None,
        shipment.get("postal_code") or None,
    ]


def build_feishu_fields(
    shipment: dict[str, Any],
    *,
    resolve_operator: bool = True,
) -> dict[str, Any]:
    """构建字段映射；飞书用户不存在时把姓名写入文字兜底列。"""
    fields = dict(zip(
        FEISHU_FIELD_ORDER,
        build_feishu_row(shipment, resolve_operator=resolve_operator),
        strict=True,
    ))
    if (
        resolve_operator
        and shipment.get("created_by")
        and fields.get(FIELD_MAPPING["operator"]) is None
    ):
        _fallback_operator_names.add(str(shipment["created_by"]).strip())
        fields[FIELD_MAPPING["operator_name"]] = str(
            shipment["created_by"]
        ).strip()
    return fields


def _write_existing_patches(
    patches: list[tuple[dict[str, Any], dict[str, Any]]],
    existing: dict[str, tuple[str, dict[str, Any]]],
) -> tuple[int, int]:
    """批量写入已有记录，返回（成功数，失败数）。"""
    updated_count = 0
    fail_count = 0

    # 企业应用的 Bitable batch_update 支持每行不同 patch，单批最多200条。
    if _use_app_identity():
        for start in range(0, len(patches), 200):
            batch = patches[start:start + 200]
            records = [
                {
                    "record_id": existing[str(shipment["fba_no"])][0],
                    "fields": _field_names(patch),
                }
                for shipment, patch in batch
            ]
            _bitable_request("POST", "/batch_update", json={"records": records})
            updated_count += len(batch)
            print(
                f"已有记录更新进度: {updated_count}/{len(patches)}",
                flush=True,
            )
        return updated_count, fail_count

    for index, (shipment, patch) in enumerate(patches, start=1):
        fba_no = str(shipment["fba_no"])
        result = subprocess.run(
            [
                "lark-cli", "base", "+record-upsert",
                "--base-token", FEISHU_BASE_TOKEN,
                "--table-id", FEISHU_TABLE_ID,
                "--record-id", existing[fba_no][0],
                "--json", json.dumps(patch, ensure_ascii=False),
                "--as", "user",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            updated_count += 1
        else:
            fail_count += 1
            print(f"更新失败 {fba_no}: {result.stderr}", file=sys.stderr)
        if index % 100 == 0 or index == len(patches):
            print(f"已有记录更新进度: {index}/{len(patches)}", flush=True)
    return updated_count, fail_count


def _write_operator_repairs_with_cli(
    patches: list[tuple[dict[str, Any], dict[str, Any]]],
    existing: dict[str, tuple[str, dict[str, Any]]],
) -> tuple[int, int]:
    """按运营分组，用 CLI 批量更新；同一批只写同一个运营值。"""
    grouped: dict[tuple[str, str], list[str]] = {}
    for shipment, patch in patches:
        operator = patch.get(FIELD_MAPPING["operator"])
        if isinstance(operator, list) and len(operator) == 1:
            user_id = str(operator[0].get("id") or "")
            if not user_id:
                raise ValueError("运营补齐 patch 缺少 open_id")
            group_key = ("operator", user_id)
        else:
            operator_name = patch.get(FIELD_MAPPING["operator_name"])
            if not operator_name:
                raise ValueError("运营补齐 patch 缺少用户或姓名")
            group_key = ("operator_name", str(operator_name))
        grouped.setdefault(group_key, []).append(
            existing[str(shipment["fba_no"])][0]
        )

    updated_count = 0
    fail_count = 0
    for (field_kind, field_value), record_ids in grouped.items():
        for start in range(0, len(record_ids), 200):
            chunk = record_ids[start:start + 200]
            patch = (
                {"运营": [{"id": field_value}]}
                if field_kind == "operator"
                else {"运营姓名": field_value}
            )
            payload = {
                "record_id_list": chunk,
                "patch": patch,
            }
            last_error = ""
            for attempt in range(3):
                result = subprocess.run(
                    [
                        "lark-cli", "base", "+record-batch-update",
                        "--base-token", FEISHU_BASE_TOKEN,
                        "--table-id", FEISHU_TABLE_ID,
                        "--json", json.dumps(payload, ensure_ascii=False),
                        "--as", "user",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode == 0:
                    updated_count += len(chunk)
                    print(
                        f"运营批量补齐进度: {updated_count}/{len(patches)}",
                        flush=True,
                    )
                    break
                last_error = result.stderr.strip() or result.stdout.strip()
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
            else:
                fail_count += len(chunk)
                print(
                    f"运营批量更新失败 field={field_kind} records={len(chunk)}: "
                    f"{last_error}",
                    file=sys.stderr,
                )
    return updated_count, fail_count


def sync_to_feishu(
    shipments: list[dict[str, Any]],
    append_only: bool = False,
) -> dict[str, Any]:
    """按FBA号更新已有记录并追加缺失记录；永不删除飞书记录。"""

    _reset_operator_resolution_state()
    print(f"准备同步 {len(shipments)} 条货件数据到飞书Base...")
    existing = list_existing_fba_records()
    to_create = [
        shipment for shipment in shipments
        if shipment.get("fba_no") not in existing
    ]
    to_update: list[tuple[dict[str, Any], dict[str, Any]]] = []
    unchanged_count = 0
    if not append_only:
        for shipment in shipments:
            fba_no = shipment.get("fba_no")
            if fba_no not in existing:
                continue
            current = existing[str(fba_no)][1]
            current_operator = _normalize_cell(
                FIELD_MAPPING["operator"],
                current.get(FIELD_MAPPING["operator"]),
            )
            target = build_feishu_fields(
                shipment,
                resolve_operator=not bool(current_operator),
            )
            if (
                not current_operator
                and shipment.get("created_by")
                and target.get(FIELD_MAPPING["operator"]) is None
            ):
                _fallback_operator_names.add(str(shipment["created_by"]).strip())
                target[FIELD_MAPPING["operator_name"]] = str(
                    shipment["created_by"]
                ).strip()
            changed = {
                field_id: value
                for field_id, value in target.items()
                if not (
                    field_id == FIELD_MAPPING["operator"]
                    and value is None
                )
                if not (
                    field_id == FIELD_MAPPING["tracking_no"]
                    and value is None
                )
                if _normalize_cell(field_id, current.get(field_id))
                != _normalize_cell(field_id, value)
            }
            if changed:
                to_update.append((shipment, changed))
            else:
                unchanged_count += 1
    print(
        f"目标表已有 {len(existing)} 个FBA号，"
        f"待更新 {len(to_update)} 条，待新增 {len(to_create)} 条，"
        f"无变化 {unchanged_count} 条"
    )

    updated_count, fail_count = _write_existing_patches(to_update, existing)

    # 缺失记录分批创建（每批最多200条）。
    created_count = 0
    batch_size = 200
    for i in range(0, len(to_create), batch_size):
        batch = to_create[i:i + batch_size]
        if _use_app_identity():
            records = [
                {"fields": _field_names(build_feishu_fields(shipment))}
                for shipment in batch
            ]
            _bitable_request("POST", "/batch_create", json={"records": records})
            created_count += len(batch)
            print(f"新增批次 {i//batch_size + 1} 完成: {len(batch)} 条")
            continue
        batch_json = {
            "fields": FEISHU_READ_FIELD_ORDER,
            "rows": [
                [
                    build_feishu_fields(shipment).get(field_id)
                    for field_id in FEISHU_READ_FIELD_ORDER
                ]
                for shipment in batch
            ],
        }
        records_json = json.dumps(batch_json, ensure_ascii=False)

        result = subprocess.run(
            [
                "lark-cli", "base", "+record-batch-create",
                "--base-token", FEISHU_BASE_TOKEN,
                "--table-id", FEISHU_TABLE_ID,
                "--json", records_json,
                "--as", "user",
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        if result.returncode == 0:
            created_count += len(batch)
            print(f"新增批次 {i//batch_size + 1} 完成: {len(batch)} 条")
        else:
            fail_count += len(batch)
            print(f"✗ 批次 {i//batch_size + 1} 失败: {result.stderr}", file=sys.stderr)

    return {
        "total": len(shipments),
        "success": created_count + updated_count,
        "created": created_count,
        "updated": updated_count,
        "skipped": (
            len(shipments) - len(to_create)
            if append_only
            else unchanged_count
        ),
        "failed": fail_count,
        "unresolved_operators": sorted(_unresolved_operator_names),
        "operator_resolution_errors": dict(_operator_resolution_errors),
        "fallback_operator_names": sorted(_fallback_operator_names),
    }


def repair_missing_operators(shipments: list[dict[str, Any]]) -> dict[str, Any]:
    """只给目标表中已有且运营为空的记录补写运营，不改动其他字段。"""
    _reset_operator_resolution_state()
    existing = list_existing_fba_records()
    patches: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for shipment in shipments:
        fba_no = str(shipment.get("fba_no") or "").strip()
        operator_name = shipment.get("created_by")
        if not fba_no or not operator_name or fba_no not in existing:
            continue
        current = existing[fba_no][1].get(FIELD_MAPPING["operator"])
        if _normalize_cell(FIELD_MAPPING["operator"], current):
            continue
        operator_value = build_cell_value("operator", operator_name)
        if operator_value:
            patches.append((shipment, {FIELD_MAPPING["operator"]: operator_value}))
        else:
            _fallback_operator_names.add(str(operator_name).strip())
            patches.append((
                shipment,
                {FIELD_MAPPING["operator_name"]: str(operator_name).strip()},
            ))

    if _use_app_identity():
        updated, failed = _write_existing_patches(patches, existing)
    else:
        updated, failed = _write_operator_repairs_with_cli(patches, existing)
    print(
        f"空运营补齐完成: 命中 {len(patches)} 条，成功 {updated} 条，失败 {failed} 条"
    )
    return {
        "matched": len(patches),
        "updated": updated,
        "failed": failed,
        "unresolved_operators": sorted(_unresolved_operator_names),
        "operator_resolution_errors": dict(_operator_resolution_errors),
        "fallback_operator_names": sorted(_fallback_operator_names),
    }


def repair_shipment_counts(shipments: list[dict[str, Any]]) -> dict[str, Any]:
    """只给目标表中已有记录补写箱数和总数量，不新增货件。"""
    existing = list_existing_fba_records()
    patches: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for shipment in shipments:
        fba_no = str(shipment.get("fba_no") or "").strip()
        if not fba_no or fba_no not in existing:
            continue
        current = existing[fba_no][1]
        patch: dict[str, Any] = {}
        for field_name in ("box_count", "total_quantity"):
            value = _positive_int(shipment.get(field_name))
            if value is None:
                continue
            field_id = FIELD_MAPPING[field_name]
            current_value = _normalize_cell(field_id, current.get(field_id))
            # 只补空/补 0，已有的人工值一律不覆盖。
            if current_value in (None, 0):
                patch[field_id] = value
        if patch:
            patches.append((shipment, patch))

    updated, failed = _write_existing_patches(patches, existing)
    print(
        f"箱数/总数量补齐完成: 命中 {len(patches)} 条，"
        f"成功 {updated} 条，失败 {failed} 条"
    )
    return {
        "matched": len(patches),
        "updated": updated,
        "failed": failed,
    }


def repair_postal_codes(shipments: list[dict[str, Any]]) -> dict[str, Any]:
    """只给目标表中已有记录补写领星邮编，不新增货件。"""
    existing = list_existing_fba_records()
    patches: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for shipment in shipments:
        fba_no = str(shipment.get("fba_no") or "").strip()
        if not fba_no or fba_no not in existing:
            continue
        value = str(shipment.get("postal_code") or "").strip()
        if not value:
            continue
        current = _extract_text_cell(
            existing[fba_no][1].get(FIELD_MAPPING["postal_code"])
        )
        if current == value:
            continue
        patches.append((
            shipment,
            {FIELD_MAPPING["postal_code"]: value},
        ))

    updated, failed = _write_existing_patches(patches, existing)
    print(
        f"邮编补齐完成: 命中 {len(patches)} 条，"
        f"成功 {updated} 条，失败 {failed} 条"
    )
    return {
        "matched": len(patches),
        "updated": updated,
        "failed": failed,
    }


def repair_tracking_postal_codes(
    shipments: list[dict[str, Any]],
) -> dict[str, Any]:
    """按数据库全量货件给物流跟踪-v2已有记录补写邮编。"""
    existing = list_tracking_fba_records()
    patches: list[tuple[str, dict[str, Any]]] = []

    for shipment in shipments:
        fba_no = str(shipment.get("fba_no") or "").strip()
        if not fba_no or fba_no not in existing:
            continue
        postal_code = _extract_text_cell(shipment.get("postal_code"))
        if not postal_code:
            continue
        current = _extract_text_cell(
            existing[fba_no][1].get(TRACKING_FIELD_MAPPING["postal_code"])
        )
        if current == postal_code:
            continue
        patches.append((
            existing[fba_no][0],
            {"邮编": postal_code},
        ))

    updated = 0
    failed = 0
    if _use_app_identity():
        for start in range(0, len(patches), 200):
            batch = patches[start:start + 200]
            try:
                _bitable_request_for(
                    TRACKING_BASE_TOKEN, TRACKING_TABLE_ID,
                    "POST", "/batch_update", json={
                        "records": [
                            {"record_id": record_id, "fields": fields}
                            for record_id, fields in batch
                        ],
                    },
                )
                updated += len(batch)
            except Exception as exc:
                failed += len(batch)
                print(f"物流跟踪-v2历史邮编更新失败: {exc}", file=sys.stderr)
    else:
        for record_id, fields in patches:
            result = subprocess.run(
                [
                    "lark-cli", "base", "+record-upsert",
                    "--base-token", TRACKING_BASE_TOKEN,
                    "--table-id", TRACKING_TABLE_ID,
                    "--record-id", record_id,
                    "--json", json.dumps(fields, ensure_ascii=False),
                    "--as", "user",
                ],
                capture_output=True, text=True, check=False,
            )
            if result.returncode == 0:
                updated += 1
            else:
                failed += 1
                print(
                    f"物流跟踪-v2历史邮编更新失败: {result.stderr}",
                    file=sys.stderr,
                )

    print(
        f"物流跟踪-v2历史邮编补齐完成: 命中 {len(patches)} 条，"
        f"成功 {updated} 条，失败 {failed} 条"
    )
    return {"matched": len(patches), "updated": updated, "failed": failed}


def repair_shipment_differences(
    shipments: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """按数据库口径回填物流跟踪-v2的「收发差异」。

    与 ``--repair-delivery-status`` 的区别：本函数读的是全量货件口径，
    不限最近 3 个月，专门用于历史一次性回填；日常增量由
    ``supplement_tracking_table`` 随 07:00/13:00/17:00 自动写入。

    只写与飞书不一致的行；库里算不出（未收货/无明细）时跳过，不清空。
    """
    existing = list_tracking_fba_records()
    shipment_by_fba = {
        str(shipment.get("fba_no") or "").strip(): shipment
        for shipment in shipments
        if str(shipment.get("fba_no") or "").strip()
    }

    patches: list[tuple[str, dict[str, Any]]] = []
    skipped = 0
    unchanged = 0
    for fba_no, (record_id, target_fields) in existing.items():
        shipment = shipment_by_fba.get(fba_no)
        if shipment is None:
            skipped += 1
            continue
        difference = shipment.get("shipment_difference")
        if difference is None:
            skipped += 1
            continue
        current_value = _normalize_cell(
            TRACKING_FIELD_MAPPING["shipment_difference"],
            target_fields.get(TRACKING_FIELD_MAPPING["shipment_difference"]),
        )
        if current_value == difference:
            unchanged += 1
            continue
        patches.append((record_id, {"收发差异": difference}))

    print(
        f"物流跟踪-v2收发差异回填: 命中 {len(patches)} 条，"
        f"已一致 {unchanged} 条，无法计算 {skipped} 条"
    )
    if dry_run:
        print("dry-run，不写入")
        return {
            "matched": len(patches),
            "updated": 0,
            "failed": 0,
            "skipped": skipped,
            "unchanged": unchanged,
            "dry_run": True,
        }

    updated, failed = _write_tracking_patches(patches)
    return {
        "matched": len(patches),
        "updated": updated,
        "failed": failed,
        "skipped": skipped,
        "unchanged": unchanged,
    }


def repair_tracking_numbers(
    shipments: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """按数据库当前跟踪号回填物流跟踪-v2，只补空/替换系统号，不覆盖真实号。"""
    existing = list_tracking_fba_records()
    shipment_by_fba: dict[str, dict[str, Any]] = {}
    for shipment in shipments:
        fba_no = str(shipment.get("fba_no") or "").strip()
        if fba_no:
            shipment_by_fba[fba_no] = shipment

    patches: list[tuple[str, dict[str, Any]]] = []
    skipped = 0
    for fba_no, (record_id, target_fields) in existing.items():
        shipment = shipment_by_fba.get(fba_no)
        if shipment is None:
            skipped += 1
            continue
        merged_tracking = _merge_tracking_numbers(
            target_fields.get(TRACKING_FIELD_MAPPING["tracking_no"]),
            shipment.get("tracking_no"),
            shipment.get("system_numbers") or [],
        )
        if merged_tracking:
            patches.append((record_id, {"跟踪单号": merged_tracking}))
        else:
            skipped += 1

    print(
        f"物流跟踪-v2跟踪号回填: 命中 {len(patches)} 条，跳过 {skipped} 条"
    )
    if dry_run:
        print("dry-run，不写入")
        return {
            "matched": len(patches),
            "updated": 0,
            "failed": 0,
            "skipped": skipped,
            "dry_run": True,
        }

    updated = 0
    failed = 0
    if _use_app_identity():
        for start in range(0, len(patches), 200):
            batch = patches[start:start + 200]
            try:
                _bitable_request_for(
                    TRACKING_BASE_TOKEN, TRACKING_TABLE_ID,
                    "POST", "/batch_update", json={
                        "records": [
                            {"record_id": record_id, "fields": fields}
                            for record_id, fields in batch
                        ],
                    },
                )
                updated += len(batch)
            except Exception as exc:
                failed += len(batch)
                print(f"物流跟踪-v2跟踪号更新失败: {exc}", file=sys.stderr)
    else:
        for record_id, fields in patches:
            result = subprocess.run(
                [
                    "lark-cli", "base", "+record-upsert",
                    "--base-token", TRACKING_BASE_TOKEN,
                    "--table-id", TRACKING_TABLE_ID,
                    "--record-id", record_id,
                    "--json", json.dumps(fields, ensure_ascii=False),
                    "--as", "user",
                ],
                capture_output=True, text=True, check=False,
            )
            if result.returncode == 0:
                updated += 1
            else:
                failed += 1
                print(
                    f"物流跟踪-v2跟踪号更新失败: {result.stderr}",
                    file=sys.stderr,
                )

    print(
        f"物流跟踪-v2跟踪号回填完成: 命中 {len(patches)} 条，"
        f"成功 {updated} 条，失败 {failed} 条"
    )
    return {
        "matched": len(patches),
        "updated": updated,
        "failed": failed,
        "skipped": skipped,
    }


def _extract_text_cell(value: Any) -> str | None:
    """提取飞书文本字段可能返回的字符串或文本数组。"""
    if value is None or value == "":
        return None
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                text = item.get("text") or item.get("name")
                if text:
                    parts.append(str(text))
            elif item:
                parts.append(str(item))
        return "".join(parts) or None
    return str(value).strip() or None


def _datetime_millis(value: Any) -> int | None:
    """把数据库日期或飞书日期值统一成毫秒时间戳。"""
    if value in (None, ""):
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _tracking_status(value: Any) -> str | None:
    """只返回目标表已存在的货件状态下拉选项。"""
    if value is None or value == "":
        return None
    status = str(value).strip()
    return status if status in TRACKING_STATUS_OPTIONS else None


def _build_delivery_status_patch(
    shipment: dict[str, Any],
    target_fields: dict[str, Any],
) -> dict[str, Any]:
    """构造已有目标记录的货件状态/送达窗口/收发差异补丁。

    数据库为空时返回空补丁，绝不用空值清空飞书里的人工值。
    """
    patch: dict[str, Any] = {}
    status = _tracking_status(shipment.get("shipment_status"))
    if status:
        current_status = _extract_text_cell(
            target_fields.get(TRACKING_FIELD_MAPPING["shipment_status"])
        )
        if current_status != status:
            patch["货件状态"] = status

    for source_key, target_name in (
        ("delivery_window_start", "开始送达时间"),
        ("delivery_window_end", "结束送达时间"),
    ):
        value = _datetime_millis(shipment.get(source_key))
        if value is None:
            continue
        current_value = _normalize_cell(
            TRACKING_FIELD_MAPPING[source_key],
            target_fields.get(TRACKING_FIELD_MAPPING[source_key]),
        )
        if current_value != value:
            patch[target_name] = value

    # 收发差异是数据库推导值（不是人工列），只要和库里不一致就校正；
    # 库里算不出（None：没明细/尚未收货）时保留原值，不清空历史。
    difference = shipment.get("shipment_difference")
    if difference is not None:
        current_difference = _normalize_cell(
            TRACKING_FIELD_MAPPING["shipment_difference"],
            target_fields.get(TRACKING_FIELD_MAPPING["shipment_difference"]),
        )
        if current_difference != difference:
            patch["收发差异"] = difference
    return patch


def _build_delivery_status_fields(shipment: dict[str, Any]) -> dict[str, Any]:
    """构造新建目标记录时的货件状态/送达窗口/收发差异字段。"""
    fields: dict[str, Any] = {}
    status = _tracking_status(shipment.get("shipment_status"))
    if status:
        fields["货件状态"] = status
    for source_key, target_name in (
        ("delivery_window_start", "开始送达时间"),
        ("delivery_window_end", "结束送达时间"),
    ):
        value = _datetime_millis(shipment.get(source_key))
        if value is not None:
            fields[target_name] = value
    difference = shipment.get("shipment_difference")
    if difference is not None:
        fields["收发差异"] = difference
    return fields


def list_tracking_fba_records() -> dict[str, tuple[str, dict[str, Any]]]:
    """读取物流跟踪-v2中已有的FBA号、记录ID和同步字段。"""
    records: dict[str, tuple[str, dict[str, Any]]] = {}
    if _use_app_identity():
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"page_size": 500}
            if page_token:
                params["page_token"] = page_token
            payload = _bitable_request_for(
                TRACKING_BASE_TOKEN, TRACKING_TABLE_ID, "GET", params=params,
            ).get("data", {})
            for item in payload.get("items") or []:
                fields = item.get("fields") or {}
                fba_no = _extract_text_cell(fields.get("FBA号"))
                if fba_no:
                    current = {
                        field_id: fields.get(field_name)
                        for field_id, field_name in TRACKING_FIELD_NAMES.items()
                    }
                    records.setdefault(fba_no, (str(item["record_id"]), current))
            if not payload.get("has_more"):
                break
            page_token = payload.get("page_token")
        return records

    offset = 0
    while True:
        result = subprocess.run(
            [
                "lark-cli", "base", "+record-list",
                "--base-token", TRACKING_BASE_TOKEN,
                "--table-id", TRACKING_TABLE_ID,
                "--offset", str(offset), "--limit", "200",
                "--field-id", TRACKING_FIELD_MAPPING["fba_no"],
                "--field-id", TRACKING_FIELD_MAPPING["provider"],
                "--field-id", TRACKING_FIELD_MAPPING["service_channel"],
                "--field-id", TRACKING_FIELD_MAPPING["channel_type"],
                "--field-id", TRACKING_FIELD_MAPPING["delivery_method"],
                "--field-id", TRACKING_FIELD_MAPPING["ship_date"],
                "--field-id", TRACKING_FIELD_MAPPING["country"],
                "--field-id", TRACKING_FIELD_MAPPING["operator"],
                "--field-id", TRACKING_FIELD_MAPPING["operator_name"],
                "--field-id", TRACKING_FIELD_MAPPING["department"],
                "--field-id", TRACKING_FIELD_MAPPING["box_count"],
                "--field-id", TRACKING_FIELD_MAPPING["total_quantity"],
                "--field-id", TRACKING_FIELD_MAPPING["postal_code"],
                "--field-id", TRACKING_FIELD_MAPPING["tracking_no"],
                "--field-id", TRACKING_FIELD_MAPPING["shipment_status"],
                "--field-id", TRACKING_FIELD_MAPPING["delivery_window_start"],
                "--field-id", TRACKING_FIELD_MAPPING["delivery_window_end"],
                "--field-id", TRACKING_FIELD_MAPPING["shipment_difference"],
                "--format", "json", "--as", "user",
            ],
            capture_output=True, text=True, check=True,
        )
        start = result.stdout.find("{")
        if start < 0:
            break
        payload = json.loads(result.stdout[start:]).get("data", {})
        rows = payload.get("data") or []
        record_ids = payload.get("record_id_list") or []
        for record_id, row in zip(record_ids, rows, strict=False):
            if not isinstance(row, list):
                continue
            fba_no = _extract_text_cell(row[0])
            if fba_no:
                records.setdefault(
                    fba_no,
                    (
                        str(record_id),
                        dict(zip(
                            [
                                TRACKING_FIELD_MAPPING["fba_no"],
                                TRACKING_FIELD_MAPPING["provider"],
                                TRACKING_FIELD_MAPPING["service_channel"],
                                TRACKING_FIELD_MAPPING["channel_type"],
                                TRACKING_FIELD_MAPPING["delivery_method"],
                                TRACKING_FIELD_MAPPING["ship_date"],
                                TRACKING_FIELD_MAPPING["country"],
                                TRACKING_FIELD_MAPPING["operator"],
                                TRACKING_FIELD_MAPPING["operator_name"],
                                TRACKING_FIELD_MAPPING["department"],
                                TRACKING_FIELD_MAPPING["box_count"],
                                TRACKING_FIELD_MAPPING["total_quantity"],
                                TRACKING_FIELD_MAPPING["postal_code"],
                                TRACKING_FIELD_MAPPING["tracking_no"],
                                TRACKING_FIELD_MAPPING["shipment_status"],
                                TRACKING_FIELD_MAPPING["delivery_window_start"],
                                TRACKING_FIELD_MAPPING["delivery_window_end"],
                                TRACKING_FIELD_MAPPING["shipment_difference"],
                            ],
                            row,
                            strict=False,
                        )),
                    ),
                )
        if not payload.get("has_more") or not rows:
            break
        offset += len(rows)
    return records


def _write_tracking_patches(
    patches: list[tuple[str, dict[str, Any]]],
) -> tuple[int, int]:
    """批量写入物流跟踪-v2已有记录，返回（成功数，失败数）。"""
    updated = 0
    failed = 0
    if _use_app_identity():
        for start in range(0, len(patches), 200):
            batch = patches[start:start + 200]
            try:
                _bitable_request_for(
                    TRACKING_BASE_TOKEN, TRACKING_TABLE_ID,
                    "POST", "/batch_update", json={
                        "records": [
                            {"record_id": record_id, "fields": patch}
                            for record_id, patch in batch
                        ],
                    },
                )
                updated += len(batch)
            except Exception as exc:
                failed += len(batch)
                print(f"物流跟踪-v2更新批次失败: {exc}", file=sys.stderr)
        return updated, failed

    for index, (record_id, patch) in enumerate(patches, start=1):
        result = subprocess.run(
            [
                "lark-cli", "base", "+record-upsert",
                "--base-token", TRACKING_BASE_TOKEN,
                "--table-id", TRACKING_TABLE_ID,
                "--record-id", record_id,
                "--json", json.dumps(patch, ensure_ascii=False),
                "--as", "user",
            ],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0:
            updated += 1
        else:
            failed += 1
            print(f"物流跟踪-v2更新失败: {result.stderr}", file=sys.stderr)
        if index % 50 == 0 or index == len(patches):
            print(f"物流跟踪-v2更新进度: {index}/{len(patches)}", flush=True)
    return updated, failed


def repair_delivery_status(
    shipments: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> dict[str, int]:
    """只补已有物流跟踪记录的货件状态和开始/结束送达时间。

    不新增记录，也不改其他字段；数据库为空时不清空飞书人工值。
    """
    existing = list_tracking_fba_records()
    patches: list[tuple[str, dict[str, Any]]] = []
    matched = 0
    skipped = 0
    for shipment in shipments:
        fba_no = _extract_text_cell(shipment.get("fba_no"))
        if not fba_no:
            skipped += 1
            continue
        current = existing.get(fba_no)
        if current is None:
            skipped += 1
            continue
        matched += 1
        record_id, target_fields = current
        patch = _build_delivery_status_patch(shipment, target_fields)
        if patch:
            patches.append((record_id, patch))

    if dry_run:
        updated, failed = len(patches), 0
    else:
        updated, failed = _write_tracking_patches(patches)

    outcome = (
        "预演，未写入"
        if dry_run
        else f"成功 {updated} 条，失败 {failed} 条"
    )
    print(
        f"物流跟踪-v2状态/送达窗口{'预演' if dry_run else '回填'}: "
        f"命中 {matched} 条，需更新 {len(patches)} 条，"
        f"{outcome}，跳过 {skipped} 条"
    )
    return {
        "matched": matched,
        "updated": updated,
        "failed": failed,
        "skipped": skipped,
    }


def supplement_tracking_table(
    shipments: list[dict[str, Any]],
    source_records: dict[str, tuple[str, dict[str, Any]]],
) -> dict[str, int]:
    """同步来源表的物流元数据，并补入目标表缺失的FBA。

    目标表历史上已有不少记录，但「物流商」「物流渠道」「发货日期」是
    普通存储字段，不能依赖「物流轨迹-新版」lookup 自动显示。因此已有记录
    也必须按 FBA 回填这些字段；只在来源值非空时写入，不用空值清空历史数据。
    """
    existing = list_tracking_fba_records()
    to_create: list[dict[str, Any]] = []
    to_update: list[tuple[str, dict[str, Any]]] = []
    for shipment in shipments:
        fba_no = _extract_text_cell(shipment.get("fba_no"))
        if not fba_no:
            continue
        source = source_records.get(fba_no)
        if source is None:
            continue
        current_target = existing.get(fba_no)
        current_source = source[1]
        if current_target is not None:
            record_id, target_fields = current_target
            target_operator = target_fields.get(TRACKING_FIELD_MAPPING["operator"])
            patch: dict[str, Any] = {}
            delivery_status_patch = _build_delivery_status_patch(
                shipment, target_fields
            )

            # 物流轨迹新版 lookup 有值，并不代表主表这三个普通字段已有值。
            # 以物流跟踪-v2来源表为准回填，避免出现截图中的“有轨迹、没货代/渠道/日期”。
            for source_key, target_key, target_name in (
                ("provider", "provider", "物流商"),
                ("service_channel", "service_channel", "物流渠道"),
            ):
                source_value = _extract_text_cell(
                    current_source.get(FIELD_MAPPING[source_key])
                )
                target_value = _extract_text_cell(
                    target_fields.get(TRACKING_FIELD_MAPPING[target_key])
                )
                if source_value and source_value != target_value:
                    patch[target_name] = source_value

            source_channel = _extract_text_cell(
                current_source.get(FIELD_MAPPING["service_channel"])
            )
            channel_defaults = TRACKING_CHANNEL_DEFAULTS.get(source_channel, {})
            for target_key, target_name in (
                ("channel_type", "渠道类型"),
                ("delivery_method", "派送方式"),
            ):
                default_value = channel_defaults.get(target_key)
                target_value = _extract_text_cell(
                    target_fields.get(TRACKING_FIELD_MAPPING[target_key])
                )
                if default_value and not target_value:
                    patch[target_name] = default_value

            source_ship_date = _normalize_cell(
                FIELD_MAPPING["ship_date"],
                current_source.get(FIELD_MAPPING["ship_date"]),
            )
            target_ship_date = _normalize_cell(
                TRACKING_FIELD_MAPPING["ship_date"],
                target_fields.get(TRACKING_FIELD_MAPPING["ship_date"]),
            )
            if source_ship_date is not None and source_ship_date != target_ship_date:
                patch["发货日期"] = source_ship_date

            # 目标表国家是下拉选项，来源表使用中文国家名，按现有选项转换。
            country_map = {
                "美国": "US",
                "英国": "UK",
                "加拿大": "CA",
            }
            source_country = _extract_text_cell(
                current_source.get(FIELD_MAPPING["country"])
            )
            target_country = _extract_text_cell(
                target_fields.get(TRACKING_FIELD_MAPPING["country"])
            )
            source_country = country_map.get(source_country, source_country)
            if source_country and source_country != target_country:
                patch["国家"] = source_country

            # 领星箱数/总数量只补空，且来源必须是正数：AGL 等渠道领星没有
            # 箱数据（来源为 0/空），2026-11-03 曾因此把同事手工填的箱数
            # 全部刷成 0，这里不再覆盖任何已有值。
            for source_key, target_key, target_name in (
                ("box_count", "box_count", "箱数"),
                ("total_quantity", "total_quantity", "总数量"),
            ):
                source_value = _positive_int(current_source.get(FIELD_MAPPING[source_key]))
                target_value = _normalize_cell(
                    TRACKING_FIELD_MAPPING[target_key],
                    target_fields.get(TRACKING_FIELD_MAPPING[target_key]),
                )
                if source_value is not None and target_value in (None, 0):
                    patch[target_name] = source_value

            if not target_operator:
                operator_patch: dict[str, Any] = {}
                source_operator = current_source.get(FIELD_MAPPING["operator"])
                if source_operator:
                    source_operator_value = [
                        {"id": item["id"]}
                        for item in source_operator
                        if isinstance(item, dict) and item.get("id")
                    ]
                    if source_operator_value:
                        operator_patch["运营"] = source_operator_value
                elif shipment.get("created_by"):
                    operator_value = build_cell_value(
                        "operator", shipment["created_by"]
                    )
                    if operator_value:
                        operator_patch["运营"] = operator_value

                if operator_patch:
                    patch.update(operator_patch)
                else:
                    source_name = current_source.get(FIELD_MAPPING["operator_name"])
                    source_name = _extract_text_cell(source_name)
                    if not source_name:
                        source_name = _extract_text_cell(shipment.get("created_by"))
                    if source_name and not target_fields.get(
                        TRACKING_FIELD_MAPPING["operator_name"]
                    ):
                        patch["运营姓名"] = source_name

            source_postal_code = _extract_text_cell(
                current_source.get(FIELD_MAPPING["postal_code"])
            )
            if source_postal_code and source_postal_code != _extract_text_cell(
                target_fields.get(TRACKING_FIELD_MAPPING["postal_code"])
            ):
                patch["邮编"] = source_postal_code

            merged_tracking = _merge_tracking_numbers(
                target_fields.get(TRACKING_FIELD_MAPPING["tracking_no"]),
                shipment.get("tracking_no"),
                shipment.get("system_numbers") or [],
            )
            if merged_tracking:
                patch["跟踪单号"] = merged_tracking
            patch.update(delivery_status_patch)
            if patch:
                to_update.append((record_id, patch))
            continue

        current = source[1]
        fields: dict[str, Any] = {"FBA号": fba_no}
        fields.update(_build_delivery_status_fields(shipment))

        def add_text(target_name: str, source_field: str, fallback: Any = None) -> None:
            value = current.get(FIELD_MAPPING[source_field])
            if value in (None, ""):
                value = fallback
            value = _extract_text_cell(value)
            if value:
                fields[target_name] = value

        add_text("物流商", "provider")
        add_text("物流渠道", "service_channel")
        add_text("系统TO", "system_to", shipment.get("system_to"))
        add_text("店铺", "store", shipment.get("store_name"))
        add_text("仓库代码", "warehouse_code", shipment.get("warehouse_code"))

        source_ship_date = _normalize_cell(
            FIELD_MAPPING["ship_date"],
            current.get(FIELD_MAPPING["ship_date"]),
        )
        if source_ship_date is not None:
            fields["发货日期"] = source_ship_date

        country_map = {"美国": "US", "英国": "UK", "加拿大": "CA"}
        source_country = _extract_text_cell(
            current.get(FIELD_MAPPING["country"])
        )
        if source_country:
            fields["国家"] = country_map.get(source_country, source_country)

        source_channel = _extract_text_cell(
            current.get(FIELD_MAPPING["service_channel"])
        )
        for target_key, target_name in (
            ("channel_type", "渠道类型"),
            ("delivery_method", "派送方式"),
        ):
            default_value = TRACKING_CHANNEL_DEFAULTS.get(
                source_channel, {}
            ).get(target_key)
            if default_value:
                fields[target_name] = default_value

        box_count = _positive_int(shipment.get("box_count"))
        if box_count is not None:
            fields["箱数"] = _normalize_cell(
                TRACKING_FIELD_MAPPING["box_count"], box_count
            )
        total_quantity = _positive_int(shipment.get("total_quantity"))
        if total_quantity is not None:
            fields["总数量"] = _normalize_cell(
                TRACKING_FIELD_MAPPING["total_quantity"],
                total_quantity,
            )
        postal_code = _extract_text_cell(
            current.get(FIELD_MAPPING["postal_code"])
        ) or _extract_text_cell(shipment.get("postal_code"))
        if postal_code:
            fields["邮编"] = postal_code

        tracking_no = _merge_tracking_numbers(
            None,
            shipment.get("tracking_no"),
            shipment.get("system_numbers") or [],
        )
        if tracking_no:
            fields["跟踪单号"] = tracking_no

        operator = current.get(FIELD_MAPPING["operator"])
        if operator:
            fields["运营"] = operator
        elif shipment.get("created_by"):
            operator_value = build_cell_value("operator", shipment["created_by"])
            if operator_value:
                fields["运营"] = operator_value

        department = current.get(FIELD_MAPPING["department"])
        if department:
            # 目标表真实字段名是「运营.部门」，不是「部门」。
            # 写成旧名称会触发 FieldNameNotFound，导致整批新记录无法创建。
            fields["运营.部门"] = department

        to_create.append(fields)
        existing[fba_no] = ("", {})

    updated = 0

    created = 0
    failed = 0
    for start in range(0, len(to_create), 200):
        batch = to_create[start:start + 200]
        if _use_app_identity():
            try:
                _bitable_request_for(
                    TRACKING_BASE_TOKEN, TRACKING_TABLE_ID,
                    "POST", "/batch_create", json={
                        "records": [{"fields": fields} for fields in batch],
                    },
                )
                created += len(batch)
            except Exception as exc:
                failed += len(batch)
                print(f"物流跟踪-v2新增批次失败: {exc}", file=sys.stderr)
            continue

        field_names = list(dict.fromkeys(
            name for fields in batch for name in fields
        ))
        result = subprocess.run(
            [
                "lark-cli", "base", "+record-batch-create",
                "--base-token", TRACKING_BASE_TOKEN,
                "--table-id", TRACKING_TABLE_ID,
                "--json", json.dumps({
                    "fields": field_names,
                    "rows": [
                        [fields.get(name) for name in field_names]
                        for fields in batch
                    ],
                }, ensure_ascii=False),
                "--as", "user",
            ],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0:
            created += len(batch)
        else:
            failed += len(batch)
            print(f"物流跟踪-v2新增批次失败: {result.stderr}", file=sys.stderr)

    update_updated, update_failed = _write_tracking_patches(to_update)
    updated += update_updated
    failed += update_failed

    print(
        f"物流跟踪-v2补充完成: 目标已有 {len(existing) - len(to_create)} 条，"
        f"更新 {updated} 条，新增 {created} 条，失败 {failed} 条"
    )
    return {
        "created": created,
        "updated": updated,
        "failed": failed,
        "skipped": len(shipments) - len(to_create) - updated,
    }


def _fail_on_unresolved_operators(result: dict[str, Any]) -> None:
    """运营无法解析时让 systemd 任务失败并发送运维告警。"""
    fallback_names = set(result.get("fallback_operator_names") or [])
    unresolved = [
        name for name in (result.get("unresolved_operators") or [])
        if name not in fallback_names
    ]
    if not unresolved:
        return
    errors = result.get("operator_resolution_errors") or {}
    detail = "未解析姓名: " + ", ".join(unresolved)
    if errors:
        detail += "；错误: " + "; ".join(
            f"{name}={message}" for name, message in errors.items()
        )
    send_ops_notification(
        "错误",
        "飞书物流运营字段存在未解析人员",
        detail,
    )
    raise RuntimeError(detail)


def main():
    parser = argparse.ArgumentParser(description="同步FBA货件数据到飞书Base")
    parser.add_argument(
        "--months", type=int, default=3,
        help="读取最近几个月的货件，默认3个月",
    )
    parser.add_argument(
        "--append-only", action="store_true",
        help="只追加目标表不存在的FBA号；默认会更新已有并追加缺失，始终不删除",
    )
    parser.add_argument(
        "--repair-operators", action="store_true",
        help="只补齐目标表已有但运营为空的记录，不新增、不修改其他字段",
    )
    parser.add_argument(
        "--repair-counts", action="store_true",
        help="只补齐目标表已有记录的箱数和总数量，不新增货件",
    )
    parser.add_argument(
        "--repair-delivery-status", action="store_true",
        help="只补齐目标表已有记录的货件状态和开始/结束送达时间，不新增货件",
    )
    parser.add_argument(
        "--repair-postal-codes", action="store_true",
        help="只补齐目标表已有记录的领星邮编，不新增货件",
    )
    parser.add_argument(
        "--repair-tracking-postal-codes", action="store_true",
        help="按数据库全量数据补齐物流跟踪-v2已有记录的邮编，不新增货件",
    )
    parser.add_argument(
        "--repair-tracking-numbers", action="store_true",
        help="按数据库全量数据补齐物流跟踪-v2的跟踪单号，不新增货件",
    )
    parser.add_argument(
        "--repair-shipment-differences", action="store_true",
        help=(
            "按数据库全量口径回填物流跟踪-v2的收发差异（不限 3 个月），"
            "不新增货件"
        ),
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="配合 --repair-tracking-numbers / --repair-delivery-status 使用，只统计不写入",
    )
    args = parser.parse_args()

    print("=" * 60)
    print("FBA货件数据同步到飞书Base")
    print("=" * 60)
    print()

    # 1. 从数据库获取数据
    print(f"步骤1: 从数据库获取近{args.months}个月货件数据...")
    shipments = fetch_shipments_from_db(months=args.months)
    print(f"✓ 获取到 {len(shipments)} 条货件记录")
    print()

    if args.repair_tracking_postal_codes:
        print("读取数据库总览中的全部历史 FBA 邮编...")
        postal_shipments = fetch_all_postal_codes_from_db()
        print(f"✓ 获取到 {len(postal_shipments)} 条数据库货件记录")
        print("执行物流跟踪-v2历史邮编补齐（只更新已有记录）...")
        repair_result = repair_tracking_postal_codes(postal_shipments)
        print(f"成功补齐: {repair_result['updated']} 条")
        print(f"失败: {repair_result['failed']} 条")
        return

    if args.repair_tracking_numbers:
        print("读取数据库全量货件当前跟踪号...")
        tracking_shipments = fetch_all_tracking_numbers_from_db()
        print(f"✓ 获取到 {len(tracking_shipments)} 条数据库货件记录")
        print("执行物流跟踪-v2跟踪号回填（只补空/替换系统号）...")
        repair_result = repair_tracking_numbers(
            tracking_shipments,
            dry_run=args.dry_run,
        )
        print(f"命中: {repair_result['matched']} 条")
        print(f"成功: {repair_result['updated']} 条")
        print(f"跳过: {repair_result['skipped']} 条")
        print(f"失败: {repair_result['failed']} 条")
        return

    if args.repair_shipment_differences:
        print("读取数据库全量货件收发数量...")
        difference_shipments = fetch_all_shipment_differences_from_db()
        print(f"✓ 获取到 {len(difference_shipments)} 条可计算差异的货件")
        print("执行物流跟踪-v2收发差异回填（只更新不一致的记录）...")
        repair_result = repair_shipment_differences(
            difference_shipments,
            dry_run=args.dry_run,
        )
        print(f"命中: {repair_result['matched']} 条")
        print(f"{'待更新' if args.dry_run else '成功'}: {repair_result['updated']} 条")
        print(f"已一致: {repair_result['unchanged']} 条")
        print(f"跳过: {repair_result['skipped']} 条")
        print(f"失败: {repair_result['failed']} 条")
        return

    if not shipments:
        print("没有数据需要同步")
        return

    if args.repair_operators:
        print("执行空运营补齐（只更新运营字段）...")
        repair_result = repair_missing_operators(shipments)
        print(f"成功补齐: {repair_result['updated']} 条")
        print(f"失败: {repair_result['failed']} 条")
        _fail_on_unresolved_operators(repair_result)
        return

    if args.repair_counts:
        print("执行箱数/总数量补齐（只更新已有记录）...")
        repair_result = repair_shipment_counts(shipments)
        print(f"成功补齐: {repair_result['updated']} 条")
        print(f"失败: {repair_result['failed']} 条")
        return

    if args.repair_delivery_status:
        print("执行货件状态/送达窗口回填（只更新已有记录）...")
        repair_result = repair_delivery_status(
            shipments,
            dry_run=args.dry_run,
        )
        print(f"命中: {repair_result['matched']} 条")
        print(f"{'待更新' if args.dry_run else '成功'}: {repair_result['updated']} 条")
        print(f"跳过: {repair_result['skipped']} 条")
        print(f"失败: {repair_result['failed']} 条")
        return

    if args.repair_postal_codes:
        print("执行邮编补齐（只更新已有记录）...")
        repair_result = repair_postal_codes(shipments)
        print(f"成功补齐: {repair_result['updated']} 条")
        print(f"失败: {repair_result['failed']} 条")
        return

    # 2. 使用数据库正式同步的发货单映射
    print("步骤2: 使用数据库发货单映射获取系统TO...")
    matched = sum(1 for shipment in shipments if shipment.get("system_to"))
    coverage = 100.0 * matched / len(shipments) if shipments else 0
    print(
        f"✓ SP发货单号映射完成: {matched}/{len(shipments)} "
        f"({coverage:.1f}%)"
    )
    print()

    # 3. 同步到飞书Base
    print("步骤3: 同步到飞书Base...")
    result = sync_to_feishu(shipments, append_only=args.append_only)
    print()

    # 4. 仅把来源表中目标表没有的FBA补充到物流跟踪-v2。
    print("步骤4: 补充物流跟踪-v2缺失的FBA...")
    source_records = list_existing_fba_records()
    tracking_result = supplement_tracking_table(shipments, source_records)
    print()

    # 3. 汇报结果
    print("=" * 60)
    print("同步完成")
    print("=" * 60)
    print(f"总计: {result['total']} 条")
    print(f"成功: {result['success']} 条")
    print(f"更新: {result['updated']} 条")
    print(f"新增: {result['created']} 条")
    print(f"跳过: {result['skipped']} 条")
    print(f"失败: {result['failed']} 条")
    print(
        f"物流跟踪-v2新增: {tracking_result['created']} 条，"
        f"更新: {tracking_result.get('updated', 0)} 条，"
        f"跳过: {tracking_result['skipped']} 条，"
        f"失败: {tracking_result['failed']} 条"
    )
    if result.get("unresolved_operators"):
        print(
            "未解析运营: " + ", ".join(result["unresolved_operators"]),
            file=sys.stderr,
        )
    _fail_on_unresolved_operators(result)
    print()
    print(f"飞书Base链接: https://your-tenant.feishu.cn/base/{FEISHU_BASE_TOKEN}")


if __name__ == "__main__":
    main()
