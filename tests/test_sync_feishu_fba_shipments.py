"""FBA发货飞书在线表的写入约束（2026-11-19）。

这张表和库存/父ASIN那种「整表覆盖」出口不同：`物流方式` 是人工下拉列。
本测试锁住三条不能退让的边界，避免以后被"顺手改成全量覆盖"：

1. 人工列 `物流方式` 不出现在任何写 payload 的列里（只补下拉，不写值）；
2. 按固定店铺归属拆到五本部门工作簿；行身份是 `运营部门 + 创建日期 + 发货单号 + MSKU`；
3. 读取飞书表必须分页（`+cells-get` 会在约 2300 行处截断并置 has_more）。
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

import sync_feishu_fba_shipments as module  # noqa: E402


class ManualColumnGuardTest(unittest.TestCase):
    def test_manual_column_is_declared(self) -> None:
        self.assertEqual(module.MANUAL_COLUMNS, {"物流方式"})
        self.assertIn("物流方式", module.COLUMNS)
        self.assertEqual(
            module.COLUMNS,
            (
                "月份", "运营部门", "店铺", "创建日期", "发货单号", "MSKU",
                "SKU", "款号", "实际发货量", "运营", "运营来源",
                "物流方式", "物流方式来源",
            ),
        )
        self.assertEqual(
            module.DERIVED_COLUMNS,
            ("月份", "运营部门", "店铺", "发货单号", "SKU", "款号", "运营来源"),
        )
        self.assertEqual(
            module.ROW_KEY_COLUMNS, ("创建日期", "发货单号", "MSKU")
        )

    def test_derived_columns_are_not_manual(self) -> None:
        """派生列由脚本维护，不能混进人工列集合。"""
        self.assertFalse(set(module.DERIVED_COLUMNS) & module.MANUAL_COLUMNS)
        self.assertNotIn("物流方式", module.DERIVED_COLUMNS)
        self.assertEqual(
            module.DROPDOWN_OPTIONS, ["快递", "空运", "快船", "慢船", "AGL"]
        )




    def test_update_payload_never_includes_manual_column(self) -> None:
        """已有行只更新发货量/运营，payload 的列里绝不能出现物流方式。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn('columns=["实际发货量", "运营"]', source)
        # 追加新行时物流方式只能用“自动判定值或空串”，绝不能写成人工默认值
        self.assertIn('"物流方式": row.get("自动物流方式") or ""', source)

    def test_dropdown_helpspace_range(self) -> None:
        self.assertEqual(module.SHEET_NAME, "FBA发货")
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn('"+dropdown-set"', source)
        self.assertIn("_col('物流方式')", source)

    def test_bulk_fill_preserves_existing_manual_values(self) -> None:
        """首次回填用整列分块写，但没有命中的行必须保留单元格当前值。

        2026-11-26 实测回归：旧实现拿开头读到的 existing 回写未命中行，
        会把同一块里前面刚写入的原因/判定值覆盖成空串（一部 208 行原因丢失）。
        """
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("live_method = _text_value(live_row[0])", source)
        self.assertIn("live_source = _text_value(live_row[1])", source)
        self.assertIn('method = live_method or current.get("物流方式", "")', source)
        self.assertIn('source = live_source or current.get(SOURCE_COLUMN, "")', source)
        self.assertIn("fill_by_row", source)

    def test_header_compare_ignores_case_and_space(self) -> None:
        """业务手工加的 `sku` 列必须被认成 `SKU`，否则整步会失败。"""
        self.assertEqual(
            module._present_columns([
                "月份", "运营部门", "店铺", "创建日期", "发货单号", "MSKU",
                "SKU", "款号", "实际发货量", "运营", "运营来源",
                "物流方式", "物流方式来源",
            ]),
            13,
        )
        self.assertEqual(
            module._present_columns(["月份", "运营部门", "店铺"]),
            3,
        )
        self.assertEqual(module._present_columns(["其它", "列"]), 0)

    def test_header_case_rewrite_runs_before_early_return(self) -> None:
        """全部列都在但大小写不一致时也必须修正（五部实测的回归）。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        body = source.split("def _upgrade_header", 1)[1].split("def _validate_header", 1)[0]
        rewrite_at = body.index("rewritten = [")
        early_return_at = body.index("if present == len(COLUMNS):")
        self.assertLess(rewrite_at, early_return_at)

    def test_auto_method_uses_tracking_table(self) -> None:
        """物流方式改用物流跟踪表三字段判定，不再按关键词猜。"""
        self.assertEqual(
            module.derive_logistics_method("AGL", "海运", ""),
            ("AGL", module.SOURCE_TRACKING),
        )
        self.assertEqual(
            module.derive_logistics_method("长河", "海运", "卡派"),
            ("慢船", module.SOURCE_TRACKING),
        )
        self.assertEqual(
            module.derive_logistics_method("方拓", "海运", "快递"),
            ("快船", module.SOURCE_TRACKING),
        )
        self.assertIsNone(module.derive_logistics_method("万邦", "", ""))

    def test_query_reads_tracking_lookup(self) -> None:
        """SQL 必须按 FBA 号取物流跟踪三字段，且不能再依赖旧文本字段。"""
        self.assertIn("meta.logistics_tracking_lookup", module.QUERY)
        self.assertIn("tracking_carrier", module.QUERY)
        self.assertIn("tracking_channel_type", module.QUERY)
        self.assertIn("tracking_delivery_mode", module.QUERY)
        self.assertNotIn("service_channel", module.QUERY)

    def test_legacy_auto_values_are_reclassified(self) -> None:
        """旧关键词规则写的自动值要按新规则纠正；人工值不覆盖。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("is_legacy_auto = current_source in LEGACY_AUTO_SOURCES", source)
        self.assertIn("is_current_auto = current_source in AUTO_SOURCES", source)
        self.assertIn("should_refresh_auto", source)
        self.assertNotIn('current_source != SOURCE_TRACKING', source)

    def test_multi_shipment_uses_quantity_majority(self) -> None:
        """一个表行合并多票时，按发货量占比最高者胜出（业务 2026-11-24）。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn('"方式": {derived[0]: int(quantity or 0)}', source)
        self.assertIn('row["方式"][value] = row["方式"].get(value, 0) + int(quantity or 0)', source)
        self.assertIn("top = max(weights.values())", source)
        self.assertIn("winners = [m for m, weight in weights.items() if weight == top]", source)

    def test_tie_leaves_method_empty(self) -> None:
        """占比相同时不能靠任意规则猜，必须留空。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("if len(winners) == 1:", source)

    def test_multi_method_text_keeps_all(self) -> None:
        """一条文本命中多个方式时全部保留（业务：这种给两个）。"""
        from logistics_method_rules import classify_text_only

        self.assertEqual(classify_text_only("1124-3 EQ0072/73/139 慢船 AGL 2件"), "AGL、慢船")
        self.assertEqual(classify_text_only("3号店-AGL-快船"), "AGL、快船")
        self.assertEqual(classify_text_only("ZQ-MJT-2026.10.8慢船"), "慢船")
        self.assertEqual(classify_text_only("FBA STA (11/20/2026 07:41)-HIA1"), "")
        # 两级：跟踪表优先，判不出才走文本
        self.assertEqual(
            module.derive_logistics_method("AGL", "海运", ""),
            ("AGL", module.SOURCE_TRACKING),
        )
        self.assertEqual(
            module.derive_logistics_method("", "", "", "1124-3 慢船 AGL 2件"),
            ("AGL、慢船", module.SOURCE_TEXT),
        )

    def test_column_positions_follow_columns_order(self) -> None:
        """列号必须按 COLUMNS 动态推导，不能硬编码（列顺序已重排）。"""
        self.assertEqual(module._col("月份"), "A")
        self.assertEqual(module._col("运营部门"), "B")
        self.assertEqual(module._col("运营"), "J")
        self.assertEqual(module._col("运营来源"), "K")
        self.assertEqual(module._col("物流方式"), "L")
        self.assertEqual(module._col("物流方式来源"), "M")
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        for hardcoded in ('f"C{', 'f"D{', 'f"F{'):
            self.assertNotIn(hardcoded, source)

    def test_sparse_derived_columns_are_split_into_real_ranges(self) -> None:
        self.assertEqual(
            module._contiguous_column_groups(module.DERIVED_COLUMNS),
            [
                ["月份", "运营部门", "店铺"],
                ["发货单号"],
                ["SKU", "款号"],
                ["运营来源"],
            ],
        )
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertNotIn("len(COLUMNS) - len(columns)", source)
        self.assertIn("_write_sparse_block", source)

    def test_manual_method_requires_valid_option_and_empty_source(self) -> None:
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("method in DROPDOWN_OPTIONS and not source", source)
        self.assertTrue(module._valid_logistics_method("AGL、慢船"))
        self.assertFalse(module._valid_logistics_method("KY037-13-10Y"))

    def test_operator_merges_style_and_listing_allows_multiple(self) -> None:
        """运营列=该款全部当前负责人（款号多人则全部写入，2026-11-30 口径）。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("style_owner AS", module.QUERY)
        self.assertIn("style_operator_name", module.QUERY)
        self.assertIn('operator = _preferred_operator([listing_operator, style_operator])', source)
        self.assertIn('"款号负责人" if style_operator', source)
        self.assertIn('"Listing负责人"', source)
        self.assertIn('"空-该款未配负责人"', source)
        self.assertIn(module.OPERATOR_SOURCE_COLUMN, module.COLUMNS)
        # 多人用顿号拼接，不取唯一
        self.assertEqual(
            module._preferred_operator(["区丽欢、员工壬", "员工壬"]),
            "区丽欢、员工壬",
        )
        # Listing 与款号并集去重
        self.assertEqual(
            module._preferred_operator(["员工壬", "陈婵芳、员工壬"]),
            "员工壬、陈婵芳",
        )

    def test_empty_method_writes_reason_into_source_column(self) -> None:
        """判不出的行必须把原因写进来源列，不能留两个空格让人猜。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn('EMPTY_REASON_PREFIX = "空-"', source)
        for reason in (
            "空-物流跟踪表未登记",
            "空-物流跟踪表字段不全",
            "空-无匹配规则",
        ):
            self.assertIn(reason, source)
        self.assertIn('source = "空-多渠道并列（"', source)
        # 增量路径必须写/纠正原因，且原因行后来能判出时要替换成判定值
        self.assertIn("should_write_reason", source)
        self.assertIn("should_replace_reason", source)


