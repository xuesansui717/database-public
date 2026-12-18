"""ABA 跨部门词根抓取缓存（2026-12-08）。

背景：不同部门的「搜索词」页经常填同一个词根（可能大小写/空格不同），
此前每个部门都完整重抓一遍（三部单部门约 40 分钟）。这里锁住四条：

1. 同一轮内相同词根只请求领星一次，两个部门写出的 Excel 内容都正确；
2. 大小写/空格不同归一后命中同一缓存；
3. 不同周不共享（缓存键含周区间）；
4. 超过内存词条上限后只复用、不再新增存储，同步仍能正常完成。
"""
from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import run_aba_weekly  # noqa: E402
import lingxing_ads_web as lx  # noqa: E402
import sync_aba_excel_workbook as excel_module  # noqa: E402
import sync_feishu_aba_search_terms as aba_module  # noqa: E402
from lingxing_ads_web import TermRankResult  # noqa: E402
from sync_feishu_aba_search_terms import FetchCache, Root  # noqa: E402

WEEK_20261107 = (date(2026, 11, 1), date(2026, 11, 7))
WEEK_20261114 = (date(2026, 11, 8), date(2026, 11, 14))


def _build_book(path: Path, roots: list[tuple[str, str]]) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "搜索词"
    sheet.append(["词根", "品类"])
    for text, category in roots:
        sheet.append([text, category])
    workbook.save(path)


def _sheet_values(path: Path, sheet_name: str) -> dict[str, object]:
    """{搜索词: 最新周列(D 列)的值}。"""
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = list(workbook[sheet_name].iter_rows(min_row=2, values_only=True))
    finally:
        workbook.close()
    return {str(row[2]): row[3] for row in rows if row[2]}


class FakeDrive:
    """把飞书 drive 下载/上传替换成本地文件复制，便于检查写出的表。"""

    def __init__(self, books: dict[str, Path]) -> None:
        self.books = books

    def download(self, file_token: str, path: Path, *, cwd: Path) -> Path:
        target = cwd / path.name
        shutil.copyfile(self.books[file_token], target)
        return target

    def upload(self, file_token: str, path: Path, *, cwd: Path) -> dict:
        shutil.copyfile(path, self.books[file_token])
        return {"ok": True}


class FetchCacheUnitTest(unittest.TestCase):
    def test_key_includes_week_and_parameters(self) -> None:
        cache = FetchCache(max_terms=100)
        terms = {"swim suit": (8, "swim suit")}
        cache.store(WEEK_20261107, 3, 200, "swim", terms)
        self.assertEqual(cache.get(WEEK_20261107, 3, 200, "swim"), terms)
        # 不同周 / 不同抓取参数不共享
        self.assertIsNone(cache.get(WEEK_20261114, 3, 200, "swim"))
        self.assertIsNone(cache.get(WEEK_20261107, 4, 200, "swim"))
        self.assertIsNone(cache.get(WEEK_20261107, 3, 100, "swim"))
        self.assertEqual(cache.hits, 1)
        self.assertEqual(cache.term_count, 1)
        self.assertEqual(cache.root_count, 1)

    def test_limit_stops_storing_but_keeps_reusing(self) -> None:
        cache = FetchCache(max_terms=2)
        first = {"a": (1, "a")}
        second = {"b": (2, "b"), "c": (3, "c")}
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(cache.store(WEEK_20261107, 3, 200, "swim", first))
            self.assertFalse(cache.store(WEEK_20261107, 3, 200, "dress", second))
            # 再撞上限时不重复提示
            cache.store(WEEK_20261107, 3, 200, "bikini", second)
        self.assertEqual(cache.term_count, 1)
        self.assertEqual(output.getvalue().count("上限"), 1)
        # 已达上限，但已存条目仍可复用
        self.assertEqual(cache.get(WEEK_20261107, 3, 200, "swim"), first)
        self.assertEqual(cache.hits, 1)

    def test_summary_reports_counts(self) -> None:
        cache = FetchCache(max_terms=100)
        cache.store(WEEK_20261107, 3, 200, "swim", {"a": (1, "a"), "b": (2, "b")})
        cache.get(WEEK_20261107, 3, 200, "swim")
        cache.get(WEEK_20261107, 3, 200, "dress")
        text = cache.summary()
        self.assertIn("唯一词根 2 个", text)
        self.assertIn("复用命中 1 次", text)
        self.assertIn("缓存词条 2 条", text)
        self.assertIn("因上限未缓存 0 个", text)
        self.assertIn("因可能截断未缓存 0 个", text)

    def test_summary_counts_skips(self) -> None:
        cache = FetchCache(max_terms=1)
        cache.store(WEEK_20261107, 3, 200, "swim", {"a": (1, "a")})
        cache.store(WEEK_20261107, 3, 200, "dress", {"b": (2, "b")})
        cache.mark_incomplete()
        text = cache.summary()
        self.assertIn("因上限未缓存 1 个", text)
        self.assertIn("因可能截断未缓存 1 个", text)

    def test_zero_limit_disables_cache(self) -> None:
        cache = FetchCache(max_terms=0)
        self.assertFalse(cache.store(WEEK_20261107, 3, 200, "swim", {"a": (1, "a")}))
        self.assertIsNone(cache.get(WEEK_20261107, 3, 200, "swim"))
        self.assertEqual(cache.term_count, 0)
        self.assertEqual(cache.limit_skips, 1)

    def test_env_limit_override(self) -> None:
        with patch.dict(
            "os.environ", {aba_module.FETCH_CACHE_MAX_TERMS_ENV: "1234"}
        ):
            self.assertEqual(FetchCache().max_terms, 1234)
        for raw, expected in (
            ("abc", aba_module.DEFAULT_FETCH_CACHE_MAX_TERMS),
            ("²", aba_module.DEFAULT_FETCH_CACHE_MAX_TERMS),  # isdigit() 为真但 int() 失败
            ("", aba_module.DEFAULT_FETCH_CACHE_MAX_TERMS),
            ("0", 0),
            ("-5", 0),
        ):
            with patch.dict(
                "os.environ", {aba_module.FETCH_CACHE_MAX_TERMS_ENV: raw}
            ):
                self.assertEqual(FetchCache().max_terms, expected, raw)


