#!/usr/bin/env python3
"""把自建看板登记进 BI 门户的权限表（幂等，默认只预演）。

背景：``app.bi_portal_dashboard.metabase_dashboard_id`` 是
``integer NOT NULL CHECK (> 0)``，而自建看板（采购履约）根本不经过 Metabase。
本脚本按评审结论使用**哨兵 ID 900001** 占位：门户对自建看板走
``/dashboard/purchase-fulfillment`` 原生长路径，永远不会拿这个 ID 去请求 Metabase。
将来若给该列加 ``render_mode`` / 允许为空，删掉哨兵即可（见运行手册）。

做的事（一个事务内）：
1. upsert ``app.bi_portal_dashboard``（代码、标题、描述、显示顺序、启用）；
2. 重建 ``app.bi_portal_role_dashboard``（只保留 --roles 指定的角色）；
3. 写 ``app.bi_portal_audit_log``（before/after 快照）。

用法::

    python scripts/register_bi_portal_dashboard.py                # 预演，不写库
    python scripts/register_bi_portal_dashboard.py --execute      # 真正登记
    python scripts/register_bi_portal_dashboard.py --roles business_viewer,operations --execute

预演也会读库（看清当前状态与受影响人数），但不开写事务；连不上库时只打印计划。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from bi_bridge.database import connection  # noqa: E402
from bi_bridge.domain_registry import find_domain  # noqa: E402


DASHBOARD_CODE = "purchase-fulfillment"
# 自建看板没有 Metabase 看板 ID；该列 NOT NULL 且 >0，用哨兵占位（不会真的去请求）。
NATIVE_METABASE_ID = 900001
DEFAULT_ROLES = ("business_viewer", "operations", "analyst")
DISPLAY_ORDER = 10
ACTOR = "system:register-bi-portal-dashboard"


def build_plan(
    *,
    code: str,
    title: str,
    description: str,
    metabase_id: int,
    roles: Sequence[str],
) -> dict[str, Any]:
    return {
        "dashboard_code": code,
        "title": title,
        "description": description,
        "metabase_dashboard_id": metabase_id,
        "display_order": DISPLAY_ORDER,
        "roles": tuple(roles),
        "actor": ACTOR,
    }


def _snapshot(database: psycopg.Connection, plan: dict[str, Any]) -> dict[str, Any]:
    row = database.execute(
        """
        SELECT title, COALESCE(description, ''), metabase_dashboard_id,
               display_order, is_enabled
        FROM app.bi_portal_dashboard
        WHERE dashboard_code = %s
        """,
        (plan["dashboard_code"],),
    ).fetchone()
    roles = [
        item[0]
        for item in database.execute(
            """
            SELECT role_code FROM app.bi_portal_role_dashboard
            WHERE dashboard_code = %s ORDER BY role_code
            """,
            (plan["dashboard_code"],),
        ).fetchall()
    ]
    return {
        "exists": row is not None,
        "title": row[0] if row else None,
        "description": row[1] if row else None,
        "metabase_dashboard_id": row[2] if row else None,
        "display_order": row[3] if row else None,
        "is_enabled": row[4] if row else None,
        "roles": roles,
    }


def _known_roles(database: psycopg.Connection) -> list[str]:
    return [
        item[0]
        for item in database.execute(
            "SELECT role_code FROM app.bi_portal_role ORDER BY role_code"
        ).fetchall()
    ]


def _affected_users(database: psycopg.Connection, roles: Sequence[str]) -> int:
    if not roles:
        return 0
    return int(
        database.execute(
            """
            SELECT count(DISTINCT u.open_id)
            FROM app.bi_portal_user u
            JOIN app.bi_portal_user_role ur USING (open_id)
            WHERE u.status = 'active' AND ur.role_code = ANY(%s)
            """,
            (list(roles),),
        ).fetchone()[0]
    )


def apply(database: psycopg.Connection, plan: dict[str, Any]) -> None:
    before = _snapshot(database, plan)
    with database.transaction():
        database.execute(
            """
            INSERT INTO app.bi_portal_dashboard (
                dashboard_code, title, description,
                metabase_dashboard_id, display_order, is_enabled
            )
            VALUES (%s, %s, %s, %s, %s, true)
            ON CONFLICT (dashboard_code) DO UPDATE
            SET title = EXCLUDED.title,
                description = EXCLUDED.description,
                metabase_dashboard_id = EXCLUDED.metabase_dashboard_id,
                display_order = EXCLUDED.display_order,
                is_enabled = true,
                updated_at = now()
            """,
            (
                plan["dashboard_code"],
                plan["title"],
                plan["description"],
                plan["metabase_dashboard_id"],
                plan["display_order"],
            ),
        )
        database.execute(
            "DELETE FROM app.bi_portal_role_dashboard WHERE dashboard_code = %s",
            (plan["dashboard_code"],),
        )
        for role in plan["roles"]:
            database.execute(
                """
                INSERT INTO app.bi_portal_role_dashboard (role_code, dashboard_code)
                SELECT role_code, %s FROM app.bi_portal_role WHERE role_code = %s
                ON CONFLICT DO NOTHING
                """,
                (plan["dashboard_code"], role),
            )
        after = {
            "title": plan["title"],
            "description": plan["description"],
            "metabase_dashboard_id": plan["metabase_dashboard_id"],
            "display_order": plan["display_order"],
            "roles": sorted(plan["roles"]),
        }
        database.execute(
            """
            INSERT INTO app.bi_portal_audit_log (
                actor_open_id, action, target_type, target_id,
                before_value, after_value
            )
            VALUES (%s, 'register_native_dashboard', 'dashboard', %s, %s, %s)
            """,
            (
                plan["actor"],
                plan["dashboard_code"],
                psycopg.types.json.Jsonb(before),
                psycopg.types.json.Jsonb(after),
            ),
        )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="登记自建看板到 BI 门户权限表（幂等）")
    parser.add_argument("--code", default=DASHBOARD_CODE, help="看板代码（默认采购履约）")
    parser.add_argument("--title", default="", help="看板标题（默认取域注册表）")
    parser.add_argument("--description", default="", help="看板描述（默认取域注册表）")
    parser.add_argument(
        "--roles",
        default=",".join(DEFAULT_ROLES),
        help=f"可见角色，逗号分隔（默认 {','.join(DEFAULT_ROLES)}）",
    )
    parser.add_argument(
        "--metabase-id",
        type=int,
        default=NATIVE_METABASE_ID,
        help=f"占位用的 Metabase 看板 ID（默认哨兵 {NATIVE_METABASE_ID}）",
    )
    parser.add_argument("--execute", action="store_true", help="真正写库；不加只预演")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    domain = find_domain(args.code)
    if domain is None:
        print(f"未知看板代码：{args.code}（域注册表里没有）", file=sys.stderr)
        return 2
    if not domain.online:
        print(f"看板 {args.code} 在域注册表里还没上线，拒绝登记", file=sys.stderr)
        return 2

    roles = tuple(item.strip() for item in args.roles.split(",") if item.strip())
    if not roles:
        print("至少指定一个角色", file=sys.stderr)
        return 2

    plan = build_plan(
        code=args.code,
        title=args.title or domain.title,
        description=args.description or domain.description,
        metabase_id=args.metabase_id,
        roles=roles,
    )

    print(f"看板：{plan['dashboard_code']} / {plan['title']}")
    print(f"角色：{', '.join(plan['roles'])}")
    print(f"占位 Metabase ID：{plan['metabase_dashboard_id']}（自建看板不使用）")

    try:
        with connection() as database:
            known = _known_roles(database)
            unknown = [role for role in plan["roles"] if role not in known]
            if unknown:
                print(
                    f"角色不存在：{', '.join(unknown)}；库内可用：{', '.join(known)}",
                    file=sys.stderr,
                )
                return 2
            before = _snapshot(database, plan)
            affected = _affected_users(database, plan["roles"])
            print(f"当前状态：{before}")
            print(f"登记后预计 {affected} 名已启用员工可见该看板")
            if not args.execute:
                print("预演结束，未写库。加 --execute 真正登记。")
                return 0
            apply(database, plan)
            after = _snapshot(database, plan)
    except psycopg.OperationalError as error:
        print(f"连接数据库失败：{' '.join(str(error).split())[:200]}", file=sys.stderr)
        if not args.execute:
            print("（预演未写库）")
        return 3

    print(f"登记完成：{after}")
    print("门户里已启用且拥有上述角色的员工，重新打开应用即可看到入口。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
