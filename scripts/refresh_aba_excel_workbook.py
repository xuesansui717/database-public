#!/usr/bin/env python3
"""刷新飞书上的 `aba搜索词.xlsx`（Excel 版工作簿）。

流程：
1. 用飞书导出接口导出在线工作簿（搜索词 + 泳衣 + 最近几周连衣裙）；
2. 下载现有的 `aba搜索词.xlsx` 作为历史底表；
3. 合并出完整年度版 Excel（连衣裙追加新周，泳衣/搜索词覆盖）；
4. 用原 file_token 原位覆盖上传，保持文件名和链接不变。

机器人身份需要：
- 在线工作簿的导出权限（sheets read + drive export）；
- Excel 文件的下载/上传权限（已在 2026-11-06 实测通过）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_feishu_aba_search_terms import SPREADSHEET_TOKEN_ENV  # noqa: E402
from update_aba_excel_workbook import UpdateError, update_workbook  # noqa: E402

EXCEL_TOKEN_ENV = "FEISHU_ABA_EXCEL_FILE_TOKEN"
EXCEL_FILE_NAME = "aba搜索词.xlsx"
LARK_TIMEOUT_SECONDS = 900


class RefreshError(RuntimeError):
    pass


def _run_lark(arguments: list[str], *, cwd: Path) -> dict[str, Any]:
    command = ["lark-cli", *arguments, "--format", "json"]
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            text=True,
            capture_output=True,
            timeout=LARK_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise RefreshError(f"lark-cli 超时: {' '.join(arguments)}") from error
    output = result.stdout or ""
    message = result.stderr[-3000:] or output[-3000:]
    if result.returncode != 0:
        raise RefreshError(message or f"lark-cli 失败: {result.returncode}")
    start = output.find("{")
    if start < 0:
        raise RefreshError(f"lark-cli 返回非 JSON: {output[-1000:]}")
    try:
        return json.loads(output[start:])
    except json.JSONDecodeError as error:
        raise RefreshError(f"lark-cli 返回非 JSON: {error}; {output[-1000:]}")


def _saved_path(result: dict[str, Any], cwd: Path) -> Path:
    value = (result.get("data") or {}).get("saved_path")
    if not value:
        raise RefreshError(f"lark-cli 未返回 saved_path: {result}")
    path = Path(value)
    return path if path.is_absolute() else cwd / path


def _md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def refresh_aba_excel_workbook(
    *,
    spreadsheet_token: str | None = None,
    excel_token: str | None = None,
    verify: bool = False,
) -> dict[str, Any]:
    spreadsheet_token = (
        spreadsheet_token or os.getenv(SPREADSHEET_TOKEN_ENV, "").strip()
    )
    excel_token = excel_token or os.getenv(EXCEL_TOKEN_ENV, "").strip()
    if not spreadsheet_token:
        raise RefreshError(f"缺少 {SPREADSHEET_TOKEN_ENV}（在线工作簿 token）")
    if not excel_token:
        raise RefreshError(f"缺少 {EXCEL_TOKEN_ENV}（Excel 文件 token）")

    with tempfile.TemporaryDirectory(prefix="aba-excel-") as tmp:
        cwd = Path(tmp)
        print("导出在线工作簿...", flush=True)
        export = _run_lark(
            [
                "drive", "+export",
                "--doc-type", "sheet",
                "--token", spreadsheet_token,
                "--file-extension", "xlsx",
                "--output-dir", ".",
                "--file-name", "aba-workbook",
                "--overwrite",
                "--as", "bot",
            ],
            cwd=cwd,
        )
        exported_path = _saved_path(export, cwd)

        print("下载现有 Excel...", flush=True)
        download = _run_lark(
            [
                "drive", "+download",
                "--file-token", excel_token,
                "--output", f"./{EXCEL_FILE_NAME}",
                "--overwrite",
                "--as", "bot",
            ],
            cwd=cwd,
        )
        previous_path = _saved_path(download, cwd)

        print("合并新周...", flush=True)
        output_path = cwd / "aba搜索词-new.xlsx"
        try:
            summary = update_workbook(previous_path, exported_path, output_path)
        except UpdateError as error:
            raise RefreshError(str(error)) from error
        summary["previous_md5"] = _md5(previous_path)
        summary["output_md5"] = _md5(output_path)

        print("上传覆盖 Excel...", flush=True)
        upload = _run_lark(
            [
                "drive", "+upload",
                "--file", f"./{output_path.name}",
                "--file-token", excel_token,
                "--name", EXCEL_FILE_NAME,
                "--as", "bot",
            ],
            cwd=cwd,
        )

        if verify:
            print("回读校验...", flush=True)
            verify_path = cwd / "verify.xlsx"
            _run_lark(
                [
                    "drive", "+download",
                    "--file-token", excel_token,
                    "--output", "./verify.xlsx",
                    "--overwrite",
                    "--as", "bot",
                ],
                cwd=cwd,
            )
            if _md5(verify_path) != summary["output_md5"]:
                raise RefreshError("回读 md5 与新文件不一致")

        return {
            "uploaded": True,
            "file_token": excel_token,
            "file_name": EXCEL_FILE_NAME,
            "file_url": (upload.get("data") or {}).get("url"),
            "sheets": summary["sheets"],
            "dress": summary["dress"],
            "size_bytes": summary["size_bytes"],
            "md5": summary["output_md5"],
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="刷新飞书 aba搜索词 Excel 工作簿")
    parser.add_argument("--spreadsheet-token")
    parser.add_argument("--excel-token")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    try:
        summary = refresh_aba_excel_workbook(
            spreadsheet_token=args.spreadsheet_token,
            excel_token=args.excel_token,
            verify=args.verify,
        )
    except RefreshError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
