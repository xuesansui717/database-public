from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from notify_ops import send_failure_report, send_ops_notification  # noqa: E402


class NotifyOpsTest(unittest.TestCase):
    @patch("notify_ops._post_webhook", return_value=True)
    def test_failure_report_uses_dedicated_webhook(self, post_webhook) -> None:
        with patch.dict(
            os.environ,
            {"FEISHU_FAILURE_WEBHOOK": "https://example.com/failure"},
            clear=True,
        ):
            self.assertTrue(send_failure_report("失败", "测试", "详情"))
        self.assertEqual(
            post_webhook.call_args.args[0],
            "https://example.com/failure",
        )

    @patch("notify_ops._post_webhook", return_value=True)
    def test_failure_report_skips_without_webhook(self, post_webhook) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(send_failure_report("失败", "测试", "详情"))
        post_webhook.assert_not_called()

    @patch("notify_ops._post_webhook", return_value=True)
    def test_ops_notification_keeps_using_ops_webhook(self, post_webhook) -> None:
        with patch.dict(
            os.environ,
            {"FEISHU_OPS_WEBHOOK": "https://example.com/ops"},
            clear=True,
        ):
            self.assertTrue(send_ops_notification("失败", "测试", "详情"))
        self.assertEqual(
            post_webhook.call_args.args[0],
            "https://example.com/ops",
        )


if __name__ == "__main__":
    unittest.main()
