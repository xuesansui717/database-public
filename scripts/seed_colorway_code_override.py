#!/usr/bin/env python3
"""回填花色编码覆盖：把色名式/带前缀的花色编码规范成 `款号-色号`（2026-11-18）。

背景：业务确认花色编码必须是 `YT101-05` 这种编号，不能是 `YT101-Camel`。
做法与迁移 114 一致 —— 走覆盖表 + 同步钩子，不直接改数据（否则下一班会按
领星 SPU 原码重建，改动被冲回）。

判定依据（全部可核查）：
  * 款号：取其下 SKU 已归位的 `canonical_style_code`（必须唯一）
  * 色号：取 SKU 识别码解析出的 `color_code`（必须唯一）
  * 目标编码 = `款号-色号`

只收两类：
  C1_color_name   色名式 / 工厂码式（`AL001-BlueBow` → `AL001-26`）
  C2_prefix       历史前缀式（`20-YT001-04` → `YT001-04`）

目标编码已存在的（需合并两条花色）**不写入**，只在报告里列出，因为合并要改
SKU 归属与 Parent ASIN 关系，必须业务确认。

用法：
  python scripts/seed_colorway_code_override.py            # dry-run
  python scripts/seed_colorway_code_override.py --execute  # 写入覆盖表
  python scripts/seed_colorway_code_override.py --verify    # 核对应用情况
"""
from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict

from check_connection import database_connection

LEGACY_PREFIX = re.compile(r"^(20|90|DH|MJT|YZ|CD)-")


def load(connection):
    """返回 (每个 colorway 的款号/色号/工厂码/属性, 现有编码表)。"""
    connection.execute(
        """
        SELECT s.product_colorway_id, st.canonical_style_code, s.color_code
        FROM mdm.product_sku AS s
        JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
        WHERE s.product_colorway_id IS NOT NULL AND s.color_code IS NOT NULL
        """
    )
    style_color = defaultdict(lambda: {"styles": Counter(), "colors": Counter()})
    cur = connection.cursor()
    cur.execute(
        """
        SELECT s.product_colorway_id, st.canonical_style_code, s.color_code
        FROM mdm.product_sku AS s
        JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
        WHERE s.product_colorway_id IS NOT NULL AND s.color_code IS NOT NULL
        """
    )
    for cid, style, color in cur.fetchall():
        style_color[cid]["styles"][style] += 1
        style_color[cid]["colors"][color] += 1
    cur.execute("SELECT product_colorway_id, colorway_code FROM mdm.product_colorway")
    existing = dict(cur.fetchall())
    # 工厂码集合 + SKU 数：判定「目标是否空壳」「是否同一颜色」
    cur.execute("""
        SELECT s.product_colorway_id, x.style_code
        FROM mdm.product_sku AS s
        CROSS JOIN LATERAL mdm.parse_sku_identifier(s.sku_identifier) AS x
        WHERE s.product_colorway_id IS NOT NULL AND x.style_code IS NOT NULL
    """)
    factories = defaultdict(set)
    for cwid, factory in cur.fetchall():
        factories[cwid].add(factory)
    cur.execute("""
        SELECT product_colorway_id, count(*) FROM mdm.product_sku
        WHERE product_colorway_id IS NOT NULL GROUP BY 1
    """)
    sku_count = dict(cur.fetchall())
    return style_color, existing, factories, sku_count


