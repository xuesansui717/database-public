from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

import psycopg

from .feishu import FeishuUser


def _setting(primary: str, fallback: str, default: str = "") -> str:
    return os.getenv(primary) or os.getenv(fallback) or default


@contextmanager
def connection() -> Iterator[psycopg.Connection]:
    with psycopg.connect(
        host=_setting("RDS_HOST", "PGHOST"),
        port=int(_setting("RDS_PORT", "PGPORT", "5432")),
        dbname=_setting("RDS_DATABASE", "PGDATABASE"),
        user=os.getenv("RDS_APP_USER", "rw_app"),
        password=os.getenv("PWD_RW_APP", ""),
        sslmode=_setting("RDS_SSLMODE", "PGSSLMODE", "prefer"),
        connect_timeout=10,
    ) as database:
        yield database


def upsert_user(user: FeishuUser, *, is_admin: bool) -> dict[str, object]:
    with connection() as database:
        row = database.execute(
            """
            INSERT INTO app.bi_portal_user (
                open_id, union_id, name, email, avatar_url,
                status, is_admin
            )
            VALUES (
                %(open_id)s, NULLIF(%(union_id)s, ''),
                %(name)s, NULLIF(%(email)s, ''),
                NULLIF(%(avatar_url)s, ''),
                CASE WHEN %(is_admin)s THEN 'active' ELSE 'pending' END,
                %(is_admin)s
            )
            ON CONFLICT (open_id) DO UPDATE
            SET union_id = COALESCE(NULLIF(EXCLUDED.union_id, ''),
                                    app.bi_portal_user.union_id),
                name = EXCLUDED.name,
                email = COALESCE(NULLIF(EXCLUDED.email, ''),
                                 app.bi_portal_user.email),
                avatar_url = COALESCE(NULLIF(EXCLUDED.avatar_url, ''),
                                      app.bi_portal_user.avatar_url),
                is_admin = app.bi_portal_user.is_admin OR EXCLUDED.is_admin,
                status = CASE
                    WHEN app.bi_portal_user.is_admin OR EXCLUDED.is_admin
                    THEN 'active'
                    ELSE app.bi_portal_user.status
                END,
                last_seen_at = now(),
                updated_at = now()
            RETURNING open_id, name, email, status, is_admin
            """,
            {
                "open_id": user.open_id,
                "union_id": user.union_id,
                "name": user.name or user.open_id,
                "email": user.email,
                "avatar_url": user.avatar_url,
                "is_admin": is_admin,
            },
        ).fetchone()
    return {
        "open_id": row[0],
        "name": row[1],
        "email": row[2] or "",
        "status": row[3],
        "is_admin": row[4],
    }


def get_user(open_id: str) -> dict[str, object] | None:
    with connection() as database:
        row = database.execute(
            """
            SELECT open_id, name, COALESCE(email, ''), status, is_admin,
                   metabase_user_id, COALESCE(metabase_email, '')
            FROM app.bi_portal_user
            WHERE open_id = %s
            """,
            (open_id,),
        ).fetchone()
    if not row:
        return None
    return dict(
        zip(
            (
                "open_id", "name", "email", "status", "is_admin",
                "metabase_user_id", "metabase_email",
            ),
            row,
            strict=True,
        )
    )


def list_user_dashboards(open_id: str) -> list[dict[str, object]]:
    with connection() as database:
        rows = database.execute(
            """
            SELECT DISTINCT d.dashboard_code, d.title,
                   COALESCE(d.description, ''), d.metabase_dashboard_id,
                   d.locked_params, d.display_order
            FROM app.bi_portal_user_role ur
            JOIN app.bi_portal_role_dashboard rd USING (role_code)
            JOIN app.bi_portal_dashboard d USING (dashboard_code)
            WHERE ur.open_id = %s AND d.is_enabled
            ORDER BY d.display_order, d.title
            """,
            (open_id,),
        ).fetchall()
    keys = (
        "dashboard_code", "title", "description",
        "metabase_dashboard_id", "locked_params", "display_order",
    )
    return [dict(zip(keys, row, strict=True)) for row in rows]


def get_allowed_dashboard(
    open_id: str, dashboard_code: str
) -> dict[str, object] | None:
    return next(
        (
            item
            for item in list_user_dashboards(open_id)
            if item["dashboard_code"] == dashboard_code
        ),
        None,
    )


