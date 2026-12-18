from __future__ import annotations

import subprocess
import sys
import unittest
from datetime import date
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from backfill_lingxing_advertising_monthly import (  # noqa: E402
    monthly_windows,
    run_backfill,
)


class AdvertisingMonthlyBackfillTest(unittest.TestCase):
    def test_splits_partial_and_complete_calendar_months(self) -> None:
        windows = monthly_windows(date(2025, 8, 14), date(2025, 11, 3))
        self.assertEqual(
            [(item.start_date, item.end_date) for item in windows],
            [
                (date(2025, 8, 14), date(2025, 9, 1)),
                (date(2025, 9, 1), date(2025, 10, 1)),
                (date(2025, 10, 1), date(2025, 11, 1)),
                (date(2025, 11, 1), date(2025, 11, 3)),
            ],
        )

    def test_stops_after_first_failed_month(self) -> None:
        calls = []

        def runner(command, **_kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 1 if len(calls) == 2 else 0)

        with self.assertRaisesRegex(RuntimeError, "2025-09-01"):
            run_backfill(
                date(2025, 8, 14), date(2025, 10, 1), runner=runner
            )
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
