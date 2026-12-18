#!/usr/bin/env python3
"""SKU 三要素存量体检与修复预演（2026-11-18）。

只读：默认 `--report` 只统计并输出清单，不改任何数据。
真正落地分两条路，都不在本脚本里偷偷改数据：

  1. 尺码写法归一（`8Y`→`08Y`、`3T`→`03T`）
     必须改**解析规则**，不能直接 UPDATE 数据——`_refresh_mdm()` 每班会按
     识别码重算 `size_code`，直接改库第二天就被覆盖（迁移 116 负责）。
  2. 款号归位（`20`/`3202`/`GZ111` → 真款号）
     走 `mdm.sku_style_override`，由同步事务内的 `mdm.apply_sku_style_overrides()` 执行。

用法：
  python scripts/repair_sku_standards.py                # 全库体检（默认只读）
  python scripts/repair_sku_standards.py --active-only   # 只看近 90 天有销量的
  python scripts/repair_sku_standards.py --csv reports/xxx.csv
"""
from __future__ import annotations

import argparse
import csv
from collections import Counter, defaultdict
from pathlib import Path

from check_connection import database_connection
import sku_standards as std

ROOT = Path(__file__).resolve().parents[1]

SKU_SQL = """
SELECT
    ps.business_sku,
    ps.sku_identifier,
    ps.color_code,
    ps.size_code,
    COALESCE(NULLIF(btrim(st.model), ''), st.style_code) AS style_code,
    st.style_code AS stored_style_code,
    cw.colorway_code,
    o.canonical_style_code AS override_style_code,
    (ps.product_sku_id IN (
        SELECT DISTINCT product_sku_id FROM dws.msku_sales_daily
        WHERE sales_date >= current_date - 90 AND product_sku_id IS NOT NULL
    )) AS is_active
FROM mdm.product_sku AS ps
LEFT JOIN mdm.product_style AS st ON st.product_style_id = ps.product_style_id
LEFT JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN mdm.sku_style_override AS o
       ON o.business_sku = ps.business_sku AND o.enabled
"""

SIZE_DICT_SQL = "SELECT size_code FROM mdm.size_code WHERE status = 'active'"


def self_named_style(business_sku: str) -> str:
    """SKU 名里它"自称"的款号（剥掉平台前缀），用于核验数字款号是否真实。

    例：`2021-79-3XL` → `2021`（自称 2021）；`20-YSS506-06-S` → `YSS506`。
    业务 2026-11-18 确认 `2021`/`9001`/`2039` 是正常款号——判定依据就是
    款号名下有没有大量以自己命名的 SKU（这三个都是 100%）。
    """
    parts = business_sku.split("-")
    if parts and parts[0] in std.PLATFORM_PREFIXES and len(parts) > 1:
        return parts[1]
    return parts[0] if parts else ""


def load_rows(connection, *, active_only: bool) -> list[dict]:
    rows = connection.execute(SKU_SQL).fetchall()
    keys = [
        "business_sku",
        "sku_identifier",
        "color_code",
        "size_code",
        "style_code",
        "stored_style_code",
        "colorway_code",
        "override_style_code",
        "is_active",
    ]
    records = [dict(zip(keys, row)) for row in rows]
    if active_only:
        records = [r for r in records if r["is_active"]]
    return records


