"""事项 174：卖家精灵自家父 ASIN 评论日期口径、跟踪清单、每日状态与配额测试。"""
from __future__ import annotations

import argparse
import contextlib
import io
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SQL = ROOT / "sql"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import backfill_sellersprite_own_review_dates as backfill  # noqa: E402
import manage_sellersprite_own_review_targets as targets_cli  # noqa: E402
import sync_sellersprite_own_reviews as own  # noqa: E402
import sync_sellersprite_own_reviews_daily as daily  # noqa: E402

UTC = timezone.utc


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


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


class _Ctx:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *exc):
        return False


def _review(day: date, star: int = 5, title: str = "Good", content: str = "Nice") -> dict:
    """构造 local_date == day 的 SellerSprite 日期型样本（上海时区编码 16:00 UTC）。"""
    encode_day = day - timedelta(days=1)
    return {
        "date": _ms(datetime(encode_day.year, encode_day.month, encode_day.day, 16, tzinfo=UTC)),
        "star": star,
        "title": title,
        "content": content,
        "skus": ["Size: M"],
    }


class DateDecodingTest(unittest.TestCase):
    def test_shanghai_midnight_sample_restores_frontend_date(self) -> None:
        # B0HMV8VSKL 2026-11-24 样本：1795449600000 = 2026-11-23 16:00 UTC
        raw = _ms(datetime(2026, 11, 23, 16, 0, tzinfo=UTC))
        decoded = own.decode_own_review_date(raw, "US")
        self.assertEqual(decoded["published_at"], datetime(2026, 11, 23, 16, 0, tzinfo=UTC))
        self.assertEqual(decoded["source_tz"], "Asia/Shanghai")
        self.assertEqual(decoded["local_date"], date(2026, 11, 24))
        self.assertEqual(decoded["date_precision"], "date_only")
        self.assertEqual(decoded["raw_date"], str(raw))
        parsed = own._parse_own_review(
            "B0HMV8VSKL",
            {"date": raw, "star": 3, "title": "ok", "content": "x"},
            marketplace="US",
        )
        self.assertEqual(parsed["review_date"], date(2026, 11, 23))
        self.assertEqual(parsed["local_date"], date(2026, 11, 24))

    def test_us_site_midnight_dst_and_standard(self) -> None:
        summer = _ms(datetime(2026, 7, 1, 7, 0, tzinfo=UTC))  # PDT midnight
        d_summer = own.decode_own_review_date(summer, "US")
        self.assertEqual(d_summer["source_tz"], "America/Los_Angeles")
        self.assertEqual(d_summer["local_date"], date(2026, 7, 1))
        self.assertEqual(d_summer["date_precision"], "date_only")
        winter = _ms(datetime(2026, 12, 10, 8, 0, tzinfo=UTC))  # PST midnight
        d_winter = own.decode_own_review_date(winter, "US")
        self.assertEqual(d_winter["source_tz"], "America/Los_Angeles")
        self.assertEqual(d_winter["local_date"], date(2026, 12, 10))
        self.assertEqual(d_winter["date_precision"], "date_only")

    def test_uk_dst_midnight_and_true_timestamp_site_local_date(self) -> None:
        # UK 夏令时 2026-07-02 00:00 BST = 2026-07-01 23:00 UTC
        uk_midnight = _ms(datetime(2026, 7, 1, 23, 0, tzinfo=UTC))
        decoded = own.decode_own_review_date(uk_midnight, "UK")
        self.assertEqual(decoded["source_tz"], "Europe/London")
        self.assertEqual(decoded["local_date"], date(2026, 7, 2))
        self.assertEqual(decoded["date_precision"], "date_only")
        # 真实时间戳：US 2026-12-10 03:30 UTC 是 LA 12-09 19:30
        ts = _ms(datetime(2026, 12, 10, 3, 30, tzinfo=UTC))
        d_us = own.decode_own_review_date(ts, "US")
        self.assertEqual(d_us["date_precision"], "timestamp")
        self.assertEqual(d_us["source_tz"], "UTC")
        self.assertEqual(d_us["local_date"], date(2026, 12, 9))
        d_uk = own.decode_own_review_date(ts, "UK")
        self.assertEqual(d_uk["local_date"], date(2026, 12, 10))

    def test_seconds_iso_strings_and_invalid(self) -> None:
        seconds = _ms(datetime(2026, 11, 23, 16, 0, tzinfo=UTC)) // 1000
        decoded = own.decode_own_review_date(seconds, "US")
        self.assertEqual(decoded["local_date"], date(2026, 11, 24))
        iso = own.decode_own_review_date("2026-12-10T03:30:00Z", "US")
        self.assertEqual(iso["local_date"], date(2026, 12, 9))
        self.assertEqual(iso["date_precision"], "timestamp")
        date_only = own.decode_own_review_date("2026-12-10", "US")
        self.assertEqual(date_only["local_date"], date(2026, 12, 10))
        self.assertIsNone(own.decode_own_review_date(None))
        self.assertIsNone(own.decode_own_review_date("bad"))


    def test_unknown_zero_utc_hours_keep_review_date(self) -> None:
        for hour in (4, 5):
            raw = _ms(datetime(2026, 12, 10, hour, 0, tzinfo=UTC))
            decoded = own.decode_own_review_date(raw, "US")
            self.assertEqual(decoded["source_tz"], "UTC")
            self.assertEqual(decoded["local_date"], date(2026, 12, 10))
            self.assertEqual(decoded["date_precision"], "date_only")
            self.assertEqual(
                decoded["published_at"], datetime(2026, 12, 10, hour, 0, tzinfo=UTC)
            )
        # 非整点 04:00:01 UTC 仍是真实时间戳，按站点当地日期换算
        real = _ms(datetime(2026, 12, 10, 4, 0, 1, tzinfo=UTC))
        decoded_real = own.decode_own_review_date(real, "US")
        self.assertEqual(decoded_real["date_precision"], "timestamp")
        self.assertEqual(decoded_real["local_date"], date(2026, 12, 9))

    def test_whitespace_fractional_negative_and_iso_variants(self) -> None:
        base = _ms(datetime(2026, 11, 23, 16, 0, tzinfo=UTC))
        for raw in (base, str(base), f" {base} ", f"{base}.0", f"{base}.000"):
            decoded = own.decode_own_review_date(raw, "US")
            self.assertEqual(decoded["local_date"], date(2026, 11, 24))
            self.assertEqual(decoded["source_tz"], "Asia/Shanghai")
            self.assertEqual(decoded["published_at"], datetime(2026, 11, 23, 16, 0, tzinfo=UTC))
        # 负数按秒级时间戳（绝对值 <= 1e10），-1 秒 = 1969-12-31 23:59:59 UTC
        neg = own.decode_own_review_date("-1", "US")
        self.assertEqual(neg["published_at"], datetime(1969, 12, 31, 23, 59, 59, tzinfo=UTC))
        self.assertEqual(neg["date_precision"], "timestamp")
        # 毫秒级精确换算（不因浮点丢失毫秒）
        precise = own.decode_own_review_date("1795449600123", "US")
        self.assertEqual(
            precise["published_at"],
            datetime(2026, 11, 23, 16, 0, 0, 123000, tzinfo=UTC),
        )
        # ISO 带偏移/无偏移/Z 统一 UTC 后按站点日期
        for text, expected in (
            ("2026-12-10T03:30:00Z", date(2026, 12, 9)),
            ("2026-12-10T11:30:00+08:00", date(2026, 12, 9)),
            ("2026-12-10 03:30:00", date(2026, 12, 9)),
            ("2026-12-10", date(2026, 12, 10)),
        ):
            decoded = own.decode_own_review_date(text, "US")
            self.assertIsNotNone(decoded)
            self.assertEqual(decoded["local_date"], expected)
        self.assertEqual(own.decode_own_review_date("2026-12-10", "US")["date_precision"], "date_only")
        self.assertIsNone(own.decode_own_review_date("2026-02-30", "US"))
        self.assertIsNone(own.decode_own_review_date("   ", "US"))


class _InsertConnection:
    def __init__(self):
        self.rows: list[tuple] = []
        self.commits = 0

    def execute(self, sql, params=None):
        if "INSERT INTO stg.sellersprite_own_parent_review" in sql:
            self.rows.append(params)
        return _Cursor()

    def commit(self):
        self.commits += 1


class DetailUpsertTest(unittest.TestCase):
    def test_daily_backfill_flag_and_existing_columns_preserved(self) -> None:
        conn = _InsertConnection()
        latest = date(2026, 12, 15)
        # 12-15 当日发现 -> is_backfill False；12-13 迟到 -> True；12-10 窗口外 -> skip
        items = [
            _review(date(2026, 12, 15), 5, "a", "a"),
            _review(date(2026, 12, 13), 2, "b", "b"),
            _review(date(2026, 12, 10), 1, "c", "c"),
        ]
        inserted, skipped = own._upsert_own_reviews(
            conn,
            parent_asin="B0TEST1234",
            items=items,
            cutoff=date(2026, 12, 12),
            report_month=date(2026, 12, 1),
            run_id=9,
            marketplace="US",
            backfill_new=False,
            late_before=latest,
        )
        self.assertEqual((inserted, skipped), (2, 1))
        # 列顺序: ...14 date增强列: published_at,raw_date,source_tz,local_date,date_precision,is_backfill,payload
        latest_row = conn.rows[0]
        late_row = conn.rows[1]
        self.assertEqual(latest_row[-2], False)
        self.assertEqual(late_row[-2], True)
        self.assertEqual(late_row[17], date(2026, 12, 13))
        self.assertEqual(late_row[16], "Asia/Shanghai")
        self.assertEqual(late_row[18], "date_only")
        sql_text = conn.rows and ""
        # 已有行保留 first_seen_at / is_backfill，不在冲突更新列表里
        # （通过调用 _upsert_own_reviews 的实际 SQL 行为由源码断言）
        import inspect

        source = inspect.getsource(own._upsert_own_reviews)
        update_block = source.split("ON CONFLICT (marketplace, parent_asin, review_fingerprint) DO UPDATE SET", 1)[1].split('"""', 1)[0]
        self.assertNotIn("first_seen_at=", update_block)
        self.assertNotIn("is_backfill=", update_block)


