"""SQL 只读校验器测试（mcp_query_server）。

只测应用层校验与解析逻辑，不连数据库。
"""
from __future__ import annotations

import unittest

from sql_guard import SqlRejected, json_safe, render_rows, validate_readonly_sql


class AllowTestCase(unittest.TestCase):
    """应放行的只读查询。"""

    def test_plain_select(self) -> None:
        validate_readonly_sql("select 1")

    def test_select_from_view_with_limit(self) -> None:
        validate_readonly_sql(
            'select * from ads_cn."销售日报" where 日期 >= \'2026-12-01\' limit 100'
        )

    def test_case_insensitive_upper(self) -> None:
        validate_readonly_sql("SELECT count(*) FROM ads.sales_daily")

    def test_trailing_semicolon_allowed(self) -> None:
        validate_readonly_sql("select 1;")

    def test_leading_parenthesized_select(self) -> None:
        validate_readonly_sql("(select 1) union all (select 2)")

    def test_with_cte(self) -> None:
        validate_readonly_sql(
            "with t as (select 店铺, count(*) n from ads_cn.\"销售日报\" group by 1) "
            "select * from t order by n desc limit 20"
        )

    def test_explain(self) -> None:
        validate_readonly_sql("explain select * from ads.sales_daily")

    def test_explain_analyze_allowed(self) -> None:
        # EXPLAIN ANALYZE 会真执行查询，但只读事务下安全；不允许会被误伤
        validate_readonly_sql("explain analyze select count(*) from ads.sales_daily")

    def test_keywords_inside_string_literal_ignored(self) -> None:
        validate_readonly_sql("select * from t where 品类 = 'UPDATE ME' and x = 'delete'")

    def test_keywords_inside_comment_ignored(self) -> None:
        validate_readonly_sql(
            "-- insert into meta.sync_run 应该被忽略\n"
            "/* drop table ads.sales_daily; */\n"
            "select 1"
        )

    def test_keywords_inside_quoted_identifier_ignored(self) -> None:
        # 列名叫 "update"（引号标识符是名字不是关键字）
        validate_readonly_sql('select "update" from ads.sales_daily limit 1')

    def test_dollar_quoted_string_ignored(self) -> None:
        validate_readonly_sql("select 'insert into x values (1)'::text as s")

    def test_escape_string_ignored(self) -> None:
        validate_readonly_sql("select E'\\'' as s, 1")

    def test_multiline_query(self) -> None:
        validate_readonly_sql(
            "select 币种, sum(销售额)\n"
            "from ads_cn.\"销售日报\"\n"
            "where 日期 >= '2026-12-01'\n"
            "group by 币种\n"
            "limit 10;"
        )

    def test_numeric_functions_allowed(self) -> None:
        validate_readonly_sql(
            "select 店铺, round(avg(销售额)::numeric, 2) from ads_cn.\"销售日报\" "
            "group by 店铺 limit 5"
        )


