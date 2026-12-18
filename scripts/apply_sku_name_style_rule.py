#!/usr/bin/env python3
"""按「SKU 名标准三段」修正款号（业务 2026-11-19 确认的规则）。

规则：
    SKU 名去掉 `20-`/`90-`/`DH-`/`CD-`/`MJT-`/`YZ-` 历史前缀后，
    若符合 `款号-1~2位数字色号-尺码`，则**以 SKU 名的款号为准**。

    优先级：SKU 名标准三段 > 识别码 > 库内款号

不适用（仍以识别码为准）：
    * SKU 名是色名写法，如 `EQ007-Black-140`（色号不是数字）
    * SKU 名去掉前缀后不足三段
    * 目标款号在 mdm.product_style 不存在（需先建档）

用法：
  python scripts/apply_sku_name_style_rule.py            # dry-run
  python scripts/apply_sku_name_style_rule.py --execute  # 写入覆盖并应用
  python scripts/apply_sku_name_style_rule.py --verify
"""
from __future__ import annotations

import argparse
import re
from collections import Counter

from check_connection import database_connection

LEGACY_PREFIX = re.compile(r"^(20|90|DH|CD|MJT|YZ)-")
STANDARD_NAME = re.compile(r"^([A-Za-z][A-Za-z0-9]*)-([0-9]{1,2})-([A-Za-z0-9]+)$")

CANDIDATE_SQL = """
SELECT
    s.business_sku,
    s.sku_identifier,
    st.canonical_style_code AS stored_style,
    -- 注意：必须用 LEFT JOIN LATERAL。写成 (mdm.parse_sku_identifier(x)).style_code
    -- 时，函数返回 0 行会让**整行被丢弃** —— 恰好把「识别码解析失败」的 SKU 全漏掉，
    -- 而那正是最该处理的（如 20-YSS667-00-14Y，识别码只有 YSS667-00 两段）。
    p.style_code AS identifier_style,
    o.canonical_style_code AS existing_override,
    (s.product_sku_id IN (
        SELECT DISTINCT product_sku_id FROM dws.msku_sales_daily
        WHERE sales_date >= current_date - 90 AND product_sku_id IS NOT NULL
    )) AS is_active
FROM mdm.product_sku AS s
JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
LEFT JOIN mdm.sku_style_override AS o
       ON o.business_sku = s.business_sku AND o.enabled
LEFT JOIN LATERAL mdm.parse_sku_identifier(s.sku_identifier) AS p ON TRUE
WHERE s.sku_identifier IS NOT NULL
"""


def build(rows: list[dict], styles: set[str]) -> tuple[list[dict], Counter]:
    plans: list[dict] = []
    stats: Counter = Counter()
    for row in rows:
        stripped = LEGACY_PREFIX.sub("", row["business_sku"])
        match = STANDARD_NAME.match(stripped)
        if not match:
            stats["SKU名非标准三段"] += 1
            continue
        name_style = match.group(1)
        if name_style == row["stored_style"]:
            stats["已一致"] += 1
            continue
        if name_style not in styles:
            stats["目标款号不存在"] += 1
            continue
        if row["existing_override"] == name_style:
            stats["已有覆盖且一致"] += 1
            continue
        kind = (
            "sku名与识别码一致"
            if row["identifier_style"] == name_style
            else "仅SKU名如此(识别码不同)"
        )
        stats[kind] += 1
        plans.append(
            {
                "business_sku": row["business_sku"],
                "source_style": row["stored_style"],
                "target_style": name_style,
                "identifier_style": row["identifier_style"],
                "kind": kind,
                "is_active": row["is_active"],
            }
        )
    return plans, stats


def main() -> None:
    parser = argparse.ArgumentParser(description="按 SKU 名标准三段修正款号（默认 dry-run）")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    with database_connection(profile="admin" if args.execute else "sync") as connection:
        cur = connection.cursor()
        if args.verify:
            cur.execute(
                """
                SELECT count(*) FILTER (WHERE enabled),
                       count(*) FILTER (WHERE enabled AND applied_at IS NOT NULL)
                FROM mdm.sku_style_override WHERE reason_code = 'S6_sku_name_standard'
                """
            )
            enabled, applied = cur.fetchone()
            print(f"S6 覆盖启用 {enabled} 条，已应用 {applied} 条")
            return

        cur.execute(CANDIDATE_SQL)
        columns = [d.name for d in cur.description]
        rows = [dict(zip(columns, r)) for r in cur.fetchall()]
        cur.execute("SELECT style_code FROM mdm.product_style")
        styles = {r[0] for r in cur.fetchall()}

        plans, stats = build(rows, styles)
        print("=== 判定")
        for key, value in stats.most_common():
            print(f"  {key:24} {value:>6}")
        print(f"\n可写入覆盖: {len(plans)} 条（在售 {sum(1 for p in plans if p['is_active'])} 条）")
        by_style = Counter(f"{p['source_style']} → {p['target_style']}" for p in plans)
        print("  按款号迁移:")
        for pair, n in by_style.most_common(15):
            print(f"    {pair:34} {n:>4}")

        if not args.execute:
            print("\n[dry-run] 未写库。加 --execute 写入覆盖表并立即应用。")
            return

        for plan in plans:
            cur.execute(
                """
                INSERT INTO mdm.sku_style_override
                    (business_sku, canonical_style_code, source_style_code,
                     reason_code, evidence, enabled)
                VALUES (%s, %s, %s, 'S6_sku_name_standard', %s, true)
                ON CONFLICT (business_sku) DO UPDATE
                SET canonical_style_code = EXCLUDED.canonical_style_code,
                    source_style_code = EXCLUDED.source_style_code,
                    reason_code = 'S6_sku_name_standard',
                    evidence = EXCLUDED.evidence,
                    enabled = true
                """,
                (
                    plan["business_sku"],
                    plan["target_style"],
                    plan["source_style"],
                    f"SKU名标准三段；{plan['kind']}；识别码款号={plan['identifier_style']}",
                ),
            )
        print(f"已写入覆盖 {len(plans)} 条")
        cur.execute("SELECT * FROM mdm.apply_sku_style_overrides()")
        enabled, moved, missing = cur.fetchone()
        connection.commit()
        print(f"立即应用: 启用 {enabled}, 移动 {moved}, SKU 缺失 {missing}")


if __name__ == "__main__":
    main()