class WindowAndBudgetTest(unittest.TestCase):
    def test_target_dates_local_timezone_and_recheck(self) -> None:
        # 北京 2026-12-16 16:05 = UTC 08:05；US 当地 12-16 00:05，昨日 12-15
        now = datetime(2026, 12, 16, 8, 5, tzinfo=UTC)
        today, yesterday, start, dates = daily.target_dates_for_marketplace(
            "US", now_utc=now, recheck_days=7
        )
        self.assertEqual(today, date(2026, 12, 16))
        self.assertEqual(yesterday, date(2026, 12, 15))
        self.assertEqual(start, date(2026, 12, 9))
        self.assertEqual(len(dates), 7)
        uk_today, uk_yesterday, uk_start, uk_dates = daily.target_dates_for_marketplace(
            "UK", now_utc=now, recheck_days=7
        )
        self.assertEqual(uk_today, date(2026, 12, 16))
        self.assertEqual(uk_yesterday, date(2026, 12, 15))
        self.assertEqual(uk_dates[-1], date(2026, 12, 15))
        with self.assertRaises(ValueError):
            daily.target_dates_for_marketplace("US", now_utc=now, recheck_days=0)

    def test_plan_default_no_monthly_reserve_and_dynamic_selection(self) -> None:
        # owner 决定停用月报：默认不再预留 1775，每日默认 120 次。
        # 动态模式：不再按最坏 3 页预选 40 个，而是最多尝试 min(target, requested, budget)
        # = 100 个父体，实际按剩余预算逐个继续；每父 1 页时 120 次可覆盖全部 100 个。
        plan = daily.build_daily_plan(
            used_this_month=0,
            monthly_report_done=False,
            target_count=100,
        )
        self.assertEqual(plan["available_auto_budget"], 3800)
        self.assertEqual(plan["monthly_report_reserve_held"], 0)
        self.assertEqual(plan["available_for_daily"], 3800)
        self.assertEqual(plan["daily_request_budget"], 120)
        self.assertEqual(plan["max_parents_by_budget"], 120)
        self.assertEqual(plan["worst_case_parents_by_budget"], 40)
        self.assertEqual(plan["selected_parents"], 100)
        self.assertEqual(plan["deferred_parents"], 0)
        self.assertTrue(plan["planned_dynamic"])
        self.assertFalse(plan["budget_limited"])
        self.assertFalse(plan["no_daily_budget"])

    def test_plan_budget_less_than_targets_marks_budget_limited(self) -> None:
        plan = daily.build_daily_plan(
            used_this_month=0,
            monthly_report_done=True,
            target_count=100,
            max_requests=10,
        )
        self.assertEqual(plan["daily_request_budget"], 10)
        self.assertEqual(plan["selected_parents"], 10)
        self.assertEqual(plan["deferred_parents"], 90)
        self.assertEqual(plan["max_parents_by_budget"], 10)
        self.assertEqual(plan["worst_case_parents_by_budget"], 3)
        self.assertTrue(plan["budget_limited"])

    def test_plan_explicit_monthly_reserve_still_honored(self) -> None:
        plan = daily.build_daily_plan(
            used_this_month=0,
            monthly_report_done=False,
            target_count=100,
            max_requests=60,
            monthly_report_reserve=1775,
        )
        self.assertEqual(plan["monthly_report_reserve_held"], 1775)
        self.assertEqual(plan["available_for_daily"], 2025)
        self.assertEqual(plan["daily_request_budget"], 60)
        self.assertEqual(plan["selected_parents"], 60)
        self.assertEqual(plan["deferred_parents"], 40)
        self.assertEqual(plan["worst_case_parents_by_budget"], 20)
        self.assertTrue(plan["budget_limited"])

    def test_plan_after_monthly_report_frees_reserve(self) -> None:
        plan = daily.build_daily_plan(
            used_this_month=1775,
            monthly_report_done=True,
            target_count=100,
            max_requests=60,
        )
        self.assertEqual(plan["monthly_report_reserve_held"], 0)
        self.assertEqual(plan["available_for_daily"], 2025)
        self.assertEqual(plan["daily_request_budget"], 60)
        self.assertEqual(plan["selected_parents"], 60)
        self.assertEqual(plan["deferred_parents"], 40)

    def test_plan_no_daily_budget_when_auto_budget_used_up(self) -> None:
        plan = daily.build_daily_plan(
            used_this_month=3800,
            monthly_report_done=False,
            target_count=10,
        )
        self.assertEqual(plan["available_auto_budget"], 0)
        self.assertEqual(plan["monthly_report_reserve_held"], 0)
        self.assertEqual(plan["daily_request_budget"], 0)
        self.assertEqual(plan["selected_parents"], 0)
        self.assertEqual(plan["deferred_parents"], 10)
        self.assertTrue(plan["no_daily_budget"])
        self.assertTrue(plan["budget_limited"])

    def test_plan_respects_explicit_parent_limit(self) -> None:
        plan = daily.build_daily_plan(
            used_this_month=0,
            monthly_report_done=True,
            target_count=100,
            requested_parents=7,
            max_requests=60,
        )
        self.assertEqual(plan["selected_parents"], 7)
        self.assertEqual(plan["deferred_parents"], 93)
        self.assertFalse(plan["budget_limited"])


class DeriveStatusTest(unittest.TestCase):
    def _base(self, **overrides):
        kwargs = dict(
            marketplace="US",
            parent_asin="B0TEST1234",
            business_tz="America/Los_Angeles",
            local_today=date(2026, 12, 16),
            target_dates=[date(2026, 12, 15)],
            expected_start_date=date(2026, 12, 9),
            expected_end_date=date(2026, 12, 15),
            pages_done=1,
            source_total=0,
            rows_fetched=0,
            fetched_by_date={},
            detail_rows_by_date={date(2026, 12, 15): 0},
            natural_end=True,
            crossed_date_cutoff=False,
            observed_min_date=None,
            observed_newest_date=None,
            batch_id="run-1:US:B0TEST1234",
        )
        kwargs.update(overrides)
        return kwargs

    def test_no_reviews_is_complete_with_real_zero(self) -> None:
        rows = daily.derive_daily_statuses(**self._base())
        row = rows[0]
        self.assertEqual(row["coverage_status"], "complete")
        self.assertEqual(row["new_review_count"], 0)
        self.assertEqual(row["low_star_count"], 0)
        self.assertEqual(
            row["star_counts"], {"1": 0, "2": 0, "3": 0, "4": 0, "5": 0}
        )
        self.assertTrue(row["reconciled"])
        self.assertEqual(row["covered_until"], date(2026, 12, 15))

    def test_star_counts_and_low_star(self) -> None:
        day = date(2026, 12, 15)
        items = [
            {"review_fingerprint": "a", "star": 1},
            {"review_fingerprint": "b", "star": 3},
            {"review_fingerprint": "c", "star": 5},
            {"review_fingerprint": "c", "star": 5},  # 同指纹去重
        ]
        rows = daily.derive_daily_statuses(
            **self._base(
                source_total=3,
                rows_fetched=3,
                fetched_by_date={day: items},
                detail_rows_by_date={day: 3},
            )
        )
        row = rows[0]
        self.assertEqual(row["new_review_count"], 3)
        self.assertEqual(row["low_star_count"], 2)
        self.assertEqual(
            row["star_counts"], {"1": 1, "2": 0, "3": 1, "4": 0, "5": 1}
        )

    def test_missing_pages_are_partial_with_null_counts(self) -> None:
        day = date(2026, 12, 15)
        rows = daily.derive_daily_statuses(
            **self._base(
                pages_done=2,
                source_total=100,
                rows_fetched=40,
                fetched_by_date={day: [{"review_fingerprint": "a", "star": 5}]},
                detail_rows_by_date={day: 1},
                natural_end=False,
                crossed_date_cutoff=False,
                observed_min_date=day,
                observed_newest_date=day,
            )
        )
        row = rows[0]
        self.assertEqual(row["coverage_status"], "partial")
        self.assertIsNone(row["new_review_count"])
        self.assertIsNone(row["low_star_count"])
        self.assertIsNone(row["star_counts"])
        self.assertIn("翻页未覆盖", row["reason"])
        self.assertFalse(row["reconciled"])

    def test_read_failure_is_failed_with_null_counts(self) -> None:
        rows = daily.derive_daily_statuses(
            **self._base(
                pages_done=1,
                detail_rows_by_date=None,
                natural_end=False,
                failure_status="failed",
                failure_reason="读取失败：TimeoutError: timeout",
            )
        )
        row = rows[0]
        self.assertEqual(row["coverage_status"], "failed")
        self.assertIsNone(row["new_review_count"])
        self.assertIsNone(row["star_counts"])
        self.assertEqual(row["reason"], "读取失败：TimeoutError: timeout")

    def test_all_zero_placeholder_with_total_mismatch_is_not_complete(self) -> None:
        rows = daily.derive_daily_statuses(
            **self._base(
                source_total=5,
                rows_fetched=0,
                natural_end=True,
                detail_rows_by_date={date(2026, 12, 15): 0},
            )
        )
        row = rows[0]
        self.assertEqual(row["coverage_status"], "partial")
        self.assertIn("total=5", row["reason"])
        self.assertIsNone(row["new_review_count"])

    def test_mismatched_detail_rows_is_partial(self) -> None:
        day = date(2026, 12, 15)
        rows = daily.derive_daily_statuses(
            **self._base(
                source_total=1,
                rows_fetched=1,
                fetched_by_date={day: [{"review_fingerprint": "a", "star": 4}]},
                detail_rows_by_date={day: 0},
            )
        )
        self.assertEqual(rows[0]["coverage_status"], "partial")
        self.assertIn("明细对账不一致", rows[0]["reason"])
        self.assertIsNone(rows[0]["new_review_count"])

    def test_older_observed_date_crosses_window_and_marks_complete(self) -> None:
        day1 = date(2026, 12, 14)
        day2 = date(2026, 12, 15)
        rows = daily.derive_daily_statuses(
            **self._base(
                target_dates=[day1, day2],
                source_total=3,
                rows_fetched=3,
                fetched_by_date={
                    day1: [{"review_fingerprint": "a", "star": 4}],
                    day2: [{"review_fingerprint": "b", "star": 5}],
                },
                detail_rows_by_date={day1: 1, day2: 1},
                natural_end=False,
                crossed_date_cutoff=True,
                observed_min_date=date(2026, 12, 8),
                observed_newest_date=day2,
            )
        )
        self.assertEqual([r["coverage_status"] for r in rows], ["complete", "complete"])
        self.assertEqual([r["new_review_count"] for r in rows], [1, 1])
        self.assertEqual(rows[0]["covered_until"], day2)

    def test_uk_watermark_uses_raw_utc_bound_not_local_date(self) -> None:
        # UK 窗口起点 2026-12-14：最早可能时刻 = min(上海编码 12-13 16:00 UTC, UK 零点 12-14 00:00) = 12-13 16:00。
        # 只看到 16:30 的真实时间戳（local_date=12-13）不能证明 16:00 的日期型评论已抓到。
        day = date(2026, 12, 14)
        not_covered = daily.derive_daily_statuses(
            **self._base(
                marketplace="UK",
                business_tz="Europe/London",
                target_dates=[day],
                detail_rows_by_date={day: 0},
                natural_end=False,
                crossed_date_cutoff=False,
                observed_min_date=date(2026, 12, 13),
                observed_newest_date=date(2026, 12, 13),
                observed_min_published_at=datetime(2026, 12, 13, 16, 30, tzinfo=UTC),
            )
        )[0]
        self.assertEqual(not_covered["coverage_status"], "partial")
        self.assertIsNone(not_covered["new_review_count"])
        covered = daily.derive_daily_statuses(
            **self._base(
                marketplace="UK",
                business_tz="Europe/London",
                target_dates=[day],
                detail_rows_by_date={day: 0},
                natural_end=False,
                crossed_date_cutoff=False,
                observed_min_date=date(2026, 12, 14),
                observed_newest_date=date(2026, 12, 14),
                observed_min_published_at=datetime(2026, 12, 13, 16, 0, tzinfo=UTC),
            )
        )[0]
        # 恰好等于 bound 仍不算越过；但 natural_end 为假且 source_total=0? base total=0 rows=0 时
        # 不应冒进 complete：watermark < bound 才是严格水位。
        self.assertEqual(covered["coverage_status"], "partial")
        strict = daily.derive_daily_statuses(
            **self._base(
                marketplace="UK",
                business_tz="Europe/London",
                target_dates=[day],
                detail_rows_by_date={day: 0},
                natural_end=False,
                crossed_date_cutoff=False,
                observed_min_date=date(2026, 12, 13),
                observed_newest_date=date(2026, 12, 14),
                observed_min_published_at=datetime(2026, 12, 13, 15, 59, tzinfo=UTC),
            )
        )[0]
        self.assertEqual(strict["coverage_status"], "complete")
        self.assertEqual(strict["new_review_count"], 0)

    def test_incomplete_empty_page_marks_all_ended_dates_partial_null(self) -> None:
        day1 = date(2026, 12, 14)
        day2 = date(2026, 12, 15)
        rows = daily.derive_daily_statuses(
            **self._base(
                target_dates=[day1, day2],
                pages_done=2,
                source_total=5,
                rows_fetched=1,
                fetched_by_date={day2: [{"review_fingerprint": "a", "star": 5}]},
                detail_rows_by_date={day1: 0, day2: 1},
                natural_end=False,
                crossed_date_cutoff=False,
                observed_min_date=day2,
                observed_newest_date=day2,
                observed_min_published_at=datetime(2026, 12, 14, 17, 0, tzinfo=UTC),
                incomplete_empty_page=True,
                failure_status="partial",
                failure_reason="返回空页但接口未自然结束，空页不能视为真实 0",
            )
        )
        self.assertEqual([r["coverage_status"] for r in rows], ["partial", "partial"])
        for row in rows:
            self.assertIsNone(row["new_review_count"])
            self.assertIsNone(row["low_star_count"])
            self.assertIsNone(row["star_counts"])
            self.assertIn("空页", row["reason"])

    def test_budget_exhausted_after_covered_newer_date_keeps_it_complete(self) -> None:
        day1 = date(2026, 12, 14)
        day2 = date(2026, 12, 15)
        rows = daily.derive_daily_statuses(
            **self._base(
                target_dates=[day1, day2],
                pages_done=2,
                source_total=100,
                rows_fetched=1,
                fetched_by_date={day2: [{"review_fingerprint": "a", "star": 4}]},
                detail_rows_by_date={day1: 0, day2: 1},
                natural_end=False,
                crossed_date_cutoff=False,
                observed_min_date=day2,
                observed_newest_date=day2,
                observed_min_published_at=datetime(2026, 12, 13, 17, 0, tzinfo=UTC),
                failure_status="partial",
                failure_reason="本班请求额度耗尽",
            )
        )
        by_date = {r["local_date"]: r for r in rows}
        self.assertEqual(by_date[day2]["coverage_status"], "complete")
        self.assertEqual(by_date[day2]["new_review_count"], 1)
        self.assertEqual(by_date[day1]["coverage_status"], "partial")
        self.assertIsNone(by_date[day1]["new_review_count"])
        self.assertIn("额度", by_date[day1]["reason"])

    def test_current_local_date_is_in_progress(self) -> None:
        today = date(2026, 12, 16)
        rows = daily.derive_daily_statuses(
            **self._base(
                target_dates=[today],
                natural_end=False,
                detail_rows_by_date=None,
            )
        )
        row = rows[0]
        self.assertEqual(row["coverage_status"], "in_progress")
        self.assertIsNone(row["new_review_count"])
        self.assertIn("尚未结束", row["reason"])


