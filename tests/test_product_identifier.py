"""识别码(产品管理 sku_identifier)解析规则回归测试。

业务事实（2026-11-13 业务方确认）：

    识别码 HZ0171S27-05-16Y
           ├─ HZ0171S27   款号（= 领星 型号 model）
           ├─ 05          颜色（必须是 01 这种两位数字）
           └─ 16Y         尺码

`sku` 只是 Listing 配对键（`Listing.local_sku = 产品管理.sku`），历史上带
`20-` / `DH-` / `90-` 之类前缀，**不能**用来解析款号/颜色/尺码。
旧实现按 `sku` 套 "2字母+3位数字" 正则，把 `HZ0171S27` 这类 4 位流水号整体
漏判，导致 46,224 个 SKU 里 color_code 只填了 4,091 个（8.9%）。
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

import sync_lingxing_catalog as catalog  # noqa: E402


class ParseIdentifierTest(unittest.TestCase):
    def test_screenshot_case_parses(self) -> None:
        # 业务方给的样例：4 位流水号 + 两位颜色 + 字母数字尺码
        self.assertEqual(
            catalog.parse_identifier("HZ0171S27-05-16Y"),
            {
                "style_code": "HZ0171S27",
                "color_code": "05",
                "size_code": "16Y",
                "colorway_code": "HZ0171S27-05",
            },
        )

    def test_single_digit_color_is_zero_padded(self) -> None:
        # 领星里存在 `YSS009-4` 这类历史写法，颜色必须归一成两位
        parsed = catalog.parse_identifier("YSS009-4-XXS")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["color_code"], "04")
        self.assertEqual(parsed["colorway_code"], "YSS009-04")

    def test_color_name_is_not_a_color_code(self) -> None:
        # 英文色名不能当色号，必须留给业务改
        self.assertIsNone(catalog.parse_identifier("AL003-PinkBow-100"))

    def test_hyphenated_size_is_kept_whole(self) -> None:
        parsed = catalog.parse_identifier("KY041S26-01-104-110")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["size_code"], "104-110")

    def test_rejects_blank_and_short_identifiers(self) -> None:
        for value in (None, "", "   ", "AB-01", "ONLYSTYLE"):
            self.assertIsNone(catalog.parse_identifier(value), value)

    def test_rejects_three_digit_color(self) -> None:
        self.assertIsNone(catalog.parse_identifier("KY041S26-123-M"))

    def test_whitespace_is_trimmed(self) -> None:
        parsed = catalog.parse_identifier("  HZ0171S27-05-16Y  ")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["style_code"], "HZ0171S27")


class RefreshMdmSqlTest(unittest.TestCase):
    """SQL 侧解析规则必须与 parse_identifier 一致（两处都要改，不能只改一处）。"""

    def test_format_exception_uses_identifier_not_sku(self) -> None:
        sql = catalog.SKU_FORMAT_EXCEPTION_INSERT_SQL
        self.assertIn("sku_identifier", sql)
        self.assertIn(catalog.IDENTIFIER_VALID_SQL, sql)
        self.assertIn("识别码不符合编码规范", sql)

    def test_identifier_valid_fragment_matches_python_rule(self) -> None:
        fragment = catalog.IDENTIFIER_VALID_SQL
        # 至少三段 + 第2段是 1~2 位数字
        self.assertIn("'^[^-]+-[^-]+-.+$'", fragment)
        self.assertIn("split_part", fragment)
        self.assertIn("'^[0-9]{1,2}$'", fragment)


if __name__ == "__main__":
    unittest.main()
