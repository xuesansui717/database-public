#!/usr/bin/env python3
"""触发领星 ERP「Listing 自动配对」（网页「自动配对」按钮的接口版）。

背景
----
领星后台已按业务要求配置好「按款号前缀解析」的自动配对规则，但网页上的
「自动配对」按钮只能人工点。本脚本把它做成定时触发：每天 10:00 与 15:00
（Asia/Shanghai）由 `company-lingxing-auto-pair.timer` 调用一次领星网页
内部网关接口，让领星把尚未配对的 SKU/MSKU 自动配对。

这是**对外触发动作**（每次调用都会真的在领星执行一次配对），与只读同步
管道完全分开：不进 nightly 流水线、不抢夜间锁、不读写数据库与飞书。
单元安装、token 更换与排障步骤见
`docs/runbooks/领星Listing自动配对定时触发.md`。

鉴权
----
接口属于领星网页版内部网关（`gw.lingxingerp.com/listing-api/...`），
用浏览器登录态里的 `auth-token` 请求头鉴权。2026-12-17 起该 token 由本机
现有刷新链路 `com.company.lingxing-session-refresh`（每 6 小时）在刷新广告会话时
一并从真实 ERP 请求头捕获，并经 ssh 管道原子写入服务器 `.env`，**无需再人工粘贴**。
只有刷新链连续失败时才需按 runbook 临时人工更新。

token 只从环境变量 `LINGXING_AUTH_TOKEN` 读取（生产由 systemd
EnvironmentFile `/opt/shujuku/shared/.env` 注入，文件权限 600），
**本脚本任何输出都不打印 token 原文**。

账号相关请求头（`X-AK-Company-Id` / `X-AK-Uid` / `X-AK-Zid` /
`X-AK-Version`）默认取 2026-12-10 实测成功的那套值；如果换 token 的人用的是
另一个领星账号，需要同时更新这几个值（可写进 `.env` 的
`LINGXING_PAIR_COMPANY_ID` / `LINGXING_PAIR_UID` / `LINGXING_PAIR_ZID` /
`LINGXING_PAIR_AK_VERSION` 覆盖，见 runbook「换 token」一节）。

成功判定
--------
HTTP 200 且响应 JSON `code == 1`、`msg` 含「成功」、`data.launched == true`。
其余一律按失败处理（非零退出），由 systemd `OnFailure=alert@%N.service`
走既有飞书告警通道（不新造告警）：

* 0  成功（或 `--dry-run` 预演完成）
* 2  配置错误：缺 `LINGXING_AUTH_TOKEN`（或 token 含空白/换行、复制不完整）
* 3  鉴权失败：HTTP 401/403 或响应明确提示登录失效 —— 等待自动刷新或按 runbook 人工更新
* 1  其他失败：超时/网络、非 200、`code != 1`、响应结构不符

网络抖动（超时、连接错误、HTTP 429/5xx、领星「请求太频繁 / 请求连接异常」
这类瞬时业务错误）自动重试一次，间隔 `RETRY_DELAY_SECONDS`；仍失败按失败算。
注意：重试意味着上游可能已经执行过一次配对（首次请求超时但实际成功），
自动配对本身幂等（重复触发只是再扫一遍未配对项），因此重试是安全的。

每次 HTTP 请求打印一行审计日志：上海时间、请求 ID、HTTP 状态、code/msg、
是否 launched、耗时。
"""
from __future__ import annotations

import argparse
import collections.abc
import http.client
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

ENDPOINT = (
    "https://gw.lingxingerp.com/listing-api/api/module/platforms/pair."
    "AmazonPair/amazonLaunchPair"
)
ORIGIN = "https://erp.lingxing.com"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)

TOKEN_ENV = "LINGXING_AUTH_TOKEN"
TOKEN_REFRESH_HINT = (
    "token 通常由本机 com.company.lingxing-session-refresh（00/06/12/18:25）"
    "自动刷新并推送；若持续失败，请查看 ~/Library/Logs/lingxing-session.log，"
    "或按 runbook《领星Listing自动配对定时触发》§6 临时人工更新"
)
# 账号相关请求头默认值（Master 2026-12-10 实测成功的请求）
DEFAULT_COMPANY_ID = "901497133595935232"
DEFAULT_UID = "11230928"
DEFAULT_ZID = "10656437"
DEFAULT_AK_VERSION = "3.9.7.2.0.043"
COMPANY_ID_ENV = "LINGXING_PAIR_COMPANY_ID"
UID_ENV = "LINGXING_PAIR_UID"
ZID_ENV = "LINGXING_PAIR_ZID"
AK_VERSION_ENV = "LINGXING_PAIR_AK_VERSION"

