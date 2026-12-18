"""Tests for the supplier shipment deletion reconciler (migration 147)."""
from __future__ import annotations

import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_company_bots_shipments import (  # noqa: E402
    DEFAULT_MAX_DELETE_RATIO,
    _shipment_upsert_sql,
    fetch_source_submission_ids,
    fetch_warehouse_shipment_summaries,
    reconcile_source_deletions,
    summarize_source_missing,
)


MIGRATION = ROOT / "sql" / "147_supplier_shipment_soft_delete.sql"


def _sid(number: int) -> str:
    return str(uuid.UUID(int=number))


def _summary(number: int, status: str = "accepted", *, items: int = 2,
             qty: float = 10.0) -> dict:
    return {
        "source_submission_id": _sid(number),
        "status": status,
        "last_synced_at": "2026-11-30T00:00:00+00:00",
        "item_count": items,
        "shipped_qty": qty,
    }


class _Cursor:
    def __init__(self, rows=(), rowcount: int = 0) -> None:
        self.rows = list(rows)
        self.rowcount = rowcount

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _FakeDb:
    """Routes the handful of SQL statements the reconciler issues."""

    def __init__(
        self,
        *,
        summaries=(),
        source_ids=(),
        deleted_ids=(),
        supported: bool = True,
        update_rowcount: int = 1,
    ) -> None:
        self.summaries = list(summaries)
        self.source_ids = list(source_ids)
        self.deleted_ids = list(deleted_ids)
        self.supported = supported
        self.update_rowcount = update_rowcount
        self.queries: list[tuple[str, object]] = []

    def execute(self, sql: str, params=None):
        self.queries.append((sql, params))
        if "information_schema.columns" in sql:
            return _Cursor([(3 if self.supported else 0,)])
        if "item_rollup" in sql:
            rows = [
                (
                    row["source_submission_id"],
                    row["status"],
                    datetime(2026, 11, 30, tzinfo=timezone.utc),
                    row["item_count"],
                    row["shipped_qty"],
                )
                for row in self.summaries
            ]
            return _Cursor(rows)
        if "FROM company_bots.supplier_submissions" in sql:
            return _Cursor([(value,) for value in self.source_ids])
        if sql.lstrip().startswith("SELECT") and "deleted_reason = %s" in sql:
            return _Cursor([(value,) for value in self.deleted_ids])
        if sql.lstrip().startswith("UPDATE"):
            return _Cursor(rowcount=self.update_rowcount)
        raise AssertionError(f"unexpected SQL: {sql}")

    def updates(self) -> list[tuple[str, object]]:
        return [
            (sql, params) for sql, params in self.queries
            if sql.lstrip().startswith("UPDATE")
        ]


class _DictSource:
    def execute(self, sql: str, params=None):
        return _Cursor([{"id": _sid(7)}])


def test_source_ids_accept_dict_rows_from_the_bots_database() -> None:
    """source_connection uses dict_row; tuple indexing silently breaks it."""
    assert fetch_source_submission_ids(_DictSource()) == [_sid(7)]


def test_summarize_lists_only_ids_missing_from_source() -> None:
    summaries = [
        _summary(1, "accepted", items=4, qty=100),
        _summary(2, "accepted", items=2, qty=20),
        _summary(3, "needs_input", items=3, qty=30),
        _summary(4, "rejected", items=1, qty=5),
    ]
    plan = summarize_source_missing(
        summaries, [_sid(1), _sid(2)], allow_mass_delete=True,
    )

    assert plan["source_submission_ids"] == 2
    assert plan["warehouse_current_shipments"] == 4
    assert plan["missing_shipments"] == 2
    assert plan["missing_items"] == 4
    assert plan["missing_shipped_qty"] == 35
    assert [row["source_submission_id"] for row in plan["rows"]] == [
        _sid(3), _sid(4),
    ]
    assert plan["by_status"] == {
        "needs_input": {"shipments": 1, "items": 3, "shipped_qty": 30.0},
        "rejected": {"shipments": 1, "items": 1, "shipped_qty": 5.0},
    }


def test_normal_incremental_has_nothing_to_delete() -> None:
    summaries = [_summary(1), _summary(2)]
    plan = summarize_source_missing(summaries, [_sid(1), _sid(2), _sid(3)])
    assert plan["missing_shipments"] == 0
    assert plan["rows"] == []
    assert plan["by_status"] == {}


def test_empty_source_never_wipes_the_warehouse() -> None:
    try:
        summarize_source_missing([_summary(1)], [])
    except RuntimeError as error:
        assert "zero shipment ids" in str(error)
    else:
        raise AssertionError("an empty source ID set must fail closed")


