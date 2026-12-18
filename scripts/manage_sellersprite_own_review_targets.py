#!/usr/bin/env python3
"""维护卖家精灵自家父 ASIN 评论跟踪清单 `mdm.sellersprite_own_review_target`。

工作台/其他程序可直接读写该表；本脚本提供等价 CLI，便于人工和脚本维护：
* `--list`：查看全部/指定站点清单（默认动作）；
* `--add`：新增或更新一个父 ASIN（默认按站点当地“昨天”生效并启用，首跑即可覆盖当地昨日）；
* `--enable` / `--disable`：启用/停用一个父 ASIN；
* `--import-candidates`：从现有美国站/英国站近 30 天销量候选（只读数据库）批量导入，
  已存在的目标保持原状态（尊重人工停用），不会重新启用。

只读写本地/目标数据库，不调用卖家精灵或领星接口。
"""
from __future__ import annotations

import argparse
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from check_connection import database_connection
from sync_sellersprite_own_reviews import (
    DEFAULT_MARKETPLACE,
    _marketplace_config,
    _parent_candidate_count,
    _parent_candidates,
)


ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")


def today_shanghai() -> date:
    return datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Shanghai")).date()


def today_for_marketplace(
    marketplace: str, *, now_utc: datetime | None = None
) -> date:
    """站点当地“今天”；effective_from 统一按站点当地自然日解释。"""
    marketplace, config = _marketplace_config(marketplace)
    current = now_utc or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(ZoneInfo(config["site_tz"])).date()


def default_effective_from(
    marketplace: str, *, now_utc: datetime | None = None
) -> date:
    """默认从站点当地“昨天”生效，避免上海日期当天新增目标时首跑漏掉当地昨日。"""
    return today_for_marketplace(marketplace, now_utc=now_utc) - timedelta(days=1)


def normalize_parent_asin(value: str) -> str:
    asin = (value or "").strip().upper()
    if not ASIN_RE.fullmatch(asin):
        raise ValueError(f"父 ASIN 格式不合法（应为 10 位大写字母/数字）：{value!r}")
    return asin


def list_targets(
    connection: Any,
    *,
    marketplace: str | None = None,
    include_disabled: bool = True,
) -> list[dict[str, Any]]:
    normalized = None
    if marketplace:
        normalized, _ = _marketplace_config(marketplace)
    rows = connection.execute(
        """
        SELECT marketplace, parent_asin, enabled, effective_from, source, note,
               created_at, updated_at, updated_by
        FROM mdm.sellersprite_own_review_target
        WHERE (%s IS NULL OR marketplace = %s)
          AND (%s OR enabled)
        ORDER BY marketplace, enabled DESC, parent_asin
        """,
        (normalized, normalized, include_disabled),
    ).fetchall()
    return [
        {
            "marketplace": row[0],
            "parent_asin": row[1],
            "enabled": bool(row[2]),
            "effective_from": row[3].isoformat() if row[3] else None,
            "source": row[4],
            "note": row[5],
            "created_at": row[6].isoformat() if row[6] else None,
            "updated_at": row[7].isoformat() if row[7] else None,
            "updated_by": row[8],
        }
        for row in rows
    ]


