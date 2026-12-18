#!/usr/bin/env python3
"""把飞书《采购订单进度跟踪》的「类型」一次性写回领星采购单单据备注。

背景（2026-11-12 业务要求）：该字段以后在领星维护，飞书不再维护，
因此需要把飞书里已有的取值搬到领星采购单备注，作为历史的唯一载体。

⚠️ 这是本项目第一条「写回领星」能力，边界见 AGENTS.md §10.1：
   - 只允许人工显式触发（默认 dry-run，必须 `--execute` 才写）；
   - 不并入夜间流水线；
   - 每次写库留痕到 meta.lingxing_write_log（迁移 100_lingxing_write_log.sql）。

接口：POST /basicOpen/purchase/orderModifyRemark（令牌桶容量 1）
      body {"order_sns": ["PO..."], "value": "备注"}
      注意 value 是**整段覆盖**，不是追加。

安全策略：
  1. 写前实时读领星当前 remark（不用数据库缓存），
     非空且未加 `--allow-overwrite` 的一律跳过——不冲掉人工备注；
  2. 飞书同一采购单号出现多种类型（冲突）→ 跳过并报告，不猜；
  3. 类型为空 / 采购单号为空 → 跳过；
  4. 目标值与现值相同 → 不调用接口；
  5. 每单一次请求，节流 1.05s，失败继续跑完再汇总非零退出。

用法：
    # 预演（默认）：只打印计划，不写领星
    python scripts/push_purchase_order_remark.py \
        --base-token <base_token> --view-id <view_id>

    # 真正写入
    python scripts/push_purchase_order_remark.py \
        --base-token <base_token> --view-id <view_id> --execute

    # 只处理指定单号（灰度）
    ... --only PO261006010 --only PO261023015
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

from psycopg.types.json import Jsonb

from check_connection import database_connection
from lingxing_sdk import LingxingClient
from sync_lingxing_catalog import RateLimitedLingxingClient
from sync_lingxing_purchase import ORDER_ENDPOINT, _records

REMARK_ENDPOINT = "/basicOpen/purchase/orderModifyRemark"
DEFAULT_FIELD = "类型"
# 领星同一 path 不允许并发；1.05s 与现有同步器保持一致。
MINIMUM_INTERVAL = 1.05
# 采购单查询接口单页上限 200（含 item_list 子表）。
LOOKUP_PAGE_SIZE = 100
# 实时读领星采购单时用的创建日期窗口：覆盖全部历史采购单。
LOOKUP_START = date(2020, 1, 1)


# ───────────────────────── 飞书读取 ─────────────────────────


def _read_feishu_rows(
    base_token: str, table_id: str, view_id: str | None
) -> tuple[list[str], list[list[Any]]]:
    """分页读取飞书表全部行，返回 (字段名, 行数据) 的原始投影。"""
    rows: list[list[Any]] = []
    names: list[str] = []
    offset = 0
    while True:
        command = [
            "lark-cli", "base", "+record-list",
            "--base-token", base_token,
            "--table-id", table_id,
            "--offset", str(offset),
            "--limit", "200",
            "--format", "json",
            "--as", "user",
        ]
        if view_id:
            command += ["--view-id", view_id]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"lark-cli 读取失败: {result.stderr.strip()[:300]}")
        start = result.stdout.find("{")
        if start < 0:
            raise RuntimeError("lark-cli 未返回 JSON")
        payload = json.loads(result.stdout[start:])
        if not payload.get("ok"):
            raise RuntimeError(f"飞书读取失败: {payload.get('error')}")
        data = payload["data"]
        names = data.get("fields") or names
        chunk = data.get("data") or []
        rows.extend(chunk)
        if not data.get("has_more") or not chunk:
            break
        offset += len(chunk)
    return names, rows


def _flat(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "/".join(part for part in (_flat(item) for item in value) if part)
    if isinstance(value, dict):
        return str(value.get("name") or value.get("text") or value.get("value") or "")
    return str(value).strip()


def build_feishu_plan(
    names: list[str], rows: list[list[Any]], field: str
) -> tuple[dict[str, str], dict[str, set[str]], list[str]]:
    """从飞书行里抽取 {采购单号: 类型}；返回 (映射, 冲突, 无单号行)。"""
    try:
        sn_idx = names.index("采购单号")
        type_idx = names.index(field)
    except ValueError as error:
        raise RuntimeError(f"飞书表缺少必要列: {error}") from error

    mapping: dict[str, str] = {}
    conflicts: dict[str, set[str]] = {}
    no_sn: list[str] = []
    for row in rows:
        order_sn = _flat(row[sn_idx])
        value = _flat(row[type_idx])
        if not order_sn:
            no_sn.append(value)
            continue
        if not value:
            continue
        seen = mapping.get(order_sn)
        if seen is None:
            mapping[order_sn] = value
        elif seen != value:
            conflicts.setdefault(order_sn, {seen}).add(value)
    for order_sn in conflicts:
        mapping.pop(order_sn, None)
    return mapping, conflicts, no_sn


# ───────────────────────── 领星实时读取 ─────────────────────────


async def fetch_current_remarks(api: RateLimitedLingxingClient, order_sns: list[str]) -> dict[str, str]:
    """实时读领星采购单，返回 {order_sn: 当前备注}。"""
    current: dict[str, str] = {}
    end = date.today() + timedelta(days=1)
    for start in range(0, len(order_sns), LOOKUP_PAGE_SIZE):
        chunk = order_sns[start:start + LOOKUP_PAGE_SIZE]
        offset = 0
        while True:
            body = {
                "search_field_time": "create_time",
                "start_date": LOOKUP_START.isoformat(),
                "end_date": end.isoformat(),
                "offset": offset,
                "length": LOOKUP_PAGE_SIZE,
                "order_sn": chunk,
            }
            response = await api.request("POST", ORDER_ENDPOINT, body=body)
            records = _records(response, ORDER_ENDPOINT)
            for record in records:
                order_sn = str(record.get("order_sn") or "").strip()
                if order_sn:
                    current[order_sn] = str(record.get("remark") or "").strip()
            if len(records) < LOOKUP_PAGE_SIZE:
                break
            offset += len(records)
    return current


# ───────────────────────── 写入与留痕 ─────────────────────────


def _log_write(
    order_sn: str,
    old_value: str,
    new_value: str,
    *,
    job: str,
    success: bool,
    response: dict[str, Any] | None = None,
    error_message: str = "",
) -> None:
    try:
        with database_connection(profile="sync") as connection:
            connection.execute(
                """
                INSERT INTO meta.lingxing_write_log (
                    api_path, order_sn, old_value, new_value,
                    request_body, response_body, request_id,
                    success, error_message, run_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    REMARK_ENDPOINT, order_sn, old_value, new_value,
                    Jsonb({"order_sns": [order_sn], "value": new_value}),
                    Jsonb(response) if response is not None else None,
                    (response or {}).get("request_id"),
                    success, error_message or None, job,
                ),
            )
            connection.commit()
    except Exception as error:  # 留痕失败不掩盖写入结果，但要吼出来
        print(f"  ! 审计日志写入失败 {order_sn}: {type(error).__name__}: {error}")


