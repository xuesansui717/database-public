from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import lark_cli_runner as runner  # noqa: E402


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["lark-cli"], returncode=returncode, stdout=stdout, stderr=stderr,
    )


class RetryableMarkerTest(unittest.TestCase):
    def test_base_markers_are_case_insensitive(self) -> None:
        self.assertTrue(runner.is_retryable_lark_error("request TIMEOUT"))
        self.assertTrue(runner.is_retryable_lark_error("lookup failed: no such host"))
        self.assertFalse(runner.is_retryable_lark_error("permission denied"))

    def test_extra_markers_extend_base_markers(self) -> None:
        self.assertTrue(
            runner.is_retryable_lark_error(
                "context deadline exceeded", ("context deadline",),
            )
        )
        self.assertFalse(
            runner.is_retryable_lark_error("permission denied", ("context deadline",))
        )


class CommandAndEnvelopeTest(unittest.TestCase):
    def test_command_option_order(self) -> None:
        args = ["sheets", "+workbook-info", "--spreadsheet-token", "t"]
        self.assertEqual(
            runner.build_lark_command(args, identity="bot"),
            ["lark-cli", *args, "--as", "bot", "--format", "json"],
        )
        self.assertEqual(
            runner.build_lark_command(args, identity="bot", option_order="format_first"),
            ["lark-cli", *args, "--format", "json", "--as", "bot"],
        )

    def test_parse_envelope_skips_prefix_and_accepts_object(self) -> None:
        self.assertEqual(
            runner.parse_lark_envelope('log line\n{"ok": true, "data": {"x": 1}}\n'),
            {"ok": True, "data": {"x": 1}},
        )

    def test_parse_envelope_errors_match_legacy_messages(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "^lark-cli 输出缺少 JSON: "):
            runner.parse_lark_envelope("plain text output")
        with self.assertRaisesRegex(RuntimeError, "^lark-cli 返回失败: "):
            runner.parse_lark_envelope('{"ok": false, "error": "denied"}')


class RunEnvelopeTest(unittest.TestCase):
    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_success_uses_format_first_and_check_false(self, sleep, run) -> None:
        run.return_value = _completed(stdout='{"ok": true, "data": {}}')
        result = runner.run_lark_cli(
            ["base", "+record-list"],
            identity="bot",
            protocol="envelope",
            option_order="format_first",
        )
        self.assertEqual(result, {"ok": True, "data": {}})
        run.assert_called_once_with(
            ["lark-cli", "base", "+record-list", "--format", "json", "--as", "bot"],
            capture_output=True,
            text=True,
            check=False,
        )
        sleep.assert_not_called()

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_retries_retryable_failure_then_succeeds(self, sleep, run) -> None:
        run.side_effect = [
            _completed(returncode=1, stderr="  upstream timed out \n"),
            _completed(stdout='{"ok": true}'),
        ]
        result = runner.run_lark_cli(
            ["base", "+record-list"],
            identity="bot",
            protocol="envelope",
            retry_delays=(0.5, 1.5),
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(0.5)

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_non_retryable_failure_raises_exact_legacy_message(self, sleep, run) -> None:
        run.return_value = _completed(returncode=2, stderr=" boom \n")
        with self.assertRaises(RuntimeError) as raised:
            runner.run_lark_cli(
                ["base", "+record-list"],
                identity="bot",
                protocol="envelope",
            )
        self.assertEqual(str(raised.exception), "lark-cli 失败(+record-list): exit=2: boom")
        run.assert_called_once()
        sleep.assert_not_called()

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_exhausts_retries_with_all_delays(self, sleep, run) -> None:
        run.return_value = _completed(returncode=1, stderr="server_error 503")
        with self.assertRaises(RuntimeError):
            runner.run_lark_cli(
                ["base", "+record-list"],
                identity="bot",
                protocol="envelope",
                retry_delays=(1.0, 3.0),
            )
        self.assertEqual(run.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 3.0])

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_parse_failure_does_not_retry(self, sleep, run) -> None:
        run.return_value = _completed(stdout="no json here")
        with self.assertRaisesRegex(RuntimeError, "^lark-cli 输出缺少 JSON: "):
            runner.run_lark_cli(
                ["base", "+record-list"],
                identity="bot",
                protocol="envelope",
            )
        run.assert_called_once()
        sleep.assert_not_called()


class RunCliTest(unittest.TestCase):
    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_payload_and_identity_first_command(self, sleep, run) -> None:
        run.return_value = _completed(stdout='{"ok": true, "data": {"rows": []}}')
        result = runner.run_lark_cli(
            ["sheets", "+table-put"],
            {"名称": "值"},
            identity="user",
            protocol="cli",
        )
        self.assertEqual(result, {"ok": True, "data": {"rows": []}})
        run.assert_called_once_with(
            ["lark-cli", "sheets", "+table-put", "--as", "user", "--format", "json"],
            input=json.dumps({"名称": "值"}, ensure_ascii=False),
            text=True,
            capture_output=True,
        )
        sleep.assert_not_called()

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_retry_false_never_retries(self, sleep, run) -> None:
        run.return_value = _completed(returncode=1, stderr="timed out")
        with self.assertRaises(RuntimeError) as raised:
            runner.run_lark_cli(
                ["sheets", "+cells-get"],
                identity="bot",
                retry=False,
                protocol="cli",
            )
        self.assertEqual(str(raised.exception), "timed out")
        run.assert_called_once()
        sleep.assert_not_called()

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_non_json_with_retryable_marker_retries_then_raises(self, sleep, run) -> None:
        run.side_effect = [
            _completed(stdout="rate limit hit"),
            _completed(stdout="still rate limit"),
        ]
        with self.assertRaises(RuntimeError) as raised:
            runner.run_lark_cli(
                ["sheets", "+cells-get"],
                identity="bot",
                protocol="cli",
                retry_delays=(2.0,),
            )
        self.assertIn("飞书 CLI 返回非 JSON:", str(raised.exception))
        self.assertIn("still rate limit", str(raised.exception))
        self.assertEqual(run.call_count, 2)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2.0])

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_empty_error_uses_exit_code_message(self, sleep, run) -> None:
        run.return_value = _completed(returncode=3)
        with self.assertRaisesRegex(RuntimeError, "^飞书 CLI 失败: exit_code=3$"):
            runner.run_lark_cli(
                ["sheets", "+cells-get"],
                identity="bot",
                retry=False,
                protocol="cli",
            )
        sleep.assert_not_called()

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.time, "sleep")
    def test_extra_marker_enables_retry(self, sleep, run) -> None:
        run.side_effect = [
            _completed(returncode=1, stderr="context deadline exceeded"),
            _completed(stdout='{"ok": true}'),
        ]
        result = runner.run_lark_cli(
            ["sheets", "+cells-get"],
            identity="bot",
            protocol="cli",
            retryable_markers=("context deadline",),
            retry_delays=(1.0, 3.0),
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_unknown_protocol_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown lark protocol"):
            runner.run_lark_cli(["sheets", "+x"], protocol="bogus")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
