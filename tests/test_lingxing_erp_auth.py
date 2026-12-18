from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import lingxing_erp_auth as erp_auth  # noqa: E402
import lingxing_web_login as web_login  # noqa: E402
import trigger_lingxing_auto_pair as auto_pair  # noqa: E402
import update_lingxing_auth_token as update_cli  # noqa: E402

TOKEN = "dummy-token-for-tests"


class HeaderCaptureTest(unittest.TestCase):
    def test_extracts_case_insensitively(self) -> None:
        self.assertEqual(
            erp_auth.extract_token_from_headers({"Auth-Token": f" {TOKEN} "}), TOKEN
        )
        self.assertEqual(
            erp_auth.extract_token_from_headers({"AUTH-TOKEN": TOKEN}), TOKEN
        )

    def test_missing_or_blank_returns_none(self) -> None:
        self.assertIsNone(erp_auth.extract_token_from_headers({}))
        self.assertIsNone(erp_auth.extract_token_from_headers(None))
        self.assertIsNone(erp_auth.extract_token_from_headers({"auth-token": "   "}))

    def test_whitespace_or_control_characters_rejected(self) -> None:
        self.assertIsNone(
            erp_auth.extract_token_from_headers({"auth-token": "abc def"})
        )
        self.assertIsNone(
            erp_auth.extract_token_from_headers({"auth-token": "abc\ndef"})
        )
        self.assertIsNone(
            erp_auth.extract_token_from_headers({"auth-token": "abc\x00def"})
        )


class TokenFileTest(unittest.TestCase):
    def test_write_is_atomic_600_and_roundtrips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "erp-token.json"
            target.parent.mkdir()
            legacy = target.parent / "erp-token.json"
            legacy.write_text("old", encoding="utf-8")
            os.chmod(legacy, 0o644)
            written = erp_auth.write_token_file(
                target,
                {
                    "auth_token": TOKEN,
                    "source": "request_header",
                    "request_host": "erp.lingxing.com",
                    "captured_at": "2026-12-17T10:00:00+08:00",
                },
            )
            self.assertEqual(written, target)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            payload = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(payload["auth_token"], TOKEN)
            self.assertEqual(payload["request_host"], "erp.lingxing.com")
            loaded = erp_auth.load_token_payload(target)
            self.assertEqual(loaded["auth_token"], TOKEN)
            self.assertEqual(
                [p.name for p in target.parent.iterdir()], ["erp-token.json"]
            )

    def test_write_rejects_invalid_token_without_leaking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "erp-token.json"
            with self.assertRaises(erp_auth.TokenFormatError) as ctx:
                erp_auth.write_token_file(target, {"auth_token": f"{TOKEN} bad"})
            self.assertNotIn(TOKEN, str(ctx.exception))
            self.assertFalse(target.exists())

    def test_load_rejects_loose_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "erp-token.json"
            target.write_text(json.dumps({"auth_token": TOKEN}), encoding="utf-8")
            os.chmod(target, 0o644)
            with self.assertRaises(erp_auth.EnvUpdateError) as ctx:
                erp_auth.load_token_payload(target)
            self.assertIn("chmod 600", str(ctx.exception))
            self.assertNotIn(TOKEN, str(ctx.exception))

    def test_clear_removes_stale_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "erp-token.json"
            target.write_text("{}", encoding="utf-8")
            self.assertTrue(erp_auth.clear_token_file(target))
            self.assertFalse(target.exists())
            self.assertFalse(erp_auth.clear_token_file(target))


