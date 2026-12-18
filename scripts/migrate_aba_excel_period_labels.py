#!/usr/bin/env python3
"""一次性迁移：部门 `aba搜索词.xlsx` 品类页周列从「第N期」改回日期表头。

2026-12-14 第二轮 owner 要求（当前口径）：
1. 品类页表头 `词根 | 品类 | 搜索词 | <周结束日日期> | …`，日期格式与
   迁移前一致（如 `2026年12月5日`），从早到晚、最新一期在最右；
2. 删除上一轮新增的隐藏「期号对照」页，新格式不再依赖它；
3. 只改表头与列顺序，不改「搜索词」页、不改任何排名数值。

同时兼容两类历史文件：上一轮「第1期…第N期」+「期号对照」，以及更早的
日期表头但“最新在最左”（降序）。迁移是幂等的：已是日期升序格式的文件
直接跳过、不上传。

用法：
  # 先预览四个部门（默认全部四个，下载到临时目录，不创建备份）
  python scripts/migrate_aba_excel_period_labels.py --dry-run
  # 只预览某个部门
  python scripts/migrate_aba_excel_period_labels.py --department 三部 --dry-run
  # 指定单个 file_token（不读内置台账）
  python scripts/migrate_aba_excel_period_labels.py --file-token <token> --name 运营三部 --dry-run
  # 真正执行：备份当前文件 → 原位覆盖上传 → 重新下载逐页校验
  python scripts/migrate_aba_excel_period_labels.py --department 三部

默认台账按顺序读取 `--targets-file` → `ABA_EXCEL_TARGETS_FILE` → 生产
`/opt/shujuku/shared/aba-excel-targets.json` → 本地
`backups/aba-period-migration-20261214/targets.json`；台账必须 600 权限，
**不要把 file_token 写进源码或命令行历史**。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sync_aba_excel_workbook as excel  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BACKUP_DIR = ROOT / "backups" / "aba-date-order-20261214"
# 上一轮迁移前的本地台账仍含有效 file_token，继续复用（600 权限，不入库）。
DEFAULT_LOCAL_TARGETS = (
    ROOT / "backups" / "aba-period-migration-20261214" / "targets.json"
)
ENV_TARGETS_FILE = excel.ENV_TARGETS_FILE
EXCEL_FILE_NAME = excel.EXCEL_FILE_NAME

# 只保留部门名用于 `--department` 过滤和报错提示；file_token 一律从
# `--targets-file` / `ABA_EXCEL_TARGETS_FILE` / 生产台账 / 本地 600 权限
# 台账读取，禁止写进源码（AGENTS §10.9）。
DEFAULT_DEPARTMENTS = (
    "运营一部（童装1部）",
    "运营三部（女装2部）",
    "运营四部（女装1部）",
    "运营五部（女装3部）",
)


class MigrationError(RuntimeError):
    pass


def _token_of(target: Any) -> str:
    if isinstance(target, str):
        return target.strip()
    if isinstance(target, dict):
        return str(target.get("file_token") or "").strip()
    return ""


def load_targets(
    *,
    targets_file: Path | None = None,
    file_token: str | None = None,
    name: str | None = None,
) -> dict[str, str]:
    """返回 {部门名: file_token}。显式 file_token 优先于台账。

    台账按以下顺序取第一个存在的：
    `--targets-file` → `ABA_EXCEL_TARGETS_FILE` → 生产台账
    `/opt/shujuku/shared/aba-excel-targets.json` → 本地
    `backups/aba-period-migration-20261214/targets.json`。
    任何台账都必须是 600 权限，且不进入代码仓库。
    """
    if file_token:
        return {(name or "指定文件").strip(): file_token.strip()}
    if targets_file is not None:
        candidates = [targets_file]
    else:
        candidates = []
        configured = os.getenv(ENV_TARGETS_FILE, "").strip()
        if configured:
            candidates.append(Path(configured).expanduser())
        candidates.extend([excel.DEFAULT_TARGETS_PATH, DEFAULT_LOCAL_TARGETS])
    path = next((item for item in candidates if item.exists()), None)
    if path is None:
        raise MigrationError(
            "缺少文件 token 台账；请用 --targets-file 指定，或把台账放到 "
            f"{DEFAULT_LOCAL_TARGETS}（600 权限，勿提交）"
        )
    if path.stat().st_mode & 0o077:
        raise MigrationError(f"台账 {path} 权限过宽，必须是 600/400")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not payload:
        raise MigrationError(f"{path} 必须是非空对象: 部门 -> {{file_token}}")
    targets = {
        str(department): _token_of(value)
        for department, value in payload.items()
    }
    missing = [department for department, token in targets.items() if not token]
    if missing:
        raise MigrationError(f"{path} 中这些部门缺少 file_token: {missing}")
    return targets


def select_targets(
    targets: dict[str, str], department: str | None
) -> dict[str, str]:
    if not department:
        return targets
    wanted = department.strip()
    picked = {
        name: token for name, token in targets.items() if wanted in name
    }
    if not picked:
        raise MigrationError(
            f"没有匹配 --department {department!r} 的部门；可选: "
            f"{list(targets) or list(DEFAULT_DEPARTMENTS)}"
        )
    return picked


def _backup_path(backup_dir: Path, name: str) -> Path:
    safe = re.sub(r"[\\/:*?\"<>|]+", "_", name).strip() or "workbook"
    return backup_dir / f"{safe}.xlsx"


def _print_workbook(name: str, summary: dict[str, Any]) -> None:
    weeks = summary.get("weeks") or 0
    print(
        f"  {name}: {weeks} 个周列（{summary.get('first') or '-'} ~ "
        f"{summary.get('last') or '-'}），"
        f"{len(summary.get('sheets') or {})} 张品类页",
        flush=True,
    )
    for sheet, info in (summary.get("sheets") or {}).items():
        print(
            f"    - {sheet}: 周列 {info.get('weeks', weeks)} 个 / "
            f"数据行 {info.get('rows', 0)} 行",
            flush=True,
        )


def migrate_department(
    name: str,
    file_token: str,
    *,
    dry_run: bool = False,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> dict[str, Any]:
    """下载→转换→本地逐页校验→（执行时）备份/上传/回读校验。"""
    with tempfile.TemporaryDirectory(prefix="aba-date-migrate-") as tmp:
        cwd = Path(tmp)
        original = excel.download_excel_retry(
            file_token, Path(EXCEL_FILE_NAME), cwd=cwd
        )
        if not excel.has_category_sheets(original):
            # 一部当前只有空的「搜索词」页，没有可迁移的周列；不改文件。
            print(f"{name}: 没有品类页，无需迁移（文件保持不变）", flush=True)
            return {
                "name": name,
                "changed": False,
                "no_category_sheets": True,
                "dry_run": dry_run,
            }
        converted = cwd / "aba搜索词-dates.xlsx"
        result = excel.convert_to_date_format(original, converted)

        if not result.get("changed"):
            print(f"{name}: 已是日期表头（从早到晚），无需改写", flush=True)
            _print_workbook(name, result)
            return {"name": name, "changed": False, **result}

        # 本地逐页校验：表头日期升序且无期号对照、搜索词页逐格一致、
        # 排名数值按周逐格不串列。
        excel.validate_date_workbook(converted)
        excel.compare_roots_sheet(original, converted)
        excel.compare_category_values(original, converted)
        print(f"{name}: 本地转换校验通过", flush=True)
        _print_workbook(name, result)

        summary: dict[str, Any] = {
            "name": name,
            "changed": True,
            "dry_run": dry_run,
            "weeks": result.get("weeks"),
            "first": result.get("first"),
            "last": result.get("last"),
            "converted_from_period": result.get("converted", False),
            "reordered": result.get("reordered", False),
            "sheets": result.get("sheets"),
        }
        if dry_run:
            print(f"{name}: dry-run 不上传、不创建备份", flush=True)
            return summary

        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = _backup_path(backup_dir, name)
        shutil.copy2(original, backup)
        print(f"{name}: 当前文件已备份到 {backup}", flush=True)

        excel.upload_excel(file_token, converted, cwd=cwd)
        print(f"{name}: 已原位覆盖上传，重新下载校验...", flush=True)

        verify = cwd / "verify.xlsx"
        excel.download_excel_retry(file_token, verify, cwd=cwd)
        if not excel.is_date_format(verify):
            raise MigrationError(f"{name}: 回读文件不是日期表头（从早到晚）")
        verified = excel.validate_date_workbook(verify)
        excel.compare_roots_sheet(backup, verify)
        excel.compare_category_values(backup, verify)
        summary.update(
            {
                "uploaded": True,
                "verified": True,
                "backup": str(backup),
                "verified_weeks": verified.get("weeks"),
                "verified_first": verified.get("first"),
                "verified_last": verified.get("last"),
            }
        )
        print(
            f"{name}: 回读校验通过（{verified.get('weeks')} 周，"
            f"{verified.get('first')} ~ {verified.get('last')}）",
            flush=True,
        )
        return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把部门 aba搜索词.xlsx 周列从「第N期」改回日期表头（从早到晚）"
    )
    parser.add_argument("--targets-file", type=Path)
    parser.add_argument("--file-token")
    parser.add_argument("--name")
    parser.add_argument(
        "--department", help="只处理名称包含该字符串的部门（如 三部）"
    )
    parser.add_argument("--dry-run", action="store_true", help="只预览，不上传")
    parser.add_argument(
        "--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR,
        help=f"执行时的原文件备份目录（默认 {DEFAULT_BACKUP_DIR}）",
    )
    args = parser.parse_args(argv)

    try:
        targets = load_targets(
            targets_file=args.targets_file,
            file_token=args.file_token,
            name=args.name,
        )
        targets = select_targets(targets, args.department)
    except (MigrationError, OSError, json.JSONDecodeError) as error:
        print(f"配置错误: {error}", file=sys.stderr, flush=True)
        return 2

    print(
        f"{'[dry-run] ' if args.dry_run else ''}迁移 {len(targets)} 个文件: "
        + "、".join(targets),
        flush=True,
    )
    results: list[dict[str, Any]] = []
    for name, token in targets.items():
        try:
            results.append(
                migrate_department(
                    name, token, dry_run=args.dry_run, backup_dir=args.backup_dir
                )
            )
        except Exception as error:  # noqa: BLE001 - 任何一步失败立即停，不继续下一个
            print(
                f"{name}: 迁移失败 {type(error).__name__}: {error}",
                file=sys.stderr,
                flush=True,
            )
            print(
                json.dumps(
                    {"ok": False, "failed": name, "completed": results},
                    ensure_ascii=False,
                ),
                flush=True,
            )
            return 1

    print(
        json.dumps(
            {
                "ok": True,
                "dry_run": args.dry_run,
                "backup_dir": str(args.backup_dir) if not args.dry_run else None,
                "results": results,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