class _FetchClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def call(self, connection, **kwargs):
        self.calls.append(kwargs)
        value = self.pages[kwargs["arguments"]["page"]]
        if isinstance(value, Exception):
            raise value
        return value


class FetchWindowTest(unittest.TestCase):
    def test_natural_end_and_cross_window_stop(self) -> None:
        day = date(2026, 12, 15)
        client = _FetchClient(
            {
                1: {
                    "hasNextPage": True,
                    "page": 1,
                    "pages": 5,
                    "total": 100,
                    "items": [
                        _review(day, 5),
                        _review(date(2026, 12, 8), 2),
                    ],
                }
            }
        )
        stats = own.RunStats()
        with patch.object(daily, "_upsert_own_reviews", return_value=(1, 1)):
            outcome = daily.fetch_review_window(
                object(),
                client,
                marketplace="US",
                parent_asin="B0TEST1234",
                run_id=1,
                report_month=date(2026, 12, 1),
                window_start=date(2026, 12, 9),
                window_end=day,
                max_pages_per_parent=3,
                stats=stats,
            )
        self.assertEqual(outcome.pages_done, 1)
        self.assertTrue(outcome.crossed_date_cutoff)
        self.assertFalse(outcome.natural_end)
        self.assertEqual(outcome.observed_min_date, date(2026, 12, 8))
        self.assertEqual(stats.request_count, 1)

    def test_truncated_by_max_pages_not_natural(self) -> None:
        day = date(2026, 12, 15)
        page = {
            "hasNextPage": True,
            "pages": 5,
            "total": 100,
            "items": [_review(day, 5)],
        }
        client = _FetchClient({1: page, 2: page, 3: page})
        stats = own.RunStats()
        with patch.object(daily, "_upsert_own_reviews", return_value=(0, 0)):
            outcome = daily.fetch_review_window(
                object(),
                client,
                marketplace="US",
                parent_asin="B0TEST1234",
                run_id=1,
                report_month=date(2026, 12, 1),
                window_start=date(2026, 12, 9),
                window_end=day,
                max_pages_per_parent=2,
                stats=stats,
            )
        self.assertEqual(outcome.pages_done, 2)
        self.assertFalse(outcome.natural_end)
        self.assertFalse(outcome.crossed_date_cutoff)
        self.assertIsNone(outcome.failure_status)

    def test_empty_placeholder_with_has_next_is_not_natural(self) -> None:
        client = _FetchClient(
            {1: {"hasNextPage": True, "page": 1, "pages": 3, "total": 5, "items": []}}
        )
        with patch.object(daily, "_upsert_own_reviews", return_value=(0, 0)):
            outcome = daily.fetch_review_window(
                object(),
                client,
                marketplace="US",
                parent_asin="B0TEST1234",
                run_id=1,
                report_month=date(2026, 12, 1),
                window_start=date(2026, 12, 9),
                window_end=date(2026, 12, 15),
                max_pages_per_parent=3,
                stats=own.RunStats(),
            )
        self.assertFalse(outcome.natural_end)
        self.assertEqual(outcome.pages_done, 1)

    def test_uk_mixed_date_cross_page_does_not_skip_window_start_comment(self) -> None:
        # 页1尾部是 12-13 16:30 UTC 真实时间戳（UK local_date=12-13），按旧 local_date 判据会提前停止，
        # 漏掉页2里 12-13 16:00 UTC 的上海编码日期型评论（UK local_date=12-14, local_date==window_start）。
        page1_date = {
            "date": _ms(datetime(2026, 12, 14, 16, 0, tzinfo=UTC)),
            "star": 5,
            "title": "newer-day",
            "content": "local 12-15",
        }
        page1_tail = {
            "date": _ms(datetime(2026, 12, 13, 16, 30, tzinfo=UTC)),
            "star": 4,
            "title": "tail",
            "content": "real timestamp local 12-13",
        }
        window_start_comment = _review(date(2026, 12, 14), 2, "boundary", "local 12-14 date_only")
        client = _FetchClient(
            {
                1: {
                    "hasNextPage": True,
                    "page": 1,
                    "pages": 2,
                    "total": 3,
                    "items": [page1_date, page1_tail],
                },
                2: {
                    "hasNextPage": False,
                    "page": 2,
                    "pages": 2,
                    "total": 3,
                    "items": [window_start_comment],
                },
            }
        )
        stats = own.RunStats()
        with patch.object(daily, "_upsert_own_reviews", return_value=(3, 0)):
            outcome = daily.fetch_review_window(
                object(),
                client,
                marketplace="UK",
                parent_asin="B0TEST5678",
                run_id=1,
                report_month=date(2026, 12, 1),
                window_start=date(2026, 12, 14),
                window_end=date(2026, 12, 15),
                max_pages_per_parent=3,
                stats=stats,
            )
        self.assertEqual(outcome.pages_done, 2)
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(outcome.natural_end)
        self.assertEqual(outcome.observed_min_date, date(2026, 12, 13))
        self.assertEqual(
            outcome.observed_min_published_at,
            datetime(2026, 12,13, 16, 0, tzinfo=UTC),
        )
        boundary_rows = outcome.fetched_by_date[date(2026, 12, 14)]
        self.assertEqual(len(boundary_rows), 1)
        self.assertEqual(boundary_rows[0]["title"], "boundary")
        rows = daily.derive_daily_statuses(
            marketplace="UK",
            parent_asin="B0TEST5678",
            business_tz="Europe/London",
            local_today=date(2026, 12, 16),
            target_dates=[date(2026, 12, 14), date(2026, 12, 15)],
            expected_start_date=date(2026, 12, 14),
            expected_end_date=date(2026, 12, 15),
            pages_done=outcome.pages_done,
            source_total=outcome.source_total,
            rows_fetched=outcome.rows_fetched,
            fetched_by_date=outcome.fetched_by_date,
            detail_rows_by_date={date(2026, 12, 14): 1, date(2026, 12, 15): 1},
            natural_end=outcome.natural_end,
            crossed_date_cutoff=outcome.crossed_date_cutoff,
            observed_min_date=outcome.observed_min_date,
            observed_newest_date=outcome.observed_newest_date,
            observed_min_published_at=outcome.observed_min_published_at,
            incomplete_empty_page=outcome.incomplete_empty_page,
            failure_status=outcome.failure_status,
            failure_reason=outcome.failure_reason,
        )
        by_date = {r["local_date"]: r for r in rows}
        self.assertEqual(by_date[date(2026, 12, 14)]["coverage_status"], "complete")
        self.assertEqual(by_date[date(2026, 12, 14)]["new_review_count"], 1)
        self.assertEqual(by_date[date(2026, 12, 15)]["new_review_count"], 1)

    def test_empty_page_after_some_pages_marks_partial_and_derive_not_complete(self) -> None:
        day = date(2026, 12, 15)
        client = _FetchClient(
            {
                1: {
                    "hasNextPage": True,
                    "page": 1,
                    "pages": 3,
                    "total": 5,
                    "items": [_review(day, 5, "ok", "page1")],
                },
                2: {"hasNextPage": True, "page": 2, "pages": 3, "total": 5, "items": []},
            }
        )
        with patch.object(daily, "_upsert_own_reviews", return_value=(1, 0)):
            outcome = daily.fetch_review_window(
                object(),
                client,
                marketplace="US",
                parent_asin="B0TEST1234",
                run_id=1,
                report_month=date(2026, 12, 1),
                window_start=date(2026, 12, 14),
                window_end=day,
                max_pages_per_parent=3,
                stats=own.RunStats(),
            )
        self.assertFalse(outcome.natural_end)
        self.assertTrue(outcome.incomplete_empty_page)
        self.assertEqual(outcome.failure_status, "partial")
        self.assertEqual(outcome.pages_done, 2)
        rows = daily.derive_daily_statuses(
            marketplace="US",
            parent_asin="B0TEST1234",
            business_tz="America/Los_Angeles",
            local_today=date(2026, 12, 16),
            target_dates=[date(2026, 12, 14), day],
            expected_start_date=date(2026, 12, 14),
            expected_end_date=day,
            pages_done=outcome.pages_done,
            source_total=outcome.source_total,
            rows_fetched=outcome.rows_fetched,
            fetched_by_date=outcome.fetched_by_date,
            detail_rows_by_date={date(2026, 12, 14): 0, day: 1},
            natural_end=outcome.natural_end,
            crossed_date_cutoff=outcome.crossed_date_cutoff,
            observed_min_date=outcome.observed_min_date,
            observed_newest_date=outcome.observed_newest_date,
            observed_min_published_at=outcome.observed_min_published_at,
            incomplete_empty_page=outcome.incomplete_empty_page,
            failure_status=outcome.failure_status,
            failure_reason=outcome.failure_reason,
        )
        self.assertEqual([r["coverage_status"] for r in rows], ["partial", "partial"])
        for row in rows:
            self.assertIsNone(row["new_review_count"])
            self.assertIn("空页", row["reason"])

    def test_budget_exhausted_after_page_is_partial(self) -> None:
        day = date(2026, 12, 15)
        client = _FetchClient(
            {
                1: {"hasNextPage": True, "pages": 5, "total": 100, "items": [_review(day, 5)]},
                2: own.BudgetExhausted("本班请求上限已到"),
            }
        )
        stats = own.RunStats()
        with patch.object(daily, "_upsert_own_reviews", return_value=(0, 0)):
            outcome = daily.fetch_review_window(
                object(),
                client,
                marketplace="US",
                parent_asin="B0TEST1234",
                run_id=1,
                report_month=date(2026, 12, 1),
                window_start=date(2026, 12, 9),
                window_end=day,
                max_pages_per_parent=3,
                stats=stats,
            )
        self.assertTrue(outcome.budget_exhausted)
        self.assertEqual(outcome.failure_status, "partial")
        self.assertIn("额度", outcome.failure_reason)

    def test_budget_exhausted_before_first_page_is_unknown(self) -> None:
        client = _FetchClient({1: own.BudgetExhausted("额度不足")})
        with patch.object(daily, "_upsert_own_reviews", return_value=(0, 0)):
            outcome = daily.fetch_review_window(
                object(),
                client,
                marketplace="US",
                parent_asin="B0TEST1234",
                run_id=1,
                report_month=date(2026, 12, 1),
                window_start=date(2026, 12, 9),
                window_end=date(2026, 12, 15),
                max_pages_per_parent=3,
                stats=own.RunStats(),
            )
        self.assertTrue(outcome.budget_exhausted)
        self.assertEqual(outcome.failure_status, "unknown")

    def test_read_error_is_failed(self) -> None:
        client = _FetchClient({1: RuntimeError("boom")})
        with contextlib.redirect_stdout(io.StringIO()):
            outcome = daily.fetch_review_window(
                object(),
                client,
                marketplace="US",
                parent_asin="B0TEST1234",
                run_id=1,
                report_month=date(2026, 12, 1),
                window_start=date(2026, 12, 9),
                window_end=date(2026, 12, 15),
                max_pages_per_parent=3,
                stats=own.RunStats(),
            )
        self.assertEqual(outcome.failure_status, "failed")
        self.assertIn("boom", outcome.failure_reason)


