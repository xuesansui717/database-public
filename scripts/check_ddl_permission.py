#!/usr/bin/env python3
"""检查 sync profile 是否有 DDL 权限"""

from check_connection import database_connection


def check_ddl_permissions():
    with database_connection(profile='sync') as conn:
        print("=" * 80)
        print("检查 DDL 权限")
        print("=" * 80)

        # 当前用户
        current_user = conn.execute("SELECT current_user").fetchone()[0]
        print(f"\n当前用户: {current_user}")

        # 检查是否有创建表的权限
        print("\n检查权限:")

        # 查看用户角色
        roles = conn.execute("""
            SELECT r.rolname
            FROM pg_roles r
            JOIN pg_auth_members m ON r.oid = m.roleid
            WHERE m.member = (SELECT oid FROM pg_roles WHERE rolname = current_user)
        """).fetchall()

        if roles:
            print(f"  继承的角色: {', '.join([r[0] for r in roles])}")
        else:
            print(f"  继承的角色: 无")

        # 检查对 mdm 和 stg schema 的权限
        for schema in ['mdm', 'stg']:
            result = conn.execute("""
                SELECT
                    has_schema_privilege(current_user, %s, 'CREATE') as can_create,
                    has_schema_privilege(current_user, %s, 'USAGE') as can_use
            """, (schema, schema)).fetchone()

            print(f"\n  Schema {schema}:")
            print(f"    CREATE 权限: {'✅ 有' if result[0] else '❌ 无'}")
            print(f"    USAGE 权限: {'✅ 有' if result[1] else '❌ 无'}")

        # 尝试查看可切换的角色
        print("\n可切换的角色:")
        settable_roles = conn.execute("""
            SELECT rolname
            FROM pg_roles
            WHERE pg_has_role(current_user, oid, 'member')
              AND rolname != current_user
        """).fetchall()

        if settable_roles:
            for role in settable_roles:
                print(f"  - {role[0]}")
        else:
            print("  无可切换的角色")

        # 尝试切换到 rw_admin
        if any(r[0] == 'rw_admin' for r in settable_roles):
            print("\n尝试切换到 rw_admin:")
            try:
                conn.execute("SET ROLE rw_admin")
                print("  ✅ 成功切换到 rw_admin")

                # 再次检查权限
                for schema in ['mdm', 'stg']:
                    result = conn.execute("""
                        SELECT has_schema_privilege(current_user, %s, 'CREATE')
                    """, (schema,)).fetchone()[0]
                    print(f"    {schema} CREATE 权限: {'✅ 有' if result else '❌ 无'}")

                conn.execute("RESET ROLE")
                return 'can_switch_to_admin'
            except Exception as e:
                print(f"  ❌ 切换失败: {e}")
                return 'no_ddl_permission'
        else:
            return 'no_ddl_permission'


if __name__ == "__main__":
    result = check_ddl_permissions()
    print(f"\n结论: {result}")
