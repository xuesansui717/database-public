from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from sync_style_price_comparison import (  # noqa: E402
    BASE_IDENTITY,
    T1_FIELDS,
    assert_target_schema,
    build_style_rows,
    diff_row,
    normalize_style,
    parse_price,
    summarize_purchase,
)
import sync_style_price_comparison as style_sync  # noqa: E402


class LarkIdentityTest(unittest.TestCase):
    def test_default_identity_is_bot(self) -> None:
        self.assertEqual(BASE_IDENTITY, "bot")


class ParsePriceTest(unittest.TestCase):
    def test_single_number(self) -> None:
        self.assertEqual(parse_price("47.5左右"), 47.5)
        self.assertEqual(parse_price("$19.99"), 19.99)
        self.assertEqual(parse_price("23"), 23.0)

    def test_range_uses_midpoint(self) -> None:
        self.assertEqual(parse_price("40-45"), 42.5)
        self.assertEqual(parse_price("30-39.99美金"), 34.995)
        self.assertEqual(parse_price("50～60"), 55.0)

    def test_multi_value_uses_first_number(self) -> None:
        text = "小码组：净色：47.5、整件印花：47.5\n大码组：净色：56.9、整件印花：57.4"
        self.assertEqual(parse_price(text), 47.5)
        self.assertEqual(parse_price("25左右（含发带2.5/个）"), 25.0)
        self.assertEqual(parse_price("S-49；16W-54左右"), 49.0)

    def test_non_numeric_returns_none(self) -> None:
        self.assertIsNone(parse_price("与原价格一致"))
        self.assertIsNone(parse_price(""))
        self.assertIsNone(parse_price(None))


class NormalizeStyleTest(unittest.TestCase):
    def test_trim_upper_and_fullwidth(self) -> None:
        self.assertEqual(normalize_style(" yss622 "), "YSS622")
        self.assertEqual(normalize_style("ＹＳＳ６２２"), "YSS622")

    def test_list_cell(self) -> None:
        self.assertEqual(normalize_style(["ys", "s622"]), "YSS622")


class SummarizePurchaseTest(unittest.TestCase):
    def test_first_last_weighted_and_sku_union(self) -> None:
        details = [
            {
                "style_code": "A1", "order_sn": "PO2", "effective_time": datetime(2025, 2, 1),
                "order_time": datetime(2025, 2, 1), "supplier_name": "S2", "status_text": "已完成",
                "skus": ["s2", "s3"], "quantity": 50, "amount": 600,
                "weighted_price": 12, "min_price": 12, "max_price": 12,
            },
            {
                "style_code": "A1", "order_sn": "PO1", "effective_time": datetime(2025, 1, 1),
                "order_time": datetime(2025, 1, 1), "supplier_name": "S1", "status_text": "已完成",
                "skus": ["s1", "s2"], "quantity": 100, "amount": 1000,
                "weighted_price": 10, "min_price": 9, "max_price": 11,
            },
        ]
        summary = summarize_purchase(details)["A1"]
        self.assertEqual(summary["order_count"], 2)
        self.assertEqual(summary["sku_count"], 3)
        self.assertEqual(summary["quantity"], 150)
        self.assertEqual(summary["weighted_avg"], 10.6667)
        self.assertEqual(summary["first_price"], 10)
        self.assertEqual(summary["last_price"], 12)
        self.assertEqual(summary["min_price"], 9)
        self.assertEqual(summary["max_price"], 12)
        self.assertEqual(summary["first_order_date"], "2025-01-01 00:00:00")
        self.assertEqual(summary["last_order_date"], "2025-02-01 00:00:00")

    def test_null_time_sorts_last(self) -> None:
        details = [
            {"style_code": "A1", "order_sn": "PO1", "effective_time": None, "skus": [],
             "quantity": 1, "amount": 10, "weighted_price": 10, "min_price": 10, "max_price": 10},
            {"style_code": "A1", "order_sn": "PO2", "effective_time": datetime(2025, 1, 1), "skus": [],
             "quantity": 1, "amount": 20, "weighted_price": 20, "min_price": 20, "max_price": 20},
        ]
        summary = summarize_purchase(details)["A1"]
        self.assertEqual(summary["first_price"], 20)
        self.assertEqual(summary["last_price"], 10)


class BuildStyleRowsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.xp_rows = [
            {
                "款号": "A1", "产品类型": "26SS女装", "品类": ["女装"], "二级类目": ["泳衣"],
                "细分品类": ["连体泳衣"], "提报日期": "2026-01-15T00:00:00.000+08:00",
                "选品完成日期": "2026-01-20T00:00:00.000+08:00",
                "预估成本（人民币）": "40-45",
                "采购预估价（±10%浮动）": "小码组：净色：47.5、整件印花：47.5",
                "建议售价（美金）": "30-39.99美金",
            }
        ]
        self.db_rows = [
            {
                "款号": "A1", "头版核价（预估价）": None, "供应商报价": "56.04",
                "采购核价金额": "47.5", "最终价格": "小码组：49元\n大码组：58元",
                "审版通过日期": None, "运营下采购单日期": "2026-05-15T00:00:00.000+08:00",
            },
            {
                "款号": "A1", "头版核价（预估价）": None, "供应商报价": None,
                "采购核价金额": None, "最终价格": None,
                "审版通过日期": None, "运营下采购单日期": None,
            },
        ]
        self.tg_rows = [
            {"退改款号": "A1", "复核成本": "与原价格一致", "成本情况": ["无变化"]},
        ]
        self.purchase_summary = {
            "A1": {
                "order_count": 2, "sku_count": 3, "quantity": 150,
                "weighted_avg": 55.0, "min_price": 54.0, "max_price": 58.0,
                "first_price": 54.0, "last_price": 58.0,
                "first_order_date": "2025-12-01 00:00:00",
                "last_order_date": "2026-06-01 00:00:00",
            }
        }

    def test_merge_status_and_derived_values(self) -> None:
        rows = dict(build_style_rows(
            self.xp_rows, self.db_rows, self.tg_rows, self.purchase_summary
        ))
        row = rows["A1"]
        self.assertEqual(row["数据状态"], "完整")
        self.assertEqual(row["供应商报价"], 56.04)
        self.assertEqual(row["最终价格"], 49.0)
        self.assertEqual(row["复核成本"], 49.0)
        self.assertEqual(row["采购预估价"], 47.5)
        self.assertEqual(row["领星最低单价"], 54.0)
        self.assertEqual(row["领星最高单价"], 58.0)

    def test_status_without_purchase(self) -> None:
        rows = dict(build_style_rows(self.xp_rows, self.db_rows, self.tg_rows, {}))
        self.assertEqual(rows["A1"]["数据状态"], "待采购")
        self.assertIn("暂无领星采购价", rows["A1"]["数据说明"])
        self.assertIsNone(rows["A1"]["领星最低单价"])

    def test_purchase_only_style(self) -> None:
        purchase = {"H1": self.purchase_summary["A1"]}
        rows = dict(build_style_rows([], [], [], purchase))
        self.assertEqual(rows["H1"]["数据状态"], "历史采购款")
        self.assertEqual(rows["H1"]["领星最低单价"], 54.0)
        self.assertIsNone(rows["H1"]["最终价格"])


class DiffRowTest(unittest.TestCase):
    def test_no_diff_when_equivalent(self) -> None:
        types = {"状态": "select", "金额": "number", "日期": "datetime"}
        current = {"状态": ["完整"], "金额": 12.5, "日期": "2026-05-01T00:00:00.000+08:00"}
        wanted = {"状态": "完整", "金额": 12.5, "日期": "2026-05-01 00:00:00"}
        self.assertEqual(diff_row(types, current, wanted, key_field="款号"), {})

    def test_diff_only_changed_fields(self) -> None:
        types = {"状态": "select", "金额": "number", "日期": "datetime"}
        current = {"状态": ["待采购"], "金额": 12.5, "日期": "2026-05-01T00:00:00.000+08:00"}
        wanted = {"状态": "完整", "金额": 13.0, "日期": "2026-05-01 00:00:00"}
        patch = diff_row(types, current, wanted, key_field="款号")
        self.assertEqual(patch, {"状态": "完整", "金额": 13.0})

    def test_refresh_time_alone_is_not_a_change(self) -> None:
        types = {"数据刷新时间": "datetime", "金额": "number"}
        current = {"数据刷新时间": "2026-11-09T14:58:00.000+08:00", "金额": 12.5}
        wanted = {"数据刷新时间": "2026-11-09 21:10:00", "金额": 12.5}
        self.assertEqual(diff_row(types, current, wanted, key_field="款号"), {})

    def test_refresh_time_written_with_other_changes_or_forced(self) -> None:
        types = {"数据刷新时间": "datetime", "金额": "number"}
        current = {"数据刷新时间": "2026-11-09T14:58:00.000+08:00", "金额": 12.5}
        wanted = {"数据刷新时间": "2026-11-09 21:10:00", "金额": 13.0}
        self.assertEqual(
            diff_row(types, current, wanted, key_field="款号"),
            {"金额": 13.0, "数据刷新时间": "2026-11-09 21:10:00"},
        )
        self.assertEqual(
            diff_row(types, current, wanted, key_field="款号", force_refresh=True),
            {"金额": 13.0, "数据刷新时间": "2026-11-09 21:10:00"},
        )
        unchanged = {"数据刷新时间": "2026-11-09 21:10:00", "金额": 12.5}
        self.assertEqual(
            diff_row(types, current, unchanged, key_field="款号", force_refresh=True),
            {"数据刷新时间": "2026-11-09 21:10:00"},
        )


class AssertTargetSchemaTest(unittest.TestCase):
    """字段契约：飞书表列名与脚本必须一致（2026-11-10 「预估成本」被改名事故）。"""

    @staticmethod
    def _payload(names: list[str], overrides: dict[str, str] | None = None) -> dict:
        overrides = overrides or {}
        return {
            "data": {
                "fields": [
                    {
                        "name": name,
                        "type": overrides.get(
                            name, "text" if name == "款号" else "number"
                        ),
                    }
                    for name in names
                ]
            }
        }

    def test_contract_field_names(self) -> None:
        self.assertIn("开发预估成本", T1_FIELDS)
        self.assertNotIn("预估成本", T1_FIELDS)
        self.assertEqual(len(T1_FIELDS), 10)

    def test_passes_when_all_fields_present(self) -> None:
        with mock.patch.object(
            style_sync, "run_lark", return_value=self._payload(T1_FIELDS)
        ):
            assert_target_schema("tbl")

    def test_raises_when_field_renamed(self) -> None:
        renamed = [
            "预估成本" if name == "开发预估成本" else name for name in T1_FIELDS
        ]
        with mock.patch.object(
            style_sync, "run_lark", return_value=self._payload(renamed)
        ):
            with self.assertRaises(RuntimeError) as ctx:
                assert_target_schema("tbl")
        self.assertIn("开发预估成本", str(ctx.exception))
        self.assertIn("预估成本", str(ctx.exception))

    def test_raises_on_wrong_type(self) -> None:
        with mock.patch.object(
            style_sync,
            "run_lark",
            return_value=self._payload(T1_FIELDS, {"最终价格": "text"}),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                assert_target_schema("tbl")
        self.assertIn("最终价格", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
