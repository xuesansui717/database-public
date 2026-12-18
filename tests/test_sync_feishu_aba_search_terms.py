from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import lingxing_ads_web as aba  # noqa: E402
import lingxing_web_login as web_login  # noqa: E402
import save_lingxing_ads_session as session_writer  # noqa: E402
import sync_feishu_aba_search_terms as sync_aba  # noqa: E402
from lingxing_ads_web import AbaSession  # noqa: E402
from sync_feishu_aba_search_terms import Root  # noqa: E402


class AbaWeekTest(unittest.TestCase):
    def test_week_starts_on_sunday(self) -> None:
        self.assertEqual(
            aba.aba_week_for(date(2026, 10, 21)),
            (date(2026, 10, 18), date(2026, 10, 24)),
        )

    def test_latest_completed_week_skips_today_when_saturday(self) -> None:
        self.assertEqual(
            aba.latest_completed_week(date(2026, 10, 30)),
            (date(2026, 10, 18), date(2026, 10, 24)),
        )
        self.assertEqual(
            aba.latest_completed_week(date(2026, 10, 31)),
            (date(2026, 10, 18), date(2026, 10, 24)),
        )
        self.assertEqual(
            aba.latest_completed_week(date(2026, 11, 1)),
            (date(2026, 10, 25), date(2026, 10, 31)),
        )

    def test_candidate_weeks_walk_backwards(self) -> None:
        weeks = aba.candidate_weeks(date(2026, 10, 30), count=3)
        self.assertEqual(weeks[0], (date(2026, 10, 18), date(2026, 10, 24)))
        self.assertEqual(weeks[1], (date(2026, 10, 11), date(2026, 10, 17)))
        self.assertEqual(weeks[2], (date(2026, 10, 4), date(2026, 10, 10)))

    def test_week_label_crosses_year(self) -> None:
        self.assertEqual(aba.week_label(date(2026, 10, 18), date(2026, 10, 24)),
                         "2026.10.18-10.24")
        self.assertEqual(aba.week_label(date(2026, 12, 27), date(2027, 1, 2)),
                         "2026.12.27-2027.1.2")

    def test_week_number_label_matches_lingxing(self) -> None:
        # 领星截图：2026-10-18 ~ 2026-10-24 显示“2026 年第 43 周”
        self.assertEqual(
            aba.week_number_label(date(2026, 10, 18), date(2026, 10, 24)),
            "2026年第43周",
        )
        self.assertEqual(
            aba.week_number_label(date(2026, 10, 25), date(2026, 10, 31)),
            "2026年第44周",
        )
        self.assertEqual(
            aba.week_number_label(date(2026, 12, 27), date(2027, 1, 2)),
            "2026年第53周",
        )

    def test_resolve_week_snaps_to_sunday(self) -> None:
        self.assertEqual(
            aba.resolve_week(date(2026, 10, 30), "2026-10-21"),
            (date(2026, 10, 18), date(2026, 10, 24)),
        )

    def test_iso_year_weeks_stops_at_latest_completed(self) -> None:
        weeks = aba.iso_year_weeks(2026, today=date(2026, 10, 30))
        self.assertEqual(len(weeks), 43)
        self.assertEqual(weeks[0], (date(2025, 12, 28), date(2026, 1, 3)))
        self.assertEqual(weeks[-1], (date(2026, 10, 18), date(2026, 10, 24)))
        self.assertEqual(aba.week_number_label(*weeks[0]), "2026年第1周")
        self.assertEqual(aba.week_number_label(*weeks[-1]), "2026年第43周")

    def test_iso_year_weeks_returns_full_past_year(self) -> None:
        weeks = aba.iso_year_weeks(2025, today=date(2026, 10, 30))
        self.assertEqual(len(weeks), 52)
        self.assertEqual(weeks[0], (date(2024, 12, 29), date(2025, 1, 4)))

    def test_week_end_label_uses_saturday_date(self) -> None:
        self.assertEqual(
            aba.week_end_label(date(2026, 6, 14), date(2026, 6, 20)),
            "2026年6月20日",
        )
        self.assertEqual(
            aba.week_end_label(date(2026, 10, 18), date(2026, 10, 24)),
            "2026年10月24日",
        )

    def test_week_key_accepts_date_and_legacy_labels(self) -> None:
        self.assertEqual(sync_aba._week_key("2026年10月24日"), (2026, 10, 24))
        self.assertEqual(sync_aba._week_key("2026年第43周"), (2026, 10, 24))
        self.assertIsNone(sync_aba._week_key("2026.10.11-10.17"))


class AbaResponseTest(unittest.TestCase):
    def test_build_body_matches_captured_request(self) -> None:
        session = AbaSession(
            cookie="c", csrf_token="t", company_id="901", profile_id="417"
        )
        body = aba.build_body(
            session,
            "bathing suit",
            date(2026, 10, 18),
            date(2026, 10, 24),
            accurate=3,
            page=2,
            page_size=100,
        )
        self.assertEqual(body["report_date"], "2026-10-18 - 2026-10-24")
        self.assertEqual(body["start"], 100)
        self.assertEqual(body["page"], 2)
        self.assertEqual(body["length"], 100)
        self.assertEqual(body["seach_term"], "bathing suit")
        self.assertEqual(body["seach_term_accurate"], 3)
        self.assertEqual(body["profile_id"], "417")
        self.assertEqual(body["order"], [{"column": "searchrank", "sort": "asc"}])

    def test_split_page_supports_nested_list(self) -> None:
        rows, total = aba.split_page(
            {"code": 0, "data": {"list": [{"search_term": "a"}], "total": 9}}
        )
        self.assertEqual(rows, [{"search_term": "a"}])
        self.assertEqual(total, 9)

    def test_split_page_accepts_null_data(self) -> None:
        self.assertEqual(aba.split_page({"code": 0, "data": None}), ([], None))

    def test_split_page_reads_records_filtered_total(self) -> None:
        rows, total = aba.split_page(
            {
                "successful": True,
                "data": [{"search_term": "a"}],
                "recordsFiltered": 30379,
            }
        )
        self.assertEqual(rows, [{"search_term": "a"}])
        self.assertEqual(total, 30379)

    def test_request_retries_rate_limit_business_code(self) -> None:
        """2026-11-09: “请求太频繁”按可重试处理，不能整体失败。"""
        calls: list[int] = []
        payloads = [
            {"code": 400, "message": "请求太频繁:请一分钟 后重试"},
            {"code": 200, "data": {"list": []}},
        ]

        def fake_request_once(_session, _body, **_kwargs):
            calls.append(1)
            return payloads[min(len(calls) - 1, len(payloads) - 1)]

        session = AbaSession(
            cookie="c=1",
            csrf_token="csrf",
            company_id="1",
            profile_id="2",
        )
        with patch.object(
            aba, "_request_once", side_effect=fake_request_once
        ), patch.object(aba.time, "sleep"):
            payload = aba._request(session, {})
        self.assertEqual(payload["code"], 200)
        self.assertEqual(len(calls), 2)

    def test_fetch_page_clamps_page_size_to_api_max(self) -> None:
        bodies: list[dict] = []

        def fake_request(_session, body, **_kwargs):
            bodies.append(body)
            return {"code": 0, "data": {"list": []}}

        session = AbaSession(
            cookie="c=1",
            csrf_token="csrf",
            company_id="1",
            profile_id="2",
        )
        with patch.object(aba, "_request", side_effect=fake_request):
            aba.fetch_page(
                session,
                "bathing suit",
                date(2026, 10, 18),
                date(2026, 10, 24),
                accurate=3,
                page_size=500,
            )
        self.assertEqual(bodies[0]["length"], aba.MAX_PAGE_SIZE)
        self.assertEqual(aba.MAX_PAGE_SIZE, 200)

    def test_parse_term_row_reads_rank_fields(self) -> None:
        self.assertEqual(
            aba.parse_term_row({"search_term": "x", "searchrank": "1,234"}),
            ("x", 1234),
        )
        self.assertEqual(
            aba.parse_term_row({"seach_term": "y", "search_rank": 5}),
            ("y", 5),
        )
        self.assertIsNone(aba.parse_term_row({"search_term": "z"}))

    def test_normalize_term_casefolds_and_collapses_spaces(self) -> None:
        self.assertEqual(aba.normalize_term("  Tankini   SWIM "), "tankini swim")

    def test_fetch_term_ranks_paginates_and_dedupes(self) -> None:
        pages = {
            1: (
                [
                    {"search_term": "A", "searchrank": 9},
                    {"search_term": "b", "searchrank": 3},
                ],
                3,
            ),
            2: ([{"search_term": "a", "searchrank": 5}], 3),
        }
        requested_pages: list[int] = []

        def fake_fetch(
            _session, _term, _week_start, _week_end, *,
            accurate, page=1, page_size=100, start=None,
        ):
            requested_pages.append(page)
            self.assertEqual(start, (page - 1) * 2)
            return pages[page]

        with patch.object(aba, "fetch_page", side_effect=fake_fetch), \
                patch.object(aba.time, "sleep"):
            result = aba.fetch_term_ranks(
                object(), "x", date(2026, 10, 18), date(2026, 10, 24),
                accurate=3, page_size=2,
            )
        self.assertEqual(requested_pages, [1, 2])
        self.assertEqual(result["a"], (5, "a"))
        self.assertEqual(result["b"], (3, "b"))