def test_mass_delete_ratio_requires_explicit_opt_in() -> None:
    summaries = [_summary(1), _summary(2), _summary(3), _summary(4)]
    try:
        summarize_source_missing(summaries, [_sid(1)])
    except RuntimeError as error:
        assert "--allow-mass-delete" in str(error)
    else:
        raise AssertionError("large source shrink must stop and ask a human")

    plan = summarize_source_missing(
        summaries, [_sid(1)], allow_mass_delete=True,
    )
    assert plan["missing_shipments"] == 3
    assert plan["missing_ratio"] == 0.75


def test_default_ratio_is_the_documented_value() -> None:
    assert DEFAULT_MAX_DELETE_RATIO == 0.25


def test_warehouse_summaries_filter_current_rows_only() -> None:
    db = _FakeDb(supported=True)
    fetch_warehouse_shipment_summaries(db, supported=True)
    assert "WHERE s.is_current" in db.queries[-1][0]

    db = _FakeDb(supported=False)
    fetch_warehouse_shipment_summaries(db, supported=False)
    assert "WHERE s.is_current" not in db.queries[-1][0]


def test_dry_run_reports_but_never_updates() -> None:
    db = _FakeDb(
        summaries=[_summary(1), _summary(2), _summary(3)],
        source_ids=[_sid(1), _sid(2)],
        deleted_ids=[_sid(1)],
    )
    plan = reconcile_source_deletions(db, db, dry_run=True)

    assert plan["missing_shipments"] == 1
    assert plan["applied"] == 0
    assert plan["restored"] == 0
    assert plan["restorable_shipments"] == 1
    assert db.updates() == []


def test_apply_marks_missing_and_restores_reappeared() -> None:
    db = _FakeDb(
        summaries=[_summary(1), _summary(2), _summary(3)],
        source_ids=[_sid(1), _sid(2)],
        deleted_ids=[_sid(1)],
        update_rowcount=1,
    )
    plan = reconcile_source_deletions(
        db, db, dry_run=False, allow_mass_delete=True,
    )

    assert plan["applied"] == 1
    assert plan["restored"] == 1
    updates = db.updates()
    assert len(updates) == 2

    mark_sql, mark_params = updates[0]
    assert "SET is_current = false" in mark_sql
    assert "WHERE is_current" in mark_sql
    assert mark_params[0] == "source_missing"
    assert mark_params[1] == [uuid.UUID(_sid(3))]

    restore_sql, restore_params = updates[1]
    assert "SET is_current = true" in restore_sql
    assert restore_params[1] == [uuid.UUID(_sid(1))]


def test_apply_with_no_missing_rows_is_a_noop() -> None:
    db = _FakeDb(
        summaries=[_summary(1)],
        source_ids=[_sid(1)],
        deleted_ids=[],
    )
    plan = reconcile_source_deletions(db, db, dry_run=False)
    assert plan["applied"] == 0
    assert plan["restored"] == 0
    assert db.updates() == []


def test_apply_before_migration_is_read_only() -> None:
    db = _FakeDb(
        summaries=[_summary(1), _summary(2)],
        source_ids=[_sid(1)],
        supported=False,
    )
    plan = reconcile_source_deletions(
        db, db, dry_run=False, allow_mass_delete=True,
    )

    assert plan["soft_delete_supported"] is False
    assert plan["missing_shipments"] == 1
    assert plan["applied"] == 0
    assert plan["restored"] == 0
    assert "migration 147" in plan["note"]
    assert db.updates() == []


def test_upsert_sql_restores_soft_deleted_rows_only_after_migration() -> None:
    legacy = _shipment_upsert_sql(False)
    assert "is_current" not in legacy
    assert "deleted_at" not in legacy

    current = _shipment_upsert_sql(True)
    assert "is_current = true" in current
    assert "deleted_at = NULL" in current
    assert "deleted_reason = NULL" in current
    assert "ON CONFLICT (source_submission_id) DO UPDATE" in current


def test_migration_filters_every_dependent_view() -> None:
    text = MIGRATION.read_text(encoding="utf-8")
    views = (
        "ads.supplier_shipment_overview",
        "ads.purchase_chain_with_shipments",
        "ads.purchase_chain_trace",
        "ads.supplier_shipment_exceptions",
        "ads.purchase_chain_diagnostics",
        "supplier_ro.supplier_shipment_items_current",
    )
    for name in views:
        marker = f"CREATE OR REPLACE VIEW {name} AS"
        assert marker in text, name
        block = text.split(marker, 1)[1]
        next_view = block.find("CREATE OR REPLACE VIEW ")
        if next_view != -1:
            block = block[:next_view]
        assert "s.is_current" in block, f"{name} must filter soft-deleted shipments"

    assert "ADD COLUMN IF NOT EXISTS is_current" in text
    assert "ADD COLUMN IF NOT EXISTS deleted_at" in text
    assert "ADD COLUMN IF NOT EXISTS deleted_reason" in text
