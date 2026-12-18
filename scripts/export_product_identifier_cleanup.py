#!/usr/bin/env python3
"""导出「产品管理识别码待清理清单」（只读）。

业务背景（2026-11-13 业务方确认）
--------------------------------
产品管理里**识别码（sku_identifier）才是标准编码**：

    识别码 HZ0171S27-05-16Y
           ├─ HZ0171S27   款号（= 领星 型号 model）
           ├─ 05          颜色（必须是 01 这种两位数字）
           └─ 16Y         尺码

`sku` 是 Listing 配对键（`Listing.local_sku = 产品管理.sku`），历史上带各种前缀
（`20-YSS506-06-S`、`DH-YSS516-20-16W`、`90-HS0013S27-01-10Y`），**不能用来解析
款号/颜色/尺码**。旧代码按 `sku` 解析并套 "2字母+3位数字" 正则，导致
`HZ0171S27-05-16Y` 这类 4 位流水号被误判、MDM 颜色/尺码解析率只有约 9%。

本脚本只做只读盘点，产出可以分派的异常清单（默认写本地 JSON/CSV，
`--feishu` 相关逻辑不在本脚本内，写入飞书由 `lark-cli sheets` 完成）。

口径
----
* 数据范围：最近一次产品管理**全量** `meta.sync_run` 的观察时间之后仍被
  接口观察到的产品（`stg.lingxing_product.last_seen_at >= 全量开始时间`）。
  累计表里更早的历史行可能已不在当前产品管理范围内，不计入。
* 代码只按**识别码**分段解析，不依赖 model/spu 是否存在：
  - 识别码为空
  - 识别码不足三段（款号-颜色-尺码）
  - 颜色不是两位数字
  - 尺码为空
* 只有存在型号/SPU 主数据时才做关系校验（否则会误报）：
  - 识别码款号 ≠ 型号
  - 识别码"款号-颜色" ≠ SPU
  - 识别码重复（同一识别码对应多个 SKU）
* `未绑定SPU`：产品 `ps_id` 为空，属于"产品未关联多属性产品"，不是录入错误，
  单独标注，不参与关系校验。

用法：
    python scripts/export_product_identifier_cleanup.py
    python scripts/export_product_identifier_cleanup.py --format csv --output /tmp/x.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from decimal import Decimal
from typing import Any

from check_connection import database_connection

CODES = "0123456789"
SQL_BASE = """
WITH full_run AS (
    SELECT started_at AS cutoff
    FROM meta.sync_run
    WHERE job_code = 'lingxing_product'
      AND status = 'success'
      AND details ->> 'sync_mode' = 'full'
    ORDER BY started_at DESC
    LIMIT 1
), base AS (
    SELECT p.product_id, p.sku, p.sku_identifier, p.spu, p.ps_id, p.product_name,
           p.status_text, p.image_url, p.source_created_at,
           s.model, s.spu AS canonical_spu,
           string_to_array(btrim(p.sku_identifier), '-') AS parts
    FROM stg.lingxing_product AS p
    LEFT JOIN stg.lingxing_spu AS s
           ON s.source_account_id = p.source_account_id
          AND s.ps_id = p.ps_id
    CROSS JOIN full_run AS f
    WHERE p.last_seen_at >= f.cutoff
), parsed AS (
    SELECT b.*,
           array_length(parts, 1) AS part_count,
           parts[1] AS parsed_style,
           parts[2] AS parsed_color,
           CASE WHEN array_length(parts, 1) >= 3
                THEN array_to_string(parts[3:array_length(parts, 1)], '-')
           END AS parsed_size
    FROM base AS b
), dup AS (
    SELECT btrim(sku_identifier) AS code, count(*) AS cnt
    FROM parsed
    WHERE nullif(btrim(sku_identifier), '') IS NOT NULL
    GROUP BY 1
    HAVING count(*) > 1
), flagged AS (
    SELECT p.*, coalesce(d.cnt, 0) AS dup_cnt,
           (nullif(btrim(sku_identifier), '') IS NULL) AS c_blank,
           (nullif(btrim(sku_identifier), '') IS NOT NULL
            AND coalesce(part_count, 0) < 3) AS c_parts,
           (nullif(parsed_color, '') IS NOT NULL
            AND parsed_color !~ '^[0-9]{2}$') AS c_color,
           (coalesce(part_count, 0) >= 3
            AND nullif(btrim(parsed_size), '') IS NULL) AS c_size,
           (parsed_style IS NOT NULL
            AND nullif(btrim(model), '') IS NOT NULL
            AND parsed_style <> btrim(model)) AS c_style,
           (parsed_style IS NOT NULL AND parsed_color IS NOT NULL
            AND nullif(btrim(canonical_spu), '') IS NOT NULL
            AND parsed_style || '-' || parsed_color <> btrim(canonical_spu)) AS c_spu,
           (coalesce(d.cnt, 0) > 1) AS c_dup,
           (ps_id IS NULL) AS c_no_spu
    FROM parsed AS p
    LEFT JOIN dup AS d ON d.code = btrim(p.sku_identifier)
)
SELECT *
FROM flagged
WHERE c_blank OR c_parts OR c_color OR c_size OR c_style OR c_spu OR c_dup
ORDER BY (c_blank OR c_parts OR c_color OR c_size) DESC,
         c_blank DESC, c_parts DESC, c_color DESC,
         c_style DESC, c_spu DESC, product_id
