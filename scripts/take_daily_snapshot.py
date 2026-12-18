#!/usr/bin/env python3
"""创建 Listing 每日快照，支持无人值守的幂等策略。"""
from __future__ import annotations

import argparse
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

from check_connection import database_connection


IF_EXISTS_CHOICES = ("skip", "replace", "fail")
SHANGHAI = ZoneInfo("Asia/Shanghai")
# 2026-11-09: dws.listing_daily_snapshot 每天约 13.1 万行 / 44MB，此前没有
# 任何保留期，一年就是约 15GB。下游只用到最近 90 天
# （publish_business_data 取 max_date-89，业务."商品运营日报" 也是 90 天窗口），
# 因此保留 100 天（留 10 天缓冲）并在每次快照后清理更早的日期。
SNAPSHOT_RETENTION_DAYS_ENV = "LISTING_SNAPSHOT_RETENTION_DAYS"
SNAPSHOT_RETENTION_DAYS_DEFAULT = 100


def snapshot_retention_days() -> int:
    """快照保留天数（1~3650，默认 100）。非法值回退默认，宁留勿删。"""
    raw = os.getenv(SNAPSHOT_RETENTION_DAYS_ENV, "").strip()
    if not raw:
        return SNAPSHOT_RETENTION_DAYS_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        print(f"忽略非法 {SNAPSHOT_RETENTION_DAYS_ENV}={raw!r}，按默认 "
              f"{SNAPSHOT_RETENTION_DAYS_DEFAULT} 处理", flush=True)
        return SNAPSHOT_RETENTION_DAYS_DEFAULT
    return max(1, min(value, 3650))


