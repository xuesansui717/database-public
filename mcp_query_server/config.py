"""环境配置（mcp_query_server）。

只读使用项目根目录 `.env`（gitignored），只读，不修改、不回显内容。
密码 `PWD_RO_CODEX` 只从环境变量读取，不得出现在代码、日志、错误信息里。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# 项目根目录（bi_bridge 与本目录并列，根目录为上一级）
ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

# 应用层允许的 schema 白名单（ro_codex 的授权边界；数据库层是最终防线）
ALLOWED_SCHEMAS: tuple[str, ...] = ("ads_cn", "业务", "ads")
# 裸表名（不带 schema）的解析优先级
BARE_NAME_PRIORITY: tuple[str, ...] = ("ads_cn", "业务", "ads")

DEFAULT_TUNNEL_PORT = 15499
DEFAULT_ROW_CAP = 500
DEFAULT_STATEMENT_TIMEOUT_MS = 60_000


@dataclass(frozen=True)
class Settings:
    """数据库与隧道连接参数。password 永不打印。"""

    rds_host: str
    rds_port: int
    database: str
    user: str
    password: str = field(repr=False)
    ssh_host: str
    ssh_port: int
    ssh_user: str
    tunnel_port: int
    row_cap: int
    statement_timeout_ms: int
    connect_timeout_s: int

    @classmethod
    def from_env(cls) -> "Settings":
        def _required(name: str) -> str:
            value = (os.getenv(name) or "").strip()
            if not value:
                raise SystemExit(
                    f"缺少环境变量 {name}。请先在项目根目录 .env 或 shell 环境里配置"
                    "（变量名见 mcp_query_server/README.md，不要把值写进任何代码或文档）。"
                )
            return value

        def _int(name: str, default: int) -> int:
            raw = (os.getenv(name) or "").strip()
            return int(raw) if raw else default

        settings = cls(
            rds_host=_required("RDS_HOST"),
            rds_port=_int("RDS_PORT", 5432),
            database=os.getenv("RDS_DATABASE", "company_data").strip() or "company_data",
            user=(os.getenv("RDS_CODEX_USER") or "ro_codex").strip(),
            password=_required("PWD_RO_CODEX"),
            ssh_host=(os.getenv("SSH_HOST") or "203.0.113.20").strip(),
            ssh_port=_int("SSH_PORT", 22),
            ssh_user=(os.getenv("SSH_USER") or "root").strip(),
            tunnel_port=_int("MCP_TUNNEL_PORT", DEFAULT_TUNNEL_PORT),
            row_cap=max(1, _int("MCP_ROW_CAP", DEFAULT_ROW_CAP)),
            statement_timeout_ms=max(1_000, _int(
                "MCP_STATEMENT_TIMEOUT_MS", DEFAULT_STATEMENT_TIMEOUT_MS
            )),
            connect_timeout_s=10,
        )
        return settings
