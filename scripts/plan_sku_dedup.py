#!/usr/bin/env python3
"""SKU 重复建档去重方案（只读预演，2026-11-18）。

不直接问"留哪条"，而是先用**可核查的证据**给每个重复组打分，选出建议保留的那条：

  证据                          权重   说明
  近 90 天有销量                +100   在卖的东西不能删
  被 Listing 挂接               +50    删了 Listing 会变成孤儿
  有库存（本地仓/FBA）           +30    有实物库存
  business_sku 无历史前缀        +20    `90-` / `DH-` / `20-` / `MJT-` 是旧写法
  识别码/色号/尺码完整           +10    编码质量
  最近被来源更新                 +5     仍在维护

输出的 `confidence` 字段：
  * `high`   —— 分差 ≥ 100，证据一边倒，可自动执行
  * `medium` —— 分差 30~99，建议按此执行但请扫一眼
  * `manual` —— 分差 < 30（典型是两条都有销量/都有 Listing），必须业务判断

默认只读；`--execute` 才会写 `mdm.sku_dedup_plan`（另需迁移），本脚本不直接改业务数据。

用法：
  python scripts/plan_sku_dedup.py                     # 全量预演
  python scripts/plan_sku_dedup.py --active-only       # 只看近 90 天在售
  python scripts/plan_sku_dedup.py --csv reports/x.csv
"""
from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from pathlib import Path

from check_connection import database_connection

ROOT = Path(__file__).resolve().parents[1]
LEGACY_PREFIXES = ("90-", "20-", "DH-", "MJT-", "YZ-", "CD-")

# 一条 SQL 取齐判定证据：销量、Listing、库存、前缀、编码完整度、更新时间
EVIDENCE_SQL = """
WITH active AS (
    SELECT product_sku_id, sum(units_sold) AS units
    FROM dws.msku_sales_daily
    WHERE sales_date >= current_date - 90 AND product_sku_id IS NOT NULL
    GROUP BY 1
),
listing AS (
    SELECT product_sku_id, count(*) AS listings,
           array_agg(DISTINCT asin) FILTER (WHERE asin IS NOT NULL) AS asins
    FROM mdm.channel_listing WHERE product_sku_id IS NOT NULL GROUP BY 1
),
local_stock AS (
    SELECT product_sku_id, sum(product_valid_num) AS qty
    FROM dwd.fact_local_inventory_current WHERE product_sku_id IS NOT NULL GROUP BY 1
),
fba_stock AS (
    SELECT product_sku_id, sum(total_fulfillable_quantity) AS qty
    FROM dwd.fact_fba_inventory_current WHERE product_sku_id IS NOT NULL GROUP BY 1
)
SELECT
    s.product_sku_id,
    s.business_sku,
    s.sku_identifier,
    st.canonical_style_code AS style_code,
    cw.colorway_code,
    s.color_code,
    s.size_code,
    coalesce(a.units, 0) AS units_90d,
    coalesce(l.listings, 0) AS listings,
    coalesce(l.asins, '{}'::text[]) AS asins,
    coalesce(ls.qty, 0) + coalesce(fs.qty, 0) AS stock,
    s.source_updated_at,
    s.created_at
FROM mdm.product_sku AS s
LEFT JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
LEFT JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = s.product_colorway_id
LEFT JOIN active AS a ON a.product_sku_id = s.product_sku_id
LEFT JOIN listing AS l ON l.product_sku_id = s.product_sku_id
LEFT JOIN local_stock AS ls ON ls.product_sku_id = s.product_sku_id
LEFT JOIN fba_stock AS fs ON fs.product_sku_id = s.product_sku_id
"""


def score(row: dict) -> tuple[int, list[str]]:
    """给单个 SKU 打分，返回 (分数, 依据列表)。"""
    total = 0
    reasons: list[str] = []
    if row["units_90d"]:
        total += 100
        reasons.append(f"在售{row['units_90d']}件")
    if row["listings"]:
        total += 50
        reasons.append(f"Listing{row['listings']}个")
    if row["stock"]:
        total += 30
        reasons.append(f"库存{row['stock']}")
    if not row["business_sku"].startswith(LEGACY_PREFIXES):
        total += 20
        reasons.append("无历史前缀")
    if row["sku_identifier"] and row["color_code"] and row["size_code"]:
        total += 10
        reasons.append("编码完整")
    if row["source_updated_at"]:
        total += 5
    return total, reasons


