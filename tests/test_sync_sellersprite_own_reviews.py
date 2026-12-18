"""卖家精灵自家父ASIN近期评论补充链路测试（迁移 148 / 2026-12-15）。

锁住的约束：
1. 接口时间参数无效，必须按日期倒序翻页并在本地截断，某页最旧日期早于截止日即停；
2. 去重指纹=sha256(父ASIN+日期+星级+规范化标题+规范化正文)，不依赖不存在的 reviewId；
3. 评论人姓名及个人标识（author/authorLabels/image 等）不落库；
4. 与月报共用 4000/3800/200 月额度守卫，额度不足立即停止并记 partial；
5. dry-run 只读库估算父ASIN数与最坏调用数，不调接口、不写 sync_run；
6. 迁移 148 只新增 stg 表 + ads_cn 中文视图 + 授权 + 任务登记，不改领星评论事实。
"""
from __future__ import annotations

import argparse
import contextlib
import io
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SQL = ROOT / "sql"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import sync_sellersprite_own_reviews as module  # noqa: E402

UTC = timezone.utc


def _ms(value: date) -> int:
    return int(datetime(value.year, value.month, value.day, tzinfo=UTC).timestamp() * 1000)


def _jsonb_obj(value):
    return getattr(value, "obj", value)


class _Cursor:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        if self._row is None:
            return None
        if isinstance(self._row, tuple) and len(self._row) > 0 and isinstance(self._row[0], tuple):
            return self._row[0]
        return self._row

    def fetchall(self):
        if self._row is None:
            return []
        if isinstance(self._row, list):
            return self._row
        if isinstance(self._row, tuple) and self._row and isinstance(self._row[0], tuple):
            return list(self._row)
        return [self._row]


class _DryRunConnection:
    def __init__(self, used: int, candidates: list[tuple[str, int, int]]):
        self.used = used
        self.candidates = candidates

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if "SELECT count(*) FROM meta.sellersprite_call_log" in normalized:
            return _Cursor((self.used,))
        if "WITH parent_sales AS" in normalized:
            if "SELECT count(*) FROM parent_sales" in normalized:
                return _Cursor((len(self.candidates),))
            return _Cursor(self.candidates)
        raise AssertionError(f"unexpected SQL: {normalized[:120]}")

    def commit(self):
        pass

    def rollback(self):
        pass


class _Ctx:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *exc):
        return False


class _UpsertConnection:
    def __init__(self):
        self.inserts: list[tuple] = []
        self.commits = 0

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if normalized.startswith("INSERT INTO stg.sellersprite_own_parent_review"):
            self.inserts.append(params)
        return _Cursor()

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


class _PagedClient:
    def __init__(self, pages: dict[int, dict]):
        self.pages = pages
        self.calls: list[dict] = []

    def call(self, connection, **kwargs):
        self.calls.append(kwargs)
        page = kwargs["arguments"]["page"]
        return self.pages[page]


class _RuntimeConnection:
    """模拟完整 run_sync 用到的少量 SQL。"""

    def __init__(self, *, used: int, candidates: list[tuple[str, int, int]]):
        self.used = used
        self.candidates = candidates
        self.status = None
        self.update_params = None
        self.inserted_runs = 0

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if "SELECT count(*) FROM meta.sellersprite_call_log" in normalized:
            return _Cursor((self.used,))
        if "WITH parent_sales AS" in normalized:
            if "SELECT count(*) FROM parent_sales" in normalized:
                return _Cursor((len(self.candidates),))
            return _Cursor(self.candidates)
        if "FROM meta.source_system AS ss" in normalized:
            return _Cursor((1, 2))
        if normalized.startswith("INSERT INTO meta.sync_run"):
            self.inserted_runs += 1
            return _Cursor((55,))
        if normalized.startswith("UPDATE meta.sync_run"):
            self.status = params[0]
            self.update_params = params
            return _Cursor()
        if normalized.startswith("SELECT status FROM meta.sync_run"):
            return _Cursor((self.status,) if self.status else None)
        raise AssertionError(f"unexpected SQL: {normalized[:120]}")

    def commit(self):
        pass

    def rollback(self):
        pass