class _DailyRunConnection:
    def __init__(
        self,
        *,
        used=0,
        monthly_done=False,
        targets=(),
        fail_targets_sql=False,
        status_state=None,
    ):
        self.used = used
        self.monthly_done = monthly_done
        self.targets = list(targets)
        self.status = None
        self.run_details = None
        self.status_rows = []
        self.inserted_runs = 0
        self.attempts = []
        self.status_state = status_state if status_state is not None else {}
        self.status_sqls = []

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if "SELECT count(*) FROM meta.sellersprite_call_log" in normalized:
            return _Cursor((self.used,))
        if "SELECT EXISTS" in normalized and "sellersprite_market_monthly" in normalized:
            return _Cursor((self.monthly_done,))
        if "FROM mdm.sellersprite_own_review_target AS t" in normalized:
            return _Cursor(self.targets)
        if normalized.startswith("UPDATE mdm.sellersprite_own_review_target"):
            self.attempts.append({"now": params[0], "marketplace": params[1], "parent_asin": params[2]})
            return _Cursor()
        if "FROM meta.source_system AS ss" in normalized:
            return _Cursor((1, 2))
        if normalized.startswith("INSERT INTO meta.sync_run"):
            self.inserted_runs += 1
            return _Cursor((88,))
        if normalized.startswith("UPDATE meta.sync_run"):
            self.status = params[0]
            self.run_details = _jsonb_obj(params[7])
            return _Cursor()
        if normalized.startswith("SELECT status FROM meta.sync_run"):
            return _Cursor((self.status,) if self.status else None)
        if normalized.startswith("INSERT INTO dws.sellersprite_own_parent_review_daily"):
            self.status_rows.append(params)
            self.status_sqls.append(normalized)
            key = (params[0], params[1], params[2])
            guard = (
                "WHERE (EXCLUDED.coverage_status = 'complete' OR t.coverage_status <> 'complete')"
                in normalized
            )
            existing = self.status_state.get(key)
            if guard and existing is not None and existing[7] == "complete" and params[7] != "complete":
                return _Cursor()
            self.status_state[key] = params
            return _Cursor()
        if "FROM stg.sellersprite_own_parent_review" in normalized and "GROUP BY local_date" in normalized:
            return _Cursor([])
        if "INSERT INTO stg.sellersprite_own_parent_review" in normalized:
            return _Cursor()
        raise AssertionError(f"unexpected SQL: {normalized[:120]}")

    def commit(self):
        pass

    def rollback(self):
        pass