def group_key(row: dict, kind: str) -> str | None:
    if kind == "identifier":
        return row["sku_identifier"] or None
    if row["colorway_code"] and row["size_code"]:
        return f"{row['colorway_code']}|{row['size_code']}"
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="SKU 重复建档去重方案（只读）")
    parser.add_argument("--active-only", action="store_true")
    parser.add_argument("--csv", type=Path)
    parser.add_argument(
        "--execute",
        action="store_true",
        help="写入 mdm.sku_dedup_plan 并给废弃 SKU 打 duplicate_of 标记（不改 enabled、不删行）",
    )
    parser.add_argument(
        "--rollback",
        action="store_true",
        help="按方案表清除 duplicate_of 标记",
    )
    args = parser.parse_args()

    with database_connection(profile="sync") as connection:
        columns = [d.name for d in connection.execute(EVIDENCE_SQL).description]
        rows = [dict(zip(columns, r)) for r in connection.execute(EVIDENCE_SQL).fetchall()]

    plans: list[dict] = []
    for kind in ("identifier", "colorway_size"):
        groups: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            key = group_key(row, kind)
            if key:
                groups[key].append(row)
        for key, members in groups.items():
            if len(members) < 2:
                continue
            if args.active_only and not any(m["units_90d"] for m in members):
                continue
            # 关键判定：组内 ASIN 完全不相交 = 不同商品被并进同一个花色，
            # 不是重复建档，不能合并（实测 16 组 AN-T101 vs YZ-YT101 就是这种）
            asin_sets = [set(m["asins"]) for m in members if m["asins"]]
            if asin_sets:
                union = set().union(*asin_sets)
                if len(union) > 1 and not (asin_sets[0] & asin_sets[1]):
                    plans.append(
                        {
                            "dup_kind": kind,
                            "dup_key": key,
                            "confidence": "colorway_conflict",
                            "keep_sku": members[0]["business_sku"],
                            "keep_id": members[0]["product_sku_id"],
                            "keep_evidence": f"ASIN {','.join(sorted(asin_sets[0])[:2])}",
                            "keep_score": 0,
                            "drop_sku": members[1]["business_sku"],
                            "drop_id": members[1]["product_sku_id"],
                            "drop_evidence": f"ASIN {','.join(sorted(asin_sets[1])[:2])}",
                            "drop_score": 0,
                            "group_size": len(members),
                            "drop_units_90d": members[1]["units_90d"],
                            "drop_listings": members[1]["listings"],
                            "drop_stock": members[1]["stock"],
                        }
                    )
                    continue
            scored = []
            for member in members:
                point, reasons = score(member)
                scored.append((point, member, reasons))
            scored.sort(key=lambda x: -x[0])
            best_point, best, best_reasons = scored[0]
            second_point, second, second_reasons = scored[1]
            gap = best_point - second_point
            confidence = "high" if gap >= 100 else ("medium" if gap >= 30 else "manual")
            plans.append(
                {
                    "dup_kind": kind,
                    "dup_key": key,
                    "confidence": confidence,
                    "keep_sku": best["business_sku"],
                    "keep_id": best["product_sku_id"],
                    "keep_evidence": "；".join(best_reasons) or "仅存在",
                    "keep_score": best_point,
                    "drop_sku": second["business_sku"],
                    "drop_id": second["product_sku_id"],
                    "drop_evidence": "；".join(second_reasons) or "仅存在",
                    "drop_score": second_point,
                    "group_size": len(members),
                    "drop_units_90d": second["units_90d"],
                    "drop_listings": second["listings"],
                    "drop_stock": second["stock"],
                }
            )

    order = {"colorway_conflict": 0, "manual": 1, "medium": 2, "high": 3}
    plans.sort(key=lambda p: (order[p["confidence"]], p["dup_kind"], p["dup_key"]))
    stats: dict[str, int] = defaultdict(int)
    for plan in plans:
        stats[plan["confidence"]] += 1
    print(f"重复组 {len(plans)} 组")
    for level in ("high", "medium", "manual", "colorway_conflict"):
        label = level if level != "colorway_conflict" else "花色冲突(不合并)"
        print(f"  {label:20} {stats[level]:>4} 组")
    manual = [p for p in plans if p["confidence"] == "manual"]
    if manual:
        print("\n必须人工判断的组（两边都有销量或都无任何证据）：")
        for plan in manual[:12]:
            print(
                f"  [{plan['dup_key']}] {plan['keep_sku']}({plan['keep_evidence']}) "
                f"vs {plan['drop_sku']}({plan['drop_evidence']})"
            )
    output = args.csv or (ROOT / "reports" / "SKU去重建议-2026-11-18.csv")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(plans[0].keys()))
        writer.writeheader()
        writer.writerows(plans)
    print(f"\n建议清单: {output}（{len(plans)} 组）")

    if args.rollback:
        with database_connection(profile="sync") as connection:
            cleared = connection.execute(
                """
                UPDATE mdm.product_sku AS s
                SET attributes = s.attributes - 'duplicate_of' - 'dedup_at',
                    updated_at = now()
                FROM mdm.sku_dedup_plan AS p
                WHERE p.drop_sku = s.business_sku
                  AND p.executed_at IS NOT NULL
                  AND s.attributes ? 'duplicate_of'
                """
            ).rowcount
            connection.execute("UPDATE mdm.sku_dedup_plan SET executed_at = NULL")
        print(f"已回滚 {cleared} 个 SKU 的 duplicate_of 标记")
        return

    if not args.execute:
        print("\n[dry-run] 未写库。加 --execute 执行标记（不改 enabled、不删行）。")
        return

    actionable = [p for p in plans if p["confidence"] in ("high", "medium")]
    with database_connection(profile="sync") as connection:
        for plan in plans:
            connection.execute(
                """
                INSERT INTO mdm.sku_dedup_plan (
                    dup_kind, dup_key, confidence, keep_sku, drop_sku,
                    keep_evidence, drop_evidence, drop_units_90d, drop_listings, drop_stock
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (dup_kind, dup_key, drop_sku) DO UPDATE
                SET confidence = EXCLUDED.confidence,
                    keep_sku = EXCLUDED.keep_sku,
                    keep_evidence = EXCLUDED.keep_evidence,
                    drop_evidence = EXCLUDED.drop_evidence,
                    drop_units_90d = EXCLUDED.drop_units_90d,
                    drop_listings = EXCLUDED.drop_listings,
                    drop_stock = EXCLUDED.drop_stock,
                    planned_at = now()
                """,
                (
                    plan["dup_kind"], plan["dup_key"], plan["confidence"],
                    plan["keep_sku"], plan["drop_sku"],
                    plan["keep_evidence"], plan["drop_evidence"],
                    plan["drop_units_90d"], plan["drop_listings"], plan["drop_stock"],
                ),
            )
        # 只为 high/medium 打标记；colorway_conflict 与 manual 一律不动
        marked = 0
        for plan in actionable:
            marked += connection.execute(
                """
                UPDATE mdm.product_sku AS s
                SET attributes = coalesce(s.attributes, '{}'::jsonb)
                         || jsonb_build_object('duplicate_of', %s::text, 'dedup_at', now()),
                    updated_at = now()
                FROM mdm.sku_dedup_plan AS p
                WHERE p.drop_sku = s.business_sku
                  AND p.keep_sku = %s::text
                  AND p.confidence IN ('high', 'medium')
                  AND NOT (s.attributes ? 'duplicate_of')
                """,
                (plan["keep_sku"], plan["keep_sku"]),
            ).rowcount
        connection.execute(
            "UPDATE mdm.sku_dedup_plan SET executed_at = now() "
            "WHERE confidence IN ('high','medium') AND executed_at IS NULL"
        )
    print(f"已登记方案 {len(plans)} 组，其中 {len(actionable)} 组标记废弃，"
          f"本次新标记 {marked} 个 SKU")


if __name__ == "__main__":
    main()
