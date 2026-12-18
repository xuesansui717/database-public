from __future__ import annotations

import sys
import unittest
from datetime import timezone
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_lingxing_inbound_shipments import (  # noqa: E402
    _persist,
    _refresh_dwd,
    _shipment_time,
)


class ShipmentTimeTest(unittest.TestCase):
    def test_prefers_second_precision(self) -> None:
        record = {
            "shipment_time": "2026-08-12",
            "shipment_time_second": "2026-08-12 15:41:49",
        }
        parsed = _shipment_time(record)
        self.assertEqual(parsed.isoformat(), "2026-08-12T15:41:49+08:00")

    def test_falls_back_to_shipment_time(self) -> None:
        record = {"shipment_time": "2026-08-12", "shipment_time_second": " "}
        self.assertEqual(_shipment_time(record).date().isoformat(), "2026-08-12")

    def test_returns_none_when_both_missing(self) -> None:
        self.assertIsNone(_shipment_time({}))
        self.assertIsNone(_shipment_time({"shipment_time": "", "shipment_time_second": "0"}))

    def test_invalid_second_falls_back(self) -> None:
        record = {
            "shipment_time": "2026-08-12 15:41:49",
            "shipment_time_second": "not-a-date",
        }
        self.assertEqual(_shipment_time(record).hour, 15)

    def test_epoch_seconds_are_utc(self) -> None:
        parsed = _shipment_time({"shipment_time_second": 1786000000})
        self.assertEqual(parsed.tzinfo, timezone.utc)


class PersistSqlTest(unittest.TestCase):
    def test_stg_write_includes_shipment_time(self) -> None:
        connection = MagicMock()
        connection.execute.return_value.fetchone.return_value = (1,)

        with unittest.mock.patch(
            "sync_lingxing_inbound_shipments._raw", return_value=(1, True)
        ):
            _persist(
                connection,
                MagicMock(),
                {"id": 1, "shipment_time_second": "2026-08-12 15:41:49"},
                run_id=1,
            )

        sql, params = connection.execute.call_args_list[0].args
        self.assertIn("shipment_time", sql)
        self.assertEqual(len(params), 22)

    def test_dwd_refresh_includes_shipment_time(self) -> None:
        connection = MagicMock()
        connection.execute.return_value.fetchone.return_value = (0,)
        _refresh_dwd(connection, MagicMock(source_account_id=1), run_id=1)
        first_sql = connection.execute.call_args_list[0].args[0]
        self.assertIn("shipment_time", first_sql)


if __name__ == "__main__":
    unittest.main()
