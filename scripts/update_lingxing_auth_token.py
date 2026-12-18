#!/usr/bin/env python3
"""把 ERP auth-token 侧车 JSON 原子写入服务器 .env 的 LINGXING_AUTH_TOKEN 行。

由本机刷新脚本 `~/.local/bin/lx-session-refresh.sh` 在 Mac 登录刷新成功后经 ssh
管道调用（不落服务器临时文件、token 不进命令行参数）：

    ssh root@203.0.113.20 \\
      '/opt/shujuku/venv/bin/python /opt/shujuku/current/scripts/update_lingxing_auth_token.py \\
         --token-file - --env-file /opt/shujuku/shared/.env --owner datasync:datasync' \\
      < ~/.config/lingxing-erp-auth-token.json

行为：
- 只替换（或首次追加）唯一一行 `LINGXING_AUTH_TOKEN=`，不追加第二行；
- 出现多行时直接失败，不猜测；
- 同目录临时文件 + os.replace 原子替换，权限固定 600，属主按 --owner 设置；
- 任何输出与异常都不包含 token 原文，只打印长度与动作摘要。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lingxing_erp_auth as erp_auth  # noqa: E402

DEFAULT_ENV_FILE = "/opt/shujuku/shared/.env"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "把 ERP auth-token 侧车 JSON（--token-file - 表示 stdin）写入 .env 的 "
            "LINGXING_AUTH_TOKEN 行；不打印 token。"
        )
    )
    parser.add_argument(
        "--token-file",
        default="-",
        help="侧车 JSON 路径；'-' 表示从标准输入读取（刷新脚本走 ssh 管道时用）",
    )
    parser.add_argument(
        "--env-file",
        default=DEFAULT_ENV_FILE,
        help=f"目标 .env（默认 {DEFAULT_ENV_FILE}）",
    )
    parser.add_argument(
        "--owner",
        default=None,
        help="更新后的属主 user:group（例如 datasync:datasync；默认保留原属主）",
    )
    args = parser.parse_args(argv)

    try:
        if args.token_file == "-":
            payload = erp_auth.read_token_from_stream(sys.stdin)
        else:
            payload = erp_auth.load_token_payload(Path(args.token_file))
        result = erp_auth.update_env_file(
            args.env_file, payload["auth_token"], owner=args.owner
        )
    except (erp_auth.TokenFormatError, erp_auth.EnvUpdateError, OSError) as error:
        print(f"❌ 更新 LINGXING_AUTH_TOKEN 失败：{error}", file=sys.stderr)
        return 2
    print(f"✅ {result.summary(owner=args.owner)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
