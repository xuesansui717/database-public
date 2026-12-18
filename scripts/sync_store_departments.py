#!/usr/bin/env python3
"""把飞书「店铺部门归属」多维表同步成数据库主数据，并生成款号部门维度。

业务口径（2026-11-26 确认）：
    FBA货件自带 store_id → 店铺 → 公司运营部门
**禁止**从 MSKU 反推店铺：全库 28,649 个 MSKU 跨店铺重名
（如 `XMS-071-Black-140-FBA` 出现在 14 个店铺），按 MSKU 猜店铺会串部门。

落库：
  mdm.store_department  ← 「店铺部门」子表（店铺 / 部门 / 状态 / 备注）
  mdm.style_department  ← 「款部门归属」子表 + 按 FBA/在售 Listing 重算兜底

款号不保证唯一部门：全历史 622 个出现在 FBA 里的款号中 19 个跨部门
（全部一部/五部），因此款维度必须同时保留主部门与兼营部门。

用法：
  python scripts/data_platform.py sync-store-departments --dry-run
  python scripts/data_platform.py sync-store-departments
  python scripts/data_platform.py sync-store-departments --skip-styles   # 只同步店铺
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_connection import database_connection  # noqa: E402
from sync_feishu_parent_asin_operations_daily import run_lark  # noqa: E402

BASE_TOKEN_ENV = "STORE_DEPARTMENT_BASE_TOKEN"
DEFAULT_BASE_TOKEN = "YOUR74751cc2d1da6546ed533f9"
STORE_TABLE_ID = "tblfbbdaebbaf90c"
STYLE_TABLE_ID = "tblf0f0c972401d0"
PAGE_SIZE = 200
VALID_STATUSES = ("已确认", "待确认", "已忽略")


# ------------------------------------------------------------- 拉取多维表


def _pick(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "、".join(str(v) for v in value if str(v).strip())
    return str(value).strip()


def _fetch_records(base_token: str, table_id: str, field_ids: Sequence[str]) -> list[list[str]]:
    rows: list[list[str]] = []
    offset = 0
    while True:
        args = [
            "base", "+record-list", "--as", "bot",
            "--base-token", base_token, "--table-id", table_id,
            "--limit", str(PAGE_SIZE), "--offset", str(offset),
            "--format", "json",
        ]
        for field_id in field_ids:
            args += ["--field-id", field_id]
        result = run_lark(args)
        data = result.get("data", {})
        batch = data.get("data", [])
        for row in batch:
            rows.append([_pick(value) for value in row])
        offset += len(batch)
        if not data.get("has_more") or not batch:
            break
        time.sleep(0.3)
    return rows


def fetch_store_rows(base_token: str) -> list[dict[str, str]]:
    rows = _fetch_records(base_token, STORE_TABLE_ID, ("店铺", "部门", "状态", "备注"))
    records: list[dict[str, str]] = []
    for store, department, status, note in rows:
        store = store.strip()
        if not store:
            continue
        status = status.strip() or "待确认"
        if status not in VALID_STATUSES:
            raise RuntimeError(f"店铺部门归属出现非法状态: store={store!r} status={status!r}")
        records.append({
            "store_name": store,
            "department": department.strip(),
            "status": status,
            "note": note.strip(),
        })
    return records


def fetch_style_rows(base_token: str) -> list[dict[str, Any]]:
    rows = _fetch_records(
        base_token, STYLE_TABLE_ID,
        ("款号", "主部门", "兼营部门", "部门数", "近90天销量", "主导占比", "归属方式"),
    )
    records: list[dict[str, Any]] = []
    for style, main, secondary, count, sales, share, method in rows:
        style = style.strip()
        if not style:
            continue
        records.append({
            "style_code": style,
            "main_department": main.strip(),
            "secondary_departments": secondary.strip(),
            "department_count": _int_or_none(count),
            "sales_90d": _decimal_or_none(sales),
            "dominant_share": _decimal_or_none(share),
            "assignment_method": method.strip(),
        })
    return records


def _int_or_none(value: str) -> int | None:
    try:
        return int(Decimal(str(value).replace(",", "").strip()))
    except Exception:  # noqa: BLE001 - 多维表空值/异常值一律按 None
        return None


def _decimal_or_none(value: str) -> Decimal | None:
    text = str(value).replace(",", "").strip().rstrip("%")
    if not text:
        return None
    try:
        return Decimal(text)
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------- 款号兜底计算
# 「款部门归属」是 2026-11-23 的快照，之后的新款不在表里（实测 30 天窗口
# 331 个款号里 15 个缺失、1,326 行）。这里按同一规则从事实重算补齐：
#   款 → 在售 Listing / FBA货件 → 店铺 → 部门
# 主部门取近 90 天销量占比最大者；无销量时取在售 Listing 数最多者。

STYLE_FALLBACK_QUERY = r"""
WITH listing AS (
    SELECT
        st.canonical_style_code AS style_code,
        sd.department,
        count(*) AS listing_rows
    FROM mdm.channel_listing AS cl
    JOIN mdm.product_sku AS ps ON ps.product_sku_id = cl.product_sku_id
    JOIN mdm.product_style AS st ON st.product_style_id = ps.product_style_id
    JOIN mdm.store AS s ON s.store_id = cl.store_id
    JOIN mdm.store_department AS sd ON sd.store_name = s.store_name
    WHERE sd.status = '已确认'
      AND COALESCE(cl.status, '') NOT IN ('Deleted', 'deleted', 'DELETED')
    GROUP BY 1, 2
),
sales AS (
    SELECT
        st.canonical_style_code AS style_code,
        sd.department,
        sum(d.units_sold)::numeric AS quantity
    FROM dws.msku_sales_daily AS d
    JOIN mdm.product_sku AS ps ON ps.product_sku_id = d.product_sku_id
    JOIN mdm.product_style AS st ON st.product_style_id = ps.product_style_id
    JOIN mdm.store AS s ON s.store_id = d.store_id
    JOIN mdm.store_department AS sd ON sd.store_name = s.store_name
    WHERE sd.status = '已确认'
      AND d.sales_date >= (CURRENT_DATE - INTERVAL '90 days')
    GROUP BY 1, 2
),
all_stats AS (
    SELECT
        COALESCE(l.style_code, s.style_code) AS style_code,
        COALESCE(l.department, s.department) AS department,
        COALESCE(l.listing_rows, 0) AS listing_rows,
        COALESCE(s.quantity, 0) AS quantity
    FROM listing AS l
    FULL OUTER JOIN sales AS s
      ON s.style_code = l.style_code AND s.department = l.department
),
ranked AS (
    SELECT
        style_code,
        department,
        listing_rows,
        quantity,
        sum(quantity) OVER (PARTITION BY style_code) AS style_quantity,
        sum(listing_rows) OVER (PARTITION BY style_code) AS style_listings,
        count(*) OVER (PARTITION BY style_code) AS department_count
    FROM all_stats
)
SELECT
    style_code,
    department,
    listing_rows,
    quantity,
    style_quantity,
    style_listings,
    department_count
