from __future__ import annotations

import sys
import unittest
from datetime import date, datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_checkpoints import (  # noqa: E402
    PendingCheckpoint,
    advance_date_checkpoints,
    date_checkpoint_window,
)
from sync_lingxing_catalog import SHANGHAI, SourceContext  # noqa: E402
from sync_lingxing_product_reviews import (  # noqa: E402
    default_reconcile_window as review_reconcile_window,
)
from sync_lingxing_returns import (  # noqa: E402
    ORDER_SPEC,
    RETURN_SPEC,
    default_reconcile_window as return_reconcile_window,
)


class _Cursor:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class _Connection:
    def __init__(self, checkpoint=None):
        self.checkpoint = checkpoint
        self.calls = []
        self.commits = 0

    def execute(self, sql, params):
        self.calls.append((sql, params))
        if "SELECT source_updated_at" in sql:
            return _Cursor((self.checkpoint,) if self.checkpoint else None)
        return _Cursor()

    def commit(self):
        self.commits += 1


class IncrementalCheckpointTest(unittest.TestCase):
    def setUp(self) -> None:
        self.context = SourceContext(1, 2)

    def test_existing_checkpoint_uses_two_day_overlap(self) -> None:
        connection = _Connection(
            datetime(2026, 8, 10, tzinfo=SHANGHAI)
        )
        window = date_checkpoint_window(
            connection,
            self.context,
            "lingxing_fba_order_item",
            "sid:4424",
            fallback_start=date(2026, 7, 27),
            end_date=date(2026, 8, 11),
            lookback_days=2,
        )
        self.assertEqual(window.start_date, date(2026, 8, 8))
        self.assertEqual(window.end_date, date(2026, 8, 11))
        self.assertTrue(window.had_checkpoint)

    def test_first_enabled_run_keeps_existing_fallback(self) -> None:
        window = date_checkpoint_window(
            _Connection(),
            self.context,
            "lingxing_fba_order_item",
            "sid:4424",
            fallback_start=date(2026, 7, 28),
            end_date=date(2026, 8, 11),
            lookback_days=2,
        )
        self.assertEqual(window.start_date, date(2026, 7, 28))
        self.assertFalse(window.had_checkpoint)

    def test_shadow_without_checkpoint_uses_short_window(self) -> None:
        window = date_checkpoint_window(
            _Connection(),
            self.context,
            "lingxing_fba_order_item",
            "sid:4424",
            fallback_start=date(2026, 7, 28),
            end_date=date(2026, 8, 11),
            lookback_days=2,
            shadow=True,
        )
        self.assertEqual(window.start_date, date(2026, 8, 9))

    def test_advance_writes_partitions_and_global_summary(self) -> None:
        connection = _Connection()
        pending = PendingCheckpoint(
            job_code="lingxing_fba_return",
            source_account_id=2,
            partition_keys=("sid:4424", "sid:4446"),
            boundary_date=date(2026, 8, 11),
            sync_run_id=99,
            mode="incremental",
            lookback_days=2,
            date_filter="date_type=2",
        )
        advance_date_checkpoints(connection, pending)
        inserts = [call for call in connection.calls if "INSERT INTO" in call[0]]
        self.assertEqual(len(inserts), 3)
        self.assertEqual(connection.commits, 1)
        self.assertEqual(inserts[-1][1][0], "lingxing_fba_return")

    def test_resource_date_types_and_reconcile_windows(self) -> None:
        self.assertEqual((ORDER_SPEC.date_type, ORDER_SPEC.incremental_date_type), (1, 2))
        self.assertEqual((RETURN_SPEC.date_type, RETURN_SPEC.incremental_date_type), (2, 2))
        self.assertEqual(
            (return_reconcile_window(date(2026, 8, 10))[1]
             - return_reconcile_window(date(2026, 8, 10))[0]).days,
            30,
        )
        self.assertEqual(
            (review_reconcile_window(date(2026, 8, 10))[1]
             - review_reconcile_window(date(2026, 8, 10))[0]).days,
            90,
        )


if __name__ == "__main__":
    unittest.main()