class FetchWeekCacheTest(unittest.TestCase):
    def test_duplicate_root_in_one_department_is_fetched_once(self) -> None:
        cache = FetchCache(max_terms=100)
        roots = [Root("Swim Suit", "泳衣"), Root(" swim  suit ", "泳衣")]
        output = io.StringIO()
        with patch.object(
            aba_module,
            "fetch_term_ranks",
            return_value={"swim suit for women": (8, "swim suit for women")},
        ) as fetch, redirect_stdout(output):
            merged = aba_module._fetch_week(
                object(), roots, WEEK_20261107,
                accurate=3, page_size=200, cache=cache,
            )
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(len(merged), 1)
        self.assertIn("复用缓存:  swim  suit  (1 词)", output.getvalue())
        self.assertEqual(cache.hits, 1)

    def test_without_cache_behaves_as_before(self) -> None:
        roots = [Root("swim", "泳衣")]
        with patch.object(
            aba_module, "fetch_term_ranks", return_value={"a swim": (3, "a swim")}
        ) as fetch:
            merged = aba_module._fetch_week(
                object(), roots, WEEK_20261107, accurate=3, page_size=200
            )
        fetch.assert_called_once()
        self.assertEqual(merged["a swim"][0], 3)


class FetchCompletenessTest(unittest.TestCase):
    """`fetch_term_ranks_with_meta` 的完整性判据（决定能否跨部门复用）。"""

    ROWS_A = {"search_term": "a", "searchrank": 9}
    ROWS_B = {"search_term": "b", "searchrank": 3}
    ROWS_C = {"search_term": "c", "searchrank": 5}

    def _run(self, responses, *, max_pages=None, page_size=2):
        """responses: 按调用顺序返回的 [(rows, total), ...]。"""
        requested: list[tuple[int, int]] = []
        pending = list(responses)

        def fake_fetch(
            _session, _term, _week_start, _week_end, *,
            accurate, page=1, page_size=100, start=None,
        ):
            requested.append((page, start))
            return pending.pop(0)

        with patch.object(lx, "fetch_page", side_effect=fake_fetch), \
                patch.object(lx.time, "sleep"):
            result = lx.fetch_term_ranks_with_meta(
                object(), "x", WEEK_20261107[0], WEEK_20261107[1],
                accurate=3, page_size=page_size, max_pages=max_pages,
            )
        self.assertEqual(pending, [], "还有未被消费的假响应，说明请求次数不符")
        return result, requested

    def test_total_reached_is_complete(self) -> None:
        result, requested = self._run([
            ([self.ROWS_A, self.ROWS_B], 3),
            ([self.ROWS_C], 3),
        ])
        self.assertTrue(result.complete)
        self.assertEqual(result.reason, "")
        self.assertEqual(len(result), 3)
        self.assertEqual(requested, [(1, 0), (2, 2)])

    def test_unpublished_week_first_page_empty_is_complete(self) -> None:
        result, requested = self._run([([], 0)])
        self.assertTrue(result.complete)
        self.assertEqual(len(result), 0)
        self.assertEqual(requested, [(1, 0)])  # 首页为空不重试

    def test_empty_page_after_first_is_retried_once(self) -> None:
        result, requested = self._run([
            ([self.ROWS_A, self.ROWS_B], None),
            ([], None),  # 第 2 页空 → 重试
            ([self.ROWS_C], None),  # 重试拿到数据，继续收集
            ([], None),  # 第 3 页空 → 重试
            ([], None),  # 重试仍空 → 正常结束
        ])
        self.assertTrue(result.complete)
        self.assertEqual(len(result), 3)
        self.assertEqual(requested, [(1, 0), (2, 2), (2, 2), (3, 3), (3, 3)])

    def test_empty_page_with_more_rows_expected_is_incomplete(self) -> None:
        result, requested = self._run([
            ([self.ROWS_A, self.ROWS_B], 5),
            ([], 5),
            ([], 5),
        ])
        self.assertFalse(result.complete)
        self.assertIn("total=5", result.reason)
        self.assertEqual(len(result), 2)
        self.assertEqual(requested, [(1, 0), (2, 2), (2, 2)])

    def test_page_limit_reached_is_incomplete(self) -> None:
        result, requested = self._run(
            [([self.ROWS_A, self.ROWS_B], None)], max_pages=1,
        )
        self.assertFalse(result.complete)
        self.assertIn("分页上限", result.reason)
        self.assertEqual(len(result), 2)
        self.assertEqual(requested, [(1, 0)])

    def test_stagnant_pages_are_incomplete(self) -> None:
        result, requested = self._run([
            ([self.ROWS_A, self.ROWS_B], None),
            ([self.ROWS_A, self.ROWS_B], None),
            ([self.ROWS_A, self.ROWS_B], None),
        ])
        self.assertFalse(result.complete)
        self.assertIn("无新增词", result.reason)
        self.assertEqual(len(result), 2)
        self.assertEqual(len(requested), 3)

    def test_wrapper_still_returns_plain_dict(self) -> None:
        with patch.object(
            lx, "fetch_term_ranks_with_meta",
            return_value=TermRankResult({"a": (1, "a")}),
        ):
            result = lx.fetch_term_ranks(
                object(), "x", WEEK_20261107[0], WEEK_20261107[1], accurate=3,
            )
        self.assertEqual(result, {"a": (1, "a")})


