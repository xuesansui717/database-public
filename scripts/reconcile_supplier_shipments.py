"""One-off reconciliation for supplier shipments deleted in the bots source.

The regular sync is upsert-only: a row deleted (or renumbered) in
``company_bots.supplier_submissions`` never reaches the warehouse through the
incremental watermark.  This tool compares the full source ID set with the
current warehouse facts and soft-deletes the difference (migration 147).

Default is a read-only dry-run.  ``--apply`` writes the soft-delete markers;
it is intentionally *not* called by the pipeline, the owner runs it once.

The comparison itself lives in :func:`sync_company_bots_shipments.
reconcile_source_deletions` so the sync and this tool cannot drift apart.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from check_connection import database_connection
from sync_company_bots_shipments import (
    DEFAULT_MAX_DELETE_RATIO,
    reconcile_source_deletions,
    source_connection,
)


STATUS_LABELS = {
    "accepted": "已审核",
    "needs_input": "待补",
    "rejected": "拒收",
}


def _format_qty(value: float) -> str:
    return f"{value:,.3f}".rstrip("0").rstrip(".")


def _print_plan(plan: dict[str, Any], *, limit: int, dry_run: bool) -> None:
    mode = "dry-run" if dry_run else "apply"
    print(f"供应商送货单源头删除对账（{mode}）")
    print(f"  源库 shipment 提交：{plan['source_submission_ids']}")
    print(f"  仓库当前货单：{plan['warehouse_current_shipments']}")
    print(
        "  源库已不存在："
        f"{plan['missing_shipments']} 单（{plan['missing_ratio']:.2%}），"
        f"明细 {plan['missing_items']} 行，"
        f"发货量 {_format_qty(plan['missing_shipped_qty'])} pcs"
    )
    for status, bucket in plan["by_status"].items():
        print(
            f"    {status}（{STATUS_LABELS.get(status, status)}）："
            f"{bucket['shipments']} 单 / {bucket['items']} 行 / "
            f"{_format_qty(bucket['shipped_qty'])} pcs"
        )
    print(f"  迁移 147 软删列：{'已就绪' if plan['soft_delete_supported'] else '未执行'}")
    if not plan["soft_delete_supported"]:
        print("  注意：列未就绪时 --apply 不会写库，请先应用 sql/147_supplier_shipment_soft_delete.sql")
    if plan.get("restorable_shipments"):
        print(
            f"  曾软删但源库重新出现：{plan['restorable_shipments']} 单"
            "（apply 时恢复为 current）"
        )
    if plan.get("mass_delete_blocked"):
        print(
            "  警告：缺失比例超过 safety 上限，--apply 会被拒绝；"
            "确认源库导出完整后再加 --allow-mass-delete"
        )
    rows = plan["rows"]
    if not rows:
        print("  无需处理：仓库当前行都能在源库找到。")
        return
    shown = rows if limit <= 0 else rows[:limit]
    print(f"  明细（{len(shown)}/{len(rows)}）：")
    print("    source_submission_id,status,last_synced_at,item_count,shipped_qty")
    for row in shown:
        print(
            "    "
            f"{row['source_submission_id']},{row['status']},"
            f"{row['last_synced_at'] or ''},{row['item_count']},"
            f"{_format_qty(row['shipped_qty'])}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "比对 company_bots.supplier_submissions 与 "
            "dwd.fact_supplier_shipment，默认只读预演"
        )
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="写入软删标记（is_current=false/deleted_at/deleted_reason）；默认不写",
    )
    parser.add_argument(
        "--allow-mass-delete",
        action="store_true",
        help=(
            "源库缺失比例超过 --max-delete-ratio 时仍允许 apply；"
            "仅在确认源库导出完整后使用"
        ),
    )
    parser.add_argument(
        "--max-delete-ratio",
        type=float,
        default=DEFAULT_MAX_DELETE_RATIO,
        help=f"单次软删占比上限（默认 {DEFAULT_MAX_DELETE_RATIO:.0%}）",
    )
    parser.add_argument(
        "--target-profile",
        default="sync",
        choices=("sync", "all"),
        help="数仓连接身份：sync（生产写入）/ all（只读预演）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="明细最多打印多少行，0 = 全部",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出机器可读 JSON（含完整明细）",
    )
    args = parser.parse_args(argv)

    if args.apply and args.target_profile != "sync":
        parser.error("--apply 必须使用 --target-profile sync（只读身份不能写）")
    if not 0 <= args.max_delete_ratio <= 1:
        parser.error("--max-delete-ratio 必须在 0~1 之间")

    with database_connection(profile=args.target_profile) as target:
        with source_connection() as source:
            try:
                plan = reconcile_source_deletions(
                    target,
                    source,
                    max_delete_ratio=args.max_delete_ratio,
                    allow_mass_delete=args.allow_mass_delete,
                    dry_run=not args.apply,
                )
            except RuntimeError as error:
                print(f"拒绝执行：{error}", file=sys.stderr)
                return 3

    if args.apply and not plan["soft_delete_supported"]:
        print(
            "拒绝执行：迁移 147 未应用，数仓没有 is_current/deleted_at/"
            "deleted_reason 列；本轮未写入任何行。",
            file=sys.stderr,
        )
        return 4

    if args.json:
        print(json.dumps(plan, ensure_ascii=False, sort_keys=True, default=str))
    else:
        _print_plan(plan, limit=args.limit, dry_run=not args.apply)
        if args.apply:
            print(
                f"  已写入：软删 {plan['applied']} 单，恢复 {plan['restored']} 单"
            )
        else:
            print("  这是 dry-run，未写入任何行；确认后加 --apply。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