class RejectTestCase(unittest.TestCase):
    """必须拒绝的语句，每类给清晰错误信息。"""

    def _assert_rejected(self, sql: str, needle: str | None = None) -> None:
        with self.assertRaises(SqlRejected) as ctx:
            validate_readonly_sql(sql)
        if needle:
            self.assertIn(needle, str(ctx.exception))

    def test_empty(self) -> None:
        self._assert_rejected("", "为空")
        self._assert_rejected("   \n  ", "为空")
        self._assert_rejected("-- 只有注释\n", "为空")

    def test_multi_statement(self) -> None:
        self._assert_rejected("select 1; select 2", "多条语句")

    def test_second_statement_hidden_in_second_line(self) -> None:
        self._assert_rejected(
            "select 1;\nupdate t set x = 1", "多条语句"
        )

    def test_insert(self) -> None:
        self._assert_rejected("insert into ads.sales_daily values (1)", "INSERT")

    def test_update(self) -> None:
        self._assert_rejected("update ads.sales_daily set x = 1", "UPDATE")

    def test_delete(self) -> None:
        self._assert_rejected("delete from ads.sales_daily", "DELETE")

    def test_truncate(self) -> None:
        self._assert_rejected("truncate table ads.sales_daily", "TRUNCATE")

    def test_drop(self) -> None:
        self._assert_rejected("drop view ads_cn.\"销售日报\"", "DROP")

    def test_create(self) -> None:
        self._assert_rejected("create table t (i int)", "CREATE")

    def test_alter(self) -> None:
        self._assert_rejected("alter table t add column j int", "ALTER")

    def test_grant(self) -> None:
        self._assert_rejected("grant select on ads.sales_daily to someone", "GRANT")

    def test_copy(self) -> None:
        self._assert_rejected("copy ads.sales_daily to stdout", "COPY")

    def test_set(self) -> None:
        self._assert_rejected("set statement_timeout = 0", "SET")

    def test_call(self) -> None:
        self._assert_rejected("call meta.purge_ods_resource()", "CALL")

    def test_do_block(self) -> None:
        self._assert_rejected("do $$ begin perform 1; end $$;", "DO")

    def test_vacuum(self) -> None:
        self._assert_rejected("vacuum analyze ads.sales_daily", "VACUUM")

    def test_select_into_rejected(self) -> None:
        # SELECT ... INTO 会建表
        self._assert_rejected("select * into new_t from ads.sales_daily", "INTO")

    def test_select_for_update_rejected(self) -> None:
        self._assert_rejected(
            "select * from ads.sales_daily limit 1 for update", "UPDATE"
        )

    def test_cte_hiding_insert(self) -> None:
        # WITH 里夹 INSERT 是写操作，全文扫描必须抓住
        self._assert_rejected(
            "with w as (insert into ads.sales_daily values (1) returning *) "
            "select * from w",
            "INSERT",
        )

    def test_cte_hiding_delete(self) -> None:
        self._assert_rejected(
            "with d as (delete from ads.sales_daily returning *) select * from d",
            "DELETE",
        )

    def test_write_keyword_inside_string_is_still_not_enough(self) -> None:
        # 字面量里的关键字不算，但真关键字仍要拒绝：两个条件叠加测试
        self._assert_rejected(
            "select 'create table fake (i int)'::text; drop table real_t",
            "多条语句",
        )

    def test_leading_keyword_disallowed(self) -> None:
        self._assert_rejected("values (1)", "起始关键字")

    def test_semicolon_inside_string_not_a_splitter(self) -> None:
        # 字符串里的分号不是语句分隔符：单条语句应放行
        validate_readonly_sql("select 'a;b' as s")

    def test_block_comment_only_statement(self) -> None:
        self._assert_rejected("/* select 1 */", "为空")

    def test_carriage_return_comment_cannot_hide_second_statement(self) -> None:
        # P1-1 回归：PostgreSQL 行注释在 \r 处结束，扫描器必须同样认 \r
        self._assert_rejected("select 1 -- c\r; select 2", "多条语句")
        self._assert_rejected(
            "select 1 -- c\r; set statement_timeout='0'", "多条语句"
        )

    def test_carriage_return_comment_exposes_following_keywords(self) -> None:
        # 没有分号时 \r 之后仍是同一条语句，关键字扫描必须看得见
        self._assert_rejected(
            "select 1 -- c\rdrop table ads.sales_daily", "DROP"
        )

    def test_crlf_and_trailing_cr_comments_allowed(self) -> None:
        # 合法的注释写法不能被误伤
        validate_readonly_sql("select 1 -- c\r\nlimit 0")
        validate_readonly_sql("select 1 -- c\r")
        validate_readonly_sql("select 1 -- c\r\n")


class JsonSafeTestCase(unittest.TestCase):
    def test_decimal_becomes_string(self) -> None:
        from decimal import Decimal

        self.assertEqual(json_safe(Decimal("12.340")), "12.340")

    def test_datetime_becomes_iso(self) -> None:
        from datetime import datetime

        value = datetime(2026, 12, 11, 8, 30, 5)
        self.assertEqual(json_safe(value), "2026-12-11T08:30:05")

    def test_bytes_become_placeholder(self) -> None:
        self.assertEqual(json_safe(b"\x00\x01"), "<binary 2 bytes>")

    def test_none_and_primitives_passthrough(self) -> None:
        self.assertIsNone(json_safe(None))
        self.assertEqual(json_safe(3), 3)
        self.assertEqual(json_safe("x"), "x")
        self.assertTrue(json_safe(True))

    def test_nested_structures(self) -> None:
        from decimal import Decimal
        from datetime import date

        value = {"a": Decimal("1.5"), "b": [date(2026, 1, 1)], "c": None}
        self.assertEqual(
            json_safe(value), {"a": "1.5", "b": ["2026-01-01"], "c": None}
        )


class _FakeCursor:
    """fetchmany 驱动的假游标，用于截断逻辑测试。"""

    def __init__(self, rows: list[tuple]) -> None:
        self._rows = list(rows)

    def fetchmany(self, size: int) -> list[tuple]:
        taken = self._rows[:size]
        self._rows = self._rows[size:]
        return taken