async def execute_writes(api: RateLimitedLingxingClient, plan: list[tuple[str, str, str]], job: str) -> dict[str, int]:
    stats = {"written": 0, "failed": 0}
    total = len(plan)
    for index, (order_sn, old_value, new_value) in enumerate(plan, 1):
        try:
            response = await api.request("POST", REMARK_ENDPOINT, body={"order_sns": [order_sn], "value": new_value})
            raw = response.dict() if hasattr(response, "dict") else {}
            ok = raw.get("code") == 0
            if ok:
                stats["written"] += 1
            else:
                stats["failed"] += 1
            _log_write(order_sn, old_value, new_value, job=job, success=ok,
                       response=raw, error_message="" if ok else str(raw.get("message") or raw.get("msg") or ""))
            print(f"[{index}/{total}] {order_sn} → {new_value} "
                  f"{'OK' if ok else 'FAIL ' + str(raw.get('code'))}")
            if not ok:
                print(f"    {json.dumps(raw, ensure_ascii=False)[:300]}")
        except Exception as error:
            stats["failed"] += 1
            _log_write(order_sn, old_value, new_value, job=job, success=False,
                       error_message=f"{type(error).__name__}: {error}")
            print(f"[{index}/{total}] {order_sn} → {new_value} FAIL {type(error).__name__}: {error}")
        time.sleep(0)  # 让出事件循环（节流由 RateLimitedLingxingClient 负责）
    return stats


# ───────────────────────── 主流程 ─────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把飞书采购单「类型」写回领星采购单备注")
    parser.add_argument("--base-token", default=os.getenv("FEISHU_PURCHASE_TRACK_BASE_TOKEN", ""),
                        help="飞书 Base token（也可用环境变量 FEISHU_PURCHASE_TRACK_BASE_TOKEN）")
    parser.add_argument("--table-id", help="飞书表 table_id（tbl...）；用 --rows-json 时可省略")
    parser.add_argument("--view-id", help="只读某个视图（推荐，按运营日常视图取数）")
    parser.add_argument("--field", default=DEFAULT_FIELD, help=f"飞书字段名，默认 {DEFAULT_FIELD}")
    parser.add_argument("--only", action="append", help="只处理指定采购单号，可重复")
    parser.add_argument("--resolve", action="append", default=[],
                        help="人工裁决飞书冲突，格式 PO123=类型，可重复；会覆盖飞书取值")
    parser.add_argument("--limit", type=int, help="最多处理多少单（灰度用）")
    parser.add_argument("--allow-overwrite", action="store_true",
                        help="允许覆盖领星里已存在的非空备注（默认跳过）")
    parser.add_argument("--plan-out", help="把写入计划写成 JSON 文件，便于复核")
    parser.add_argument("--rows-json", help="不读飞书，改用本地导出的 {\"fields\":[...],\"rows\":[[...]]} 快照")
    parser.add_argument("--execute", action="store_true", help="真正写入领星（默认 dry-run）")
    return parser