class UpdateEnvFileTest(unittest.TestCase):
    def _write_env(self, content: str, mode: int = 0o600) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env_path = Path(tmp.name) / ".env"
        env_path.write_text(content, encoding="utf-8")
        os.chmod(env_path, mode)
        return env_path

    def test_replaces_only_the_single_token_line(self) -> None:
        env_path = self._write_env(
            "# comment\nFEISHU_KEY=abc\nLINGXING_AUTH_TOKEN=old-token\nOTHER=1\n",
            mode=0o644,
        )
        result = erp_auth.update_env_file(env_path, TOKEN)
        self.assertEqual(result.action, "replaced")
        text = env_path.read_text(encoding="utf-8")
        self.assertEqual(
            text,
            "# comment\nFEISHU_KEY=abc\n"
            f"LINGXING_AUTH_TOKEN={TOKEN}\nOTHER=1\n",
        )
        self.assertEqual(text.count("LINGXING_AUTH_TOKEN="), 1)
        self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
        self.assertEqual(env_path.stat().st_uid, os.geteuid())
        self.assertNotIn(TOKEN, result.summary())
        self.assertNotIn(TOKEN, repr(result))

    def test_appends_when_missing_and_preserves_missing_trailing_newline(self) -> None:
        env_path = self._write_env("FEISHU_KEY=abc\nOTHER=1")
        result = erp_auth.update_env_file(env_path, TOKEN)
        self.assertEqual(result.action, "appended")
        self.assertEqual(
            env_path.read_text(encoding="utf-8"),
            f"FEISHU_KEY=abc\nOTHER=1\nLINGXING_AUTH_TOKEN={TOKEN}\n",
        )

    def test_duplicate_token_lines_fail_without_touching_file(self) -> None:
        original = (
            "LINGXING_AUTH_TOKEN=first\n"
            "OTHER=1\n"
            "LINGXING_AUTH_TOKEN=second\n"
        )
        env_path = self._write_env(original)
        with self.assertRaises(erp_auth.EnvUpdateError) as ctx:
            erp_auth.update_env_file(env_path, TOKEN)
        self.assertIn("2 行", str(ctx.exception))
        self.assertNotIn(TOKEN, str(ctx.exception))
        self.assertEqual(env_path.read_text(encoding="utf-8"), original)

    def test_invalid_token_leaves_env_unchanged(self) -> None:
        original = "LINGXING_AUTH_TOKEN=old-token\n"
        env_path = self._write_env(original)
        with self.assertRaises(erp_auth.TokenFormatError):
            erp_auth.update_env_file(env_path, f"{TOKEN}\nEXTRA=1")
        self.assertEqual(env_path.read_text(encoding="utf-8"), original)

    def test_parse_owner_numeric_and_named(self) -> None:
        self.assertEqual(erp_auth.parse_owner("0:0"), (0, 0))
        self.assertIsNone(erp_auth.parse_owner(None))
        with self.assertRaises(erp_auth.EnvUpdateError):
            erp_auth.parse_owner("badformat")
        with self.assertRaises(erp_auth.EnvUpdateError):
            erp_auth.parse_owner("no_such_user_xyz:no_such_group_xyz")

    def test_owner_mismatch_for_non_root_fails_cleanly(self) -> None:
        env_path = self._write_env("LINGXING_AUTH_TOKEN=old-token\n")
        if os.geteuid() == 0:
            self.skipTest("root can chown")
        with self.assertRaises(erp_auth.EnvUpdateError) as ctx:
            erp_auth.update_env_file(env_path, TOKEN, owner="0:0")
        self.assertNotIn(TOKEN, str(ctx.exception))
        self.assertEqual(
            env_path.read_text(encoding="utf-8"),
            "LINGXING_AUTH_TOKEN=old-token\n",
        )