class RenderRowsTestCase(unittest.TestCase):
    def test_under_cap_not_truncated(self) -> None:
        rows = [(i, f"r{i}") for i in range(10)]
        result = render_rows(["id", "name"], rows, row_cap=50)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["row_count"], 10)
        self.assertNotIn("notice", result)

    def test_row_cap_truncates_with_notice(self) -> None:
        rows = [(i,) for i in range(11)]
        result = render_rows(["id"], rows, row_cap=10)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["row_count"], 10)
        self.assertIn("10", result["notice"])
        self.assertIn("LIMIT", result["notice"])

    def test_fetch_capped_rows_detects_extra_row(self) -> None:
        from sql_guard import fetch_capped_rows

        cursor = _FakeCursor([(i,) for i in range(12)])
        rows, truncated = fetch_capped_rows(cursor, 10)
        self.assertTrue(truncated)
        self.assertEqual(len(rows), 10)

        cursor = _FakeCursor([(i,) for i in range(10)])
        rows, truncated = fetch_capped_rows(cursor, 10)
        self.assertFalse(truncated)
        self.assertEqual(len(rows), 10)

    def test_char_cap_truncates(self) -> None:
        rows = [(f"x" * 1000,) for _ in range(10)]
        result = render_rows(["wide"], rows, row_cap=100, max_chars=3000)
        self.assertTrue(result["truncated"])
        self.assertLess(result["row_count"], 10)
        self.assertIn("字符上限", result["notice"])

    def test_single_huge_cell_is_truncated(self) -> None:
        # P2-1：单行 30 万字符不能原样返回（总字符上限对第一行不生效）
        result = render_rows(
            ["v"], [("x" * 300_000,)], row_cap=10, max_chars=10_000_000
        )
        self.assertTrue(result["truncated"])
        self.assertEqual(result["row_count"], 1)
        cell = result["rows"][0][0]
        self.assertLess(len(cell), 9_000)
        self.assertIn("单元格已截断", cell)
        self.assertIn("字符上限", result["notice"])

    def test_rows_truncated_flag_adds_notice(self) -> None:
        # P1-3：调用方已丢弃第 cap+1 行时（rows 里只剩 cap 行）也要有说明
        rows = [(i,) for i in range(5)]
        result = render_rows(["id"], rows, row_cap=5, rows_truncated=True)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["row_count"], 5)
        self.assertIn("行上限", result["notice"])

    def test_default_cap_matches_config(self) -> None:
        from sql_guard import DEFAULT_ROW_CAP

        self.assertEqual(DEFAULT_ROW_CAP, 500)


class ParseTableNameTestCase(unittest.TestCase):
    def test_qualified_plain(self) -> None:
        from warehouse import parse_table_name

        self.assertEqual(parse_table_name("ads.sales_daily"), ("ads", "sales_daily"))

    def test_qualified_chinese_quoted(self) -> None:
        from warehouse import parse_table_name

        self.assertEqual(
            parse_table_name('ads_cn."销售日报"'), ("ads_cn", "销售日报")
        )

    def test_both_quoted(self) -> None:
        from warehouse import parse_table_name

        self.assertEqual(parse_table_name('"业务"."数据更新状态"'), ("业务", "数据更新状态"))

    def test_chinese_name_with_ascii_inside_full_width_parens(self) -> None:
        from warehouse import parse_table_name

        self.assertEqual(
            parse_table_name('业务."业务报告（父ASIN）"'), ("业务", "业务报告（父ASIN）")
        )

    def test_bare_name(self) -> None:
        from warehouse import parse_table_name

        self.assertEqual(parse_table_name("销售日报"), (None, "销售日报"))

    def test_bare_quoted(self) -> None:
        from warehouse import parse_table_name

        self.assertEqual(parse_table_name('"销售日报"'), (None, "销售日报"))

    def test_whitespace_tolerated(self) -> None:
        from warehouse import parse_table_name

        self.assertEqual(parse_table_name("  ads.sales_daily "), ("ads", "sales_daily"))

    def test_escaped_quotes_in_name(self) -> None:
        from warehouse import parse_table_name

        self.assertEqual(parse_table_name('ads."we""ird"'), ("ads", 'we"ird'))

    def test_disallowed_schema_returned_verbatim(self) -> None:
        from warehouse import parse_table_name

        schema, name = parse_table_name("dwd.fact_sales_order_item")
        self.assertEqual((schema, name), ("dwd", "fact_sales_order_item"))

    def test_empty_raises(self) -> None:
        from warehouse import parse_table_name, QueryError

        with self.assertRaises(QueryError):
            parse_table_name("")

    def test_dot_only_raises(self) -> None:
        from warehouse import parse_table_name, QueryError

        with self.assertRaises(QueryError):
            parse_table_name("ads.")


if __name__ == "__main__":
    unittest.main()
