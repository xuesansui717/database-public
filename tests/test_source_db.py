from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import source_db  # noqa: E402


class SourceSettingsTest(unittest.TestCase):
    def test_defaults_with_rds_host_fallback(self) -> None:
        settings = source_db.company_bots_source_settings(
            "test-app",
            {
                "RDS_HOST": "db.internal",
                "RDS_PORT": "6543",
                "COMPANY_BOTS_SOURCE_DB_PASSWORD": " secret ",
            },
        )
        self.assertEqual(
            settings,
            {
                "host": "db.internal",
                "port": 6543,
                "dbname": "company_bots",
                "user": "company_bots_shipment_export",
                "password": "secret",
                "sslmode": "require",
                "connect_timeout": 10,
                "application_name": "test-app",
            },
        )

    def test_dedicated_source_env_overrides_fallbacks(self) -> None:
        settings = source_db.company_bots_source_settings(
            "test-app",
            {
                "RDS_HOST": "rds.internal",
                "RDS_PORT": "5432",
                "COMPANY_BOTS_SOURCE_DB_HOST": "source.internal",
                "COMPANY_BOTS_SOURCE_DB_PORT": "5433",
                "COMPANY_BOTS_SOURCE_DB_NAME": "custom_name",
                "COMPANY_BOTS_SOURCE_DB_USER": "custom_user",
                "COMPANY_BOTS_SOURCE_DB_PASSWORD": "pwd",
                "COMPANY_BOTS_SOURCE_DB_SSLMODE": "verify-full",
            },
        )
        self.assertEqual(settings["host"], "source.internal")
        self.assertEqual(settings["port"], 5433)
        self.assertEqual(settings["dbname"], "custom_name")
        self.assertEqual(settings["user"], "custom_user")
        self.assertEqual(settings["password"], "pwd")
        self.assertEqual(settings["sslmode"], "verify-full")
        self.assertEqual(settings["application_name"], "test-app")

    def test_port_defaults_to_5432(self) -> None:
        settings = source_db.company_bots_source_settings(
            "test-app",
            {"RDS_HOST": "db.internal", "COMPANY_BOTS_SOURCE_DB_PASSWORD": "pwd"},
        )
        self.assertEqual(settings["port"], 5432)

    def test_missing_or_blank_password_fails_closed(self) -> None:
        for environ in (
            {"RDS_HOST": "db.internal"},
            {"RDS_HOST": "db.internal", "COMPANY_BOTS_SOURCE_DB_PASSWORD": "   "},
        ):
            with self.subTest(environ=environ):
                with self.assertRaisesRegex(
                    ValueError, "^missing COMPANY_BOTS_SOURCE_DB_PASSWORD$"
                ):
                    source_db.company_bots_source_settings("test-app", environ)


class SourceConnectionTest(unittest.TestCase):
    @mock.patch.object(source_db.psycopg, "connect")
    def test_connection_passes_dict_row_and_returns_context_manager(self, connect) -> None:
        fake_connection = object()
        context = mock.MagicMock()
        context.__enter__.return_value = fake_connection
        connect.return_value = context

        environ = {
            "COMPANY_BOTS_SOURCE_DB_HOST": "source.internal",
            "COMPANY_BOTS_SOURCE_DB_PASSWORD": "pwd",
        }
        with mock.patch.dict(os.environ, environ, clear=True):
            with source_db.company_bots_source_connection("test-app") as connection:
                self.assertIs(connection, fake_connection)

        connect.assert_called_once_with(
            host="source.internal",
            port=5432,
            dbname="company_bots",
            user="company_bots_shipment_export",
            **{"password": "pwd"},
            sslmode="require",
            connect_timeout=10,
            application_name="test-app",
            row_factory=dict_row,
        )
        self.assertIs(connect.call_args.kwargs["row_factory"], dict_row)
        context.__exit__.assert_called_once()


if __name__ == "__main__":
    unittest.main()