class UpdateCliTest(unittest.TestCase):
    def test_stdin_updates_env_and_never_prints_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("A=1\nLINGXING_AUTH_TOKEN=old\nB=2\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            payload = json.dumps(
                {"auth_token": TOKEN, "source": "request_header"}
            )
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(payload)):
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
                    stderr
                ):
                    code = update_cli.main(
                        [
                            "--token-file",
                            "-",
                            "--env-file",
                            str(env_path),
                            "--owner",
                            f"{os.geteuid()}:{os.getegid()}",
                        ]
                    )
            self.assertEqual(code, 0)
            self.assertEqual(
                env_path.read_text(encoding="utf-8"),
                f"A=1\nLINGXING_AUTH_TOKEN={TOKEN}\nB=2\n",
            )
            combined = stdout.getvalue() + stderr.getvalue()
            self.assertNotIn(TOKEN, combined)
            self.assertIn("权限=600", stdout.getvalue())

    def test_duplicate_env_line_exits_2_without_token_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "LINGXING_AUTH_TOKEN=a\nLINGXING_AUTH_TOKEN=b\n", encoding="utf-8"
            )
            os.chmod(env_path, 0o600)
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.object(
                sys, "stdin", io.StringIO(json.dumps({"auth_token": TOKEN}))
            ):
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(
                    stderr
                ):
                    code = update_cli.main(
                        ["--token-file", "-", "--env-file", str(env_path)]
                    )
            self.assertEqual(code, 2)
            combined = stdout.getvalue() + stderr.getvalue()
            self.assertNotIn(TOKEN, combined)
            self.assertIn("失败", stderr.getvalue())

    def test_token_file_with_loose_permissions_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.json"
            token_path.write_text(json.dumps({"auth_token": TOKEN}), encoding="utf-8")
            os.chmod(token_path, 0o644)
            env_path = Path(tmp) / ".env"
            env_path.write_text("LINGXING_AUTH_TOKEN=old\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = update_cli.main(
                    [
                        "--token-file",
                        str(token_path),
                        "--env-file",
                        str(env_path),
                    ]
                )
            self.assertEqual(code, 2)
            self.assertNotIn(TOKEN, stderr.getvalue())


class FakeRequest:
    def __init__(self, url: str, headers: dict[str, str]) -> None:
        self.url = url
        self.headers = headers


class FakePage:
    def __init__(self) -> None:
        self.handlers: dict[str, list] = {}
        self.wait_calls = 0

    def on(self, event: str, handler) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def fire(self, event: str, request) -> None:
        for handler in self.handlers.get(event, []):
            handler(request)

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.wait_calls += 1


class FakeContext:
    def __init__(self, pages: list[FakePage] | None = None) -> None:
        self.pages = pages or []
        self.handlers: dict[str, list] = {}
        self.new_pages: list[FakePage] = []

    def on(self, event: str, handler) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def fire(self, event: str, *args) -> None:
        for handler in self.handlers.get(event, []):
            handler(*args)


