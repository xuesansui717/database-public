#!/usr/bin/env python3
"""把飞书「物流跟踪」多维表同步到数据库，供 FBA发货表判定物流方式。

多维表：`YOUR4a5d4b0071f1a86be7232fe` → 子表「物流跟踪」(`tblffc2209e312b5`)
字段：物流商(text) / 渠道类型(select) / 派送方式(select) / FBA号(text)

落库：`meta.logistics_tracking_lookup`
  fba_number (唯一) + 物流商 + 渠道类型 + 派送方式 + 同步时间

用法：
  python scripts/data_platform.py sync-logistics-tracking          # 正式同步
  python scripts/data_platform.py sync-logistics-tracking --dry-run # 只读预演
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_connection import database_connection  # noqa: E402
from sync_feishu_parent_asin_operations_daily import run_lark  # noqa: E402

BASE_TOKEN_ENV = "LOGISTICS_TRACKING_BASE_TOKEN"
DEFAULT_BASE_TOKEN = "YOUR4a5d4b0071f1a86be7232fe"
TABLE_ID = "tblffc2209e312b5"
PAGE_SIZE = 200


# ------------------------------------------------------------- 规则定义
# 判定规则唯一实现在 scripts/logistics_method_rules.py，这里只做转发，
# 避免 FBA发货表与物流跟踪同步两边各写一份规则导致漂移。

from logistics_method_rules import classify  # noqa: E402

# ------------------------------------------------------------- 拉取多维表


def _pick(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "、".join(str(v) for v in value)
    return str(value)


def fetch_tracking_records(base_token: str) -> list[dict[str, str]]:
    """拉全量物流跟踪记录，返回 [{fba_number, 物流商, 渠道类型, 派送方式}]。"""
    records: list[dict[str, str]] = []
    offset = 0
    while True:
        result = run_lark([
            "base", "+record-list", "--as", "bot",
            "--base-token", base_token, "--table-id", TABLE_ID,
            "--field-id", "FBA号", "--field-id", "物流商",
            "--field-id", "渠道类型", "--field-id", "派送方式",
            "--limit", str(PAGE_SIZE), "--offset", str(offset),
            "--format", "json",
        ])
        data = result.get("data", {})
        batch = data.get("data", [])
        for row in batch:
            fba = _pick(row[0]).strip()
            if not fba:
                continue
            records.append({
                "fba_number": fba,
                "carrier": _pick(row[1]),
                "channel_type": _pick(row[2]),
                "delivery_mode": _pick(row[3]),
            })
        offset += len(batch)
        print(f"  拉取 {len(records)} 条…", flush=True)
        if not data.get("has_more") or not batch:
            break
        time.sleep(0.3)
    return records


# ------------------------------------------------------------- 同步到数据库


def sync_logistics_tracking(*, dry_run: bool = False) -> dict[str, Any]:
    import os
    base_token = os.getenv(BASE_TOKEN_ENV, "").strip() or DEFAULT_BASE_TOKEN
    print(f"从物流跟踪多维表 {base_token} 拉数据…", flush=True)
    records = fetch_tracking_records(base_token)
    print(f"共 {len(records)} 条（FBA号非空）", flush=True)

    classified = 0
    for r in records:
        r["物流方式"] = classify(r["carrier"], r["channel_type"], r["delivery_mode"]) or ""
        if r["物流方式"]:
            classified += 1
    print(f"规则可判定: {classified} ({classified/len(records):.1%})，留空: {len(records)-classified}", flush=True)

    if dry_run:
        from collections import Counter
        dist = Counter(r["物流方式"] or "(空)" for r in records)
        print("分布:", dict(dist))
        return {"records": len(records), "classified": classified, "dry_run": True}

    with database_connection(profile="sync") as connection:
        # 表由迁移 142_logistics_tracking_lookup.sql 创建；同步只做数据 upsert，
        # 绝不执行 DDL（早先在这里 DROP/CREATE 导致过 rw_sync 权限报错）。
        exists = connection.execute(
            "SELECT to_regclass('meta.logistics_tracking_lookup') IS NOT NULL"
        ).fetchone()[0]
        if not exists:
            raise RuntimeError(
                "meta.logistics_tracking_lookup 不存在，请先执行迁移 "
                "sql/142_logistics_tracking_lookup.sql"
            )
        # 本轮批次时间：用它区分“本轮见过”和“多维表里已删除”的行
        batch_ts = connection.execute("SELECT now()").fetchone()[0]
        chunk = 500
        with connection.cursor() as cursor:
            for start in range(0, len(records), chunk):
                batch = records[start:start + chunk]
                cursor.executemany(
                    """INSERT INTO meta.logistics_tracking_lookup
                         (fba_number, carrier, channel_type, delivery_mode, method, synced_at)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (fba_number) DO UPDATE
                       SET carrier=EXCLUDED.carrier,
                           channel_type=EXCLUDED.channel_type,
                           delivery_mode=EXCLUDED.delivery_mode,
                           method=EXCLUDED.method,
                           synced_at=EXCLUDED.synced_at""",
                    [(r["fba_number"], r["carrier"], r["channel_type"],
                      r["delivery_mode"], r["物流方式"], batch_ts) for r in batch],
                )
        # 清理多维表里已删除的 FBA 号：本轮没更新到的行
        removed = connection.execute(
            "DELETE FROM meta.logistics_tracking_lookup WHERE synced_at < %s",
            (batch_ts,),
        ).rowcount
        connection.commit()

        count = connection.execute(
            "SELECT count(*) FROM meta.logistics_tracking_lookup"
        ).fetchone()[0]
        print(
            f"已写入 meta.logistics_tracking_lookup: {count} 条"
            f"（清理陈旧行 {removed} 条）",
            flush=True,
        )

    return {
        "records": len(records),
        "classified": classified,
        "removed_stale": removed,
        "dry_run": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="同步物流跟踪多维表到数据库")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    result = sync_logistics_tracking(dry_run=args.dry_run)
    for key, value in result.items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