class _BudgetRaisingClient:
    def __init__(self, *args, **kwargs):
        pass

    def call(self, connection, **kwargs):
        raise module.BudgetExhausted("本月额度已用尽")


class ParsingAndFingerprintTest(unittest.TestCase):
    def test_fingerprint_normalizes_whitespace_and_is_stable(self) -> None:
        first = module._review_fingerprint(
            "B09GF9RTHX", date(2026, 12, 10), 5, " Great  fit ", "Very\n nice "
        )
        second = module._review_fingerprint(
            "B09GF9RTHX", date(2026, 12, 10), 5, "Great fit", "Very nice"
        )
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)

    def test_fingerprint_changes_with_parent_or_content(self) -> None:
        base = module._review_fingerprint(
            "B09GF9RTHX", date(2026, 12, 10), 5, "Great fit", "Very nice"
        )
        self.assertNotEqual(
            base,
            module._review_fingerprint(
                "B08BJ41FFJ", date(2026, 12, 10), 5, "Great fit", "Very nice"
            ),
        )
        self.assertNotEqual(
            base,
            module._review_fingerprint(
                "B09GF9RTHX", date(2026, 12, 10), 1, "Great fit", "Very nice"
            ),
        )
        self.assertNotEqual(
            base,
            module._review_fingerprint(
                "B09GF9RTHX", date(2026, 12, 10), 5, "Great fit", "Different"
            ),
        )

    def test_safe_review_removes_author_and_personal_identity(self) -> None:
        safe = module._safe_own_review(
            {
                "author": "Alice Example",
                "authorLabels": ["Top contributor"],
                "image": "https://example.test/avatar.jpg",
                "profileUrl": "https://example.test/u/1",
                "title": "Great",
                "content": "Nice product",
                "date": _ms(date(2026, 12, 10)),
                "star": 5,
                "skus": ["Size: M", "Color: Blue"],
                "images": ["https://example.test/p.jpg"],
                "videos": [],
                "likes": 3,
                "verified": True,
                "vine": False,
                "free": False,
                "experience": "ok",
            }
        )
        for forbidden in ("author", "authorLabels", "image", "profileUrl"):
            self.assertNotIn(forbidden, safe)
        self.assertEqual(safe["title"], "Great")
        self.assertEqual(safe["skus"], ["Size: M", "Color: Blue"])

    def test_parse_review_builds_fingerprint_and_labels(self) -> None:
        parsed = module._parse_own_review(
            "B09GF9RTHX",
            {
                "author": "Alice",
                "date": _ms(date(2026, 12, 10)),
                "star": 4,
                "title": "Good",
                "content": "Works",
                "skus": ["Size: 7-8 Years"],
                "verified": 1,
                "likes": "2",
            },
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["review_date"], date(2026, 12, 10))
        self.assertEqual(parsed["star"], 4)
        self.assertEqual(parsed["variant_labels"], ["Size: 7-8 Years"])
        self.assertTrue(parsed["verified"])
        self.assertEqual(parsed["likes"], 2)
        self.assertNotIn("author", parsed["payload"])
        self.assertEqual(parsed["media"], {"images": [], "videos": []})

    def test_parse_review_without_date_returns_none(self) -> None:
        self.assertIsNone(
            module._parse_own_review(
                "B09GF9RTHX", {"author": "Alice", "title": "x", "content": "y"}
            )
        )


