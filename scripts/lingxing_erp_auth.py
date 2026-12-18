#!/usr/bin/env python3
"""领星 ERP（erp.lingxing.com）网页登录态 auth-token 的捕获与安全落盘工具。

背景
----
「Listing 自动配对」调的是领星网页内部网关（`gw.lingxingerp.com/listing-api/...`），
鉴权用浏览器请求头里的 `auth-token`。实测（见 `docs/runbooks/ABA搜索词排名同步.md`
与相关仓库的 `qc-lingxing-web-api.md`）ERP 网页业务接口的主体鉴权是请求头
`auth-token`（不是 Cookie），因此**只从真实请求头里捕获**，不从 Cookie 猜测或
回退——避免用未经验证的值覆盖服务器上仍在生效的 token。

本模块只做纯逻辑与文件操作，供：
- `scripts/lingxing_web_login.py`：登录成功后把捕获到的 ERP auth-token 写入本机
  600 权限的侧车文件；
- `scripts/update_lingxing_auth_token.py`：在服务器上把侧车 token 原子替换进
  `/opt/shujuku/shared/.env` 的 `LINGXING_AUTH_TOKEN=` 那一行。

任何日志、异常或返回值都不包含 token 原文。
"""
from __future__ import annotations

import grp
import json
import os
import pwd
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, TextIO

AUTH_HEADER = "auth-token"
# 只有这两个域名上的请求头才是 ERP 网页登录态（别把广告系统的 cookie 混进来）
ERP_AUTH_HOSTS = frozenset({"erp.lingxing.com", "gw.lingxingerp.com"})

TOKEN_FIELD = "auth_token"
DEFAULT_TOKEN_PATH = Path.home() / ".config" / "lingxing-erp-auth-token.json"
ENV_KEY = "LINGXING_AUTH_TOKEN"
MAX_TOKEN_LENGTH = 4096
ENV_LINE_PATTERN = re.compile(r"^[ \t]*LINGXING_AUTH_TOKEN=")


class TokenFormatError(ValueError):
    """token 缺失或格式不合法（异常文本不含 token 原文）。"""


class EnvUpdateError(RuntimeError):
    """更新 .env 失败（异常文本不含 token 原文）。"""


def header_value(headers: Mapping[str, Any] | None, name: str) -> str:
    """大小写不敏感地取请求头值（Playwright 的 headers 可能为小写）。"""
    if not headers:
        return ""
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value or "").strip()
    return ""


def validate_token(token: Any) -> str:
    """校验并返回去除首尾空白的 token；绝不把原文放进异常。"""
    if not isinstance(token, str):
        raise TokenFormatError("auth-token 不是字符串")
    value = token.strip()
    if not value:
        raise TokenFormatError("auth-token 为空")
    if len(value) > MAX_TOKEN_LENGTH:
        raise TokenFormatError(f"auth-token 过长（>{MAX_TOKEN_LENGTH} 字符）")
    if any(
        character.isspace() or ord(character) < 32 or ord(character) == 127
        for character in value
    ):
        raise TokenFormatError("auth-token 含空白或控制字符（多半是复制不完整）")
    return value


def extract_token_from_headers(headers: Mapping[str, Any] | None) -> str | None:
    """从请求头里取 auth-token；缺失或格式不合法返回 None。"""
    raw = header_value(headers, AUTH_HEADER)
    if not raw:
        return None
    try:
        return validate_token(raw)
    except TokenFormatError:
        return None


