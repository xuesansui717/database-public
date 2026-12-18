from __future__ import annotations

import os
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


SERVICE_PROFILES = {
    "sync": ("RDS_SYNC_USER", "rw_sync", "PWD_RW_SYNC"),
    "app": ("RDS_APP_USER", "rw_app", "PWD_RW_APP"),
    "metabase": ("RDS_METABASE_USER", "ro_metabase", "PWD_RO_METABASE"),
    "ai": ("RDS_AI_USER", "ro_ai", "PWD_RO_AI"),
    "codex": ("RDS_CODEX_USER", "ro_codex", "PWD_RO_CODEX"),
    "colleague": ("RDS_COLLEAGUE_USER", "ro_colleague", "PWD_RO_COLLEAGUE"),
    "all": ("RDS_ALL_USER", "ro_all", "PWD_RO_ALL"),
    "admin": ("RDS_ADMIN_USER", "yzyw", "PWD_RW_ADMIN"),  # 管理员账号(DDL权限)
}


def _setting(rds_name: str, pg_name: str, default: str = "") -> str:
    return os.getenv(rds_name) or os.getenv(pg_name) or default


def connection_settings(
    host: str | None = None,
    port: int | None = None,
    profile: str | None = None,
) -> dict[str, object]:
    if profile is None:
        user = _setting("RDS_USER", "PGUSER")
        password = _setting("RDS_PASSWORD", "PGPASSWORD")
    else:
        try:
            user_env, default_user, password_env = SERVICE_PROFILES[profile]
        except KeyError as error:
            choices = ", ".join(sorted(SERVICE_PROFILES))
            raise ValueError(f"Unknown database profile {profile!r}; choose one of: {choices}") from error
        user = os.getenv(user_env, default_user)
        password = os.getenv(password_env, "")

    values = {
        "host": host or _setting("RDS_HOST", "PGHOST"),
        "port": port or int(_setting("RDS_PORT", "PGPORT", "5432")),
        "dbname": _setting("RDS_DATABASE", "PGDATABASE"),
        "user": user,
        "password": password,
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise SystemExit(f"Missing database settings in .env: {', '.join(missing)}")

    return {
        **values,
        "sslmode": _setting("RDS_SSLMODE", "PGSSLMODE", "prefer"),
        "connect_timeout": 10,
    }


def _available_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_tunnel(process: subprocess.Popen[str], port: int) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stderr = process.communicate()[1].strip()
            raise RuntimeError(f"SSH tunnel failed: {stderr or 'ssh exited early'}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError("SSH tunnel did not become ready within 10 seconds")


@contextmanager
def database_endpoint() -> Iterator[tuple[str | None, int | None]]:
    enabled = os.getenv("SSH_ENABLED", "false").lower() == "true"
    if not enabled:
        yield None, None
        return

    ssh_host = os.getenv("SSH_HOST", "")
    ssh_user = os.getenv("SSH_USER", "root")
    ssh_port = os.getenv("SSH_PORT", "22")
    if not ssh_host:
        raise SystemExit("Missing SSH_HOST in .env while SSH_ENABLED=true")

    rds_host = _setting("RDS_HOST", "PGHOST")
    rds_port = int(_setting("RDS_PORT", "PGPORT", "5432"))
    local_port = _available_local_port()
    destination = f"{ssh_user}@{ssh_host}"
    forwarding = f"127.0.0.1:{local_port}:{rds_host}:{rds_port}"
    command = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=15",
        "-p",
        ssh_port,
        "-N",
        "-L",
        forwarding,
        destination,
    ]
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for_tunnel(process, local_port)
        yield "127.0.0.1", local_port
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)


@contextmanager
def database_connection(profile: str | None = None) -> Iterator[psycopg.Connection]:
    with database_endpoint() as (host, port):
        with psycopg.connect(
            **connection_settings(host=host, port=port, profile=profile)
        ) as connection:
            yield connection


def main() -> None:
    profile = os.getenv("DB_PROFILE") or None
    with database_connection(profile=profile) as connection:
        row = connection.execute(
            """
            SELECT
                current_database(),
                current_user,
                current_setting('server_version'),
                now()
            """
        ).fetchone()

    database, user, version, server_time = row
    print(f"Connection OK: database={database}, user={user}")
    print(f"PostgreSQL version: {version}")
    print(f"Server time: {server_time}")


if __name__ == "__main__":
    main()
