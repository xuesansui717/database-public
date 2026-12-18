"""历史存量 SKU 冻结（legacy_sku_grandfathered）回归测试。

背景（2026-11-09 发现）：2026-08-24 冻结日之前建档、又不符合新编码规范的产品
SKU 只靠 `mdm.product_sku.attributes` 上的标记判定"历史存量"。实际库里
35k+ 个存量 SKU 没有标记，于是每天商品同步都会把它们的 `sku_format_invalid`
异常重新打开（当时 42,308 行 open），既刷告警又产生巨大写放大。
现在改为"属性标记 OR 建档时间早于冻结日"双重判定，并由同步补标记。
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


class LegacySkuGrandfatherTest(unittest.TestCase):
    def test_freeze_date_is_documented_value(self) -> None:
        self.assertEqual(catalog.LEGACY_SKU_FREEZE_DATE, "2026-08-24")
        self.assertEqual(catalog.LEGACY_SKU_FREEZE_DATE_SQL, "DATE '2026-08-24'")

    def test_exception_insert_skips_grandfathered_and_pre_cutoff_skus(self) -> None:
        sql = catalog.SKU_FORMAT_EXCEPTION_INSERT_SQL
        self.assertIn("legacy_sku_grandfathered", sql)
        self.assertIn("ps.created_at < DATE '2026-08-24'", sql)
        # 必须是 OR 关系：属性标记丢失时建档时间仍能兜住
        self.assertIn("OR ps.created_at", sql)
        self.assertIn("NOT EXISTS", sql)
        # 2026-11-13 起判定依据改为识别码，不再用 SKU 正则
        self.assertIn("sku_identifier", sql)
        self.assertNotIn("^[A-Z]{2}[0-9]{3}[A-Z][0-9]{2}-[0-9]{2}-", sql)

    def test_exception_resolve_closes_pre_cutoff_skus(self) -> None:
        sql = catalog.SKU_FORMAT_EXCEPTION_RESOLVE_SQL
        self.assertIn("SET status = 'resolved'", sql)
        self.assertIn("ps.created_at < DATE '2026-08-24'", sql)

    def test_mark_statement_is_idempotent_and_single_braced(self) -> None:
        sql = catalog.LEGACY_SKU_GRANDFATHER_MARK_SQL
        self.assertIn("'{\"legacy_sku_grandfathered\": true}'::jsonb", sql)
        self.assertNotIn("{{", sql)
        self.assertNotIn("}}", sql)
        # 只补未标记的行：跑过一次后不再命中
        self.assertIn("NOT COALESCE((ps.attributes ->> 'legacy_sku_grandfathered')::boolean, false)", sql)
        self.assertIn("ps.created_at < DATE '2026-08-24'", sql)

    def test_legacy_sku_parser_still_works_for_old_style_codes(self) -> None:
        # 老式 SKU 解析保留给旧报表；识别码解析才是新入口
        self.assertIsNotNone(catalog.parse_business_sku("KY041S26-01-03T"))
        self.assertIsNone(catalog.parse_business_sku("EQ022-Khaki-80"))


    def test_size_code_rule_is_retired_but_resolve_kept(self) -> None:
        # 尺码字典校验已停用（识别码里有 4,751 种尺码写法，开了全是噪音），
        # 但必须保留"关闭历史异常"的语句，否则旧 size_code_unknown 永远挂着。
        self.assertFalse(hasattr(catalog, "SIZE_CODE_EXCEPTION_INSERT_SQL"))
        resolve = catalog.SIZE_CODE_EXCEPTION_RESOLVE_SQL
        self.assertIn("SET status = 'resolved'", resolve)
        self.assertIn("size_code_unknown", resolve)


if __name__ == "__main__":
    unittest.main()
