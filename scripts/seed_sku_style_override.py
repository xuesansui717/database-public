#!/usr/bin/env python3
"""回填 mdm.sku_style_override：把"假款号"上的 SKU 归回正确款号。

背景见 sql/114_sku_style_override.sql。默认 dry-run，只打印将要写入的覆盖项；
加 --execute 才写库。写入本身不改 product_sku，真正的 re-point 由
`mdm.apply_sku_style_overrides()` 在商品同步的事务内完成（也可用 --apply 立即执行一次）。

只收三类"当前款号可证明是假款号"的情况：
  S1 平台前缀：90 / 20 / DH / MJT / YZ / CD
  S2 纯数字款号：3634 / 3367 / 3023 ...
  S3 工厂款-色号：GZ52-46
  S4 前缀拼接：20-YT001
歧义情况（差一个字符、GZ→EQ 重复建档等）一律不收，留给人工。

用法：
  python scripts/seed_sku_style_override.py                  # dry-run，看清单
  python scripts/seed_sku_style_override.py --execute        # 写入覆盖表
  python scripts/seed_sku_style_override.py --execute --apply  # 写入并立即应用
  python scripts/seed_sku_style_override.py --verify         # 只读核对应用后的效果
"""
from __future__ import annotations

import argparse

from check_connection import database_connection

PLATFORM_PREFIXES = ("90", "20", "DH", "MJT", "YZ", "CD")

# 只读全量 SKU（约 4.6 万行），分类在 Python 侧完成——
# S5"空壳款"需要先算出每个款号有多少"以自己命名"的 SKU，用 SQL 表达反而难读。
SKUS_SQL = """
SELECT ps.business_sku, st.style_code
FROM mdm.product_sku AS ps
LEFT JOIN mdm.product_style AS st ON st.product_style_id = ps.product_style_id
WHERE NULLIF(trim(ps.business_sku), '') IS NOT NULL
"""

STYLES_SQL = "SELECT style_code FROM mdm.product_style"


def split_style(business_sku: str) -> str:
    """按业务口径取款号：SKU 名首段，剥掉平台前缀后取第二段。"""
    parts = business_sku.split("-")
    if not parts or not parts[0]:
        return ""
    if parts[0] in PLATFORM_PREFIXES and len(parts) > 1:
        return parts[1]
    return parts[0]


def build_candidates(connection):
    """返回 [(business_sku, target_style_code, source_style_code, reason_code)]。

    S1~S4：现款号形态本身即可证明是假款号。
    S5：现款号名下没有任何以自己命名的 SKU（空壳），且目标款号有自己的 SKU。
    其余一律不收，留在 reports/款号归并对清单 里等人工判断。
    """
    known = {row[0] for row in connection.execute(STYLES_SQL).fetchall()}
    skus = connection.execute(SKUS_SQL).fetchall()

    # 每个款号有多少 SKU、其中多少是"以自己命名"的
    total_by_style: dict[str, int] = {}
    own_named_by_style: dict[str, int] = {}
    parsed: list[tuple[str, str, str]] = []
    for business_sku, style_code in skus:
        target = split_style(business_sku)
        parsed.append((business_sku, style_code or "", target))
        if style_code:
            total_by_style[style_code] = total_by_style.get(style_code, 0) + 1
            if target == style_code:
                own_named_by_style[style_code] = own_named_by_style.get(style_code, 0) + 1

    def shape_reason(style_code: str) -> str | None:
        if style_code in PLATFORM_PREFIXES:
            return "S1_platform_prefix"
        if style_code.isdigit():
            return "S2_numeric_style"
        import re
        if re.fullmatch(r"[A-Z]{2}[0-9]+-[0-9]+", style_code):
            return "S3_factory_style_color"
        if style_code.startswith(tuple(p + "-" for p in PLATFORM_PREFIXES)):
            return "S4_pseudo_prefixed"
        return None

    candidates: dict[str, tuple[str, str, str, str]] = {}
    for business_sku, style_code, target in parsed:
        if not target or target == style_code:
            continue
        # 目标必须是已存在的真实款号，且不能又落回假款号形态
        if target not in known or target in PLATFORM_PREFIXES or target.isdigit():
            continue
        if shape_reason(target) is not None:
            continue
        reason = shape_reason(style_code)
        if reason is None:
            cur_own = own_named_by_style.get(style_code, 0)
            tgt_own = own_named_by_style.get(target, 0)
            if cur_own == 0 and tgt_own > 0:
                reason = "S5_shell_style"
            else:
                continue
        candidates[business_sku] = (business_sku, target, style_code, reason)

    return sorted(
        candidates.values(), key=lambda r: (r[3], r[2], r[0])
    )


EXISTING_SQL = """
SELECT business_sku, canonical_style_code, source_style_code, reason_code, enabled
FROM mdm.sku_style_override
"""