def _daily_args(**overrides):
    base = dict(
        month=None,
        marketplace="ALL",
        recheck_days=7,
        max_parents=None,
        max_pages_per_parent=3,
        monthly_budget=4000,
        protected_reserve=200,
        monthly_report_reserve=0,
        max_requests=120,
        interval_seconds=1.55,
        dry_run=False,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


class _BudgetedReviewClient:
    """按 max_requests 模拟真实客户端：每次请求前检查本班上限并计数。"""

    def __init__(
        self,
        *,
        pages_by_parent=None,
        created=None,
        error_parents=None,
        monthly_stop_after=None,
        **kwargs,
    ):
        self.max_requests = kwargs["max_requests"]
        self.run_requests = 0
        self.pages_by_parent = dict(pages_by_parent or {})
        self.error_parents = set(error_parents or ())
        self.monthly_stop_after = monthly_stop_after
        self.calls = []
        if created is not None:
            created.append(self)

    def call(self, connection, *, run_id, report_month, tool_name, arguments):
        parent = arguments["asin"]
        page = arguments["page"]
        if (
            self.monthly_stop_after is not None
            and self.run_requests >= self.monthly_stop_after
        ):
            raise own.BudgetExhausted(
                f"月度自动额度已到（模拟外部占用，阈值 {self.monthly_stop_after}）"
            )
        if self.run_requests >= self.max_requests:
            raise own.BudgetExhausted(
                f"本班请求上限 {self.max_requests} 已到，保留剩余任务给下次"
            )
        self.run_requests += 1
        self.calls.append((parent, page))
        if parent in self.error_parents:
            raise RuntimeError(f"模拟接口读失败: {parent}")
        pages = int(self.pages_by_parent.get(parent, 1))
        if pages <= 1:
            return {
                "hasNextPage": False,
                "page": 1,
                "pages": 1,
                "total": 0,
                "items": [],
            }
        return {
            "hasNextPage": page < pages,
            "page": page,
            "pages": pages,
            "total": 100,
            "items": [
                _review(
                    date(2026, 12, 15),
                    5,
                    title=f"{parent}-p{page}",
                    content=f"page {page}",
                )
            ],
        }


def _fake_upsert(connection, **kwargs):
    return (len(kwargs.get("items") or []), 0)


def _target_rows(count, *, prefix="B0TEST", attempts=None):
    rows = []
    attempts = attempts or {}
    for index in range(count):
        asin = f"{prefix}{index + 1:04d}"
        rows.append(
            (
                "US",
                asin,
                "manual",
                date(2026, 12, 1),
                None,
                attempts.get(asin),
            )
        )
    return rows


def _client_factory(
    pages_by_parent=None,
    created=None,
    error_parents=None,
    monthly_stop_after=None,
):
    def factory(**kwargs):
        return _BudgetedReviewClient(
            pages_by_parent=pages_by_parent,
            created=created,
            error_parents=error_parents,
            monthly_stop_after=monthly_stop_after,
            **kwargs,
        )

    return factory


def _run_daily_with_client(
    conn,
    *,
    client_factory,
    args=None,
    now_utc=None,
    stdout=None,
):
    now = now_utc or datetime(2026, 12, 16, 8, 5, tzinfo=UTC)
    output = stdout if stdout is not None else io.StringIO()
    with patch.object(
        daily, "database_connection", return_value=_Ctx(conn)
    ), patch.object(
        daily, "SellerSpriteClient", side_effect=client_factory
    ), patch.object(
        daily, "_upsert_own_reviews", side_effect=_fake_upsert
    ), contextlib.redirect_stdout(output):
        return daily.run_daily_sync(args or _daily_args(), now_utc=now)


def _wait_for_complete_status(conn, parent_asin):
    return [
        params
        for params in conn.status_rows
        if params[1] == parent_asin and params[7] == "complete"
    ]


def _statuses_of(conn, parent_asin, status):
    return [
        params
        for params in conn.status_rows
        if params[1] == parent_asin and params[7] == status
    ]


class DailyRunTest(unittest.TestCase):
    def test_empty_tracking_list_fails_loudly_without_api(self) -> None:
        conn = _DailyRunConnection(targets=[])
        with patch.object(
            daily, "database_connection", return_value=_Ctx(conn)
        ), patch.object(
            daily,
            "SellerSpriteClient",
            side_effect=AssertionError("空清单不得构造/调用 API 客户端"),
        ):
            with self.assertRaises(own.SellerSpriteError) as ctx:
                daily.run_daily_sync(_daily_args())
        self.assertIn("清单", str(ctx.exception))
        self.assertEqual(conn.status, "failed")
        self.assertIn("跟踪清单", _jsonb_obj(conn.run_details)["error"])

    def test_empty_tracking_list_dry_run_reports_missing(self) -> None:
        conn = _DailyRunConnection(targets=[])
        with patch.object(
            daily, "database_connection", return_value=_Ctx(conn)
        ), patch.object(
            daily,
            "SellerSpriteClient",
            side_effect=AssertionError("dry-run 不得调接口"),
        ):
            result = daily.run_daily_sync(_daily_args(dry_run=True))
        self.assertEqual(result["status"], "dry_run")
        self.assertTrue(result["empty_tracking_list"])
        self.assertEqual(conn.inserted_runs, 0)

    def test_no_budget_writes_explicit_unknown_statuses(self) -> None:
        conn = _DailyRunConnection(
            used=3800,
            monthly_done=False,
            targets=[
                ("US", "B0TEST1234", "manual", date(2026, 12, 1), None),
                ("UK", "B0TEST5678", "manual", date(2026, 12, 1), None),
            ],
        )
        with patch.object(
            daily, "database_connection", return_value=_Ctx(conn)
        ), patch.object(
            daily,
            "SellerSpriteClient",
            side_effect=AssertionError("无每日额度不得构造 API 客户端"),
        ):
            with self.assertRaises(own.SellerSpriteError):
                daily.run_daily_sync(
                    _daily_args(),
                    now_utc=datetime(2026, 12, 16, 8, 5, tzinfo=UTC),
                )
        self.assertEqual(conn.status, "partial")
        self.assertTrue(conn.status_rows)
        # 每条状态都应 unknown 且计数 NULL、reason 写明额度原因
        status_index = 7  # coverage_status 参数位置见 _upsert_daily_statuses
        for row in conn.status_rows:
            self.assertEqual(row[status_index], "unknown")
            self.assertIsNone(row[4])
            self.assertIsNone(row[5])
            self.assertIsNone(row[6])
            self.assertIn("额度", row[8])

    def test_selected_one_of_two_deferred_written_unknown(self) -> None:
        conn = _DailyRunConnection(
            used=0,
            monthly_done=True,
            targets=[
                ("US", "B0TEST1234", "manual", date(2026, 12, 1), None),
                ("US", "B0TEST5678", "manual", date(2026, 12, 1), None),
            ],
        )
        captured = {"deferred": [], "synced": []}

        def fake_sync(connection, client, **kwargs):
            captured["synced"].append(kwargs["target"].parent_asin)
            return {
                "marketplace": "US",
                "parent_asin": kwargs["target"].parent_asin,
                "budget_exhausted": False,
                "failure_status": None,
                "complete_dates": ["2026-12-15"],
            }

        def fake_unfetched(connection, targets_list, **kwargs):
            captured["deferred"].append(
                (targets_list[0].parent_asin, kwargs["coverage_status"], kwargs["reason"])
            )

        class _Client:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        with patch.object(
            daily, "database_connection", return_value=_Ctx(conn)
        ), patch.object(daily, "SellerSpriteClient", _Client), patch.object(
            daily, "sync_target_window", side_effect=fake_sync
        ), patch.object(
            daily, "_write_unfetched_statuses", side_effect=fake_unfetched
        ):
            result = daily.run_daily_sync(
                _daily_args(max_parents=1),
                now_utc=datetime(2026, 12, 16, 8, 5, tzinfo=UTC),
            )
        self.assertEqual(result["status"], "success")
        self.assertEqual(captured["synced"], ["B0TEST1234"])
        self.assertEqual(len(captured["deferred"]), 1)
        self.assertEqual(captured["deferred"][0][0], "B0TEST5678")
        self.assertEqual(captured["deferred"][0][1], "unknown")

    def test_uk_marketplace_filter_and_plan(self) -> None:
        conn = _DailyRunConnection(
            used=0,
            monthly_done=True,
            targets=[("UK", "B0TEST5678", "manual", date(2026, 12, 1), None)],
        )
        captured = {}

        class _Client:
            def __init__(self, **kwargs):
                captured["client"] = kwargs

        def fake_sync(connection, client, **kwargs):
            captured["marketplace"] = kwargs["target"].marketplace
            return {
                "marketplace": "UK",
                "parent_asin": "B0TEST5678",
                "budget_exhausted": False,
                "failure_status": None,
                "complete_dates": [],
            }

        with patch.object(
            daily, "database_connection", return_value=_Ctx(conn)
        ), patch.object(daily, "SellerSpriteClient", _Client), patch.object(
            daily, "sync_target_window", side_effect=fake_sync
        ):
            result = daily.run_daily_sync(
                _daily_args(marketplace="UK"),
                now_utc=datetime(2026, 12, 16, 8, 5, tzinfo=UTC),
            )
        self.assertEqual(captured["marketplace"], "UK")
        self.assertEqual(result["status"], "success")


class DynamicBudgetRotationTest(unittest.TestCase):
    def test_100_parents_one_page_each_budget_120_covers_all(self) -> None:
        conn = _DailyRunConnection(
            targets=_target_rows(100),
            monthly_done=True,
        )
        created = []
        output = io.StringIO()
        result = _run_daily_with_client(
            conn,
            client_factory=_client_factory(created=created),
            args=_daily_args(max_requests=120),
            stdout=output,
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["requests"], 100)
        self.assertEqual(created[0].max_requests, 120)
        self.assertEqual(created[0].run_requests, 100)
        self.assertEqual(len(conn.attempts), 100)
        # 动态继续：实际尝试 100 个，不在计划阶段按 3 页预选 40 个。
        self.assertEqual(result["plan"]["selected_parents"], 100)
        self.assertEqual(result["plan"]["deferred_parents"], 0)
        self.assertFalse(result["plan"]["budget_limited"])
        self.assertEqual(result["plan"]["parents_attempted"], 100)
        self.assertEqual(result["plan"]["parents_completed"], 100)
        self.assertEqual(result["plan"]["parents_partial"], 0)
        self.assertEqual(result["plan"]["requests_used"], 100)
        self.assertEqual(conn.run_details["plan"]["parents_completed"], 100)
        # 运行后必须打印回填后的实际计划（不是运行前的乐观预估）。
        self.assertIn("卖家精灵每日评论计划(实际)", output.getvalue())
        self.assertIn("selected_parents=100", output.getvalue())
        self.assertIn("parents_completed=100", output.getvalue())
        # 100 父 × 7 天全部 complete，计数为真实 0。
        self.assertEqual(len(conn.status_rows), 700)
        for params in conn.status_rows:
            self.assertEqual(params[7], "complete")
            self.assertEqual(params[4], 0)
            self.assertEqual(params[5], 0)

    def test_budget_10_of_100_completes_first_10_and_rotation_moves_on(self) -> None:
        conn = _DailyRunConnection(
            targets=_target_rows(100),
            monthly_done=True,
            status_state={},
        )
        result = _run_daily_with_client(
            conn,
            client_factory=_client_factory(),
            args=_daily_args(max_requests=10),
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["requests"], 10)
        self.assertEqual(result["plan"]["selected_parents"], 10)
        self.assertEqual(result["plan"]["deferred_parents"], 90)
        self.assertTrue(result["plan"]["budget_limited"])
        self.assertEqual(result["plan"]["parents_completed"], 10)
        # 只对实际尝试的 10 个父体更新 last_attempt_at。
        attempted = [item["parent_asin"] for item in conn.attempts]
        self.assertEqual(attempted, [f"B0TEST{i:04d}" for i in range(1, 11)])
        # 前 10 个全部 complete；其余 90 个未轮到写 unknown 且计数 NULL。
        for index in range(100):
            asin = f"B0TEST{index + 1:04d}"
            rows = [
                params
                for params in conn.status_rows
                if params[1] == asin
            ]
            self.assertEqual(len(rows), 7)
            expected = "complete" if index < 10 else "unknown"
            for params in rows:
                self.assertEqual(params[7], expected)
                if expected == "unknown":
                    self.assertIsNone(params[4])
                    self.assertIsNone(params[5])
                    self.assertIsNone(params[6])
                    self.assertIn("请求上限", params[8])
        # unknown 写入带防抹 complete 守卫。
        unknown_sqls = [
            sql
            for params, sql in zip(conn.status_rows, conn.status_sqls)
            if params[7] == "unknown"
        ]
        self.assertTrue(unknown_sqls)
        for sql in unknown_sqls:
            self.assertIn(
                "WHERE (EXCLUDED.coverage_status = 'complete' OR t.coverage_status <> 'complete')",
                sql,
            )
        # 下一班：已尝试的 10 个 last_attempt_at 更新后轮到后面 10 个（10..19）。
        attempted_at = datetime(2026, 12, 16, 8, 5, tzinfo=UTC)
        attempts = {asin: attempted_at for asin in attempted}
        conn2 = _DailyRunConnection(
            targets=_target_rows(100, attempts=attempts),
            monthly_done=True,
            status_state=dict(conn.status_state),
        )
        result2 = _run_daily_with_client(
            conn2,
            client_factory=_client_factory(),
            args=_daily_args(max_requests=10),
        )
        self.assertEqual(result2["status"], "success")
        attempted2 = [item["parent_asin"] for item in conn2.attempts]
        self.assertEqual(attempted2, [f"B0TEST{i:04d}" for i in range(11, 21)])

    def test_parent_hitting_max_pages_then_budget_exhausted_defers_rest(self) -> None:
        # P1 用满 3 页(截断未覆盖)；P2 1 页 complete；预算 4 用完，P3/P4 未轮到 unknown。
        targets = _target_rows(4)
        shared_state = {
            ("US", "B0TEST0003", date(2026, 12, 15)): (
                "US",
                "B0TEST0003",
                date(2026, 12, 15),
                "America/Los_Angeles",
                2,
                1,
                None,
                "complete",
                None,
            )
        }
        conn = _DailyRunConnection(
            targets=targets,
            monthly_done=True,
            status_state=shared_state,
        )
        created = []
        output = io.StringIO()
        with self.assertRaises(own.SellerSpriteError):
            _run_daily_with_client(
                conn,
                client_factory=_client_factory(
                    pages_by_parent={"B0TEST0001": 5},
                    created=created,
                ),
                args=_daily_args(max_requests=4, max_pages_per_parent=3),
                stdout=output,
            )
        # partial 退出也必须把实际计划写进 stdout（journal 可查）。
        self.assertIn("卖家精灵每日评论计划(实际)", output.getvalue())
        self.assertIn("deferred_parents=2", output.getvalue())
        self.assertEqual(created[0].calls, [
            ("B0TEST0001", 1),
            ("B0TEST0001", 2),
            ("B0TEST0001", 3),
            ("B0TEST0002", 1),
        ])
        self.assertEqual(created[0].run_requests, 4)
        self.assertEqual(conn.status, "partial")
        self.assertEqual([a["parent_asin"] for a in conn.attempts], ["B0TEST0001", "B0TEST0002"])
        plan = conn.run_details["plan"]
        self.assertEqual(plan["selected_parents"], 2)
        self.assertEqual(plan["deferred_parents"], 2)
        self.assertTrue(plan["budget_limited"])
        self.assertEqual(plan["requests_used"], 4)
        self.assertEqual(plan["parents_completed"], 1)
        self.assertEqual(plan["parents_partial"], 1)
        self.assertEqual(plan["parents_failed"], 0)
        # P1 翻满 3 页仍未覆盖窗口 -> partial 且计数 NULL。
        p1_rows = [p for p in conn.status_rows if p[1] == "B0TEST0001"]
        self.assertEqual(len(p1_rows), 7)
        self.assertTrue(all(p[7] == "partial" for p in p1_rows))
        self.assertTrue(all(p[4] is None and p[5] is None and p[6] is None for p in p1_rows))
        # P2 自然结束 -> complete。
        p2_rows = [p for p in conn.status_rows if p[1] == "B0TEST0002"]
        self.assertEqual(len(p2_rows), 7)
        self.assertTrue(all(p[7] == "complete" for p in p2_rows))
        # P3/P4 未轮到 -> unknown NULL；P3 原有 complete 日期不被覆盖。
        for asin in ("B0TEST0003", "B0TEST0004"):
            rows = [p for p in conn.status_rows if p[1] == asin]
            self.assertEqual(len(rows), 7)
            for params in rows:
                if asin == "B0TEST0003" and params[2] == date(2026, 12, 15):
                    # 状态模拟器执行 WHERE 守卫：已有 complete 保留。
                    continue
                self.assertEqual(params[7], "unknown")
                self.assertIsNone(params[4])
        preserved = shared_state[("US", "B0TEST0003", date(2026, 12, 15))]
        self.assertEqual(preserved[7], "complete")
        self.assertEqual(preserved[4], 2)
        # 未实际尝试的 P3/P4 不更新 last_attempt_at。
        self.assertEqual(
            [a["parent_asin"] for a in conn.attempts],
            ["B0TEST0001", "B0TEST0002"],
        )

    def test_existing_complete_survives_next_shift_budget_shortage(self) -> None:
        # B2 回归：第一班 P1 complete；第二班 P1 因轮转排后且额度不足未轮到写 unknown，
        # 已有 complete 日期与计数必须原样保留。
        shared_state = {}
        conn1 = _DailyRunConnection(
            targets=_target_rows(2),
            monthly_done=True,
            status_state=shared_state,
        )
        result1 = _run_daily_with_client(
            conn1,
            client_factory=_client_factory(),
            args=_daily_args(max_requests=1),
        )
        self.assertEqual(result1["status"], "success")
        self.assertEqual([a["parent_asin"] for a in conn1.attempts], ["B0TEST0001"])
        self.assertEqual(len(_wait_for_complete_status(conn1, "B0TEST0001")), 7)
        p1_complete = {
            key: params
            for key, params in shared_state.items()
            if key[1] == "B0TEST0001" and params[7] == "complete"
        }
        self.assertEqual(len(p1_complete), 7)
        # 第二班：P1 已有 last_attempt_at，P2 从未尝试 -> 轮转先跑 P2。
        attempts = {
            "B0TEST0001": datetime(2026, 12, 16, 8, 5, tzinfo=UTC),
        }
        conn2 = _DailyRunConnection(
            targets=_target_rows(2, attempts=attempts),
            monthly_done=True,
            status_state=shared_state,
        )
        result2 = _run_daily_with_client(
            conn2,
            client_factory=_client_factory(),
            args=_daily_args(max_requests=1),
        )
        self.assertEqual(result2["status"], "success")
        self.assertEqual([a["parent_asin"] for a in conn2.attempts], ["B0TEST0002"])
        self.assertEqual(len(_wait_for_complete_status(conn2, "B0TEST0002")), 7)
        # P1 本班未轮到写 unknown，但 shared_state 里仍是原来的 complete 计数。
        p1_deferred_attempts = [
            p for p in conn2.status_rows if p[1] == "B0TEST0001"
        ]
        self.assertEqual(len(p1_deferred_attempts), 7)
        self.assertTrue(all(p[7] == "unknown" for p in p1_deferred_attempts))
        for key, original in p1_complete.items():
            current = shared_state[key]
            self.assertEqual(current[7], "complete")
            self.assertEqual(current[4], original[4])
            self.assertEqual(current[5], original[5])
            self.assertEqual(current[6], original[6])

    def test_api_read_error_continues_with_next_parent(self) -> None:
        # 单个父体 client.call 抛普通异常 -> 记 failed，但整班继续调下一个父体。
        conn = _DailyRunConnection(
            targets=_target_rows(2),
            monthly_done=True,
            status_state={},
        )
        created = []
        output = io.StringIO()
        with self.assertRaises(own.SellerSpriteError):
            _run_daily_with_client(
                conn,
                client_factory=_client_factory(
                    error_parents={"B0TEST0001"},
                    created=created,
                ),
                args=_daily_args(max_requests=120),
                stdout=output,
            )
        self.assertEqual(created[0].calls, [("B0TEST0001", 1), ("B0TEST0002", 1)])
        self.assertEqual(conn.status, "partial")
        failed_rows = _statuses_of(conn, "B0TEST0001", "failed")
        self.assertEqual(len(failed_rows), 7)
        self.assertEqual(len(_wait_for_complete_status(conn, "B0TEST0002")), 7)
        plan = conn.run_details["plan"]
        self.assertEqual(plan["parents_attempted"], 2)
        self.assertEqual(plan["parents_completed"], 1)
        self.assertEqual(plan["parents_failed"], 1)
        self.assertEqual(plan["parents_partial"], 0)
        self.assertIn("parents_failed=1", output.getvalue())

    def test_monthly_guard_exhausted_mid_run_keeps_completed_unknown_rest(self) -> None:
        # 运行中月度自动额度被外部占满（0 次本班也未超 max_requests）：
        # 已完成父体保留，未完成父体 unknown NULL，整班 partial 告警。
        conn = _DailyRunConnection(
            targets=_target_rows(4),
            monthly_done=True,
            status_state={},
        )
        output = io.StringIO()
        with self.assertRaises(own.SellerSpriteError):
            _run_daily_with_client(
                conn,
                client_factory=_client_factory(monthly_stop_after=2),
                args=_daily_args(max_requests=120),
                stdout=output,
            )
        self.assertEqual(conn.status, "partial")
        self.assertEqual(len(_wait_for_complete_status(conn, "B0TEST0001")), 7)
        self.assertEqual(len(_wait_for_complete_status(conn, "B0TEST0002")), 7)
        # P3 在途耗尽 -> unknown/partial 且计数 NULL；P4 未轮到 -> unknown NULL。
        for asin in ("B0TEST0003", "B0TEST0004"):
            rows = [p for p in conn.status_rows if p[1] == asin]
            self.assertEqual(len(rows), 7)
            for params in rows:
                self.assertNotEqual(params[7], "complete")
                self.assertIsNone(params[4])
                self.assertIsNone(params[5])
                self.assertIsNone(params[6])
        plan = conn.run_details["plan"]
        self.assertEqual(plan["requests_used"], 2)
        self.assertEqual(plan["parents_completed"], 2)
        self.assertTrue(plan["budget_limited"])
        self.assertEqual(len(conn.run_details["deferred"]), 1)
        self.assertEqual(conn.run_details["deferred"][0]["kind"], "budget")
        self.assertIn("deferred_budget=1", output.getvalue())

    def test_max_parents_deferred_kind_is_max_parents(self) -> None:
        conn = _DailyRunConnection(
            targets=_target_rows(10),
            monthly_done=True,
            status_state={},
        )
        result = _run_daily_with_client(
            conn,
            client_factory=_client_factory(),
            args=_daily_args(max_requests=120, max_parents=2),
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["plan"]["selected_parents"], 2)
        self.assertEqual(result["plan"]["deferred_parents"], 8)
        self.assertFalse(result["plan"]["budget_limited"])
        deferred = conn.run_details["deferred"]
        self.assertEqual(len(deferred), 8)
        self.assertTrue(all(item["kind"] == "max_parents" for item in deferred))
        self.assertEqual(
            [a["parent_asin"] for a in conn.attempts],
            ["B0TEST0001", "B0TEST0002"],
        )

    def test_dry_run_dynamic_previews_all_targets_within_one_page_each(self) -> None:
        conn = _DailyRunConnection(
            targets=_target_rows(100),
            monthly_done=True,
        )
        result = _run_daily_with_client(
            conn,
            client_factory=_client_factory(
                created=[],
            ),
            args=_daily_args(max_requests=120, dry_run=True),
        )
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["selected_parents"], 100)
        self.assertEqual(result["deferred_parents"], 0)
        self.assertTrue(result["planned_dynamic"])
        self.assertEqual(result["worst_case_parents_by_budget"], 40)
        self.assertEqual(result["preview_targets"].count(","), 99)
        self.assertEqual(conn.inserted_runs, 0)
        self.assertFalse(conn.status_rows)