class IncompleteNotCachedTest(unittest.TestCase):
    """分页可能被截断的结果照常写入，但不进缓存、不给其它部门复用。"""

    TRUNCATED = TermRankResult(
        {"bathing suit for women": (8, "bathing suit for women")},
        complete=False,
        reason="达到分页上限 1000 页",
    )

    def test_fetch_week_uses_but_does_not_cache_incomplete_result(self) -> None:
        cache = FetchCache(max_terms=100)
        roots = [Root("bathing suit", "泳衣")]
        output = io.StringIO()
        with patch.object(
            aba_module, "fetch_term_ranks", return_value=self.TRUNCATED
        ) as fetch, redirect_stdout(output):
            merged = aba_module._fetch_week(
                object(), roots, WEEK_20261107,
                accurate=3, page_size=200, cache=cache,
            )
        self.assertEqual(fetch.call_count, 1)
        # 数据照常用于写入
        self.assertEqual(merged["bathing suit for women"][0], 8)
        # 但没有任何缓存条目，另一个部门必须自己再抓
        self.assertIsNone(cache.get(WEEK_20261107, 3, 200, "bathing suit"))
        self.assertEqual(cache.term_count, 0)
        self.assertEqual(cache.incomplete_skips, 1)
        self.assertIn(
            "未缓存（抓取可能截断: 达到分页上限 1000 页）", output.getvalue()
        )

    def test_plain_dict_result_is_treated_as_complete(self) -> None:
        """兼容层：老调用/测试替换成纯 dict 时视为完整，行为与改动前一致。"""
        cache = FetchCache(max_terms=100)
        roots = [Root("bathing suit", "泳衣")]
        with patch.object(
            aba_module, "fetch_term_ranks",
            return_value={"bathing suit for women": (8, "bathing suit for women")},
        ):
            aba_module._fetch_week(
                object(), roots, WEEK_20261107,
                accurate=3, page_size=200, cache=cache,
            )
        self.assertEqual(cache.term_count, 1)
        self.assertEqual(cache.incomplete_skips, 0)