class WebLoginCaptureTest(unittest.TestCase):
    def test_request_filter_only_accepts_erp_hosts_and_header(self) -> None:
        erp_request = FakeRequest(
            "https://erp.lingxing.com/api/user/info", {"Auth-Token": TOKEN}
        )
        self.assertEqual(
            web_login._erp_auth_token_from_request(erp_request),
            (TOKEN, "erp.lingxing.com"),
        )
        gw_request = FakeRequest(
            "https://gw.lingxingerp.com/listing-api/api/x", {"auth-token": TOKEN}
        )
        self.assertEqual(
            web_login._erp_auth_token_from_request(gw_request),
            (TOKEN, "gw.lingxingerp.com"),
        )
        ads_request = FakeRequest(
            "https://ads.lingxing.com/api/x", {"auth-token": TOKEN}
        )
        self.assertIsNone(web_login._erp_auth_token_from_request(ads_request))
        cookie_only = FakeRequest(
            "https://erp.lingxing.com/api/x", {"cookie": f"auth-token={TOKEN}"}
        )
        self.assertIsNone(web_login._erp_auth_token_from_request(cookie_only))
        self.assertIsNone(
            web_login._erp_auth_token_from_request(
                FakeRequest("https://erp.lingxing.com/api/x", {})
            )
        )

    def test_install_capture_keeps_first_token_and_attaches_new_pages(self) -> None:
        existing = FakePage()
        context = FakeContext([existing])
        captured: dict[str, str] = {}
        web_login._install_erp_auth_capture(context, captured)
        first = FakeRequest(
            "https://erp.lingxing.com/api/a", {"auth-token": "first-token"}
        )
        second = FakeRequest(
            "https://erp.lingxing.com/api/b", {"auth-token": "second-token"}
        )
        context.fire("request", second)
        self.assertEqual(captured["auth_token"], "second-token")
        self.assertEqual(captured["source"], "request_header")
        self.assertIn("captured_at", captured)
        context.fire("request", first)
        self.assertEqual(captured["auth_token"], "second-token")
        new_page = FakePage()
        context.fire("page", new_page)
        new_page.fire(
            "request",
            FakeRequest(
                "https://gw.lingxingerp.com/listing-api/a",
                {"auth-token": "third-token"},
            ),
        )
        self.assertEqual(captured["auth_token"], "second-token")
        self.assertEqual(existing.wait_calls, 0)

    def test_wait_for_token_stops_once_captured(self) -> None:
        page = FakePage()
        captured: dict[str, str] = {}

        def on_timeout(milliseconds: int) -> None:
            page.wait_calls += 1
            if page.wait_calls == 2:
                captured["auth_token"] = "token-value"

        page.wait_for_timeout = on_timeout  # type: ignore[method-assign]
        web_login._wait_for_erp_auth_token(captured, page, timeout=10.0)
        self.assertEqual(page.wait_calls, 2)
        self.assertEqual(captured["auth_token"], "token-value")

    def test_ensure_opens_erp_home_when_no_request_seen(self) -> None:
        context = FakeContext([FakePage()])
        probe = mock.MagicMock()
        probe.goto.return_value = None
        probe.close.return_value = None
        context.new_page = mock.MagicMock(return_value=probe)  # type: ignore[method-assign]
        page = context.pages[0]
        captured: dict[str, str] = {}
        calls = 0

        def fake_wait(captured_arg, page_arg, timeout):
            nonlocal calls
            calls += 1
            if calls == 2:
                captured_arg["auth_token"] = "probe-token"

        with mock.patch.object(
            web_login, "_wait_for_erp_auth_token", side_effect=fake_wait
        ):
            web_login._ensure_erp_auth_token(context, page, captured)
        probe.goto.assert_called_once()
        self.assertEqual(probe.goto.call_args.args[0], web_login.ERP_HOME_URL)
        probe.close.assert_called_once()
        self.assertEqual(captured["auth_token"], "probe-token")

    def test_ensure_returns_immediately_when_already_captured(self) -> None:
        context = FakeContext([FakePage()])
        page = context.pages[0]
        captured = {"auth_token": "already"}
        with mock.patch.object(
            web_login,
            "_wait_for_erp_auth_token",
            side_effect=AssertionError("should not wait"),
        ):
            web_login._ensure_erp_auth_token(context, page, captured)
        self.assertEqual(page.wait_calls, 0)


