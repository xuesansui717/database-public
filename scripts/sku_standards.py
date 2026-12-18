#!/usr/bin/env python3
"""SKU 三要素标准规则（2026-11-18）。

这里是「款号 / 色号 / 尺码」的**唯一判定实现**，存量修复脚本和日常同步校验
都调用本模块，避免出现第二套规则（历史上 `mdm.parse_sku_identifier()`、
Python `parse_identifier()`、`public.extract_*_from_sku()` 三套并存，
同一个 SKU 能算出三个不同款号）。

已确认的业务事实（2026-11-18）：
  * 款号 = 领星 `model`；识别码第 1 段是**工厂码**（`GZ27`、`GZY001`），不是款号；
  * 识别码的色号、尺码准确；
  * 色号的语义作用域是工厂码（同款多工厂各自从 01 编号），
    所以 `(款号, 色号)` 不能当颜色唯一键，必须带工厂码或改用花色。
"""
from __future__ import annotations

import re

# 平台前缀 / 工厂码：出现在款号位置时一律判定为「假款号」
PLATFORM_PREFIXES = ("20", "90", "DH", "MJT", "YZ", "CD")
FACTORY_CODE_RE = re.compile(r"^(GZ|GZY)\d{0,3}$", re.IGNORECASE)

# 识别码：必须 ≥3 段，第 2 段是 1~2 位数字（单数字可补零）
IDENTIFIER_MIN_PARTS = 3
COLOR_CODE_RE = re.compile(r"^[0-9]{1,2}$")
# 两段粘连：`YD140-19XL` 是「工厂码-色号+尺码」漏写了一个分隔符
GLUED_COLOR_SIZE_RE = re.compile(r"^([0-9]{1,2})([A-Z][A-Z0-9]*)$")
# 下划线当分隔符：`YSS012-1_L`、`YSS002-21_12W`（领星建档手误，542 条全库）
IDENTIFIER_SEPARATOR_FIX = str.maketrans({"_": "-"})

# 尺码：`8Y` → `08Y`、`3T` → `03T` 这类「1 位数字 + 年龄单位」需要补零；
# `2XL`/`3XL`/`4XL` 是成人标准大码，**不补零**。
SIZE_PAD_RE = re.compile(r"^([1-9])([YTM])$")            # 8Y / 3T → 补零
SIZE_ALREADY_PADDED_RE = re.compile(r"^[0-9]{2}[YTM]$")   # 08Y / 16M
SIZE_BIG_RE = re.compile(r"^[1-9]XL$")                     # 2XL / 3XL / 4XL
SIZE_WAIST_RE = re.compile(r"^[1-9][0-9]W$")               # 大码 12W / 22W
SIZE_HEIGHT_RE = re.compile(r"^[0-9]{2,3}$")               # 身高码 110 / 140 / 170
SIZE_LETTER_RE = re.compile(r"^(X{0,3}[SML]|X{1,3}L|[2-5]X{1,2}L)$")  # XS…XXXL / 2XL / XXS
# 这些写法语料里存在但含义待业务定义，不能机械归一（`00M` 必须排在补零规则之前判）
SIZE_UNRESOLVED_RE = re.compile(
    r"^(0XL|00[YTM]|00[A-Z]|[0-9]{1,3}-[0-9]{1,3}\s*MONTHS?|[0-9]{1,2}\s*MONTHS?)$"
)

SIZE_NORMALIZED = "normalized"      # 已符合规范
SIZE_PADDED = "padded"              # 由本模块补零得到规范值
SIZE_UNRESOLVED = "unresolved"      # 需业务定义，不得自动改
SIZE_UNKNOWN = "unknown"            # 字典与规则都覆盖不到


