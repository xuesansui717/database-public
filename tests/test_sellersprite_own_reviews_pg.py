"""事项 174：临时本地 PostgreSQL 上的迁移 / CHECK / 防抹 complete / Python-SQL 对拍。

不连接生产、不调用任何外部接口。本机找不到 PostgreSQL 客户端二进制时自动跳过；
测试自建 mktemp 临时集群并在结束时删除。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SQL = ROOT / "sql"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

try:
    import psycopg
except Exception:  # pragma: no cover
    psycopg = None

import sync_sellersprite_own_reviews as own  # noqa: E402
import sync_sellersprite_own_reviews_daily as daily  # noqa: E402
import generate_sellersprite_low_star_alerts as low_star_alerts  # noqa: E402

UTC = timezone.utc


def _pg_bin(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for candidate in (
        f"/opt/homebrew/opt/postgresql@16/bin/{name}",
        f"/opt/homebrew/bin/{name}",
        f"/usr/local/bin/{name}",
        f"/usr/lib/postgresql/16/bin/{name}",
    ):
        if os.path.exists(candidate):
            return candidate
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _ScriptConn:
    """把 psycopg 连接适配成同步脚本期待的 execute/commit/rollback 接口。"""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=None):
        if params is None:
            return self.conn.execute(sql)
        return self.conn.execute(sql, params)

    def commit(self):
        if not self.conn.autocommit:
            self.conn.commit()

    def rollback(self):
        if not self.conn.autocommit:
            self.conn.rollback()


STUB_SQL = """
CREATE SCHEMA IF NOT EXISTS meta;
CREATE SCHEMA IF NOT EXISTS stg;
CREATE SCHEMA IF NOT EXISTS mdm;
CREATE SCHEMA IF NOT EXISTS dws;
CREATE SCHEMA IF NOT EXISTS ads;
CREATE SCHEMA IF NOT EXISTS ads_cn;

DO $$
DECLARE r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['rw_sync','rw_app','ro_metabase','ro_codex','ro_all','ro_colleague'] LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('CREATE ROLE %I NOLOGIN', r);
    END IF;
  END LOOP;
END $$;

CREATE TABLE meta.source_system (
    source_system_id bigint PRIMARY KEY,
    source_code text NOT NULL UNIQUE
);
INSERT INTO meta.source_system (source_system_id, source_code) VALUES (1, 'sellersprite');

CREATE TABLE meta.source_resource (
    source_system_id bigint NOT NULL,
    resource_code text NOT NULL,
    resource_name text,
    endpoint text,
    source_key_fields text[],
    enabled boolean NOT NULL DEFAULT true,
    settings jsonb,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_system_id, resource_code)
);