async def _run(args: argparse.Namespace) -> int:
    if not args.rows_json and not args.base_token:
        print("缺少 --base-token（或 FEISHU_PURCHASE_TRACK_BASE_TOKEN）/ --rows-json")
        return 2

    if args.rows_json:
        snapshot = json.loads(Path(args.rows_json).read_text(encoding="utf-8"))
        names, rows = snapshot["fields"], snapshot["rows"]
        print(f"读取本地快照 {args.rows_json}")
    else:
        names, rows = _read_feishu_rows(args.base_token, args.table_id, args.view_id)
    mapping, conflicts, no_sn = build_feishu_plan(names, rows, args.field)
    for item in args.resolve:
        order_sn, _, value = item.partition("=")
        order_sn, value = order_sn.strip(), value.strip()
        if not order_sn or not value:
            raise SystemExit(f"--resolve 格式错: {item}（应为 PO123=类型）")
        mapping[order_sn] = value
        conflicts.pop(order_sn, None)
        print(f"人工裁决：{order_sn} → {value}")
    print(f"飞书：{len(rows)} 行，抽取到 {len(mapping)} 个唯一采购单号（{args.field} 非空）")
    if no_sn:
        print(f"跳过：{len(no_sn)} 行没有采购单号")
    if conflicts:
        print(f"跳过：{len(conflicts)} 个单号在飞书里有多个不同取值，需人工确认：")
        for order_sn, values in conflicts.items():
            print(f"  {order_sn}: {' / '.join(sorted(values))}")

    order_sns = sorted(mapping)
    if args.only:
        wanted = {sn.strip() for sn in args.only if sn.strip()}
        order_sns = [sn for sn in order_sns if sn in wanted]
        print(f"--only 过滤后：{len(order_sns)} 单")

    client = LingxingClient(default_timeout=60)
    api = RateLimitedLingxingClient(client, minimum_interval=MINIMUM_INTERVAL)
    try:
        current = await fetch_current_remarks(api, order_sns) if order_sns else {}
        missing = [sn for sn in order_sns if sn not in current]
        if missing:
            print(f"警告：{len(missing)} 个单号在领星查不到（已跳过）：{missing[:5]}")

        plan: list[tuple[str, str, str]] = []
        skipped_nonempty: list[tuple[str, str, str]] = []
        skipped_same = 0
        for order_sn in order_sns:
            if order_sn not in current:
                continue
            old_value = current[order_sn]
            new_value = mapping[order_sn]
            if old_value == new_value:
                skipped_same += 1
                continue
            if old_value and not args.allow_overwrite:
                skipped_nonempty.append((order_sn, old_value, new_value))
                continue
            plan.append((order_sn, old_value, new_value))

        if args.limit:
            plan = plan[: args.limit]

        print(f"\n计划写入 {len(plan)} 单；跳过：备注已是同值 {skipped_same}，"
              f"备注非空 {len(skipped_nonempty)}，领星查不到 {len(missing)}")
        if skipped_nonempty:
            print("（备注非空的单，需人工确认后加 --allow-overwrite）：")
            for order_sn, old_value, new_value in skipped_nonempty[:20]:
                print(f"  {order_sn}: '{old_value[:40]}' → '{new_value}'")
            if len(skipped_nonempty) > 20:
                print(f"  ... 其余 {len(skipped_nonempty) - 20} 单")
        print("\n前 10 条计划：")
        for order_sn, old_value, new_value in plan[:10]:
            print(f"  {order_sn}: '{old_value}' → '{new_value}'")

        if args.plan_out:
            Path(args.plan_out).write_text(
                json.dumps(
                    [
                        {"order_sn": sn, "old_remark": old, "new_remark": new}
                        for sn, old, new in plan
                    ],
                    ensure_ascii=False, indent=2,
                ),
                encoding="utf-8",
            )
            print(f"计划已写入 {args.plan_out}")

        if not args.execute:
            print("\n[dry-run] 未写入领星。确认无误后加 --execute。")
            return 0
        if not plan:
            print("\n没有需要写入的单。")
            return 0

        job = f"purchase_remark_{time.strftime('%Y%m%d-%H%M%S')}"
        print(f"\n开始写入领星，job={job}，{len(plan)} 单，预计 {len(plan) * MINIMUM_INTERVAL / 60:.1f} 分钟")
        stats = await execute_writes(api, plan, job)
        print(f"\n完成：成功 {stats['written']}，失败 {stats['failed']}")
        if stats["written"]:
            print("提示：领星备注已变，DWD 会在下一轮 sync-purchase（每小时）随 update_time 窗口刷新；"
                  "要立刻看可执行 python scripts/data_platform.py sync-purchase --orders-only")
        return 1 if stats["failed"] else 0
    finally:
        await client.close()


def main() -> None:
    args = _build_parser().parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
