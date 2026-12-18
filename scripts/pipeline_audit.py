#!/usr/bin/env python3
"""把夜间流水线的每一班、每一步写入 meta.pipeline_run / meta.pipeline_step_run。

设计约束（务必保持）：

* **绝不能影响流水线本身**。审计写库是"顺带的观测"，任何异常（数据库不可用、
  表未建、权限不足）都只打印一行 warning 并静默关闭审计，不得中断或改变流水线
  的退出码。历史事故（2026-10-31 发布缺文件）说明编排层比数据层更容易整体失效，
  审计代码不能再引入新的单点。
* 与任务级事实 `meta.sync_run` 互补，不重复记录行数：这里只关心编排视角——
  第几步、跑了多久、超时上限多少、为何跳过、是否被断路器中止。
"""
from __future__ import annotations

import json
import os
import socket
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
PIPELINE_CODE = "company-data-nightly"
CURRENT_LINK = Path(
    os.getenv("SHUJUKU_CURRENT_LINK", "/opt/shujuku/current")
)


def release_name(link: Path | None = None) -> str | None:
    """返回 current 软链指向的发布目录名；本地开发环境返回 None。"""
    target = link if link is not None else CURRENT_LINK
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        return None
    return resolved.name


class PipelineRecorder:
    """best-effort 的流水线审计写入器。

    用法::

        recorder = PipelineRecorder()
        recorder.start(total_steps=len(steps))
        recorder.record_step(index, step, result)
        recorder.finish(results, aborted=True)
    """

    def __init__(
        self,
        *,
        pipeline_code: str = PIPELINE_CODE,
        connection: Any = None,
    ) -> None:
        self.pipeline_code = pipeline_code
        self._connection = connection
        self._owns_connection = connection is None
        self._run_id: int | None = None
        self._disabled = False
        self._warned = False

    # ------------------------------------------------------------------ 内部
    def _warn(self, message: str) -> None:
        if not self._warned:
            print(f"[pipeline-audit] 审计写库已关闭: {message}", flush=True)
            self._warned = True

    def _acquire(self) -> Any | None:
        if self._disabled:
            return None
        if self._connection is not None:
            return self._connection
        try:
            import psycopg

            from check_connection import connection_settings

            self._connection = psycopg.connect(**connection_settings(profile="sync"))
            return self._connection
        except Exception as error:  # pragma: no cover - 依赖真实环境
            self._disabled = True
            self._warn(f"{type(error).__name__}: {error}")
            return None

    # ------------------------------------------------------------------ 对外
    def start(self, *, total_steps: int) -> int | None:
        connection = self._acquire()
        if connection is None:
            return None
        try:
            row = connection.execute(
                """
                INSERT INTO meta.pipeline_run (
                    pipeline_code, status, started_at, total_steps,
                    hostname, release_name
                ) VALUES (%s, 'running', %s, %s, %s, %s)
                RETURNING pipeline_run_id
                """,
                (
                    self.pipeline_code,
                    datetime.now(SHANGHAI),
                    total_steps,
                    socket.gethostname(),
                    release_name(),
                ),
            ).fetchone()
            connection.commit()
            self._run_id = int(row[0]) if row else None
            return self._run_id
        except Exception as error:
            self._disabled = True
            self._warn(f"{type(error).__name__}: {error}")
            return None

    def record_step(
        self,
        *,
        step_index: int,
        step_name: str,
        command: str,
        status: str,
        elapsed_seconds: float,
        exit_code: int | None = None,
        attempt: int = 1,
        timeout_seconds: int | None = None,
        message: str | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
    ) -> None:
        if self._run_id is None or self._disabled:
            return
        connection = self._acquire()
        if connection is None:
            return
        finished = finished_at or datetime.now(SHANGHAI)
        started = started_at or datetime.fromtimestamp(
            finished.timestamp() - elapsed_seconds, SHANGHAI
        )
        try:
            connection.execute(
                """
                INSERT INTO meta.pipeline_step_run (
                    pipeline_run_id, step_index, step_name, command, status,
                    exit_code, elapsed_seconds, attempt, timeout_seconds,
                    message, started_at, finished_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    self._run_id,
                    step_index,
                    step_name,
                    command,
                    status,
                    exit_code,
                    round(float(elapsed_seconds), 1),
                    attempt,
                    timeout_seconds,
                    (message or "")[:4000] or None,
                    started,
                    finished,
                ),
            )
            connection.commit()
        except Exception as error:
            self._disabled = True
            self._warn(f"{type(error).__name__}: {error}")

    def finish(
        self,
        *,
        status: str,
        success_steps: int,
        failed_steps: int,
        aborted: bool,
        details: dict[str, Any] | None = None,
    ) -> None:
        if self._run_id is None or self._disabled:
            return
        connection = self._acquire()
        if connection is None:
            return
        try:
            connection.execute(
                """
                UPDATE meta.pipeline_run
                SET status = %s,
                    finished_at = %s,
                    success_steps = %s,
                    failed_steps = %s,
                    aborted = %s,
                    details = details || %s::jsonb
                WHERE pipeline_run_id = %s
                """,
                (
                    status,
                    datetime.now(SHANGHAI),
                    success_steps,
                    failed_steps,
                    aborted,
                    json.dumps(details or {}, ensure_ascii=False),
                    self._run_id,
                ),
            )
            connection.commit()
        except Exception as error:
            self._disabled = True
            self._warn(f"{type(error).__name__}: {error}")

    def close(self) -> None:
        if self._owns_connection and self._connection is not None:
            try:
                self._connection.close()
            except Exception:  # pragma: no cover - 关闭失败无影响
                pass
        self._connection = None

    def __enter__(self) -> "PipelineRecorder":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