class DateWindowAndPagingTest(unittest.TestCase):
    def test_cutoff_default_90_days_and_since(self) -> None:
        today = date(2026, 12, 15)
        self.assertEqual(
            module._cutoff_date(None, None, today=today), date(2026, 9, 16)
        )
        self.assertEqual(
            module._cutoff_date(30, None, today=today), date(2026, 11, 15)
        )
        self.assertEqual(
            module._cutoff_date(None, "2026-10-01", today=today), date(2026, 10, 1)
        )

    def test_should_stop_when_oldest_item_before_cutoff(self) -> None:
        cutoff = date(2026, 12, 1)
        items = [
            {"date": _ms(date(2026, 12, 10))},
            {"date": _ms(date(2026, 11, 30))},
        ]
        self.assertTrue(module._should_stop_paging(items, cutoff, {"hasNextPage": True}))

    def test_should_continue_when_all_items_within_window(self) -> None:
        cutoff = date(2026, 12, 1)
        items = [
            {"date": _ms(date(2026, 12, 10))},
            {"date": _ms(date(2026, 12, 2))},
        ]
        self.assertFalse(
            module._should_stop_paging(items, cutoff, {"hasNextPage": True, "page": 1, "pages": 5})
        )

    def test_uk_boundary_uses_monotonic_utc_watermark_not_local_date(self) -> None:
        cutoff = date(2026, 12, 14)
        # 页尾的真实时间戳 12-13 16:30 UTC -> local_date=12-13（早于 cutoff），
        # 同页还有 12-13 16:00 UTC 上海编码日期型 -> local_date=12-14（窗口起点当天）。
        # 旧 local_date 判据会因 12-13 < 12-14 提前停止；UTC 水位=16:00 恰好等于 bound，不能停。
        self.assertFalse(
            module._should_stop_paging(
                [{"date": int(datetime(2026, 12, 13, 16, 30, tzinfo=UTC).timestamp() * 1000)},
                 {"date": int(datetime(2026, 12, 13, 16, 0, tzinfo=UTC).timestamp() * 1000)}],
                cutoff,
                {"hasNextPage": True, "page": 1, "pages": 3},
                marketplace="UK",
            )
        )
        # 再早一条 12-12 16:00 上海编码（local_date=12-13）才会越过 UK 的 12-13 16:00 水位
        self.assertTrue(
            module._should_stop_paging(
                [{"date": int(datetime(2026, 12, 12, 16, 0, tzinfo=UTC).timestamp() * 1000)}],
                cutoff,
                {"hasNextPage": True, "page": 2, "pages": 3},
                marketplace="UK",
            )
        )

    def test_boundary_date_only_comment_at_cutoff_is_kept_by_upsert(self) -> None:
        cutoff = date(2026, 12, 14)
        connection = _UpsertConnection()
        stats = module.RunStats()
        raw = int(datetime(2026, 12, 13, 16, 0, tzinfo=UTC).timestamp() * 1000)
        module._upsert_own_reviews(
            connection,
            parent_asin="B09GF9RTHX",
            items=[{
                "date": raw,
                "star": 5,
                "title": "Boundary",
                "content": "window start",
            }],
            cutoff=cutoff,
            report_month=date(2026, 12, 1),
            run_id=9,
            marketplace="UK",
        )
        self.assertEqual(len(connection.inserts), 1)
        params = connection.inserts[0]
        # 相对 INSERT 列顺序: local_date 是第18个参数(索引17)
        self.assertEqual(params[17], date(2026, 12, 14))
        self.assertEqual(params[16], "Asia/Shanghai")

    def test_should_stop_on_empty_or_no_next_page(self) -> None:
        cutoff = date(2026, 12, 1)
        self.assertTrue(module._should_stop_paging([], cutoff, {"hasNextPage": True}))
        items = [{"date": _ms(date(2026, 12, 10))}]
        self.assertTrue(module._should_stop_paging(items, cutoff, {"hasNextPage": False}))
        self.assertTrue(
            module._should_stop_paging(items, cutoff, {"hasNextPage": True, "page": 5, "pages": 5})
        )

    def test_pagination_stops_after_page_containing_old_item_and_truncates(self) -> None:
        cutoff = date(2026, 12, 1)
        client = _PagedClient(
            {
                1: {
                    "hasNextPage": True,
                    "page": 1,
                    "pages": 50,
                    "items": [
                        {
                            "author": "Alice",
                            "date": _ms(date(2026, 12, 10)),
                            "star": 5,
                            "title": "Fresh",
                            "content": "In window",
                            "skus": ["Size: M"],
                            "images": ["img"],
                            "videos": [],
                            "likes": 1,
                            "verified": True,
                            "vine": False,
                        },
                        {
                            "author": "Bob",
                            "date": _ms(date(2026, 11, 20)),
                            "star": 1,
                            "title": "Old",
                            "content": "Out of window",
                        },
                    ],
                },
                2: {"hasNextPage": False, "items": []},
            }
        )
        connection = _UpsertConnection()
        stats = module.RunStats()
        details: dict = {}
        module.sync_parent_reviews(
            connection,
            client,
            run_id=7,
            report_month=date(2026, 11, 1),
            parents=[module.ParentCandidate("B09GF9RTHX", 900, 3000)],
            cutoff=cutoff,
            max_pages_per_parent=10,
            stats=stats,
            details=details,
        )
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0]["tool_name"], "review")
        arguments = client.calls[0]["arguments"]
        self.assertEqual(arguments["asin"], "B09GF9RTHX")
        self.assertEqual(arguments["starList"], [1, 2, 3, 4, 5])
        self.assertEqual(arguments["page"], 1)
        self.assertEqual(arguments["size"], 20)
        self.assertNotIn("startTimestamp", arguments)
        self.assertNotIn("endTimestamp", arguments)
        self.assertEqual(len(connection.inserts), 1)
        self.assertEqual(stats.rows_read, 2)
        self.assertEqual(stats.rows_inserted, 1)
        self.assertEqual(stats.rows_skipped, 1)
        params = connection.inserts[0]
        self.assertEqual(params[0], "US")
        self.assertEqual(params[1], "B09GF9RTHX")
        self.assertEqual(params[3], date(2026, 12, 10))
        payload = _jsonb_obj(params[-1])
        self.assertNotIn("author", payload)
        self.assertEqual(_jsonb_obj(params[7]), ["Size: M"])
        self.assertEqual(details["parents"][0]["pages"], 1)

    def test_pagination_continues_until_has_next_page_false(self) -> None:
        cutoff = date(2026, 12, 1)
        page = {
            "items": [
                {
                    "date": _ms(date(2026, 12, 10)),
                    "star": 5,
                    "title": "Fresh",
                    "content": "In window",
                }
            ]
        }
        client = _PagedClient(
            {
                1: {**page, "hasNextPage": True, "page": 1, "pages": 3},
                2: {**page, "hasNextPage": True, "page": 2, "pages": 3},
                3: {**page, "hasNextPage": False, "page": 3, "pages": 3},
                4: {**page, "hasNextPage": True, "page": 4, "pages": 5},
            }
        )
        connection = _UpsertConnection()
        stats = module.RunStats()
        module.sync_parent_reviews(
            connection,
            client,
            run_id=7,
            report_month=date(2026, 11, 1),
            parents=[module.ParentCandidate("B09GF9RTHX", 900, 3000)],
            cutoff=cutoff,
            max_pages_per_parent=10,
            stats=stats,
            details={},
        )
        self.assertEqual(len(client.calls), 3)

    def test_natural_stop_at_page_limit_is_not_marked_truncated(self) -> None:
        cutoff = date(2026, 12, 1)
        client = _PagedClient(
            {
                1: {
                    "hasNextPage": False,
                    "pages": 1,
                    "items": [
                        {
                            "date": _ms(date(2026, 12, 10)),
                            "star": 5,
                            "title": "Fresh",
                            "content": "In window",
                        }
                    ],
                }
            }
        )
        details: dict = {}
        module.sync_parent_reviews(
            _UpsertConnection(),
            client,
            run_id=7,
            report_month=date(2026, 11, 1),
            parents=[module.ParentCandidate("B09GF9RTHX", 900, 3000)],
            cutoff=cutoff,
            max_pages_per_parent=1,
            stats=module.RunStats(),
            details=details,
        )
        self.assertFalse(details["parents"][0]["truncated"])
        self.assertNotIn("truncated_parents", details)

    def test_pagination_respects_max_pages_per_parent(self) -> None:
        cutoff = date(2026, 12, 1)
        page = {
            "hasNextPage": True,
            "pages": 50,
            "items": [
                {
                    "date": _ms(date(2026, 12, 10)),
                    "star": 5,
                    "title": "Fresh",
                    "content": "In window",
                }
            ],
        }
        client = _PagedClient({1: page, 2: page, 3: page, 4: page})
        connection = _UpsertConnection()
        details: dict = {}
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            module.sync_parent_reviews(
                connection,
                client,
                run_id=7,
                report_month=date(2026, 11, 1),
                parents=[module.ParentCandidate("B09GF9RTHX", 900, 3000)],
                cutoff=cutoff,
                max_pages_per_parent=2,
                stats=module.RunStats(),
                details=details,
            )
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(details["parents"][0]["truncated"])
        self.assertEqual(details["truncated_parents"], ["B09GF9RTHX"])
        self.assertIn("页数上限", stdout.getvalue())


