from __future__ import annotations

import hashlib
import json
import os
import secrets
import urllib.error
import urllib.request
from typing import Any

from .database import get_user, save_metabase_mapping


class MetabaseProvisionError(RuntimeError):
    pass


def _api(
    method: str,
    path: str,
    data: dict[str, Any] | None = None,
) -> Any:
    key = os.getenv("METABASE_AUTOMATION_API_KEY", "").strip()
    if not key:
        raise MetabaseProvisionError("服务器尚未配置Metabase自动化API Key")
    base = os.getenv("METABASE_INTERNAL_URL", "http://127.0.0.1:3000").rstrip("/")
    request = urllib.request.Request(
        base + path,
        data=(
            None
            if data is None
            else json.dumps(data, ensure_ascii=False).encode("utf-8")
        ),
        headers={
            "X-API-Key": key,
            "Content-Type": "application/json; charset=utf-8",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read()
    except urllib.error.HTTPError as error:
        # 不回显响应体，避免上游意外把令牌或用户资料带入错误页面。
        raise MetabaseProvisionError(
            f"Metabase API请求失败: HTTP {error.code}"
        ) from error
    return json.loads(body) if body else None


def _items(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        data = value.get("data")
        if isinstance(data, list):
            return data
    return []


def _portal_email(open_id: str) -> str:
    digest = hashlib.sha256(open_id.encode()).hexdigest()[:20]
    return f"feishu-{digest}@bi.example.com"


def _analyst_group_id() -> int:
    groups = _items(_api("GET", "/api/permissions/group"))
    group = next((item for item in groups if item.get("name") == "BI分析员"), None)
    if not group:
        created = _api("POST", "/api/permissions/group", {"name": "BI分析员"})
        return int(created["id"])
    return int(group["id"])


def _find_user(email: str) -> dict[str, Any] | None:
    value = _api("GET", "/api/user?status=all")
    return next(
        (
            item
            for item in _items(value)
            if str(item.get("email", "")).lower() == email.lower()
        ),
        None,
    )


def _get_metabase_user(user_id: int) -> dict[str, Any]:
    value = _api("GET", f"/api/user/{user_id}")
    if not isinstance(value, dict):
        raise MetabaseProvisionError("Metabase用户响应格式异常")
    return value


def _ensure_membership(user_id: int, group_id: int) -> None:
    value = _api("GET", "/api/permissions/membership")
    memberships: list[dict[str, Any]] = []
    if isinstance(value, dict):
        candidate = value.get(str(user_id), value.get(user_id, []))
        if isinstance(candidate, list):
            memberships = candidate
    if any(int(item.get("group_id", 0)) == group_id for item in memberships):
        return
    _api(
        "POST",
        "/api/permissions/membership",
        {"group_id": group_id, "user_id": user_id},
    )


def provision_analyst(
    open_id: str,
) -> None:
    portal_user = get_user(open_id)
    if not portal_user:
        raise MetabaseProvisionError("门户用户不存在")
    mapped_id = portal_user.get("metabase_user_id")

    email = str(portal_user.get("email") or "").strip() or _portal_email(open_id)
    existing = (
        _get_metabase_user(int(mapped_id))
        if mapped_id
        else _find_user(email)
    )
    if existing is None:
        existing = _api(
            "POST",
            "/api/user",
            {
                "email": email,
                "first_name": str(portal_user.get("name") or "飞书用户"),
                "last_name": "BI",
                "source": "admin",
            },
        )
    if not isinstance(existing, dict):
        raise MetabaseProvisionError("Metabase创建用户响应格式异常")
    user_id = int(existing["id"])
    if not bool(existing.get("is_active", True)):
        _api("PUT", f"/api/user/{user_id}/reactivate")
    if bool(existing.get("is_superuser", False)):
        _api("PUT", f"/api/user/{user_id}", {"is_superuser": False})
    group_id = _analyst_group_id()
    _ensure_membership(user_id, group_id)
    save_metabase_mapping(
        open_id,
        metabase_user_id=user_id,
        metabase_email=email,
    )


def _password_session(email: str, password: str) -> str:
    base = os.getenv(
        "METABASE_INTERNAL_URL", "http://127.0.0.1:3000"
    ).rstrip("/")
    request = urllib.request.Request(
        base + "/api/session",
        data=json.dumps(
            {"username": email, "password": password}
        ).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read()
    except urllib.error.HTTPError as error:
        raise MetabaseProvisionError(
            f"Metabase无感登录失败: HTTP {error.code}"
        ) from error
    value = json.loads(body) if body else None
    if not isinstance(value, dict) or not value.get("id"):
        raise MetabaseProvisionError("Metabase无感登录响应格式异常")
    return str(value["id"])


def metabase_session_user_id(session_id: str) -> int | None:
    if (
        not session_id
        or len(session_id) > 256
        or not all(
            character.isalnum() or character in "-_"
            for character in session_id
        )
    ):
        return None
    base = os.getenv(
        "METABASE_INTERNAL_URL", "http://127.0.0.1:3000"
    ).rstrip("/")
    request = urllib.request.Request(
        base + "/api/user/current",
        headers={"Cookie": f"metabase.SESSION={session_id}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
    except (urllib.error.HTTPError, urllib.error.URLError):
        return None
    value = json.loads(body) if body else None
    if not isinstance(value, dict) or not value.get("id"):
        return None
    return int(value["id"])


def create_backend_session(open_id: str) -> str:
    provision_analyst(open_id)
    portal_user = get_user(open_id)
    if not portal_user or not portal_user.get("metabase_user_id"):
        raise MetabaseProvisionError("门户用户尚未关联Metabase账号")
    metabase_user = _get_metabase_user(
        int(portal_user["metabase_user_id"])
    )
    email = str(metabase_user.get("email") or "").strip()
    if not email:
        raise MetabaseProvisionError("Metabase账号缺少登录邮箱")

    # 密码只在本次请求的内存中短暂存在，不展示、不落库。后续进入时会再次
    # 随机化，因此员工只能通过已验证的飞书门户换取个人 Metabase 会话。
    password = secrets.token_urlsafe(32)
    _api(
        "PUT",
        f"/api/user/{int(portal_user['metabase_user_id'])}/password",
        {"password": password},
    )
    return _password_session(email, password)


def deactivate_analyst(open_id: str) -> None:
    portal_user = get_user(open_id)
    if not portal_user or not portal_user.get("metabase_user_id"):
        return
    _api("DELETE", f"/api/user/{int(portal_user['metabase_user_id'])}")
