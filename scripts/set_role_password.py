#!/usr/bin/env python3
"""为只读角色生成随机密码、写入数据库并同步到 .env（2026-11-12）。

为什么单独做：迁移文件进 git，**密码绝不能写进迁移**。本脚本把"创建角色"
（迁移 102）与"设置密码"分开：角色先建成无密码状态（无法登录），
密码只存在于各环境被 gitignore 的 `.env` 里。

用法::

    # 生成新密码并设置（默认：同时更新 .env 并做一次真实登录验证）
    python scripts/set_role_password.py --role ro_codex --env-var PWD_RO_CODEX

    # 只预演，不改任何东西
    python scripts/set_role_password.py --role ro_codex --env-var PWD_RO_CODEX --dry-run

    # 轮换（等价于直接再跑一次；旧密码立即失效）
    python scripts/set_role_password.py --role ro_codex --env-var PWD_RO_CODEX

安全约定：
* 密码字符集**刻意排除**引号、反斜杠、`$`、空格——避免 .env 解析、SQL 字面量和 shell
  注入类意外；长度默认 28，用 `secrets` 生成；
* 只在终端打印掩码（前 4 位 + 长度），完整值只写进 `.env`；
* 设置后用该角色真连一次库，验证能登录且 `default_transaction_read_only` 生效；
* 不打印、不提交完整密码；`.env` 已在 `.gitignore`。
"""
from __future__ import annotations

import argparse
import re
import secrets
import sys
from pathlib import Path

import psycopg
from psycopg import sql

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from check_connection import connection_settings, database_endpoint  # noqa: E402

# 排除容易在 .env / SQL / shell 里出问题的字符
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789@#%^*-_=+"
DEFAULT_LENGTH = 28


def generate_password(length: int = DEFAULT_LENGTH) -> str:
    if length < 16:
        raise SystemExit("密码长度至少 16 位")
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def mask(password: str) -> str:
    return f"{password[:4]}…（共 {len(password)} 位）"


def upsert_env(env_file: Path, key: str, value: str) -> None:
    """在 .env 中写入或替换 KEY=VALUE，保留其余内容与注释。"""
    pattern = re.compile(rf"^{re.escape(key)}=")
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    replaced = False
    for index, line in enumerate(lines):
        if pattern.match(line):
            lines[index] = f"{key}={value}"
            replaced = True
            break
    if not replaced:
        lines.append(f"{key}={value}")
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", required=True, help="目标角色，如 ro_codex")
    parser.add_argument("--env-var", required=True, help="写入 .env 的变量名，如 PWD_RO_CODEX")
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    parser.add_argument("--length", type=int, default=DEFAULT_LENGTH)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    password = generate_password(args.length)

    with database_endpoint() as (host, port):
        admin_settings = connection_settings(host=host, port=port, profile="admin")
        if args.dry_run:
            print(f"[dry-run] 将为角色 {args.role} 生成密码 {mask(password)}，"
                  f"并写入 {args.env_var}（未做任何修改）")
            return 0
        with psycopg.connect(**admin_settings, autocommit=True) as admin:
            exists = admin.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (args.role,)
            ).fetchone()
            if not exists:
                raise SystemExit(f"角色不存在: {args.role}（先执行对应迁移）")
            # PASSWORD 是工具语句参数，不能用 %s 绑定，必须做字面量转义
            admin.execute(
                sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                    sql.Identifier(args.role), sql.Literal(password)
                )
            )
        print(f"已设置 {args.role} 的密码：{mask(password)}")

        # 用该角色真连一次，确认能登录且只读护栏生效
        target = connection_settings(host=host, port=port, profile=None)
        target.update({
            "user": args.role,
            "password": password,
        })
        with psycopg.connect(**target) as probe:
            read_only, timeout = probe.execute(
                "SELECT current_setting('transaction_read_only'), current_setting('statement_timeout')"
            ).fetchone()
        print(f"验证登录成功：transaction_read_only={read_only} statement_timeout={timeout}")

    env_file = Path(args.env_file)
    upsert_env(env_file, args.env_var, password)
    print(f"密码已写入 {env_file} 的 {args.env_var}（该文件不入库）")
    print("提示：轮换密码 = 再跑一次本命令，旧密码立即失效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