class AbaSessionTest(unittest.TestCase):
    def _session_file(self, payload: dict, mode: int = 0o600) -> Path:
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8"
        )
        json.dump(payload, handle)
        handle.close()
        path = Path(handle.name)
        os.chmod(path, mode)
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def test_load_session_reads_cookie_dict(self) -> None:
        path = self._session_file(
            {
                "cookies": {"a": "1", "b": ""},
                "csrf_token": "csrf",
                "company_id": 901,
                "profile_id": 417,
            }
        )
        session = aba.load_session(path)
        self.assertEqual(session.cookie, "a=1")
        self.assertEqual(session.csrf_token, "csrf")
        self.assertEqual(session.company_id, "901")
        self.assertEqual(session.profile_id, "417")

    def test_load_session_rejects_loose_permissions(self) -> None:
        path = self._session_file(
            {
                "cookie": "secret-cookie",
                "csrf_token": "secret-csrf",
                "company_id": "1",
                "profile_id": "2",
            },
            mode=0o644,
        )
        with self.assertRaises(aba.AbaSessionError) as caught:
            aba.load_session(path)
        self.assertIn("chmod 600", str(caught.exception))
        self.assertNotIn("secret-cookie", str(caught.exception))
        self.assertNotIn("secret-csrf", str(caught.exception))

    def test_load_session_missing_field_does_not_leak_values(self) -> None:
        path = self._session_file({"cookie": "secret-cookie"})
        with self.assertRaises(aba.AbaSessionError) as caught:
            aba.load_session(path)
        message = str(caught.exception)
        self.assertIn("csrf_token", message)
        self.assertNotIn("secret-cookie", message)