# 固定请求体：matchType=[1]、规则类型 2、时序参数 2（与网页按钮一致）
PAYLOAD: dict[str, Any] = {"matchType": [1], "ruleType": "2", "req_time_sequence": "2"}

TIMEOUT_SECONDS = 30.0
# 网络抖动只重试一次，仍失败按失败算
MAX_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 3.0

SHANGHAI = ZoneInfo("Asia/Shanghai")

# HTTP 状态按“网络抖动”处理：429 限流与 5xx 服务端瞬时故障
RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
AUTH_HTTP_STATUS = frozenset({401, 403})
# 领星业务码里表示登录态失效的一类（与 ABA 客户端 lingxing_ads_web 的
# AUTH_CODES 保持一致），以及响应文案里的登录失效特征
AUTH_BIZ_CODES = frozenset({401, 403, 1001, 1002, 1003, 1004, 2001})
AUTH_MARKERS = ("登录", "未授权", "鉴权失败", "登录态", "token expired", "token 失效")
# 领星偶发的瞬时业务错误（2026-09-29 父ASIN流量接口就出现过 HTTP 200 但
# code=500「请求连接异常」；ABA 接口则出现过「请求太频繁:请一分钟 后重试」）。
# 命中这些特征时按网络抖动重试一次。
BUSY_MARKERS = (
    "请求太频繁",
    "频繁",
    "繁忙",
    "请求连接异常",
    "rate limit",
    "timeout",
    "timed out",
)

LOG_PREFIX = "[lingxing-auto-pair]"
MSG_DISPLAY_LIMIT = 200


class ConfigError(RuntimeError):
    """配置缺失或不合法（缺 token、token 含空白等）。"""


class NetworkError(RuntimeError):
    """超时 / 连接错误 / DNS 等网络层异常，可重试一次。"""


@dataclass(frozen=True)
class Outcome:
    """一次请求的分类结果。"""

    ok: bool
    exit_code: int
    reason: str
    status: int
    code: Any = None
    msg: str = ""
    launched: bool | None = None
    retryable: bool = False


def _log(message: str) -> None:
    stamp = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S%z")
    print(f"[{stamp}] {LOG_PREFIX} {message}", flush=True)


def _truncate(text: str, limit: int = MSG_DISPLAY_LIMIT) -> str:
    text = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def load_token(environ: Mapping[str, str] | None = None) -> str:
    """读取并校验 LINGXING_AUTH_TOKEN；绝不回显 token 内容。"""
    env = environ if environ is not None else os.environ
    raw = (env.get(TOKEN_ENV) or "").strip()
    if not raw:
        raise ConfigError(
            f"未配置 {TOKEN_ENV}：应在 /opt/shujuku/shared/.env（权限 600）里写入"
            f"领星网页登录态的 auth-token；{TOKEN_REFRESH_HINT}"
        )
    if any(character.isspace() for character in raw):
        raise ConfigError(
            f"{TOKEN_ENV} 含空白字符：多半是复制不完整或被换行截断，请重新从浏览器"
            " Request Headers 复制 auth-token（不要带引号或空格）"
        )
    return raw


