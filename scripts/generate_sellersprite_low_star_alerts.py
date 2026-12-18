#!/usr/bin/env python3
"""事项 189：生成新品低星（1~3 星）评论提醒待发清单，**不发送任何消息**。

只读取 stg.sellersprite_own_parent_review（迁移 151 增加 review_content_key）与
mdm 配置表，写入：
* dws.sellersprite_own_review_alert_seen  —— 已见评论登记（防仅评分下降重复提醒）；
* dws.sellersprite_own_review_alert_outbox —— 待发清单（每条评论×收件人×角色）。

资格（全部满足才生成）：
1. 星级 1~3（首次见到时即为低星；后续仅评分下降不生成）；
2. 站点当地发表日 >= 该站点生效日（US 2026-12-16；UK 在配置表中设置后才生效）；
3. is_backfill=false（历史补录不发；上线后发表、次日入库的迟到评论须由每日同步
   写成 is_backfill=false，见 150 的 late_before 口径修正）；
4. 有 review_content_key（迁移 151 回填；不含星级，评分下降不变）。

收件人：运营负责人（Listing 当前 owner，可多个/可空）和运营主管
（mdm.sellersprite_review_alert_supervisor，初始为空、需 owner 提供名单）各一条；
同名同角色去重。无人时写可核查占位行（recipient_missing=true），不造人、不发送。
重跑时已登记的评论仍按当前名单补生成缺失角色的真实收件人行（alert_key 幂等，
不重复、不覆盖已 processed 行；历史占位行保留供核查）。

用法：
    python scripts/data_platform.py generate-sellersprite-low-star-alerts --dry-run
    python scripts/data_platform.py generate-sellersprite-low-star-alerts
    python scripts/generate_sellersprite_low_star_alerts.py --marketplace US
"""
from __future__ import annotations

import argparse
import hashlib
from datetime import date, datetime, timezone
from typing import Any, Iterable

from check_connection import database_connection
from sync_sellersprite_own_reviews import _marketplace_config

DEFAULT_EFFECTIVE_DATES: dict[str, date] = {"US": date(2026, 12, 16)}
MISSING_RECIPIENT = "（未配置）"
ROLE_OPERATOR = "operator"
ROLE_SUPERVISOR = "supervisor"


def alert_effective_dates(
    connection: Any, *, fallback: dict[str, date] | None = None
) -> dict[str, date]:
    """读取站点生效日配置；表/列不存在时回退内置默认（US 2026-12-16）。"""
    base = dict(fallback or DEFAULT_EFFECTIVE_DATES)
    try:
        rows = connection.execute(
            """
            SELECT marketplace, effective_from
            FROM mdm.sellersprite_review_alert_effective_date
            """
        ).fetchall()
    except Exception:
        return base
    for row in rows:
        try:
            base[str(row[0])] = row[1]
        except Exception:
            continue
    return base


def build_alert_key(
    marketplace: str,
    parent_asin: str,
    review_content_key: str,
    recipient_role: str,
    recipient_name: str,
) -> str:
    """同一评论 × 同一收件人 × 同一收件角色的唯一键。"""
    source = "|".join(
        (
            marketplace,
            parent_asin,
            review_content_key,
            recipient_role,
            recipient_name,
        )
    )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def derive_recipients(
    operators: Iterable[str], supervisors: Iterable[str]
) -> list[tuple[str, str]]:
    """运营负责人与主管各一条；同名同角色去重；空值用占位标记保留核查行。"""
    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for role, names in (
        (ROLE_OPERATOR, list(operators)),
        (ROLE_SUPERVISOR, list(supervisors)),
    ):
        cleaned = [str(name).strip() for name in names if str(name or "").strip()]
        unique = list(dict.fromkeys(cleaned)) or [MISSING_RECIPIENT]
        for name in unique:
            key = (role, name)
            if key in seen:
                continue
            seen.add(key)
            result.append((role, name))
    return result