def analyze(records: list[dict], size_dict: set[str]) -> tuple[list[dict], dict]:
    # 数字款号是否真实，取决于「名下有没有以自己命名的 SKU」。这个统计必须用
    # **全库**口径，否则只看在售会把只在历史里出现的真款号误判成空壳。
    own_named: dict[str, int] = defaultdict(int)
    for record in records:
        style = record["style_code"]
        if style and self_named_style(record["business_sku"]) == style:
            own_named[style] += 1

    identifier_seen: dict[str, list[str]] = defaultdict(list)
    for record in records:
        ident = (record["sku_identifier"] or "").strip()
        if ident:
            identifier_seen[ident].append(record["business_sku"])

    findings: list[dict] = []
    stats: Counter = Counter()
    for record in records:
        ident = (record["sku_identifier"] or "").strip() or None
        parsed = std.split_identifier(ident)
        style = record["style_code"]
        override = record["override_style_code"]

        size = record["size_code"] or parsed["size_code"]
        normalized, size_status = std.normalize_size_code(size, size_dict)

        fake = std.is_fake_style(
            style, has_own_named_sku=own_named.get(style or "", 0) > 0
        )
        style_issue = None
        if fake:
            if override:
                style_issue = f"归位待应用:{fake}->{override}"
            else:
                style_issue = f"无覆盖规则:{fake}"

        dup = bool(ident) and len(identifier_seen.get(ident, [])) > 1
        problems = std.validate_identifier(ident)

        if size_status == std.SIZE_PADDED:
            stats["尺码可自动归一"] += 1
        elif size_status == std.SIZE_UNRESOLVED:
            stats["尺码待业务定义"] += 1
        elif size_status == std.SIZE_UNKNOWN and size:
            stats["尺码字典缺"] += 1
        if fake:
            stats["假款号"] += 1
            if not override:
                stats["假款号-无规则"] += 1
        if dup:
            stats["识别码重复"] += 1
        for problem in problems:
            stats[problem] += 1
        if not (size_status in (std.SIZE_PADDED, std.SIZE_UNRESOLVED, std.SIZE_UNKNOWN)
                or fake or dup or problems):
            stats["三要素合规"] += 1

        findings.append(
            {
                **record,
                "parsed_factory_code": parsed["factory_code"],
                "parsed_color_code": parsed["color_code"],
                "parsed_size_code": parsed["size_code"],
                "normalized_size_code": normalized,
                "size_status": size_status,
                "style_issue": style_issue,
                "identifier_duplicated": dup,
                "identifier_problems": ",".join(problems),
            }
        )
    return findings, dict(stats)


def print_report(findings: list[dict], stats: dict, *, active_only: bool) -> None:
    scope = "近 90 天有销量" if active_only else "全库"
    print(f"\n=== SKU 三要素体检（{scope}，共 {len(findings)} 个 SKU）")
    order = [
        "三要素合规",
        "尺码可自动归一",
        "假款号",
        "假款号-无规则",
        "尺码字典缺",
        "尺码待业务定义",
        "识别码重复",
        "identifier_missing",
        "identifier_too_short",
        "color_not_numeric",
        "size_missing",
    ]
    for key in order:
        if key in stats:
            print(f"  {key:<22} {stats[key]:>7}")
    extra = {k: v for k, v in stats.items() if k not in order}
    for key, value in sorted(extra.items(), key=lambda kv: -kv[1]):
        print(f"  {key:<22} {value:>7}")

    by_size = Counter(
        f"{f['size_code']}->{f['normalized_size_code']}"
        for f in findings
        if f["size_status"] == std.SIZE_PADDED
    )
    if by_size:
        print("\n--- 尺码归一映射（前 15）")
        for pair, count in by_size.most_common(15):
            print(f"  {pair:<16} {count:>6}")

    unresolved = Counter(
        f["size_code"] for f in findings if f["size_status"] == std.SIZE_UNRESOLVED
    )
    if unresolved:
        print("\n--- 尺码待业务定义（不自动改）")
        for code, count in unresolved.most_common():
            print(f"  {code:<16} {count:>6}")

    dict_missing = Counter(
        f["size_code"] for f in findings if f["size_status"] == std.SIZE_UNKNOWN and f["size_code"]
    )
    if dict_missing:
        print("\n--- 尺码字典缺（形态合规，补字典即可）")
        for code, count in dict_missing.most_common(20):
            print(f"  {code:<16} {count:>6}")


def write_csv(findings: list[dict], path: Path) -> None:
    interesting = [
        f
        for f in findings
        if f["size_status"] != std.SIZE_NORMALIZED
        or f["style_issue"]
        or f["identifier_duplicated"]
        or f["identifier_problems"]
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(findings[0].keys()))
        writer.writeheader()
        writer.writerows(interesting)
    print(f"\n清单已写出: {path}（{len(interesting)} 行）")


def main() -> None:
    parser = argparse.ArgumentParser(description="SKU 三要素存量体检（只读）")
    parser.add_argument("--active-only", action="store_true", help="只看近 90 天有销量的 SKU")
    parser.add_argument("--csv", type=Path, help="把待处理清单写到指定 CSV")
    args = parser.parse_args()

    with database_connection() as connection:
        size_dict = {row[0] for row in connection.execute(SIZE_DICT_SQL).fetchall()}
        records = load_rows(connection, active_only=args.active_only)
    findings, stats = analyze(records, size_dict)
    print(f"尺码字典 {len(size_dict)} 项")
    print_report(findings, stats, active_only=args.active_only)
    if args.csv:
        write_csv(findings, args.csv)


if __name__ == "__main__":
    main()
