"""发布烟测（selfcheck）的回归测试。

对应 2026-10-31 生产事故：某个 release 目录缺 lingxing_ads_web.py，
data_platform.py 顶层 import 失败，导致连续 5 班、约 100 次步级失败。
selfcheck 必须在切 current 之前把这种发布挡住。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import data_platform  # noqa: E402


class SelfcheckConfigTest(unittest.TestCase):
    def test_every_pipeline_module_maps_to_a_known_command(self) -> None:
        parser = data_platform.build_parser()
        subparsers = [
            action
            for action in parser._actions
            if isinstance(action, type(parser._actions[0]))
            is False or hasattr(action, "choices")
        ]
        choices = set()
        for action in subparsers:
            if getattr(action, "choices", None):
                choices.update(action.choices)
        for command in data_platform.PIPELINE_COMMAND_MODULES:
            self.assertIn(command, choices, f"{command} 未在 CLI 注册")

    def test_checked_tables_include_pipeline_audit(self) -> None:
        self.assertIn("meta.pipeline_run", data_platform.SELFCHECK_TABLES)
        self.assertIn("meta.pipeline_step_run", data_platform.SELFCHECK_TABLES)

    def test_profit_sync_registered_and_checked(self) -> None:
        self.assertIn("sync-profit", data_platform.PIPELINE_COMMAND_MODULES)
        self.assertEqual(
            data_platform.PIPELINE_COMMAND_MODULES["sync-profit"],
            ("sync_lingxing_profit",),
        )
        self.assertIn("dwd.fact_profit_msku_daily", data_platform.SELFCHECK_TABLES)
        parser = data_platform.build_parser()
        args = parser.parse_args([
            "sync-profit", "--start-date", "2024-09-01", "--end-date", "2026-12-16",
            "--resume", "--max-pages", "1",
        ])
        self.assertEqual(args.command, "sync-profit")
        self.assertTrue(args.resume)
        self.assertEqual(args.max_pages, 1)

    def test_selfcheck_passes_in_repo(self) -> None:
        self.assertEqual(data_platform.run_selfcheck(skip_database=True), 0)


class SelfcheckCatchesMissingModuleTest(unittest.TestCase):
    """模拟"发布目录缺文件"：删掉 lingxing_ads_web.py 后烟测必须失败。"""

    def _copy_minimum_release(self, target: Path) -> None:
        import shutil

        shutil.copytree(SCRIPTS, target / "scripts")
        for name in ("lingxing_sdk.py",):
            shutil.copy2(ROOT / name, target / name)

    def test_missing_module_fails_selfcheck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            release = Path(tmp)
            self._copy_minimum_release(release)
            victim = release / "scripts" / "lingxing_ads_web.py"
            self.assertTrue(victim.exists(), "样本文件不存在，测试无效")
            victim.unlink()
            completed = subprocess.run(
                [
                    sys.executable,
                    str(release / "scripts" / "data_platform.py"),
                    "selfcheck",
                    "--skip-database",
                ],
                cwd=release,
                capture_output=True,
                text=True,
                timeout=120,
            )
            output = completed.stdout + completed.stderr
            self.assertEqual(completed.returncode, 1, output)
            self.assertIn("lingxing_ads_web", output)
            self.assertIn("禁止切换 current", output)


class SkuOverrideHookTest(unittest.TestCase):
    """2026-11-18 回滚事故：钩子没随 release 发布，归位被冲回。

    selfcheck 必须在发布前发现「覆盖表有启用行、代码却没钩子」。
    """

    def _fake_connection(self, table_exists: bool, enabled_rows: int):
        class _Result:
            def __init__(self, row):
                self._row = row

            def fetchone(self):
                return self._row

        class _Connection:
            def __init__(self):
                self.responses = [
                    (f"mdm.sku_style_override",) if table_exists else (None,),
                    (enabled_rows,),
                ]

            def execute(self, sql, params=None):
                return _Result(self.responses.pop(0))

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return _Connection()

    def test_catalog_sync_keeps_override_hook(self) -> None:
        source = (SCRIPTS / "sync_lingxing_catalog.py").read_text(encoding="utf-8")
        self.assertIn(data_platform.SKU_OVERRIDE_HOOK, source)

    def test_no_problem_when_table_absent(self) -> None:
        conn = self._fake_connection(False, 0)
        with unittest.mock.patch.object(
            data_platform, "database_connection", return_value=conn
        ):
            self.assertEqual(data_platform._selfcheck_sku_override_hook(), [])

    def test_no_problem_when_no_enabled_rows(self) -> None:
        conn = self._fake_connection(True, 0)
        with unittest.mock.patch.object(
            data_platform, "database_connection", return_value=conn
        ):
            self.assertEqual(data_platform._selfcheck_sku_override_hook(), [])

    def test_fails_when_enabled_rows_but_hook_missing(self) -> None:
        conn = self._fake_connection(True, 5)
        with tempfile.TemporaryDirectory() as tmp:
            victim = Path(tmp) / "sync_lingxing_catalog.py"
            victim.write_text("# no hook here\n", encoding="utf-8")
            with unittest.mock.patch.object(
                data_platform, "database_connection", return_value=conn
            ):
                problems = data_platform._selfcheck_sku_override_hook(
                    source_path=victim
                )
        self.assertEqual(len(problems), 1)
        self.assertIn("5 条启用覆盖", problems[0])
        self.assertIn(data_platform.SKU_OVERRIDE_HOOK, problems[0])

    def test_passes_when_hook_present(self) -> None:
        conn = self._fake_connection(True, 5)
        source_file = SCRIPTS / "sync_lingxing_catalog.py"
        with unittest.mock.patch.object(
            data_platform, "database_connection", return_value=conn
        ):
            problems = data_platform._selfcheck_sku_override_hook(
                source_path=source_file
            )
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
