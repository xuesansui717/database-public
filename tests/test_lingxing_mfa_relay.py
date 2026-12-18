from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import lingxing_mfa_relay as relay  # noqa: E402


class IsMfaPageTest(unittest.TestCase):
    def test_bind_mobile_and_mfa_paths(self) -> None:
        self.assertTrue(relay.is_mfa_page("https://erp.lingxing.com/bindMobile"))
        self.assertTrue(relay.is_mfa_page("https://erp.lingxing.com/mfa?x=1"))

    def test_login_and_ads_pages_are_not_mfa(self) -> None:
        self.assertFalse(relay.is_mfa_page("https://erp.lingxing.com/login"))
        self.assertFalse(relay.is_mfa_page("https://ads.lingxing.com/bind/list"))
        self.assertFalse(relay.is_mfa_page("erp.lingxing.com/erp/home"))


class NormalizeCodeTest(unittest.TestCase):
    def test_extracts_six_digit_code(self) -> None:
        self.assertEqual(relay.normalize_code("123456"), "123456")
        self.assertEqual(relay.normalize_code("验证码：654321，5分钟内有效"), "654321")
        self.assertEqual(relay.normalize_code("  000000  \n"), "000000")

    def test_rejects_non_six_digit(self) -> None:
        self.assertIsNone(relay.normalize_code(""))
        self.assertIsNone(relay.normalize_code("12345"))
        self.assertIsNone(relay.normalize_code("1234567"))
        self.assertIsNone(relay.normalize_code(None))


class RelayLoginTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.code_file = self.tmp / "sms-code.txt"
        self.events: list[str] = []

    def _on_event(self, message: str) -> None:
        self.events.append(message)

    def _patch_sleep(self) -> None:
        from unittest import mock

        patcher = mock.patch.object(relay.time, "sleep", lambda seconds: None)
        self.addCleanup(patcher.stop)
        patcher.start()

    def test_sends_code_then_submits_from_file(self) -> None:
        self._patch_sleep()
        page = relay.FakeRelayPage()
        self.code_file.write_text("收到验证码 246810", encoding="utf-8")
        code = relay.relay_login(
            page, self.code_file, wait_seconds=5, on_event=self._on_event
        )
        self.assertEqual(code, "246810")
        self.assertFalse(self.code_file.exists())
        self.assertEqual(
            page.actions,
            [
                "click:role:button:获取验证码",
                "click:text:信任此设备",
                "fill:placeholder:请输入6位验证码=246810",
                "click:role:button:验证并登录",
            ],
        )
        self.assertTrue(self.events and "sms-code.txt" in self.events[0])

    def test_waits_for_code_file(self) -> None:
        self._patch_sleep()
        page = relay.FakeRelayPage()
        self.code_file.write_text("135790", encoding="utf-8")
        real_is_file = Path.is_file
        seen: list[bool] = []

        def is_file(self_path: Path) -> bool:
            if self_path != self.code_file:
                return real_is_file(self_path)
            if len(seen) < 2:  # 前两次探测当作文件还没写入
                seen.append(False)
                return False
            return True

        from unittest import mock

        with mock.patch.object(Path, "is_file", new=is_file):
            code = relay.relay_login(
                page, self.code_file, wait_seconds=5, on_event=self._on_event
            )
        self.assertEqual(code, "135790")
        self.assertEqual(page.filled.get("placeholder:请输入6位验证码"), "135790")

    def test_stale_invalid_file_is_ignored_until_valid(self) -> None:
        self._patch_sleep()
        page = relay.FakeRelayPage()
        self.code_file.write_text("not-a-code", encoding="utf-8")
        with self.assertRaises(TimeoutError):
            relay.relay_login(
                page, self.code_file, wait_seconds=0.0, on_event=self._on_event
            )
        self.assertTrue(self.code_file.exists())
        self.assertEqual(page.actions, ["click:role:button:获取验证码"])

    def test_timeout_raises(self) -> None:
        self._patch_sleep()
        page = relay.FakeRelayPage()
        with self.assertRaises(TimeoutError):
            relay.relay_login(
                page, self.code_file, wait_seconds=0.0, on_event=self._on_event
            )


if __name__ == "__main__":
    unittest.main()
