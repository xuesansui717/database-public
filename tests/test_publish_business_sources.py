"""中文业务层数据源守卫（2026-11-12）。

历史背景：`publish_business_data.py` 里曾有一个「商品运营日报」发布器
（`publish_product_operations_daily` + `DAILY_POPULATE_SQL`），读
`stg.lingxing_product_performance`（子ASIN 级流量）。该发布器在父ASIN业务报告上线后
就一直没被调用，是纯死代码，却让整张 710 MB 的 STG 表一直活着。
本测试锁住两条边界，防止再被"复活"：

1. 业务层不得再引用 `stg.lingxing_product_performance`（表已由迁移 098 退役）；
2. 父ASIN 业务报告必须读 `stg.lingxing_sales_traffic_parent`（父ASIN 级），
   不得把父级流量摊到子 ASIN。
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

import publish_business_data  # noqa: E402
import publish_parent_asin_operations_daily  # noqa: E402


class PublisherSourceGuardTest(unittest.TestCase):
    def test_business_layer_no_longer_reads_retired_table(self) -> None:
        source = (SCRIPTS / "publish_business_data.py").read_text(encoding="utf-8")
        self.assertNotIn("lingxing_product_performance", source)
        self.assertFalse(hasattr(publish_business_data, "publish_product_operations_daily"))

    def test_parent_asin_report_reads_parent_level_source(self) -> None:
        source = (SCRIPTS / "publish_parent_asin_operations_daily.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("stg.lingxing_sales_traffic_parent", source)
        self.assertIn("parent_asin", source)
        self.assertNotIn("lingxing_product_performance", source)

    def test_publish_entrypoint_uses_parent_asin_publisher(self) -> None:
        source = (SCRIPTS / "publish_business_data.py").read_text(encoding="utf-8")
        self.assertIn("publish_parent_asin_operations_daily", source)
        self.assertIn("publish_advertising_parent_asin_report", source)

    def test_retirement_migration_is_forward_only(self) -> None:
        sql = (ROOT / "sql" / "098_retire_stg_product_performance.sql").read_text(
            encoding="utf-8"
        )
        statements = "\n".join(
            line for line in sql.splitlines() if not line.strip().startswith("--")
        ).lower()
        self.assertIn("drop table if exists stg.lingxing_product_performance", statements)
        self.assertNotIn("truncate", statements)
        # ODS 原始层不得在本迁移里被删
        self.assertNotIn("delete from ods.source_api_raw", statements)


if __name__ == "__main__":
    unittest.main()