def write_token_file(path: Path | str, payload: Mapping[str, Any]) -> Path:
    """原子写入 600 权限的 ERP auth-token 侧车文件，返回路径。"""
    token = validate_token(payload.get(TOKEN_FIELD))
    data: dict[str, str] = {"auth_token": token}
    for key in ("source", "captured_at", "request_host"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            data[key] = value.strip()
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", dir=str(target.parent)
    )
    temp_path = Path(temp_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise
    return target


def clear_token_file(path: Path | str) -> bool:
    """删除旧的侧车文件（防止捕获失败时把陈旧 token 继续推给服务器）。"""
    target = Path(path).expanduser()
    existed = target.exists()
    target.unlink(missing_ok=True)
    return existed


def load_token_payload(path: Path | str) -> dict[str, Any]:
    """读取侧车文件；权限宽于 600 或内容不合法时抛错（不含 token 原文）。"""
    target = Path(path).expanduser()
    if not target.is_file():
        raise EnvUpdateError(f"token 文件不存在: {target}")
    mode = stat.S_IMODE(target.stat().st_mode)
    if mode & 0o077:
        raise EnvUpdateError(
            f"token 文件权限过宽({oct(mode)})，请先执行: chmod 600 {target}"
        )
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EnvUpdateError(
            f"token 文件不是合法 JSON: {target} ({type(error).__name__})"
        ) from error
    return _payload_from_mapping(parsed, str(target))


def read_token_from_stream(stream: TextIO) -> dict[str, Any]:
    """从标准输入读取侧车 JSON（供 ssh 管道使用，不在服务器落临时文件）。"""
    try:
        parsed = json.loads(stream.read())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EnvUpdateError(
            f"标准输入不是合法 JSON ({type(error).__name__})"
        ) from error
    return _payload_from_mapping(parsed, "标准输入")


def _payload_from_mapping(parsed: Any, source: str) -> dict[str, Any]:
    if not isinstance(parsed, Mapping):
        raise EnvUpdateError(f"{source} 顶层必须是 JSON 对象")
    token = validate_token(parsed.get(TOKEN_FIELD))
    payload: dict[str, Any] = {"auth_token": token}
    for key in ("source", "captured_at", "request_host"):
        value = parsed.get(key)
        if isinstance(value, str) and value.strip():
            payload[key] = value.strip()
    return payload


def parse_owner(owner: str | None) -> tuple[int, int] | None:
    """解析 `user:group`（支持数字或名称）；None 表示保留原属主。"""
    if owner is None:
        return None
    text = owner.strip()
    if not text:
        raise EnvUpdateError("--owner 为空")
    user_part, separator, group_part = text.partition(":")
    if not separator or not user_part or not group_part:
        raise EnvUpdateError("--owner 格式应为 user:group")
    try:
        uid = int(user_part)
    except ValueError:
        try:
            uid = pwd.getpwnam(user_part).pw_uid
        except KeyError as error:
            raise EnvUpdateError(f"--owner 用户不存在: {user_part}") from error
    try:
        gid = int(group_part)
    except ValueError:
        try:
            gid = grp.getgrnam(group_part).gr_gid
        except KeyError as error:
            raise EnvUpdateError(f"--owner 用户组不存在: {group_part}") from error
    return uid, gid


@dataclass(frozen=True)
class EnvUpdateResult:
    path: str
    action: str
    token_length: int

    def summary(self, *, owner: str | None = None) -> str:
        owner_text = owner if owner else "保留原属主"
        return (
            f"已更新 {self.path} 的 {ENV_KEY}：{self.action}，行数=1，"
            f"长度={self.token_length}，属主={owner_text}，权限=600"
        )


def update_env_file(
    env_path: Path | str,
    token: str,
    *,
    owner: str | None = None,
) -> EnvUpdateResult:
    """只替换 .env 里唯一的 LINGXING_AUTH_TOKEN= 行；原子写回并保持 600。

    - 已有 1 行：原位替换，保留其余所有行、顺序与换行风格；
    - 已有 0 行：追加到末尾；
    - 已有 >1 行：直接报错，不猜测哪一行生效，也不追加第二行。
    """
    value = validate_token(token)
    target = Path(env_path).expanduser()
    if not target.exists():
        raise EnvUpdateError(f".env 文件不存在: {target}")
    if target.is_dir():
        raise EnvUpdateError(f".env 路径是目录: {target}")
    try:
        original_text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise EnvUpdateError(
            f"读取 .env 失败: {target} ({type(error).__name__})"
        ) from error
    original_stat = target.stat()

    lines = original_text.splitlines(keepends=True)
    hits = [index for index, line in enumerate(lines) if ENV_LINE_PATTERN.match(line)]
    if len(hits) > 1:
        raise EnvUpdateError(
            f"{target} 中出现 {len(hits)} 行 {ENV_KEY}=，拒绝自动更新；"
            "请先人工确认只保留一行"
        )
    if hits:
        index = hits[0]
        original_line = lines[index]
        if original_line.endswith("\r\n"):
            ending = "\r\n"
        elif original_line.endswith("\n"):
            ending = "\n"
        else:
            ending = ""
        lines[index] = f"{ENV_KEY}={value}{ending}"
        action = "replaced"
    else:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] = lines[-1] + "\n"
        lines.append(f"{ENV_KEY}={value}\n")
        action = "appended"

    resolved_owner = parse_owner(owner)
    if resolved_owner is None:
        resolved_owner = (original_stat.st_uid, original_stat.st_gid)

    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", dir=str(target.parent)
    )
    temp_path = Path(temp_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("".join(lines))
            handle.flush()
            os.fsync(handle.fileno())
        current_uid, current_gid = os.geteuid(), os.getegid()
        wanted_uid, wanted_gid = resolved_owner
        if (current_uid, current_gid) != (wanted_uid, wanted_gid):
            try:
                os.chown(temp_path, wanted_uid, wanted_gid)
            except PermissionError as error:
                raise EnvUpdateError(
                    "无法设置 .env 属主（请用 root 运行，或让 --owner 与当前用户一致）"
                ) from error
        os.replace(temp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise

    return EnvUpdateResult(path=str(target), action=action, token_length=len(value))