class RowIdentityTest(unittest.TestCase):
    def test_departments_come_from_master_data(self) -> None:
        """部门必须来自 mdm.store_department，不能再回退到代码常量。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("def load_store_departments", source)
        self.assertIn("mdm.store_department", source)
        self.assertIn("def list_company_departments", source)
        self.assertNotIn("STORE_TO_DEPARTMENT", source)
        self.assertNotIn("UNASSIGNED_STORES", source)

    def test_master_data_missing_raises(self) -> None:
        """主数据缺表/为空时必须报错，不得静默回退。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("143_store_department_master.sql", source)
        self.assertIn("主数据未登记的店铺", source)
        self.assertIn("mdm.store_department 为空", source)

    def test_query_keeps_store_for_department_routing(self) -> None:
        self.assertIn("f.store_id", module.QUERY)
        self.assertIn("s.store_name", module.QUERY)
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        # 店铺取自货件事实，不从 MSKU 反推（MSKU 跨店铺重名 28,649 个）
        self.assertIn("JOIN mdm.store AS s", module.QUERY)
        self.assertIn("ON s.store_id = f.store_id", module.QUERY)

    def test_query_avoids_correlated_subqueries_in_group_by(self) -> None:
        """物流跟踪三字段必须用 LEFT JOIN，不能写成 GROUP BY 里的关联子查询。

        2026-11-26 实测：旧写法把 3 个标量子查询当分组键，14 天窗口需 109 秒、
        30 天直接超时、365 天回溯不可用；改为 LEFT JOIN + 独立 sku_dim 后
        14 天 0.76s（约 143 倍），365 天 16.9s，输出逐行不变。
        """
        query = module.QUERY
        self.assertIn("LEFT JOIN meta.logistics_tracking_lookup AS ltl", query)
        self.assertIn("ltl.carrier AS tracking_carrier", query)
        self.assertNotIn("(SELECT ltl.carrier", query)
        self.assertNotIn("(SELECT ltl.channel_type", query)
        self.assertNotIn("(SELECT ltl.delivery_mode", query)
        self.assertIn("shipment_min AS", query)
        self.assertNotIn("SELECT min(f2.fba_shipment_id)", query)

    def test_row_identity_includes_shipment_sn(self) -> None:
        row = {"创建日期": "2026-11-11", "发货单号": "SP261110001", "MSKU": "M1"}
        self.assertEqual(
            module._row_key(row), ("2026-11-11", "SP261110001", "M1")
        )
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("r.shipment_sns, r.msku", module.QUERY)
        self.assertIn("key = (department, str(created_date), shipment_sn, str(msku))", source)

    def test_preview_csv_follows_columns_order(self) -> None:
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("preview.get(column) or \"\" for column in COLUMNS", source)

    def test_read_is_paginated(self) -> None:
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("READ_CHUNK_ROWS = 1000", source)
        self.assertIn("has_more", source)

    def test_quantity_uses_local_shipped(self) -> None:
        """实际发货量取「本地已发货量」，不是申报量。"""
        source = (SCRIPTS / "sync_feishu_fba_shipments.py").read_text(encoding="utf-8")
        self.assertIn("quantity_shipped_local", source)

    def test_cancelled_shipments_excluded(self) -> None:
        self.assertIn("CANCELLED", module.DEFAULT_EXCLUDED_STATUSES)
        self.assertIn("DELETE", module.DEFAULT_EXCLUDED_STATUSES)

    def test_operator_preferred_dedup(self) -> None:
        self.assertEqual(
            module._preferred_operator(["员工十、员工九", "员工十"]), "员工九、员工十"
        )
        self.assertEqual(module._preferred_operator([]), "")

    def test_number_compare_handles_text(self) -> None:
        self.assertTrue(module._same_number(10, "10"))
        self.assertTrue(module._same_number(10, "10.00"))
        self.assertFalse(module._same_number(10, "11"))
        self.assertTrue(module._same_number(0, ""))

    def test_contiguous_runs(self) -> None:
        runs = module._contiguous_runs([(2, 1, "a"), (3, 2, "b"), (7, 3, "c")])
        self.assertEqual([[item[0] for item in run] for run in runs], [[2, 3], [7]])


if __name__ == "__main__":
    unittest.main()
