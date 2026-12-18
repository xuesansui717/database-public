from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from run_nightly_pipeline import (  # noqa: E402
    SHANGHAI,
    aba_config_problems,
    aba_extra_workbooks,
    build_steps,
    run_pipeline,
)
import sync_feishu_business_inventory_by_department as feishu_inventory  # noqa: E402
from sync_feishu_business_inventory_by_department import (  # noqa: E402
    BUSINESS_COLUMNS,
    COLUMNS,
    PROFIT_COLUMN,
    FIFTH_DEPARTMENT as FIFTH_DEPT,
    fetch_rows,
    _profit_indexes,
    _numeric_cell_matches,
    match_cumulative_gross_profit,
    typed_sheet,
    FIFTH_DEPARTMENT,
    _column_name,
    _department_for_store,
    clear_stale_rows,
    _local_inventory_query,
    _supplemental_row,
    _supplement_route,
    publish,
    ensure_column_capacity,
    sync_feishu_business_inventory,
    validate_published_rows,
)


class FeishuBusinessPipelineTest(unittest.TestCase):
    def test_fifth_department_inventory_excludes_mojituo_ca_and_mx(self) -> None:
        self.assertIsNone(_department_for_store("Mojituo-MX"))
        self.assertIsNone(_department_for_store("Mojituo-CA"))
        self.assertEqual(_department_for_store("Mojituo-US"), FIFTH_DEPARTMENT)

    def test_unknown_store_still_fails_fast(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "未配置店铺部门映射"):
            _department_for_store("unknown-store")

    def test_excel_column_names_cover_current_and_legacy_widths(self) -> None:
        self.assertEqual(_column_name(56), "BD")
        self.assertEqual(_column_name(70), "BR")

    def test_targets_must_cover_all_five_departments(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "目标配置不完整"):
            sync_feishu_business_inventory({}, dry_run=True)

    def test_supplement_uses_style_before_prefix_rules(self) -> None:
        self.assertEqual(_supplement_route("KY041S26", "20-AR0011-01-M", {"KY041S26"}), "款号匹配")
        self.assertEqual(_supplement_route("NEW", "SE0001", set()), "MJT规则")
        self.assertEqual(_supplement_route("NEW", "20-AR0011", set()), "Arolina规则")
        self.assertEqual(_supplement_route("NEW", "HZ0001", set()), "Hoziy规则")
        self.assertIsNone(_supplement_route("NEW", "ZZ0001", set()))

    def test_feishu_domestic_inventory_uses_lingxing_available_quantity(self) -> None:
        query = _local_inventory_query()
        self.assertIn(
            "sum(COALESCE(f.product_valid_num, 0))::bigint AS total_qty",
            query,
        )
        self.assertIn(
            "sum(COALESCE(f.good_lock_num, 0))::bigint AS good_locked_qty",
            query,
        )

    def test_feishu_columns_include_history_sales_and_profit(self) -> None:
        self.assertIn("历史销量", COLUMNS)
        self.assertEqual(COLUMNS[-2], "历史销量")
        self.assertEqual(COLUMNS[-1], PROFIT_COLUMN)
        self.assertEqual(PROFIT_COLUMN, "累计毛利润(CNY)")
        self.assertEqual(len(COLUMNS), 58)

    def test_supplemental_row_keeps_domestic_inventory_values(self) -> None:
        row = _supplemental_row(
            {
                "business_sku": "20-YSS543-20-22W",
                "parent_asin": None,
                "style_code": "YSS543",
                "colorway_code": "YSS543-20",
                "image_url": None,
                "uninspected_qty": 1,
                "bad_qty": 2,
                "total_qty": 3,
                "good_locked_qty": 4,
                "onway_qty": 20,
                "age_0_15": 5,
                "age_16_30": 6,
                "age_31_90": 7,
                "age_91_plus": 8,
            }
        )
        self.assertEqual(row[COLUMNS.index("国内库存")], 3)
        self.assertEqual(row[COLUMNS.index("可用锁定量")], 4)
        self.assertEqual(row[COLUMNS.index("在途库存")], 20)
        self.assertEqual(row[COLUMNS.index("国内0-15天库龄")], 5)

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_feishu_clears_trailing_rows_after_reconciliation(self, run_lark) -> None:
        calls = []

        def fake_run(args, payload=None):
            calls.append(args)
            if "+workbook-info" in args:
                return {
                    "ok": True,
                    "data": {
                        "sheets": [{
                            "sheet_name": feishu_inventory.SHEET_NAME,
                            "sheet_id": "sid",
                            "row_count": 100,
                            "column_count": len(COLUMNS),
                        }]
                    },
                }
            return {"ok": True, "data": {}}

        run_lark.side_effect = fake_run
        publish(
            "spreadsheet-token",
            [[None] * len(COLUMNS)],
        )
        self.assertFalse(any("+cells-clear" in call for call in calls))
        clear_stale_rows(
            "spreadsheet-token",
            rows=1,
            clear_rows=5,
            clear_columns=len(COLUMNS),
        )
        table_put = next(i for i, call in enumerate(calls) if "+table-put" in call)
        clear = next(i for i, call in enumerate(calls) if "+cells-clear" in call)
        self.assertLess(table_put, clear)
        self.assertIn("A3:BF5", calls[clear])

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_ensure_column_capacity_expands_57_to_58_before_write(self, run_lark) -> None:
        calls = []
        widths = iter((57, 58))

        def fake_run(args, payload=None):
            calls.append(args)
            if "+workbook-info" in args:
                return {
                    "ok": True,
                    "data": {
                        "sheets": [{
                            "sheet_name": feishu_inventory.SHEET_NAME,
                            "sheet_id": "sid",
                            "row_count": 100,
                            "column_count": next(widths),
                        }]
                    },
                }
            return {"ok": True, "data": {}}

        run_lark.side_effect = fake_run
        info = ensure_column_capacity("spreadsheet-token")
        self.assertEqual(info["column_count"], 58)
        self.assertEqual([call[1] for call in calls], [
            "+workbook-info", "+dim-insert", "+workbook-info", "+cells-clear",
        ])
        dim_insert = calls[1]
        # 57 列 A..BE 时在最后一列 BE 之前插入，原 BE（历史销量）右移到 BF，
        # 随后清空 BF 旧内容再全列重写覆盖 BE/BF；不能再写 BF（超出既有范围，
        # 生产 2026-12-17 被拒）。
        self.assertEqual(dim_insert[dim_insert.index("--position") + 1], "BE")
        self.assertEqual(dim_insert[dim_insert.index("--count") + 1], "1")
        self.assertEqual(
            dim_insert[dim_insert.index("--inherit-style") + 1], "before"
        )
        clear = calls[3]
        # table-put 对 None 不清旧值，原 BE 数据已右移到 BF，必须先清 BF 列。
        self.assertEqual(clear[clear.index("--range") + 1], "BF1:BF100")
        self.assertEqual(clear[clear.index("--scope") + 1], "content")

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_ensure_column_capacity_is_noop_when_wide_enough(self, run_lark) -> None:
        info = {"sheet_id": "sid", "row_count": 10, "column_count": 58}
        self.assertIs(ensure_column_capacity("spreadsheet-token", info), info)
        run_lark.assert_not_called()

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_ensure_column_capacity_expands_56_to_58_with_grow_two(self, run_lark) -> None:
        calls = []
        widths = iter((56, 58))

        def fake_run(args, payload=None):
            calls.append(args)
            if "+workbook-info" in args:
                return {
                    "ok": True,
                    "data": {
                        "sheets": [{
                            "sheet_name": feishu_inventory.SHEET_NAME,
                            "sheet_id": "sid",
                            "row_count": 100,
                            "column_count": next(widths),
                        }]
                    },
                }
            return {"ok": True, "data": {}}

        run_lark.side_effect = fake_run
        info = ensure_column_capacity("spreadsheet-token")
        self.assertEqual(info["column_count"], 58)
        dim_insert = calls[1]
        # 56 列为 A..BD，在最后现有列 BD 前插 2 列，原 BD 落到 BF（index 57）。
        self.assertEqual(dim_insert[dim_insert.index("--position") + 1], "BD")
        self.assertEqual(dim_insert[dim_insert.index("--count") + 1], "2")
        clear = calls[3]
        self.assertEqual(clear[clear.index("--range") + 1], "BF1:BF100")

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_ensure_column_capacity_rejects_invalid_widths(self, run_lark) -> None:
        for bad_info in (
            {"sheet_id": "sid", "row_count": 10, "column_count": 0},
            {"sheet_id": "sid", "row_count": 10, "column_count": None},
            {"sheet_id": "sid", "row_count": 10},
            {"sheet_id": "sid", "row_count": 10, "column_count": 40},
        ):
            with self.subTest(info=bad_info):
                with self.assertRaisesRegex(RuntimeError, "网格列数异常|目标列数非法"):
                    ensure_column_capacity("spreadsheet-token", bad_info)
        run_lark.assert_not_called()

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_ensure_column_capacity_fails_if_expansion_did_not_apply(self, run_lark) -> None:
        widths = iter((57, 57))
        calls = []

        def fake_run(args, payload=None):
            calls.append(args)
            if "+workbook-info" in args:
                return {
                    "ok": True,
                    "data": {
                        "sheets": [{
                            "sheet_name": feishu_inventory.SHEET_NAME,
                            "sheet_id": "sid",
                            "row_count": 10,
                            "column_count": next(widths),
                        }]
                    },
                }
            return {"ok": True, "data": {}}

        run_lark.side_effect = fake_run
        with self.assertRaisesRegex(RuntimeError, "扩列后列数仍不足"):
            ensure_column_capacity("spreadsheet-token")
        self.assertEqual([call[1] for call in calls], [
            "+workbook-info", "+dim-insert", "+workbook-info",
        ])

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_ensure_column_capacity_fails_on_unexpected_width_after_expand(self, run_lark) -> None:
        widths = iter((57, 59))

        def fake_run(args, payload=None):
            if "+workbook-info" in args:
                return {
                    "ok": True,
                    "data": {
                        "sheets": [{
                            "sheet_name": feishu_inventory.SHEET_NAME,
                            "sheet_id": "sid",
                            "row_count": 10,
                            "column_count": next(widths),
                        }]
                    },
                }
            return {"ok": True, "data": {}}

        run_lark.side_effect = fake_run
        with self.assertRaisesRegex(RuntimeError, "扩列后列数不匹配"):
            ensure_column_capacity("spreadsheet-token")

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_publish_expands_then_writes_header_and_rows(self, run_lark) -> None:
        calls = []
        payloads = []
        widths = iter((57, 58))

        def fake_run(args, payload=None):
            calls.append(args)
            payloads.append(payload)
            if "+workbook-info" in args:
                return {
                    "ok": True,
                    "data": {
                        "sheets": [{
                            "sheet_name": feishu_inventory.SHEET_NAME,
                            "sheet_id": "sid",
                            "row_count": 10,
                            "column_count": next(widths),
                        }]
                    },
                }
            return {"ok": True, "data": {}}

        run_lark.side_effect = fake_run
        publish("spreadsheet-token", [[None] * len(COLUMNS)])
        dim_insert = next(i for i, call in enumerate(calls) if "+dim-insert" in call)
        clear = next(i for i, call in enumerate(calls) if "+cells-clear" in call)
        header = next(i for i, call in enumerate(calls) if "+cells-set" in call)
        table_put = next(i for i, call in enumerate(calls) if "+table-put" in call)
        self.assertLess(dim_insert, clear)
        self.assertLess(clear, header)
        self.assertLess(header, table_put)
        # 扩列在最后一列 BE 前插入 1 列，原 BE 右移到 BF；先清 BF 再写表头/全列。
        self.assertEqual(calls[dim_insert][calls[dim_insert].index("--position") + 1], "BE")
        self.assertEqual(calls[clear][calls[clear].index("--range") + 1], "BF1:BF10")
        # 表头覆盖 A1:BF1 全部 58 列。
        self.assertEqual(calls[header][calls[header].index("--range") + 1], "A1:BF1")
        header_payload = payloads[header]
        self.assertEqual(len(header_payload[0]), len(COLUMNS))
        self.assertEqual(header_payload[0][-1]["value"], PROFIT_COLUMN)
        # table-put 按 COLUMNS 全量 58 列写入并带 BF 的 0.00 格式。
        sheet = payloads[table_put]["sheets"][0]
        self.assertEqual(sheet["columns"], list(COLUMNS))
        self.assertEqual(sheet["formats"][PROFIT_COLUMN], "0.00")
        self.assertEqual(sheet["dtypes"][PROFIT_COLUMN], "float64")
        self.assertEqual(sheet["data"][0][COLUMNS.index(PROFIT_COLUMN)], None)

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_publish_later_chunks_still_cover_all_columns(self, run_lark) -> None:
        calls = []
        payloads = []
        widths = iter((57, 58))

        def fake_run(args, payload=None):
            calls.append(args)
            payloads.append(payload)
            if "+workbook-info" in args:
                return {
                    "ok": True,
                    "data": {
                        "sheets": [{
                            "sheet_name": feishu_inventory.SHEET_NAME,
                            "sheet_id": "sid",
                            "row_count": 10,
                            "column_count": next(widths),
                        }]
                    },
                }
            return {"ok": True, "data": {}}

        run_lark.side_effect = fake_run
        rows = [[None] * len(COLUMNS) for _ in range(3)]
        with patch.object(feishu_inventory, "CHUNK_ROWS", 2):
            publish("spreadsheet-token", rows)
        puts = [
            payloads[i]["sheets"][0]
            for i, call in enumerate(calls) if "+table-put" in call
        ]
        self.assertEqual(len(puts), 2)
        for sheet in puts:
            self.assertEqual(sheet["columns"], list(COLUMNS))
            self.assertEqual(sheet["formats"][PROFIT_COLUMN], "0.00")
            for row in sheet["data"]:
                self.assertEqual(len(row), len(COLUMNS))
        self.assertTrue(puts[0]["header"])
        self.assertFalse(puts[1]["header"])
        self.assertEqual(puts[1]["start_cell"], "A4")

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_post_write_reconciliation_checks_domestic_sample(self, run_lark) -> None:
        row = _supplemental_row(
            {
                "business_sku": "20-YSS543-20-22W",
                "total_qty": 3,
                "good_locked_qty": 4,
                "onway_qty": 20,
                "uninspected_qty": 0,
                "bad_qty": 0,
                "age_0_15": 0,
                "age_16_30": 0,
                "age_31_90": 0,
                "age_91_plus": 0,
            }
        )

        def fake_run(args, payload=None):
            if "+csv-get" in args:
                return {"ok": True, "data": {"annotated_csv": "店铺"}}
            return {
                "ok": True,
                "data": {
                    "ranges": [{
                        "cells": [[
                            {"value": value} if value is not None else {}
                            for value in row
                        ]]
                    }]
                },
            }

        run_lark.side_effect = fake_run
        validate_published_rows("spreadsheet-token", [row])
        self.assertTrue(
            any("+cells-get" in call.args[0] for call in run_lark.call_args_list)
        )

    @patch("run_nightly_pipeline.send_failure_report")
    @patch("run_nightly_pipeline.send_ops_notification")
    def test_pipeline_failure_notification_contains_log_tail(
        self, notify, failure_report
    ) -> None:
        def runner(command, **_kwargs):
            return subprocess.CompletedProcess(
                command,
                1,
                stdout="接口失败\nrequest_id=req-123\n",
            )

        results = run_pipeline(runner=runner)
        self.assertTrue(any(result.status == "failed" for result in results))
        details = notify.call_args.args[2]
        self.assertIn("最近日志", details)
        self.assertIn("request_id=req-123", details)
        report_title = failure_report.call_args.args[1]
        report_details = failure_report.call_args.args[2]
        self.assertIn("失败报告", report_title)
        self.assertIn("request_id=req-123", report_details)
        self.assertIn("journalctl -u company-data-nightly.service", report_details)

    def test_feishu_step_runs_after_business_publish(self) -> None:
        friday = datetime(2026, 10, 30, 7, 0, tzinfo=SHANGHAI)
        with patch.dict("os.environ", {"ABA_EXTRA_WORKBOOKS": ""}):
            commands = [step.arguments for step in build_steps(friday)]
        self.assertEqual(len(commands), 22)
        publish_index = commands.index(("publish-business",))
        audit_index = commands.index(("audit-business-inventory",))
        profit_index = commands.index(("sync-profit",))
        feishu_index = commands.index(("sync-feishu-business-inventory",))
        status_index = commands.index(("publish-business-status",))
        traffic_index = commands.index(("sync-sales-traffic-parent", "--days", "5"))
        parent_feishu_index = commands.index(("sync-feishu-parent-asins",))
        advertising_feishu_index = commands.index(("sync-feishu-advertising-parent-asins",))
        fba_feishu_index = commands.index(("sync-feishu-fba-shipments",))
        self.assertLess(traffic_index, publish_index)
        self.assertLess(publish_index, audit_index)
        self.assertLess(audit_index, profit_index)
        self.assertLess(profit_index, feishu_index)
        self.assertLess(publish_index, feishu_index)
        self.assertLess(feishu_index, parent_feishu_index)
        self.assertLess(parent_feishu_index, advertising_feishu_index)
        self.assertLess(advertising_feishu_index, fba_feishu_index)
        self.assertLess(fba_feishu_index, status_index)
        self.assertNotIn(("sync-feishu-aba-search-terms", "--skip-if-complete"), commands)

    def test_aba_steps_are_not_in_nightly_pipeline(self) -> None:
        monday = datetime(2026, 10, 26, 7, 0, tzinfo=SHANGHAI)
        friday = datetime(2026, 10, 30, 7, 0, tzinfo=SHANGHAI)
        extra = '[{"name": "运营一部", "token": "deptTokenOne"}]'
        with patch.dict(
            "os.environ",
            {
                "ABA_EXTRA_WORKBOOKS": extra,
                "FEISHU_ABA_EXCEL_FILE_TOKEN": "excelToken",
            },
        ):
            monday_commands = [step.arguments for step in build_steps(monday)]
            friday_commands = [step.arguments for step in build_steps(friday)]
        for commands in (monday_commands, friday_commands):
            self.assertEqual(len(commands), 22)
            self.assertFalse(
                any(command[0] == "sync-feishu-aba-search-terms" for command in commands)
            )
            self.assertNotIn(("refresh-aba-excel-workbook",), commands)

    def test_aba_extra_workbooks_parses_valid_json(self) -> None:
        extra = '[{"name": "运营一部", "token": "tok-1"}, {"token": "tok-2"}]'
        with patch.dict("os.environ", {"ABA_EXTRA_WORKBOOKS": extra}):
            workbooks, error = aba_extra_workbooks()
        self.assertIsNone(error)
        self.assertEqual(
            workbooks,
            [{"name": "运营一部", "token": "tok-1"},
             {"name": "tok-2", "token": "tok-2"}],
        )

    def test_aba_config_problems_reports_invalid_extra_workbooks(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "FEISHU_ABA_SEARCH_TERMS_TOKEN": "token",
                "ABA_EXTRA_WORKBOOKS": "not json",
                "LINGXING_ADS_SESSION_FILE": "/nonexistent/lingxing-ads-session.json",
                "LINGXING_ERP_CREDENTIALS_FILE": "/nonexistent/lingxing-login.json",
            },
        ):
            problems = aba_config_problems()
        self.assertIn("ABA_EXTRA_WORKBOOKS 不是合法 JSON", problems)
        with patch.dict(
            "os.environ",
            {
                "FEISHU_ABA_SEARCH_TERMS_TOKEN": "token",
                "ABA_EXTRA_WORKBOOKS": '[{"name": "运营一部"}]',
                "LINGXING_ADS_SESSION_FILE": "/nonexistent/lingxing-ads-session.json",
                "LINGXING_ERP_CREDENTIALS_FILE": "/nonexistent/lingxing-login.json",
            },
        ):
            problems = aba_config_problems()
        self.assertIn("ABA_EXTRA_WORKBOOKS 第 1 项缺少 token", problems)

    @patch("run_nightly_pipeline.send_failure_report")
    @patch("run_nightly_pipeline.send_ops_notification")
    def test_feishu_is_skipped_when_business_publish_fails(
        self, _notify, _failure_report
    ) -> None:
        def runner(command, **_kwargs):
            return subprocess.CompletedProcess(
                command,
                1 if command[-1] == "publish-business" else 0,
            )

        with patch.dict("os.environ", {"ENABLE_BUSINESS_TABLE_PUBLISH": "true"}):
            results = run_pipeline(runner=runner)
        statuses = {result.name: result.status for result in results}
        self.assertEqual(statuses["发布中文业务层"], "failed")
        self.assertEqual(statuses["利润统计"], "success")
        self.assertEqual(statuses["同步五部门飞书库存表"], "skipped")
        self.assertEqual(statuses["同步运营五部父ASIN日/周报到飞书"], "skipped")
        self.assertEqual(statuses["同步运营五部父ASIN广告报告到飞书"], "skipped")
        self.assertEqual(statuses["刷新数据更新状态"], "success")

    @patch("run_nightly_pipeline.send_ops_notification")
    def test_business_publish_is_paused_without_blocking_feishu(self, notify) -> None:
        calls = []

        def runner(command, **_kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)

        with patch.dict("os.environ", {"ENABLE_BUSINESS_TABLE_PUBLISH": "false"}):
            results = run_pipeline(runner=runner)
        statuses = {result.name: result.status for result in results}
        self.assertEqual(statuses["发布中文业务层"], "paused")
        self.assertEqual(statuses["同步五部门飞书库存表"], "success")
        self.assertNotIn("publish-business", [command[-1] for command in calls])
        notify.assert_not_called()

    def test_aba_config_problems_reports_missing_pieces(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "FEISHU_ABA_SEARCH_TERMS_TOKEN": "",
                "ABA_RANK_SHEET_GROUPS": "",
                "LINGXING_ADS_SESSION_FILE": "/nonexistent/lingxing-ads-session.json",
                "LINGXING_ERP_CREDENTIALS_FILE": "/nonexistent/lingxing-login.json",
            },
        ):
            problems = aba_config_problems()
        self.assertEqual(len(problems), 2)
        self.assertIn("FEISHU_ABA_SEARCH_TERMS_TOKEN 未配置", problems)
        self.assertIn("领星会话文件不存在", problems[1])

    def test_aba_config_problems_accepts_auto_login_credentials(self) -> None:
        with tempfile.NamedTemporaryFile() as credentials:
            env = {
                "FEISHU_ABA_SEARCH_TERMS_TOKEN": "token",
                "ABA_RANK_SHEET_GROUPS": "",
                "LINGXING_ADS_SESSION_FILE": "/nonexistent/lingxing-ads-session.json",
                "LINGXING_ERP_CREDENTIALS_FILE": credentials.name,
            }
            with patch.dict("os.environ", env):
                self.assertEqual(aba_config_problems(), [])

    def test_aba_config_problems_accepts_missing_groups_for_single_sheet(self) -> None:
        with tempfile.NamedTemporaryFile() as session:
            env = {
                "FEISHU_ABA_SEARCH_TERMS_TOKEN": "token",
                "ABA_RANK_SHEET_GROUPS": "",
                "LINGXING_ADS_SESSION_FILE": session.name,
            }
            with patch.dict("os.environ", env):
                self.assertEqual(aba_config_problems(), [])

    def test_aba_config_problems_accepts_valid_groups(self) -> None:
        with tempfile.NamedTemporaryFile() as session:
            env = {
                "FEISHU_ABA_SEARCH_TERMS_TOKEN": "token",
                "ABA_RANK_SHEET_GROUPS": '{"排名表-其他": []}',
                "LINGXING_ADS_SESSION_FILE": session.name,
            }
            with patch.dict("os.environ", env):
                self.assertEqual(aba_config_problems(), [])

    def test_aba_config_problems_reports_invalid_groups(self) -> None:
        with tempfile.NamedTemporaryFile() as session:
            env = {
                "FEISHU_ABA_SEARCH_TERMS_TOKEN": "token",
                "ABA_RANK_SHEET_GROUPS": "not json",
                "LINGXING_ADS_SESSION_FILE": session.name,
            }
            with patch.dict("os.environ", env):
                problems = aba_config_problems()
        self.assertEqual(problems, ["ABA_RANK_SHEET_GROUPS 不是合法 JSON"])


class CumulativeGrossProfitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.exact = {
            ("S", "M1"): [Decimal("1.25")],
            ("S", "M2"): [Decimal("2.50")],
            ("S", "MZERO"): [Decimal("0")],
            ("S", "MNEG"): [Decimal("-4.00")],
            ("S", "MDUP"): [Decimal("1.00"), Decimal("2.00")],
            ("S", "MNULL"): [None],
            ("OTHER", "M9"): [Decimal("9")],
        }
        self.sku_index = {
            ("S", "SKU-ONE"): {"M1"},
            ("S", "SKU-AMBIG"): {"M1", "M2"},
            ("S", "SKU-DUP"): {"MDUP"},
        }

    def test_multi_msku_sums_all_exact_rows_and_dedupes_repeats(self) -> None:
        match = match_cumulative_gross_profit
        self.assertEqual(
            match("S", "SKU-A", "M1、M2", self.exact, self.sku_index),
            Decimal("3.75"),
        )
        self.assertEqual(
            match("S", "SKU-A", "M1、M1", self.exact, self.sku_index),
            Decimal("1.25"),
        )

    def test_any_missing_or_unmatched_msku_leaves_whole_row_blank(self) -> None:
        match = match_cumulative_gross_profit
        self.assertIsNone(match("S", "SKU-A", "M1、M9", self.exact, self.sku_index))
        self.assertIsNone(match("S", "SKU-A", "M9", self.exact, self.sku_index))
        self.assertIsNone(match("S", "SKU-A", "MDUP", self.exact, self.sku_index))
        self.assertIsNone(match("S", "SKU-A", "MNULL", self.exact, self.sku_index))

    def test_zero_and_negative_are_real_values_not_blank(self) -> None:
        match = match_cumulative_gross_profit
        self.assertEqual(
            match("S", "SKU-A", "MZERO", self.exact, self.sku_index),
            Decimal("0"),
        )
        self.assertEqual(
            match("S", "SKU-A", "MNEG", self.exact, self.sku_index),
            Decimal("-4.00"),
        )

    def test_blank_fba_msku_uses_unique_sku_candidate_only(self) -> None:
        match = match_cumulative_gross_profit
        self.assertEqual(
            match("S", "SKU-ONE", "", self.exact, self.sku_index),
            Decimal("1.25"),
        )
        self.assertIsNone(match("S", "SKU-AMBIG", "", self.exact, self.sku_index))
        self.assertIsNone(match("S", "SKU-DUP", "", self.exact, self.sku_index))
        self.assertIsNone(match("S", "SKU-UNKNOWN", "、", self.exact, self.sku_index))

    def test_blank_store_is_always_blank(self) -> None:
        self.assertIsNone(
            match_cumulative_gross_profit("", "SKU-ONE", "M1", self.exact, self.sku_index)
        )
        self.assertIsNone(
            match_cumulative_gross_profit(None, "SKU-ONE", "M1", self.exact, self.sku_index)
        )

    def test_supplemental_row_keeps_profit_blank_not_zero(self) -> None:
        row = _supplemental_row(
            {
                "business_sku": "20-YSS543-20-22W",
                "total_qty": 3,
                "good_locked_qty": 4,
                "onway_qty": 20,
                "uninspected_qty": 0,
                "bad_qty": 0,
                "age_0_15": 0,
                "age_16_30": 0,
                "age_31_90": 0,
                "age_91_plus": 0,
            }
        )
        self.assertEqual(len(row), len(COLUMNS))
        self.assertIsNone(row[COLUMNS.index(PROFIT_COLUMN)])
        self.assertEqual(row[COLUMNS.index("国内库存")], 3)

    def test_typed_sheet_declares_profit_as_two_decimal_number(self) -> None:
        sheet = typed_sheet("商品销售库存总览", [[None] * len(COLUMNS)])
        self.assertEqual(sheet["columns"], list(COLUMNS))
        self.assertEqual(sheet["formats"][PROFIT_COLUMN], "0.00")
        self.assertEqual(sheet["dtypes"][PROFIT_COLUMN], "float64")
        self.assertEqual(sheet["formats"]["历史销量"], "0")
        self.assertEqual(sheet["dtypes"]["历史销量"], "int64")

    def test_numeric_cell_matches_distinguishes_blank_from_zero(self) -> None:
        self.assertTrue(_numeric_cell_matches(None, None))
        self.assertTrue(_numeric_cell_matches("", None))
        self.assertFalse(_numeric_cell_matches(None, 0))
        self.assertFalse(_numeric_cell_matches(0, None))
        self.assertTrue(_numeric_cell_matches(0, 0))
        self.assertTrue(_numeric_cell_matches(Decimal("3.75"), 3.75))
        self.assertTrue(_numeric_cell_matches(Decimal("-3.75"), "-3.75"))
        self.assertFalse(_numeric_cell_matches(Decimal("3.75"), 3.76))

    def test_profit_indexes_builds_exact_and_sku_candidate_lookup(self) -> None:
        class _Cur:
            def fetchall(self):
                return [
                    ("S", "M1", "SKU1", Decimal("1.25")),
                    ("S", "M2", "SKU1", Decimal("2.50")),
                    ("S", "M3", "SKU2", 0),
                ]

        class _Conn:
            def execute(self, _sql):
                return _Cur()

        exact, sku_mskus = _profit_indexes(_Conn())
        self.assertEqual(exact[("S", "M1")], [Decimal("1.25")])
        self.assertEqual(exact[("S", "M3")], [Decimal("0")])
        self.assertEqual(sku_mskus[("S", "SKU1")], {"M1", "M2"})

    @patch.object(feishu_inventory, "_profit_indexes")
    @patch.object(feishu_inventory, "_local_inventory_by_sku", return_value={})
    @patch.object(feishu_inventory, "database_connection")
    def test_fetch_rows_appends_profit_and_preserves_blank_semantics(
        self, database_connection, _local, profit_indexes
    ) -> None:
        def business_row(**values):
            return [values.get(column) for column in BUSINESS_COLUMNS]

        business_rows = [
            business_row(**{
                "店铺": "Arolina-US", "SKU": "SKU-A", "子ASIN": "A1",
                "款号": "ST1", "FBA MSKU": "M1、M2", "历史销量": 7,
            }),
            business_row(**{
                "店铺": "HOZIY-US", "SKU": "SKU-B", "子ASIN": "B1",
                "款号": "ST2", "FBA MSKU": "", "历史销量": 8,
            }),
            business_row(**{
                "店铺": "Arolina-US", "SKU": "SKU-C", "子ASIN": "C1",
                "款号": "ST3", "FBA MSKU": "M9", "历史销量": 9,
            }),
            business_row(**{
                "店铺": "Mojituo-MX", "SKU": "SKU-D", "子ASIN": "D1",
                "款号": "ST4", "FBA MSKU": "M1", "历史销量": 10,
            }),
        ]

        class _Cursor:
            def __init__(self):
                self.rows = list(business_rows)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, _query):
                pass

            def fetchmany(self, count):
                rows, self.rows = self.rows[:count], self.rows[count:]
                return rows

        class _MaxCur:
            def fetchone(self):
                return (datetime(2026, 12, 17, 7, 0, tzinfo=SHANGHAI),)

        class _Conn:
            def cursor(self, name=None):
                return _Cursor()

            def execute(self, _sql):
                return _MaxCur()

        class _Ctx:
            def __enter__(self):
                return _Conn()

            def __exit__(self, *args):
                return False

        database_connection.return_value = _Ctx()
        profit_indexes.return_value = (
            {
                ("Arolina-US", "M1"): [Decimal("1.25")],
                ("Arolina-US", "M2"): [Decimal("2.50")],
                ("HOZIY-US", "M3"): [Decimal("-0.50")],
            },
            {("HOZIY-US", "SKU-B"): {"M3"}},
        )
        grouped = fetch_rows()
        rows = {row[COLUMNS.index("SKU")]: row for row in grouped[FIFTH_DEPT]}
        self.assertEqual(set(rows), {"SKU-A", "SKU-B", "SKU-C"})
        self.assertEqual(all(len(row) == len(COLUMNS) for row in rows.values()), True)
        self.assertEqual(rows["SKU-A"][-2], 7)
        self.assertEqual(rows["SKU-A"][-1], 3.75)
        self.assertEqual(rows["SKU-B"][-1], -0.5)
        self.assertIsNone(rows["SKU-C"][-1])
        self.assertNotIn("SKU-D", rows)

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_strict_reconciliation_passes_negative_and_blank(self, run_lark) -> None:
        row1 = [None] * len(COLUMNS)
        row1[0], row1[1] = "S1", "SKU-1"
        row1[COLUMNS.index("历史销量")] = 10
        row1[COLUMNS.index("国内库存")] = 3
        row1[COLUMNS.index(PROFIT_COLUMN)] = -3.75
        row2 = [None] * len(COLUMNS)
        row2[0], row2[1] = "S2", "SKU-2"
        row2[COLUMNS.index("历史销量")] = 0
        row2[COLUMNS.index(PROFIT_COLUMN)] = None
        rows = [row1, row2]

        def fake_run(args, payload=None):
            if "+csv-get" in args:
                return {"ok": True, "data": {"annotated_csv": "店铺 S1 S2"}}
            row_number = 2 if "A2:" in args[args.index("--range") + 1] else 3
            return {
                "ok": True,
                "data": {
                    "ranges": [{
                        "cells": [
                            [{"value": v} if v is not None else {} for v in rows[row_number - 2]]
                        ]
                    }]
                },
            }

        run_lark.side_effect = fake_run
        validate_published_rows("spreadsheet-token", rows)

    @patch("sync_feishu_business_inventory_by_department.run_lark")
    def test_strict_reconciliation_rejects_zero_when_expected_blank(self, run_lark) -> None:
        row = [None] * len(COLUMNS)
        row[0], row[1] = "S1", "SKU-1"
        row[COLUMNS.index("历史销量")] = 10
        row[COLUMNS.index(PROFIT_COLUMN)] = None
        server_row = list(row)
        server_row[COLUMNS.index(PROFIT_COLUMN)] = 0

        def fake_run(args, payload=None):
            if "+csv-get" in args:
                return {"ok": True, "data": {"annotated_csv": "店铺 S1"}}
            return {
                "ok": True,
                "data": {
                    "ranges": [{
                        "cells": [[
                            {"value": v} if v is not None else {} for v in server_row
                        ]]
                    }]
                },
            }

        run_lark.side_effect = fake_run
        with self.assertRaisesRegex(RuntimeError, "expected=None, actual=0"):
            validate_published_rows("spreadsheet-token", [row])


if __name__ == "__main__":
    unittest.main()
