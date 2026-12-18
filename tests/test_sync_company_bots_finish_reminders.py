"""交期提醒任务同步（迁移 145/146 + scripts/sync_company_bots_finish_reminders.py）。

锁住的边界：
1. 源库连接复用 COMPANY_BOTS_SOURCE_DB_* 只读导出配置，缺密码必须 fail closed；
2. 列映射覆盖迁移 146 的全部业务列（synced_at 是数仓本地列，不从源表取）；
3. 全量按 id upsert，占位符数量与列数一一对应；
4. 空源表返回全 0，不提交事务；
5. 统计 closed/open/max_updated_at 来自本轮源数据；
6. 命令已注册在 data_platform.py；
7. 145/146 的视图、注释与权限口径符合只读纪律（BI 只读 ads/ads_cn，不授 ro_ai）。
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SQL = ROOT / "sql"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import sync_company_bots_finish_reminders as module  # noqa: E402
from sync_company_bots_finish_reminders import (  # noqa: E402
    _DWD_COLUMNS,
    _INSERT_SQL,
    _SELECT_SQL,
    _map_row,
    _run_sync,
    _source_settings,
)


EXPECTED_COLUMNS = (
    "id", "org_id", "service_id", "milestone", "purchase_order_sn",
    "supplier_id", "supplier_name", "chat_id", "ledger_url",
    "owner_name", "owner_open_id", "expected_finish_date", "baseline_date",
    "baseline_note", "stage", "status",
    "group_sent_at", "group_attempts", "owner_sent_at", "owner_confirm_sent_at",
    "supervisor_sent_at", "owner_renudge_count", "owner_renudged_at",
    "next_action_at", "supplier_ack_at", "supplier_ack_by", "supplier_ack_date",
    "owner_decision", "owner_decided_at", "owner_decided_by",
    "close_reason", "closed_at", "created_at", "updated_at", "group_message_id",
)


class FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)


class FakeSource:
    def __init__(self, rows):
        self._rows = list(rows)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))
        return FakeResult(self._rows)


class _FakeCursor:
    def __init__(self, target):
        self._target = target

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def executemany(self, sql, rows):
        self._target.batches.append((sql, list(rows)))
        self._target.inserted.extend(rows)


class FakeTarget:
    def __init__(self):
        self.batches = []
        self.inserted = []
        self.commits = 0

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1


def make_row(task_id, *, status="open", milestone="T-7", updated_at=None):
    row = {column: None for column in _DWD_COLUMNS}
    row.update({
        "id": task_id,
        "org_id": "org-1",
        "service_id": "purchase_assistant",
        "milestone": milestone,
        "purchase_order_sn": "PO260901001",
        "supplier_id": "S01",
        "supplier_name": "长河",
        "owner_name": "张三",
        "expected_finish_date": date(2026, 12, 20),
        "baseline_date": date(2026, 12, 20),
        "stage": "group",
        "status": status,
        "group_attempts": 0,
        "owner_renudge_count": 0,
        "created_at": datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc),
        "updated_at": updated_at or datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc),
        "group_message_id": "",
    })
    return row


def test_source_settings_reuse_company_bots_export_env():
    result = _source_settings({
        "RDS_HOST": "db.internal",
        "RDS_PORT": "5432",
        "COMPANY_BOTS_SOURCE_DB_PASSWORD": "secret",
    })
    assert result["dbname"] == "company_bots"
    assert result["user"] == "company_bots_shipment_export"
    assert result["host"] == "db.internal"
    assert result["application_name"] == "company-data-finish-reminder-sync"


def test_source_settings_require_password():
    with pytest.raises(ValueError, match="COMPANY_BOTS_SOURCE_DB_PASSWORD"):
        _source_settings({"RDS_HOST": "db.internal"})


def test_columns_match_migration_contract():
    assert _DWD_COLUMNS == EXPECTED_COLUMNS
    assert "synced_at" not in _DWD_COLUMNS  # 数仓本地列，由 now() 生成


def test_select_reads_exactly_the_mapped_columns():
    assert _SELECT_SQL.startswith("SELECT id, org_id, service_id")
    assert "FROM company_bots.purchase_finish_reminders" in _SELECT_SQL
    assert "ORDER BY id" in _SELECT_SQL


def test_map_row_covers_all_columns_and_keeps_empty_strings():
    row = make_row("task-1")
    mapped = _map_row(row)
    assert set(mapped) == set(_DWD_COLUMNS)
    assert mapped["id"] == "task-1"
    assert mapped["milestone"] == "T-7"
    # 源表用 '' 表示未设置，数量同步不做空串→NULL 清洗
    assert mapped["group_message_id"] == ""
    assert mapped["owner_open_id"] is None


def test_insert_sql_upserts_on_id_with_one_placeholder_per_column():
    assert "ON CONFLICT (id) DO UPDATE SET" in _INSERT_SQL
    assert "synced_at = now()" in _INSERT_SQL
    assert _INSERT_SQL.count("%(") == len(_DWD_COLUMNS)
    for column in _DWD_COLUMNS:
        assert f"%({column})s" in _INSERT_SQL
        if column != "id":
            assert f"{column} = EXCLUDED.{column}" in _INSERT_SQL


def test_empty_source_returns_zero_and_does_not_commit():
    target = FakeTarget()
    stats = _run_sync(FakeSource([]), target, batch_size=500)
    assert stats == {
        "source_rows": 0,
        "written": 0,
        "closed": 0,
        "open": 0,
        "max_updated_at": None,
    }
    assert target.batches == []
    assert target.commits == 0


def test_full_sync_counts_open_closed_and_latest_update():
    rows = [
        make_row("task-1", status="open",
                 updated_at=datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)),
        make_row("task-2", status="closed", milestone="ND",
                 updated_at=datetime(2026, 12, 10, 9, 30, tzinfo=timezone.utc)),
        make_row("task-3", status="open", milestone="OVERDUE",
                 updated_at=datetime(2026, 12, 8, 7, 0, tzinfo=timezone.utc)),
    ]
    target = FakeTarget()
    stats = _run_sync(FakeSource(rows), target, batch_size=500)

    assert stats["source_rows"] == 3
    assert stats["written"] == 3
    assert stats["open"] == 2
    assert stats["closed"] == 1
    assert stats["max_updated_at"] == "2026-12-10T09:30:00+00:00"
    assert target.commits == 1
    assert len(target.inserted) == 3


def test_batch_size_splits_executemany_calls():
    rows = [make_row(f"task-{index}") for index in range(5)]
    target = FakeTarget()
    _run_sync(FakeSource(rows), target, batch_size=2)
    assert [len(batch) for _, batch in target.batches] == [2, 2, 1]


def test_main_failure_exits_non_zero_without_password(monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(module, "sync_finish_reminders", boom)
    monkeypatch.setattr(sys, "argv", ["prog"])
    with pytest.raises(SystemExit) as excinfo:
        module.main()
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "RuntimeError: connection refused" in err


class TestMigrations:
    def test_145_adds_daily_snapshot_views(self):
        sql = (SQL / "145_ads_group_ledger_order_daily.sql").read_text(encoding="utf-8")
        assert "CREATE OR REPLACE VIEW ads.group_ledger_order_daily" in sql
        assert 'CREATE OR REPLACE VIEW ads_cn."群台账逐日快照"' in sql
        assert "FROM dwd.fact_group_ledger_orders_daily" in sql
        # 逐日 append-only 语义写进注释，避免被误用成最新快照
        assert "append-only" in sql
        assert "停留/停滞" in sql
        for column in (
            "purchase_order_sn", "snapshot_date", "production_status",
            "owner_name", "group_name", "supplier_id", "supplier_name",
            "expected_finish_date", "supplier_note", "plan_ship_date",
            "order_date", "order_age_days", "quantity_inbound",
            "quantity_pending",
        ):
            assert column in sql
        # BI 只读视图；ro_ai 一律不授
        assert "TO ro_metabase" in sql
        assert "TO ro_ai" not in sql
        assert "rolname = 'ro_all'" in sql
        # 业务命名（2026-12-11 复核）：expected_finish_date 才是「预计全部送出日期」
        assert 'expected_finish_date AS "预计全部送出日期"' in sql
        assert 'plan_ship_date AS "生产计划出货日期"' in sql
        assert "预计完成日期" not in sql

    def test_146_creates_reminder_fact_and_views(self):
        sql = (SQL / "146_purchase_finish_reminders_sync.sql").read_text(encoding="utf-8")
        assert "CREATE TABLE IF NOT EXISTS dwd.fact_purchase_finish_reminders" in sql
        assert "id uuid PRIMARY KEY" in sql
        assert "CREATE OR REPLACE VIEW ads.purchase_finish_reminder_tasks" in sql
        assert 'CREATE OR REPLACE VIEW ads_cn."采购交期提醒任务"' in sql
        # 0098 扩展的逾期轨道
        for milestone in ("T-7", "T-3", "ND", "OVERDUE"):
            assert milestone in sql
        assert "group_message_id" in sql
        assert "synced_at" in sql
        # 权限口径
        assert "TO rw_sync" in sql
        assert "TO ro_metabase" in sql
        assert "TO ro_ai" not in sql
        assert "rolname = 'ro_all'" in sql
        # 业务命名（2026-12-11 复核）：expected_finish_date 是台账「预计全部送出日期」
        assert 'expected_finish_date AS "预计全部送出日期"' in sql
        assert "预计完成日期" not in sql

    def test_146_every_mirrored_column_has_comment(self):
        sql = (SQL / "146_purchase_finish_reminders_sync.sql").read_text(encoding="utf-8")
        for column in _DWD_COLUMNS:
            assert (
                f"COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.{column} IS"
                in sql
            ), f"缺少字段注释: {column}"

    def test_command_is_registered_in_data_platform(self):
        source = (SCRIPTS / "data_platform.py").read_text(encoding="utf-8")
        assert "from sync_company_bots_finish_reminders import sync_finish_reminders" in source
        assert '"sync-finish-reminders"' in source
        assert 'args.command == "sync-finish-reminders"' in source
