"""数仓只读连接（BI 门户自建看板专用）。

边界（见 docs/runbooks/采购履约看板.md）：

* 只连 ``ads`` / ``ads_cn``，账号默认 ``ro_metabase``（``RDS_METABASE_USER`` /
  ``PWD_RO_METABASE``）。角色本身只有这两个 schema 的 USAGE，这里是第二道保险。
* 连接超时 10s、语句超时 15s、会话只读；任何失败都转成 ``WarehouseUnavailable``，
  由页面显示「数据暂不可用」，不向上抛裸异常。
* 查询结果按「数据集 + 筛选参数」在内存缓存 10 分钟，避免每次刷新都打库。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Mapping, Sequence

import psycopg
from psycopg.rows import dict_row


LOG = logging.getLogger("bi_bridge.warehouse")

CONNECT_TIMEOUT_SECONDS = 10
STATEMENT_TIMEOUT_MS = 15_000
CACHE_TTL_SECONDS = 600
# 缓存条目上限：key 只有「日期 + 天数」等少数维度，正常十几个就够；
# 设上限是防「构造大量不同参数把进程内存顶到 MemoryMax」的兜底。
CACHE_MAX_ENTRIES = 64
_MAX_REASON = 220


class WarehouseUnavailable(RuntimeError):
    """数仓不可用（连接失败、超时、视图缺失等）。消息可直接展示给业务用户。"""


def _setting(primary: str, fallback: str, default: str = "") -> str:
    return os.getenv(primary) or os.getenv(fallback) or default


def _safe_reason(error: BaseException) -> str:
    text = " ".join(str(error).split())
    if not text:
        text = error.__class__.__name__
    return text[:_MAX_REASON]


@contextmanager
def connection() -> Iterator[psycopg.Connection]:
    """只读连接。凭证只从环境变量取，日志与非预期异常里都不带密码。"""
    user = _setting("RDS_METABASE_USER", "RO_METABASE_USER", "ro_metabase")
    password = _setting("PWD_RO_METABASE", "RO_METABASE_PASSWORD")
    if not password:
        raise WarehouseUnavailable("数仓只读账号未配置（缺少 PWD_RO_METABASE）")
    try:
        database = psycopg.connect(
            host=_setting("RDS_HOST", "PGHOST"),
            port=int(_setting("RDS_PORT", "PGPORT", "5432")),
            dbname=_setting("RDS_DATABASE", "PGDATABASE"),
            user=user,
            password=password,
            sslmode=_setting("RDS_SSLMODE", "PGSSLMODE", "prefer"),
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            options=(
                f"-c statement_timeout={STATEMENT_TIMEOUT_MS}"
                " -c default_transaction_read_only=on"
                " -c idle_in_transaction_session_timeout=60000"
            ),
            row_factory=dict_row,
            autocommit=True,
        )
    except psycopg.OperationalError as error:
        LOG.warning("数仓连接失败: %s", _safe_reason(error))
        raise WarehouseUnavailable(
            f"无法连接数仓（{_safe_reason(error)}）"
        ) from error
    try:
        yield database
    finally:
        database.close()


def query(
    sql: str,
    params: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """执行只读查询。视图缺失与超时都转成可读中文原因。"""
    try:
        with connection() as database:
            with database.cursor() as cursor:
                cursor.execute(sql, params or {})
                return [dict(row) for row in cursor.fetchall()]
    except WarehouseUnavailable:
        raise
    except psycopg.errors.QueryCanceled as error:
        raise WarehouseUnavailable(
            f"数仓查询超过 {STATEMENT_TIMEOUT_MS // 1000} 秒被取消，请稍后重试"
        ) from error
    except psycopg.errors.UndefinedTable as error:
        raise WarehouseUnavailable(
            "数仓视图尚未发布（缺少迁移或尚未建视图），请联系数据管理员"
        ) from error
    except psycopg.Error as error:
        LOG.warning("数仓查询失败: %s", _safe_reason(error))
        raise WarehouseUnavailable(f"数仓查询失败（{_safe_reason(error)}）") from error


# ---------------------------------------------------------------------------
# 进程内缓存
# ---------------------------------------------------------------------------

_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_LOCK = threading.Lock()


def cache_key(namespace: str, params: Sequence[Any]) -> str:
    return namespace + "|" + "|".join(str(item) for item in params)


def cached(
    key: str,
    loader: Callable[[], Any],
    *,
    ttl: int = CACHE_TTL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    max_entries: int = CACHE_MAX_ENTRIES,
) -> Any:
    """读缓存；未命中则调用 loader 并写回。loader 抛错时不写缓存。

    未命中时顺带清理已过期条目，并在写入后把条目数压到 ``max_entries`` 以内，
    避免进程长期运行（或参数被构造）时缓存无限增长。
    """
    now = clock()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
        for stale in [k for k, (stamp, _) in _CACHE.items() if now - stamp >= ttl]:
            _CACHE.pop(stale, None)
    value = loader()
    with _CACHE_LOCK:
        _CACHE[key] = (clock(), value)
        while len(_CACHE) > max_entries:
            oldest = min(_CACHE.items(), key=lambda item: item[1][0])[0]
            _CACHE.pop(oldest, None)
    return value


def discard(key: str) -> None:
    """丢掉单个缓存条目（loader 结果不完整时用）。"""
    with _CACHE_LOCK:
        _CACHE.pop(key, None)


def clear_cache() -> None:
    """测试与「立即刷新」用。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def cache_size() -> int:
    with _CACHE_LOCK:
        return len(_CACHE)
