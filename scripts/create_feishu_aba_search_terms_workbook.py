#!/usr/bin/env python3
"""一次性创建飞书工作簿“aba搜索词”（搜索词 + 排名表），并授权机器人编辑。

用法：
    python3 scripts/create_feishu_aba_search_terms_workbook.py \
        --folder-token <folder_token>

部门工作簿（词根由部门自己维护）：
    python3 scripts/create_feishu_aba_search_terms_workbook.py \
        --folder-token <folder_token> --title aba搜索词-运营一部 --empty

创建完成后把输出的 spreadsheet token 写入服务器 .env 的
FEISHU_ABA_SEARCH_TERMS_TOKEN（部门工作簿写入 ABA_EXTRA_WORKBOOKS）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_feishu_aba_search_terms import (  # noqa: E402
    MAX_COLUMNS,
    RANK_SHEET,
    ROOT_SHEET,
    SPREADSHEET_TOKEN_ENV,
    _column_name,
    run_lark,
)

DEFAULT_TITLE = "aba搜索词"
DEFAULT_CATEGORY = "泳衣"
# +sheet-create 行数上限；数据超出后由同步脚本的 _grow_sheet 自动扩行
SHEET_CREATE_ROWS = 50_000
BOT_OPEN_ID_ENV = "FEISHU_ABA_BOT_OPEN_ID"
DEFAULT_BOT_OPEN_ID = "ou_f3d036ac347897e153c2bab379773cf1"
FOLDER_TOKEN_ENV = "FEISHU_ABA_FOLDER_TOKEN"
SEED_ROOTS = (
    "bathing suit",
    "bathing suits",
    "swim",
    "swim suit",
    "swim suits",
    "swimming",
    "swimsuit",
    "swimsuits",
    "swimwear",
    "tankini",
    "tankinis",
    "bikini",
    "bikinis",
    "rash guard",
    "swimdress",
    "swim dress",
    "rashguard",
)


class AbaCreateError(RuntimeError):
    pass


def _list_folder(folder_token: str, *, identity: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    page_token: str | None = None
    while True:
        params: dict[str, Any] = {"folder_token": folder_token, "page_size": 200}
        if page_token:
            params["page_token"] = page_token
        result = run_lark(
            ["drive", "files", "list", "--params", json.dumps(params, ensure_ascii=False)],
            identity=identity,
        )
        data = result.get("data") or {}
        files.extend(data.get("files") or [])
        if not data.get("has_more"):
            return files
        page_token = data.get("next_page_token")
        if not page_token:
            return files


def _create_workbook(
    folder_token: str,
    title: str,
    *,
    identity: str,
    seed_roots: tuple[str, ...] = SEED_ROOTS,
) -> str:
    sheet_spec: dict[str, Any] = {
        "name": ROOT_SHEET,
        "mode": "overwrite",
        "header": True,
        "allow_overwrite": False,
        "columns": ["词根", "品类"],
    }
    if seed_roots:
        sheet_spec["data"] = [[root, DEFAULT_CATEGORY] for root in seed_roots]
    payload = {"sheets": [sheet_spec]}
    result = run_lark(
        [
            "sheets", "+workbook-create",
            "--title", title,
            "--folder-token", folder_token,
            "--sheets", "-",
        ],
        payload,
        identity=identity,
        retry=False,
    )
    spreadsheet = (result.get("data") or {}).get("spreadsheet") or {}
    token = spreadsheet.get("spreadsheet_token")
    if not token:
        raise AbaCreateError(
            "建表成功但未解析到 spreadsheet_token；返回结构: "
            + ", ".join(sorted((result.get("data") or {})))
        )
    print(f"已创建工作簿: {spreadsheet.get('url')}", flush=True)
    return str(token)


def _create_rank_sheet(token: str, *, identity: str) -> None:
    run_lark(
        [
            "sheets", "+sheet-create",
            "--spreadsheet-token", token,
            "--title", RANK_SHEET,
            "--row-count", str(SHEET_CREATE_ROWS),
            "--col-count", str(MAX_COLUMNS),
        ],
        identity=identity,
    )
    print(f"已创建子表 {RANK_SHEET}: {SHEET_CREATE_ROWS} 行 × {MAX_COLUMNS} 列", flush=True)


def _write_rank_header(token: str, *, identity: str) -> None:
    run_lark(
        [
            "sheets", "+cells-set",
            "--spreadsheet-token", token,
            "--sheet-name", RANK_SHEET,
            "--range", "A1:C1",
            "--cells", "-",
        ],
        [[{"value": value} for value in ("词根", "品类", "搜索词")]],
        identity=identity,
    )


def _freeze_header(token: str, *, identity: str) -> None:
    run_lark(
        [
            "sheets", "+dim-freeze",
            "--spreadsheet-token", token,
            "--sheet-name", RANK_SHEET,
            "--dimension", "row",
            "--count", "1",
        ],
        identity=identity,
    )


def _grant_bot(token: str, bot_open_id: str, *, identity: str) -> None:
    run_lark(
        [
            "drive", "+member-add",
            "--token", token,
            "--type", "sheet",
            "--member-id", bot_open_id,
            "--member-type", "openid",
            "--perm", "edit",
            "--yes",
        ],
        identity=identity,
    )
    print(f"已授权机器人编辑: {bot_open_id}", flush=True)


def create_workbook(
    *,
    folder_token: str,
    title: str = DEFAULT_TITLE,
    bot_open_id: str = DEFAULT_BOT_OPEN_ID,
    identity: str = "user",
    dry_run: bool = False,
    empty: bool = False,
) -> dict[str, Any]:
    if not folder_token:
        raise AbaCreateError(f"缺少 --folder-token 或 {FOLDER_TOKEN_ENV}")
    duplicates = [
        file
        for file in _list_folder(folder_token, identity=identity)
        if file.get("name") == title and file.get("type") == "sheet"
    ]
    if duplicates:
        existing = duplicates[0]
        print(
            f"文件夹中已存在同名工作簿: {existing.get('url')} (token={existing.get('token')})",
            flush=True,
        )
        return {
            "created": False,
            "spreadsheet_token": existing.get("token"),
            "url": existing.get("url"),
        }
    seed_roots: tuple[str, ...] = () if empty else SEED_ROOTS
    if dry_run:
        if empty:
            detail = f"只建 {ROOT_SHEET} 表头（部门自行维护词根），不预建排名子表"
        else:
            detail = (
                f"预填 {len(seed_roots)} 个词根，并新建 {RANK_SHEET} "
                f"{SHEET_CREATE_ROWS}×{MAX_COLUMNS}"
            )
        print(
            f"dry-run: 将在文件夹 {folder_token} 创建 {title!r}，{detail}",
            flush=True,
        )
        return {"created": False, "dry_run": True}

    token = _create_workbook(
        folder_token, title, identity=identity, seed_roots=seed_roots
    )
    try:
        if seed_roots:
            _create_rank_sheet(token, identity=identity)
            _write_rank_header(token, identity=identity)
            _freeze_header(token, identity=identity)
        if bot_open_id:
            _grant_bot(token, bot_open_id, identity=identity)
        else:
            print(
                f"未提供机器人 open_id，跳过授权；请手动把机器人加为可编辑协作者，"
                f"或设置 {BOT_OPEN_ID_ENV} 后重新执行授权",
                flush=True,
            )
    except Exception:
        print(
            f"建表后续步骤失败，已创建的工作簿 token={token}，请检查后手动清理或补授权",
            file=sys.stderr,
            flush=True,
        )
        raise
    return {
        "created": True,
        "spreadsheet_token": token,
        "url": f"https://your-tenant.feishu.cn/sheets/{token}",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="创建飞书 ABA 搜索词工作簿")
    parser.add_argument("--folder-token", default=os.getenv(FOLDER_TOKEN_ENV))
    parser.add_argument("--title", default=DEFAULT_TITLE)
    parser.add_argument(
        "--bot-open-id",
        default=os.getenv(BOT_OPEN_ID_ENV, DEFAULT_BOT_OPEN_ID),
    )
    parser.add_argument("--identity", default="user", choices=("user", "bot"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--empty",
        action="store_true",
        help="只建“搜索词”表头和授权（部门工作簿用，词根由部门自己维护）",
    )
    args = parser.parse_args()
    try:
        result = create_workbook(
            folder_token=args.folder_token or "",
            title=args.title,
            bot_open_id=args.bot_open_id,
            identity=args.identity,
            dry_run=args.dry_run,
            empty=args.empty,
        )
    except AbaCreateError as error:
        print(str(error), file=sys.stderr)
        return 2
    if result.get("spreadsheet_token"):
        print(json.dumps(result, ensure_ascii=False))
        print(
            f"请把 {SPREADSHEET_TOKEN_ENV}={result['spreadsheet_token']} "
            "写入服务器 /opt/shujuku/shared/.env",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