class BudgetAndPlanTest(unittest.TestCase):
    def test_plan_caps_default_at_40_parents(self) -> None:
        plan = module.build_run_plan(
            used_this_month=1775,
            candidate_count=500,
            monthly_budget=4000,
            protected_reserve=200,
            max_requests=500,
            max_pages_per_parent=10,
            today=date(2026, 12, 15),
        )
        self.assertEqual(plan["available_auto_budget"], 2025)
        self.assertEqual(plan["affordable_parents"], 50)
        self.assertEqual(plan["requested_parents"], 40)
        self.assertEqual(plan["selected_parents"], 40)
        self.assertEqual(plan["estimated_calls_max"], 400)
        self.assertEqual(plan["cutoff_date"], "2026-09-16")
        self.assertFalse(plan["budget_limited"])

    def test_plan_dynamically_shrinks_when_budget_low(self) -> None:
        plan = module.build_run_plan(
            used_this_month=3790,
            candidate_count=500,
            monthly_budget=4000,
            protected_reserve=200,
            max_requests=500,
            max_pages_per_parent=10,
        )
        self.assertEqual(plan["available_auto_budget"], 10)
        self.assertEqual(plan["affordable_parents"], 1)
        self.assertEqual(plan["selected_parents"], 1)
        self.assertEqual(plan["estimated_calls_max"], 10)
        self.assertTrue(plan["budget_limited"])

    def test_plan_stops_when_auto_budget_exhausted(self) -> None:
        plan = module.build_run_plan(
            used_this_month=3800,
            candidate_count=500,
            monthly_budget=4000,
            protected_reserve=200,
            max_requests=500,
            max_pages_per_parent=10,
        )
        self.assertEqual(plan["available_auto_budget"], 0)
        self.assertEqual(plan["affordable_parents"], 0)
        self.assertEqual(plan["selected_parents"], 0)
        self.assertEqual(plan["estimated_calls_max"], 0)

    def test_plan_uses_candidate_count_and_custom_parents(self) -> None:
        plan = module.build_run_plan(
            used_this_month=0,
            candidate_count=3,
            requested_parents=10,
            max_pages_per_parent=4,
            today=date(2026, 12, 15),
        )
        self.assertEqual(plan["selected_parents"], 3)
        self.assertEqual(plan["estimated_calls_max"], 12)

    def test_dry_run_estimates_without_calling_api_or_writing_run(self) -> None:
        candidates = [
            ("B09GF9RTHX", 900, 3000),
            ("B08TEST0001", 500, 1000),
        ]
        connection = _DryRunConnection(used=1775, candidates=candidates)
        args = argparse.Namespace(
            month=None,
            max_parents=None,
            days=None,
            since=None,
            max_pages_per_parent=10,
            monthly_budget=4000,
            protected_reserve=200,
            max_requests=500,
            interval_seconds=1.55,
            dry_run=True,
        )
        with patch.object(
            module, "database_connection", return_value=_Ctx(connection)
        ), patch.object(
            module, "SellerSpriteClient", side_effect=AssertionError("dry-run 不得调接口")
        ), patch.object(module, "_month_start", return_value=date(2026, 11, 1)):
            result = module.run_sync(args)
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["selected_parents"], 2)
        self.assertEqual(result["estimated_calls_max"], 20)
        self.assertEqual(result["preview_parents"], "B09GF9RTHX,B08TEST0001")
        self.assertEqual(connection.used, 1775)

    def test_budget_exhausted_mid_run_marks_partial_and_stops(self) -> None:
        connection = _RuntimeConnection(
            used=1775,
            candidates=[("B09GF9RTHX", 900, 3000), ("B08TEST0001", 500, 1000)],
        )
        args = argparse.Namespace(
            month=None,
            max_parents=None,
            days=None,
            since=None,
            max_pages_per_parent=10,
            monthly_budget=4000,
            protected_reserve=200,
            max_requests=500,
            interval_seconds=1.55,
            dry_run=False,
        )
        with patch.object(
            module, "database_connection", return_value=_Ctx(connection)
        ), patch.object(
            module, "SellerSpriteClient", _BudgetRaisingClient
        ), patch.object(module, "_month_start", return_value=date(2026, 11, 1)):
            with self.assertRaises(module.SellerSpriteError):
                module.run_sync(args)
        self.assertEqual(connection.inserted_runs, 1)
        self.assertEqual(connection.status, "partial")
        self.assertIn("budget_exhausted", _jsonb_obj(connection.update_params[7]))

    def test_budget_already_exhausted_stops_without_any_http_call(self) -> None:
        connection = _RuntimeConnection(used=3800, candidates=[("B09GF9RTHX", 900, 3000)])
        args = argparse.Namespace(
            month=None,
            max_parents=None,
            days=None,
            since=None,
            max_pages_per_parent=10,
            monthly_budget=4000,
            protected_reserve=200,
            max_requests=500,
            interval_seconds=1.55,
            dry_run=False,
        )
        with patch.object(
            module, "database_connection", return_value=_Ctx(connection)
        ), patch.object(
            module, "SellerSpriteClient", _BudgetRaisingClient
        ), patch.object(module, "_month_start", return_value=date(2026, 11, 1)):
            with self.assertRaises(module.SellerSpriteError):
                module.run_sync(args)
        self.assertEqual(connection.status, "partial")
        self.assertIn("budget_exhausted", _jsonb_obj(connection.update_params[7]))
        self.assertEqual(connection.inserted_runs, 1)

    def test_argument_validation(self) -> None:
        base = dict(
            max_parents=None,
            days=None,
            since=None,
            max_pages_per_parent=10,
            monthly_budget=4000,
            protected_reserve=200,
            max_requests=500,
            interval_seconds=1.55,
        )
        module.validate_args(argparse.Namespace(**base))
        with self.assertRaises(SystemExit):
            module.validate_args(argparse.Namespace(**{**base, "days": 30, "since": "2026-10-01"}))
        with self.assertRaises(SystemExit):
            module.validate_args(argparse.Namespace(**{**base, "since": "2026/10/01"}))
        with self.assertRaises(SystemExit):
            module.validate_args(argparse.Namespace(**{**base, "max_pages_per_parent": 51}))
        with self.assertRaises(SystemExit):
            module.validate_args(argparse.Namespace(**{**base, "interval_seconds": 1.0}))
        with self.assertRaises(SystemExit):
            module.validate_args(argparse.Namespace(**{**base, "max_parents": 0}))


class MigrationAndSchedulingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sql = (SQL / "148_sellersprite_own_parent_review.sql").read_text(
            encoding="utf-8"
        )

    def test_migration_number_is_latest(self) -> None:
        numbers = sorted(
            int(path.name.split("_", 1)[0])
            for path in SQL.glob("*.sql")
            if path.name.split("_", 1)[0].isdigit()
        )
        self.assertEqual(numbers[-1], 154)
        self.assertIn(148, numbers)
        self.assertIn(149, numbers)
        self.assertIn(147, numbers)

    def test_stg_table_and_primary_key(self) -> None:
        self.assertIn("CREATE TABLE IF NOT EXISTS stg.sellersprite_own_parent_review", self.sql)
        self.assertIn(
            "PRIMARY KEY (marketplace, parent_asin, review_fingerprint)", self.sql
        )
        for column in (
            "review_date",
            "star",
            "title",
            "content",
            "variant_labels",
            "verified",
            "vine",
            "likes",
            "media",
            "report_month",
            "first_seen_at",
            "last_seen_at",
            "sync_run_id",
            "payload",
        ):
            self.assertRegex(self.sql, rf"\b{column}\b")
        table_block = self.sql.split(
            "CREATE TABLE IF NOT EXISTS stg.sellersprite_own_parent_review", 1
        )[1].split(");", 1)[0]
        self.assertNotRegex(table_block, r"(?m)^\s*(author|authorLabels|profileUrl)\b")

    def test_chinese_view_columns(self) -> None:
        self.assertIn('CREATE OR REPLACE VIEW ads_cn."父ASIN近期评论"', self.sql)
        for column in (
            "父ASIN",
            "评价日期",
            "星级",
            "评价标题",
            "评价内容",
            "变体",
            "VP评价",
            "Vine评价",
            "点赞数",
            "图片数",
            "视频数",
            "首次同步时间",
            "最近同步时间",
        ):
            self.assertIn(f'"{column}"', self.sql)

    def test_comments_grants_and_job_registration(self) -> None:
        self.assertIn("COMMENT ON TABLE stg.sellersprite_own_parent_review", self.sql)
        self.assertIn('COMMENT ON VIEW ads_cn."父ASIN近期评论"', self.sql)
        for column in (
            "marketplace",
            "parent_asin",
            "review_fingerprint",
            "review_date",
            "star",
            "title",
            "content",
            "variant_labels",
            "verified",
            "vine",
            "likes",
            "media",
            "report_month",
            "first_seen_at",
            "last_seen_at",
            "sync_run_id",
            "payload",
        ):
            self.assertIn(
                f"COMMENT ON COLUMN stg.sellersprite_own_parent_review.{column} IS",
                self.sql,
            )
        for column in (
            "父ASIN",
            "评价日期",
            "星级",
            "评价标题",
            "评价内容",
            "变体",
            "VP评价",
            "Vine评价",
            "点赞数",
            "图片数",
            "视频数",
            "首次同步时间",
            "最近同步时间",
        ):
            self.assertIn(
                f'COMMENT ON COLUMN ads_cn."父ASIN近期评论"."{column}" IS',
                self.sql,
            )
        self.assertIn(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON stg.sellersprite_own_parent_review TO rw_sync",
            self.sql,
        )
        self.assertIn(
            'GRANT SELECT ON ads_cn."父ASIN近期评论" TO ro_metabase, ro_codex, ro_all',
            self.sql,
        )
        self.assertIn("'sellersprite_own_parent_reviews'", self.sql)
        self.assertIn("'own_parent_review'", self.sql)
        self.assertIn("每月第3日06:30 Asia/Shanghai", self.sql)
        self.assertIn("不可并入领星", self.sql)

    def test_systemd_units_and_runbook_boundaries(self) -> None:
        service = (
            ROOT / "deploy/systemd/company-sellersprite-own-reviews.service"
        ).read_text(encoding="utf-8")
        timer = (
            ROOT / "deploy/systemd/company-sellersprite-own-reviews.timer"
        ).read_text(encoding="utf-8")
        self.assertIn("OnFailure=alert@%N.service", service)
        self.assertIn("company-data-nightly.lock", service)
        self.assertIn("sync-sellersprite-own-reviews", service)
        self.assertIn("06:30", service)
        self.assertIn("45.8", service)
        self.assertIn("OnCalendar=*-*-03 06:30:00 Asia/Shanghai", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("45.8 分钟", timer)

        runbook_path = ROOT / "docs/runbooks/卖家精灵类目与竞品月报.md"
        if not runbook_path.exists():
            return
        runbook = runbook_path.read_text(encoding="utf-8")
        self.assertIn("只到父 ASIN", runbook)
        self.assertIn("不可并入", runbook)
        self.assertIn("startTimestamp", runbook)
        self.assertIn("company-sellersprite-own-reviews.timer", runbook)

        active_path = ROOT / "deploy/systemd/ACTIVE_UNITS.md"
        if not active_path.exists():
            return
        active = active_path.read_text(encoding="utf-8")
        self.assertIn("company-sellersprite-own-reviews.timer", active)
        self.assertIn("每月第3日 06:30", active)
        self.assertIn("06:30", runbook)
        self.assertIn("45.8", runbook)

    def test_cli_subcommand_registered(self) -> None:
        import data_platform

        parser = data_platform.build_parser()
        subparsers = [
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        ]
        self.assertIn("sync-sellersprite-own-reviews", subparsers[0].choices)


if __name__ == "__main__":
    unittest.main()
