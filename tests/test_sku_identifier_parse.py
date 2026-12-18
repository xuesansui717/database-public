"""识别码解析规则（迁移 109）的守卫测试。

背景：原规则固定"左切三段"，但款号本身可能含连字符（领星 model 为空、
SPU 用色名如 `20-YP159-Black01`），于是 `20-YT001-20-XXL` 被拆成
款号=20 / 色号=NULL / 尺码=`20-XXL`（476 个 SKU 受影响）。
现规则：左切优先，失败则右切，都不成立就返回 None（不猜）。

Python 侧 `parse_identifier()` 与数据库函数 `mdm.parse_sku_identifier()`
必须保持同一规则——本测试锁住 Python 侧，迁移 109 的断言锁住 SQL 侧。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_lingxing_catalog import parse_colorway_code, parse_identifier  # noqa: E402


class ParseIdentifierTest(unittest.TestCase):
    def test_left_split_normal_case(self) -> None:
        parsed = parse_identifier("HZ0171S27-05-16Y")
        self.assertEqual(parsed["style_code"], "HZ0171S27")
        self.assertEqual(parsed["color_code"], "05")
        self.assertEqual(parsed["size_code"], "16Y")
        self.assertEqual(parsed["colorway_code"], "HZ0171S27-05")

    def test_right_split_when_style_contains_hyphen(self) -> None:
        parsed = parse_identifier("20-YT001-20-XXL")
        self.assertEqual(parsed["style_code"], "20-YT001")
        self.assertEqual(parsed["color_code"], "20")
        self.assertEqual(parsed["size_code"], "XXL")

    def test_right_split_with_single_digit_color_is_padded(self) -> None:
        parsed = parse_identifier("MJT-YSS586-8-10Y")
        self.assertEqual(parsed["style_code"], "MJT-YSS586")
        self.assertEqual(parsed["color_code"], "08")
        self.assertEqual(parsed["size_code"], "10Y")

    def test_multi_segment_size_is_kept(self) -> None:
        parsed = parse_identifier("HZ0171S27-05-104-110")
        self.assertEqual(parsed["size_code"], "104-110")

    def test_color_name_is_not_treated_as_color_code(self) -> None:
        self.assertIsNone(parse_identifier("HZS163-Grey-3T"))
        self.assertIsNone(parse_identifier("AL018-Gray-10Y"))

    def test_identifier_requires_three_segments(self) -> None:
        # 识别码必须 ≥3 段；两段属于花色码，走 parse_colorway_code
        self.assertIsNone(parse_identifier("HZ0171S27-05"))
        self.assertIsNone(parse_identifier("AB-01"))

    def test_malformed_inputs_return_none(self) -> None:
        for value in (None, "", "  ", "ABC", "ABC-XY", "ABC-123"):
            self.assertIsNone(parse_identifier(value), value)


class ParseColorwayCodeTest(unittest.TestCase):
    """花色/SPU 编码是两段（款号-色号），独立于识别码解析。"""

    def test_two_segment_code_gives_color(self) -> None:
        parsed = parse_colorway_code("HZ0171S27-05")
        self.assertEqual(parsed["style_code"], "HZ0171S27")
        self.assertEqual(parsed["color_code"], "05")

    def test_color_name_is_not_color_code(self) -> None:
        parsed = parse_colorway_code("20-YP159-Baby Blue")
        self.assertEqual(parsed["style_code"], "20-YP159")
        self.assertIsNone(parsed["color_code"])

    def test_single_digit_color_is_padded(self) -> None:
        self.assertEqual(parse_colorway_code("HZ0171S27-4")["color_code"], "04")


class SqlFunctionParityTest(unittest.TestCase):
    """SQL 侧与 Python 侧规则一致性的结构守卫。"""

    def setUp(self) -> None:
        self.sql = (ROOT / "sql" / "109_fix_sku_identifier_parse.sql").read_text(
            encoding="utf-8"
        )

    def test_function_implements_both_splits(self) -> None:
        self.assertIn("CREATE OR REPLACE FUNCTION mdm.parse_sku_identifier", self.sql)
        # A) 左切
        self.assertIn("v_parts[2] ~ '^[0-9]{1,2}$'", self.sql)
        # B) 右切
        self.assertIn("v_parts[v_len - 1] ~ '^[0-9]{1,2}$'", self.sql)

    def test_assertion_covers_real_world_samples(self) -> None:
        for sample in ("20-YT001-20-XXL", "HZ0171S27-05-104-110", "HZS163-Grey-3T"):
            self.assertIn(sample, self.sql)

    def test_sync_uses_the_db_function(self) -> None:
        source = (SCRIPTS / "sync_lingxing_catalog.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(source.count("mdm.parse_sku_identifier"), 3)
        # 花色/SPU 编码走专用函数
        self.assertIn("mdm.parse_colorway_code(s.spu)", source)
        # 不得再退回按 split_part 手写色号/尺码
        self.assertNotIn(
            "THEN lpad(split_part(btrim(p.sku_identifier), '-', 2), 2, '0')", source
        )


if __name__ == "__main__":
    unittest.main()