def normalize_size_code(raw: str | None, dictionary: set[str] | None = None) -> tuple[str | None, str]:
    """把尺码写法归一到规范值。

    返回 ``(规范值, 状态)``；状态为 ``SIZE_UNRESOLVED`` / ``SIZE_UNKNOWN`` 时
    规范值为 None（不猜）。
    """
    if raw is None:
        return None, SIZE_UNKNOWN
    value = raw.strip().upper()
    if not value:
        return None, SIZE_UNKNOWN
    if dictionary and value in dictionary:
        return value, SIZE_NORMALIZED
    # 必须先判「待业务定义」：`00M` 形似补零写法，但语义是"0 号大码"，不能当成 00M
    if SIZE_UNRESOLVED_RE.match(value):
        return None, SIZE_UNRESOLVED
    match = SIZE_PAD_RE.match(value)
    if match:
        # 补零是编码规范要求，与字典是否已收录无关；字典缺项单独统计
        return f"0{match.group(1)}{match.group(2)}", SIZE_PADDED
    if (
        SIZE_ALREADY_PADDED_RE.match(value)
        or SIZE_BIG_RE.match(value)
        or SIZE_WAIST_RE.match(value)
        or SIZE_HEIGHT_RE.match(value)
        or SIZE_LETTER_RE.match(value)
    ):
        # 写法合规但字典可能未收录（如 18Y、XXS、170）——形态没问题，字典缺项单独统计
        return value, SIZE_NORMALIZED
    return None, SIZE_UNKNOWN


def is_fake_style(
    style_code: str | None, *, has_own_named_sku: bool | None = None
) -> str | None:
    """款号是否为「假款号」，返回原因码（None 表示可信）。

    假款号的形态：
      * 平台前缀 / 超短：`20` / `90` / `DH` —— 同一个「款号」下挂 4~13 个真款
      * 工厂码：`GZ111` —— 一个工厂码对应 3 个真实款
      * 数字 id 被误当款号：`3202`、`3186` —— **但必须补证据**

    ⚠️ 纯数字款号不能只看形态。业务 2026-11-18 明确确认 `2021` / `9001` / `2039`
    是**正常款号**（各挂 139~184 个花色、373~534 个 SKU）。实测区别很清楚：

        款号      自己命名的 SKU   总 SKU   结论
        9001           534          534    ✅ 真款号（100% 自己命名）
        2021           492          492    ✅ 真款号
        3186             0          117    ❌ 空壳，数字 id 被当款号
        3202             0           36    ❌ 空壳

    因此纯数字需要 ``has_own_named_sku`` 这个证据：为 None 时返回
    ``numeric_id_unverified``（待核），调用方应补上"该款号名下是否有以自己
    命名的 SKU"再判定。这一条与 `seed_sku_style_override.py` 的 S5 空壳规则同源。
    """
    if style_code is None:
        return "empty"
    value = style_code.strip()
    if not value:
        return "empty"
    if FACTORY_CODE_RE.match(value):
        return "factory_code"
    # 平台前缀先于纯数字判：`20`/`90` 是前缀，不是"数字 id"
    if value in PLATFORM_PREFIXES:
        return "platform_prefix"
    if value.isdigit():
        if has_own_named_sku is None:
            return "numeric_id_unverified"
        return None if has_own_named_sku else "numeric_id"
    if len(value) <= 2:
        return "too_short"
    return None


def split_identifier(identifier: str | None) -> dict[str, str | None]:
    """拆识别码为 工厂码 / 款号段 / 色号 / 尺码（不做业务判断）。

    与数据库函数 ``mdm.parse_sku_identifier()`` 保持同一规则：
    优先左切（第 2 段是 1~2 位数字），失败且倒数第 2 段是数字时右切，
    都不成立时色号留空（色名不猜）。
    """
    if identifier is None or not identifier.strip():
        return {"factory_code": None, "color_code": None, "size_code": None}
    # 归一：下划线当分隔符（实测全库 542 条，替换后 100% 可解析、零撞车）
    parts = identifier.strip().translate(IDENTIFIER_SEPARATOR_FIX).split("-")
    # 两段粘连：色号与尺码之间漏了连字符
    if len(parts) == 2:
        glued = GLUED_COLOR_SIZE_RE.match(parts[1])
        if glued:
            return {
                "factory_code": parts[0],
                "color_code": glued.group(1).zfill(2),
                "size_code": glued.group(2),
            }
    if len(parts) < IDENTIFIER_MIN_PARTS:
        return {"factory_code": None, "color_code": None, "size_code": None}
    if COLOR_CODE_RE.match(parts[1]):
        return {
            "factory_code": parts[0],
            "color_code": parts[1].zfill(2),
            "size_code": "-".join(parts[2:]),
        }
    if len(parts) >= 4 and COLOR_CODE_RE.match(parts[-2]):
        return {
            "factory_code": "-".join(parts[:-2]),
            "color_code": parts[-2].zfill(2),
            "size_code": parts[-1],
        }
    return {
        "factory_code": parts[0],
        "color_code": None,
        "size_code": "-".join(parts[2:]),
    }


