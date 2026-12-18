"""服务端内联 SVG 图表（零依赖、无外链）。

每个函数都返回完整的 ``<svg>`` 字符串，颜色只取设计稿的蓝 / 橙 / 青 / 绿 / 黄 / 红。
所有外部文本都经过转义；空数据仍画坐标轴并给「暂无数据」，不画假曲线。
"""

from __future__ import annotations

import math
from html import escape
from typing import Any, Callable, Mapping, Sequence

BLUE = "#257de0"
ORANGE = "#f47230"
TEAL = "#00b894"
GOOD = "#12b76a"
WARN = "#f79009"
BAD = "#f04438"
GRID = "#eef2f8"
AXIS_TEXT = "#8b96a8"
INK = "#162033"
MUTED = "#748096"
TRACK = "#e9eef7"

LEVEL_COLORS = {"good": GOOD, "warn": WARN, "bad": BAD, "info": BLUE}
# 设计稿里条形图用的是青/黄/红三档（青比「绿 12b76a」更醒目），与图例一致。
BAR_LEVEL_COLORS = {"good": TEAL, "warn": WARN, "bad": BAD}


def _t(value: Any) -> str:
    return escape(str(value), quote=True)


def _text_width(text: str, size: float = 12) -> float:
    """粗略估算文本宽度：中日韩全角按 1 个字宽，其余按 0.56 字宽。"""
    width = 0.0
    for char in str(text):
        width += size if ord(char) > 0x2E80 else size * 0.56
    return width


def _clip(text: str, max_width: float, size: float = 12) -> str:
    text = str(text)
    if _text_width(text, size) <= max_width:
        return text
    out = ""
    for char in text:
        if _text_width(out + char + "…", size) > max_width:
            break
        out += char
    return (out + "…") if out else "…"