def add_target(
    connection: Any,
    *,
    marketplace: str,
    parent_asin: str,
    effective_from: date | None = None,
    source: str = "manual",
    note: str | None = None,
    enabled: bool = True,
    updated_by: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    marketplace, _ = _marketplace_config(marketplace)
    asin = normalize_parent_asin(parent_asin)
    effective = effective_from or default_effective_from(marketplace)
    actor = updated_by or os.getenv("USER") or "cli"
    payload = {
        "marketplace": marketplace,
        "parent_asin": asin,
        "effective_from": effective.isoformat(),
        "source": source,
        "note": note,
        "enabled": enabled,
        "updated_by": actor,
    }
    if dry_run:
        payload["action"] = "dry_run_add"
        return payload
    row = connection.execute(
        """
        INSERT INTO mdm.sellersprite_own_review_target AS t (
            marketplace, parent_asin, enabled, effective_from, source, note, updated_by
        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (marketplace, parent_asin) DO UPDATE SET
            enabled = EXCLUDED.enabled,
            effective_from = EXCLUDED.effective_from,
            source = EXCLUDED.source,
            note = COALESCE(EXCLUDED.note, t.note),
            updated_at = now(),
            updated_by = EXCLUDED.updated_by
        RETURNING marketplace, parent_asin, enabled, effective_from, source, note
        """,
        (marketplace, asin, enabled, effective, source, note, actor),
    ).fetchone()
    connection.commit()
    payload.update(
        {
            "action": "added",
            "enabled": bool(row[2]),
            "effective_from": row[3].isoformat() if row[3] else None,
            "source": row[4],
            "note": row[5],
        }
    )
    return payload


def set_enabled(
    connection: Any,
    *,
    marketplace: str,
    parent_asin: str,
    enabled: bool,
    updated_by: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    marketplace, _ = _marketplace_config(marketplace)
    asin = normalize_parent_asin(parent_asin)
    actor = updated_by or os.getenv("USER") or "cli"
    if dry_run:
        return {
            "action": "dry_run_enable" if enabled else "dry_run_disable",
            "marketplace": marketplace,
            "parent_asin": asin,
            "enabled": enabled,
        }
    row = connection.execute(
        """
        UPDATE mdm.sellersprite_own_review_target
        SET enabled = %s, updated_at = now(), updated_by = %s
        WHERE marketplace = %s AND parent_asin = %s
        RETURNING marketplace, parent_asin, enabled, effective_from
        """,
        (enabled, actor, marketplace, asin),
    ).fetchone()
    if not row:
        raise ValueError(f"跟踪清单中不存在 {marketplace}:{asin}")
    connection.commit()
    return {
        "action": "enabled" if enabled else "disabled",
        "marketplace": row[0],
        "parent_asin": row[1],
        "enabled": bool(row[2]),
        "effective_from": row[3].isoformat() if row[3] else None,
    }


def import_candidates(
    connection: Any,
    *,
    marketplace: str = DEFAULT_MARKETPLACE,
    limit: int = 100,
    effective_from: date | None = None,
    source: str | None = None,
    updated_by: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    marketplace, _ = _marketplace_config(marketplace)
    if limit < 1:
        raise ValueError("--limit 必须大于 0")
    effective = effective_from or default_effective_from(marketplace)
    actor = updated_by or os.getenv("USER") or "cli"
    candidate_count = _parent_candidate_count(connection, marketplace=marketplace)
    candidates = _parent_candidates(
        connection, limit=limit, marketplace=marketplace
    )
    import_source = source or f"candidate_sales_30d:{marketplace}"
    inserted = 0
    existing = 0
    preview: list[str] = []
    for candidate in candidates:
        asin = normalize_parent_asin(candidate.parent_asin)
        preview.append(asin)
        if dry_run:
            continue
        row = connection.execute(
            """
            INSERT INTO mdm.sellersprite_own_review_target (
                marketplace, parent_asin, enabled, effective_from, source, note, updated_by
            ) VALUES (%s, %s, true, %s, %s, %s, %s)
            ON CONFLICT (marketplace, parent_asin) DO NOTHING
            RETURNING parent_asin
            """,
            (
                marketplace,
                asin,
                effective,
                import_source,
                f"近30天销量候选第{len(preview)}名 units={candidate.units_30d}",
                actor,
            ),
        ).fetchone()
        if row:
            inserted += 1
        else:
            existing += 1
    if not dry_run:
        connection.commit()
    return {
        "action": "import_candidates",
        "marketplace": marketplace,
        "dry_run": dry_run,
        "effective_from": effective.isoformat(),
        "candidate_total": candidate_count,
        "requested_limit": limit,
        "candidates_seen": len(candidates),
        "inserted": inserted,
        "existing_untouched": existing,
        "preview_asins": ",".join(preview) if preview else None,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="维护卖家精灵自家父ASIN评论跟踪清单"
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--list", action="store_true", help="列出清单（默认）")
    action.add_argument("--add", action="store_true", help="新增/更新一个父 ASIN")
    action.add_argument("--enable", action="store_true", help="启用一个父 ASIN")
    action.add_argument("--disable", action="store_true", help="停用一个父 ASIN")
    action.add_argument(
        "--import-candidates",
        action="store_true",
        help="从近30天销量候选导入（只读库，不调用外部接口）",
    )
    parser.add_argument("--marketplace", choices=("US", "UK"), default="US")
    parser.add_argument("--parent-asin")
    parser.add_argument("--effective-from", help="生效日期 YYYY-MM-DD（按站点当地自然日解释），默认站点当地昨天")
    parser.add_argument("--source", default="manual")
    parser.add_argument("--note")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument(
        "--all",
        action="store_true",
        help="列出时包含已停用（默认也包含）",
    )
    parser.add_argument("--updated-by")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def validate_args(args: argparse.Namespace) -> None:
    if args.effective_from:
        date.fromisoformat(args.effective_from)
    if args.limit < 1:
        raise SystemExit("--limit 必须大于 0")
    if not args.list and not args.import_candidates and not args.parent_asin:
        raise SystemExit("--add/--enable/--disable 需要 --parent-asin")


def execute(args: argparse.Namespace, connection: Any) -> Any:
    effective = date.fromisoformat(args.effective_from) if args.effective_from else None
    if args.add:
        return add_target(
            connection,
            marketplace=args.marketplace,
            parent_asin=args.parent_asin,
            effective_from=effective,
            source=args.source,
            note=args.note,
            updated_by=args.updated_by,
            dry_run=args.dry_run,
        )
    if args.enable or args.disable:
        return set_enabled(
            connection,
            marketplace=args.marketplace,
            parent_asin=args.parent_asin,
            enabled=bool(args.enable),
            updated_by=args.updated_by,
            dry_run=args.dry_run,
        )
    if args.import_candidates:
        return import_candidates(
            connection,
            marketplace=args.marketplace,
            limit=args.limit,
            effective_from=effective,
            source=None if args.source == "manual" else args.source,
            updated_by=args.updated_by,
            dry_run=args.dry_run,
        )
    return list_targets(connection, marketplace=args.marketplace)


def print_result(result: Any) -> None:
    if isinstance(result, list):
        for row in result:
            print(
                f"{row['marketplace']} {row['parent_asin']} "
                f"enabled={row['enabled']} effective_from={row['effective_from']} "
                f"source={row['source']} note={row['note'] or ''}"
            )
        print(f"total={len(result)}")
        return
    if isinstance(result, dict):
        for key, value in result.items():
            if key not in ("preview_asins", "action"):
                print(f"{key}={value}")
        return
    print(result)


def main() -> None:
    args = build_parser().parse_args()
    validate_args(args)
    with database_connection(profile="sync") as connection:
        result = execute(args, connection)
    print_result(result)


if __name__ == "__main__":
    main()
