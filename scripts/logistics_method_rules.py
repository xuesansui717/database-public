"""物流方式判定规则（2026-11-24 业务给定，唯一实现）。

规则来源：业务方按物流跟踪多维表（`YOUR4a5d4b0071f1a86be7232fe` / 物流跟踪表）
的「物流商 / 渠道类型 / 派送方式」三字段定义的映射：

    物流商=AGL + 渠道=海运          → AGL
    物流商=AGL + 渠道=空运          → 快递
    渠道=红单 / 空运                → 快递
    渠道=铁路                       → 慢船
    渠道=海运 + 派送=卡派           → 慢船
    渠道=海运 + 派送=快递           → 快船
    （无渠道信息时）派送=卡派        → 慢船
    （无渠道信息时）派送=快递        → 快船
    其余                            → 留空（不猜）

注意优先级：AGL 必须先判（`AGL + 海运` 是走 AGL 而不是普通海运），
渠道类型优先于派送方式（`海运 + 卡派` 是慢船，不是"卡派→慢船"的巧合）。
"""
from __future__ import annotations

import re
from typing import Any

AGL_CARRIER = "AGL"
EXPRESS_CHANNEL_TYPES = frozenset({"红单", "空运"})
SLOW_CHANNEL_TYPES = frozenset({"铁路"})
SEA_CHANNEL = "海运"
AIR_CHANNEL = "空运"
CARD_DELIVERY = "卡派"
EXPRESS_DELIVERY = "快递"


def _norm(value: Any) -> str:
    return str(value or "").strip()


def classify(carrier: Any, channel_type: Any, delivery_mode: Any) -> str | None:
    """按三字段判定物流方式；判不出返回 None（调用方应留空，不得猜）。"""
    carrier = _norm(carrier)
    channel_type = _norm(channel_type)
    delivery_mode = _norm(delivery_mode)

    # 1) AGL 优先：AGL 的海运仍是 AGL，AGL 的空运按快递
    if carrier == AGL_CARRIER:
        if channel_type == SEA_CHANNEL:
            return "AGL"
        if channel_type == AIR_CHANNEL:
            return "快递"

    # 2) 渠道类型优先于派送方式
    if channel_type in EXPRESS_CHANNEL_TYPES:
        return "快递"
    if channel_type in SLOW_CHANNEL_TYPES:
        return "慢船"
    if channel_type == SEA_CHANNEL:
        if delivery_mode == CARD_DELIVERY:
            return "慢船"
        if delivery_mode == EXPRESS_DELIVERY:
            return "快船"

    # 3) 没有渠道信息时，只能看派送方式
    if delivery_mode == CARD_DELIVERY:
        return "慢船"
    if delivery_mode == EXPRESS_DELIVERY:
        return "快船"

    return None

# --------------------------------------------------------------- 文本兜底
# 结构化三字段判不出时（多维表里该货件三字段为空），从货件名/发货单备注/
# 货代渠道里提取关键词。业务 2026-11-24 明确：
# **一条文本里命中多个方式时，全部保留（飞书里写 "慢船、AGL"），不猜、不挑。**

_TEXT_AGL = re.compile(r"(?<![A-Z])AGL(?![A-Z])")
_TEXT_FAST = ("快船", "美森", "以星", "EXX", "限时达", "快提", "准点达", "准时达", "闪送", "正班")
_TEXT_SLOW = ("慢船", "普船", "盐田", "海铁")
_TEXT_EXPRESS = ("快递", "UPS", "FEDEX", "DHL")
_TEXT_AIR = ("空运", "空派")

# 输出顺序固定，便于人工核对与测试
_METHOD_ORDER = ("AGL", "快递", "空运", "快船", "慢船")


def extract_methods_from_text(text: Any) -> tuple[str, ...]:
    """从一段描述里提取所有命中的物流方式（去重、固定顺序）。

    一条文本可能同时含多个方式（如 "1124-3 … 慢船 AGL 2件"），
    业务要求全部保留而不是二选一。
    """
    raw = _norm(text)
    if not raw:
        return ()
    upper = raw.upper()
    hits: set[str] = set()
    if _TEXT_AGL.search(upper):
        hits.add("AGL")
    if any(keyword in raw for keyword in _TEXT_AIR):
        hits.add("空运")
    if any(keyword in raw for keyword in _TEXT_EXPRESS):
        hits.add("快递")
    if any(keyword in raw for keyword in _TEXT_FAST):
        hits.add("快船")
    if any(keyword in raw for keyword in _TEXT_SLOW):
        hits.add("慢船")
    return tuple(method for method in _METHOD_ORDER if method in hits)


def classify_text_only(*texts: Any) -> str:
    """纯文本兜底：把所有命中方式用顿号拼接；一个都没有返回空串。"""
    found: list[str] = []
    for text in texts:
        for method in extract_methods_from_text(text):
            if method not in found:
                found.append(method)
    return "、".join(method for method in _METHOD_ORDER if method in found)