class CrossDepartmentSyncTest(unittest.TestCase):
    """两个部门共享同一词根：只请求一次，两份 Excel 都写对。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _books(self, roots_a, roots_b):
        books = {}
        for token, roots in (("token-a", roots_a), ("token-b", roots_b)):
            path = self.tmp / f"{token}.xlsx"
            _build_book(path, roots)
            books[token] = path
        return books

    def _run(self, token: str, cache, *, week: str = "2026-11-04", name: str = "部门"):
        return excel_module.sync_aba_excel_target(
            {"file_token": token},
            name=name,
            report_week=week,
            accurate=3,
            page_size=200,
            force=True,
            verify=True,
            fetch_cache=cache,
        )

    def test_shared_root_fetched_once_and_both_books_written(self) -> None:
        books = self._books(
            [("Bathing Suit", "泳衣")], [(" bathing suit ", "泳衣")]
        )
        drive = FakeDrive(books)
        cache = FetchCache(max_terms=1000)
        output = io.StringIO()
        with patch.object(excel_module, "download_excel", side_effect=drive.download), \
                patch.object(excel_module, "upload_excel", side_effect=drive.upload), \
                patch.object(excel_module, "_load_session_for_run", return_value=object()), \
                patch.object(
                    aba_module,
                    "fetch_term_ranks",
                    return_value={
                        "bathing suit for women": (8, "bathing suit for women"),
                        "$10 bathing suit": (12, "$10 bathing suit"),
                    },
                ) as fetch, redirect_stdout(output):
            first = self._run("token-a", cache, name="运营三部")
            second = self._run("token-b", cache, name="运营四部")

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(first["week"], "2026年11月7日")
        self.assertEqual(second["week"], "2026年11月7日")
        expected = {"bathing suit for women": 8, "$10 bathing suit": 12}
        self.assertEqual(_sheet_values(books["token-a"], "泳衣"), expected)
        self.assertEqual(_sheet_values(books["token-b"], "泳衣"), expected)
        self.assertEqual(cache.hits, 1)
        self.assertEqual(cache.root_count, 1)
        # 「搜索词」页读取时已去掉首尾空格，归一化后与 token-a 同一词根
        self.assertIn("复用缓存: bathing suit (2 词)", output.getvalue())

    def test_different_weeks_do_not_share(self) -> None:
        books = self._books([("bathing suit", "泳衣")], [("bathing suit", "泳衣")])
        drive = FakeDrive(books)
        cache = FetchCache(max_terms=1000)
        with patch.object(excel_module, "download_excel", side_effect=drive.download), \
                patch.object(excel_module, "upload_excel", side_effect=drive.upload), \
                patch.object(excel_module, "_load_session_for_run", return_value=object()), \
                patch.object(
                    aba_module,
                    "fetch_term_ranks",
                    return_value={"bathing suit for women": (8, "bathing suit for women")},
                ) as fetch:
            self._run("token-a", cache, week="2026-11-04")
            self._run("token-b", cache, week="2026-11-11")

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(cache.hits, 0)

    def test_truncated_result_is_not_shared_across_departments(self) -> None:
        books = self._books([("bathing suit", "泳衣")], [("bathing suit", "泳衣")])
        drive = FakeDrive(books)
        cache = FetchCache(max_terms=1000)
        truncated = TermRankResult(
            {"bathing suit for women": (8, "bathing suit for women")},
            complete=False,
            reason="连续 2 页无新增词（已取 400 行）",
        )
        output = io.StringIO()
        with patch.object(excel_module, "download_excel", side_effect=drive.download), \
                patch.object(excel_module, "upload_excel", side_effect=drive.upload), \
                patch.object(excel_module, "_load_session_for_run", return_value=object()), \
                patch.object(
                    aba_module, "fetch_term_ranks", return_value=truncated
                ) as fetch, redirect_stdout(output):
            self._run("token-a", cache)
            self._run("token-b", cache)

        # 截断结果不共享：两个部门各抓一次，但表内容仍写对了
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(cache.hits, 0)
        self.assertEqual(cache.term_count, 0)
        self.assertEqual(cache.incomplete_skips, 2)
        expected = {"bathing suit for women": 8}
        self.assertEqual(_sheet_values(books["token-a"], "泳衣"), expected)
        self.assertEqual(_sheet_values(books["token-b"], "泳衣"), expected)
        self.assertIn("未缓存（抓取可能截断:", output.getvalue())

    def test_over_limit_still_syncs_and_only_reuses_stored_roots(self) -> None:
        roots = [("swim", "泳衣"), ("dress", "连衣裙")]
        books = self._books(roots, roots)
        drive = FakeDrive(books)
        cache = FetchCache(max_terms=2)

        def fake_fetch(_session, term, *_args, **_kwargs):
            if term == "swim":
                return {"swim cap": (5, "swim cap")}
            return {"$10 dress": (42, "$10 dress"), "red dress": (43, "red dress")}

        output = io.StringIO()
        with patch.object(excel_module, "download_excel", side_effect=drive.download), \
                patch.object(excel_module, "upload_excel", side_effect=drive.upload), \
                patch.object(excel_module, "_load_session_for_run", return_value=object()), \
                patch.object(
                    aba_module, "fetch_term_ranks", side_effect=fake_fetch
                ) as fetch, redirect_stdout(output):
            first = self._run("token-a", cache)
            second = self._run("token-b", cache)

        # swim 1 词进缓存；dress 2 词会让总词条超上限，两个部门各抓一次
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(cache.term_count, 1)
        self.assertEqual(cache.hits, 1)
        self.assertEqual(output.getvalue().count("上限"), 1)
        self.assertEqual(first["week"], "2026年11月7日")
        self.assertEqual(second["week"], "2026年11月7日")
        expected_swim = {"swim cap": 5}
        expected_dress = {"$10 dress": 42, "red dress": 43}
        for token in ("token-a", "token-b"):
            self.assertEqual(_sheet_values(books[token], "泳衣"), expected_swim)
            self.assertEqual(_sheet_values(books[token], "连衣裙"), expected_dress)


class RunExcelTargetCacheTest(unittest.TestCase):
    """run_aba_weekly 的部门循环负责创建并传下缓存；不传时行为不变。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "state.json"

    def _run(self, **overrides):
        params = dict(
            key="token-a",
            name="运营三部",
            target={"file_token": "token-a"},
            state={},
            state_path=self.state_path,
            target_week="2026年11月7日",
            force=False,
            dry_run=False,
            notify=False,
        )
        params.update(overrides)
        return run_aba_weekly._run_excel_target(**params)

    def test_cache_is_passed_down(self) -> None:
        cache = FetchCache(max_terms=10)
        with patch.object(
            run_aba_weekly, "_backfill_new_roots_if_any", return_value=0
        ), patch.object(
            run_aba_weekly,
            "sync_aba_excel_target",
            return_value={"week": "2026年11月7日"},
        ) as sync:
            code = self._run(cache=cache)
        self.assertEqual(code, 0)
        self.assertIs(sync.call_args.kwargs["fetch_cache"], cache)

    def test_default_keeps_cache_disabled(self) -> None:
        with patch.object(
            run_aba_weekly, "_backfill_new_roots_if_any", return_value=0
        ), patch.object(
            run_aba_weekly,
            "sync_aba_excel_target",
            return_value={"week": "2026年11月7日"},
        ) as sync:
            self._run()
        self.assertIsNone(sync.call_args.kwargs["fetch_cache"])


