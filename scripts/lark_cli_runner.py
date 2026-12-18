"""Shared ``lark-cli`` subprocess runner and retry helpers.

Before this module six Feishu sync scripts each carried their own copy of the
runner and retryable-marker list.  The copies had drifted into two conventions,
both preserved here so callers keep their exact CLI arguments, retry/backoff
behaviour, error messages and parsing semantics:

``protocol="cli"`` (identity first, raw JSON stdout)
    ``["lark-cli", *args, "--as", identity, "--format", "json"]``
    with optional JSON payload on stdin.  Stdout is parsed as a raw JSON
    document; a ``JSONDecodeError`` becomes a retryable message.  Used by the
    parent-ASIN daily/advertising reports, the business inventory export and
    the ABA search-term sync.

``protocol="envelope"`` (format first, validated JSON object)
    ``["lark-cli", *args, "--format", "json", "--as", identity]``
    Stdout is parsed from the first ``{`` and must be a JSON object that does
    not carry ``ok: false``.  Parse failures propagate immediately (no retry).
    Used by the design-shipping backfill and the style price comparison sync.

The retry loop is identical for both: up to ``len(retry_delays) + 1`` attempts
(``1`` when ``retry=False``), sleeping ``retry_delays[attempt]`` between
attempts when the error message matches a retryable marker.
"""
from __future__ import annotations

import json
import subprocess
import time
from typing import Any, Iterable, Literal, Sequence

LARK_RETRY_DELAYS = (1.0, 3.0, 8.0)
RETRYABLE_MARKERS = (
    "timeout", "timed out", "tempor", "connection", "rate limit",
    "too many requests", "server_error", " 429", " 500", " 502", " 503", " 504",
    "no such host", "dns", "network",
)

Protocol = Literal["cli", "envelope"]
OptionOrder = Literal["identity_first", "format_first"]


def is_retryable_lark_error(
    message: str,
    extra_markers: Iterable[str] = (),
) -> bool:
    """Return True when *message* looks like a transient lark-cli failure."""
    lowered = message.lower()
    markers = RETRYABLE_MARKERS if not extra_markers else (*RETRYABLE_MARKERS, *extra_markers)
    return any(marker in lowered for marker in markers)


def parse_lark_envelope(stdout: str) -> dict[str, Any]:
    """Parse the validated JSON-object convention used by the envelope callers."""
    start = stdout.find("{")
    if start < 0:
        raise RuntimeError(f"lark-cli 输出缺少 JSON: {stdout.strip()[-500:]}")
    payload = json.loads(stdout[start:])
    if not isinstance(payload, dict):
        raise RuntimeError("lark-cli 返回 JSON 不是对象")
    if payload.get("ok") is False:
        raise RuntimeError(f"lark-cli 返回失败: {json.dumps(payload, ensure_ascii=False)[:800]}")
    return payload


def build_lark_command(
    args: Sequence[str],
    *,
    identity: str,
    option_order: OptionOrder = "identity_first",
) -> list[str]:
    if option_order == "format_first":
        return ["lark-cli", *args, "--format", "json", "--as", identity]
    return ["lark-cli", *args, "--as", identity, "--format", "json"]


def run_lark_cli(
    args: Sequence[str],
    payload: dict[str, Any] | None = None,
    *,
    identity: str = "bot",
    retry: bool = True,
    retry_delays: Sequence[float] = LARK_RETRY_DELAYS,
    retryable_markers: Iterable[str] = (),
    protocol: Protocol = "cli",
    option_order: OptionOrder = "identity_first",
) -> dict[str, Any]:
    """Run lark-cli with the established retry/parse convention.

    ``payload`` is only supported by ``protocol="cli"``; envelope callers
    historically do not pass stdin payloads.
    """
    command = build_lark_command(args, identity=identity, option_order=option_order)
    if protocol == "envelope":
        return _run_envelope(
            command,
            args=args,
            retry_delays=retry_delays,
            retryable_markers=retryable_markers,
        )
    if protocol != "cli":
        raise ValueError(f"unknown lark protocol: {protocol!r}")
    return _run_cli(
        command,
        payload=payload,
        retry=retry,
        retry_delays=retry_delays,
        retryable_markers=retryable_markers,
    )


def _run_envelope(
    command: Sequence[str],
    *,
    args: Sequence[str],
    retry_delays: Sequence[float],
    retryable_markers: Iterable[str],
) -> dict[str, Any]:
    last_error = ""
    result = None
    for attempt in range(len(retry_delays) + 1):
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode == 0:
            return parse_lark_envelope(result.stdout)
        last_error = (result.stderr.strip() or result.stdout.strip())[-3000:]
        if attempt < len(retry_delays) and is_retryable_lark_error(last_error, retryable_markers):
            time.sleep(retry_delays[attempt])
            continue
        break
    if result is None:  # pragma: no cover - retry_delays always yields at least one attempt
        raise RuntimeError(f"lark-cli 失败({args[1] if len(args) > 1 else ''}): exit=n/a: ")
    raise RuntimeError(
        f"lark-cli 失败({args[1] if len(args) > 1 else ''}): exit={result.returncode}: {last_error}"
    )


def _run_cli(
    command: Sequence[str],
    *,
    payload: dict[str, Any] | None,
    retry: bool,
    retry_delays: Sequence[float],
    retryable_markers: Iterable[str],
) -> dict[str, Any]:
    input_data = json.dumps(payload, ensure_ascii=False) if payload is not None else None
    last_message = ""
    max_attempts = len(retry_delays) + 1 if retry else 1
    for attempt in range(max_attempts):
        result = subprocess.run(
            command,
            input=input_data,
            text=True,
            capture_output=True,
        )
        last_message = result.stderr[-3000:] or result.stdout[-3000:]
        if result.returncode == 0:
            try:
                return json.loads(result.stdout)
            except json.JSONDecodeError as error:
                last_message = f"飞书 CLI 返回非 JSON: {error}; {last_message}"
        if attempt + 1 < max_attempts and is_retryable_lark_error(
            last_message, retryable_markers
        ):
            time.sleep(retry_delays[attempt])
            continue
        raise RuntimeError(last_message or f"飞书 CLI 失败: exit_code={result.returncode}")
    raise RuntimeError(last_message or "飞书 CLI 重试失败")
