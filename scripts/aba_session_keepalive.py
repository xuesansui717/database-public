#!/usr/bin/env python3
"""ABA 会话保活：用一次轻量接口调用阻止领星会话"闲置过期"。

背景（2026-11-23 定论）：领星广告会话不是"到点作废"，而是**闲置约 49 小时即 401**：
11-18 15:44 导出的会话，11-18 16:10 最后一次真实调用，到 11-20 17:05 首次校验就
401；反过来，11-20 17:07 刷新后，11-23 09:38 仍能正常查到数据（中间 Mac 睡了两天，
但 11-20 那次刷新+校验让计时重新开始）。

因此只要服务器每 6 小时拿会话查一次最小结果集，会话就不会进入闲置过期；
真正的"重新登录"只在 Cookie 绝对有效期到达时才需要（当前约 7 天，见
`ads.lingxing.com` 的 `auth_token`），由 Mac 侧的 launchd 刷新兜底。

失败时（401/403）说明会话真的死了，飞书告警，提示人工刷新；
成功后静默，不写 meta.sync_run（这是运维保活，不是数据同步）。
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lingxing_ads_web import (  # noqa: E402
    AbaAuthError,
    AbaSessionError,
    candidate_weeks,
    fetch_page,
    latest_completed_week,
    load_session,
    week_label,
)
from notify_ops import send_ops_notification  # noqa: E402

PROBE_TERM = "bathing suit"
ACCURATE = 3


def keepalive(*, notify: bool = True, quiet: bool = False) -> int:
    try:
        session = load_session()
    except AbaSessionError as error:
        detail = f"会话文件不可用: {error}"
        print(detail, file=sys.stderr, flush=True)
        if notify:
            send_ops_notification(
                "ERROR",
                "ABA 会话保活失败（会话文件缺失/不可读）",
                detail + "\n请在本机跑 `bash ~/.local/bin/lx-session-refresh.sh` 刷新会话。",
            )
        return 2

    weeks = candidate_weeks(date.today())
    if not weeks:
        weeks = [latest_completed_week(date.today())]

    last_error: Exception | None = None
    for week in weeks:
        try:
            rows, total = fetch_page(
                session, PROBE_TERM, week[0], week[1],
                accurate=ACCURATE, page=1, page_size=1,
            )
        except AbaAuthError as error:
            detail = (
                f"会话已过期（{week_label(*week)} 校验返回登录错误）: {error}\n"
                "请在本机能收验证码的环境跑 `bash ~/.local/bin/lx-session-refresh.sh`，"
                "或人工执行 lingxing_web_login.py 更新 /opt/shujuku/shared/lingxing-ads-session.json。"
            )
            print(detail, file=sys.stderr, flush=True)
            if notify:
                send_ops_notification("ERROR", "ABA 会话已失效（需人工刷新）", detail)
            return 1
        except RuntimeError as error:
            last_error = error
            continue
        if not quiet:
            print(
                f"会话可用：{week_label(*week)} {PROBE_TERM} total={total}",
                flush=True,
            )
        return 0

    detail = f"所有候选周都探测失败: {last_error}"
    print(detail, file=sys.stderr, flush=True)
    if notify:
        send_ops_notification("WARN", "ABA 会话保活未能校验", detail)
    return 3


def main() -> int:
    parser = argparse.ArgumentParser(description="ABA 会话保活（防闲置过期）")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()
    return keepalive(notify=not args.no_notify, quiet=args.quiet)


if __name__ == "__main__":
    raise SystemExit(main())