class MainExcelBranchSummaryTest(unittest.TestCase):
    """每轮结束打印一行缓存汇总（唯一词根 / 复用命中 / 缓存词条）。"""

    def test_excel_branch_prints_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            targets = Path(tmp) / "aba-excel-targets.json"
            targets.write_text(
                json.dumps({"运营三部": {"file_token": "token-a"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            output = io.StringIO()

            def fake_run(**kwargs):
                cache = kwargs["cache"]
                cache.store(WEEK_20261107, 3, 200, "swim", {"swim cap": (5, "swim cap")})
                cache.get(WEEK_20261107, 3, 200, "swim")
                cache.get(WEEK_20261107, 3, 200, "dress")
                return 0

            with patch.dict(
                "os.environ", {run_aba_weekly.ABA_EXCEL_TARGETS_ENV: str(targets)}
            ), patch.object(
                run_aba_weekly, "_run_excel_target", side_effect=fake_run
            ), patch.object(
                sys, "argv", ["run_aba_weekly.py"]
            ), redirect_stdout(output):
                code = run_aba_weekly.main()

        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("抓取缓存汇总:", text)
        self.assertIn("唯一词根 2 个", text)
        self.assertIn("复用命中 1 次", text)
        self.assertIn("缓存词条 1 条", text)
        self.assertIn("因上限未缓存 0 个", text)
        self.assertIn("因可能截断未缓存 0 个", text)


if __name__ == "__main__":
    unittest.main()