class TargetCliAndBackfillTest(unittest.TestCase):
    def test_daily_status_upsert_preserves_first_seen_and_trace_fields(self) -> None:
        import inspect

        source = inspect.getsource(daily._upsert_daily_statuses)
        self.assertIn("previous_coverage_status", source)
        self.assertIn("previous_reason", source)
        self.assertIn("previous_new_review_count", source)
        self.assertIn("previous_star_counts", source)
        self.assertIn("revision", source)
        update_block = source.split("ON CONFLICT", 1)[1]
        self.assertNotIn("first_seen_at =", update_block)
        self.assertNotIn("first_seen_at=", update_block)
        self.assertIn("last_success_at = CASE", source)

    def test_deferred_unknown_does_not_overwrite_complete_dates(self) -> None:
        class _CaptureConn:
            def __init__(self):
                self.sqls = []
                self.params = []
                self.commits = 0

            def execute(self, sql, params=None):
                self.sqls.append(" ".join(sql.split()))
                self.params.append(tuple(params or ()))
                return _Cursor()

            def commit(self):
                self.commits += 1

        target = daily.ReviewTarget(
            marketplace="US",
            parent_asin="B0TEST1234",
            source="manual",
            effective_from=date(2026, 12, 1),
            last_success_at=datetime(2026, 12, 15, 9, 0, tzinfo=UTC),
        )
        conn = _CaptureConn()
        daily._write_unfetched_statuses(
            conn,
            [target],
            now_utc=datetime(2026, 12, 16, 8, 5, tzinfo=UTC),
            recheck_days=7,
            batch_id_prefix="run-1",
            coverage_status="unknown",
            reason="超出本班请求上限/额度，本班未轮到",
        )
        self.assertTrue(conn.sqls)
        for sql in conn.sqls:
            self.assertIn("INSERT INTO dws.sellersprite_own_parent_review_daily", sql)
            self.assertIn(
                "WHERE (EXCLUDED.coverage_status = 'complete' OR t.coverage_status <> 'complete')",
                sql,
            )
            self.assertIn("GREATEST(EXCLUDED.covered_until, t.covered_until)", sql)
        # 未抓取行状态 unknown 且三个计数 NULL（CHECK 要求）
        self.assertTrue(
            any(
                p[7] == "unknown" and p[4] is None and p[5] is None and p[6] is None
                for p in conn.params
            )
        )

    def test_rotation_prefers_never_attempted_then_oldest_attempt(self) -> None:
        now = datetime(2026, 12, 16, 8, 5, tzinfo=UTC)
        never = daily.ReviewTarget("US", "B0NEVER001", "manual", date(2026, 12, 1))
        normal = daily.ReviewTarget(
            "US", "B0NORMAL01", "manual", date(2026, 12, 1),
            last_attempt_at=now - timedelta(days=2),
        )
        failing = daily.ReviewTarget(
            "US", "B0FAILED01", "manual", date(2026, 12, 1),
            last_attempt_at=now - timedelta(hours=1),
        )
        ordered = daily.order_targets_for_rotation([failing, normal, never])
        self.assertEqual(
            [t.parent_asin for t in ordered],
            ["B0NEVER001", "B0NORMAL01", "B0FAILED01"],
        )

    def test_mark_target_attempt_updates_last_attempt_at(self) -> None:
        class _Conn:
            def __init__(self):
                self.calls = []
                self.commits = 0

            def execute(self, sql, params=None):
                self.calls.append((" ".join(sql.split()), params))
                return _Cursor()

            def commit(self):
                self.commits += 1

        target = daily.ReviewTarget("UK", "B0TEST5678", "manual", date(2026, 12, 1), None, None)
        now = datetime(2026, 12, 16, 8, 5, tzinfo=UTC)
        conn = _Conn()
        daily._mark_target_attempt(conn, target, now_utc=now)
        self.assertEqual(conn.commits, 1)
        sql, params = conn.calls[0]
        self.assertIn("SET last_attempt_at = %s", sql)
        self.assertEqual(params, (now, "UK", "B0TEST5678"))

    def test_enabled_targets_sql_uses_site_local_date_and_last_attempt(self) -> None:
        import inspect

        source = inspect.getsource(daily._enabled_targets)
        self.assertIn("t.last_attempt_at", source)
        self.assertIn("ORDER BY t.last_attempt_at ASC NULLS FIRST", source)
        self.assertIn("Europe/London", source)
        self.assertIn("America/Los_Angeles", source)

    def test_default_effective_from_is_site_local_yesterday(self) -> None:
        now = datetime(2026, 12, 16, 8, 5, tzinfo=UTC)
        self.assertEqual(
            targets_cli.today_for_marketplace("US", now_utc=now), date(2026, 12, 16)
        )
        self.assertEqual(
            targets_cli.default_effective_from("US", now_utc=now), date(2026, 12, 15)
        )
        with patch.object(
            targets_cli, "default_effective_from", return_value=date(2026, 12, 15)
        ):
            result = targets_cli.add_target(
                object(),
                marketplace="US",
                parent_asin="B0TEST1234",
                dry_run=True,
            )
        self.assertEqual(result["effective_from"], "2026-12-15")
        # 上海 12-16 当天加入 US 父体，首跑窗口仍应包含洛杉矶当地昨日 12-15。
        target = daily.ReviewTarget(
            "US", "B0TEST1234", "manual", date(2026, 12, 15), None, None
        )
        _, _, _, window_start, dates = daily._status_common_dates(
            target, now_utc=now, recheck_days=7
        )
        self.assertIn(date(2026, 12, 15), dates)
        self.assertEqual(dates[-1], date(2026, 12, 15))
        self.assertLessEqual(window_start, date(2026, 12, 15))

    def test_normalize_asin_and_dry_run_add(self) -> None:
        self.assertEqual(targets_cli.normalize_parent_asin(" b0test1234 "), "B0TEST1234")
        with self.assertRaises(ValueError):
            targets_cli.normalize_parent_asin("bad-asin")
        result = targets_cli.add_target(
            object(),
            marketplace="US",
            parent_asin="b0test1234",
            effective_from=date(2026, 12, 1),
            source="workbench",
            note="测试",
            dry_run=True,
        )
        self.assertEqual(result["action"], "dry_run_add")
        self.assertEqual(result["parent_asin"], "B0TEST1234")

    def test_import_candidates_reads_db_without_api(self) -> None:
        class _Conn:
            def execute(self, *args, **kwargs):
                raise AssertionError("dry-run 不应写库")

        fake_candidates = [
            own.ParentCandidate("B0TEST1234", 100, 20),
            own.ParentCandidate("B0TEST5678", 50, 10),
        ]
        with patch.object(
            targets_cli, "_parent_candidate_count", return_value=2
        ), patch.object(
            targets_cli, "_parent_candidates", return_value=fake_candidates
        ):
            result = targets_cli.import_candidates(
                _Conn(), marketplace="UK", limit=2, dry_run=True
            )
        self.assertEqual(result["marketplace"], "UK")
        self.assertEqual(result["candidates_seen"], 2)
        self.assertEqual(result["inserted"], 0)
        self.assertEqual(result["preview_asins"], "B0TEST1234,B0TEST5678")

    def test_backfill_recomputes_only_date_fields(self) -> None:
        raw_ms = _ms(datetime(2026, 11, 23, 16, 0, tzinfo=UTC))
        rows = [
            (
                "US",
                "B0HMV8VSKL",
                "fp1",
                str(raw_ms),
                datetime(2026, 11, 23, 16, 0, tzinfo=UTC),
                str(raw_ms),
                "Asia/Shanghai",
                date(2026, 11, 24),
                "date_only",
            ),
            (
                "US",
                "B0OLDROW01",
                "fp2",
                str(raw_ms),
                None,
                None,
                None,
                date(2026, 11, 23),  # 旧错误日期，应更正
                None,
            ),
            ("US", "B0BADROW01", "fp3", "not-a-date", None, None, None, None, None),
        ]

        class _BackfillConn:
            def __init__(self):
                self.selects = 0
                self.updates = []

            def execute(self, sql, params=None):
                if "FROM stg.sellersprite_own_parent_review" in sql and sql.strip().startswith("SELECT"):
                    self.selects += 1
                    return _Cursor(rows if self.selects == 1 else [])
                if sql.strip().startswith("UPDATE stg.sellersprite_own_parent_review"):
                    self.updates.append((sql, params))
                    return _Cursor()
                raise AssertionError(sql)

            def commit(self):
                pass

        conn = _BackfillConn()
        result = backfill.backfill_review_dates(
            conn, batch_size=10, dry_run=False
        )
        self.assertEqual(result["rows_scanned"], 3)
        self.assertEqual(result["rows_changed"], 1)
        self.assertEqual(result["rows_unchanged"], 1)
        self.assertEqual(result["rows_invalid"], 1)
        self.assertEqual(result["rows_updated"], 1)
        update_sql, params = conn.updates[0]
        self.assertNotIn("review_date =", update_sql)
        self.assertEqual(params[0], datetime(2026, 11, 23, 16, 0, tzinfo=UTC))
        self.assertEqual(params[3], date(2026, 11, 24))
        self.assertEqual(params[-1], "fp2")


class MigrationAndDocsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sql = (SQL / "150_sellersprite_own_reviews_daily.sql").read_text(
            encoding="utf-8"
        )

    def test_migration_ddl_columns_constraints_and_views(self) -> None:
        for fragment in (
            "ADD COLUMN IF NOT EXISTS published_at timestamptz",
            "ADD COLUMN IF NOT EXISTS raw_date text",
            "ADD COLUMN IF NOT EXISTS source_tz text",
            "ADD COLUMN IF NOT EXISTS local_date date",
            "ADD COLUMN IF NOT EXISTS date_precision text",
            "ADD COLUMN IF NOT EXISTS is_backfill boolean NOT NULL DEFAULT false",
            "CREATE TABLE IF NOT EXISTS mdm.sellersprite_own_review_target",
            "CREATE TABLE IF NOT EXISTS dws.sellersprite_own_parent_review_daily",
            "PRIMARY KEY (marketplace, parent_asin, local_date)",
            "CHECK (coverage_status IN ('complete', 'in_progress', 'partial', 'failed', 'unknown'))",
            "chk_sellersprite_own_review_date_precision",
            'CREATE OR REPLACE VIEW ads_cn."父ASIN评论每日状态"',
            "CREATE OR REPLACE VIEW ads.sellersprite_own_parent_review_daily",
            "'sellersprite_own_parent_reviews_daily'",
            "不可并入领星",
        ):
            self.assertIn(fragment, self.sql)
        for column in ("站点", "当地日期", "UTC日期", "原始时间戳", "原始日期值", "日期精度", "来源时区", "是否历史补录"):
            self.assertIn(f'"{column}"', self.sql)
        for column in (
            "站点",
            "父ASIN",
            "当地日期",
            "业务时区",
            "新增评论数",
            "低星数(1-3星)",
            "一星数",
            "五星数",
            "覆盖状态",
            "状态枚举",
            "原因",
            "已覆盖至",
            "最近成功时间",
            "已翻页数",
            "接口总数",
            "应查起始日",
            "应查截止日",
            "实查最旧日期",
            "实查最新日期",
            "本次抓取条数",
            "库内明细条数",
            "是否自然翻完",
            "是否越过应查起点",
            "是否对账一致",
            "修正前状态",
            "修正前原因",
            "修正前新增评论数",
            "修正前低星数",
            "修正前一星数",
            "修正前五星数",
            "版本号",
            "首次生成时间",
            "最近更新时间",
        ):
            self.assertIn(f'"{column}"', self.sql)
        self.assertIn("只有覆盖状态=完整才填计数（可为真实0）", self.sql)
        self.assertIn("不代表Amazon没有更多评论", self.sql)
        for grant in (
            "GRANT SELECT, INSERT, UPDATE, DELETE ON mdm.sellersprite_own_review_target TO rw_sync",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON dws.sellersprite_own_parent_review_daily TO rw_sync",
            'GRANT SELECT ON ads_cn."父ASIN评论每日状态" TO ro_metabase, ro_codex, ro_all',
            "GRANT SELECT ON ads.sellersprite_own_parent_review_daily TO ro_metabase, ro_codex, ro_all",
        ):
            self.assertIn(grant, self.sql)

    def test_migration_has_rollback_in_dependency_order_and_star_counts_check(self) -> None:
        rollback_start = self.sql.index("-- 回滚")
        rollback = self.sql[rollback_start:self.sql.index("-- 注意：回滚")]
        drop_view = rollback.index('DROP VIEW IF EXISTS ads_cn."父ASIN近期评论"')
        create_view = rollback.index('CREATE VIEW ads_cn."父ASIN近期评论"')
        drop_column = rollback.index("DROP COLUMN IF EXISTS published_at")
        self.assertLess(drop_view, create_view)
        self.assertLess(create_view, drop_column)
        # 重建的 148 视图必须回到 13 列（不再引用新增日期口径列）
        rebuilt = rollback[create_view:drop_column]
        self.assertIn('review_date AS "评价日期"', rebuilt)
        self.assertNotIn("COALESCE(local_date", rebuilt)
        self.assertNotIn('"当地日期"', rebuilt)
        self.assertLess(rollback.index("DROP FUNCTION IF EXISTS stg.decode_sellersprite_own_review_date"), drop_column)
        self.assertIn("dws.valid_sellersprite_star_counts", self.sql)
        self.assertIn("chk_sellersprite_own_daily_star_counts_shape", self.sql)
        self.assertIn("ADD COLUMN IF NOT EXISTS last_attempt_at timestamptz", self.sql)
        self.assertIn("t.last_attempt_at", self.sql)
        self.assertIn('"default_max_requests":120', self.sql)
        self.assertIn('"monthly_report_reserve":0', self.sql)
        self.assertIn("decode_sellersprite_own_review_date", self.sql)
        self.assertIn("04:00:00", self.sql)
        self.assertIn("valid_sellersprite_star_counts", self.sql)

    def test_covered_until_uses_greatest_and_deferred_guard(self) -> None:
        import inspect

        source = inspect.getsource(daily._upsert_daily_statuses)
        self.assertIn("GREATEST(EXCLUDED.covered_until, t.covered_until)", source)
        self.assertIn("WHERE (EXCLUDED.coverage_status = 'complete'", source)
        self.assertIn("t.coverage_status <> 'complete'", source)
        self.assertIn("preserve_complete", source)
        sync_source = inspect.getsource(daily.sync_target_window)
        self.assertIn("preserve_complete=bool(outcome.budget_exhausted)", sync_source)

    def test_migration_has_comments_for_all_new_columns(self) -> None:
        for table, columns in {
            "stg.sellersprite_own_parent_review": [
                "published_at",
                "raw_date",
                "source_tz",
                "local_date",
                "date_precision",
                "is_backfill",
            ],
            "mdm.sellersprite_own_review_target": [
                "last_attempt_at",
                "marketplace",
                "parent_asin",
                "enabled",
                "effective_from",
                "source",
                "note",
            ],
            "dws.sellersprite_own_parent_review_daily": [
                "marketplace",
                "parent_asin",
                "local_date",
                "business_tz",
                "new_review_count",
                "low_star_count",
                "star_counts",
                "coverage_status",
                "reason",
                "covered_until",
                "last_success_at",
                "batch_id",
                "pages_done",
                "source_total",
                "expected_start_date",
                "expected_end_date",
                "observed_oldest_date",
                "observed_newest_date",
                "fetched_rows",
                "detail_rows",
                "natural_end",
                "crossed_date_cutoff",
                "reconciled",
                "previous_coverage_status",
                "previous_reason",
                "previous_new_review_count",
                "previous_low_star_count",
                "previous_star_counts",
                "revision",
                "first_seen_at",
                "updated_at",
            ],
        }.items():
            for col in columns:
                self.assertIn(f"COMMENT ON COLUMN {table}.{col} IS", self.sql)

    def test_systemd_daily_unit_and_active_units_installed(self) -> None:
        service = (
            ROOT
            / "deploy/systemd/company-sellersprite-own-reviews-daily.service"
        ).read_text(encoding="utf-8")
        timer = (
            ROOT
            / "deploy/systemd/company-sellersprite-own-reviews-daily.timer"
        ).read_text(encoding="utf-8")
        self.assertIn("OnFailure=alert@%N.service", service)
        self.assertIn("company-data-nightly.lock", service)
        self.assertIn("sync-sellersprite-own-reviews-daily", service)
        self.assertIn("16:05", timer)
        self.assertIn("OnCalendar=*-*-* 16:05:00 Asia/Shanghai", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("已安装并 enable", timer)
        self.assertNotIn("待安装", timer)
        active_path = ROOT / "deploy/systemd/ACTIVE_UNITS.md"
        if not active_path.exists():
            return
        active = active_path.read_text(encoding="utf-8")
        self.assertIn("company-sellersprite-own-reviews-daily", active)
        self.assertNotIn("待安装模板", active)
        self.assertIn("65 个单元 / 26 个 timer", active)
        self.assertIn("默认最多 **120 次**", active)
        self.assertNotIn("1775 次", active)
        runbook_path = ROOT / "docs/runbooks/卖家精灵类目与竞品月报.md"
        if not runbook_path.exists():
            return
        runbook = runbook_path.read_text(encoding="utf-8")
        self.assertIn("每日", runbook)

    def test_cli_subcommands_and_marketplace_registered(self) -> None:
        import data_platform

        parser = data_platform.build_parser()
        subparsers = [
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        ][0]
        for command in (
            "sync-sellersprite-own-reviews-daily",
            "backfill-sellersprite-own-review-dates",
            "sellersprite-own-review-targets",
        ):
            self.assertIn(command, subparsers.choices)
        own_parser = subparsers.choices["sync-sellersprite-own-reviews"]
        args = own_parser.parse_args(["--marketplace", "UK"])
        self.assertEqual(args.marketplace, "UK")

    def test_uk_candidate_query_uses_uk_country(self) -> None:
        class _CandidateConn:
            def execute(self, sql, params=None):
                self.sql = " ".join(sql.split())
                self.params = params
                if "SELECT count(*) FROM parent_sales" in self.sql:
                    return _Cursor((1,))
                return _Cursor([("B0TEST5678", 100, 20)])

        conn = _CandidateConn()
        self.assertEqual(own._parent_candidate_count(conn, marketplace="UK"), 1)
        self.assertIn("英国", conn.params)
        candidates = own._parent_candidates(conn, limit=1, marketplace="UK")
        self.assertEqual(candidates[0].parent_asin, "B0TEST5678")
        self.assertIn("英国", conn.params)


if __name__ == "__main__":
    unittest.main()
