from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aiohttp import ClientSession


AUTHORIZE_URL = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
USER_INFO_URL = "https://open.feishu.cn/open-apis/authen/v1/user_info"


class FeishuOAuthError(RuntimeError):
    pass


@dataclass(frozen=True)
class FeishuUser:
    open_id: str
    union_id: str
    name: str
    email: str
    avatar_url: str

    @classmethod
    def from_response(cls, value: dict[str, Any]) -> "FeishuUser":
        data = value.get("data") or value
        return cls(
            open_id=str(data.get("open_id") or data.get("sub") or ""),
            union_id=str(data.get("union_id") or ""),
            name=str(data.get("name") or ""),
            email=str(data.get("email") or data.get("enterprise_email") or ""),
            avatar_url=str(data.get("avatar_url") or data.get("picture") or ""),
        )


async def exchange_code(
    session: ClientSession,
    *,
    app_id: str,
    app_secret: str,
    code: str,
    redirect_uri: str,
) -> str:
    async with session.post(
        TOKEN_URL,
        json={
            "grant_type": "authorization_code",
            "client_id": app_id,
            "client_secret": app_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        },
    ) as response:
        payload = await response.json()
    if response.status >= 400 or payload.get("code", 0) != 0:
        raise FeishuOAuthError(
            f"飞书OAuth换取令牌失败: code={payload.get('code')}, "
            f"msg={payload.get('msg', response.reason)}"
        )
    # authen/v2/oauth/token 将 access_token 放在响应顶层；兼容历史版本的
    # data.access_token，便于飞书灰度或私有化环境平滑升级。
    token = payload.get("access_token") or (
        payload.get("data") or {}
    ).get("access_token")
    if not token:
        raise FeishuOAuthError("飞书OAuth响应缺少 access_token")
    return str(token)


async def get_user_info(
    session: ClientSession,
    access_token: str,
) -> FeishuUser:
    async with session.get(
        USER_INFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
    ) as response:
        payload = await response.json()
    if response.status >= 400 or payload.get("code", 0) != 0:
        raise FeishuOAuthError(
            f"获取飞书用户信息失败: code={payload.get('code')}, "
            f"msg={payload.get('msg', response.reason)}"
        )
    user = FeishuUser.from_response(payload)
    if not user.open_id:
        raise FeishuOAuthError("飞书用户信息缺少 open_id")
    return user