"""

SQL_STATS = """
WITH full_run AS (
    SELECT started_at AS cutoff FROM meta.sync_run
    WHERE job_code = 'lingxing_product' AND status = 'success'
      AND details ->> 'sync_mode' = 'full'
    ORDER BY started_at DESC LIMIT 1
)
SELECT count(*) AS total,
       count(*) FILTER (WHERE nullif(btrim(sku_identifier), '') IS NOT NULL) AS with_identifier,
       count(*) FILTER (WHERE status = 1) AS active_total,
       count(*) FILTER (WHERE status = 1
                        AND nullif(btrim(sku_identifier), '') IS NOT NULL) AS active_with_identifier,
       count(*) FILTER (WHERE ps_id IS NULL) AS no_spu_relation
FROM stg.lingxing_product AS p
CROSS JOIN full_run AS f
WHERE p.last_seen_at >= f.cutoff
"""

FIELDS = (
    "异常大类", "异常原因", "产品ID", "SKU", "识别码", "款号(型号)", "颜色码",
    "尺码", "产品SPU", "SPU主表", "状态", "创建日期", "未绑定SPU", "图片链接",
)


def _reasons(row: dict[str, Any]) -> list[str]:
    labels = (
        ("c_blank", "识别码为空"),
        ("c_parts", "识别码不足三段"),
        ("c_color", "颜色不是两位数字"),
        ("c_size", "尺码为空"),
        ("c_style", "款号与型号不一致"),
        ("c_spu", "款色与SPU不一致"),
        ("c_dup", "识别码重复"),
    )
    return [label for key, label in labels if row[key]]


def build_rows(connection: Any) -> tuple[list[dict[str, Any]], dict[str, int]]:
    stats_row = connection.execute(SQL_STATS).fetchone()
    stats = {
        "total": int(stats_row[0] or 0),
        "with_identifier": int(stats_row[1] or 0),
        "active_total": int(stats_row[2] or 0),
        "active_with_identifier": int(stats_row[3] or 0),
        "no_spu_relation": int(stats_row[4] or 0),
    }
    cursor = connection.execute(SQL_BASE)
    columns = [item.name for item in cursor.description]
    rows: list[dict[str, Any]] = []
    for raw in cursor.fetchall():
        item = dict(zip(columns, raw))
        reasons = _reasons(item)
        if not reasons:
            continue
        structural = (
            item["c_blank"] or item["c_parts"] or item["c_color"] or item["c_size"]
        )
        created = item["source_created_at"]
        rows.append(
            {
                "异常大类": "识别码结构异常" if structural else "关系不一致",
                "异常原因": "、".join(reasons),
                "产品ID": item["product_id"],
                "SKU": item["sku"] or "",
                "识别码": item["sku_identifier"] or "",
                "款号(型号)": item["model"] or "",
                "颜色码": item["parsed_color"] or "",
                "尺码": item["parsed_size"] or "",
                "产品SPU": item["spu"] or "",
                "SPU主表": item["canonical_spu"] or "",
                "状态": item["status_text"] or "",
                "创建日期": created.date().isoformat() if created else "",
                "未绑定SPU": "是" if item["c_no_spu"] else "",
                "图片链接": item["image_url"] or "",
            }
        )
    return rows, stats


def write_output(rows: list[dict[str, Any]], path: str, fmt: str) -> None:
    if fmt == "json":
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(rows, handle, ensure_ascii=False)
        return
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in FIELDS})


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--format", choices=("json", "csv"), default="json")
    parser.add_argument("--output", default="product_identifier_cleanup")
    parser.add_argument("--profile", default="sync")
    args = parser.parse_args()

    with database_connection(profile=args.profile) as connection:
        rows, stats = build_rows(connection)

    total = stats["total"] or 1
    print(
        f"当前产品管理集合: {stats['total']} 个产品，识别码非空 "
        f"{stats['with_identifier']} ({stats['with_identifier'] / total * 100:.2f}%)"
    )
    if stats["active_total"]:
        print(
            f"其中在售: {stats['active_total']} 个，识别码非空 "
            f"{stats['active_with_identifier']} "
            f"({stats['active_with_identifier'] / stats['active_total'] * 100:.2f}%)"
        )
    print(f"未关联 SPU（ps_id 为空）: {stats['no_spu_relation']} 个")
    structure = sum(1 for row in rows if row["异常大类"] == "识别码结构异常")
    print(
        f"异常明细: {len(rows)} 条（识别码结构异常 {structure}，"
        f"关系不一致 {len(rows) - structure}）"
    )

    path = f"{args.output}.{args.format}"
    write_output(rows, path, args.format)
    print(f"已写出: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