CREATE TABLE meta.sync_job (
    sync_job_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_code text NOT NULL,
    job_code text NOT NULL UNIQUE,
    job_name text NOT NULL,
    endpoint text NOT NULL,
    target_table text,
    schedule_expression text,
    enabled boolean NOT NULL DEFAULT true,
    settings jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE meta.sync_run (
    sync_run_id bigint PRIMARY KEY
);
INSERT INTO meta.sync_run (sync_run_id) VALUES (1);
"""


PARITY_CASES = [
    # 上海 16:00 UTC 日期型主样本
    "1795449600000",
    " 1795449600000.0 ",
    "1795449600000.000",
    "1795449600",  # 秒级
    # 带毫秒的真实时间戳
    "1795449600123",
    "1797177600000",
    # LA 夏令时/冬令时零点
    str(int(datetime(2026, 7, 1, 7, 0, tzinfo=UTC).timestamp() * 1000)),
    str(int(datetime(2026, 12, 10, 8, 0, tzinfo=UTC).timestamp() * 1000)),
    # UK 夏令时零点（也是普通时间戳）
    str(int(datetime(2026, 7, 1, 23, 0, tzinfo=UTC).timestamp() * 1000)),
    # 英国冬令时 UTC 毫秒零点（site midnight 优先于 UTC midnight）
    str(int(datetime(2026, 12, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)),
    # 04:00 / 05:00 UTC 未知零点样本
    str(int(datetime(2026, 12, 10, 4, 0, tzinfo=UTC).timestamp() * 1000)),
    str(int(datetime(2026, 12, 10, 5, 0, tzinfo=UTC).timestamp() * 1000)),
    # 04:00:01 UTC 已是真实时间戳
    str(int(datetime(2026, 12, 10, 4, 0, 1, tzinfo=UTC).timestamp() * 1000)),
    # 真实时间戳
    str(int(datetime(2026, 12, 10, 3, 30, tzinfo=UTC).timestamp() * 1000)),
    # 负数（按秒级）
    "-1",
    # ISO 日期/时间字符串
    "2026-12-10",
    "2026-12-10T03:30:00Z",
    "2026-12-10T11:30:00+08:00",
    "2026-12-10T03:30:00.123456Z",
    "2026-12-10 03:30:00",
    "2026-12-10T03:30:00+0800",
    # 无效/空
    "2026-02-30",
    "garbage",
    "0",
    "",
    "   ",
]


@unittest.skipUnless(
    psycopg is not None
    and all(_pg_bin(name) for name in ("initdb", "pg_ctl", "psql", "postgres")),
    "本机缺少本地 PostgreSQL 客户端，跳过临时 PG 集成测试",
)
class SellerSpriteOwnReviewsPostgresTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.initdb = _pg_bin("initdb")
        cls.pg_ctl = _pg_bin("pg_ctl")
        cls.psql = _pg_bin("psql")
        cls.tmpdir = tempfile.mkdtemp(prefix="ssreview_pg_")
        cls.data_dir = os.path.join(cls.tmpdir, "data")
        cls.sock_dir = os.path.join(cls.tmpdir, "sock")
        os.makedirs(cls.sock_dir)
        cls.log_file = os.path.join(cls.tmpdir, "postgres.log")
        cls.port = _free_port()
        try:
            subprocess.run(
                [cls.initdb, "-D", cls.data_dir, "-A", "trust", "-U", "postgres",
                 "--no-sync", "-E", "UTF8", "--locale=C"],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            subprocess.run(
                [cls.pg_ctl, "-D", cls.data_dir, "-l", cls.log_file,
                 "-o", f"-h 127.0.0.1 -p {cls.port} -k {cls.sock_dir}",
                 "-w", "start"],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            admin = psycopg.connect(
                host="127.0.0.1", port=cls.port, user="postgres",
                dbname="postgres", autocommit=True,
            )
            try:
                admin.execute("CREATE DATABASE ssreview")
            finally:
                admin.close()
            cls.conn = psycopg.connect(
                host="127.0.0.1", port=cls.port, user="postgres",
                dbname="ssreview", autocommit=True,
            )
            cls.conn.execute(STUB_SQL)
            cls._psql_file(SQL / "148_sellersprite_own_parent_review.sql")
            cls._seed_pre_150_rows()
            cls._psql_file(SQL / "150_sellersprite_own_reviews_daily.sql")
        except Exception:
            cls._stop_and_cleanup()
            raise

    @classmethod
    def _psql_file(cls, path: Path) -> None:
        result = subprocess.run(
            [cls.psql, "-h", "127.0.0.1", "-p", str(cls.port), "-U", "postgres",
             "-d", "ssreview", "-v", "ON_ERROR_STOP=1", "-f", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"psql {path.name} failed:\n{result.stdout}\n"
                f"--- server log ---\n{Path(cls.log_file).read_text(errors='replace')[-3000:]}"
            )

    @classmethod
    def _psql_sql(cls, sql: str, name: str) -> None:
        path = Path(cls.tmpdir) / name
        path.write_text(sql, encoding="utf-8")
        cls._psql_file(path)

    @classmethod
    def _seed_pre_150_rows(cls) -> None:
        samples = [
            ("US", "B0HMV8VSKL", "f_shanghai", "1795449600000"),
            ("US", "B0HMV8VSKL", "f_la_winter",
             str(int(datetime(2026, 12, 10, 8, 0, tzinfo=UTC).timestamp() * 1000))),
            ("US", "B0HMV8VSKL", "f_timestamp",
             str(int(datetime(2026, 12, 10, 3, 30, tzinfo=UTC).timestamp() * 1000))),
            ("UK", "B0TEST5678", "f_uk_summer",
             str(int(datetime(2026, 7, 1, 23, 0, tzinfo=UTC).timestamp() * 1000))),
        ]
        for marketplace, parent_asin, fingerprint, raw in samples:
            review_date = datetime.fromtimestamp(
                int(raw) / 1000, tz=UTC
            ).date()
            payload = json.dumps(
                {"date": raw, "title": "t", "content": "c", "star": 5},
                ensure_ascii=False,
            )
            cls.conn.execute(
                """
                INSERT INTO stg.sellersprite_own_parent_review
                    (marketplace, parent_asin, review_fingerprint, review_date,
                     star, title, content, report_month, sync_run_id, payload)
                VALUES (%s, %s, %s, %s, 5, 't', 'c', '2026-12-01', 1, %s::jsonb)
                """,
                (marketplace, parent_asin, fingerprint, review_date, payload),
            )

    @classmethod
    def _stop_and_cleanup(cls) -> None:
        try:
            subprocess.run(
                [cls.pg_ctl, "-D", cls.data_dir, "-m", "immediate", "stop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        except Exception:
            pass
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            conn = getattr(cls, "conn", None)
            if conn is not None:
                conn.close()
        finally:
            cls._stop_and_cleanup()

    def _decode_sql(self, raw: str, marketplace: str):
        row = self.conn.execute(
            """
            SELECT published_at AT TIME ZONE 'UTC', source_tz, local_date, date_precision
            FROM stg.decode_sellersprite_own_review_date(%s, %s)
            """,
            (raw, marketplace),
        ).fetchone()
        return row

    def test_python_sql_date_decode_parity(self) -> None:
        for marketplace in ("US", "UK"):
            for raw in PARITY_CASES:
                python_value = own.decode_own_review_date(raw, marketplace)
                sql_row = self._decode_sql(raw, marketplace)
                if python_value is None:
                    self.assertIsNone(
                        sql_row,
                        f"{marketplace} raw={raw!r} SQL should return no row",
                    )
                    continue
                self.assertIsNotNone(
                    sql_row,
                    f"{marketplace} raw={raw!r} Python={python_value} SQL returned no row",
                )
                sql_published, sql_tz, sql_local, sql_precision = sql_row
                expected_published = python_value["published_at"].astimezone(UTC)
                if sql_published.tzinfo is not None:
                    sql_published = sql_published.astimezone(UTC).replace(tzinfo=None)
                self.assertEqual(
                    sql_published,
                    expected_published.replace(tzinfo=None),
                    f"{marketplace} raw={raw!r} published_at mismatch",
                )
                self.assertEqual(
                    (sql_tz, sql_local, sql_precision),
                    (
                        python_value["source_tz"],
                        python_value["local_date"],
                        python_value["date_precision"],
                    ),
                    f"{marketplace} raw={raw!r} classification mismatch",
                )

    def test_migration_recalculates_existing_rows_and_dst(self) -> None:
        rows = {
            row[0]: row[1:]
            for row in self.conn.execute(
                """
                SELECT review_fingerprint, source_tz, local_date, date_precision,
                       raw_date, published_at AT TIME ZONE 'UTC'
                FROM stg.sellersprite_own_parent_review
                """
            ).fetchall()
        }
        self.assertEqual(
            rows["f_shanghai"][:4],
            ("Asia/Shanghai", date(2026, 11, 24), "date_only", "1795449600000"),
        )
        self.assertEqual(
            rows["f_la_winter"][:3],
            ("America/Los_Angeles", date(2026, 12, 10), "date_only"),
        )
        self.assertEqual(
            rows["f_timestamp"][:3],
            ("UTC", date(2026, 12, 9), "timestamp"),
        )
        self.assertEqual(
            rows["f_uk_summer"][:3],
            ("Europe/London", date(2026, 7, 2), "date_only"),
        )
        view_columns = [
            row[0]
            for row in self.conn.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'ads_cn' AND table_name = '父ASIN近期评论'
                ORDER BY ordinal_position
                """
            ).fetchall()
        ]
        self.assertEqual(len(view_columns), 21)
        self.assertIn("当地日期", view_columns)
        self.assertIn("站点", view_columns)

    def test_check_constraints_reject_bad_complete_and_star_counts(self) -> None:
        base = """
            INSERT INTO dws.sellersprite_own_parent_review_daily
                (marketplace, parent_asin, local_date, business_tz,
                 new_review_count, low_star_count, star_counts, coverage_status,
                 expected_start_date, expected_end_date)
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
        """
        args = ("US", "B0CHK00001", date(2026, 12, 15), "America/Los_Angeles")
        with self.assertRaises(psycopg.Error):
            self.conn.execute(
                base,
                (*args, None, None, None, "complete", date(2026, 12, 9), date(2026, 12, 15)),
            )
        with self.assertRaises(psycopg.Error):
            self.conn.execute(
                base,
                (*args, 0, 0, '{"1":0,"2":0,"3":0,"4":0,"5":0}', "partial",
                 date(2026, 12, 9), date(2026, 12, 15)),
            )
        # 合法真实 0
        self.conn.execute(
            base,
            (*args, 0, 0, '{"1":0,"2":0,"3":0,"4":0,"5":0}', "complete",
             date(2026, 12, 9), date(2026, 12, 15)),
        )
        bad_star_counts = [
            '{"1":0,"2":0,"3":0,"4":0,"5":1}',   # 总和 != total 0
            '{"1":0,"2":0,"3":0,"4":1}',         # 缺 5 键
            '{"1":1,"2":0,"3":0,"4":0,"5":0}',   # 1..3 之和 1 != low 0
            '{"1":-1,"2":1,"3":0,"4":0,"5":0}',  # 负数
            '{"1":"x","2":0,"3":0,"4":0,"5":0}', # 非整数
        ]
        for index, sc in enumerate(bad_star_counts):
            with self.subTest(sc=sc), self.assertRaises(psycopg.Error):
                self.conn.execute(
                    base,
                    ("US", f"B0CHK0000{index + 2}", date(2026, 12, 15),
                     "America/Los_Angeles", 0, 0, sc, "complete",
                     date(2026, 12, 9), date(2026, 12, 15)),
                )
        with self.assertRaises(psycopg.Error):
            self.conn.execute(
                base,
                ("US", "B0CHK00009", date(2026, 12, 15), "America/Los_Angeles",
                 1, 1, '{"1":0,"2":0,"3":0,"4":1,"5":0}', "complete",
                 date(2026, 12, 9), date(2026, 12, 15)),
            )

    def test_deferred_unknown_does_not_overwrite_complete_in_postgres(self) -> None:
        self.conn.execute(
            """
            INSERT INTO dws.sellersprite_own_parent_review_daily
                (marketplace, parent_asin, local_date, business_tz,
                 new_review_count, low_star_count, star_counts, coverage_status,
                 reason, covered_until, expected_start_date, expected_end_date,
                 natural_end, crossed_date_cutoff, reconciled, batch_id)
            VALUES ('US', 'B0PGTEST01', '2026-12-15', 'America/Los_Angeles',
                    2, 1, '{"1":1,"2":0,"3":0,"4":0,"5":1}'::jsonb, 'complete',
                    NULL, '2026-12-15', '2026-12-09', '2026-12-15',
                    true, false, true, 'old-batch')
            """
        )
        target = daily.ReviewTarget(
            "US", "B0PGTEST01", "manual", date(2026, 12, 1)
        )
        adapter = _ScriptConn(self.conn)
        daily._write_unfetched_statuses(
            adapter,
            [target],
            now_utc=datetime(2026, 12, 16, 8, 5, tzinfo=UTC),
            recheck_days=7,
            batch_id_prefix="defer",
            coverage_status="unknown",
            reason="超出本班请求上限/额度，本班未轮到",
        )
        row = self.conn.execute(
            """
            SELECT coverage_status, new_review_count, low_star_count, star_counts,
                   covered_until, revision, batch_id
            FROM dws.sellersprite_own_parent_review_daily
            WHERE marketplace='US' AND parent_asin='B0PGTEST01'
              AND local_date='2026-12-15'
            """
        ).fetchone()
        self.assertEqual(row[0], "complete")
        self.assertEqual(row[1], 2)
        self.assertEqual(row[2], 1)
        self.assertEqual(row[3], {"1": 1, "2": 0, "3": 0, "4": 0, "5": 1})
        self.assertEqual(row[4], date(2026, 12, 15))
        self.assertEqual(row[5], 1)
        self.assertEqual(row[6], "old-batch")
        # 其他未抓取日期仍显式写 unknown 且计数 NULL
        other = self.conn.execute(
            """
            SELECT coverage_status, new_review_count
            FROM dws.sellersprite_own_parent_review_daily
            WHERE marketplace='US' AND parent_asin='B0PGTEST01'
              AND local_date='2026-12-14'
            """
        ).fetchone()
        self.assertEqual(other, ("unknown", None))
        # 若本次新取得 complete，preserve_complete 仍允许更新并留痕
        update_rows = daily.derive_daily_statuses(
            marketplace="US",
            parent_asin="B0PGTEST01",
            business_tz="America/Los_Angeles",
            local_today=date(2026, 12, 16),
            target_dates=[date(2026, 12, 15)],
            expected_start_date=date(2026, 12, 15),
            expected_end_date=date(2026, 12, 15),
            pages_done=1,
            source_total=3,
            rows_fetched=3,
            fetched_by_date={
                date(2026, 12, 15): [
                    {"review_fingerprint": f"f{i}", "star": star}
                    for i, star in enumerate((1, 5, 5))
                ]
            },
            detail_rows_by_date={date(2026, 12, 15): 3},
            natural_end=True,
            crossed_date_cutoff=False,
            observed_min_date=date(2026, 12, 15),
            observed_newest_date=date(2026, 12, 15),
        )
        daily._upsert_daily_statuses(adapter, update_rows, preserve_complete=True)
        row2 = self.conn.execute(
            """
            SELECT coverage_status, new_review_count, star_counts, revision,
                   previous_new_review_count, previous_coverage_status
            FROM dws.sellersprite_own_parent_review_daily
            WHERE marketplace='US' AND parent_asin='B0PGTEST01'
              AND local_date='2026-12-15'
            """
        ).fetchone()
        self.assertEqual(row2[0], "complete")
        self.assertEqual(row2[1], 3)
        self.assertEqual(row2[2], {"1": 1, "2": 0, "3": 0, "4": 0, "5": 2})
        self.assertEqual(row2[3], 2)
        self.assertEqual(row2[4], 2)
        self.assertEqual(row2[5], "complete")

    def test_covered_until_greatest_prevents_regression(self) -> None:
        target = daily.ReviewTarget("US", "B0PGTEST02", "manual", date(2026, 12, 1))
        adapter = _ScriptConn(self.conn)
        rows = daily.derive_daily_statuses(
            marketplace="US",
            parent_asin="B0PGTEST02",
            business_tz="America/Los_Angeles",
            local_today=date(2026, 12, 16),
            target_dates=[date(2026, 12, 15)],
            expected_start_date=date(2026, 12, 15),
            expected_end_date=date(2026, 12, 15),
            pages_done=1,
            source_total=2,
            rows_fetched=1,
            fetched_by_date={date(2026, 12, 15): [{"review_fingerprint": "x", "star": 5}]},
            detail_rows_by_date={date(2026, 12, 15): 1},
            natural_end=True,
            crossed_date_cutoff=False,
            observed_min_date=date(2026, 12, 15),
            observed_newest_date=date(2026, 12, 15),
            batch_id="b1",
        )
        rows[0]["covered_until"] = date(2026, 12, 15)
        daily._upsert_daily_statuses(adapter, rows)
        # 后续一条 partial 旧日期带更早 covered_until，不得回退
        older = dict(rows[0])
        older.update(
            {
                "local_date": date(2026, 12, 14),
                "coverage_status": "partial",
                "reason": "partial",
                "new_review_count": None,
                "low_star_count": None,
                "star_counts": None,
                "covered_until": date(2026, 12, 14),
                "reconciled": False,
                "batch_id": "b2",
            }
        )
        daily._upsert_daily_statuses(adapter, [older])
        # 同一行再次更新：EXCLUDED.covered_until 更小，GREATEST 保留旧值
        older2 = dict(older)
        older2["covered_until"] = date(2026, 12, 13)
        older2["reason"] = "partial-2"
        older2["batch_id"] = "b3"
        daily._upsert_daily_statuses(adapter, [older2])
        value = self.conn.execute(
            """
            SELECT covered_until, revision, previous_reason
            FROM dws.sellersprite_own_parent_review_daily
            WHERE marketplace='US' AND parent_asin='B0PGTEST02'
              AND local_date='2026-12-14'
            """
        ).fetchone()
        # 同一主键行：12-14 写入后，第二次带更早 12-13 不得回退
        self.assertEqual(value[0], date(2026, 12, 14))
        self.assertEqual(value[1], 2)
        self.assertEqual(value[2], "partial")
        # 另一日期 12-15 的 complete 行 covered_until 不受影响
        value_15 = self.conn.execute(
            """
            SELECT covered_until FROM dws.sellersprite_own_parent_review_daily
            WHERE marketplace='US' AND parent_asin='B0PGTEST02'
              AND local_date='2026-12-15'
            """
        ).fetchone()
        self.assertEqual(value_15[0], date(2026, 12, 15))

    def test_target_rotation_last_attempt_and_enabled_filter(self) -> None:
        self.conn.execute(
            """
            INSERT INTO mdm.sellersprite_own_review_target
                (marketplace, parent_asin, effective_from, last_attempt_at)
            VALUES
                ('US', 'B0ROT00001', '2020-01-01', NULL),
                ('US', 'B0ROT00002', '2020-01-01', '2026-12-15T10:00:00Z'),
                ('US', 'B0ROT00003', '2020-01-01', '2026-12-16T07:00:00Z'),
                ('US', 'B0ROT00004', '2999-01-01', NULL)
            ON CONFLICT (marketplace, parent_asin) DO UPDATE
            SET effective_from = EXCLUDED.effective_from,
                last_attempt_at = EXCLUDED.last_attempt_at
            """
        )
        adapter = _ScriptConn(self.conn)
        targets = daily._enabled_targets(adapter, marketplace="US")
        self.assertEqual(
            [t.parent_asin for t in targets],
            ["B0ROT00001", "B0ROT00002", "B0ROT00003"],
        )

    def test_zz_rollback_is_executable_and_restores_148_view(self) -> None:
        text = (SQL / "150_sellersprite_own_reviews_daily.sql").read_text(encoding="utf-8")
        start = text.index("-- 回滚（")
        end = text.index("-- 注意：回滚")
        lines = []
        for line in text[start:end].splitlines():
            if line.startswith("--   "):
                lines.append(line[5:])
        rollback_sql = "\n".join(lines).strip() + "\n"
        self.assertIn('DROP VIEW IF EXISTS ads_cn."父ASIN近期评论"', rollback_sql)
        self.assertIn("CREATE VIEW ads_cn.\"父ASIN近期评论\"", rollback_sql)
        self._psql_sql(rollback_sql, "rollback_150.sql")
        view_columns = [
            row[0]
            for row in self.conn.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'ads_cn' AND table_name = '父ASIN近期评论'
                ORDER BY ordinal_position
                """
            ).fetchall()
        ]
        self.assertEqual(len(view_columns), 13)
        self.assertEqual(view_columns[0], "父ASIN")
        self.assertEqual(view_columns[1], "评价日期")
        self.assertNotIn("当地日期", view_columns)
        stg_columns = {
            row[0]
            for row in self.conn.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema='stg' AND table_name='sellersprite_own_parent_review'
                """
            ).fetchall()
        }
        for dropped in ("published_at", "raw_date", "source_tz", "local_date",
                        "date_precision", "is_backfill"):
            self.assertNotIn(dropped, stg_columns)
        self.assertIsNone(
            self.conn.execute(
                "SELECT to_regclass('dws.sellersprite_own_parent_review_daily')"
            ).fetchone()[0]
        )
        self.assertIsNone(
            self.conn.execute(
                "SELECT to_regclass('mdm.sellersprite_own_review_target')"
            ).fetchone()[0]
        )
        self.assertIsNone(
            self.conn.execute(
                "SELECT to_regprocedure('stg.decode_sellersprite_own_review_date(text,text)')"
            ).fetchone()[0]
        )
        self.assertIsNone(
            self.conn.execute(
                "SELECT to_regprocedure('dws.valid_sellersprite_star_counts(jsonb,integer,integer)')"
            ).fetchone()[0]
        )

    def test_zzz_migration_151_content_key_outbox_and_python_parity(self) -> None:
        # 回滚 150 后重新按 150→151 顺序执行，验证 151 可独立回灌且内容标识与 Python 同规则。
        self._psql_file(SQL / "150_sellersprite_own_reviews_daily.sql")
        self._psql_file(SQL / "151_sellersprite_own_review_low_star_alerts.sql")
        rows = self.conn.execute(
            """
            SELECT marketplace, parent_asin, review_date, star, title, content,
                   review_content_key
            FROM stg.sellersprite_own_parent_review
            ORDER BY marketplace, parent_asin
            """
        ).fetchall()
        self.assertTrue(rows)
        for market, parent, review_date, _star, title, content, key in rows:
            expected = own._review_content_key(
                str(market), str(parent), review_date, title, content
            )
            self.assertEqual(key, expected)
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT to_regclass('dws.sellersprite_own_review_alert_outbox')"
            ).fetchone()[0]
        )
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT to_regclass('ads_cn.低星评论提醒待发清单')"
            ).fetchone()[0]
        )
        effective = self.conn.execute(
            """
            SELECT effective_from FROM mdm.sellersprite_review_alert_effective_date
            WHERE marketplace='US'
            """
        ).fetchone()
        self.assertEqual(effective[0], date(2026, 12, 16))
        job = self.conn.execute(
            """
            SELECT source_code, job_name, endpoint, target_table, enabled, settings
            FROM meta.sync_job
            WHERE job_code = 'sellersprite_own_review_alert_outbox'
            """
        ).fetchone()
        self.assertIsNotNone(job)
        self.assertEqual(job[0], 'sellersprite')
        self.assertTrue(job[1])
        self.assertEqual(job[2], 'internal://sellersprite_own_review_alert_outbox')
        self.assertEqual(job[3], 'dws.sellersprite_own_review_alert_outbox')
        self.assertIs(job[4], True)
        self.assertIn('no_messaging', job[5])


    # ---- 事项 189 低星提醒：真实 PG 端到端补充测试 ----
    def _ensure_low_star_stubs(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mdm.employee (
                employee_id bigint PRIMARY KEY,
                full_name text
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mdm.channel_listing (
                channel_listing_id bigint PRIMARY KEY,
                parent_asin text
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mdm.channel_listing_owner_assignment (
                channel_listing_id bigint NOT NULL,
                role_code text NOT NULL,
                is_current boolean NOT NULL,
                employee_id bigint NOT NULL
            )
            """
        )

    def _insert_alert_review_row(
        self,
        *,
        parent_asin: str,
        star: int,
        title: str,
        content: str,
        review_date: date = date(2026, 12, 17),
        local_date: date | None = None,
        first_seen_at: datetime | None = None,
        last_seen_at: datetime | None = None,
        is_backfill: bool = False,
    ) -> str:
        local_date = local_date or review_date
        first_seen_at = first_seen_at or datetime(2026, 12, 17, 1, 0, tzinfo=UTC)
        last_seen_at = last_seen_at or first_seen_at
        fingerprint = own._review_fingerprint(
            parent_asin, review_date, star, title, content
        )
        content_key = own._review_content_key(
            "US", parent_asin, review_date, title, content
        )
        self.conn.execute(
            """
            INSERT INTO stg.sellersprite_own_parent_review (
                marketplace, parent_asin, review_fingerprint, review_date,
                star, title, content, report_month, sync_run_id, payload,
                local_date, date_precision, review_content_key, is_backfill,
                first_seen_at, last_seen_at
            ) VALUES (
                'US', %s, %s, %s, %s, %s, %s, '2026-12-01', 1, '{}'::jsonb,
                %s, 'date_only', %s, %s, %s, %s
            )
            """,
            (
                parent_asin,
                fingerprint,
                review_date,
                star,
                title,
                content,
                local_date,
                content_key,
                is_backfill,
                first_seen_at,
                last_seen_at,
            ),
        )
        return content_key

    def test_zzzz_a_real_pg_skips_backfill_rows(self) -> None:
        self._ensure_low_star_stubs()
        key = self._insert_alert_review_row(
            parent_asin="B0PGBACKFILL",
            star=1,
            title="backfill title",
            content="backfill content",
            is_backfill=True,
        )
        result = low_star_alerts.generate_alerts(
            _ScriptConn(self.conn), marketplace="US"
        )
        self.assertGreaterEqual(result["candidates"], 0)
        seen = self.conn.execute(
            "SELECT 1 FROM dws.sellersprite_own_review_alert_seen "
            "WHERE review_content_key = %s",
            (key,),
        ).fetchone()
        self.assertIsNone(seen)
        outbox = self.conn.execute(
            "SELECT count(*) FROM dws.sellersprite_own_review_alert_outbox "
            "WHERE parent_asin = 'B0PGBACKFILL'"
        ).fetchone()[0]
        self.assertEqual(outbox, 0)

    def test_zzzz_b_real_pg_order_flip_first_star_is_deterministic(self) -> None:
        self._ensure_low_star_stubs()
        # 同一内容标识两行：4★ 先见、1★ 后见；物理插入顺序相反的两组父体。
        # 4★ → 1★ 均不应生成提醒，first_star 必须是 4、current_star=1。
        early = datetime(2026, 12, 17, 1, 0, tzinfo=UTC)
        late = datetime(2026, 12, 17, 2, 0, tzinfo=UTC)
        keys = {}
        for parent, insert_order in (
            ("B0PGFOLLOW1", (1, 4)),  # 列表/物理先 1★ 再 4★
            ("B0PGFOLLOW2", (4, 1)),  # 列表/物理先 4★ 再 1★
        ):
            for star in insert_order:
                keys[parent] = self._insert_alert_review_row(
                    parent_asin=parent,
                    star=star,
                    title="order flip title",
                    content="order flip content",
                    first_seen_at=early if star == 4 else late,
                    last_seen_at=early if star == 4 else late,
                )
        # 反向场景：1★ 先见、5★ 后见；物理先插 5★ 再插 1★，仍必须生成提醒。
        for star in (5, 1):
            key_rev = self._insert_alert_review_row(
                parent_asin="B0PGFOLLOW3",
                star=star,
                title="order flip reverse",
                content="order flip reverse content",
                first_seen_at=early if star == 1 else late,
                last_seen_at=early if star == 1 else late,
            )
        result = low_star_alerts.generate_alerts(
            _ScriptConn(self.conn), marketplace="US"
        )
        self.assertGreater(result["alerts_inserted"], 0)
        for parent, key in keys.items():
            seen = self.conn.execute(
                "SELECT first_star, current_star "
                "FROM dws.sellersprite_own_review_alert_seen "
                "WHERE review_content_key = %s",
                (key,),
            ).fetchone()
            self.assertEqual(seen, (4, 1), parent)
            outbox = self.conn.execute(
                "SELECT count(*) FROM dws.sellersprite_own_review_alert_outbox "
                "WHERE parent_asin = %s",
                (parent,),
            ).fetchone()[0]
            self.assertEqual(outbox, 0, parent)
        seen_rev = self.conn.execute(
            "SELECT first_star, current_star "
            "FROM dws.sellersprite_own_review_alert_seen "
            "WHERE review_content_key = %s",
            (key_rev,),
        ).fetchone()
        self.assertEqual(seen_rev, (1, 5))
        outbox_rev = self.conn.execute(
            "SELECT count(*) FROM dws.sellersprite_own_review_alert_outbox "
            "WHERE parent_asin = 'B0PGFOLLOW3'"
        ).fetchone()[0]
        self.assertEqual(outbox_rev, 2)

    def test_zzzz_c_real_pg_late_three_star_next_day_end_to_end(self) -> None:
        self._ensure_low_star_stubs()
        raw = int(datetime(2026, 12, 16, 20, 0, tzinfo=UTC).timestamp() * 1000)
        conn = _ScriptConn(self.conn)
        inserted, skipped = own._upsert_own_reviews(
            conn,
            parent_asin="B0PGLATE3",
            items=[{
                "date": raw,
                "star": 3,
                "title": "late title",
                "content": "late content",
            }],
            cutoff=date(2026, 12, 16),
            report_month=date(2026, 12, 1),
            run_id=1,
            marketplace="US",
            backfill_new=False,
            late_before=date(2026, 12, 16),
        )
        self.assertEqual((inserted, skipped), (1, 0))
        row = self.conn.execute(
            """
            SELECT local_date, is_backfill, review_content_key
            FROM stg.sellersprite_own_parent_review
            WHERE marketplace='US' AND parent_asin='B0PGLATE3'
            """
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], date(2026, 12, 16))
        self.assertIs(row[1], False)
        result = low_star_alerts.generate_alerts(conn, marketplace="US")
        self.assertGreaterEqual(result["alerts_inserted"], 1)
        seen = self.conn.execute(
            "SELECT first_star, current_star "
            "FROM dws.sellersprite_own_review_alert_seen "
            "WHERE review_content_key = %s",
            (row[2],),
        ).fetchone()
        self.assertEqual(seen, (3, 3))
        roles = [
            r[0]
            for r in self.conn.execute(
                "SELECT recipient_role FROM dws.sellersprite_own_review_alert_outbox "
                "WHERE parent_asin='B0PGLATE3' ORDER BY recipient_role"
            ).fetchall()
        ]
        self.assertEqual(roles, ["operator", "supervisor"])

    def test_zzzz_d_real_pg_placeholder_backfills_supervisor_on_rerun(self) -> None:
        self._ensure_low_star_stubs()
        key = self._insert_alert_review_row(
            parent_asin="B0PGFILL",
            star=2,
            title="fill title",
            content="fill content",
        )
        conn = _ScriptConn(self.conn)
        first = low_star_alerts.generate_alerts(conn, marketplace="US")
        self.assertGreaterEqual(first["alerts_inserted"], 2)
        first_rows = self.conn.execute(
            "SELECT recipient_role, recipient_name, recipient_missing "
            "FROM dws.sellersprite_own_review_alert_outbox "
            "WHERE parent_asin='B0PGFILL' ORDER BY recipient_role"
        ).fetchall()
        self.assertEqual(len(first_rows), 2)
        self.assertTrue(all(r[2] for r in first_rows))
        # 模拟人工把占位行标记为已处理：重跑不能覆盖其状态。
        self.conn.execute(
            """
            UPDATE dws.sellersprite_own_review_alert_outbox
            SET send_status='processed', processed_at=now()
            WHERE parent_asin='B0PGFILL' AND recipient_role='supervisor'
            """
        )
        self.conn.execute(
            """
            INSERT INTO mdm.sellersprite_review_alert_supervisor
                (marketplace, parent_asin, supervisor_name, enabled, source)
            VALUES ('US', 'B0PGFILL', '主管A', true, 'manual')
            """
        )
        second = low_star_alerts.generate_alerts(conn, marketplace="US")
        self.assertGreaterEqual(second["alerts_inserted"], 1)
        rows = self.conn.execute(
            "SELECT recipient_role, recipient_name, recipient_missing, send_status "
            "FROM dws.sellersprite_own_review_alert_outbox "
            "WHERE parent_asin='B0PGFILL' ORDER BY recipient_role, recipient_name"
        ).fetchall()
        self.assertEqual(len(rows), 3)  # 2 旧占位 + 1 新真实主管；运营占位不重复
        operator_rows = [r for r in rows if r[0] == "operator"]
        self.assertEqual(len(operator_rows), 1)
        self.assertTrue(operator_rows[0][2])
        supervisor_real = [
            r for r in rows
            if r[0] == "supervisor" and r[1] == "主管A"
        ]
        self.assertEqual(len(supervisor_real), 1)
        self.assertFalse(supervisor_real[0][2])
        self.assertEqual(supervisor_real[0][3], "pending")
        placeholder = [
            r for r in rows
            if r[0] == "supervisor" and r[1] == low_star_alerts.MISSING_RECIPIENT
        ]
        self.assertEqual(len(placeholder), 1)
        self.assertEqual(placeholder[0][3], "processed")
        seen = self.conn.execute(
            "SELECT first_star, current_star "
            "FROM dws.sellersprite_own_review_alert_seen "
            "WHERE review_content_key = %s",
            (key,),
        ).fetchone()
        self.assertEqual(seen, (2, 2))

    def test_zzzz_e_real_pg_dry_run_duplicate_content_key_counts_once(self) -> None:
        self._ensure_low_star_stubs()
        conn = _ScriptConn(self.conn)
        before = low_star_alerts.generate_alerts(
            conn, marketplace="US", dry_run=True
        )
        key = None
        for star, ts in (
            (2, datetime(2026, 12, 17, 1, 0, tzinfo=UTC)),
            (3, datetime(2026, 12, 17, 2, 0, tzinfo=UTC)),
        ):
            key = self._insert_alert_review_row(
                parent_asin="B0PGDUP",
                star=star,
                title="dup title",
                content="dup content",
                first_seen_at=ts,
                last_seen_at=ts,
            )
        after = low_star_alerts.generate_alerts(
            conn, marketplace="US", dry_run=True
        )
        self.assertEqual(after["candidates"] - before["candidates"], 1)
        self.assertEqual(after["alerts_inserted"] - before["alerts_inserted"], 2)
        seen = self.conn.execute(
            "SELECT 1 FROM dws.sellersprite_own_review_alert_seen "
            "WHERE review_content_key=%s",
            (key,),
        ).fetchone()
        self.assertIsNone(seen)
        outbox = self.conn.execute(
            "SELECT count(*) FROM dws.sellersprite_own_review_alert_outbox "
            "WHERE parent_asin='B0PGDUP'"
        ).fetchone()[0]
        self.assertEqual(outbox, 0)


if __name__ == "__main__":
    unittest.main()
