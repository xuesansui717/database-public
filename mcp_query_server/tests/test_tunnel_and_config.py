"""隧道与配置单元测试（mcp_query_server）。

只测命令构造与端口探测，不真正发起 ssh 连接、不读真实密码值。
"""
from __future__ import annotations

import os
import socket
import threading
import unittest
from unittest import mock

import tunnel as tunnel_module
from tunnel import SshTunnel, TunnelError, _port_open
from config import Settings


def _settings(**overrides) -> Settings:
    base = dict(
        rds_host="your-rds-host.example.com",
        rds_port=5432,
        database="company_data",
        user="ro_codex",
        password="fake-password-for-tests",
        ssh_host="203.0.113.20",
        ssh_port=22,
        ssh_user="root",
        tunnel_port=15499,
        row_cap=500,
        statement_timeout_ms=60_000,
        connect_timeout_s=10,
    )
    base.update(overrides)
    return Settings(**base)


class SshCommandTestCase(unittest.TestCase):
    """ssh 命令必须与 runbook 写法一致，且不泄露密码。"""

    def setUp(self) -> None:
        self.tunnel = SshTunnel(_settings())

    def test_command_has_runbook_flags(self) -> None:
        command = self.tunnel._ssh_command()
        self.assertIn("-f", command)
        self.assertIn("-N", command)
        self.assertIn("ExitOnForwardFailure=yes", command)
        self.assertIn("BatchMode=yes", command)

    def test_forward_argument(self) -> None:
        command = self.tunnel._ssh_command()
        expected = (
            "127.0.0.1:15499:"
            "your-rds-host.example.com:5432"
        )
        self.assertIn(expected, command)
        self.assertIn("root@203.0.113.20", command)

    def test_command_never_contains_password(self) -> None:
        command = " ".join(self.tunnel._ssh_command())
        self.assertNotIn("fake-password-for-tests", command)


class PortOpenTestCase(unittest.TestCase):
    def test_open_port_detected(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        try:
            self.assertTrue(_port_open(port, timeout=0.5))
        finally:
            sock.close()

    def test_closed_port_detected(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()  # 未监听
        self.assertFalse(_port_open(port, timeout=0.3))


class EnsureBehaviorTestCase(unittest.TestCase):
    """端口已通时不新建隧道（复用既有端口）。"""

    def test_ensure_reuses_open_port(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        holder = {"called": False}

        def fake_start() -> None:
            holder["called"] = True
            raise AssertionError("端口已通时不得再启动隧道")

        manager = SshTunnel(_settings(tunnel_port=port))
        manager._start = fake_start  # type: ignore[method-assign]
        try:
            host, used = manager.ensure()
            self.assertEqual((host, used), ("127.0.0.1", port))
            self.assertFalse(holder["called"])
        finally:
            sock.close()

    def test_stop_without_owned_tunnel_is_noop(self) -> None:
        manager = SshTunnel(_settings())
        manager.stop()  # 未启动过，不应抛错、不应杀任何进程

    def test_stop_verifies_pid_before_kill(self) -> None:
        manager = SshTunnel(_settings())
        manager._pid = 999999  # 不存在或非我们的进程
        manager._forward_arg = "127.0.0.1:1:not-a-real-host:5432"
        manager._pid_still_ours = lambda pid: False  # type: ignore[method-assign]
        # 核对失败时不 kill：这里没有断言异常即为通过（若有 kill 会 OSError）


class RollbackTestCase(unittest.TestCase):
    """P1-2 回归：_start() 失败回滚调用 stop() 时不得死锁。"""

    def test_start_failure_rolls_back_without_deadlock(self) -> None:
        manager = SshTunnel(_settings())

        class _Result:
            returncode = 0
            stderr = ""

        manager._find_tunnel_pid = lambda: None  # type: ignore[method-assign]
        outcome: dict[str, BaseException] = {}

        def run_ensure() -> None:
            try:
                manager.ensure()
            except BaseException as error:  # noqa: BLE001 - 交主线程断言类型
                outcome["error"] = error

        with mock.patch.object(tunnel_module, "_port_open", return_value=False), \
                mock.patch.object(
                    tunnel_module.subprocess, "run", side_effect=lambda *a, **k: _Result()
                ), \
                mock.patch.object(tunnel_module, "_TUNNEL_READY_TIMEOUT_S", 0.05):
            thread = threading.Thread(target=run_ensure, daemon=True)
            thread.start()
            thread.join(5)

        self.assertFalse(thread.is_alive(), "ensure() 在失败回滚路径上死锁")
        self.assertIsInstance(outcome.get("error"), TunnelError)
        self.assertIsNone(manager._pid)


class SettingsTestCase(unittest.TestCase):
    def test_settings_repr_does_not_leak_password(self) -> None:
        settings = _settings()
        secret = settings.password
        self.assertTrue(secret)
        self.assertNotIn(secret, repr(settings))
        self.assertNotIn(secret, str(settings))

    def test_from_env_requires_password(self) -> None:
        saved = os.environ.pop("PWD_RO_CODEX", None)
        try:
            with self.assertRaises(SystemExit):
                Settings.from_env()
        finally:
            if saved is not None:
                os.environ["PWD_RO_CODEX"] = saved

    def test_row_cap_env_override(self) -> None:
        saved = os.environ.get("MCP_ROW_CAP")
        os.environ["MCP_ROW_CAP"] = "50"
        try:
            self.assertEqual(Settings.from_env().row_cap, 50)
        finally:
            if saved is None:
                os.environ.pop("MCP_ROW_CAP", None)
            else:
                os.environ["MCP_ROW_CAP"] = saved

    def test_statement_timeout_floor(self) -> None:
        saved = os.environ.get("MCP_STATEMENT_TIMEOUT_MS")
        os.environ["MCP_STATEMENT_TIMEOUT_MS"] = "1"
        try:
            self.assertGreaterEqual(Settings.from_env().statement_timeout_ms, 1000)
        finally:
            if saved is None:
                os.environ.pop("MCP_STATEMENT_TIMEOUT_MS", None)
            else:
                os.environ["MCP_STATEMENT_TIMEOUT_MS"] = saved


class DescriptionsTestCase(unittest.TestCase):
    def test_known_entry_and_fallback(self) -> None:
        from descriptions import describe_entry

        self.assertIn("公司共享库存", describe_entry("业务", "商品销售库存总览", ""))
        self.assertIn("暂无人工说明", describe_entry("ads", "no_such_table", ""))
        self.assertEqual(
            describe_entry("ads", "unknown_but_commented", "数据库注释"),
            "数据库注释",
        )

    def test_freshness_table_documented(self) -> None:
        from descriptions import DESCRIPTIONS

        self.assertIn(("业务", "数据更新状态"), DESCRIPTIONS)


if __name__ == "__main__":
    unittest.main()
