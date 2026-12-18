from __future__ import annotations

import sys
import unittest
from datetime import date, datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from publish_business_data import (  # noqa: E402
    POPULATE_SQL,
    STATUS_MODULES_SQL,
    publish_product_sales_inventory,
)


class _Cursor:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class _Connection:
    def __init__(self):
        self.sql = []

    def execute(self, sql):
        self.sql.append(sql)
        if 'max("销量统计日期")' in sql:
            return _Cursor((10, date(2026, 8, 20), datetime(2026, 8, 27, 15, 0)))
        if 'count(*) FROM "业务"."商品销售库存总览"' in sql:
            return _Cursor((10,))
        return _Cursor()


class PublishBusinessDataTest(unittest.TestCase):
    def test_query_uses_actual_inventory_age_buckets(self) -> None:
        self.assertIn("0-15天库龄", POPULATE_SQL)
        self.assertIn("91天以上库龄", POPULATE_SQL)
        self.assertIn("inv_age_331_to_365_days", POPULATE_SQL)

    def test_domestic_inventory_is_scoped_to_foshan_warehouse(self) -> None:
        self.assertIn("w.source_warehouse_id = 7386", POPULATE_SQL)
        self.assertNotIn("w.warehouse_type = 'local'", POPULATE_SQL)

    def test_domestic_inventory_uses_available_quantity(self) -> None:
        self.assertIn(
            "sum(COALESCE(f.product_valid_num, 0))::bigint AS total_qty",
            POPULATE_SQL,
        )

    def test_domestic_inventory_uses_available_quantity(self) -> None:
        self.assertIn("product_valid_num", POPULATE_SQL)
        self.assertIn("AS total_qty", POPULATE_SQL)

    def test_freshness_fields_have_distinct_meanings(self) -> None:
        self.assertIn("data_updated_at", POPULATE_SQL)
        self.assertIn("lingxing_inventory_daily", POPULATE_SQL)
        self.assertIn("lingxing_sales_daily", POPULATE_SQL)
        self.assertIn("销售日报", STATUS_MODULES_SQL)
        self.assertIn("FBA库存", STATUS_MODULES_SQL)

    def test_business_table_keeps_child_and_parent_asin_sets(self) -> None:
        self.assertIn('"子ASIN"', POPULATE_SQL)
        self.assertIn('"父ASIN"', POPULATE_SQL)
        self.assertIn("COALESCE(d.asin, '') AS child_asin", POPULATE_SQL)
        self.assertIn("GROUP BY d.store_id, d.product_sku_id, COALESCE(d.asin, '')", POPULATE_SQL)
        self.assertIn("'公司SKU共享'", POPULATE_SQL)

    def test_business_table_uses_child_asin_as_row_dimension(self) -> None:
        self.assertIn("k.child_asin", POPULATE_SQL)
        self.assertIn("fi.child_asin = k.child_asin", POPULATE_SQL)

    def test_business_table_publishes_synced_history_sales(self) -> None:
        self.assertIn("sales_history AS", POPULATE_SQL)
        self.assertIn("sum(COALESCE(d.units_sold, 0))::bigint AS historical_units", POPULATE_SQL)
        self.assertIn('COALESCE(sh.historical_units, 0)', POPULATE_SQL)


    def test_publish_stages_before_atomic_replace(self) -> None:
        connection = _Connection()
        result = publish_product_sales_inventory(connection)
        statements = "\n".join(connection.sql)
        self.assertLess(
            statements.index("CREATE TEMP TABLE"),
            statements.index('TRUNCATE TABLE "业务"."商品销售库存总览"'),
        )
        self.assertEqual(result["rows"], 10)
        self.assertEqual(result["sales_date"], date(2026, 8, 20))


if __name__ == "__main__":
    unittest.main()
