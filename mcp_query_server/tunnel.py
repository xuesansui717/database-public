"""SSH 隧道自动管理（mcp_query_server）。

数据库是阿里云 RDS 内网地址，本地访问必须经 ECS `root@203.0.113.20` 端口转发
（见 docs/runbooks/codex-数据库只读访问提示词.md）。规则：

* 启动/每次使用前先探测本地端口是否已通；已通就复用，不重复建隧道；
* 不通才按 runbook 方式新建（ssh -f -N -o ExitOnForwardFailure=yes）；
* 只清理自己起的隧道：记录新建隧道的 PID，退出时先核对进程命令行
  仍是我们启动时的转发参数，才 kill（防止 PID 复用误杀）；
* 端口已被占用（别人的隧道或其他服务）时只复用，绝不清理。
"""
from __future__ import annotations

import atexit
import socket
import subprocess
import sys
import threading
import time

from config import Settings

_TUNNEL_READY_TIMEOUT_S = 15


class TunnelError(RuntimeError):
    """隧道建立失败。message 面向 AI 会话。"""


def _port_open(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


class SshTunnel:
    """进程内单例的隧道管理器。ensure() 幂等；stop() 只处理自己启动的进程。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # 必须可重入：ensure() 持锁调用 _start()，而 _start() 的失败回滚会调 stop()，
        # 后者也要拿同一把锁。用普通 Lock 会在该路径上永久自锁（P1-2）。
        self._lock = threading.RLock()
        self._pid: int | None = None
        self._forward_arg: str | None = None
        atexit.register(self.stop)

    # -- 构建 ssh 命令 ----------------------------------------------------
    def _ssh_command(self) -> list[str]:
        s = self._settings
        forward = (
            f"127.0.0.1:{s.tunnel_port}:{s.rds_host}:{s.rds_port}"
        )
        self._forward_arg = forward
        return [
            "ssh",
            "-f",
            "-N",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-p",
            str(s.ssh_port),
            "-L",
            forward,
            f"{s.ssh_user}@{s.ssh_host}",
        ]

    def _start(self) -> None:
        command = self._ssh_command()
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_TUNNEL_READY_TIMEOUT_S,
            )
        except FileNotFoundError as error:
            raise TunnelError(
                "本机找不到 ssh 命令，无法建立隧道。请确认本机安装了 OpenSSH 客户端。"
            ) from error
        except subprocess.TimeoutExpired as error:
            raise TunnelError(
                "建立 SSH 隧道超时（15 秒内未完成认证）。"
                "请确认本机到 ECS 的免密 SSH 可用：ssh -o BatchMode=yes "
                f"{self._settings.ssh_user}@{self._settings.ssh_host} 'echo ok'"
            ) from error
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            raise TunnelError(
                "SSH 隧道建立失败（ExitOnForwardFailure，端口冲突或认证失败）。"
                f"{stderr}"
            )
        self._pid = self._find_tunnel_pid()
        # -f 让 ssh 认证后转入后台；极端情况下找不到 PID 只影响退出时清理，不影响使用
        deadline = time.monotonic() + _TUNNEL_READY_TIMEOUT_S
        while time.monotonic() < deadline:
            if _port_open(self._settings.tunnel_port, timeout=0.5):
                return
            time.sleep(0.2)
        self.stop()
        raise TunnelError(
            f"SSH 隧道已建立但本地端口 {self._settings.tunnel_port} 未就绪，已回滚。"
        )

    def _find_tunnel_pid(self) -> int | None:
        """在进程表里找刚启动的 ssh 隧道 PID（按转发参数精确匹配）。"""
        if self._forward_arg is None:
            return None
        try:
            result = subprocess.run(
                ["ps", "-axo", "pid=,command="],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line or "-N" not in line:
                continue
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            pid_text, command_line = parts
            if self._forward_arg in command_line and "ssh" in command_line.split()[0]:
                try:
                    return int(pid_text)
                except ValueError:
                    continue
        return None

    def _pid_still_ours(self, pid: int) -> bool:
        """核对 PID 对应进程命令行仍含我们的转发参数（防 PID 复用）。"""
        if self._forward_arg is None:
            return False
        try:
            result = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return self._forward_arg in result.stdout

    # -- 对外接口 ----------------------------------------------------------
    def ensure(self) -> tuple[str, int]:
        """确保隧道可用，返回 (host, port)。线程安全、幂等。"""
        with self._lock:
            if not _port_open(self._settings.tunnel_port):
                self._start()
            return "127.0.0.1", self._settings.tunnel_port

    def stop(self) -> None:
        """只终止自己启动的隧道进程；复用的既有端口一律不动。"""
        with self._lock:
            pid = self._pid
            self._pid = None
        if pid is None:
            return
        # 锁外核对命令行再杀，避免 PID 复用误杀
        if not self._pid_still_ours(pid):
            return
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(pid)], check=False, timeout=10)
            else:
                import os
                import signal

                os.kill(pid, signal.SIGTERM)
        except (OSError, subprocess.TimeoutExpired):
            pass


def format_tunnel_error(error: TunnelError, settings: Settings) -> str:
    """把隧道错误包装成面向 AI 的可操作提示（不含任何密码）。"""
    return (
        "无法连接数据库：SSH 隧道不可用。"
        f"细节：{error} "
        "可让用户检查本机到 "
        f"{settings.ssh_user}@{settings.ssh_host} 的免密 SSH，"
        f"或确认端口 {settings.tunnel_port} 未被占用（MCP_TUNNEL_PORT 可改端口）。"
    )
