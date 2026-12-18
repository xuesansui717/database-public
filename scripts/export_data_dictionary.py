#!/usr/bin/env python3
"""导出数据库数据字典（只读，2026-11-18）。

用于回答"这个库到底有什么、每个字段是什么意思"。体检发现结构本身很干净
（零重复索引、零闲置大索引、死元组 3% 以内），真正缺的是**可读的元数据**：
2,516 个字段里 2,399 个没有注释。

输出两份：
  * `reports/数据字典-<date>.md`     —— 人读：按 schema 分组的表/视图清单 + 字段表
  * `reports/数据字典-<date>.csv`    —— 机读：一行一个字段，便于批量补注释

不修改数据库；补注释请走迁移（`COMMENT ON`）。

用法：
  python scripts/export_data_dictionary.py                  # 全部 schema
  python scripts/export_data_dictionary.py --schemas ads,mdm
  python scripts/export_data_dictionary.py --with-samples   # 附带每列样例值（较慢）
"""
from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from datetime import date
from pathlib import Path

from check_connection import database_connection

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCHEMAS = (
    "meta",
    "mdm",
    "dwd",
    "dws",
    "ads",
    "ads_cn",
    "serving",
    "业务",
)

OBJECTS_SQL = """
SELECT
    n.nspname AS schema_name,
    c.relname AS object_name,
    CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'partitioned'
                   WHEN 'v' THEN 'view' WHEN 'm' THEN 'matview' END AS kind,
    obj_description(c.oid, 'pg_class') AS comment,
    CASE WHEN c.relkind IN ('r','p','m')
         THEN pg_total_relation_size(c.oid) ELSE 0 END AS size_bytes,
    COALESCE(s.n_live_tup, 0) AS live_rows
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
WHERE n.nspname = ANY(%s) AND c.relkind IN ('r','p','v','m')
ORDER BY n.nspname, c.relkind, c.relname
"""

COLUMNS_SQL = """
SELECT
    n.nspname AS schema_name,
    c.relname AS object_name,
    a.attnum AS ordinal,
    a.attname AS column_name,
    format_type(a.atttypid, a.atttypmod) AS data_type,
    a.attnotnull AS not_null,
    col_description(c.oid, a.attnum) AS comment
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%s)
  AND c.relkind IN ('r','p','v','m')
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY n.nspname, c.relname, a.attnum
"""

SAMPLE_SQL = 'SELECT "{col}"::text FROM "{schema}"."{table}" WHERE "{col}" IS NOT NULL LIMIT 3'
GRANULARITY_HINTS = {
    "dwd.fact_sales_order_item": "订单商品明细（一行一个订单行）",
    "dwd.fact_return_event": "退货事件（一行一个退货行）",
    "dwd.fact_ad_product_daily": "广告商品日报（日期×MSKU×广告商品）",
    "dwd.fact_ad_campaign_daily": "广告活动日报（日期×活动）",
    "dws.msku_sales_daily": "MSKU 销量日汇总（日期×店铺×MSKU×币种）",
    "dws.sku_inventory_daily": "SKU 库存日汇总",
    "ads.sales_daily": "销售日报（BI 在用）",
    "ads.product_listing_overview": "Listing 总览（Metabase 底座，款号取 canonical_style_code）",
    "业务.商品销售库存总览": "中文业务表（店铺×公司SKU×子ASIN）",
}


