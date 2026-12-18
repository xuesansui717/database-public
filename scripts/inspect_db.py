from __future__ import annotations

from check_connection import database_connection


SCHEMAS = ("meta", "ods", "stg", "mdm", "dwd", "dws", "ads", "ads_cn")


def main() -> None:
    with database_connection() as connection:
        schemas = connection.execute(
            """
            SELECT schema_name
            FROM information_schema.schemata
            WHERE schema_name = ANY(%s)
            ORDER BY schema_name
            """,
            (list(SCHEMAS),),
        ).fetchall()

        tables = connection.execute(
            """
            SELECT
                n.nspname AS schema_name,
                c.relname AS table_name,
                c.reltuples::bigint AS estimated_rows
            FROM pg_class AS c
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = ANY(%s)
              AND c.relkind IN ('r', 'p', 'v', 'm')
            ORDER BY n.nspname, c.relname
            """,
            (list(SCHEMAS),),
        ).fetchall()

        roles = connection.execute(
            """
            SELECT rolname, rolcanlogin
            FROM pg_roles
            WHERE rolname IN ('rw_sync', 'rw_app', 'ro_metabase', 'ro_ai')
            ORDER BY rolname
            """
        ).fetchall()

        recent_runs = connection.execute(
            """
            SELECT
                job_code,
                status,
                rows_read,
                rows_inserted,
                rows_skipped,
                request_count,
                started_at,
                error_message
            FROM meta.sync_run
            ORDER BY sync_run_id DESC
            LIMIT 10
            """
        ).fetchall() if any(row[0] == "meta" for row in schemas) else []

    print("Schemas:", ", ".join(row[0] for row in schemas) or "none")
    print("Objects:")
    if not tables:
        print("  none")
    for schema_name, table_name, estimated_rows in tables:
        print(f"  {schema_name}.{table_name}: estimated_rows={estimated_rows}")

    print("Service roles:")
    if not roles:
        print("  none")
    for role_name, can_login in roles:
        print(f"  {role_name}: can_login={can_login}")

    print("Recent sync runs:")
    if not recent_runs:
        print("  none")
    for run in recent_runs:
        job_code, status, read, inserted, skipped, requests, started_at, error = run
        print(
            f"  {job_code}: status={status}, rows={read}, new={inserted}, "
            f"duplicates={skipped}, requests={requests}, started_at={started_at}"
        )
        if error:
            print(f"    error={error}")


if __name__ == "__main__":
    main()
