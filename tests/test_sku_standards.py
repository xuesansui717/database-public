"""SKU 三要素标准规则的回归测试（2026-11-18）。

锁定三件事：
  1. 尺码归一规则（8Y→08Y、3T→03T、2XL 不变、0XL 不猜）
  2. 假款号判定（纯数字 / 平台前缀 / 工厂码 / 超短）
  3. 识别码解析与数据库函数 mdm.parse_sku_identifier() 同规则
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

import sku_standards as std  # noqa: E402


class NormalizeSizeCodeTest(unittest.TestCase):
    def test_pads_single_digit_age_codes(self) -> None:
        for raw, expected in (("8Y", "08Y"), ("7Y", "07Y"), ("3T", "03T"), ("6M", "06M")):
            normalized, status = std.normalize_size_code(raw)
            self.assertEqual(normalized, expected, raw)
            self.assertEqual(status, std.SIZE_PADDED, raw)

    def test_keeps_big_adult_sizes(self) -> None:
        for raw in ("2XL", "3XL", "4XL", "XXXL", "XS", "S", "M", "L"):
            normalized, status = std.normalize_size_code(raw)
            self.assertEqual(normalized, raw, raw)
            self.assertIn(status, (std.SIZE_NORMALIZED, std.SIZE_UNKNOWN), raw)

    def test_already_padded_stays(self) -> None:
        for raw in ("08Y", "10Y", "18Y", "12W", "110"):
            normalized, status = std.normalize_size_code(raw)
            self.assertEqual(normalized, raw, raw)
            self.assertEqual(status, std.SIZE_NORMALIZED, raw)

    def test_unresolved_codes_are_not_guessed(self) -> None:
        for raw in ("0XL", "00L", "00M", "00S", "18-24Months"):
            normalized, status = std.normalize_size_code(raw)
            self.assertIsNone(normalized, raw)
            self.assertEqual(status, std.SIZE_UNRESOLVED, raw)

    def test_none_and_blank(self) -> None:
        self.assertEqual(std.normalize_size_code(None), (None, std.SIZE_UNKNOWN))
        self.assertEqual(std.normalize_size_code("  "), (None, std.SIZE_UNKNOWN))

    def test_dictionary_membership(self) -> None:
        normalized, status = std.normalize_size_code("110", {"110"})
        self.assertEqual((normalized, status), ("110", std.SIZE_NORMALIZED))


class FakeStyleTest(unittest.TestCase):
    def test_real_styles_pass(self) -> None:
        for code in ("EQ007", "AL001", "YD151", "HZ0171S27", "YSS009"):
            self.assertIsNone(std.is_fake_style(code), code)

    def test_numeric_id_needs_evidence(self) -> None:
        # 纯数字只看形态不足以判定，必须补「名下有无自己命名 SKU」的证据
        self.assertEqual(std.is_fake_style("3202"), "numeric_id_unverified")

    def test_numeric_style_with_own_named_skus_is_valid(self) -> None:
        # 业务 2026-11-18 确认：2021/9001/2039 是正常款号（名下 100% 自己命名）
        for code in ("2021", "9001", "2039"):
            self.assertIsNone(std.is_fake_style(code, has_own_named_sku=True), code)

    def test_numeric_shell_is_fake(self) -> None:
        # 3186 挂 117 个 SKU 却没有一个以自己命名 → 数字 id 被当款号
        self.assertEqual(std.is_fake_style("3186", has_own_named_sku=False), "numeric_id")

    def test_platform_prefix_is_fake(self) -> None:
        for code in ("20", "90", "DH", "MJT", "YZ", "CD"):
            self.assertEqual(std.is_fake_style(code), "platform_prefix", code)

    def test_factory_code_is_fake(self) -> None:
        for code in ("GZ27", "GZ111", "GZY001"):
            self.assertEqual(std.is_fake_style(code), "factory_code", code)

    def test_short_and_empty(self) -> None:
        self.assertEqual(std.is_fake_style("AB"), "too_short")
        self.assertEqual(std.is_fake_style(""), "empty")
        self.assertEqual(std.is_fake_style(None), "empty")


class SplitIdentifierTest(unittest.TestCase):
    def test_left_cut(self) -> None:
        parsed = std.split_identifier("HZ0171S27-05-16Y")
        self.assertEqual(parsed["factory_code"], "HZ0171S27")
        self.assertEqual(parsed["color_code"], "05")
        self.assertEqual(parsed["size_code"], "16Y")

    def test_single_digit_color_is_padded(self) -> None:
        self.assertEqual(std.split_identifier("YSS009-4-12Y")["color_code"], "04")

    def test_factory_code_with_hyphen_uses_right_cut(self) -> None:
        # 工厂码本身含连字符时右切（迁移 109 的规则）
        parsed = std.split_identifier("20-YT001-20-XXL")
        self.assertEqual(parsed["factory_code"], "20-YT001")
        self.assertEqual(parsed["color_code"], "20")
        self.assertEqual(parsed["size_code"], "XXL")

    def test_color_name_is_not_guessed(self) -> None:
        parsed = std.split_identifier("2065D-Apricot-L")
        self.assertIsNone(parsed["color_code"])
        self.assertEqual(parsed["size_code"], "L")

    def test_too_short(self) -> None:
        self.assertEqual(std.split_identifier("AB-01")["color_code"], None)

    def test_underscore_separator_is_normalized(self) -> None:
        # 全库 542 条这种写法（实测替换后 100% 可解析、零撞车）
        parsed = std.split_identifier("YSS002-21_12W")
        self.assertEqual(parsed["factory_code"], "YSS002")
        self.assertEqual(parsed["color_code"], "21")
        self.assertEqual(parsed["size_code"], "12W")
        parsed = std.split_identifier("YSS012-1_L")
        self.assertEqual(parsed["color_code"], "01")
        self.assertEqual(parsed["size_code"], "L")

    def test_glued_color_and_size(self) -> None:
        # `YD140-19XL` = 工厂码 + 色号 19 + 尺码 XL（漏了分隔符）
        parsed = std.split_identifier("YD140-19XL")
        self.assertEqual(parsed["factory_code"], "YD140")
        self.assertEqual(parsed["color_code"], "19")
        self.assertEqual(parsed["size_code"], "XL")

    def test_missing_color_is_not_guessed(self) -> None:
        # `GZ100-100` 只有「工厂码-尺码」，色号缺，不得猜
        parsed = std.split_identifier("GZ100-100")
        self.assertIsNone(parsed["color_code"])
        self.assertIsNone(parsed["size_code"])


class ValidateIdentifierTest(unittest.TestCase):
    def test_valid(self) -> None:
        self.assertEqual(std.validate_identifier("HZ0171S27-05-16Y"), [])

    def test_missing(self) -> None:
        self.assertEqual(std.validate_identifier(None), ["identifier_missing"])

    def test_too_short(self) -> None:
        self.assertEqual(std.validate_identifier("AB-01"), ["identifier_too_short"])

    def test_color_name(self) -> None:
        self.assertIn("color_not_numeric", std.validate_identifier("2065D-Apricot-L"))

    def test_underscore_is_hint_not_error(self) -> None:
        problems = std.validate_identifier("YSS012-1_L")
        self.assertEqual(problems, ["identifier_needs_normalize"])

    def test_glued_is_hint_not_error(self) -> None:
        self.assertEqual(
            std.validate_identifier("YD140-19XL"), ["identifier_needs_normalize"]
        )


class ValidateNewSkuTest(unittest.TestCase):
    def test_clean_sku_passes(self) -> None:
        self.assertEqual(
            std.validate_new_sku(identifier="EQ007-01-140", style_code="EQ007"),
            [],
        )

    def test_fake_style_is_flagged(self) -> None:
        problems = std.validate_new_sku(identifier="20-YD151-11-L", style_code="20")
        self.assertIn("fake_style:platform_prefix", problems)

    def test_numeric_style_is_hint_not_error(self) -> None:
        # 新 SKU 用数字款号只提示复核，不当作错误（2021 这类是有效款号）
        problems = std.validate_new_sku(identifier="BL814-1-120", style_code="3202")
        self.assertIn("numeric_style_needs_review", problems)
        self.assertNotIn("fake_style:numeric_id", problems)

    def test_padding_is_flagged_as_hint_not_error(self) -> None:
        problems = std.validate_new_sku(identifier="EQ007-01-8Y", style_code="EQ007")
        self.assertEqual(problems, ["size_needs_padding:8Y->08Y"])

    def test_unresolved_size_flagged(self) -> None:
        problems = std.validate_new_sku(identifier="EQ007-01-0XL", style_code="EQ007")
        self.assertIn("size_undefined:0XL", problems)

    def test_duplicate_identifier_flagged(self) -> None:
        problems = std.validate_new_sku(
            identifier="EQ007-01-140",
            style_code="EQ007",
            existing_identifiers={"EQ007-01-140"},
        )
        self.assertIn("identifier_duplicated", problems)


if __name__ == "__main__":
    unittest.main()
