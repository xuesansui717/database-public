"""Shared connection settings for the read-only ``company_bots`` export role.

Three scheduled sync scripts (supplier shipments, group-ledger snapshots and
purchase finish reminders) duplicated the same ``_source_settings`` /
``source_connection`` pair; only ``application_name`` differed.  The shared
implementation lives here and each script keeps a thin wrapper with its
historical function name and application name.

This helper is intentionally limited to the ``COMPANY_BOTS_SOURCE_DB_*``
source database.  The RDS/``PG*`` fallback helpers in ``check_connection`` and
``bi_bridge`` have different fallback semantics and remain separate.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg.rows import dict_row


def company_bots_source_settings(
    application_name: str,
    environ: dict[str, str] | None = None,
) -> dict[str, object]:
    values = environ if environ is not None else os.environ
    password = values.get("COMPANY_BOTS_SOURCE_DB_PASSWORD", "").strip()
    if not password:
        raise ValueError("missing COMPANY_BOTS_SOURCE_DB_PASSWORD")
    return {
        "host": values.get("COMPANY_BOTS_SOURCE_DB_HOST", values.get("RDS_HOST", "")),
        "port": int(values.get("COMPANY_BOTS_SOURCE_DB_PORT", values.get("RDS_PORT", "5432"))),
        "dbname": values.get("COMPANY_BOTS_SOURCE_DB_NAME", "company_bots"),
        "user": values.get("COMPANY_BOTS_SOURCE_DB_USER", "company_bots_shipment_export"),
        "password": password,
        "sslmode": values.get("COMPANY_BOTS_SOURCE_DB_SSLMODE", "require"),
        "connect_timeout": 10,
        "application_name": application_name,
    }


@contextmanager
def company_bots_source_connection(
    application_name: str,
) -> Iterator[psycopg.Connection]:
    with psycopg.connect(
        **company_bots_source_settings(application_name),
        row_factory=dict_row,
    ) as connection:
        yield connection
