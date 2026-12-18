#!/usr/bin/env python3
"""飞书自定义机器人运维通知。

Webhook 仅从环境变量读取，绝不写入代码或日志。
"""
from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
WEBHOOK_ENV = "FEISHU_OPS_WEBHOOK"
FAILURE_WEBHOOK_ENV = "FEISHU_FAILURE_WEBHOOK"


def format_message(level: str, title: str, details: str) -> str:
    now = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S %Z")
    host = socket.gethostname()
    return (
        f"[数据平台][{level}] {title}\n"
        f"时间: {now}\n"
        f"主机: {host}\n"
        f"{details}"
    )


def _post_webhook(
    webhook: str,
    level: str,
    title: str,
    details: str,
    *,
    required: bool,
) -> bool:
    payload = json.dumps(
        {
            "msg_type": "text",
            "content": {"text": format_message(level, title, details)},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        webhook,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response_body = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
        if required:
            raise RuntimeError(f"飞书通知请求失败: {error}") from error
        print(f"⚠️  飞书通知请求失败: {error}")
        return False

    code = response_body.get("code", response_body.get("StatusCode", 0))
    if code not in (0, None):
        message = response_body.get("msg", response_body.get("StatusMessage", "未知错误"))
        if required:
            raise RuntimeError(f"飞书通知失败: code={code}, message={message}")
        print(f"⚠️  飞书通知失败: code={code}, message={message}")
        return False

    print("✅ 飞书通知发送成功")
    return True


def send_ops_notification(
    level: str,
    title: str,
    details: str,
    *,
    required: bool = False,
) -> bool:
    webhook = os.getenv(WEBHOOK_ENV, "").strip()
    if not webhook:
        message = f"未配置 {WEBHOOK_ENV}，跳过飞书通知"
        if required:
            raise RuntimeError(message)
        print(f"⚠️  {message}")
        return False
    return _post_webhook(webhook, level, title, details, required=required)


def send_failure_report(
    level: str,
    title: str,
    details: str,
    *,
    required: bool = False,
) -> bool:
    """发送流水线失败报告到独立 webhook，避免和日常运维通知混在一起。"""
    webhook = os.getenv(FAILURE_WEBHOOK_ENV, "").strip()
    if not webhook:
        message = f"未配置 {FAILURE_WEBHOOK_ENV}，跳过失败报告"
        if required:
            raise RuntimeError(message)
        print(f"⚠️  {message}")
        return False
    return _post_webhook(webhook, level, title, details, required=required)


if __name__ == "__main__":
    send_ops_notification(
        "测试",
        "运维通知连通性测试",
        "公司数据平台飞书机器人配置有效。",
        required=True,
    )
