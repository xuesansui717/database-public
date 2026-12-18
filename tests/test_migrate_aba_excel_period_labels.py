"""一次性迁移脚本的行为测试（2026-12-14 第二轮：改回日期表头）。

覆盖：
- dry-run 只下载/转换/校验，不上传、不建备份；
- 执行时先备份原文件→原位上传→重新下载逐页校验；
- 「第N期」+「期号对照」→ 日期表头升序，且删除映射页；
- 旧日期表头“最新在最左”（降序）→ 日期升序；
- 幂等：已是日期升序格式不再上传；
- 没有品类页的文件保持不变（一部）；
- 无法解析的旧表头直接失败，不在失败前上传；
- 任一文件失败立即停止，不继续处理后面的文件。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import migrate_aba_excel_period_labels as migrate  # noqa: E402
import sync_aba_excel_workbook as excel  # noqa: E402


def _build_period(
    path: Path,
    *,
    weeks: tuple[str, ...] = ("2026-11-21", "2026-11-28"),
) -> None:
    """上一轮格式：「第N期」表头 + 隐藏「期号对照」页。"""
    workbook = Workbook()
    roots = workbook.active
    roots.title = "搜索词"
    roots.append(["词根", "品类"])
    roots.append(["bathing suit", "泳衣"])
    swim = workbook.create_sheet("泳衣")
    labels = [f"第{index}期" for index in range(1, len(weeks) + 1)]
    swim.append(["词根", "品类", "搜索词", *labels])
    # 每期不同值，用来验证周列重排后不串列
    swim.append(["bathing suit", "泳衣", "swim cap", *range(10, 10 + len(weeks))])
    swim.append(["bathing suit", "泳衣", "old term", *range(90, 90 + len(weeks))])
    mapping = workbook.create_sheet("期号对照")
    mapping.append(["期号", "周结束日"])
    for label, week in zip(labels, weeks):
        mapping.append([label, week])
    mapping.sheet_state = "hidden"
    workbook.save(path)


def _build_descending(path: Path) -> None:
    """更早的旧日期表头：最新在最左（降序）。"""
    workbook = Workbook()
    roots = workbook.active
    roots.title = "搜索词"
    roots.append(["词根", "品类"])
    roots.append(["bathing suit", "泳衣"])
    swim = workbook.create_sheet("泳衣")
    swim.append([
        "词根", "品类", "搜索词",
        "2026年11月28日", "2026年11月21日",
    ])
    swim.append(["bathing suit", "泳衣", "swim cap", 11, 10])
    swim.append(["bathing suit", "泳衣", "old term", 91, 90])
    workbook.save(path)


def _build_roots_only(path: Path) -> None:
    workbook = Workbook()
    roots = workbook.active
    roots.title = "搜索词"
    roots.append(["词根", "品类"])
    workbook.save(path)


def _root_rows(path: Path) -> list[list]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        return [list(row) for row in workbook["搜索词"].iter_rows(values_only=True)]
    finally:
        workbook.close()


def _header(path: Path, sheet: str) -> list[str]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        return list(next(workbook[sheet].iter_rows(max_row=1, values_only=True), ()))
    finally:
        workbook.close()


class MigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.remotes: dict[str, Path] = {}
        self.uploads: list[Path] = []
        self.downloads: list[str] = []

        test = self

        def fake_download(file_token, path, *, cwd, attempts=4):
            test.downloads.append(file_token)
            target = cwd / Path(path).name
            shutil.copy2(test.remotes[file_token], target)
            return target

        def fake_upload(file_token, path, *, cwd):
            test.uploads.append(Path(path))
            shutil.copy2(path, test.remotes[file_token])
            return {"ok": True}

        self.patches = [
            mock.patch.object(excel, "download_excel_retry", side_effect=fake_download),
            mock.patch.object(excel, "upload_excel", side_effect=fake_upload),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self.temp.cleanup()

    def _remote(self, name: str, builder=_build_period) -> tuple[str, Path]:
        token = f"tok-{name}"
        path = self.root / f"{name}-remote.xlsx"
        builder(path)
        self.remotes[token] = path
        return token, path

    def test_dry_run_converts_without_upload_or_backup(self) -> None:
        token, remote = self._remote("三部")
        backup = self.root / "backups"
        result = migrate.migrate_department(
            "运营三部（女装2部）", token, dry_run=True, backup_dir=backup
        )
        self.assertTrue(result["changed"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["weeks"], 2)
        self.assertEqual(result["first"], "2026-11-21")
        self.assertEqual(result["last"], "2026-11-28")
        self.assertTrue(result["converted_from_period"])
        self.assertEqual(self.uploads, [])
        self.assertFalse(backup.exists())
        # dry-run 不碰远端：仍是「第N期」
        self.assertFalse(excel.is_date_format(remote))
        self.assertIsNotNone(excel.read_period_map(remote))

    def test_execute_backs_up_uploads_and_verifies(self) -> None:
        token, remote = self._remote("三部")
        backup_dir = self.root / "backups"
        before_roots = _root_rows(remote)
        result = migrate.migrate_department(
            "运营三部（女装2部）", token, dry_run=False, backup_dir=backup_dir
        )
        self.assertTrue(result["uploaded"])
        self.assertTrue(result["verified"])
        self.assertEqual(len(self.uploads), 1)
        self.assertTrue(excel.is_date_format(remote))
        self.assertIsNone(excel.read_period_map(remote))
        self.assertEqual(
            _header(remote, "泳衣"),
            ["词根", "品类", "搜索词", "2026年11月21日", "2026年11月28日"],
        )
        self.assertEqual(result["verified_weeks"], 2)
        self.assertEqual(result["verified_first"], "2026-11-21")
        self.assertEqual(result["verified_last"], "2026-11-28")

        backup = Path(result["backup"])
        self.assertTrue(backup.exists())
        self.assertEqual(_root_rows(backup), before_roots)
        # 备份仍是迁移前的「第N期」格式，可回滚
        self.assertIsNotNone(excel.read_period_map(backup))
        excel.compare_roots_sheet(backup, remote)
        excel.compare_category_values(backup, remote)

    def test_legacy_descending_is_reordered(self) -> None:
        token, remote = self._remote("五部", builder=_build_descending)
        result = migrate.migrate_department(
            "运营五部（女装3部）", token, backup_dir=self.root / "backups"
        )
        self.assertTrue(result["changed"])
        self.assertTrue(result["reordered"])
        self.assertFalse(result["converted_from_period"])
        self.assertTrue(excel.is_date_format(remote))
        self.assertEqual(
            _header(remote, "泳衣"),
            ["词根", "品类", "搜索词", "2026年11月21日", "2026年11月28日"],
        )
        rows = load_workbook(remote, read_only=True, data_only=True)
        try:
            values = [list(row) for row in rows["泳衣"].iter_rows(values_only=True)]
        finally:
            rows.close()
        self.assertEqual(values[1][3:], [10, 11])
        self.assertEqual(values[2][3:], [90, 91])

    def test_execute_is_idempotent(self) -> None:
        token, _ = self._remote("四部")
        backup_dir = self.root / "backups"
        first = migrate.migrate_department(
            "运营四部（女装1部）", token, backup_dir=backup_dir
        )
        self.assertTrue(first["changed"])
        second = migrate.migrate_department(
            "运营四部（女装1部）", token, backup_dir=backup_dir
        )
        self.assertFalse(second["changed"])
        self.assertEqual(len(self.uploads), 1)

    def test_file_without_category_sheets_is_left_unchanged(self) -> None:
        token, remote = self._remote("一部", builder=_build_roots_only)
        before = remote.read_bytes()
        result = migrate.migrate_department(
            "运营一部（童装1部）", token, backup_dir=self.root / "backups"
        )
        self.assertTrue(result["no_category_sheets"])
        self.assertFalse(result["changed"])
        self.assertEqual(self.uploads, [])
        self.assertEqual(remote.read_bytes(), before)

    def test_unparseable_header_fails_before_upload(self) -> None:
        def bad(path: Path) -> None:
            _build_period(path)
            workbook = load_workbook(path)
            workbook["泳衣"]["D1"] = "第45周"
            workbook.save(path)

        token, remote = self._remote("三部", builder=bad)
        before = remote.read_bytes()
        with self.assertRaises(excel.ExcelSyncError):
            migrate.migrate_department(
                "运营三部（女装2部）", token, backup_dir=self.root / "backups"
            )
        self.assertEqual(self.uploads, [])
        self.assertEqual(remote.read_bytes(), before)
        self.assertFalse((self.root / "backups").exists())

    def test_main_stops_after_first_failure(self) -> None:
        good_token, _ = self._remote("五部")

        def bad(path: Path) -> None:
            _build_period(path)
            workbook = load_workbook(path)
            workbook["泳衣"]["D1"] = "第45周"
            workbook.save(path)

        bad_token, _ = self._remote("三部", builder=bad)
        targets = self.root / "targets.json"
        targets.write_text(
            json.dumps(
                {
                    "运营三部（女装2部）": {"file_token": bad_token},
                    "运营五部（女装3部）": {"file_token": good_token},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        targets.chmod(0o600)
        code = migrate.main(["--targets-file", str(targets)])
        self.assertEqual(code, 1)
        self.assertEqual(self.downloads, [bad_token])
        self.assertEqual(self.uploads, [])

    def test_department_filter_selects_matching_names(self) -> None:
        targets = {
            "运营一部（童装1部）": "a",
            "运营三部（女装2部）": "b",
            "运营四部（女装1部）": "c",
        }
        self.assertEqual(
            list(migrate.select_targets(targets, "三部")), ["运营三部（女装2部）"]
        )
        with self.assertRaises(migrate.MigrationError):
            migrate.select_targets(targets, "不存在")

    def test_targets_file_requires_tokens(self) -> None:
        targets = self.root / "bad.json"
        targets.write_text(
            json.dumps({"运营三部（女装2部）": {"file_token": ""}}),
            encoding="utf-8",
        )
        targets.chmod(0o600)
        with self.assertRaises(migrate.MigrationError):
            migrate.load_targets(targets_file=targets)

    def test_targets_file_must_not_be_world_readable(self) -> None:
        targets = self.root / "wide.json"
        targets.write_text(
            json.dumps({"运营三部（女装2部）": {"file_token": "x"}}),
            encoding="utf-8",
        )
        targets.chmod(0o644)
        with self.assertRaises(migrate.MigrationError):
            migrate.load_targets(targets_file=targets)

    def test_single_file_token_does_not_require_a_targets_file(self) -> None:
        self.assertEqual(
            migrate.load_targets(file_token="tok", name="运营三部"),
            {"运营三部": "tok"},
        )


if __name__ == "__main__":
    unittest.main()