class SessionFileWriterTest(unittest.TestCase):
    def test_writes_required_fields_with_0600(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "nested" / "session.json"
            returned = session_writer.write_session_file(
                path,
                {
                    "cookie": "a=1; b=2",
                    "csrf_token": "csrf",
                    "company_id": "901",
                    "profile_id": "417",
                    "user_agent": "",
                },
            )
            self.assertEqual(returned, path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["cookie"], "a=1; b=2")
            self.assertEqual(payload["company_id"], "901")
            self.assertNotIn("user_agent", payload)

    def test_overwrites_loose_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "session.json"
            path.write_text("{}", encoding="utf-8")
            os.chmod(path, 0o644)
            session_writer.write_session_file(
                path,
                {
                    "cookie": "a=1",
                    "csrf_token": "csrf",
                    "company_id": "901",
                    "profile_id": "417",
                },
            )
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_parse_plain_request_headers(self) -> None:
        parsed = session_writer.parse_headers(
            "cookie: a=1; b=2\r\n"
            "x-csrf-token: csrf-value\r\n"
            "x-ak-company-id: 901\r\n"
        )
        self.assertEqual(parsed["cookie"], "a=1; b=2")
        self.assertEqual(parsed["csrf_token"], "csrf-value")
        self.assertEqual(parsed["company_id"], "901")

    def test_parse_curl_and_powershell_headers(self) -> None:
        curl = (
            "curl 'https://ads.lingxing.com/ad_report/new_aba/search_term/index' \\\n"
            "-H 'cookie: a=1; b=2' \\\n"
            "-H 'x-csrf-token: csrf-value' \\\n"
            "-H 'x-ak-company-id: 901'\n"
        )
        parsed = session_writer.parse_headers(curl)
        self.assertEqual(parsed["cookie"], "a=1; b=2")
        self.assertEqual(parsed["csrf_token"], "csrf-value")
        self.assertEqual(parsed["company_id"], "901")

        powershell = (
            "$headers = @{\n"
            "  'Cookie' = 'a=1; b=2'\n"
            "  'X-CSRF-TOKEN' = 'csrf-value'\n"
            "}\n"
        )
        parsed = session_writer.parse_headers(powershell)
        self.assertEqual(parsed["cookie"], "a=1; b=2")
        self.assertEqual(parsed["csrf_token"], "csrf-value")
        self.assertEqual(parsed["company_id"], session_writer.DEFAULT_COMPANY_ID)

    def test_parse_headers_missing_cookie_does_not_leak(self) -> None:
        with self.assertRaises(ValueError) as caught:
            session_writer.parse_headers("x-csrf-token: csrf-value")
        self.assertIn("Cookie", str(caught.exception))
        self.assertNotIn("csrf-value", str(caught.exception))

    def test_missing_field_message_does_not_leak_values(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError) as caught:
                session_writer.write_session_file(
                    Path(folder) / "session.json",
                    {"cookie": "secret-cookie"},
                )
        message = str(caught.exception)
        self.assertIn("csrf_token", message)
        self.assertNotIn("secret-cookie", message)


class LoginCredentialsTest(unittest.TestCase):
    def test_reads_credentials_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "login.json"
            path.write_text(
                json.dumps({"username": "user", "password": "pass"}),
                encoding="utf-8",
            )
            os.chmod(path, 0o600)
            credentials = web_login._read_credentials_file(path)
            self.assertEqual(credentials["username"], "user")
            self.assertEqual(credentials["password"], "pass")
            self.assertEqual(credentials["company_id"], web_login.DEFAULT_COMPANY_ID)
            self.assertEqual(credentials["profile_id"], web_login.DEFAULT_PROFILE_ID)

    def test_rejects_loose_permissions_without_leaking(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "login.json"
            path.write_text(
                json.dumps({"username": "user", "password": "secret-pass"}),
                encoding="utf-8",
            )
            os.chmod(path, 0o644)
            with self.assertRaises(SystemExit) as caught:
                web_login._read_credentials_file(path)
        message = str(caught.exception)
        self.assertIn("chmod 600", message)
        self.assertNotIn("secret-pass", message)

    def test_missing_file_returns_none(self) -> None:
        self.assertIsNone(
            web_login._read_credentials_file(Path("/nonexistent/login.json"))
        )


class AnnotatedCsvTest(unittest.TestCase):
    def test_parse_annotated_csv_keeps_row_numbers_and_quotes(self) -> None:
        text = (
            "[row=1] 词根,品类,搜索词\n"
            '[row=2] tankini,泳衣,"tankini, ""quoted"" swim"\n'
            "[row=3] bikini,泳衣,plain term\n"
            "[row=5] ,,"
        )
        records = sync_aba.parse_annotated_csv(text)
        self.assertEqual([row for row, _ in records], [1, 2, 3, 5])
        self.assertEqual(records[0][1], ["词根", "品类", "搜索词"])
        self.assertEqual(
            records[1][1],
            ["tankini", "泳衣", 'tankini, "quoted" swim'],
        )
        self.assertEqual(records[3][1], ["", "", ""])

    def test_column_name(self) -> None:
        self.assertEqual(sync_aba._column_name(1), "A")
        self.assertEqual(sync_aba._column_name(26), "Z")
        self.assertEqual(sync_aba._column_name(27), "AA")
        self.assertEqual(sync_aba._column_name(100), "CV")


class RootMatchingTest(unittest.TestCase):
    ROOTS = (
        Root("swim", "泳衣"),
        Root("swim suit", "泳衣"),
        Root("bikini", "泳衣"),
    )

    def test_match_root_prefers_longest_match(self) -> None:
        self.assertEqual(
            sync_aba.match_root("SWIM SUIT for women", self.ROOTS), 1
        )
        self.assertEqual(sync_aba.match_root("swimsuit", self.ROOTS), 0)
        self.assertEqual(sync_aba.match_root("bikini set", self.ROOTS), 2)
        self.assertIsNone(sync_aba.match_root("dress", self.ROOTS))

    def test_merge_terms_keeps_best_rank_and_display(self) -> None:
        fetched = {
            "swim": {
                "swim suit for women": (10, "SWIM SUIT for women"),
                "swimsuit": (20, "swimsuit"),
            },
            "swim suit": {"swim suit for women": (8, "swim suit for women")},
            "bikini": {
                "bikini set": (5, "bikini set"),
                "swim bikini": (7, "swim bikini"),
            },
        }
        merged = sync_aba.merge_terms(fetched, list(self.ROOTS))
        self.assertEqual(merged["swim suit for women"], (8, 1, "swim suit for women"))
        self.assertEqual(merged["swimsuit"], (20, 0, "swimsuit"))
        self.assertEqual(merged["bikini set"], (5, 2, "bikini set"))
        self.assertEqual(merged["swim bikini"], (7, 2, "swim bikini"))


class LarkRetryTest(unittest.TestCase):
    def test_context_deadline_is_retryable(self) -> None:
        message = (
            '{"ok": false, "error": {"message": "Post \\"https://accounts.feishu.cn'
            '/oauth/v3/token\\": context deadline exceeded"}}'
        )
        self.assertTrue(sync_aba._is_retryable_lark_error(message))

    def test_permission_error_is_not_retryable(self) -> None:
        message = '{"ok": false, "error": {"message": "permission denied"}}'
        self.assertFalse(sync_aba._is_retryable_lark_error(message))


class ReadRootsCategoryTest(unittest.TestCase):
    ROWS = {
        1: ["词根", "品类"],
        2: ["bathing suit", "泳衣"],
        3: ["dress", "连衣裙"],
        4: ["bikini", " 泳衣 "],
        5: ["", ""],
    }

    def _read(self, **kwargs):
        with (
            patch.object(sync_aba, "_sheet_meta", return_value=(5, 2)),
            patch.object(sync_aba, "_read_rows", return_value=dict(self.ROWS)),
        ):
            return sync_aba.read_roots("token", identity="bot", **kwargs)

    def test_without_category_returns_all_roots(self) -> None:
        roots = self._read()
        self.assertEqual([root.text for root in roots], ["bathing suit", "dress", "bikini"])
        self.assertEqual(roots[1].category, "连衣裙")

    def test_category_filters_and_trims(self) -> None:
        roots = self._read(category="泳衣")
        self.assertEqual([root.text for root in roots], ["bathing suit", "bikini"])
        self.assertTrue(all(root.category == "泳衣" for root in roots))

    def test_unknown_category_raises(self) -> None:
        with self.assertRaises(sync_aba.AbaSyncError) as raised:
            self._read(category="鞋")
        self.assertIn("鞋", str(raised.exception))

    def test_category_without_column_raises(self) -> None:
        rows = {1: ["词根"], 2: ["bathing suit"], 3: ["bikini"], 4: [""], 5: [""]}
        with (
            patch.object(sync_aba, "_sheet_meta", return_value=(5, 1)),
            patch.object(sync_aba, "_read_rows", return_value=rows),
        ):
            with self.assertRaises(sync_aba.AbaSyncError) as raised:
                sync_aba.read_roots("token", identity="bot", category="泳衣")
        self.assertIn("品类", str(raised.exception))


class SyncFlowTest(unittest.TestCase):
    ROOTS = (Root("swim", "泳衣"), Root("swim suit", "泳衣"))
    HEADERS = ["词根", "品类", "搜索词", "2026.10.11-10.17"]
    EXISTING = {
        1: ["词根", "品类", "搜索词", "2026.10.11-10.17"],
        2: ["swim", "泳衣", "swimsuit", "123"],
    }

    def _patch_common(self):
        return (
            patch.object(sync_aba, "load_session", return_value=object()),
            patch.object(sync_aba, "read_roots", return_value=list(self.ROOTS)),
            patch.object(
                sync_aba,
                "_read_rank_sheet",
                return_value=(dict(self.EXISTING), list(self.HEADERS), 50_000, 60),
            ),
            patch.object(
                sync_aba,
                "_sheet_meta",
                return_value=(50_000, 60),
            ),
            patch.object(
                sync_aba,
                "_pick_week",
                return_value=(date(2026, 10, 18), date(2026, 10, 24)),
            ),
            patch.object(
                sync_aba,
                "candidate_weeks",
                return_value=[(date(2026, 10, 18), date(2026, 10, 24))],
            ),
        )

    def _fetched(self, _session, term, *_args, **_kwargs):
        if term == "swim":
            return {
                "swimsuit": (40, "swimsuit"),
                "swim dress": (30, "swim dress"),
            }
        return {"swim suit for women": (8, "swim suit for women")}

    def test_dry_run_summary(self) -> None:
        patches = self._patch_common()
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        with patch.object(sync_aba, "fetch_term_ranks", side_effect=self._fetched):
            summary = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", dry_run=True
            )
        self.assertEqual(summary["week"], "2026年10月24日")
        self.assertEqual(summary["new_terms"], 2)
        self.assertEqual(summary["updated_terms"], 1)
        self.assertEqual(summary["column"], "D")
        self.assertEqual(summary["last_row"], 4)
        self.assertTrue(summary["dry_run"])

    def test_category_is_passed_to_read_roots(self) -> None:
        patcher = patch.object(
            sync_aba, "read_roots", return_value=list(self.ROOTS)
        )
        roots_mock = patcher.start()
        self.addCleanup(patcher.stop)
        common = self._patch_common()
        patches = (common[0], *common[2:])  # 跳过已单独启动的 read_roots
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        with patch.object(sync_aba, "fetch_term_ranks", side_effect=self._fetched):
            sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", category="泳衣", dry_run=True
            )
        self.assertEqual(roots_mock.call_args.kwargs.get("category"), "泳衣")

    def test_target_sheet_overrides_category_grouping(self) -> None:
        read_patcher = patch.object(
            sync_aba,
            "_read_rank_sheet",
            return_value=({1: list(self.HEADERS)}, list(self.HEADERS), 50_000, 60),
        )
        read_mock = read_patcher.start()
        self.addCleanup(read_patcher.stop)
        common = self._patch_common()
        for item in (common[0], common[1], common[3], common[4], common[5]):
            item.start()
            self.addCleanup(item.stop)
        with patch.object(sync_aba, "fetch_term_ranks", side_effect=self._fetched):
            sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token",
                dry_run=True,
                target_sheet="连衣裙-2026Q1",
            )
        self.assertEqual(
            read_mock.call_args.kwargs.get("sheet"), "连衣裙-2026Q1"
        )

    def test_backfill_until_limits_weeks(self) -> None:
        patches = self._patch_common()
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        with patch.object(sync_aba, "fetch_term_ranks", side_effect=self._fetched):
            summary = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token",
                dry_run=True,
                backfill_year=2026,
                backfill_until="2026-05-16",
            )
        self.assertEqual(summary["weeks"], 20)
        weeks = [item["week"] for item in summary["details"]]
        self.assertEqual(len(weeks), 20)
        self.assertEqual(weeks[0], "2026年1月3日")
        self.assertEqual(weeks[-1], "2026年5月16日")

    def test_skip_if_no_roots_returns_before_loading_session(self) -> None:
        with (
            patch.object(sync_aba, "read_roots", return_value=[]) as roots_mock,
            patch.object(sync_aba, "_load_session_for_run") as session_mock,
        ):
            summary = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", skip_if_no_roots=True
            )
        self.assertTrue(summary["skipped"])
        self.assertEqual(summary["reason"], "no_roots")
        self.assertTrue(roots_mock.call_args.kwargs.get("allow_empty"))
        session_mock.assert_not_called()

    def test_write_appends_rows_and_new_week_column(self) -> None:
        calls: list[tuple[list[str], object]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append((args, payload))
            return {"ok": True}

        patches = self._patch_common()
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        with patch.object(sync_aba, "fetch_term_ranks", side_effect=self._fetched), \
                patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            summary = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", identity="bot"
            )

        self.assertEqual(summary["new_terms"], 2)
        ranges = [args[args.index("--range") + 1] for args, _ in calls if "--range" in args]
        self.assertIn("D1", ranges)
        self.assertIn("A3:C4", ranges)
        self.assertIn("D2:D4", ranges)
        # 最新一周插在 D 列前，已有周列整体右移
        insert_calls = [args for args, _ in calls if "+dim-insert" in args]
        self.assertEqual(
            insert_calls,
            [[
                "sheets", "+dim-insert",
                "--spreadsheet-token", "token",
                "--sheet-name", "泳衣",
                "--position", "D",
                "--count", "1",
            ]],
        )

        row_payload = next(
            payload for args, payload in calls
            if "--range" in args and args[args.index("--range") + 1] == "A3:C4"
        )
        self.assertEqual(
            row_payload,
            [
                [{"value": "swim"}, {"value": "泳衣"}, {"value": "swim dress"}],
                [{"value": "swim suit"}, {"value": "泳衣"},
                 {"value": "swim suit for women"}],
            ],
        )
        week_payload = next(
            payload for args, payload in calls
            if "--range" in args and args[args.index("--range") + 1] == "D2:D4"
        )
        self.assertEqual(week_payload, [[{"value": 40}], [{"value": 30}], [{"value": 8}]])

    def test_auto_catchup_writes_missing_recent_weeks(self) -> None:
        calls: list[tuple[list[str], object]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append((args, payload))
            return {"ok": True}

        patches = (
            patch.object(sync_aba, "load_session", return_value=object()),
            patch.object(sync_aba, "read_roots", return_value=list(self.ROOTS)),
            patch.object(
                sync_aba,
                "_read_rank_sheet",
                return_value=(
                    {1: ["词根", "品类", "搜索词"]},
                    ["词根", "品类", "搜索词"],
                    50_000,
                    100,
                ),
            ),
            patch.object(sync_aba, "_sheet_meta", return_value=(50_000, 60)),
            patch.object(
                sync_aba,
                "candidate_weeks",
                return_value=[
                    (date(2026, 10, 18), date(2026, 10, 24)),
                    (date(2026, 10, 11), date(2026, 10, 17)),
                ],
            ),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        with patch.object(
            sync_aba,
            "fetch_term_ranks",
            return_value={"swim suit for women": (8, "swim suit for women")},
        ), patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            result = sync_aba.sync_feishu_aba_search_terms(spreadsheet_token="token")

        self.assertEqual(result["week"], "2026年10月24日")
        self.assertEqual(
            [item["week"] for item in result["weeks"]],
            ["2026年10月17日", "2026年10月24日"],
        )
        self.assertEqual(result["new_terms"], 1)
        ranges = [
            args[args.index("--range") + 1]
            for args, _ in calls if "--range" in args
        ]
        # 先补第 42 周（D 列），再补第 43 周（插到 D，第 42 周右移到 E）
        self.assertEqual(ranges.count("D1"), 2)
        self.assertEqual(ranges.count("D2:D2"), 2)

    def test_skip_if_complete(self) -> None:
        headers = [*self.HEADERS, "2026年10月24日"]
        existing = {
            1: headers,
            2: ["swim", "泳衣", "swimsuit", "40"],
            3: ["swim", "泳衣", "swim dress", "30"],
            4: ["swim suit", "泳衣", "swim suit for women", "8"],
        }
        patches = (
            patch.object(sync_aba, "load_session", return_value=object()),
            patch.object(sync_aba, "read_roots", return_value=list(self.ROOTS)),
            patch.object(
                sync_aba,
                "_read_rank_sheet",
                return_value=(existing, headers, 50_000, 60),
            ),
            patch.object(
                sync_aba,
                "_pick_week",
                return_value=(date(2026, 10, 18), date(2026, 10, 24)),
            ),
            patch.object(
                sync_aba,
                "candidate_weeks",
                return_value=[(date(2026, 10, 18), date(2026, 10, 24))],
            ),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        with patch.object(sync_aba, "fetch_term_ranks", side_effect=self._fetched), \
                patch.object(
                    sync_aba,
                    "_read_column",
                    return_value={2: "40", 3: "30", 4: "8"},
                ) as read_column, \
                patch.object(sync_aba, "run_lark", side_effect=AssertionError("不应写飞书")):
            summary = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", skip_if_complete=True
            )
        read_column.assert_called_once()
        self.assertTrue(summary["skipped"])

    def test_rewrite_existing_week_column_overwrites_with_blanks(self) -> None:
        headers = [*self.HEADERS, "2026年10月24日"]
        calls: list[tuple[list[str], object]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append((args, payload))
            return {"ok": True}

        common = self._patch_common()
        patches = (
            common[0],
            common[1],
            patch.object(
                sync_aba,
                "_read_rank_sheet",
                return_value=(dict(self.EXISTING), headers, 50_000, 60),
            ),
            common[3],
            common[4],
            common[5],
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        with patch.object(sync_aba, "fetch_term_ranks", side_effect=self._fetched), \
                patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", skip_if_complete=True, force=True
            )

        clear_calls = [args for args, _ in calls if "+cells-clear" in args]
        self.assertEqual(clear_calls, [])
        week_calls = [
            (args, payload) for args, payload in calls
            if "--range" in args and args[args.index("--range") + 1] == "E2:E4"
        ]
        self.assertEqual(len(week_calls), 1)
        _, payload = week_calls[0]
        self.assertEqual(
            payload,
            [[{"value": 40}], [{"value": 30}], [{"value": 8}]],
        )


class SheetGroupsTest(unittest.TestCase):
    ROOTS = (
        Root("swim", "泳衣"),
        Root("swimsuit", "泳衣"),
        Root("bikini", "泳衣"),
        Root("tankini", "泳衣"),
    )

    def test_default_sheet_per_category(self) -> None:
        with patch.dict(os.environ, {sync_aba.SHEET_GROUPS_ENV: ""}):
            groups = sync_aba._sheet_groups(list(self.ROOTS))
        self.assertEqual(groups, [("泳衣", [0, 1, 2, 3])])

    def test_default_groups_split_by_category(self) -> None:
        roots = [
            Root("swim", "泳衣"),
            Root("dress", "连衣裙"),
            Root("bikini", "泳衣"),
        ]
        with patch.dict(os.environ, {sync_aba.SHEET_GROUPS_ENV: ""}):
            groups = sync_aba._sheet_groups(roots)
        self.assertEqual(groups, [("泳衣", [0, 2]), ("连衣裙", [1])])

    def test_default_groups_put_blank_category_in_uncategorized(self) -> None:
        roots = [Root("swim", ""), Root("dress", "连衣裙")]
        with patch.dict(os.environ, {sync_aba.SHEET_GROUPS_ENV: ""}):
            groups = sync_aba._sheet_groups(roots)
        self.assertEqual(
            groups, [(sync_aba.UNCATEGORIZED_SHEET, [0]), ("连衣裙", [1])]
        )

    def test_configured_groups_and_unconfigured_roots_go_to_other(self) -> None:
        config = json.dumps(
            {"排名表-swim": ["swim"], "排名表-其他": ["bikini"]},
            ensure_ascii=False,
        )
        with patch.dict(os.environ, {sync_aba.SHEET_GROUPS_ENV: config}):
            groups = sync_aba._sheet_groups(list(self.ROOTS))
        self.assertEqual(
            groups,
            [("排名表-swim", [0]), ("排名表-其他", [2, 1, 3])],
        )

    def test_unknown_root_in_config_is_ignored(self) -> None:
        config = json.dumps({"排名表-swim": ["swim", "not-a-root"]})
        with patch.dict(os.environ, {sync_aba.SHEET_GROUPS_ENV: config}):
            groups = sync_aba._sheet_groups(list(self.ROOTS))
        self.assertEqual(
            groups, [("排名表-swim", [0, 1, 2, 3])]
        )

    def test_duplicate_root_raises(self) -> None:
        config = json.dumps({"排名表-a": ["swim"], "排名表-b": ["SWIM"]})
        with patch.dict(os.environ, {sync_aba.SHEET_GROUPS_ENV: config}):
            with self.assertRaises(sync_aba.AbaSyncError):
                sync_aba._sheet_groups(list(self.ROOTS))

    def test_invalid_json_raises(self) -> None:
        with patch.dict(os.environ, {sync_aba.SHEET_GROUPS_ENV: "not json"}):
            with self.assertRaises(sync_aba.AbaSyncError):
                sync_aba._sheet_groups(list(self.ROOTS))


class MultiSheetWriteTest(unittest.TestCase):
    ROOTS = (Root("swim", "泳衣"), Root("bikini", "泳衣"))
    GROUPS = [("排名表-swim", [0]), ("排名表-其他", [1])]
    HEADERS = ["词根", "品类", "搜索词", "2026.10.11-10.17"]

    def _read_rank_sheet(self, _token, *, identity, sheet=sync_aba.RANK_SHEET):
        if sheet == "排名表-swim":
            rows = {
                1: list(self.HEADERS),
                2: ["swim", "泳衣", "swimsuit", "123"],
            }
        else:
            rows = {1: list(self.HEADERS)}
        return rows, list(self.HEADERS), 50_000, 60

    def _fetched(self, _session, term, *_args, **_kwargs):
        if term == "swim":
            return {
                "swimsuit": (40, "swimsuit"),
                "swim dress": (30, "swim dress"),
            }
        return {"bikini for women": (8, "bikini for women")}

    def _run(self, **kwargs):
        calls: list[tuple[list[str], object]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append((args, payload))
            return {"ok": True}

        patches = (
            patch.object(sync_aba, "load_session", return_value=object()),
            patch.object(sync_aba, "read_roots", return_value=list(self.ROOTS)),
            patch.object(sync_aba, "_read_rank_sheet", side_effect=self._read_rank_sheet),
            patch.object(
                sync_aba,
                "_sheet_meta",
                return_value=(50_000, 60),
            ),
            patch.object(
                sync_aba,
                "_pick_week",
                return_value=(date(2026, 10, 18), date(2026, 10, 24)),
            ),
            patch.object(
                sync_aba,
                "candidate_weeks",
                return_value=[(date(2026, 10, 18), date(2026, 10, 24))],
            ),
            patch.dict(
                os.environ,
                {
                    sync_aba.SHEET_GROUPS_ENV: json.dumps(
                        {
                            "排名表-swim": ["swim"],
                            "排名表-其他": ["bikini"],
                        },
                        ensure_ascii=False,
                    )
                },
            ),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        with patch.object(sync_aba, "fetch_term_ranks", side_effect=self._fetched), \
                patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            summary = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", **kwargs
            )
        return summary, calls

    def test_dry_run_reports_per_sheet(self) -> None:
        summary, calls = self._run(dry_run=True)
        self.assertEqual(summary["new_terms"], 2)
        self.assertEqual(summary["updated_terms"], 1)
        sheets = {item["sheet"]: item for item in summary["sheets"]}
        self.assertEqual(sheets["排名表-swim"]["new_terms"], 1)
        self.assertEqual(sheets["排名表-swim"]["last_row"], 3)
        self.assertEqual(sheets["排名表-其他"]["new_terms"], 1)
        self.assertEqual(sheets["排名表-其他"]["last_row"], 2)
        self.assertEqual(calls, [])

    def test_write_routes_rows_to_owning_sheet(self) -> None:
        summary, calls = self._run()
        self.assertEqual(summary["new_terms"], 2)

        def ranges(sheet):
            return [
                args[args.index("--range") + 1]
                for args, _ in calls
                if "--range" in args
                and args[args.index("--sheet-name") + 1] == sheet
            ]

        swim_ranges = ranges("排名表-swim")
        other_ranges = ranges("排名表-其他")
        self.assertIn("D1", swim_ranges)
        self.assertIn("A3:C3", swim_ranges)
        self.assertIn("D2:D3", swim_ranges)
        self.assertIn("D1", other_ranges)
        self.assertIn("A2:C2", other_ranges)
        self.assertIn("D2:D2", other_ranges)

        swim_rows = next(
            payload for args, payload in calls
            if "--range" in args
            and args[args.index("--sheet-name") + 1] == "排名表-swim"
            and args[args.index("--range") + 1] == "A3:C3"
        )
        self.assertEqual(
            swim_rows,
            [[{"value": "swim"}, {"value": "泳衣"}, {"value": "swim dress"}]],
        )
        other_rows = next(
            payload for args, payload in calls
            if "--range" in args
            and args[args.index("--sheet-name") + 1] == "排名表-其他"
            and args[args.index("--range") + 1] == "A2:C2"
        )
        self.assertEqual(
            other_rows,
            [[{"value": "bikini"}, {"value": "泳衣"},
              {"value": "bikini for women"}]],
        )


class BackfillFlowTest(unittest.TestCase):
    ROOTS = (Root("swim", "泳衣"),)
    HEADERS = ["词根", "品类", "搜索词"]
    EXISTING = {1: ["词根", "品类", "搜索词"]}
    WEEKS = [
        (date(2025, 12, 28), date(2026, 1, 3)),
        (date(2026, 1, 4), date(2026, 1, 10)),
    ]

    def _patch_common(self):
        patches = (
            patch.object(sync_aba, "load_session", return_value=object()),
            patch.object(sync_aba, "read_roots", return_value=list(self.ROOTS)),
            patch.object(
                sync_aba,
                "_read_rank_sheet",
                return_value=(dict(self.EXISTING), list(self.HEADERS), 50_000, 60),
            ),
            patch.object(
                sync_aba,
                "_sheet_meta",
                return_value=(50_000, 60),
            ),
            patch.object(sync_aba, "iso_year_weeks", return_value=list(self.WEEKS)),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_backfill_dry_run_counts_new_terms_once(self) -> None:
        self._patch_common()

        def fetched(_session, _term, week_start, *_args, **_kwargs):
            if week_start == date(2025, 12, 28):
                return {"swim suit": (10, "swim suit"), "swimsuit": (20, "swimsuit")}
            return {"swim suit": (8, "swim suit"), "swim dress": (30, "swim dress")}

        with patch.object(sync_aba, "fetch_term_ranks", side_effect=fetched), \
                patch.object(
                    sync_aba, "run_lark",
                    side_effect=AssertionError("dry-run 不应写飞书"),
                ):
            result = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", backfill_year=2026, dry_run=True
            )

        self.assertEqual(result["weeks"], 2)
        self.assertEqual(result["new_terms_total"], 3)
        self.assertEqual(result["details"][0]["new_terms"], 2)
        self.assertEqual(result["details"][1]["new_terms"], 1)
        self.assertEqual(result["failed_weeks"], [])
        self.assertEqual(result["empty_weeks"], [])

    def test_backfill_from_resumes_at_requested_week(self) -> None:
        self._patch_common()

        def fetched(_session, _term, *_args, **_kwargs):
            return {"swim suit": (10, "swim suit")}

        with patch.object(sync_aba, "fetch_term_ranks", side_effect=fetched), \
                patch.object(
                    sync_aba, "run_lark",
                    side_effect=AssertionError("dry-run 不应写飞书"),
                ):
            result = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token",
                backfill_year=2026,
                backfill_from="2026-01-07",
                dry_run=True,
            )

        self.assertEqual(result["weeks"], 1)
        self.assertEqual(result["details"][0]["week"], "2026年1月10日")

    def test_backfill_from_requires_backfill_year(self) -> None:
        self._patch_common()
        with self.assertRaises(sync_aba.AbaSyncError) as raised:
            sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token",
                report_week="2026-01-07",
                backfill_from="2026-01-07",
                dry_run=True,
            )
        self.assertIn("--backfill-year", str(raised.exception))

    def test_backfill_skips_failed_and_empty_weeks(self) -> None:
        self._patch_common()

        def fetched(_session, _term, week_start, *_args, **_kwargs):
            if week_start == date(2025, 12, 28):
                raise RuntimeError("接口异常")
            return {}

        with patch.object(sync_aba, "fetch_term_ranks", side_effect=fetched):
            result = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", backfill_year=2026, dry_run=True
            )

        self.assertEqual(result["failed_weeks"][0]["week"], "2026年1月3日")
        self.assertEqual(result["empty_weeks"], ["2026年1月10日"])
        self.assertEqual(result["details"], [])

    def test_backfill_writes_one_column_per_week(self) -> None:
        self._patch_common()
        calls: list[tuple[list[str], object]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append((args, payload))
            return {"ok": True}

        def fetched(_session, _term, week_start, *_args, **_kwargs):
            if week_start == date(2025, 12, 28):
                return {"swim suit": (10, "swim suit")}
            return {"swim suit": (8, "swim suit"), "swim dress": (30, "swim dress")}

        with patch.object(sync_aba, "fetch_term_ranks", side_effect=fetched), \
                patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            result = sync_aba.sync_feishu_aba_search_terms(
                spreadsheet_token="token", backfill_year=2026
            )

        self.assertEqual(result["written_weeks"], 2)
        self.assertEqual(result["new_terms_total"], 2)
        ranges = [
            args[args.index("--range") + 1]
            for args, _ in calls if "--range" in args
        ]
        # 第 1 周先写 D 列；第 2 周插到 D，第 1 周右移，最终 D 是第 2 周
        self.assertEqual(ranges.count("D1"), 2)
        self.assertIn("A2:C2", ranges)
        self.assertIn("A3:C3", ranges)
        self.assertIn("D2:D2", ranges)
        self.assertIn("D2:D3", ranges)
        week_two = next(
            payload for args, payload in calls
            if "--range" in args and args[args.index("--range") + 1] == "D2:D3"
        )
        self.assertEqual(week_two, [[{"value": 8}], [{"value": 30}]])

    def test_backfill_keeps_week_columns_newest_first(self) -> None:
        headers = ["词根", "品类", "搜索词", "2026年第3周", "2026年第2周"]
        # 新周始终插在最左（D 列）
        self.assertEqual(sync_aba._week_insert_index(headers, "2026年第4周"), 3)
        # 比所有已有周都旧时排到最右
        self.assertEqual(sync_aba._week_insert_index(headers, "2026年第1周"), 5)
        # 跨年按 (年, 周) 比较
        self.assertEqual(sync_aba._week_insert_index(headers, "2025年第52周"), 5)
        # 空表直接放 D 列
        self.assertEqual(
            sync_aba._week_insert_index(["词根", "品类", "搜索词"], "2026年第1周"), 3
        )


class GrowSheetTest(unittest.TestCase):
    """单表 >50,000 行支持：+dim-insert 自动扩容与单元格预算。"""

    def _meta(self, sheet, rows, cols):
        def fake_meta(_token, sheet_name, *, identity="bot"):
            self.assertEqual(sheet_name, sheet)
            return rows, cols

        return fake_meta

    def test_ensure_sheet_meta_creates_missing_category_sheet(self) -> None:
        calls: list[list[str]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append(args)
            return {"ok": True}

        with patch.object(
            sync_aba,
            "_sheet_meta",
            side_effect=[
                sync_aba.AbaSyncError("工作簿中找不到子表: 泳衣"),
                (50_000, 20),
            ],
        ), patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            rows, cols = sync_aba._ensure_sheet_meta(
                "token", "泳衣", identity="bot"
            )
        self.assertEqual((rows, cols), (50_000, 20))
        created = next(args for args in calls if "+sheet-create" in args)
        self.assertEqual(created[created.index("--title") + 1], "泳衣")
        self.assertEqual(created[created.index("--row-count") + 1], "50000")
        header = next(args for args in calls if "+cells-set" in args)
        self.assertEqual(header[header.index("--range") + 1], "A1:C1")

    def test_ensure_sheet_meta_writes_key_headers_after_create(self) -> None:
        payloads: list[object] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            if "+cells-set" in args:
                payloads.append(payload)
            return {"ok": True}

        with patch.object(
            sync_aba,
            "_sheet_meta",
            side_effect=[
                sync_aba.AbaSyncError("工作簿中找不到子表: 连衣裙"),
                (50_000, 20),
            ],
        ), patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            sync_aba._ensure_sheet_meta("token", "连衣裙", identity="bot")
        self.assertEqual(
            payloads,
            [[[{"value": "词根"}, {"value": "品类"}, {"value": "搜索词"}]]],
        )

    def test_no_growth_when_grid_is_big_enough(self) -> None:
        calls: list[list[str]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append(args)
            return {"ok": True}

        with patch.object(
            sync_aba, "_sheet_meta", side_effect=self._meta("排名表", 60_000, 60)
        ), patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            rows, cols = sync_aba._grow_sheet(
                "token",
                "排名表",
                need_rows=59_822,
                need_columns=40,
                identity="bot",
            )
        self.assertEqual((rows, cols), (60_000, 60))
        self.assertEqual(calls, [])

    def test_grows_rows_in_chunks_at_sheet_tail(self) -> None:
        calls: list[list[str]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append(args)
            return {"ok": True}

        with patch.object(
            sync_aba, "_sheet_meta", side_effect=self._meta("排名表", 50_000, 60)
        ), patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            rows, cols = sync_aba._grow_sheet(
                "token",
                "排名表",
                need_rows=59_822,
                need_columns=40,
                identity="bot",
            )
        self.assertEqual((rows, cols), (60_000, 60))
        insert = next(args for args in calls if "+dim-insert" in args)
        # position=当前行数 → 新空行落在表尾
        self.assertEqual(
            insert[insert.index("--position") + 1:insert.index("--position") + 3],
            ["50000", "--count"],
        )
        self.assertEqual(insert[insert.index("--count") + 1], "10000")

    def test_grows_columns_by_letter(self) -> None:
        calls: list[list[str]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append(args)
            return {"ok": True}

        with patch.object(
            sync_aba, "_sheet_meta", side_effect=self._meta("排名表", 50_000, 60)
        ), patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            sync_aba._grow_sheet(
                "token",
                "排名表",
                need_rows=100,
                need_columns=61,
                identity="bot",
            )
        insert = next(args for args in calls if "+dim-insert" in args)
        self.assertEqual(
            insert[insert.index("--position") + 1:insert.index("--position") + 3],
            ["BH", "--count"],
        )
        self.assertEqual(insert[insert.index("--count") + 1], "20")

    def test_write_week_grows_sheet_beyond_50k_rows(self) -> None:
        """写入 5 万行以上的数据行时应自动扩容而不是报错。"""
        headers = ["词根", "品类", "搜索词"] + ["2026年10月24日"]
        existing = {1: list(headers)}
        state = sync_aba.RankSheetState(
            rows=dict(existing),
            headers=list(headers),
            grid_rows=50_000,
            grid_columns=60,
            row_by_key={},
            last_data_row=1,
        )
        merged = {f"term-{index}": (index, 0, f"term-{index}") for index in range(59_000)}
        calls: list[list[str]] = []

        def fake_lark(args, payload=None, *, identity="bot"):
            calls.append(args)
            return {"ok": True}

        with patch.object(
            sync_aba, "_read_column", return_value={}
        ), patch.object(
            sync_aba, "_sheet_meta", side_effect=self._meta("排名表", 50_000, 60)
        ), patch.object(sync_aba, "run_lark", side_effect=fake_lark):
            summary = sync_aba._write_sheet_week(
                "token",
                [Root("swim", "泳衣")],
                merged,
                state,
                "2026年10月24日",
                skip_if_complete=False,
                force=False,
                dry_run=False,
                identity="bot",
            )
        self.assertEqual(summary["last_row"], 59_001)
        insert = next(args for args in calls if "+dim-insert" in args)
        self.assertEqual(insert[insert.index("--count") + 1], "10000")

    def test_write_week_rejects_cell_limit(self) -> None:
        headers = ["词根", "品类", "搜索词"] + [
            f"w{index}" for index in range(1, 98)
        ]
        state = sync_aba.RankSheetState(
            rows={1: list(headers)},
            headers=list(headers),
            grid_rows=50_000,
            grid_columns=100,
            row_by_key={},
            last_data_row=1,
        )
        merged = {f"term-{index}": (index, 0, f"term-{index}") for index in range(60_000)}
        with patch.object(sync_aba, "run_lark", side_effect=AssertionError("不应写飞书")):
            with self.assertRaises(sync_aba.AbaSyncError) as raised:
                sync_aba._write_sheet_week(
                    "token",
                    [Root("swim", "泳衣")],
                    merged,
                    state,
                    "2026年10月24日",
                    skip_if_complete=False,
                    force=False,
                    dry_run=False,
                    identity="bot",
                )
        self.assertIn("单元格上限", str(raised.exception))


class WeekColumnGuardTest(unittest.TestCase):
    def test_column_for_matches_equivalent_legacy_label(self) -> None:
        state = sync_aba.RankSheetState(
            rows={},
            headers=["词根", "品类", "搜索词", "2026年第43周"],
            grid_rows=100,
            grid_columns=4,
            row_by_key={},
            last_data_row=1,
            sheet_name="泳衣",
        )
        self.assertEqual(state.column_for("2026年10月24日"), 3)

    def test_column_for_rejects_duplicate_equivalent_week_labels(self) -> None:
        state = sync_aba.RankSheetState(
            rows={},
            headers=[
                "词根", "品类", "搜索词",
                "2026年10月24日", "2026年第43周",
            ],
            grid_rows=100,
            grid_columns=5,
            row_by_key={},
            last_data_row=1,
            sheet_name="泳衣",
        )
        with self.assertRaises(sync_aba.AbaSyncError) as raised:
            state.column_for("2026年10月24日")
        self.assertIn("D, E", str(raised.exception))

    def test_load_rank_state_rejects_duplicate_week_before_writing(self) -> None:
        headers = [
            "词根", "品类", "搜索词",
            "2026年10月24日", "2026年10月24日",
        ]
        with patch.object(
            sync_aba,
            "_read_rank_sheet",
            return_value=({1: headers}, headers, 100, 5),
        ), patch.object(sync_aba, "_write_header") as write_header:
            with self.assertRaises(sync_aba.AbaSyncError) as raised:
                sync_aba._load_rank_state("tok", identity="bot", sheet="泳衣")
        self.assertIn("周列重复", str(raised.exception))
        write_header.assert_not_called()


class RepairWeekHeadersTest(unittest.TestCase):
    def test_infers_corrupted_header_from_neighbor(self) -> None:
        headers = ["词根", "品类", "搜索词", "7/25/2026", "2026年10月24日"]
        with patch.object(sync_aba, "_write_header") as write_header:
            repairs = sync_aba._repair_week_headers(
                "tok", "泳衣", headers, identity="bot", write=True
            )
        self.assertEqual(headers[3], "2026年10月31日")
        self.assertEqual(repairs, [(4, "2026年10月31日")])
        write_header.assert_called_once_with(
            "tok", 4, "2026年10月31日", identity="bot", sheet="泳衣"
        )

    def test_dry_run_repairs_memory_without_writing(self) -> None:
        headers = ["词根", "品类", "搜索词", "7/25/2026", "2026年10月24日"]
        with patch.object(sync_aba, "_write_header") as write_header:
            sync_aba._repair_week_headers(
                "tok", "泳衣", headers, identity="bot", write=False
            )
        self.assertEqual(headers[3], "2026年10月31日")
        write_header.assert_not_called()

    def test_blank_and_valid_headers_untouched(self) -> None:
        headers = [
            "词根", "品类", "搜索词", "", "2026年10月24日", "2026年10月17日",
        ]
        with patch.object(sync_aba, "_write_header") as write_header:
            repairs = sync_aba._repair_week_headers(
                "tok", "泳衣", headers, identity="bot", write=True
            )
        self.assertEqual(repairs, [])
        self.assertEqual(headers[3], "")
        write_header.assert_not_called()

    def test_no_valid_header_returns_empty(self) -> None:
        headers = ["词根", "品类", "搜索词", "a", "b"]
        with patch.object(sync_aba, "_write_header") as write_header:
            repairs = sync_aba._repair_week_headers(
                "tok", "泳衣", headers, identity="bot", write=True
            )
        self.assertEqual(repairs, [])
        write_header.assert_not_called()

    def test_custom_text_header_is_not_treated_as_corrupt(self) -> None:
        headers = [
            "词根", "品类", "搜索词", "2026.10.11-10.17", "2026年10月24日",
        ]
        with patch.object(sync_aba, "_write_header") as write_header:
            repairs = sync_aba._repair_week_headers(
                "tok", "泳衣", headers, identity="bot", write=True
            )
        self.assertEqual(repairs, [])
        self.assertEqual(headers[3], "2026.10.11-10.17")
        write_header.assert_not_called()


class AutoLoginTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.credentials = self.tmp / "lingxing-login.json"
        self.credentials.write_text(
            '{"username": "user", "password": "secret"}', encoding="utf-8"
        )
        self.credentials.chmod(0o600)
        self.session_file = self.tmp / "lingxing-ads-session.json"

    def _session(self) -> AbaSession:
        return AbaSession(
            cookie="cookie", csrf_token="csrf", company_id="1", profile_id="2"
        )

    def test_missing_session_without_credentials_raises(self) -> None:
        missing = self.tmp / "no-credentials.json"
        env = {"LINGXING_ERP_CREDENTIALS_FILE": str(missing)}
        with patch.dict(os.environ, env), patch.object(
            sync_aba,
            "load_session",
            side_effect=sync_aba.AbaSessionError("领星网页会话文件不存在"),
        ):
            with self.assertRaises(sync_aba.AbaSessionError) as raised:
                sync_aba._load_session_for_run(self.session_file, accurate=3)
        self.assertIn("未配置自动登录凭证", str(raised.exception))

    def test_missing_session_runs_headless_login(self) -> None:
        session = self._session()
        completed = subprocess.CompletedProcess([], 0, stdout="会话已写入\n", stderr="")
        env = {"LINGXING_ERP_CREDENTIALS_FILE": str(self.credentials)}
        with patch.dict(os.environ, env), patch.object(
            sync_aba,
            "load_session",
            side_effect=[sync_aba.AbaSessionError("缺失"), session],
        ) as load_session, patch.object(
            sync_aba.subprocess, "run", return_value=completed
        ) as run:
            result = sync_aba._load_session_for_run(self.session_file, accurate=3)
        self.assertIs(result, session)
        command = run.call_args.args[0]
        self.assertIn("--headless", command)
        self.assertEqual(
            command[command.index("--credentials-file") + 1], str(self.credentials)
        )
        self.assertEqual(command[command.index("--path") + 1], str(self.session_file))
        self.assertEqual(load_session.call_count, 2)

    def test_expired_session_triggers_login(self) -> None:
        old, new = self._session(), self._session()
        completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        env = {"LINGXING_ERP_CREDENTIALS_FILE": str(self.credentials)}
        with patch.dict(os.environ, env), patch.object(
            sync_aba, "load_session", side_effect=[old, new]
        ), patch.object(
            sync_aba, "fetch_page", side_effect=sync_aba.AbaAuthError("登录态已失效")
        ), patch.object(
            sync_aba.subprocess, "run", return_value=completed
        ):
            result = sync_aba._load_session_for_run(self.session_file, accurate=3)
        self.assertIs(result, new)

    def test_sms_relay_file_is_passed_through(self) -> None:
        session = self._session()
        completed = subprocess.CompletedProcess([], 0, stdout="会话已写入\n", stderr="")
        relay = self.tmp / "lingxing-sms-code.txt"
        env = {
            "LINGXING_ERP_CREDENTIALS_FILE": str(self.credentials),
            "ABA_SMS_RELAY_FILE": str(relay),
        }
        with patch.dict(os.environ, env), patch.object(
            sync_aba,
            "load_session",
            side_effect=[sync_aba.AbaSessionError("缺失"), session],
        ), patch.object(sync_aba.subprocess, "run", return_value=completed) as run:
            sync_aba._load_session_for_run(self.session_file, accurate=3)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--sms-relay-file") + 1], str(relay))

    def test_probe_network_error_keeps_session(self) -> None:
        session = self._session()
        env = {"LINGXING_ERP_CREDENTIALS_FILE": str(self.credentials)}
        with patch.dict(os.environ, env), patch.object(
            sync_aba, "load_session", return_value=session
        ), patch.object(
            sync_aba, "fetch_page", side_effect=RuntimeError("network timeout")
        ), patch.object(
            sync_aba.subprocess, "run", side_effect=AssertionError("不应触发自动登录")
        ):
            result = sync_aba._load_session_for_run(self.session_file, accurate=3)
        self.assertIs(result, session)

    def test_login_failure_reports_captcha(self) -> None:
        completed = subprocess.CompletedProcess(
            [], 1, stdout="", stderr="领星登录超时：滑块未完成或页面未跳转\n"
        )
        env = {"LINGXING_ERP_CREDENTIALS_FILE": str(self.credentials)}
        with patch.dict(os.environ, env), patch.object(
            sync_aba,
            "load_session",
            side_effect=sync_aba.AbaSessionError("缺失"),
        ), patch.object(sync_aba.subprocess, "run", return_value=completed):
            with self.assertRaises(sync_aba.AbaSessionError) as raised:
                sync_aba._load_session_for_run(self.session_file, accurate=3)
        self.assertIn("自动登录失败", str(raised.exception))
        self.assertIn("滑块", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
