"""迁移台账回归测试（2026-11-09）。

背景：此前 `data_platform.py migrate <id>` 不记录是否已执行，同日上线 092/093
时无法从库内确认哪些迁移已应用；已执行的迁移被改动也发现不了（AGENTS §10）。
现在每次执行都登记 文件名 + sha256，checksum 变化默认拒绝重跑。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import data_platform  # noqa: E402


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _FakeConnection:
    """记录执行的 SQL；用 to_regclass/旁路逻辑模拟台账表存在与否。"""

    def __init__(self, ledger: dict[str, str] | None, statements: list[tuple]):
        self.ledger = ledger
        self.statements = statements

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        self.statements.append((text, params))
        if "to_regclass('meta.schema_migration')" in text:
            return _FakeCursor([(self.ledger is not None,)])
        if text.startswith("SELECT checksum FROM meta.schema_migration"):
            name = params[0]
            if self.ledger is not None and name in self.ledger:
                return _FakeCursor([(self.ledger[name],)])
            return _FakeCursor([])
        if text.startswith("INSERT INTO meta.schema_migration"):
            if self.ledger is not None:
                self.ledger[params[0]] = params[1]
        return _FakeCursor([])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeContext:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *exc):
        return False


class MigrationLedgerTest(unittest.TestCase):
    def _run(self, ledger, path):
        statements: list[tuple] = []
        connection = _FakeConnection(ledger, statements)
        with patch.object(
            data_platform, "database_connection", return_value=_FakeContext(connection)
        ):
            data_platform.run_migration(str(path))
        return statements

    def test_checksum_is_stable_and_short(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "001_demo.sql"
            path.write_text("SELECT 1;\n")
            first = data_platform.migration_checksum(path)
            self.assertEqual(len(first), 16)
            self.assertEqual(first, data_platform.migration_checksum(path))
            path.write_text("SELECT 2;\n")
            self.assertNotEqual(first, data_platform.migration_checksum(path))

    def test_new_migration_is_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "095_demo.sql"
            path.write_text("SELECT 1;\n")
            ledger: dict[str, str] = {}
            statements = self._run(ledger, path)
        self.assertIn("095_demo.sql", ledger)
        self.assertTrue(
            any("INSERT INTO meta.schema_migration" in text for text, _ in statements)
        )

    def test_changed_migration_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "095_demo.sql"
            path.write_text("SELECT 1;\n")
            ledger = {"095_demo.sql": "deadbeefdeadbeef"}
            with self.assertRaises(SystemExit) as ctx:
                self._run(ledger, path)
        self.assertIn("不得修改", str(ctx.exception))
        # 拒绝时不能真的执行迁移 SQL
        self.assertEqual(ledger["095_demo.sql"], "deadbeefdeadbeef")

    def test_same_checksum_allows_idempotent_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "095_demo.sql"
            path.write_text("SELECT 1;\n")
            checksum = data_platform.migration_checksum(path)
            ledger = {"095_demo.sql": checksum}
            statements = self._run(ledger, path)
        self.assertTrue(any("SELECT 1" in text for text, _ in statements))

    def test_missing_ledger_table_does_not_break_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "094_ledger.sql"
            path.write_text("CREATE TABLE IF NOT EXISTS meta.schema_migration ();\n")
            statements = self._run(None, path)
        self.assertTrue(any("CREATE TABLE" in text for text, _ in statements))
        self.assertFalse(
            any("INSERT INTO meta.schema_migration" in text for text, _ in statements)
        )


if __name__ == "__main__":
    unittest.main()