UPSERT_SQL = """
INSERT INTO mdm.sku_style_override (
    business_sku, canonical_style_code, source_style_code, reason_code, evidence
)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (business_sku) DO UPDATE
SET canonical_style_code = EXCLUDED.canonical_style_code,
    source_style_code = EXCLUDED.source_style_code,
    reason_code = EXCLUDED.reason_code,
    evidence = EXCLUDED.evidence,
    enabled = true,
    applied_at = NULL,
    updated_at = now()
WHERE mdm.sku_style_override.canonical_style_code
          IS DISTINCT FROM EXCLUDED.canonical_style_code
   OR mdm.sku_style_override.enabled = false
"""

VERIFY_SQL = """
SELECT
    o.reason_code,
    count(*) AS override_rows,
    count(*) FILTER (WHERE ps.business_sku IS NULL) AS sku_missing,
    count(*) FILTER (
        WHERE ps.business_sku IS NOT NULL
          AND st.style_code = o.canonical_style_code
    ) AS already_applied,
    count(*) FILTER (
        WHERE ps.business_sku IS NOT NULL
          AND st.style_code IS DISTINCT FROM o.canonical_style_code
    ) AS pending
FROM mdm.sku_style_override AS o
LEFT JOIN mdm.product_sku AS ps ON ps.business_sku = o.business_sku
LEFT JOIN mdm.product_style AS st ON st.product_style_id = ps.product_style_id
WHERE o.enabled
GROUP BY o.reason_code
ORDER BY o.reason_code
"""


def print_summary(rows):
    by_reason: dict[str, int] = {}
    for _, _, _, reason in rows:
        by_reason[reason] = by_reason.get(reason, 0) + 1
    print(f"候选覆盖项：{len(rows)} 条")
    for reason in sorted(by_reason):
        print(f"  {reason:<24}{by_reason[reason]:>6}")
    print("\n按源款号汇总：")
    by_source: dict[tuple[str, str], int] = {}
    for _, target, source, reason in rows:
        key = (source, target)
        by_source[key] = by_source.get(key, 0) + 1
    # 同一源款号拆到多个目标款号时单独标注
    sources: dict[str, set[str]] = {}
    for _, target, source, _ in rows:
        sources.setdefault(source, set()).add(target)
    for (source, target), count in sorted(
        by_source.items(), key=lambda item: (-item[1], item[0])
    )[:25]:
        split = len(sources[source])
        note = f"（{source} 共拆到 {split} 个款号）" if split > 1 else ""
        print(f"  {source:<12} → {target:<12}{count:>5}{note}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--execute", action="store_true", help="写入覆盖表（默认 dry-run）")
    parser.add_argument("--apply", action="store_true", help="写入后立即执行 apply 函数")
    parser.add_argument("--verify", action="store_true", help="只读核对当前应用情况")
    parser.add_argument("--profile", default="sync", help="数据库连接 profile，默认 sync")
    parser.add_argument("--limit-preview", type=int, default=10, help="dry-run 明细行数")
    args = parser.parse_args()

    with database_connection(profile=args.profile) as connection:
        if not connection.execute(
            "SELECT to_regclass('mdm.sku_style_override') IS NOT NULL"
        ).fetchone()[0]:
            raise SystemExit(
                "mdm.sku_style_override 不存在：请先执行迁移 114\n"
                "  python scripts/data_platform.py migrate 114"
            )

        if args.verify:
            rows = connection.execute(VERIFY_SQL).fetchall()
            if not rows:
                print("覆盖表为空。")
                return
            print(f"{'reason':<24}{'rows':>7}{'missing':>9}{'applied':>9}{'pending':>9}")
            for reason, total, missing, applied, pending in rows:
                print(f"{reason:<24}{total:>7}{missing:>9}{applied:>9}{pending:>9}")
            return

        candidates = build_candidates(connection)
        existing = {
            row[0]: row
            for row in connection.execute(EXISTING_SQL).fetchall()
        }
        new_rows = [
            row for row in candidates
            if row[0] not in existing
            or existing[row[0]][1] != row[1]
            or existing[row[0]][4] is False
        ]
        unchanged = len(candidates) - len(new_rows)

        print_summary(candidates)
        print(f"\n需要写入/更新：{len(new_rows)} 条；已一致可跳过：{unchanged} 条")

        if not args.execute:
            print("\n[dry-run] 未写库。明细预览：")
            for business_sku, target, source, reason in new_rows[:args.limit_preview]:
                print(f"  {business_sku:<34} {source:<10} → {target:<12} {reason}")
            if len(new_rows) > args.limit_preview:
                print(f"  ...（其余 {len(new_rows) - args.limit_preview} 条略）")
            print("\n确认后加 --execute 写入；加 --apply 立即生效。")
            return

        if new_rows:
            with connection.transaction(), connection.cursor() as cursor:
                cursor.executemany(
                    UPSERT_SQL,
                    [
                        (business_sku, target, source, reason,
                         f"114 迁移：{reason}，审计 2026-11-17")
                        for business_sku, target, source, reason in new_rows
                    ],
                )
        print(f"✅ 已写入 {len(new_rows)} 条覆盖项")

        if args.apply:
            enabled, moved, missing = connection.execute(
                "SELECT * FROM mdm.apply_sku_style_overrides()"
            ).fetchone()
            print(f"✅ 应用完成：启用 {enabled} 条，本次移动 {moved} 条，SKU 缺失 {missing} 条")


if __name__ == "__main__":
    main()
