from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def sign_payload(
    payload: dict[str, Any],
    secret: str,
    *,
    expires_in: int,
) -> str:
    body = {**payload, "exp": int(time.time()) + expires_in}
    encoded = _b64encode(
        json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
    )
    signature = _b64encode(
        hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).digest()
    )
    return f"{encoded}.{signature}"


def verify_payload(token: str, secret: str) -> dict[str, Any]:
    try:
        encoded, signature = token.split(".", 1)
    except ValueError as error:
        raise ValueError("签名载荷格式错误") from error
    expected = _b64encode(
        hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(signature, expected):
        raise ValueError("签名载荷校验失败")
    payload = json.loads(_b64decode(encoded))
    if int(payload.get("exp", 0)) < int(time.time()):
        raise ValueError("签名载荷已过期")
    return payload


def create_jwt(payload: dict[str, Any], secret: str, expires_in: int = 600) -> str:
    header = _b64encode(b'{"alg":"HS256","typ":"JWT"}')
    body = _b64encode(
        json.dumps(
            {**payload, "exp": int(time.time()) + expires_in},
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    )
    signing_input = f"{header}.{body}"
    signature = _b64encode(
        hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    )
    return f"{signing_input}.{signature}"

