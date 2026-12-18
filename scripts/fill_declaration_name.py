#!/usr/bin/env python3
"""按「二级分类 → 中文报关名」的既有规则，回填 Excel 中空白的中文报关名。

规则来源：文件内已填行本身就是一对一映射（24 个分类中 22 个唯一），
本脚本从数据里**反推**映射，不手工硬编码，避免与业务既有口径漂移。

安全约束：
* 只填空值，任何已有中文报关名都不覆盖；
* 分类为空、或该分类在已填行中不唯一（如「外采」4 种、「增利」2 种）→ 跳过并报告；
* 改动前先备份原文件；保存后回读校验行数、列数、映射结果。
"""
from __future__ import annotations

import argparse
import collections
import shutil
import sys
from pathlib import Path

import openpyxl


SRC = Path("/home/user/Desktop/跃志有纬/物流/产品管理数据-报关基础资料.xlsx")
COL_SKU = "*SKU"
COL_STATUS = "状态"
COL_CAT = "二级分类"
COL_NAME = "中文报关名"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", type=Path, default=SRC)
    ap.add_argument("--execute", action="store_true", help="真正写入（默认只预演）")
    ap.add_argument(
        "--drop-status",
        default="",
        help="先删除指定状态的行，多个用逗号分隔（如 开发中）；空=不删",
    )
    args = ap.parse_args()
    path: Path = args.file
    if not path.exists():
        raise SystemExit(f"文件不存在: {path}")

    wb = openpyxl.load_workbook(path)
    ws = wb["产品"]
    header = [c.value for c in ws[1]]
    H = {h: i for i, h in enumerate(header) if h}
    for need in (COL_SKU, COL_CAT, COL_NAME, COL_STATUS):
        if need not in H:
            raise SystemExit(f"缺少列: {need}")

    cat_i, name_i, sku_i, st_i = H[COL_CAT], H[COL_NAME], H[COL_SKU], H[COL_STATUS]
    first_data, last_row = 2, ws.max_row

    def blank(v):
        return v is None or (isinstance(v, str) and v.strip() == "")

    # ── 0. 先删除指定状态的行（如「开发中」），自下而上整行删除 ──
    drop_statuses = [s.strip() for s in args.drop_status.split(",") if s.strip()]
    dropped = 0
    drop_rows: set[int] = set()
    if drop_statuses:
        for r in range(first_data, last_row + 1):
            if str(ws.cell(r, st_i + 1).value or "").strip() in drop_statuses:
                drop_rows.add(r)
        print(f"待删除 状态∈{drop_statuses}: {len(drop_rows)} 行")
        if args.execute:
            for r in sorted(drop_rows, reverse=True):
                ws.delete_rows(r)
            dropped = len(drop_rows)
            print(f"已删除 {dropped} 行，剩余 {ws.max_row - 1} 数据行")
            drop_rows = set()
            last_row = ws.max_row
        else:
            print("（预演：以下统计已按删除后的口径）")

    # ── 1. 从已填行反推映射 ──────────────────────────────
    # 优先只用「在售」行：业务实际使用的口径是一对一；少量「开发中」行
    # 存在例外（如泳衣分类里冒出 1 行「儿童冲浪服」），不应污染规则。
    # 若某分类在售样本为 0，才回退到全部状态。
    by_cat_active: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    by_cat_all: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for r in range(first_data, last_row + 1):
        if r in drop_rows:
            continue
        cat = ws.cell(r, cat_i + 1).value
        name = ws.cell(r, name_i + 1).value
        status = ws.cell(r, st_i + 1).value
        if blank(cat) or blank(name):
            continue
        cat_s, name_s = str(cat).strip(), str(name).strip()
        by_cat_all[cat_s][name_s] += 1
        if str(status).strip() == "在售":
            by_cat_active[cat_s][name_s] += 1

    rule: dict[str, str] = {}
    rule_source: dict[str, str] = {}
    ambiguous: dict[str, list[str]] = {}
    for cat in by_cat_all:
        counter = by_cat_active.get(cat) or by_cat_all[cat]
        source = "在售口径" if by_cat_active.get(cat) else "全状态口径"
        if len(counter) == 1:
            rule[cat] = next(iter(counter))
            rule_source[cat] = source
        else:
            ambiguous[cat] = [f"{k}({v})" for k, v in counter.most_common()]

    print(f"反推出唯一映射 {len(rule)} 条：")
    for cat in sorted(rule):
        print(f"  {cat:14s} → {rule[cat]:10s} [{rule_source[cat]}]")
    if ambiguous:
        print(f"\n非唯一映射（跳过，不猜）{len(ambiguous)} 条：")
        for cat, vals in sorted(ambiguous.items()):
            print(f"  {cat:14s} → {vals}")

    # 开发中行的例外值，单独报告，便于业务复核但不计入规则
    outliers = []
    for cat, counter in by_cat_all.items():
        active = by_cat_active.get(cat) or collections.Counter()
        if len(active) != 1:
            continue
        keep = next(iter(active))
        for name, n in counter.items():
            if name != keep:
                outliers.append((cat, name, n, keep))
    if outliers:
        print("\n已填行中的例外取值（不参与规则，建议业务复核）：")
        for cat, name, n, keep in sorted(outliers):
            print(f"  {cat:10s} 主口径={keep:10s} 例外={name}({n} 行)")

    # ── 2. 找出可填 / 不可填 ─────────────────────────────
    fillable: list[tuple[int, str, str]] = []
    skipped_no_cat: list[tuple[int, str]] = []
    skipped_ambig: list[tuple[int, str, str]] = []
    for r in range(first_data, last_row + 1):
        if r in drop_rows:
            continue
        if not blank(ws.cell(r, name_i + 1).value):
            continue
        sku = ws.cell(r, sku_i + 1).value
        cat = ws.cell(r, cat_i + 1).value
        if blank(cat):
            skipped_no_cat.append((r, str(sku)))
            continue
        cat_s = str(cat).strip()
        if cat_s in rule:
            fillable.append((r, str(sku), rule[cat_s]))
        elif cat_s in ambiguous:
            skipped_ambig.append((r, str(sku), cat_s))
        else:
            skipped_no_cat.append((r, str(sku)))

    print(f"\n待填（中文报关名为空且分类有唯一规则）: {len(fillable)} 行")
    print(f"跳过-分类为空: {len(skipped_no_cat)} 行")
    print(f"跳过-分类映射不唯一: {len(skipped_ambig)} 行")

    dist = collections.Counter(v for _, _, v in fillable)
    print("\n将写入的值分布：")
    for v, c in dist.most_common():
        print(f"  {v}: {c}")

    # 待填行里有分类映射不唯一的，逐类列出，便于业务决定
    if skipped_ambig:
        print("\n跳过清单（分类映射不唯一）：")
        for cat, n in collections.Counter(c for _, _, c in skipped_ambig).most_common():
            print(f"  {cat}: {n} 行")

    if not args.execute:
        print("\n[预演] 未写入。加 --execute 执行。")
        return 0

    if not fillable:
        print("无待填行，结束。")
        return 0

    # ── 3. 备份 → 写入 → 校验 ────────────────────────────
    backup = path.with_name(path.stem + ".bak-回填前" + path.suffix)
    shutil.copy2(path, backup)
    print(f"\n已备份 → {backup}")

    before_rows = ws.max_row
    before_cols = ws.max_column
    for r, _sku, value in fillable:
        ws.cell(r, name_i + 1).value = value
    wb.save(path)
    # ── 4. 回读校验 ─────────────────────────────────────
    wb2 = openpyxl.load_workbook(path, read_only=True)
    ws2 = wb2["产品"]
    rows2 = list(ws2.iter_rows(values_only=True))
    hdr2 = rows2[0]
    H2 = {h: i for i, h in enumerate(hdr2) if h}
    body = rows2[1:]
    remaining = sum(1 for r in body if r[H2[COL_NAME]] in (None, ""))
    # 抽样验证：写入的 SKU 确实拿到了正确值
    idx_by_sku = {str(r[H2[COL_SKU]]): r for r in body}
    bad = 0
    for _r, sku, value in fillable[:2000]:
        row = idx_by_sku.get(sku)
        if row is None or str(row[H2[COL_NAME]] or "").strip() != value:
            bad += 1
    print(f"回读：行数 {before_rows}→{len(rows2)}，列数 {before_cols}→{len(hdr2)}")
    print(f"回读：中文报关名仍为空 {remaining} 行（预期 {len(skipped_no_cat) + len(skipped_ambig)}）")
    print(f"回读：抽样 2000 行值校验，不匹配 {bad} 行")
    if dropped:
        left = sum(1 for r in body if str(r[H2[COL_STATUS]] or "").strip() in drop_statuses)
        print(f"回读：状态∈{drop_statuses} 的残留行 {left} 行（预期 0）")
    else:
        left = 0
    ok = (len(rows2) == before_rows - dropped and len(hdr2) == before_cols
          and remaining == len(skipped_no_cat) + len(skipped_ambig) and bad == 0 and left == 0)
    print("校验结果:", "通过 ✅" if ok else "失败 ❌")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
