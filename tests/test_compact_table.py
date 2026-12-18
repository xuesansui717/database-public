"""compact_table.py 的空间预检守卫（2026-11-12）。

重写大表（VACUUM FULL）是"新建一份再换名"，旧副本在完成前仍占空间。
只按活数据算需求会漏掉索引重建，导致在 RDS 上撞配额（disk full）。
本测试锁住估算口径与拒绝逻辑。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from compact_table import GB, plan_compaction  # noqa: E402


class _Cursor:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _FakeConnection:
    """db_size / 表大小 / pgstattuple 三处查询返回固定值。"""

    def __init__(self, db_bytes, file_bytes, heap_bytes, index_bytes,
                 live_bytes, free_inside, exists=True):
        self.db_bytes = db_bytes
        self.file_bytes = file_bytes
        self.heap_bytes = heap_bytes
        self.index_bytes = index_bytes
        self.live_bytes = live_bytes
        self.free_inside = free_inside
        self.exists = exists

    def execute(self, sql, params=None):
        if "to_regclass" in sql:
            return _Cursor([self.exists])
        if "pg_database_size" in sql:
            return _Cursor([self.db_bytes])
        if "pg_indexes_size" in sql:
            return _Cursor([self.index_bytes])
        if "pg_total_relation_size" in sql and "pg_relation_size" in sql:
            return _Cursor([self.file_bytes, self.heap_bytes])
        if "pgstattuple" in sql:
            # (table_len, tuple_count, tuple_len, tuple_percent, dead_count, dead_len,
            #  dead_percent, free_space, free_percent)
            return _Cursor([self.heap_bytes, 0, self.live_bytes, 0.0, 0, 0, 0.0,
                            self.free_inside, 0.0])
        raise AssertionError(f"unexpected SQL: {sql}")


class PlanCompactionTest(unittest.TestCase):
    def test_requirement_includes_index_rebuild(self) -> None:
        """60GB 表、40GB 活数据、10GB 索引 → 需求必须是 (40+10)×headroom，而不是 40×headroom。"""
        connection = _FakeConnection(
            db_bytes=70 * GB, file_bytes=60 * GB, heap_bytes=50 * GB,
            index_bytes=10 * GB, live_bytes=40 * GB, free_inside=5 * GB,
        )
        plan = plan_compaction(connection, "ods.t", quota_gb=100, headroom=1.25)
        self.assertEqual(plan["index_bytes"], 10 * GB)
        self.assertEqual(plan["required_bytes"], int((40 + 10) * GB * 1.25))
        self.assertFalse(plan["feasible"])

    def test_feasible_when_free_space_covers_new_copy(self) -> None:
        connection = _FakeConnection(
            db_bytes=60 * GB, file_bytes=38 * GB, heap_bytes=28 * GB,
            index_bytes=8 * GB, live_bytes=24 * GB, free_inside=4 * GB,
        )
        plan = plan_compaction(connection, "ods.t", quota_gb=130, headroom=1.25)
        self.assertEqual(plan["free_bytes"], 70 * GB)
        self.assertTrue(plan["feasible"])

    def test_missing_table_exits(self) -> None:
        connection = _FakeConnection(0, 0, 0, 0, 0, 0, exists=False)
        with self.assertRaises(SystemExit):
            plan_compaction(connection, "ods.nope", quota_gb=100, headroom=1.25)


class RedundantIndexMigrationTest(unittest.TestCase):
    """迁移 101：删冗余索引，但不得误删唯一索引。"""

    def test_drops_only_prefix_index(self) -> None:
        sql = (ROOT / "sql" / "101_drop_redundant_ods_index.sql").read_text(encoding="utf-8")
        drops = re.findall(r"DROP INDEX IF EXISTS ([\w.]+)", sql)
        self.assertEqual(drops, ["ods.idx_source_api_raw_record"])
        self.assertIn("source_api_raw_source_account_id_resource_code_source_recor_key", sql)


if __name__ == "__main__":
    unittest.main()
