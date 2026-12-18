from __future__ import annotations

from psycopg import sql

from check_connection import database_connection


VIEWS = (
    "商品Listing总览",
    "未配对Listing异常",
    "商品映射日报",
    "销售日报",
    "FBA货件列表",
    "FBA货件MSKU明细",
    "FBA货件商品明细",
)


def main() -> None:
    with database_connection(profile="metabase") as connection:
        current_user = connection.execute("SELECT current_user").fetchone()[0]
        print(f"Read-only user: {current_user}")

        for view_name in VIEWS:
            row_count = connection.execute(
                sql.SQL("SELECT count(*) FROM {}.{}").format(
                    sql.Identifier("ads_cn"),
                    sql.Identifier(view_name),
                )
            ).fetchone()[0]
            columns = connection.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'ads_cn'
                  AND table_name = %s
                ORDER BY ordinal_position
                """,
                (view_name,),
            ).fetchall()
            column_names = ", ".join(row[0] for row in columns)
            print(f"{view_name}: rows={row_count}; columns={column_names}")


if __name__ == "__main__":
    main()
