#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""领星凭证轮换工具:把 .env / YAML 里的 app_id / app_secret 批量替换为当前值。

背景:一次 app 轮换会留下大量历史副本(`.env.bak-*`、`releases/*/.env`、
`backups/*/env`、`hermes-home/config.yaml*`),旧 secret 明文留在磁盘上。
本工具只改“看起来是真实凭证”的行,占位符一律不动。

用法(新值从环境变量读取,不写进代码):

    export LX_APP_ID=ak_xxxxxxxxxxxxx
    export LX_APP_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

    python scripts/rotate_lingxing_creds.py --dry-run /opt/company-bots   # 预演(默认)
    python scripts/rotate_lingxing_creds.py --apply   /opt/company-bots   # 执行

判定规则:
    LX_APP_ID     只有 16 位,按 ^ak_[A-Za-z0-9]{13}$ 判定
    LX_APP_SECRET 长度 >= 20 且为纯字母数字(带下划线/花括号的属于占位符)
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import sys

SKIP_DIRS = {
    ".git", "venv", ".venv", "node_modules", "__pycache__",
    ".mypy_cache", "site-packages",
}
LINE_RE = re.compile(
    r'^(?P<lead>\s*(?:-\s*)?)(?P<key>LX_APP_ID|LX_APP_SECRET)(?P<sep>\s*[:=]\s*)'
    r'(?P<q1>["\']?)(?P<val>.*?)(?P<q2>["\']?)(?P<tail>\s*)$'
)
APP_ID_RE = re.compile(r"^ak_[A-Za-z0-9]{13}$")


def looks_literal(key: str, value: str) -> bool:
    if key == "LX_APP_ID":
        return bool(APP_ID_RE.match(value))
    return len(value) >= 20 and bool(re.fullmatch(r"[A-Za-z0-9]+", value))


def walk(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                if not stat.S_ISREG(os.lstat(path).st_mode):
                    continue
                if os.path.getsize(path) > 2_000_000:
                    continue
            except OSError:
                continue
            yield path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正写入(默认只预演)")
    parser.add_argument("roots", nargs="+", help="要扫描的目录")
    args = parser.parse_args()

    new_id = os.getenv("LX_APP_ID", "").strip()
    new_secret = os.getenv("LX_APP_SECRET", "").strip()
    if not APP_ID_RE.match(new_id) or not looks_literal("LX_APP_SECRET", new_secret):
        print("错误: 请先导出 LX_APP_ID / LX_APP_SECRET(新的真实值)", file=sys.stderr)
        return 2

    targets = {"LX_APP_ID": new_id, "LX_APP_SECRET": new_secret}
    new_hash = hashlib.sha256(new_secret.encode()).hexdigest()[:12]
    changed_files = kept_placeholders = already_ok = 0

    for root in args.roots:
        for path in walk(root):
            try:
                with open(path, "rb") as fh:
                    raw = fh.read()
                if b"LX_APP_ID" not in raw and b"LX_APP_SECRET" not in raw:
                    continue
                text = raw.decode("utf-8")
            except (UnicodeDecodeError, OSError):
                continue

            eol = "\r\n" if "\r\n" in text else "\n"
            out, changed = [], 0
            for line in text.split(eol):
                match = LINE_RE.match(line)
                if not match:
                    out.append(line)
                    continue
                key, value = match.group("key"), match.group("val")
                if not looks_literal(key, value):
                    kept_placeholders += 1
                    out.append(line)
                    continue
                if value == targets[key]:
                    already_ok += 1
                    out.append(line)
                    continue
                quote = match.group("q1") or ""
                out.append(
                    f"{match.group('lead')}{key}{match.group('sep')}{quote}"
                    f"{targets[key]}{quote}{match.group('tail')}"
                )
                changed += 1

            if changed:
                changed_files += 1
                print(f"{'APPLY' if args.apply else 'DRY  '} {path} | replaced={changed}")
                if args.apply:
                    info = os.stat(path)
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(eol.join(out))
                    os.chown(path, info.st_uid, info.st_gid)
                    os.chmod(path, stat.S_IMODE(info.st_mode))

    print(
        f"\nfiles_changed={changed_files} already_new={already_ok} "
        f"placeholders_left={kept_placeholders} new_secret_sha12={new_hash}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
