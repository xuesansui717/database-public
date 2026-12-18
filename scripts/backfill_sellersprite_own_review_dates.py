#!/usr/bin/env python3
"""一次性/可重复执行：从现有 `stg.sellersprite_own_parent_review.payload`
重算日期派生列，不调用卖家精灵接口、不改动 `review_date` 与指纹。

用法：
    python scripts/backfill_sellersprite_own_review_dates.py --dry-run
    python scripts/backfill_sellersprite_own_review_dates.py
    python scripts/data_platform.py backfill-sellersprite-own-review-dates --dry-run
"""
from __future__ import annotations

import argparse
from datetime import timezone
from typing import Any

from check_connection import database_connection
from sync_sellersprite_own_reviews import decode_own_review_date


def _same_published_at(left: Any, right: Any) -> bool:
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    if left.tzinfo is None:
        left = left.replace(tzinfo=timezone.utc)
    if right.tzinfo is None:
        right = right.replace(tzinfo=timezone.utc)
    return left.astimezone(timezone.utc) == right.astimezone(timezone.utc)


def backfill_review_dates(
    connection: Any,
    *,
    batch_size: int = 500,
    limit: int | None = None,
    marketplace: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if batch_size < 1:
        raise ValueError("batch_size 必须大于 0")
    normalized = marketplace.upper() if marketplace else None
    if normalized is not None and normalized not in ("US", "UK"):
        raise ValueError("marketplace 仅支持 US/UK")
    scanned = 0
    changed = 0
    unchanged = 0
    invalid = 0
    updated = 0
    last_marketplace: str | None = None
    last_parent: str | None = None
    last_fingerprint: str | None = None
    while True:
        remaining = None if limit is None else max(0, limit - scanned)
        if remaining == 0:
            break
        fetch_size = batch_size if remaining is None else min(batch_size, remaining)
        params: list[Any] = []
        where = []
        if normalized is not None:
            where.append("marketplace = %s")
            params.append(normalized)
        if last_marketplace is not None:
            where.append("(marketplace, parent_asin, review_fingerprint) > (%s, %s, %s)")
            params.extend([last_marketplace, last_parent, last_fingerprint])
        where_sql = " AND ".join(where) if where else "TRUE"
        params.append(fetch_size)
        rows = connection.execute(
            f"""
            SELECT marketplace, parent_asin, review_fingerprint,
                   payload->>'date' AS raw_date_value,
                   published_at, raw_date, source_tz, local_date, date_precision
            FROM stg.sellersprite_own_parent_review
            WHERE {where_sql}
            ORDER BY marketplace, parent_asin, review_fingerprint
            LIMIT %s
            """,
            tuple(params),
        ).fetchall()
        if not rows:
            break
        for row in rows:
            scanned += 1
            mkt, parent, fingerprint, raw_value = row[0], row[1], row[2], row[3]
            last_marketplace, last_parent, last_fingerprint = mkt, parent, fingerprint
            decoded = decode_own_review_date(raw_value, mkt)
            if decoded is None:
                invalid += 1
                continue
            same = (
                _same_published_at(row[4], decoded["published_at"])
                and row[5] == decoded["raw_date"]
                and row[6] == decoded["source_tz"]
                and row[7] == decoded["local_date"]
                and row[8] == decoded["date_precision"]
            )
            if same:
                unchanged += 1
                continue
            changed += 1
            if not dry_run:
                connection.execute(
                    """
                    UPDATE stg.sellersprite_own_parent_review
                    SET published_at = %s,
                        raw_date = %s,
                        source_tz = %s,
                        local_date = %s,
                        date_precision = %s
                    WHERE marketplace = %s
                      AND parent_asin = %s
                      AND review_fingerprint = %s
                    """,
                    (
                        decoded["published_at"],
                        decoded["raw_date"],
                        decoded["source_tz"],
                        decoded["local_date"],
                        decoded["date_precision"],
                        mkt,
                        parent,
                        fingerprint,
                    ),
                )
                updated += 1
        if not dry_run:
            connection.commit()
        if len(rows) < fetch_size:
            break
    return {
        "dry_run": dry_run,
        "marketplace": normalized or "ALL",
        "rows_scanned": scanned,
        "rows_changed": changed,
        "rows_unchanged": unchanged,
        "rows_invalid": invalid,
        "rows_updated": updated,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="按日期规则从 payload 回填卖家精灵自家评论日期派生列"
    )
    parser.add_argument("--marketplace", choices=("US", "UK"))
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    with database_connection(profile="sync") as connection:
        result = backfill_review_dates(
            connection,
            batch_size=args.batch_size,
            limit=args.limit,
            marketplace=args.marketplace,
            dry_run=args.dry_run,
        )
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
