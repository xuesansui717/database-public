#!/usr/bin/env python3
"""发送 UPS Windows 查询端熔断告警。"""
from __future__ import annotations

from notify_ops import send_ops_notification


if __name__ == "__main__":
    send_ops_notification(
        "失败",
        "UPS Windows 查询端已熔断",
        "夜间 UPS 尾程预取本轮已熔断，systemd 将在 30 分钟后自动断点续跑"
        "（8 小时内最多 6 次）；若反复失败，请检查 Windows 主机、"
        "UPS 查询页面会话和网络出口。",
    )