def _eligible_reviews_sql(marketplace: str | None) -> tuple[str, tuple[Any, ...]]:
    """每条内容标识只返回一行，且“最早观测行”由 SQL 稳定决定，不依赖返回顺序。

    最早观测按 first_seen_at（最早入库时间）→ review_date → star → fingerprint；
    当前星级按 last_seen_at 降序取最新观测。评分变化（同 content_key 多行）时
    first_star 始终来自最早观测行，后续评分变化只更新 current_star。
    注意：first_star 是“首次观测到的星级”；4★→1★ 不提醒，1★→5★ 仍按首次
    1★ 生成提醒（current_star 仅记录最新值）。
    """
    params: list[Any] = []
    market_filter = ""
    if marketplace:
        market_filter = " AND r.marketplace = %s"
        params.append(marketplace)
    sql = f"""
        WITH eligible AS (
            SELECT
                r.marketplace,
                r.parent_asin,
                COALESCE(r.local_date, r.review_date) AS review_date,
                r.star,
                r.review_content_key,
                r.review_fingerprint,
                r.first_seen_at,
                r.last_seen_at
            FROM stg.sellersprite_own_parent_review AS r
            JOIN mdm.sellersprite_review_alert_effective_date AS e
              ON e.marketplace = r.marketplace
            WHERE r.is_backfill = false
              AND r.review_content_key IS NOT NULL
              AND r.star BETWEEN 1 AND 5
              AND COALESCE(r.local_date, r.review_date) >= e.effective_from
              {market_filter}
        ),
        ranked AS (
            SELECT
                eligible.*,
                row_number() OVER (
                    PARTITION BY marketplace, parent_asin, review_content_key
                    ORDER BY first_seen_at ASC, review_date ASC,
                             star ASC, review_fingerprint ASC
                ) AS first_rn,
                row_number() OVER (
                    PARTITION BY marketplace, parent_asin, review_content_key
                    ORDER BY last_seen_at DESC, first_seen_at DESC,
                             review_date DESC, star DESC,
                             review_fingerprint DESC
                ) AS current_rn
            FROM eligible
        )
        SELECT
            first_row.marketplace,
            first_row.parent_asin,
            first_row.review_date,
            first_row.star AS first_star,
            current_row.star AS current_star,
            first_row.review_content_key,
            first_row.review_fingerprint
        FROM ranked AS first_row
        JOIN ranked AS current_row
          ON current_row.marketplace = first_row.marketplace
         AND current_row.parent_asin = first_row.parent_asin
         AND current_row.review_content_key = first_row.review_content_key
         AND current_row.current_rn = 1
        WHERE first_row.first_rn = 1
        ORDER BY first_row.marketplace, first_row.parent_asin,
                 first_row.review_content_key
    """
    return sql, tuple(params)


