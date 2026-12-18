#!/usr/bin/env python3
"""通用 systemd 单元失败告警（带节流）。

由 alert@.service 模板实例化调用，实例名(%N/%i)即失败单元名(不含 .service 后缀)。
读取该单元最近日志尾部，连同单元名一起发到飞书运维群。

节流（2026-12-01 加）：supplier-shipments 曾因源数据唯一键冲突连续失败
3.8 小时，每 5 分钟触发一次 OnFailure，47 条告警轰炸飞书群。现改为同一单元在
ALERT_THROTTLE_SECONDS（默认 3600s）窗口内只发第一条，窗口内重复失败只打
一条 suppressed 日志不发飞书；窗口过后再失败会重新告警。发送失败不记状态，
下次失败照常重试。状态文件 /opt/shujuku/shared/run/alert-throttle-state.json。

用法: notify_unit_failure.py <unit-name>
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from notify_ops import send_ops_notification

LOG_TAIL_LINES = 30
STATE_PATH = Path(
    os.getenv(
        "ALERT_THROTTLE_STATE",
        "/opt/shujuku/shared/run/alert-throttle-state.json",
    )
)
THROTTLE_SECONDS = float(os.getenv("ALERT_THROTTLE_SECONDS", "3600"))


def fetch_log_tail(unit: str, lines: int = LOG_TAIL_LINES) -> str:
    # 失败单元名可能不带 .service 后缀(我们按 %N 传入)，journalctl -u 对 service 可以不带后缀查询。
    try:
        result = subprocess.run(
            ["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-q"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        tail = (result.stdout or "").strip()
        if not tail:
            tail = (result.stderr or "").strip()
        return tail or "(无法读取日志)"
    except Exception as error:  # noqa: BLE001 - 告警路径本身不应再抛异常中断
        return f"(读取日志失败: {error})"


def load_state() -> dict[str, float]:
    try:
        with STATE_PATH.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return {
                str(key): float(value)
                for key, value in data.items()
                if isinstance(value, (int, float))
            }
    except (OSError, ValueError):
        pass
    return {}


def save_state(state: dict[str, float]) -> None:
    tmp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False)
        tmp.replace(STATE_PATH)
    except OSError as error:
        # 状态写不进去只影响节流精度，不影响告警本身
        print(f"⚠️  节流状态写入失败: {error}")


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: notify_unit_failure.py <unit-name>", file=sys.stderr)
        return 1

    unit = sys.argv[1]
    state = load_state()
    now = time.time()
    last_sent = state.get(unit)
    if last_sent is not None and now - last_sent < THROTTLE_SECONDS:
        remaining = int(THROTTLE_SECONDS - (now - last_sent))
        print(
            f"⏭️  节流: {unit} 距上次告警 {int(now - last_sent)}s，"
            f"未满 {int(THROTTLE_SECONDS)}s 窗口（剩 {remaining}s），本条不重复发送",
            flush=True,
        )
        return 0

    log_tail = fetch_log_tail(unit)
    details = f"单元: {unit}\n最近日志(尾部 {LOG_TAIL_LINES} 行):\n{log_tail}"

    # 告警通知本身失败不应导致 OnFailure 链再次触发自己，吞掉异常只打印；
    # 且发送失败不记节流状态，下次失败会重试发送。
    try:
        sent = send_ops_notification("失败", f"{unit} 执行失败", details)
    except Exception as error:  # noqa: BLE001
        print(f"⚠️  告警发送异常: {error}")
        return 0
    if sent:
        state[unit] = now
        save_state(state)
        print("✅ 已发送并记录节流时间", flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
