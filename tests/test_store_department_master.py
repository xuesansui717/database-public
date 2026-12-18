"""店铺部门主数据与款号部门维度（迁移 143）。

业务口径（2026-11-26 确认）：
    FBA货件自带 store_id → 店铺 → 公司运营部门

锁住的边界：
1. 迁移只建对象 + 照抄既有常量，不做归属推断；
2. 已确认店铺必须有部门；已忽略/待确认不允许有部门（防止混进出口）；
3. 款号维度必须保留「主部门 + 兼营部门」，不能用单值部门替代店铺归属；
4. 同步脚本遇到未知状态必须报错，不能静默归到待确认。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SQL = ROOT / "sql"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import sync_store_departments as module  # noqa: E402


class MigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sql = (SQL / "143_store_department_master.sql").read_text(encoding="utf-8")

    def test_creates_both_dimensions(self) -> None:
        self.assertIn("CREATE TABLE IF NOT EXISTS mdm.store_department", self.sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS mdm.style_department", self.sql)

    def test_status_and_department_constraints(self) -> None:
        self.assertIn("store_department_status_check", self.sql)
        self.assertIn("'已确认', '待确认', '已忽略'", self.sql)
        self.assertIn("store_department_department_check", self.sql)
        self.assertIn("status <> '已确认' OR (department IS NOT NULL", self.sql)

    def test_style_department_keeps_secondary(self) -> None:
        """款号跨部门必须能表达，不能只有一个部门列。"""
        self.assertIn("main_department", self.sql)
        self.assertIn("secondary_departments", self.sql)
        self.assertIn("department_count", self.sql)

    def test_ignored_stores_have_reason(self) -> None:
        """已忽略 / 待确认店铺必须写清依据，禁止无依据忽略。"""
        ignored = re.findall(r"\(\s*'[^']+',\s*NULL,\s*'(已忽略|待确认)',\s*'([^']+)'", self.sql)
        self.assertGreaterEqual(len(ignored), 15)
        for status, note in ignored:
            self.assertTrue(note.strip(), f"{status} 缺少备注依据")

    def test_initial_department_values_match_code_constant(self) -> None:
        """初始值必须照抄代码常量，不做推断。"""
        from sync_feishu_business_inventory_by_department import STORE_TO_DEPARTMENT

        pairs = re.findall(
            r"\('([^']+)', '([^']+)', '已确认'", self.sql
        )
        self.assertEqual(len(pairs), len(STORE_TO_DEPARTMENT))
        for store, department in pairs:
            self.assertEqual(STORE_TO_DEPARTMENT[store], department, store)


class SyncScriptTest(unittest.TestCase):
    def test_config_points_to_ledger_base(self) -> None:
        self.assertEqual(module.STORE_TABLE_ID, "tblfbbdaebbaf90c")
        self.assertEqual(module.STYLE_TABLE_ID, "tblf0f0c972401d0")

    def test_rejects_unknown_status(self) -> None:
        self.assertEqual(module.VALID_STATUSES, ("已确认", "待确认", "已忽略"))
        source = (SCRIPTS / "sync_store_departments.py").read_text(encoding="utf-8")
        self.assertIn("非法状态", source)

    def test_unassigned_stores_do_not_get_department(self) -> None:
        """待确认/已忽略一律置空部门，避免混进部门出口。"""
        source = (SCRIPTS / "sync_store_departments.py").read_text(encoding="utf-8")
        self.assertIn(
            "r[\"department\"] if r[\"status\"] == \"已确认\" else None", source
        )

    def test_style_fallback_uses_store_then_department(self) -> None:
        """款号兜底也必须走 店铺 → 部门，不得从 MSKU 猜店铺。"""
        query = module.STYLE_FALLBACK_QUERY
        self.assertIn("JOIN mdm.store AS s ON s.store_id = cl.store_id", query)
        self.assertIn("sd.store_name = s.store_name", query)
        self.assertIn("units_sold", query)
        self.assertNotIn("seller_sku", query)


if __name__ == "__main__":
    unittest.main()