def take_snapshot(
    snapshot_date: date | None = None,
    *,
    if_exists: str = "skip",
    profile: str = "sync",
) -> int:
    """创建快照并返回记录数。

    ``replace`` 在一个数据库事务内先删除同日旧快照再重建，适合 systemd；
    ``skip`` 是安全的人工默认值；``fail`` 用于严格流水线。
    """
    if snapshot_date is None:
        snapshot_date = datetime.now(SHANGHAI).date()
    if if_exists not in IF_EXISTS_CHOICES:
        raise ValueError(f"if_exists must be one of: {', '.join(IF_EXISTS_CHOICES)}")

    print("=" * 80)
    print(f"创建每日快照: {snapshot_date}")
    print("=" * 80)

    with database_connection(profile=profile) as conn:
        existing = conn.execute(
            """
            SELECT COUNT(*) FROM dws.listing_daily_snapshot
            WHERE snapshot_date = %s
            """,
            (snapshot_date,),
        ).fetchone()[0]

        if existing:
            if if_exists == "skip":
                print(f"⏭️  {snapshot_date} 已有 {existing:,} 条记录，按策略跳过")
                return existing
            if if_exists == "fail":
                raise RuntimeError(
                    f"{snapshot_date} 已有 {existing:,} 条快照记录"
                )
            conn.execute(
                """
                DELETE FROM dws.listing_daily_snapshot
                WHERE snapshot_date = %s
                """,
                (snapshot_date,),
            )
            print(f"已清理 {existing:,} 条同日旧记录")

        print("正在创建快照...")
        conn.execute(
            """
            INSERT INTO dws.listing_daily_snapshot (
                snapshot_date, channel_listing_id, store_id, store_name,
                msku, asin, sku,
                sales_7d_qty, sales_7d_amount,
                sales_14d_qty, sales_14d_amount,
                sales_30d_qty, sales_30d_amount,
                fbm_available_qty, fba_available_qty, fba_reserved_qty,
                fba_unsellable_qty, fba_inbound_qty,
                current_price, listing_price, landed_price, currency_code,
                best_seller_rank, review_count, rating_score,
                listing_status, fulfillment_type
            )
            SELECT
                %s,
                cl.channel_listing_id,
                cl.store_id,
                s.store_name,
                cl.seller_sku,
                cl.asin,
                cl.attributes->>'local_sku',
                -- 领星字段 total_volume 表示近 7 日累计销量；
                -- average_seven_volume 是日均销量，不能混用。
                NULLIF(l.source_payload->>'total_volume', '')::integer,
                NULLIF(l.source_payload->>'seven_amount', '')::numeric,
                NULLIF(l.source_payload->>'fourteen_volume', '')::integer,
                NULLIF(l.source_payload->>'fourteen_amount', '')::numeric,
                cl.sales_30d_qty,
                cl.sales_30d_amount,
                cl.fbm_available_qty,
                cl.fba_available_qty,
                cl.fba_reserved_qty,
                cl.fba_unsellable_qty,
                cl.fba_inbound_qty,
                cl.current_price,
                cl.listing_price,
                cl.landed_price,
                cl.currency_code,
                cl.best_seller_rank,
                cl.review_count,
                cl.rating_score,
                cl.status,
                cl.fulfillment_type
            FROM mdm.channel_listing AS cl
            JOIN mdm.store AS s ON s.store_id = cl.store_id
            LEFT JOIN stg.lingxing_listing AS l
              ON l.source_account_id = (
                    SELECT source_account_id
                    FROM mdm.entity_xref
                    WHERE entity_type = 'store'
                      AND entity_id = s.store_id
                      AND source_entity_type = 'store'
                      AND is_current
                    LIMIT 1
                 )
             AND l.sid::text = s.attributes->>'lingxing_sid'
             AND l.seller_sku = cl.seller_sku
            """,
            (snapshot_date,),
        )

        stats = conn.execute(
            """
            SELECT
                COUNT(*), COUNT(sku), COUNT(sales_30d_qty),
                COUNT(fba_available_qty), SUM(sales_30d_qty),
                SUM(fba_available_qty)
            FROM dws.listing_daily_snapshot
            WHERE snapshot_date = %s
            """,
            (snapshot_date,),
        ).fetchone()
        amounts = conn.execute(
            """
            SELECT COALESCE(currency_code, 'UNKNOWN'), SUM(sales_30d_amount)
            FROM dws.listing_daily_snapshot
            WHERE snapshot_date = %s
              AND sales_30d_amount IS NOT NULL
            GROUP BY currency_code
            ORDER BY currency_code NULLS LAST
            """,
            (snapshot_date,),
        ).fetchall()

        # 保留期清理：只删早于 keep 的日期，幂等，可重复执行。
        retention_days = snapshot_retention_days()
        purged = conn.execute(
            """
            DELETE FROM dws.listing_daily_snapshot
            WHERE snapshot_date < %s::date - make_interval(days => %s)
            """,
            (snapshot_date, retention_days),
        )
        purged_rows = getattr(purged, "rowcount", 0) or 0
        if purged_rows:
            print(
                f"已清理超出 {retention_days} 天保留期的快照 {purged_rows:,} 行",
                flush=True,
            )

    total = stats[0]
    print(f"✅ 已创建 {total:,} 条快照记录")
    if total:
        print("【数据质量】")
        print(f"  有 SKU: {stats[1]:,} ({stats[1] / total * 100:.1f}%)")
        print(f"  有销量: {stats[2]:,} ({stats[2] / total * 100:.1f}%)")
        print(f"  有库存: {stats[3]:,} ({stats[3] / total * 100:.1f}%)")
    print("【业务数据】")
    print(f"  30天总销量: {stats[4] or 0:,} 件")
    print(f"  总可售库存: {stats[5] or 0:,} 件")
    for currency, amount in amounts:
        print(f"  30天销售额 ({currency}): {amount:,.2f}")
    print("=" * 80)
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description="创建每日 Listing 快照")
    parser.add_argument("--date", help="快照日期 (YYYY-MM-DD)，默认今天")
    parser.add_argument(
        "--if-exists",
        choices=IF_EXISTS_CHOICES,
        default="skip",
        help="同日快照处理策略；定时任务使用 replace",
    )
    parser.add_argument(
        "--profile",
        default="sync",
        choices=("sync", "admin"),
        help="数据库账号配置，日常任务默认使用 sync",
    )
    args = parser.parse_args()
    snapshot_date = (
        datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else None
    )
    take_snapshot(
        snapshot_date,
        if_exists=args.if_exists,
        profile=args.profile,
    )


if __name__ == "__main__":
    main()