def user_has_role(open_id: str, role_code: str) -> bool:
    with connection() as database:
        return bool(
            database.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM app.bi_portal_user_role
                    WHERE open_id = %s AND role_code = %s
                )
                """,
                (open_id, role_code),
            ).fetchone()[0]
        )


def save_metabase_mapping(
    open_id: str,
    *,
    metabase_user_id: int,
    metabase_email: str,
) -> None:
    with connection() as database:
        database.execute(
            """
            UPDATE app.bi_portal_user
            SET metabase_user_id = %s,
                metabase_email = %s,
                metabase_provisioned_at = COALESCE(
                    metabase_provisioned_at, now()
                ),
                updated_at = now()
            WHERE open_id = %s
            """,
            (metabase_user_id, metabase_email, open_id),
        )


def admin_snapshot() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    with connection() as database:
        users = database.execute(
            """
            SELECT u.open_id, u.name, COALESCE(u.email, ''), u.status,
                   u.is_admin,
                   COALESCE(array_agg(ur.role_code ORDER BY ur.role_code)
                       FILTER (WHERE ur.role_code IS NOT NULL), '{}')
            FROM app.bi_portal_user u
            LEFT JOIN app.bi_portal_user_role ur USING (open_id)
            GROUP BY u.open_id
            ORDER BY u.last_seen_at DESC
            """
        ).fetchall()
        roles = database.execute(
            """
            SELECT role_code, role_name, COALESCE(description, '')
            FROM app.bi_portal_role ORDER BY role_name
            """
        ).fetchall()
    user_keys = ("open_id", "name", "email", "status", "is_admin", "roles")
    role_keys = ("role_code", "role_name", "description")
    return (
        [dict(zip(user_keys, row, strict=True)) for row in users],
        [dict(zip(role_keys, row, strict=True)) for row in roles],
    )


def update_user_access(
    *,
    actor_open_id: str,
    target_open_id: str,
    status: str,
    roles: tuple[str, ...],
) -> None:
    if status not in {"pending", "active", "disabled"}:
        raise ValueError("非法用户状态")
    with connection() as database:
        before = database.execute(
            """
            SELECT jsonb_build_object(
                'status', u.status,
                'roles', COALESCE(
                    (SELECT jsonb_agg(role_code ORDER BY role_code)
                     FROM app.bi_portal_user_role
                     WHERE open_id = u.open_id),
                    '[]'::jsonb
                )
            )
            FROM app.bi_portal_user u WHERE open_id = %s
            FOR UPDATE
            """,
            (target_open_id,),
        ).fetchone()
        if not before:
            raise ValueError("目标用户不存在")
        database.execute(
            """
            UPDATE app.bi_portal_user
            SET status = %s, updated_at = now()
            WHERE open_id = %s AND NOT is_admin
            """,
            (status, target_open_id),
        )
        database.execute(
            "DELETE FROM app.bi_portal_user_role WHERE open_id = %s",
            (target_open_id,),
        )
        for role in roles:
            database.execute(
                """
                INSERT INTO app.bi_portal_user_role (
                    open_id, role_code, granted_by
                )
                SELECT %s, role_code, %s
                FROM app.bi_portal_role WHERE role_code = %s
                ON CONFLICT DO NOTHING
                """,
                (target_open_id, actor_open_id, role),
            )
        after = {"status": status, "roles": sorted(roles)}
        database.execute(
            """
            INSERT INTO app.bi_portal_audit_log (
                actor_open_id, action, target_type, target_id,
                before_value, after_value
            )
            VALUES (%s, 'update_access', 'user', %s, %s, %s)
            """,
            (
                actor_open_id,
                target_open_id,
                psycopg.types.json.Jsonb(before[0]),
                psycopg.types.json.Jsonb(after),
            ),
        )


def upsert_dashboard(
    *,
    actor_open_id: str,
    dashboard_code: str,
    title: str,
    metabase_dashboard_id: int,
    roles: tuple[str, ...],
) -> None:
    if not dashboard_code or not dashboard_code.replace("-", "").replace("_", "").isalnum():
        raise ValueError("看板代码只能包含字母、数字、下划线和短横线")
    if metabase_dashboard_id <= 0:
        raise ValueError("Metabase看板ID必须大于0")
    with connection() as database:
        database.execute(
            """
            INSERT INTO app.bi_portal_dashboard (
                dashboard_code, title, metabase_dashboard_id
            )
            VALUES (%s, %s, %s)
            ON CONFLICT (dashboard_code) DO UPDATE
            SET title = EXCLUDED.title,
                metabase_dashboard_id = EXCLUDED.metabase_dashboard_id,
                is_enabled = true,
                updated_at = now()
            """,
            (dashboard_code, title, metabase_dashboard_id),
        )
        database.execute(
            """
            DELETE FROM app.bi_portal_role_dashboard
            WHERE dashboard_code = %s
            """,
            (dashboard_code,),
        )
        for role in roles:
            database.execute(
                """
                INSERT INTO app.bi_portal_role_dashboard (
                    role_code, dashboard_code
                )
                SELECT role_code, %s
                FROM app.bi_portal_role WHERE role_code = %s
                ON CONFLICT DO NOTHING
                """,
                (dashboard_code, role),
            )
        database.execute(
            """
            INSERT INTO app.bi_portal_audit_log (
                actor_open_id, action, target_type, target_id, after_value
            )
            VALUES (
                %s, 'upsert_dashboard', 'dashboard', %s,
                jsonb_build_object(
                    'title', %s, 'metabase_dashboard_id', %s,
                    'roles', %s::jsonb
                )
            )
            """,
            (
                actor_open_id,
                dashboard_code,
                title,
                metabase_dashboard_id,
                psycopg.types.json.Jsonb(sorted(roles)),
            ),
        )