def _unconfigured_count(connection: Any, marketplace: str | None) -> int:
    """真实链路统计：有候选评论但站点未配置生效日（因此被跳过）的内容条数。"""
    params: list[Any] = []
    market_filter = ""
    if marketplace:
        market_filter = " AND r.marketplace = %s"
        params.append(marketplace)
    row = connection.execute(
        f"""
        SELECT count(*)
        FROM (
            SELECT DISTINCT r.marketplace, r.parent_asin, r.review_content_key
            FROM stg.sellersprite_own_parent_review AS r
            LEFT JOIN mdm.sellersprite_review_alert_effective_date AS e
              ON e.marketplace = r.marketplace
            WHERE e.marketplace IS NULL
              AND r.is_backfill = false
              AND r.review_content_key IS NOT NULL
              AND r.star BETWEEN 1 AND 5
              {market_filter}
        ) AS skipped
        """,
        tuple(params),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _operators_for_review(connection: Any, marketplace: str, parent_asin: str) -> list[str]:
    """当前 Listing 运营负责人（role_code=operator、is_current）。"""
    rows = connection.execute(
        """
        SELECT DISTINCT e.full_name
        FROM mdm.channel_listing AS cl
        JOIN mdm.channel_listing_owner_assignment AS a
          ON a.channel_listing_id = cl.channel_listing_id
         AND a.role_code = 'operator' AND a.is_current
        JOIN mdm.employee AS e ON e.employee_id = a.employee_id
        WHERE cl.parent_asin = %s
          AND e.full_name IS NOT NULL AND btrim(e.full_name) <> ''
        ORDER BY e.full_name
        """,
        (parent_asin,),
    ).fetchall()
    return [row[0] for row in rows]


def _supervisors_for_review(connection: Any, marketplace: str, parent_asin: str) -> list[str]:
    rows = connection.execute(
        """
        SELECT supervisor_name
        FROM mdm.sellersprite_review_alert_supervisor
        WHERE marketplace = %s AND parent_asin = %s AND enabled
        ORDER BY supervisor_name
        """,
        (marketplace, parent_asin),
    ).fetchall()
    return [row[0] for row in rows]


def generate_alerts(
    connection: Any,
    *,
    marketplace: str | None = None,
    effective_dates: dict[str, date] | None = None,
    dry_run: bool = False,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """幂等生成待发清单；不发送任何消息。"""
    normalized_marketplace = None
    if marketplace:
        normalized_marketplace, _ = _marketplace_config(marketplace)
    config = effective_dates or alert_effective_dates(connection)
    sql, params = _eligible_reviews_sql(normalized_marketplace)
    candidates = connection.execute(sql, params).fetchall()
    skipped_no_effective = _unconfigured_count(connection, normalized_marketplace)
    stats = {
        "marketplace": normalized_marketplace or "ALL",
        "candidates": len(candidates),
        "newly_seen_low_star": 0,
        "alerts_inserted": 0,
        "alerts_existing": 0,
        "skipped_no_effective_date": skipped_no_effective,
        "dry_run": dry_run,
    }

    seen_candidate_keys: set[str] = set()
    for row in candidates:
        (
            market,
            parent_asin,
            review_date,
            first_star,
            current_star,
            content_key,
            fingerprint,
        ) = row[:7]
        market = str(market)
        if content_key in seen_candidate_keys:
            # 真实 SQL 已按 content_key 去重；这里再兜底防止同批重复（dry-run 计数也不虚高）。
            continue
        seen_candidate_keys.add(content_key)
        effective = config.get(market)
        if effective is None or (review_date and review_date < effective):
            # 真实链路由 SQL JOIN 过滤，skipped 统计来自 _unconfigured_count。
            continue

        # 已见登记：首次插入记录 first_star/current_star；已存在的只更新 current_star。
        # 注意：即使 seen 已存在，资格低星评论仍继续走收件人补全（I1），
        # 以便名单/运营负责人补齐后补生成缺失的真实收件人行，靠 alert_key 幂等。
        if not dry_run:
            inserted_seen = connection.execute(
                """
                INSERT INTO dws.sellersprite_own_review_alert_seen (
                    review_content_key, marketplace, parent_asin, review_date,
                    first_star, current_star
                ) VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT (review_content_key) DO NOTHING
                RETURNING review_content_key
                """,
                (
                    content_key, market, parent_asin, review_date,
                    first_star, current_star,
                ),
            ).fetchone()
            connection.execute(
                """
                UPDATE dws.sellersprite_own_review_alert_seen
                SET current_star = %s, updated_at = now()
                WHERE review_content_key = %s AND current_star IS DISTINCT FROM %s
                """,
                (current_star, content_key, current_star),
            )
            newly_seen = inserted_seen is not None
        else:
            exists = connection.execute(
                "SELECT 1 FROM dws.sellersprite_own_review_alert_seen WHERE review_content_key = %s",
                (content_key,),
            ).fetchone()
            newly_seen = exists is None

        # 只有“首次见到时就是低星”（first_star 1~3）才生成提醒；
        # 4★→1★ 等仅评分下降不生成，first_star=1 的评论后续变 5★ 也不影响其低星资格。
        if not 1 <= int(first_star) <= 3:
            continue
        if newly_seen:
            stats["newly_seen_low_star"] += 1

        operators = _operators_for_review(connection, market, parent_asin)
        supervisors = _supervisors_for_review(connection, market, parent_asin)
        for role, name in derive_recipients(operators, supervisors):
            key = build_alert_key(
                market, parent_asin, content_key, role, name
            )
            note = None
            if name == MISSING_RECIPIENT:
                note = (
                    "运营负责人未配置" if role == ROLE_OPERATOR
                    else "运营主管名单未提供"
                )
            if dry_run:
                stats["alerts_inserted"] += 1
                continue
            inserted = connection.execute(
                """
                INSERT INTO dws.sellersprite_own_review_alert_outbox (
                    alert_key, marketplace, parent_asin, review_date, star,
                    review_content_key, review_fingerprint,
                    recipient_name, recipient_role, send_status,
                    recipient_missing, note
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s,%s)
                ON CONFLICT (alert_key) DO NOTHING
                RETURNING alert_key
                """,
                (
                    key,
                    market,
                    parent_asin,
                    review_date,
                    first_star,
                    content_key,
                    fingerprint,
                    name,
                    role,
                    name == MISSING_RECIPIENT,
                    note,
                ),
            ).fetchone()
            if inserted:
                stats["alerts_inserted"] += 1
            else:
                stats["alerts_existing"] += 1
    if not dry_run:
        connection.commit()
    return stats


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "--marketplace", choices=("US", "UK", "ALL"), default="ALL",
        help="只处理指定站点；默认全部",
    )
    parser.add_argument("--dry-run", action="store_true", help="只读预演，不写任何表")
    return parser


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    args = parser.parse_args()
    marketplace = None if args.marketplace == "ALL" else args.marketplace
    with database_connection(profile="sync") as connection:
        result = generate_alerts(
            connection, marketplace=marketplace, dry_run=args.dry_run
        )
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
