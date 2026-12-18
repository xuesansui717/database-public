"""供应商维度同步的守卫测试（2026-11-12）。

历史问题：`dwd.dim_lingxing_supplier` 有 101 行，但联系人/电话/结算方式全空——
①3 个字段映射漏了；②`settlement_type_text` 与 API `settlement_method_text` 名字不一致；
③接口此后没有任何任务调用（最后 2026-09-10）。本测试锁住映射与敏感信息隔离。
"""
from __future__ import annotations

import re
import sys
import unittest
from datetime import date
from pathlib import Path
from decimal import Decimal


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_lingxing_supplier import (  # noqa: E402
    _decimal,
    _first,
    _payload_hash,
    _source_record_id,
)

MIGRATION = ROOT / "sql" / "103_supplier_dimension_fields.sql"
RULES = ROOT / "sql" / "104_supplier_quality_rules.sql"
SYNC = SCRIPTS / "sync_lingxing_supplier.py"


class FieldMappingTest(unittest.TestCase):
    def test_first_skips_empty_values(self) -> None:
        record = {"contact_person": "", "contact_number": "10000000000"}
        self.assertEqual(_first(record, "contact_person", "contact_number"), "10000000000")
        self.assertIsNone(_first(record, "missing", "contact_person"))

    def test_decimal_tolerates_blank_and_garbage(self) -> None:
        self.assertIsNone(_decimal(""))
        self.assertIsNone(_decimal(None))
        self.assertIsNone(_decimal("abc"))
        self.assertEqual(_decimal("0.00"), Decimal("0.00"))

    def test_source_record_id_requires_supplier_id(self) -> None:
        self.assertEqual(_source_record_id({"supplier_id": 6927}), "6927")
        with self.assertRaises(ValueError):
            _source_record_id({"supplier_name": "无ID"})

    def test_payload_hash_is_order_independent(self) -> None:
        self.assertEqual(
            _payload_hash({"a": 1, "b": 2}),
            _payload_hash({"b": 2, "a": 1}),
        )


class SanitisedFieldsTest(unittest.TestCase):
    """银行账户类字段不得出现在通用维度或机器人 FDW 视图里。"""

    def test_sensitive_columns_live_in_separate_table(self) -> None:
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS dwd.dim_lingxing_supplier_payment", sql)
        # 敏感列只出现在受限子表的建表语句里，不得加到通用维度
        for column in ("account_name", "open_bank", "bank_card_number"):
            dim_section = sql.split("CREATE TABLE IF NOT EXISTS dwd.dim_lingxing_supplier_payment")[0]
            self.assertNotIn(
                f"ADD COLUMN IF NOT EXISTS {column}", dim_section,
                f"{column} 不得进入通用供应商维度",
            )

    def test_no_ro_role_granted_on_payment_table(self) -> None:
        sql = MIGRATION.read_text(encoding="utf-8")
        for role in ("ro_metabase", "ro_ai", "ro_codex"):
            self.assertNotRegex(
                sql, rf"GRANT[^;]*ON dwd\.dim_lingxing_supplier_payment[^;]*TO[^;]*{role}",
                f"不得把敏感子表授予 {role}",
            )


class SyncWiringTest(unittest.TestCase):
    def test_settlement_maps_from_api_field(self) -> None:
        source = SYNC.read_text(encoding="utf-8")
        # settlement_type_text 的取值必须来自 API 的 settlement_method_text
        self.assertIn('settlement_type_text', source)
        self.assertIn('"settlement_method_text"', source)

    def test_three_previously_empty_fields_are_mapped(self) -> None:
        source = SYNC.read_text(encoding="utf-8")
        for api_field in ("contact_person", "contact_number", "address_full"):
            self.assertIn(f'"{api_field}"', source)

    def test_total_is_not_trusted_over_short_page(self) -> None:
        source = SYNC.read_text(encoding="utf-8")
        self.assertIn("len(records) < PAGE_SIZE", source)