FROM ranked
ORDER BY style_code, quantity DESC, listing_rows DESC, department
"""


def compute_style_departments(connection) -> list[dict[str, Any]]:
    rows = connection.execute(STYLE_FALLBACK_QUERY).fetchall()
    grouped: dict[str, list[tuple[str, int, Decimal]]] = defaultdict(list)
    for style_code, department, listing_rows, quantity, _sq, _sl, _dc in rows:
        grouped[style_code].append((department, int(listing_rows or 0), Decimal(quantity or 0)))

    result: list[dict[str, Any]] = []
    for style_code, items in grouped.items():
        departments = sorted({item[0] for item in items})
        total_quantity = sum(item[2] for item in items)
        total_listings = sum(item[1] for item in items)
        if total_quantity > 0:
            ranked = sorted(
                items, key=lambda x: (-x[2], -x[1], x[0]),
            )
        else:
            ranked = sorted(items, key=lambda x: (-x[1], x[0]))
        main_department, main_listings, main_quantity = ranked[0]
        share = (main_quantity / total_quantity) if total_quantity > 0 else None
        others = [item[0] for item in items if item[0] != main_department]
        if len(departments) == 1:
            method = "自动-单部门"
        elif share is not None and share >= Decimal("0.9"):
            method = "自动-销量主导"
        else:
            method = "需人工复核"
        result.append({
            "style_code": style_code,
            "main_department": main_department,
            "secondary_departments": "、".join(sorted(others)),
            "department_count": len(departments),
            "sales_90d": total_quantity,
            "dominant_share": share,
            "assignment_method": method,
            "_listings": total_listings,
        })
    return result


# ------------------------------------------------------------- 落库


def sync_store_departments(
    *, dry_run: bool = False, skip_styles: bool = False
) -> dict[str, Any]:
    base_token = os.getenv(BASE_TOKEN_ENV, "").strip() or DEFAULT_BASE_TOKEN
    print(f"从「店铺部门归属」多维表 {base_token} 拉数据…", flush=True)

    stores = fetch_store_rows(base_token)
    print(f"店铺 {len(stores)} 条（已确认 "
          f"{sum(1 for r in stores if r['status'] == '已确认')}）", flush=True)
    styles: list[dict[str, Any]] = []
    if not skip_styles:
        styles = fetch_style_rows(base_token)
        print(f"款号 {len(styles)} 条", flush=True)

    with database_connection(profile="sync") as connection:
        exists = connection.execute(
            "SELECT to_regclass('mdm.store_department') IS NOT NULL"
        ).fetchone()[0]
        if not exists:
            raise RuntimeError(
                "mdm.store_department 不存在，请先执行迁移 "
                "sql/143_store_department_master.sql"
            )
        # 只保留"已确认"的店铺才有部门；待确认/已忽略部门一律置空
        payload = [
            (
                r["store_name"],
                r["department"] if r["status"] == "已确认" else None,
                r["status"],
                r["note"],
                r["status"] == "已确认",
            )
            for r in stores
        ]
        computed = compute_style_departments(connection) if not skip_styles else []
        print(f"按事实重算款号部门 {len(computed)} 条", flush=True)

        if dry_run:
            multi = [r for r in computed if (r["department_count"] or 1) > 1]
            return {
                "stores": len(payload),
                "confirmed": sum(1 for r in payload if r[4]),
                "unassigned": sum(1 for r in payload if not r[4]),
                "base_styles": len(styles),
                "computed_styles": len(computed),
                "multi_department_styles": len(multi),
                "multi_samples": [
                    (r["style_code"], r["main_department"], r["secondary_departments"])
                    for r in multi[:10]
                ],
                "dry_run": True,
            }

        batch_ts = connection.execute("SELECT now()").fetchone()[0]
        with connection.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO mdm.store_department
                     (store_name, department, status, note, is_active, source, synced_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, 'feishu_base', %s, %s)
                   ON CONFLICT (store_name) DO UPDATE
                   SET department = EXCLUDED.department,
                       status = EXCLUDED.status,
                       note = EXCLUDED.note,
                       is_active = EXCLUDED.is_active,
                       source = EXCLUDED.source,
                       synced_at = EXCLUDED.synced_at,
                       updated_at = EXCLUDED.updated_at""",
                [(*row, batch_ts, batch_ts) for row in payload],
            )

            if computed:
                style_rows = [
                    (
                        r["style_code"],
                        r["main_department"],
                        r["secondary_departments"],
                        r["department_count"],
                        r["sales_90d"],
                        r["dominant_share"],
                        r["assignment_method"],
                        batch_ts,
                    )
                    for r in computed
                ]
                cursor.executemany(
                    """INSERT INTO mdm.style_department
                         (style_code, main_department, secondary_departments,
                          department_count, sales_90d, dominant_share,
                          assignment_method, updated_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (style_code) DO UPDATE
                       SET main_department = EXCLUDED.main_department,
                           secondary_departments = EXCLUDED.secondary_departments,
                           department_count = EXCLUDED.department_count,
                           sales_90d = EXCLUDED.sales_90d,
                           dominant_share = EXCLUDED.dominant_share,
                           assignment_method = EXCLUDED.assignment_method,
                           updated_at = EXCLUDED.updated_at""",
                    style_rows,
                )
        connection.commit()

        conflicts = connection.execute(
            "SELECT count(*) FROM mdm.v_store_department_conflict"
        ).fetchone()[0]
        confirmed = connection.execute(
            "SELECT count(*) FROM mdm.store_department WHERE status = '已确认'"
        ).fetchone()[0]
        multi = connection.execute(
            "SELECT count(*) FROM mdm.style_department WHERE department_count > 1"
        ).fetchone()[0]
        return {
            "stores": len(payload),
            "confirmed": confirmed,
            "conflicts": conflicts,
            "base_styles": len(styles),
            "computed_styles": len(computed),
            "multi_department_styles": multi,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="同步店铺部门归属到数据库主数据")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-styles", action="store_true", help="只同步店铺归属")
    args = parser.parse_args()
    result = sync_store_departments(dry_run=args.dry_run, skip_styles=args.skip_styles)
    if args.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        for key, value in result.items():
            print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