class RefreshScriptTest(unittest.TestCase):
    SCRIPT = Path.home() / ".local" / "bin" / "lx-session-refresh.sh"

    def _run_script(self, *, write_erp_token: bool):
        if not self.SCRIPT.is_file():
            self.skipTest("本机刷新脚本不存在")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home = root / "home"
        (home / "Library" / "Logs").mkdir(parents=True)
        repo = root / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "scripts" / "lingxing_web_login.py").write_text(
            """import json, os, sys
args = sys.argv
def value(flag):
    return args[args.index(flag) + 1]
with open(value("--path"), "w", encoding="utf-8") as handle:
    json.dump({"cookie": "c", "csrf_token": "x", "company_id": "1", "profile_id": "1"}, handle)
if os.environ.get("STUB_WRITE_ERP") == "1":
    with open(value("--erp-token-path"), "w", encoding="utf-8") as handle:
        json.dump({"auth_token": "test-erp-token-value", "source": "request_header"}, handle)
print("接口校验通过：2026.12.14-12.20 的 bathing suit 共 1 条（档位 3）")
""",
            encoding="utf-8",
        )
        bin_dir = root / "bin"
        bin_dir.mkdir()
        python_wrapper = bin_dir / "pywrap"
        python_wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-c" ]; then exit 0; fi\n'
            f"exec {shlex.quote(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
        python_wrapper.chmod(0o755)
        scp = bin_dir / "scp"
        scp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        scp.chmod(0o755)
        ssh = bin_dir / "ssh"
        ssh.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$SSH_CALLS"\n'
            'case "$*" in\n'
            '  *--token-file*) cat > "$CAPTURE_FILE" ;;\n'
            "esac\n"
            "exit 0\n",
            encoding="utf-8",
        )
        ssh.chmod(0o755)
        notify = bin_dir / "notify"
        notify.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$*" >> "$NOTIFY_CALLS"\n', encoding="utf-8"
        )
        notify.chmod(0o755)
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "LX_REPO": str(repo),
                "LX_PYTHON": str(python_wrapper),
                "LX_SERVER": "fakehost",
                "LX_SESSION_FILE": str(root / "session.json"),
                "LX_ERP_TOKEN_FILE": str(root / "erp-token.json"),
                "SSH_CALLS": str(root / "ssh.calls"),
                "CAPTURE_FILE": str(root / "captured.json"),
                "NOTIFY_CALLS": str(root / "notify.calls"),
                "LX_NOTIFY_BIN": str(notify),
                "STUB_WRITE_ERP": "1" if write_erp_token else "0",
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            }
        )
        result = subprocess.run(
            ["/bin/bash", str(self.SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        log_path = home / "Library" / "Logs" / "lingxing-session.log"
        return root, result, log_path.read_text(encoding="utf-8")

    def test_success_pushes_sidecar_via_stdin_and_never_logs_token(self) -> None:
        root, result, log_text = self._run_script(write_erp_token=True)
        self.assertEqual(result.returncode, 0, result.stderr + log_text)
        self.assertFalse((root / "erp-token.json").exists())
        captured = json.loads((root / "captured.json").read_text(encoding="utf-8"))
        self.assertEqual(captured["auth_token"], "test-erp-token-value")
        ssh_calls = (root / "ssh.calls").read_text(encoding="utf-8")
        self.assertIn("update_lingxing_auth_token.py", ssh_calls)
        self.assertIn("--owner datasync:datasync", ssh_calls)
        self.assertIn("--env-file /opt/shujuku/shared/.env", ssh_calls)
        self.assertNotIn("test-erp-token-value", ssh_calls)
        self.assertIn("已更新服务器 /opt/shujuku/shared/.env 的 LINGXING_AUTH_TOKEN", log_text)
        self.assertNotIn("test-erp-token-value", log_text)
        self.assertFalse((root / "notify.calls").exists())

    def test_missing_sidecar_fails_loudly_without_pushing(self) -> None:
        root, result, log_text = self._run_script(write_erp_token=False)
        self.assertEqual(result.returncode, 1)
        self.assertFalse((root / "captured.json").exists())
        self.assertFalse((root / "erp-token.json").exists())
        self.assertTrue((root / "session.json").exists())
        self.assertIn("未捕获到 ERP auth-token", log_text)
        notify_text = (root / "notify.calls").read_text(encoding="utf-8")
        self.assertIn("自动配对 token 未更新", notify_text)


class AutoPairMessageTest(unittest.TestCase):
    def test_auth_failure_points_to_auto_refresh_chain(self) -> None:
        outcome = auto_pair.evaluate_response(
            200, '{"code": 8003, "msg": "鉴权失败[-999]"}'
        )
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.exit_code, 3)
        self.assertIn("com.company.lingxing-session-refresh", outcome.reason)

    def test_missing_token_message_mentions_auto_refresh(self) -> None:
        with self.assertRaises(auto_pair.ConfigError) as ctx:
            auto_pair.load_token({})
        self.assertIn("com.company.lingxing-session-refresh", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
