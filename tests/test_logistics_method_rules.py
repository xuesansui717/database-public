"""物流方式判定规则测试（2026-11-24 业务给定口径）。

规则表（业务原文）：
    物流商=AGL + 渠道=海运   → AGL
    物流商=AGL + 渠道=空运   → 快递
    渠道=红单 / 空运         → 快递
    渠道=铁路                → 慢船
    渠道=海运 + 派送=卡派    → 慢船
    渠道=海运 + 派送=快递    → 快船
    （无渠道时）派送=卡派     → 慢船
    （无渠道时）派送=快递     → 快船
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from logistics_method_rules import classify  # noqa: E402


class ClassifyRulesTest(unittest.TestCase):
    def test_business_rules_verbatim(self) -> None:
        cases = [
            ("AGL", "海运", "", "AGL"),
            ("AGL", "空运", "", "快递"),
            ("", "红单", "", "快递"),
            ("", "空运", "", "快递"),
            ("", "铁路", "", "慢船"),
            ("", "海运", "卡派", "慢船"),
            ("", "海运", "快递", "快船"),
            ("", "", "卡派", "慢船"),
            ("", "", "快递", "快船"),
        ]
        for carrier, channel, delivery, expected in cases:
            with self.subTest(carrier=carrier, channel=channel, delivery=delivery):
                self.assertEqual(classify(carrier, channel, delivery), expected)

    def test_agl_takes_priority_over_channel_rules(self) -> None:
        """AGL 海运不能走普通海运分支（否则会变成快船/慢船）。"""
        self.assertEqual(classify("AGL", "海运", "快递"), "AGL")
        self.assertEqual(classify("AGL", "海运", "卡派"), "AGL")

    def test_channel_beats_delivery(self) -> None:
        """渠道类型优先于派送方式：海运+卡派=慢船，海运+快递=快船。"""
        self.assertEqual(classify("长河", "海运", "卡派"), "慢船")
        self.assertEqual(classify("方拓", "海运", "快递"), "快船")
        self.assertEqual(classify("珩远", "红单", "快递"), "快递")

    def test_unknown_is_none(self) -> None:
        cases = [
            ("万邦", "", ""),
            ("", "", ""),
            (None, None, None),
            ("九方", "海运", ""),
        ]
        for carrier, channel, delivery in cases:
            with self.subTest(carrier=carrier, channel=channel, delivery=delivery):
                self.assertIsNone(classify(carrier, channel, delivery))

    def test_whitespace_and_case_normalized(self) -> None:
        self.assertEqual(classify(" AGL ", " 海运 ", "  "), "AGL")
        self.assertEqual(classify("", " 海运 ", " 卡派 "), "慢船")


if __name__ == "__main__":
    unittest.main()