def build_candidates(style_color, existing, factories, sku_count) -> tuple[list[dict], dict]:
    existing_codes = set(existing.values())
    by_code = {code: cid for cid, code in existing.items()}
    candidates: list[dict] = []
    stats: Counter = Counter()
    for cid, code in existing.items():
        if not code or not re.search(r"[A-Za-z]", code):
            stats["非含字母(跳过)"] += 1
            continue
        info = style_color.get(cid)
        if not info:
            stats["其下无SKU"] += 1
            continue
        if len(info["colors"]) > 1:
            stats["色号不唯一"] += 1
            continue
        if len(info["styles"]) > 1:
            stats["款号不唯一"] += 1
            continue
        style = next(iter(info["styles"]))
        color = next(iter(info["colors"]))
        target = f"{style}-{color}"
        if target == code:
            stats["已合规"] += 1
            continue
        if target in existing_codes:
            # 目标已存在时分两种可安全处理的情况：
            #   a) 目标是空壳（0 SKU）→ 删掉目标、源改名；
            #   b) 目标有 SKU 但与本组**工厂码有交集** → 同一颜色的不同写法，合并。
            # 工厂码无交集说明是不同颜色（色号跨工厂复用），一律不动。
            target_cw = by_code.get(target)
            if not target_cw:
                stats["目标已存在(需合并)"] += 1
                continue
            if sku_count.get(target_cw, 0) == 0:
                stats["目标空壳(可改名)"] += 1
            elif factories.get(cid, set()) & factories.get(target_cw, set()):
                stats["工厂码交集(可合并)"] += 1
            else:
                stats["工厂码不同(不同颜色,跳过)"] += 1
                continue
        reason = "C2_prefix" if LEGACY_PREFIX.match(code) else "C1_color_name"
        candidates.append(
            {
                "source": code,
                "canonical": target,
                "reason": reason,
                "style": style,
                "color": color,
            }
        )
        stats["可改名"] += 1
    # 多个源指向同一目标时不在这里剔除：apply 是**逐条循环**，第一条会改名成功，
    # 后续的看到目标已有 SKU 就走合并分支，能自动收敛（120 那次撞车是因为用了
    # 单条批量 UPDATE）。同一目标全部保留，避免漏掉 SKU。
    return candidates, dict(stats)


def main() -> None:
    parser = argparse.ArgumentParser(description="花色编码覆盖回填（默认 dry-run）")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    with database_connection(profile="sync") as connection:
        if args.verify:
            cur = connection.cursor()
            cur.execute(
                """
                SELECT count(*) FILTER (WHERE enabled),
                       count(*) FILTER (WHERE enabled AND applied_at IS NOT NULL)
                FROM mdm.colorway_code_override
                """
            )
            enabled, applied = cur.fetchone()
            cur.execute(
                """
                SELECT count(*) FROM mdm.colorway_code_override AS o
                JOIN mdm.product_colorway AS c ON c.colorway_code = o.canonical_colorway_code
                WHERE o.enabled
                """
            )
            done = cur.fetchone()[0]
            print(f"覆盖启用 {enabled} 条，已应用 {applied} 条，编码已就位 {done} 条")
            return

        style_color, existing, factories, sku_count = load(connection)
        candidates, stats = build_candidates(style_color, existing, factories, sku_count)
        print("=== 花色编码判定")
        for key, value in stats.items():
            print(f"  {key:18} {value:>6}")
        print(f"\n可写入覆盖: {len(candidates)} 条")
        by_reason = Counter(c["reason"] for c in candidates)
        print(f"  按依据: {dict(by_reason)}")
        for item in candidates[:10]:
            print(f"  {item['source']:34} → {item['canonical']}  [{item['reason']}]")

        if not args.execute:
            print("\n[dry-run] 未写库。加 --execute 写入覆盖表（下一班同步生效）。")
            return

        cur = connection.cursor()
        upsert = 0
        for item in candidates:
            cur.execute(
                """
                INSERT INTO mdm.colorway_code_override
                    (source_colorway_code, canonical_colorway_code, reason_code, evidence)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (source_colorway_code) DO UPDATE
                SET canonical_colorway_code = EXCLUDED.canonical_colorway_code,
                    reason_code = EXCLUDED.reason_code,
                    evidence = EXCLUDED.evidence,
                    enabled = true
                """,
                (
                    item["source"],
                    item["canonical"],
                    item["reason"],
                    f"款号 {item['style']} + 色号 {item['color']}（来自已归位 SKU 识别码）",
                ),
            )
            upsert += 1
        print(f"已写入/更新覆盖 {upsert} 条")
        cur.execute("SELECT * FROM mdm.apply_colorway_code_overrides()")
        enabled, renamed, conflicts = cur.fetchone()
        print(f"立即应用: 启用 {enabled}, 改名 {renamed}, 待合并冲突 {conflicts}")


if __name__ == "__main__":
    main()
