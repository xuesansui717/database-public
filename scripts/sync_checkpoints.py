"""Shared date-window checkpoints for Lingxing incremental jobs."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Iterable

from psycopg.types.json import Jsonb

from sync_lingxing_catalog import SHANGHAI, SourceContext


@dataclass(frozen=True)
class DateCheckpointWindow:
    start_date: date
    end_date: date
    partition_key: str
    had_checkpoint: bool


@dataclass(frozen=True)
class PendingCheckpoint:
    job_code: str
    source_account_id: int
    partition_keys: tuple[str, ...]
    boundary_date: date
    sync_run_id: int
    mode: str
    lookback_days: int
    date_filter: str


def read_partition_checkpoint(
    connection,
    context: SourceContext,
    job_code: str,
    partition_key: str,
) -> datetime | None:
    row = connection.execute(
        """
        SELECT source_updated_at
        FROM meta.sync_job_partition
        WHERE job_code=%s AND source_account_id=%s
          AND partition_key=%s AND enabled
        """,
        (job_code, context.source_account_id, partition_key),
    ).fetchone()
    return row[0] if row else None


def date_checkpoint_window(
    connection,
    context: SourceContext,
    job_code: str,
    partition_key: str,
    *,
    fallback_start: date,
    end_date: date,
    lookback_days: int,
    shadow: bool = False,
) -> DateCheckpointWindow:
    """Return a date-granularity window with a deliberate overlap.

    ``end_date`` is the next boundary for left-closed/right-open APIs. For an
    inclusive API the caller passes the visible end date here, and stores
    ``end_date + 1 day`` as the pending checkpoint boundary.
    """
    if lookback_days < 1:
        raise ValueError("lookback_days must be positive")
    checkpoint = read_partition_checkpoint(
        connection, context, job_code, partition_key
    )
    if checkpoint is None:
        start_date = (
            end_date - timedelta(days=lookback_days)
            if shadow
            else fallback_start
        )
        return DateCheckpointWindow(
            start_date, end_date, partition_key, False
        )
    boundary = checkpoint.astimezone(SHANGHAI).date()
    return DateCheckpointWindow(
        min(boundary - timedelta(days=lookback_days), end_date),
        end_date,
        partition_key,
        True,
    )


def advance_date_checkpoints(
    connection,
    pending: PendingCheckpoint,
) -> None:
    """Advance watermarks only after the caller's quality checks passed."""
    partition_keys = tuple(dict.fromkeys(pending.partition_keys))
    boundary = datetime.combine(
        pending.boundary_date, time.min, tzinfo=SHANGHAI
    )
    details = {
        "sync_mode": pending.mode,
        "lookback_days": pending.lookback_days,
        "date_filter": pending.date_filter,
    }
    for partition_key in partition_keys:
        connection.execute(
            """
            INSERT INTO meta.sync_job_partition (
                job_code, source_account_id, partition_key,
                cursor_value, source_updated_at, last_success_run_id, details
            )
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (job_code, source_account_id, partition_key) DO UPDATE
            SET cursor_value=EXCLUDED.cursor_value,
                source_updated_at=EXCLUDED.source_updated_at,
                last_success_run_id=EXCLUDED.last_success_run_id,
                details=EXCLUDED.details,
                enabled=true,
                updated_at=now()
            """,
            (
                pending.job_code,
                pending.source_account_id,
                partition_key,
                boundary.isoformat(),
                boundary,
                pending.sync_run_id,
                Jsonb(details),
            ),
        )
    connection.execute(
        """
        INSERT INTO meta.sync_checkpoint (
            job_code, cursor_value, source_updated_at,
            last_success_run_id, details
        )
        VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (job_code) DO UPDATE
        SET cursor_value=EXCLUDED.cursor_value,
            source_updated_at=EXCLUDED.source_updated_at,
            last_success_run_id=EXCLUDED.last_success_run_id,
            details=EXCLUDED.details,
            updated_at=now()
        """,
        (
            pending.job_code,
            boundary.isoformat(),
            boundary,
            pending.sync_run_id,
            Jsonb({**details, "partitions": len(partition_keys)}),
        ),
    )
    connection.commit()


def advance_pending_checkpoints(
    pending_items: Iterable[PendingCheckpoint],
    *,
    connection_factory,
) -> None:
    items = tuple(pending_items)
    if not items:
        return
    with connection_factory(profile="sync") as connection:
        for pending in items:
            advance_date_checkpoints(connection, pending)
