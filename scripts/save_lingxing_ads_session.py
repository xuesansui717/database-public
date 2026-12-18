#!/usr/bin/env python3
"""交互式写入领星网页登录态会话文件（Cookie / CSRF 不回显）。

Cookie 获取：浏览器登录 ads.lingxing.com → DevTools → Network → 刷新页面 →
任选一个 XHR 请求 → Request Headers 里复制整行 Cookie，以及 X-CSRF-TOKEN。

用法:
    python3 scripts/save_lingxing_ads_session.py
    python3 scripts/save_lingxing_ads_session.py --from-clipboard
    python3 scripts/save_lingxing_ads_session.py --from-stdin < headers.txt
    python3 scripts/save_lingxing_ads_session.py --path ~/.config/lingxing-ads-session.json

脚本只写本地文件（权限 600），不打印任何凭证内容。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_PATH = Path.home() / ".config" / "lingxing-ads-session.json"
DEFAULT_COMPANY_ID = "901497133595935232"
DEFAULT_PROFILE_ID = "4177691338576135"
REQUIRED_FIELDS = ("cookie", "csrf_token", "company_id", "profile_id")

COOKIE_PATTERNS = (
    r"(?im)^\s*cookie\s*:\s*(.+?)\s*$",
    r"(?i)-H\s+['\"]cookie:\s*([^'\"]+)['\"]",
    r"(?i)['\"]?cookie['\"]?\s*[:=]\s*['\"]([^'\"]+)['\"]",
)
CSRF_PATTERNS = (
    r"(?im)^\s*x-csrf-token\s*:\s*(.+?)\s*$",
    r"(?i)-H\s+['\"]x-csrf-token:\s*([^'\"]+)['\"]",
    r"(?i)['\"]?(?:x-)?csrf[-_]?token['\"]?\s*[:=]\s*['\"]([^'\"]+)['\"]",
)
COMPANY_PATTERNS = (
    r"(?im)^\s*x-ak-company-id\s*:\s*(.+?)\s*$",
    r"(?i)-H\s+['\"]x-ak-company-id:\s*([^'\"]+)['\"]",
    r"(?i)['\"]?x-ak-company-id['\"]?\s*[:=]\s*['\"]([^'\"]+)['\"]",
)



def write_session_file(path: Path | str, payload: dict[str, Any]) -> Path:
    """原子写入会话文件并强制 600 权限；异常信息只包含字段名。"""
    missing = [
        name
        for name in REQUIRED_FIELDS
        if not str(payload.get(name) or "").strip()
    ]
    if missing:
        raise ValueError("缺少字段: " + ", ".join(missing))
    session_path = Path(path).expanduser()
    session_path.parent.mkdir(parents=True, exist_ok=True)
    data = {name: str(payload[name]).strip() for name in REQUIRED_FIELDS}
    if isinstance(payload.get("user_agent"), str) and payload["user_agent"].strip():
        data["user_agent"] = payload["user_agent"].strip()
    if isinstance(payload.get("country"), str) and payload["country"].strip():
        data["country"] = payload["country"].strip()
    descriptor = os.open(
        session_path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.chmod(session_path, 0o600)
    return session_path


def _find_value(text: str, patterns: tuple[str, ...]) -> str:
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            value = match.group(1).strip()
            if value:
                return value
    return ""


def parse_headers(text: str) -> dict[str, str]:
    """从 DevTools 复制的请求头 / cURL / PowerShell 片段中解析凭证。"""
    cookie = _find_value(text, COOKIE_PATTERNS)
    csrf = _find_value(text, CSRF_PATTERNS)
    missing = [
        name
        for name, value in (("Cookie", cookie), ("X-CSRF-TOKEN", csrf))
        if not value
    ]
    if missing:
        raise ValueError(
            "没能识别 " + " / ".join(missing)
            + "；请复制完整请求头（DevTools → Network → 请求 → Copy request headers）"
        )
    return {
        "cookie": cookie,
        "csrf_token": csrf,
        "company_id": _find_value(text, COMPANY_PATTERNS) or DEFAULT_COMPANY_ID,
        "profile_id": DEFAULT_PROFILE_ID,
    }


def _prompt() -> dict[str, str]:
    print("从浏览器 DevTools 的请求头复制凭证；Cookie / CSRF 输入不会回显。")
    cookie = getpass.getpass("Cookie: ").strip()
    if "=" not in cookie:
        raise SystemExit("Cookie 格式不对：应为 name=value; name2=value2")
    csrf = getpass.getpass("X-CSRF-TOKEN: ").strip()
    company = input(
        f"X-AK-Company-Id [{DEFAULT_COMPANY_ID}]: "
    ).strip() or DEFAULT_COMPANY_ID
    profile = input(f"profile_id [{DEFAULT_PROFILE_ID}]: ").strip() or DEFAULT_PROFILE_ID
    return {
        "cookie": cookie,
        "csrf_token": csrf,
        "company_id": company,
        "profile_id": profile,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="写入领星网页登录态会话文件")
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH)
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--from-clipboard",
        action="store_true",
        help="从 macOS 剪贴板读取请求头（无需交互终端）",
    )
    source.add_argument(
        "--from-stdin",
        action="store_true",
        help="从标准输入读取请求头（如 pbpaste | ...）",
    )
    args = parser.parse_args()
    try:
        if args.from_clipboard:
            result = subprocess.run(
                ["pbpaste"], capture_output=True, text=True
            )
            if result.returncode != 0:
                raise ValueError("读取剪贴板失败（pbpaste 不可用）")
            payload = parse_headers(result.stdout)
        elif args.from_stdin:
            payload = parse_headers(sys.stdin.read())
        else:
            if not sys.stdin.isatty():
                raise SystemExit(
                    "当前环境不是交互终端。请复制请求头后改用 --from-clipboard，"
                    "或在系统“终端”App 里运行本脚本。"
                )
            payload = _prompt()
        path = write_session_file(args.path, payload)
    except (ValueError, SystemExit) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(f"已写入 {path}（权限 600）。请勿提交或外发该文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
