"""Listen for committed supplier-shipment changes and sync them immediately."""
from __future__ import annotations

import json
import time

import psycopg
from psycopg.rows import dict_row

from sync_company_bots_shipments import _source_settings, sync_supplier_shipments


CHANNEL = "company_bots_supplier_shipments"
RECONNECT_SECONDS = 5


def listen_forever() -> None:
    while True:
        try:
            with psycopg.connect(
                **_source_settings(), row_factory=dict_row, autocommit=True
            ) as connection:
                connection.execute(f"LISTEN {CHANNEL}")
                print(f"listening channel={CHANNEL}", flush=True)
                while True:
                    notifications = list(connection.notifies(timeout=60, stop_after=1))
                    if not notifications:
                        connection.execute("SELECT 1")
                        continue
                    result = sync_supplier_shipments(overlap_minutes=10, batch_size=500)
                    print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
        except (OSError, psycopg.Error) as error:
            print(f"shipment listener reconnecting: {type(error).__name__}: {error}", flush=True)
            time.sleep(RECONNECT_SECONDS)


if __name__ == "__main__":
    listen_forever()