def _fmt_int(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def _nice_scale(max_value: int, ticks: int = 4) -> tuple[float, list[float]]:
    if max_value <= 0:
        return float(ticks), [float(i) for i in range(ticks + 1)]
    raw = max_value / ticks
    magnitude = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    step = magnitude
    for multiplier in (1, 2, 2.5, 5, 10):
        step = magnitude * multiplier
        if step >= raw:
            break
    top = step * ticks
    return top, [step * index for index in range(ticks + 1)]


# ---------------------------------------------------------------------------
# 面积 + 折线：每日收单趋势
# ---------------------------------------------------------------------------


def area_line_chart(
    series: Sequence[Mapping[str, Any]],
    *,
    unit: str = "份",
    width: int = 720,
    height: int = 210,
    color: str = BLUE,
    label_format: Callable[[Any], str] | None = None,
) -> str:
    label_format = label_format or (lambda value: str(value)[5:10])
    left, right, top, bottom = 46, width - 36, 20, 178
    points = [
        (point.get("date"), _safe_int(point.get("count"))) for point in (series or ())
    ]
    count = len(points)
    aria = f"{unit}每日趋势"
    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="{_t(aria)}">'
    ]

    total = sum(value for _, value in points)
    top_value, ticks = _nice_scale(max((value for _, value in points), default=0))

    parts.append(f'<g stroke="{GRID}" stroke-width="1">')
    for index, tick in enumerate(ticks):
        y = bottom - (tick / top_value) * (bottom - top) if top_value else bottom
        parts.append(f'<line x1="0" y1="{y:.1f}" x2="{width}" y2="{y:.1f}"/>')
    parts.append("</g>")

    parts.append(f'<g fill="{AXIS_TEXT}" font-size="11">')
    for tick in ticks:
        y = bottom - (tick / top_value) * (bottom - top) if top_value else bottom
        parts.append(f'<text x="2" y="{y + 4:.1f}">{_fmt_int(round(tick))}</text>')
    parts.append("</g>")

    if count == 0 or total == 0:
        parts.append(
            f'<text x="{(left + right) / 2:.0f}" y="{(top + bottom) / 2:.0f}" '
            f'text-anchor="middle" font-size="13" fill="{MUTED}">这段时间没有收单记录</text>'
        )
        parts.append("</svg>")
        return "".join(parts)

    step = (right - left) / max(count - 1, 1)
    coords = []
    for index, (day, value) in enumerate(points):
        x = left + step * index
        y = bottom - (value / top_value) * (bottom - top)
        coords.append((x, y, day, value))

    line = " L".join(f"{x:.1f} {y:.1f}" for x, y, _, _ in coords)
    first_x = coords[0][0]
    last_x = coords[-1][0]
    parts.append(
        f'<path d="M{line}" fill="none" '
        f'stroke="{color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>'
    )
    parts.append(
        f'<path d="M{line} L{last_x:.1f} {bottom} L{first_x:.1f} {bottom} Z" '
        f'fill="{color}" opacity=".07"/>'
    )

    # 最近两个点加实心圆，标出「当前水位」而不制造额外噪声。
    for x, y, _, _ in coords[-2:]:
        parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{color}"/>')

    label_indexes = sorted({0, count // 3, (count * 2) // 3, count - 1})
    parts.append(f'<g fill="{AXIS_TEXT}" font-size="11">')
    for index in label_indexes:
        x, _, day, _ = coords[index]
        anchor = "start" if index == 0 else "end" if index == count - 1 else "middle"
        parts.append(
            f'<text x="{min(max(x, left), right):.1f}" y="{height - 10}" '
            f'text-anchor="{anchor}">{_t(label_format(day))}</text>'
        )
    parts.append("</g>")

    last_day, last_value = points[-1]
    pill_text = f"{label_format(last_day)} · 收单 {_fmt_int(last_value)} {unit}"
    pill_width = _text_width(pill_text, 11) + 20
    pill_x = max(right - pill_width, 2)
    parts.append(
        f'<g><rect x="{pill_x:.1f}" y="2" width="{pill_width:.1f}" height="24" rx="7" '
        f'fill="#0b1830"/><text x="{pill_x + 10:.1f}" y="18" fill="#fff" '
        f'font-size="11">{_t(pill_text)}</text></g>'
    )
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# 横向条形：按群收单 Top 8
# ---------------------------------------------------------------------------


def group_bar_chart(
    rows: Sequence[Mapping[str, Any]],
    *,
    width: int = 360,
    empty_text: str = "这段时间没有收单记录",
) -> str:
    rows = list(rows or ())
    row_height, first_y = 28, 12
    height = max(len(rows) * row_height + 12, 120)
    label_width, bar_x, bar_max = 66, 78, width - 78 - 74
    max_value = max((_safe_int(row.get("count")) for row in rows), default=0)
    parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="按群收单">'
    ]
    if not rows:
        parts.append(
            f'<text x="{width / 2:.0f}" y="{height / 2:.0f}" text-anchor="middle" '
            f'font-size="13" fill="{MUTED}">{_t(empty_text)}</text>'
        )
        parts.append("</svg>")
        return "".join(parts)

    for index, row in enumerate(rows):
        y = first_y + index * row_height
        name = _clip(row.get("group") or "未登记供应商群", label_width)
        missing = bool(row.get("missing"))
        count = _safe_int(row.get("count"))
        parts.append(
            f'<text x="8" y="{y + 12}" font-size="12" fill="{INK}">{_t(name)}</text>'
        )
        if missing and count == 0:
            parts.append(
                f'<rect x="{bar_x}" y="{y}" width="10" height="12" rx="4" fill="{BAD}"/>'
                f'<text x="{bar_x + 18}" y="{y + 10}" font-size="11" fill="{BAD}">'
                f"0 · 货到没发单</text>"
            )
            continue
        bar_width = bar_max if max_value <= 0 else max(bar_max * count / max_value, 4)
        parts.append(
            f'<rect x="{bar_x}" y="{y}" width="{bar_width:.1f}" height="12" rx="4" '
            f'fill="{ORANGE if missing else BLUE}"/>'
            f'<text x="{bar_x + bar_width + 8:.1f}" y="{y + 10}" font-size="11" '
            f'fill="{ORANGE if missing else INK}">{_fmt_int(count)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# 横向进度条：按群填写率
# ---------------------------------------------------------------------------


def fill_rate_chart(
    rows: Sequence[Mapping[str, Any]],
    *,
    width: int = 340,
    empty_text: str = "没有在产单",
) -> str:
    rows = list(rows or ())
    row_height, first_y = 30, 13
    height = max(len(rows) * row_height + 20, 120)
    bar_x, bar_width = 96, width - 96 - 44
    parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="按群填写率">'
    ]
    if not rows:
        parts.append(
            f'<text x="{width / 2:.0f}" y="{height / 2:.0f}" text-anchor="middle" '
            f'font-size="13" fill="{MUTED}">{_t(empty_text)}</text>'
        )
        parts.append("</svg>")
        return "".join(parts)

    for index, row in enumerate(rows):
        y = first_y + index * row_height
        rate = max(0, min(100, _safe_int(row.get("rate"))))
        color = BAR_LEVEL_COLORS.get(str(row.get("level")), TEAL)
        name = _clip(row.get("group") or "未登记供应商群", bar_x - 16)
        parts.append(
            f'<text x="8" y="{y + 12}" font-size="11" fill="{INK}">{_t(name)}</text>'
            f'<rect x="{bar_x}" y="{y + 1}" width="{bar_width}" height="12" rx="4" '
            f'fill="{TRACK}"/>'
            f'<rect x="{bar_x}" y="{y + 1}" width="{bar_width * rate / 100:.1f}" '
            f'height="12" rx="4" fill="{color}"/>'
            f'<text x="{width - 32}" y="{y + 11}" font-size="11" fill="{INK}">{rate}%</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# 环形图：生产状态分布
# ---------------------------------------------------------------------------


def donut_chart(
    items: Sequence[Mapping[str, Any]],
    *,
    total: int | None = None,
    center_label: str = "在产单",
    width: int = 300,
    height: int = 210,
) -> str:
    items = list(items or ())
    total = sum(_safe_int(item.get("count")) for item in items) if total is None else total
    radius, stroke = 62, 26
    circumference = 2 * math.pi * radius
    cx, cy = 110, 100
    parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" '
        f'aria-label="{_t(center_label)}分布">',
        f'<g transform="translate({cx},{cy})">',
        f'<circle r="{radius}" fill="none" stroke="{TRACK}" stroke-width="{stroke}"/>',
    ]
    if total > 0:
        offset = 0.0
        for item in items:
            share = _safe_int(item.get("count")) / total
            length = circumference * share
            if length <= 0:
                continue
            parts.append(
                f'<circle r="{radius}" fill="none" stroke="{_t(item.get("color") or BLUE)}" '
                f'stroke-width="{stroke}" stroke-dasharray="{length:.2f} '
                f'{circumference - length:.2f}" stroke-dashoffset="{-offset:.2f}" '
                f'transform="rotate(-90)"/>'
            )
            offset += length
    parts.append(
        f'<text y="-2" text-anchor="middle" font-size="22" font-weight="650" fill="{INK}">'
        f"{_fmt_int(total)}</text>"
        f'<text y="18" text-anchor="middle" font-size="11" fill="{MUTED}">'
        f"{_t(center_label)}</text></g>"
    )

    # 图例必须与弧段一一对应：这里**不能截断**，否则「其他 / 未填」画了弧却
    # 没有图例，图例合计就会小于环心总数（手册 §2.2：图例合计 = 在产单总数）。
    # 段数由指标层控制（最多 5 段：前 3 + 其他 + 未填）。
    legend_rows = items
    rows_height = (len(legend_rows) - 1) * 30 + 10 if legend_rows else 0
    start_y = max(20, (height - rows_height) // 2) if legend_rows else 100
    for index, item in enumerate(legend_rows):
        y = start_y + index * 30
        label = _clip(item.get("label") or "未填", 78, 12)
        parts.append(
            f'<rect x="200" y="{y}" width="10" height="10" rx="3" '
            f'fill="{_t(item.get("color") or BLUE)}"/>'
            f'<text x="218" y="{y + 9}" font-size="12" fill="#3c4b63">{_t(label)} '
            f'{_fmt_int(item.get("count"))}</text>'
        )
    if total == 0:
        parts.append(
            f'<text x="200" y="{start_y + 9}" font-size="12" fill="{MUTED}">暂无在产单</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