def validate_identifier(identifier: str | None) -> list[str]:
    """校验识别码结构，返回问题码列表（空列表表示合规）。

    问题码：
      * ``identifier_missing``        —— 识别码为空
      * ``identifier_too_short``      —— 不足 3 段（且不像粘连写法）
      * ``identifier_needs_normalize``—— 用下划线分隔或色号尺码粘连，可自动归一
      * ``color_not_numeric``         —— 第 2 段不是 1~2 位数字（色名/畸形）
      * ``size_missing``              —— 拆不出尺码

    注意：``identifier_needs_normalize`` 只提示建档写法不规范，**不算数据错误**
    ——解析层已自动归一，下游拿到的款号/色号/尺码是对的。
    """
    problems: list[str] = []
    if identifier is None or not identifier.strip():
        return ["identifier_missing"]
    raw_parts = identifier.strip().split("-")
    parsed = split_identifier(identifier)
    if identifier.strip().count("_") or (
        len(raw_parts) == 2 and GLUED_COLOR_SIZE_RE.match(raw_parts[1])
    ):
        problems.append("identifier_needs_normalize")
    if parsed["color_code"] is None and parsed["size_code"] is None:
        if len(raw_parts) < IDENTIFIER_MIN_PARTS:
            return problems + ["identifier_too_short"]
    if len(raw_parts) < IDENTIFIER_MIN_PARTS and "identifier_needs_normalize" not in problems:
        return problems + ["identifier_too_short"]
    if parsed["color_code"] is None:
        problems.append("color_not_numeric")
    if not parsed["size_code"]:
        problems.append("size_missing")
    return problems


def validate_new_sku(
    *,
    identifier: str | None,
    style_code: str | None,
    factory_code: str | None = None,
    existing_identifiers: set[str] | None = None,
    size_dictionary: set[str] | None = None,
) -> list[str]:
    """新 SKU 入库校验：返回问题码列表，空列表表示符合标准。

    只做判定，不改数据；调用方决定写异常队列还是阻断。
    """
    problems = list(validate_identifier(identifier))
    fake = is_fake_style(style_code)
    if fake == "numeric_id_unverified":
        # 数字款号可能是有效的（2021/9001/2039 已确认），新 SKU 只提示复核
        problems.append("numeric_style_needs_review")
    elif fake:
        problems.append(f"fake_style:{fake}")
    parsed = split_identifier(identifier)
    factory = factory_code or parsed["factory_code"]
    if not factory:
        problems.append("factory_code_missing")
    elif is_fake_style(factory) and factory.strip().isdigit():
        # 工厂码是纯数字时无法与色号区分，结构必然歧义
        problems.append("factory_code_numeric")
    size = parsed["size_code"]
    if size:
        normalized, status = normalize_size_code(size, size_dictionary)
        if status == SIZE_UNRESOLVED:
            problems.append(f"size_undefined:{size}")
        elif status == SIZE_UNKNOWN:
            problems.append(f"size_unknown:{size}")
        elif status == SIZE_PADDED:
            # 写法不规范但可自动归一：不算违规，只提示建档人改输入
            problems.append(f"size_needs_padding:{size}->{normalized}")
    if existing_identifiers and identifier:
        if identifier.strip() in existing_identifiers:
            problems.append("identifier_duplicated")
    return problems