def human_size(num: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024:
            return f"{num:.0f}{unit}" if unit == "B" else f"{num:.1f}{unit}"
        num /= 1024
    return f"{num:.1f}PB"


def main() -> None:
    parser = argparse.ArgumentParser(description="导出数据字典（只读）")
    parser.add_argument("--schemas", help="逗号分隔，默认核心八个 schema")
    parser.add_argument("--with-samples", action="store_true", help="附带样例值（较慢）")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports")
    args = parser.parse_args()

    schemas = (
        [s.strip() for s in args.schemas.split(",")] if args.schemas else list(DEFAULT_SCHEMAS)
    )
    with database_connection(profile="sync") as connection:
        objects = connection.execute(OBJECTS_SQL, (schemas,)).fetchall()
        columns = connection.execute(COLUMNS_SQL, (schemas,)).fetchall()
        samples: dict[tuple[str, str, str], str] = {}
        if args.with_samples:
            for schema, table, _ordinal, column, _type, _nn, _c in columns:
                key = (schema, table, column)
                if key in samples:
                    continue
                try:
                    rows = connection.execute(
                        SAMPLE_SQL.format(schema=schema, table=table, col=column)
                    ).fetchall()
                    samples[key] = " / ".join(str(r[0])[:40] for r in rows)
                except Exception:
                    connection.rollback()
                    samples[key] = ""

    by_object: dict[tuple[str, str], list] = defaultdict(list)
    for row in columns:
        by_object[(row[0], row[1])].append(row)

    today = date.today().isoformat()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = args.output_dir / f"数据字典-{today}.csv"
    md_path = args.output_dir / f"数据字典-{today}.md"

    headers = ["schema", "object", "kind", "ordinal", "column", "data_type",
               "not_null", "comment"]
    if args.with_samples:
        headers.append("sample")
    with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for schema, table, kind, _c, _size, _rows in objects:
            for col in by_object.get((schema, table), []):
                line = [schema, table, kind, col[2], str(col[3]), col[4],
                        "Y" if col[5] else "", col[6] or ""]
                if args.with_samples:
                    line.append(samples.get((schema, table, col[3]), ""))
                writer.writerow(line)

    total_cols = sum(len(v) for v in by_object.values())
    missing = sum(1 for rows in by_object.values() for r in rows if not r[6])
    lines = [
        f"# 数据字典（{today}）",
        "",
        f"- 库：`company_data`；范围：{', '.join(f'`{s}`' for s in schemas)}",
        f"- 对象 {len(objects)} 个，字段 {total_cols} 个，其中**无注释 {missing} 个**"
        f"（{missing / total_cols * 100:.1f}%）" if total_cols else "",
        f"- 机读清单：`{csv_path.name}`（一行一个字段，可直接用于批量补 COMMENT）",
        "",
        "> 补注释用迁移（`COMMENT ON TABLE/COLUMN ... IS '...'`），不要直接改库。",
        "",
    ]
    current_schema = None
    for schema, table, kind, comment, size, rows in objects:
        if schema != current_schema:
            lines += ["", f"## `{schema}`", ""]
            current_schema = schema
        hint = GRANULARITY_HINTS.get(f"{schema}.{table}")
        stat = f" · {human_size(size)} · {rows:,} 行" if kind != "view" else ""
        lines.append(f"### `{schema}.{table}`（{kind}{stat}）")
        if comment:
            lines.append(f"说明：{comment}")
        elif hint:
            lines.append(f"说明：{hint} **（未写注释）**")
        else:
            lines.append("说明：**未写注释**")
        cols = by_object.get((schema, table), [])
        no_comment = [c for c in cols if not c[6]]
        if no_comment:
            lines.append(f"字段：{len(cols)} 个，其中 {len(no_comment)} 个无注释")
            lines.append("")
            lines.append("| # | 字段 | 类型 | 非空 | 注释 |")
            lines.append("|---|---|---|---|---|")
            for col in cols:
                lines.append(
                    f"| {col[2]} | `{col[3]}` | {col[4]} | {'Y' if col[5] else ''} | {col[6] or '—'} |"
                )
        lines.append("")
    md_path.write_text("\n".join(lines), encoding="utf-8")

    print(f"对象 {len(objects)} 个 / 字段 {total_cols} 个 / 无注释 {missing} 个")
    print(f"已写出: {md_path}")
    print(f"已写出: {csv_path}")


if __name__ == "__main__":
    main()