class MdmSupplierMigrationTest(unittest.TestCase):
    """迁移 105/106：主数据进 mdm，dwd 侧降级为兼容视图。"""

    def setUp(self) -> None:
        self.mdm = (ROOT / "sql" / "105_mdm_supplier.sql").read_text(encoding="utf-8")
        self.view = (ROOT / "sql" / "106_dwd_supplier_to_view.sql").read_text(encoding="utf-8")

    def test_mdm_supplier_has_internal_id_and_source_key(self) -> None:
        self.assertIn("CREATE TABLE IF NOT EXISTS mdm.supplier", self.mdm)
        # 内部 ID 自增，来源 ID 单独一列（AGENTS §10.4）
        self.assertIn("supplier_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY", self.mdm)
        self.assertIn("source_supplier_id bigint NOT NULL", self.mdm)

    def test_xref_mapping_is_written(self) -> None:
        self.assertIn("INSERT INTO mdm.entity_xref", self.mdm)
        self.assertIn("'supplier', s.supplier_id", self.mdm)

    def test_bots_view_reads_mdm(self) -> None:
        self.assertIn("CREATE OR REPLACE VIEW supplier_ro.supplier_list", self.mdm)
        tail = self.mdm.split("CREATE OR REPLACE VIEW supplier_ro.supplier_list")[1]
        self.assertIn("FROM mdm.supplier", tail.split(";")[0])

    def test_old_dwd_tables_retired(self) -> None:
        self.assertIn("RENAME TO dim_lingxing_supplier_legacy", self.view)
        self.assertIn("CREATE VIEW dwd.dim_lingxing_supplier", self.view)
        self.assertIn("DROP TABLE IF EXISTS dwd.dim_lingxing_supplier_payment", self.view)
        self.assertIn("v_kind <> 'v'", self.view)

    def test_payment_table_never_granted_to_read_roles(self) -> None:
        for sql in (self.mdm, self.view):
            for role in ("ro_metabase", "ro_ai", "ro_codex"):
                self.assertNotRegex(
                    sql, rf"GRANT[^;]*ON mdm\.supplier_payment[^;]*TO[^;]*{role}"
                )


class QualityRuleMigrationTest(unittest.TestCase):
    def test_three_rules_for_supplier_job(self) -> None:
        sql = RULES.read_text(encoding="utf-8")
        keys = re.findall(r"'(supplier_[a-z_]+)'", sql)
        self.assertGreaterEqual(len(set(keys)), 3)
        self.assertIn("lingxing_supplier", sql)


class PurchaseSupplierWiringTest(unittest.TestCase):
    """编排守卫：供应商主数据必须随采购全量流水线刷新。

    背景：2026-11-13 之后 `sync_lingxing_supplier` 再没跑过，因为生产流水线
    走的是 `data_platform.run_purchase()`，而它只调采购六资源、不调供应商；
    结果 `mdm.supplier` 停在 105 家，11-27 起新供应商 50771 的采购单全部挂不上。
    """

    def _run_purchase(self, **kwargs):
        from contextlib import contextmanager
        from unittest.mock import patch

        import data_platform

        calls: list[str] = []

        @contextmanager
        def fake_lock(_name):
            yield

        def fake_async(name):
            async def runner(*_args, **_kwargs):
                calls.append(name)
                return {"rows_read": 0}

            return runner

        patches = [
            patch.object(data_platform, "task_lock", fake_lock),
            patch.object(data_platform, "record_quality", lambda *_a, **_k: None),
            patch.object(
                data_platform, "send_ops_notification", lambda *_a, **_k: None
            ),
        ]
        for attr in (
            "sync_suppliers",
            "sync_purchase_orders",
            "sync_purchase_plans",
            "sync_purchase_receipts",
            "sync_inbound_orders",
            "sync_purchase_qc",
            "sync_purchase_return",
        ):
            patches.append(patch.object(data_platform, attr, fake_async(attr)))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        data_platform.run_purchase(
            date(2026, 12, 10), date(2026, 12, 10), **kwargs
        )
        return calls

    def test_full_mode_refreshes_suppliers_before_orders(self) -> None:
        calls = self._run_purchase()
        self.assertIn("sync_suppliers", calls)
        self.assertLess(
            calls.index("sync_suppliers"),
            calls.index("sync_purchase_orders"),
            "供应商必须先于采购单刷新",
        )

    def test_high_frequency_orders_only_skips_suppliers(self) -> None:
        calls = self._run_purchase(orders_only=True)
        self.assertNotIn("sync_suppliers", calls)
        self.assertIn("sync_purchase_orders", calls)

    def test_bounded_sampling_skips_suppliers(self) -> None:
        calls = self._run_purchase(max_pages=1)
        self.assertNotIn("sync_suppliers", calls)


if __name__ == "__main__":
    unittest.main()