def account_headers(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """账号相关请求头；默认取实测值，可用环境变量覆盖（换账号时用）。"""
    env = environ if environ is not None else os.environ
    return {
        "X-AK-Company-Id": (env.get(COMPANY_ID_ENV) or "").strip()
        or DEFAULT_COMPANY_ID,
        "X-AK-Uid": (env.get(UID_ENV) or "").strip() or DEFAULT_UID,
        "X-AK-Zid": (env.get(ZID_ENV) or "").strip() or DEFAULT_ZID,
        "X-AK-Version": (env.get(AK_VERSION_ENV) or "").strip()
        or DEFAULT_AK_VERSION,
    }


def build_headers(
    token: str,
    request_id: str,
    account: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """按领星网页实际请求组装请求头（token 每次运行从环境变量传入）。"""
    account = account or account_headers({})
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": ORIGIN,
        "Referer": ORIGIN,
        "User-Agent": USER_AGENT,
        "AK-Client-Type": "web",
        "AK-Origin": ORIGIN,
        "X-AK-Company-Id": account["X-AK-Company-Id"],
        "X-AK-ENV-KEY": "SAAS-36",
        "X-AK-Language": "zh",
        "X-AK-PLATFORM": "1",
        "X-AK-Request-Source": "erp",
        "X-AK-Uid": account["X-AK-Uid"],
        "X-AK-Version": account["X-AK-Version"],
        "X-AK-Zid": account["X-AK-Zid"],
        "X-AK-Request-Id": request_id,
        "auth-token": token,
    }


def describe_headers(headers: Mapping[str, str]) -> str:
    """脱敏后的请求头摘要：只列名字，token 永远不出现。"""
    names = [name for name in headers if name.lower() != "auth-token"]
    return ", ".join(names) + ", auth-token=<redacted>"


def _post_once(
    headers: Mapping[str, str],
    *,
    timeout: float = TIMEOUT_SECONDS,
) -> tuple[int, str]:
    """发一次 POST，返回 (HTTP 状态, 响应文本)。

    - 4xx/5xx 不抛异常，按 (状态码, 响应体) 返回，交由 `evaluate_response` 分类；
    - 超时 / 连接错误 / DNS 失败抛 `NetworkError`（可重试一次）。
    """
    data = json.dumps(PAYLOAD, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        ENDPOINT,
        data=data,
        headers=dict(headers),
        method="POST",
    )
    # 与项目其他领星客户端一致：不读环境代理（生产直连）
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        body = ""
        try:
            body = error.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 读响应体失败不影响状态码判断
            pass
        return error.code, body
    except (
        urllib.error.URLError,
        socket.timeout,
        TimeoutError,
        ConnectionError,
        OSError,
        http.client.HTTPException,
    ) as error:
        raise NetworkError(f"{type(error).__name__}: {error}") from error


def _has_marker(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.casefold()
    return any(marker.casefold() in lowered for marker in markers)


def _launched_flag(payload: Mapping[str, Any]) -> bool | None:
    data = payload.get("data")
    if not isinstance(data, collections.abc.Mapping):
        return None
    value = data.get("launched")
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().casefold() in {"true", "1"}:
        return True
    if isinstance(value, str) and value.strip().casefold() in {"false", "0"}:
        return False
    return None


def evaluate_response(status: int, body_text: str) -> Outcome:
    """按任务约定判定一次响应是成功还是失败（含失败归类与是否可重试）。"""
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, dict):
            payload = parsed
    except (json.JSONDecodeError, TypeError):
        payload = None

    if payload is None:
        if status in AUTH_HTTP_STATUS:
            return Outcome(
                ok=False,
                exit_code=3,
                reason=(
                    f"HTTP {status}：领星登录态已失效（token 过期或被踢）。"
                    + TOKEN_REFRESH_HINT
                ),
                status=status,
            )
        if status == 200:
            return Outcome(
                ok=False,
                exit_code=3,
                reason=(
                    "HTTP 200 但响应不是 JSON（多半被重定向到登录页，"
                    "通常是 auth-token 已失效）。" + TOKEN_REFRESH_HINT
                ),
                status=status,
            )
        return Outcome(
            ok=False,
            exit_code=1,
            reason=f"HTTP {status}，且响应不是 JSON：{_truncate(body_text, 120)!r}",
            status=status,
            retryable=status in RETRYABLE_HTTP_STATUS,
        )

    code = payload.get("code")
    msg = str(payload.get("msg") or payload.get("message") or "")
    launched = _launched_flag(payload)

    if status in AUTH_HTTP_STATUS:
        return Outcome(
            ok=False,
            exit_code=3,
            reason=(
                f"HTTP {status}：领星登录态已失效（code={code!r}, "
                f"msg={_truncate(msg)!r}）。" + TOKEN_REFRESH_HINT
            ),
            status=status,
            code=code,
            msg=msg,
            launched=launched,
        )

    if code is not None and code not in (1, "1"):
        try:
            auth_by_code = int(code) in AUTH_BIZ_CODES
        except (TypeError, ValueError):
            auth_by_code = False
        if auth_by_code or _has_marker(msg, AUTH_MARKERS):
            return Outcome(
                ok=False,
                exit_code=3,
                reason=(
                    f"领星返回鉴权失败（code={code}, msg={_truncate(msg)!r}）："
                    "auth-token 已失效。" + TOKEN_REFRESH_HINT
                ),
                status=status,
                code=code,
                msg=msg,
                launched=launched,
            )
        return Outcome(
            ok=False,
            exit_code=1,
            reason=f"领星返回业务失败（code={code}, msg={_truncate(msg)!r}）",
            status=status,
            code=code,
            msg=msg,
            launched=launched,
            retryable=status in RETRYABLE_HTTP_STATUS
            or _has_marker(msg, BUSY_MARKERS),
        )

    if status != 200:
        return Outcome(
            ok=False,
            exit_code=1,
            reason=(
                f"HTTP {status}（code={code}, msg={_truncate(msg)!r}）："
                "非 200 一律按失败处理"
            ),
            status=status,
            code=code,
            msg=msg,
            launched=launched,
            retryable=status in RETRYABLE_HTTP_STATUS,
        )

    if code not in (1, "1"):
        return Outcome(
            ok=False,
            exit_code=1,
            reason=f"响应缺少 code=1（code={code!r}, msg={_truncate(msg)!r}）",
            status=status,
            code=code,
            msg=msg,
            launched=launched,
        )

    if "成功" not in msg:
        return Outcome(
            ok=False,
            exit_code=1,
            reason=f"code=1 但 msg 不含「成功」（msg={_truncate(msg)!r}）",
            status=status,
            code=code,
            msg=msg,
            launched=launched,
        )

    if launched is not True:
        return Outcome(
            ok=False,
            exit_code=1,
            reason=(
                f"code=1、msg={_truncate(msg)!r}，但 data.launched 不是 true"
                f"（launched={launched!r}），配对可能未真正启动"
            ),
            status=status,
            code=code,
            msg=msg,
            launched=launched,
        )

    return Outcome(
        ok=True,
        exit_code=0,
        reason="自动配对已触发",
        status=status,
        code=code,
        msg=msg,
        launched=launched,
    )


def _log_outcome(outcome: Outcome, request_id: str, elapsed: float) -> None:
    _log(
        f"HTTP {outcome.status} code={outcome.code!r} "
        f"msg={_truncate(outcome.msg)!r} launched={outcome.launched} "
        f"耗时={elapsed:.2f}s request_id={request_id}"
    )


def run(
    *,
    token: str,
    account: Mapping[str, str] | None = None,
    dry_run: bool = False,
    post: Callable[..., tuple[int, str]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """执行一次触发；返回进程退出码（0/1/2/3）。"""
    post = post or _post_once
    run_id = uuid.uuid4().hex
    _log(f"开始 run={run_id} endpoint={ENDPOINT}")

    if dry_run:
        plan_headers = build_headers(token or "<未配置>", "<uuid>", account)
        _log("dry-run：只打印请求计划，不发起任何真实请求（真实调用会真的触发一次配对）")
        _log(f"POST {ENDPOINT}")
        _log(f"body={json.dumps(PAYLOAD, ensure_ascii=False)}")
        _log(f"headers: {describe_headers(plan_headers)}")
        _log(
            f"timeout={TIMEOUT_SECONDS:.0f}s 重试=网络抖动最多 {MAX_ATTEMPTS - 1} 次"
            f"（间隔 {RETRY_DELAY_SECONDS:.0f}s）"
        )
        if not token:
            _log(f"提示：环境变量 {TOKEN_ENV} 未配置（dry-run 不校验，真跑会以退出码 2 失败）")
        return 0

    account = account or account_headers({})
    last: Outcome | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        request_id = str(uuid.uuid4())
        headers = build_headers(token, request_id, account)
        started = time.monotonic()
        try:
            status, body = post(headers, timeout=TIMEOUT_SECONDS)
        except NetworkError as error:
            elapsed = time.monotonic() - started
            _log(
                f"第 {attempt} 次请求网络异常（{error}），"
                f"耗时={elapsed:.2f}s request_id={request_id}"
            )
            if attempt < MAX_ATTEMPTS:
                _log(f"{RETRY_DELAY_SECONDS:.0f}s 后重试一次")
                sleep(RETRY_DELAY_SECONDS)
                continue
            _log("❌ 自动配对触发失败：网络异常，重试一次后仍失败")
            return 1

        outcome = evaluate_response(status, body)
        elapsed = time.monotonic() - started
        _log_outcome(outcome, request_id, elapsed)
        if outcome.ok:
            _log(f"✅ {outcome.reason}（run={run_id}）")
            return 0
        last = outcome
        if outcome.retryable and attempt < MAX_ATTEMPTS:
            _log(
                f"可重试失败（{outcome.reason}），"
                f"{RETRY_DELAY_SECONDS:.0f}s 后重试一次"
            )
            sleep(RETRY_DELAY_SECONDS)
            continue
        break

    assert last is not None
    _log(f"❌ 自动配对触发失败：{last.reason}（run={run_id}）")
    return last.exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "触发领星 ERP「Listing 自动配对」（网页按钮的接口版）。"
            "token 从环境变量 LINGXING_AUTH_TOKEN 读取，任何输出都不打印 token。"
        ),
        epilog=(
            "退出码：0 成功；2 配置错误（缺 token）；3 鉴权失败（token 过期，"
            "通常本机刷新链路会在 6 小时内自动更新）；"
            "1 其他失败。真实调用会真的在领星执行一次配对，本地验证请用 --dry-run。"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印请求计划与日志格式，不发起真实请求（不会触发配对）",
    )
    args = parser.parse_args(argv)

    try:
        token = load_token()
    except ConfigError as error:
        if args.dry_run:
            # dry-run 只校验参数与日志格式，不强制要求 token；
            # 未配置的提示由 run() 的计划输出给出
            token = ""
        else:
            _log(f"❌ 配置错误：{error}")
            return 2

    return run(
        token=token,
        account=account_headers(),
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
