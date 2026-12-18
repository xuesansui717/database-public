#!/usr/bin/env python3
"""配合 lingxing_web_login.py 的领星 MFA（短信两步验证）接力页面对象。

领星开启两步验证后，账号密码提交会跳 erp.lingxing.com/bindMobile：
- 「获取验证码」按钮向绑定手机（如 153****3764）发 6 位短信验证码；
- 「信任此设备，30天内免两步验证」复选框勾选后，30 天内同浏览器不再触发 MFA。

lingxing_web_login.py 的 --sms-relay-file 模式：脚本自动点「获取验证码」并
轮询验证码文件，人工把收到的验证码写入该文件即完成登录。本模块把页面
结构封装成可单测的纯逻辑 + 假页面对象。
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Protocol

MFA_PATH_MARKERS = ("bindMobile", "mfa")
CODE_INPUT_PLACEHOLDER = "请输入6位验证码"
SEND_CODE_TEXT = "获取验证码"
VERIFY_TEXT = "验证并登录"
TRUST_TEXT = "信任此设备"
LOGIN_PAGE_PATH = "login"


class _PageLike(Protocol):
    def url(self) -> str: ...


def is_mfa_page(url: str) -> bool:
    """URL 是否落在领星两步验证页（bindMobile / mfa）。"""
    path = url.split("://", 1)[-1].split("?", 1)[0]
    return any(marker in path for marker in MFA_PATH_MARKERS)


def normalize_code(text: str) -> str | None:
    """提取独立的 6 位数字验证码；空白或位数不是 6 位返回 None。"""
    match = re.search(r"(?<!\d)(\d{6})(?!\d)", str(text or ""))
    return match.group(1) if match else None


def send_code_click(page: Any) -> None:
    """点击「获取验证码」，触发短信下发。"""
    page.get_by_role("button", name=SEND_CODE_TEXT).first.click()


def trust_device(page: Any) -> None:
    """勾选「信任此设备，30天内免两步验证」。"""
    page.get_by_text(TRUST_TEXT, exact=False).first.click()


def submit_code(page: Any, code: str) -> None:
    """填入验证码并点击「验证并登录」。"""
    page.get_by_placeholder(CODE_INPUT_PLACEHOLDER).first.fill(code)
    page.get_by_role("button", name=VERIFY_TEXT).first.click()


def relay_login(
    page: Any,
    code_file: str | Path,
    *,
    poll_seconds: float = 3.0,
    wait_seconds: float = 300.0,
    resends: int = 0,
    on_event: Any = print,
) -> str:
    """在 MFA 页接力登录：点发送 → 轮询验证码文件 → 勾信任 → 提交。

    返回提交的验证码；验证码文件里读到一次后立即删除，避免重放。
    """
    code_path = Path(code_file)
    on_event("已请求短信验证码，请把收到的 6 位验证码写入: " + str(code_path))
    send_code_click(page)
    resends_left = resends
    deadline = time.monotonic() + wait_seconds
    last_send = time.monotonic()
    while time.monotonic() < deadline:
        if code_path.is_file():
            code = normalize_code(code_path.read_text(encoding="utf-8"))
            if code:
                code_path.unlink(missing_ok=True)
                trust_device(page)
                submit_code(page, code)
                return code
        if resends_left > 0 and time.monotonic() - last_send >= 60.0:
            send_code_click(page)
            resends_left -= 1
            last_send = time.monotonic()
            on_event("验证码未到，已重新发送短信")
        time.sleep(poll_seconds)
    raise TimeoutError(f"等待短信验证码超时（{int(wait_seconds)} 秒）")


class FakeRelayPage:
    """单测用的 MFA 假页面，记录操作序列。"""

    def __init__(self, url: str = "https://erp.lingxing.com/bindMobile"):
        self.url_value = url
        self.actions: list[str] = []
        self.filled: dict[str, str] = {}

    def url(self) -> str:
        return self.url_value

    class _Locator:
        def __init__(self, page: "FakeRelayPage", key: str):
            self._page = page
            self._key = key

        @property
        def first(self) -> "_Locator":
            return self

        def click(self) -> None:
            self._page.actions.append(f"click:{self._key}")

        def fill(self, value: str) -> None:
            self._page.filled[self._key] = value
            self._page.actions.append(f"fill:{self._key}={value}")

    def get_by_role(self, role: str, *, name: str) -> "_Locator":
        return self._Locator(self, f"role:{role}:{name}")

    def get_by_placeholder(self, placeholder: str) -> "_Locator":
        return self._Locator(self, f"placeholder:{placeholder}")

    def get_by_text(self, text: str, *, exact: bool = False) -> "_Locator":
        return self._Locator(self, f"text:{text}")
