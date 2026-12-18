"""群台账订单日快照同步（迁移 144 + scripts/sync_company_bots_group_ledger.py）。

锁住的边界：
1. 源库连接复用 COMPANY_BOTS_SOURCE_DB_* 只读导出配置，缺密码必须 fail closed；
2. 列映射覆盖源表全部业务列，文本空串统一转 NULL（「已填/未填」只看 IS NULL）；
3. 增量窗口是 `snapshot_date >= 水位`（含最后一天）：同日重跑要删+重灌当日；
4. 每个快照日期独立提交，水位单调推进，显式回填窗口忽略水位；
5. 汇总视图口径：在产单 = 最新快照日期为全表最大快照日期的采购单；
   ro_metabase 只授 ads/ads_cn 视图，不直接授 dwd，也不授 ro_ai。
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SQL = ROOT / "sql"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import sync_company_bots_group_ledger as module  # noqa: E402
from sync_company_bots_group_ledger import (  # noqa: E402
    _DWD_COLUMNS,
    _INSERT_SQL,
    _map_row,
    _run_sync,
    _source_settings,
    _text,
    _watermark,
)


D1 = date(2026, 12, 1)
D2 = date(2026, 12, 2)
D5 = date(2026, 12, 5)


class FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeSource:
    """模拟 company_bots 源库只读连接（dict_row）。"""

    def __init__(self, rows_by_day):
        self._rows_by_day = rows_by_day
        self.calls = []

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        self.calls.append((normalized, params))
        if "DISTINCT snapshot_date" in normalized:
            days = [day for day in sorted(self._rows_by_day) if day >= params[0]]
            if len(params) > 1 and params[1] is not None:
                days = [day for day in days if day <= params[1]]
            return FakeResult([{"snapshot_date": day} for day in days])
        if "WHERE snapshot_date = %s" in normalized:
            return FakeResult(self._rows_by_day.get(params[0], []))
        raise AssertionError(f"unexpected source SQL: {normalized}")


class _FakeCursor:
    def __init__(self, target):
        self._target = target

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def executemany(self, sql, rows):
        self._target.record_many(sql, rows)


class FakeTarget:
    """模拟数仓写连接：按日保存行，记录 DELETE/INSERT 调用顺序。"""

    def __init__(self, max_snapshot=None, rows_by_day=None):
        self._max = max_snapshot
        self._day_rows = {
            day: list(rows) for day, rows in (rows_by_day or {}).items()
        }
        self.calls = []
        self.inserted = []
        self.commits = 0

    def cursor(self):
        # psycopg3 的 executemany 在 cursor 上，不在 Connection 上
        return _FakeCursor(self)

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        self.calls.append((normalized, params))
        if "max(snapshot_date)" in normalized:
            return FakeResult([(self._max,)])
        if normalized.startswith("SELECT count(*)"):
            return FakeResult([(len(self._day_rows.get(params[0], [])),)])
        if normalized.startswith("DELETE FROM dwd.fact_group_ledger_orders_daily"):
            self._day_rows[params[0]] = []
            return FakeResult([])
        raise AssertionError(f"unexpected target SQL: {normalized}")

    def record_many(self, sql, rows):
        self.calls.append((" ".join(sql.split()), f"<{len(rows)} rows>"))
        rows = list(rows)
        for row in rows:
            self._day_rows.setdefault(row["snapshot_date"], []).append(row)
        self.inserted.extend(rows)

    def commit(self):
        self.commits += 1


def make_row(day, po, **overrides):
    row = {column: None for column in _DWD_COLUMNS}
    row.update({
        "snapshot_date": day,
        "purchase_order_sn": po,
        "supplier_name": "长河",
        "group_name": "群A",
        "group_chat_id": "oc_a",
        "owner_name": "张三",
        "production_status": "生产中",
        "supplier_note": "  已排产 ",
        "plan_ship_date": date(2026, 12, 20),
        "plan_filled_nodes": 2,
        "plan_total_nodes": 3,
        "quantity_ordered": 1200,
        "raw": {"po": po},
        "captured_at": "2026-12-01T08:00:00+08:00",
    })
    row.update(overrides)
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
    assert result["application_name"] == "company-data-group-ledger-sync"


def test_source_settings_require_password():
    with pytest.raises(ValueError, match="COMPANY_BOTS_SOURCE_DB_PASSWORD"):
        _source_settings({"RDS_HOST": "db.internal"})


def test_text_normalization():
    assert _text("  已排产 ") == "已排产"
    assert _text("") is None
    assert _text("   ") is None
    assert _text(None) is None
    assert _text(0) == "0"


def test_map_row_covers_all_columns_and_normalizes_text():
    row = make_row(D1, "PO260901001")
    mapped = _map_row(row)
    assert set(mapped) == set(_DWD_COLUMNS)
    assert mapped["supplier_note"] == "已排产"   # strip
    assert mapped["overdue_reason"] is None      # ''/None → NULL
    assert mapped["plan_ship_date"] == date(2026, 12, 20)
    assert mapped["plan_filled_nodes"] == 2
    assert mapped["quantity_ordered"] == 1200
    # jsonb 列必须 Jsonb 包装，否则 psycopg 无法适配裸 dict
    assert isinstance(mapped["raw"], Jsonb)
    assert mapped["raw"].obj == {"po": "PO260901001"}
    # 键列原样保留
    assert mapped["snapshot_date"] == D1
    assert mapped["purchase_order_sn"] == "PO260901001"


def test_map_row_keeps_missing_raw_as_null():
    mapped = _map_row(make_row(D1, "PO1", raw=None))
    assert mapped["raw"] is None


def test_map_row_turns_blank_text_into_null():
    mapped = _map_row(make_row(D1, "PO1", supplier_note="   ", owner_name=""))
    assert mapped["supplier_note"] is None
    assert mapped["owner_name"] is None


def test_insert_sql_is_idempotent_on_business_key():
    assert "ON CONFLICT (snapshot_date, purchase_order_sn)" in _INSERT_SQL
    assert "synced_at = now()" in _INSERT_SQL
    for column in _DWD_COLUMNS:
        assert f"%({column})s" in _INSERT_SQL


def test_watermark_uses_max_snapshot_date():
    assert _watermark(FakeTarget(max_snapshot=D5)) == D5
    assert _watermark(FakeTarget(max_snapshot=None)) == date(1970, 1, 1)


def test_incremental_window_includes_last_loaded_day_and_advances():
    source = FakeSource({
        D1: [make_row(D1, "PO1")],
        D2: [make_row(D2, "PO1"), make_row(D2, "PO2")],
    })
    target = FakeTarget(max_snapshot=D1, rows_by_day={D1: [{"old": True}]})
    stats = _run_sync(source, target, start_date=None, end_date=None)

    # 水位当天必须重读（>= 而不是 >），否则当天 sheet-sync 的重跑改动会漏掉
    distinct_sql, distinct_params = source.calls[0]
    assert "DISTINCT snapshot_date" in distinct_sql
    assert distinct_params == (D1,)

    assert stats["days_loaded"] == 2
    assert stats["read"] == 3
    assert stats["rows_loaded"] == 3
    assert stats["rows_deleted"] == 1  # 只有水位当天原来有 1 行
    assert stats["watermark_before"] == D1.isoformat()
    assert stats["watermark_after"] == D2.isoformat()
    assert stats["backfill"] == 0


def test_each_day_is_deleted_before_reinserted():
    source = FakeSource({D1: [make_row(D1, "PO1")], D2: [make_row(D2, "PO2")]})
    target = FakeTarget(max_snapshot=None)
    _run_sync(source, target, start_date=None, end_date=None)

    deletes = [
        index for index, (sql, _) in enumerate(target.calls)
        if sql.startswith("DELETE FROM dwd.fact_group_ledger_orders_daily")
    ]
    inserts = [
        index for index, (sql, _) in enumerate(target.calls)
        if "INSERT INTO dwd.fact_group_ledger_orders_daily" in sql
    ]
    assert len(deletes) == 2 and len(inserts) == 2
    # 逐日交错：DELETE(D1) < INSERT(D1) < DELETE(D2) < INSERT(D2)
    assert deletes[0] < inserts[0] < deletes[1] < inserts[1]


def test_same_day_rerun_reloads_only_newest_day():
    source = FakeSource({
        D1: [make_row(D1, "PO1")],
        D2: [make_row(D2, "PO1"), make_row(D2, "PO2")],
    })
    first_target = FakeTarget(max_snapshot=D1)
    _run_sync(source, first_target, start_date=None, end_date=None)

    # 第二次运行：事实表已有 D1/D2，水位推进到 D2，只重灌 D2
    second_target = FakeTarget(
        max_snapshot=D2,
        rows_by_day={D1: [{"old": True}], D2: [{"old": True}, {"old": True}]},
    )
    stats = _run_sync(source, second_target, start_date=None, end_date=None)

    _, distinct_params = source.calls[-3]  # 第二次运行的第一条查询
    assert distinct_params == (D2,)
    delete_days = [
        params[0] for sql, params in second_target.calls
        if sql.startswith("DELETE FROM dwd.fact_group_ledger_orders_daily")
    ]
    assert delete_days == [D2]
    assert stats["rows_loaded"] == 2
    assert stats["watermark_after"] == D2.isoformat()


def test_backfill_start_date_ignores_watermark():
    source = FakeSource({
        D1: [make_row(D1, "PO1")],
        D2: [make_row(D2, "PO1")],
        D5: [make_row(D5, "PO1")],
    })
    target = FakeTarget(max_snapshot=D5)
    stats = _run_sync(source, target, start_date=D1, end_date=None)

    _, distinct_params = source.calls[0]
    assert distinct_params == (D1,)
    assert stats["days_loaded"] == 3
    assert stats["backfill"] == 1
    assert stats["watermark_after"] == D5.isoformat()


def test_end_date_bounds_backfill_window():
    source = FakeSource({
        D1: [make_row(D1, "PO1")],
        D2: [make_row(D2, "PO1")],
        D5: [make_row(D5, "PO1")],
    })
    target = FakeTarget(max_snapshot=None)
    stats = _run_sync(source, target, start_date=D1, end_date=D2)

    _, distinct_params = source.calls[0]
    assert distinct_params == (D1, D2)
    assert stats["days_loaded"] == 2


def test_each_loaded_day_commits_once():
    source = FakeSource({
        D1: [make_row(D1, "PO1")],
        D2: [make_row(D2, "PO1")],
    })
    target = FakeTarget(max_snapshot=None)
    stats = _run_sync(source, target, start_date=None, end_date=None)
    assert target.commits == stats["days_loaded"] == 2


def test_empty_source_keeps_watermark():
    source = FakeSource({})
    target = FakeTarget(max_snapshot=D5)
    stats = _run_sync(source, target, start_date=None, end_date=None)
    assert stats["days_loaded"] == 0
    assert target.commits == 0
    assert stats["watermark_after"] == D5.isoformat()


def test_day_over_safety_limit_fails_loudly(monkeypatch):
    monkeypatch.setattr(module, "DAY_ROW_SAFETY_LIMIT", 2)
    source = FakeSource({
        D1: [make_row(D1, "PO1"), make_row(D1, "PO2"), make_row(D1, "PO3")],
    })
    target = FakeTarget(max_snapshot=None)
    with pytest.raises(RuntimeError, match="safety limit"):
        _run_sync(source, target, start_date=None, end_date=None)


class TestMigration:
    @pytest.fixture(autouse=True)
    def _load(self):
        self.sql = (SQL / "144_group_ledger_orders_daily.sql").read_text(
            encoding="utf-8"
        )

    def test_creates_fact_table_with_unique_business_key(self):
        assert "CREATE TABLE IF NOT EXISTS dwd.fact_group_ledger_orders_daily" in self.sql
        assert "UNIQUE (snapshot_date, purchase_order_sn)" in self.sql

    def test_creates_summary_and_latest_views(self):
        assert "CREATE OR REPLACE VIEW ads.group_ledger_po_latest" in self.sql
        assert "CREATE OR REPLACE VIEW ads.group_ledger_daily_summary" in self.sql
        assert 'CREATE OR REPLACE VIEW ads_cn."群台账在产单汇总"' in self.sql
        assert 'CREATE OR REPLACE VIEW ads_cn."群台账采购单最新快照"' in self.sql

    def test_latest_view_flags_active_by_max_snapshot(self):
        assert "DISTINCT ON (purchase_order_sn)" in self.sql
        assert "ORDER BY purchase_order_sn, snapshot_date DESC" in self.sql
        assert "SELECT max(snapshot_date) FROM dwd.fact_group_ledger_orders_daily" in self.sql
        assert "AS is_active" in self.sql

    def test_summary_view_locks_metric_definitions(self):
        # 在产单数
        assert "count(*) AS active_order_count" in self.sql
        # 预计全部送出日期已填/未填
        assert "count(*) FILTER (WHERE plan_ship_date IS NOT NULL)" in self.sql
        assert "AS plan_ship_date_filled_count" in self.sql
        assert "count(*) FILTER (WHERE plan_ship_date IS NULL)" in self.sql
        assert "AS plan_ship_date_missing_count" in self.sql
        # 供应商备注已填/未填（trim 后判空，空串与 NULL 都算未填）
        assert "NULLIF(btrim(COALESCE(supplier_note, '')), '')" in self.sql
        assert "AS supplier_note_filled_count" in self.sql
        assert "AS supplier_note_missing_count" in self.sql
        # 生产状态分布（jsonb 计数，空值计为「未填」）
        assert "jsonb_object_agg(status_key, status_count ORDER BY status_key)" in self.sql
        assert "AS production_status_counts" in self.sql
        assert "'未填'" in self.sql
        # 最早未完成预计送出日期 = 在产单中 plan_ship_date 已填的最小值
        assert "min(plan_ship_date) AS earliest_pending_plan_ship_date" in self.sql
        # 汇总来自「在产」子集
        assert "WHERE is_active" in self.sql

    def test_summary_view_does_not_fan_out_counts(self):
        """状态分布的多行不能和外层 count(*) 同层 join，否则计数被放大。

        基础计数必须先在自己的 CTE 聚合（base_counts），再按群×跟单
        LEFT JOIN 状态分布（status_counts）。
        """
        assert "base_counts AS (" in self.sql
        assert "LEFT JOIN status_counts AS sc" in self.sql
        # count(*) 只允许出现在 base_counts / status_counts 各自的聚合里，
        # 不允许与 JOIN 同层
        assert "FROM base_counts AS b" in self.sql

    def test_permissions_follow_readonly_discipline(self):
        # dwd 只授 rw_sync（和 ro_all），BI 角色不直接读 dwd
        dwd_grant = self.sql.split(
            "GRANT SELECT, INSERT, UPDATE, DELETE", 1
        )[1].split(";", 1)[0]
        assert "rw_sync" in dwd_grant
        assert "ro_metabase" not in dwd_grant
        assert "ro_ai" not in dwd_grant
        # 视图授 ro_metabase；ro_ai 一律不授（2026-11-12 权限口径）
        assert "TO ro_metabase" in self.sql
        assert "TO ro_ai" not in self.sql
        # ro_all 走条件授权（108 之后新增对象没有默认权限）
        assert "rolname = 'ro_all'" in self.sql

    def test_every_business_column_has_comment(self):
        for column in _DWD_COLUMNS:
            assert (
                f"COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.{column} IS"
                in self.sql
            ), f"缺少字段注释: {column}"
