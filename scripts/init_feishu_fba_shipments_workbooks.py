#!/usr/bin/env python3
"""一次性/幂等：为五个运营部门各建一本**独立**飞书工作簿「FBA发货-<部门>」。

为什么单独建：业务要求每本在线表独立存在，不要塞进「商品销售库存总览表」当子表
（2026-11-20 业务确认）。本脚本负责：

1. 按部门建工作簿（已存在则复用 token，不重复创建）；
2. 每本只保留一个子表 `FBA发货`，写好当前 12 列表头；
3. 把 token 写进 `/opt/shujuku/shared/feishu-fba-shipments-targets.json`；
4. 可选 `--cleanup-inventory-sheets`：把误加到五本库存工作簿里的同名子表删掉。

日常同步不调用本脚本（`sync_feishu_fba_shipments.py` 只读 targets 文件）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_feishu_fba_shipments import (  # noqa: E402
    COLUMNS,
    DEFAULT_TARGETS_PATH,
    SHEET_NAME,
    _apply_dropdown,
    _payload,
    _sheet_info,
    list_company_departments,
)
from sync_feishu_parent_asin_operations_daily import run_lark  # noqa: E402

DEFAULT_OWNER_OPEN_ID = "ou_faebe19e448ad7446f4d21453514e42d"  # 员工五（ECS 应用维度）


def _short_department(department: str) -> str:
    return department.split("-", 1)[1] if "-" in department else department


def _workbook_title(department: str) -> str:
    return f"FBA发货-{_short_department(department)}"


def _create_workbook(title: str) -> str:
    payload = {
        "sheets": [{
            "name": SHEET_NAME,
            "mode": "overwrite",
            "header": True,
            "allow_overwrite": True,
            "columns": list(COLUMNS),
            "data": [],
            **_payload(COLUMNS),
        }]
    }
    result = run_lark(
        [
            "sheets", "+workbook-create", "--title", title,
            "--sheets", "-",
        ],
        payload,
    )
    return str(result.get("data", {}).get("spreadsheet", {}).get("spreadsheet_token", ""))


def _ensure_sheet_name(token: str) -> None:
    """新建工作簿默认子表叫 Sheet1，改名为 FBA发货；已有同名则跳过。"""
    result = run_lark(["sheets", "+workbook-info", "--spreadsheet-token", token])
    sheets = result.get("data", {}).get("sheets", [])
    if any(sheet.get("sheet_name") == SHEET_NAME for sheet in sheets):
        return
    if len(sheets) != 1:
        raise RuntimeError(f"{token}: 子表结构非预期，无法确定要改名的子表")
    run_lark([
        "sheets", "+sheet-rename", "--spreadsheet-token", token,
        "--sheet-id", str(sheets[0]["sheet_id"]),
        "--title", SHEET_NAME,
    ])


def _grant_owner(token: str, open_id: str) -> None:
    run_lark([
        "drive", "+member-add", "--token", token, "--type", "sheet",
        "--member-type", "openid", "--member-id", open_id,
        "--perm", "edit", "--yes",
    ])


def _delete_sheet(token: str, sheet_id: str) -> None:
    run_lark([
        "sheets", "+sheet-delete", "--spreadsheet-token", token,
        "--sheet-id", sheet_id, "--yes",
    ])


def init_workbooks(
    targets_path: Path,
    *,
    owner_open_id: str,
    cleanup_inventory_sheets: bool,
    inventory_targets_path: Path | None,
    dry_run: bool,
) -> dict[str, Any]:
    departments = list_company_departments()
    targets = {}
    if targets_path.exists():
        targets = json.loads(targets_path.read_text(encoding="utf-8"))

    created = []
    reused = []
    for department in departments:
        entry = targets.get(department) if isinstance(targets.get(department), dict) else None
        token = str((entry or {}).get("token", ""))
        if token:
            reused.append(department)
            if not dry_run:
                _ensure_sheet_name(token)
            continue
        title = _workbook_title(department)
        print(f"创建独立工作簿: {title}", flush=True)
        if dry_run:
            created.append((department, "<dry-run>"))
            continue
        token = _create_workbook(title)
        if not token:
            raise RuntimeError(f"{title} 创建失败，未返回 spreadsheet_token")
        _grant_owner(token, owner_open_id)
        targets[department] = {"token": token, "title": title}
        created.append((department, token))

    removed = []
    if cleanup_inventory_sheets and inventory_targets_path is not None:
        inventory_targets = json.loads(
            inventory_targets_path.read_text(encoding="utf-8")
        )
        for department in departments:
            entry = inventory_targets.get(department) or {}
            token = str(entry.get("token", ""))
            if not token:
                continue
            info = _sheet_info(token)
            if info is None:
                continue
            print(f"删除库存工作簿里的子表: {department} ({token})", flush=True)
            if not dry_run:
                _delete_sheet(token, str(info["sheet_id"]))
            removed.append(department)

    if not dry_run:
        targets_path.parent.mkdir(parents=True, exist_ok=True)
        targets_path.write_text(
            json.dumps(targets, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        targets_path.chmod(0o600)

    return {
        "targets_path": str(targets_path),
        "created": created,
        "reused": reused,
        "removed_inventory_sheets": removed,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="为五个部门各建一本独立飞书工作簿「FBA发货-<部门>」"
    )
    parser.add_argument("--targets-file", type=Path, default=DEFAULT_TARGETS_PATH)
    parser.add_argument("--owner-open-id", default=DEFAULT_OWNER_OPEN_ID)
    parser.add_argument(
        "--inventory-targets-file", type=Path,
        default=Path("/opt/shujuku/shared/feishu-business-inventory-targets.json"),
    )
    parser.add_argument("--cleanup-inventory-sheets", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    result = init_workbooks(
        args.targets_file,
        owner_open_id=args.owner_open_id,
        cleanup_inventory_sheets=args.cleanup_inventory_sheets,
        inventory_targets_path=args.inventory_targets_file,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
