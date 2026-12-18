#!/usr/bin/env python3
"""领星接口用量与瓶颈归属报告（只读）。

用途：回答"到底哪些脚本在调领星、每个接口每天打多少次、慢在限流还是慢在库"，
向领星申请令牌桶/限额时直接引这份数字。

数据来源全部是库内已有观测，不额外请求领星：
  * ``meta.sync_run``          每个任务一次运行：request_count / rows_read / 起止时间
  * ``meta.pipeline_step_run`` 流水线每一步的墙钟耗时（本脚本不读，供人工对照）

瓶颈归属口径（**非循环**，只用三个独立观测量）：
  ``pacing = 请求数 × 本任务配置的最小请求间隔``
  1. ``pacing >= 50% 墙钟``  → **限流**：时间基本花在自己设的节流间隔上，
     提额（或放宽 interval）直接线性缩短。
  2. ``pacing < 50% 墙钟`` 且 ``产出行数 >= 20000`` → **数据量**：时间花在 JSON
     解析、列映射、UPSERT 与历史比对，提额几乎无用，要先优化批写/页大小。
  3. 其余 → **上游/接口**：单次请求本身就慢（报表导出轮询、嵌套 payload、
     接口内部慢查询），提额无用，要靠并行或多接口拆分。

``SEC_PER_REQ`` / ``MS_PER_KROW`` 只是便于横比的辅助列，不参与判定。

用法：
    python scripts/lingxing_usage_report.py
    python scripts/lingxing_usage_report.py --days 30
    python scripts/lingxing_usage_report.py --format csv
"""
from __future__ import annotations

import argparse
import os
import sys
from decimal import Decimal

from check_connection import database_connection

# 判为"限流瓶颈"的 pacing 占比门槛
PACING_SHARE = 0.5
# 判为"数据量瓶颈"的最小产出行数
DATA_BOUND_ROWS = 20000

# job_code -> (领星令牌桶容量, 本仓配置的最小请求间隔秒, 页大小/说明)
# 容量来自 vendor/lingxing/docs/interfaces.jsonl 的 rate_limit 字段（领星文档口径）。
ENDPOINTS: dict[str, tuple[str, float, str]] = {
    "lingxing_advertising_daily": (
        "10（9 个 /pb/openapi/newad/* path 各自独立）", 0.12,
        "59 个账号 × 5 种粒度 × 每天；页 1000",
    ),
    "lingxing_sales_traffic_parent": (
        "1（/basicOpen/report/* 导出任务）", 60.0,
        "每天一个导出任务，实测 15 秒会触发 code=103",
    ),
    "lingxing_fba_inventory": (
        "3（/erp/sc/routing/fba/fbaStock/fbaList）", 1.05,
        "页 1000（受 PG 单条 INSERT 参数上限约束，非接口限制）",
    ),
    "lingxing_local_inventory": (
        "1（/erp/sc/routing/data/local_inventory/inventoryDetails）", 1.05,
        "页 800（领星文档上限 800）",
    ),
    "lingxing_listing": (
        "1（/erp/sc/data/mws/listing）", 1.05, "页 1000（文档上限 1000）",
    ),
    "lingxing_sales_daily": (
        "5（/erp/sc/data/sales_report/sales）", 0.22, "页 1000",
    ),
    "lingxing_profit_daily": (
        "10（/bd/profit/statistics/open/msku/list）", 0.12,
        "一个自然日一次请求，页 10000；不存原始响应",
    ),
    "lingxing_inbound_shipment": (
        "1（/erp/sc/routing/storage/shipment/getInboundShipmentList）", 2.0,
        "页 20（接口强制小页，629 行要 32 次请求）",
    ),
    "lingxing_purchase_plan": (
        "1（/erp/sc/routing/data/local_inventory/getPurchasePlans）", 1.05,
        "页 200",
    ),
    "lingxing_purchase_order": (
        "1（/erp/sc/routing/data/local_inventory/purchaseOrderList）", 1.05,
        "页 200",
    ),
    "lingxing_purchase_receipt": (
        "1（/erp/sc/routing/deliveryReceipt/PurchaseReceiptOrder/getOrderList）",
        1.05, "页 200（文档上限 500）",
    ),
    "lingxing_inbound_order": (
        "1（/erp/sc/routing/storage/inbound/getOrders）", 1.05,
        "页 100（文档上限 200）",
    ),
    "lingxing_purchase_qc": (
        "1（/erp/sc/routing/deliveryReceipt/ReceiptOrderQc/getOrderList）", 1.05,
        "页 200（文档上限 500）；创建+质检双窗口各扫 30 天",
    ),
    "lingxing_purchase_return": (
        "1（/erp/sc/routing/purchase/purchase_return_order/getPurchaseReturnOrderList）",
        1.05, "页 200（文档上限 500）",
    ),
    "lingxing_fba_order_item": (
        "1（/erp/sc/data/mws_report/fbaOrders）", 1.05, "页 1000",
    ),
    "lingxing_fba_return": (
        "1（/erp/sc/data/mws_report/refundOrders）", 1.05, "页 1000",
    ),
    "lingxing_fba_shipment": (
        "1（/erp/sc/data/fba_report/shipmentList）", 1.05,
        "页 100（大页会形成超大事务，刻意压小）",
    ),
    "lingxing_voice_of_buyer": (
        "1（/basicOpen/customerService/voiceOfBuyer/list）", 1.05, "页 1000",
    ),
    "lingxing_product_review": (
        "1（/basicOpen/openapi/service/v3/data/mws/reviews）", 1.05,
        "上游自 2026-10-20 起停采，请求仍照发",
    ),
    "lingxing_supplier": (
        "1（/erp/sc/data/local_inventory/supplier）", 1.05, "105 家一页取完",
    ),
    "lingxing_spu": (
        "1（/erp/sc/routing/storage/spu/spuList）", 1.05, "页 200",
    ),
    "lingxing_product": (
        "1（/erp/sc/routing/data/local_inventory/productList）", 1.05, "页 200",
    ),
    "lingxing_store": ("1（/erp/sc/data/seller/lists）", 1.05, "一页取完"),
    "lingxing_account": ("1（/erp/sc/data/account/lists）", 1.05, "一页取完"),
}
DEFAULT_INTERVAL = 1.05

SQL_SUMMARY = """
SELECT
    job_code,
    COUNT(*)                                                     AS runs,
    COUNT(*) / %(days)s::numeric                                 AS runs_per_day,
    SUM(request_count)                                           AS requests,
    SUM(request_count) / %(days)s::numeric                       AS requests_per_day,
    AVG(request_count)::numeric                                  AS requests_per_run,
    AVG(EXTRACT(EPOCH FROM (finished_at - started_at)))::numeric AS seconds_per_run,
    SUM(rows_read)                                               AS rows_read
FROM meta.sync_run
WHERE started_at > now() - make_interval(days => %(days)s)
  AND finished_at IS NOT NULL
GROUP BY job_code
ORDER BY requests DESC NULLS LAST
"""


def _float(value) -> float | None:
    if value is None:
        return None
    return float(value) if isinstance(value, Decimal) else float(value)


def classify(
    pacing_share: float, rows: int, requests_per_run: float
) -> str:
    if requests_per_run <= 0:
        return "无需接口"
    if requests_per_run < 2:
        # 一两次请求的慢任务（账号、店铺、上游停采的 Review）没有统计意义
        return "小样本"
    if pacing_share >= PACING_SHARE:
        return "限流"
    if rows >= DATA_BOUND_ROWS:
        return "数据量"
    return "上游/接口"


def build_records(rows, days: int) -> list[dict]:
    records: list[dict] = []
    for (
        job_code, runs, runs_per_day, requests, requests_per_day,
        requests_per_run, seconds_per_run, rows_read,
    ) in rows:
        interval = ENDPOINTS.get(job_code, ("", DEFAULT_INTERVAL, ""))[1]
        requests = int(requests or 0)
        rows_read = int(rows_read or 0)
        runs_count = int(runs or 0)
        requests_per_run_value = _float(requests_per_run) or 0.0
        rows_per_run = rows_read / runs_count if runs_count else 0
        # 注意口径：request_count 与 rows_read 是窗口内合计，seconds_per_run
        # 是单次运行均值，所以节流地板必须用"单次运行的请求数"来算。
        total_seconds = _float(seconds_per_run) or 0.0
        pacing_seconds = requests_per_run_value * interval
        records.append(
            {
                "job_code": job_code,
                "runs": runs_count,
                "runs_per_day": _float(runs_per_day) or 0.0,
                "requests": requests,
                "requests_per_day": _float(requests_per_day) or 0.0,
                "requests_per_run": requests_per_run_value,
                "seconds_per_run": total_seconds,
                "rows_read": rows_read,
                "rows_per_run": rows_per_run,
                "pacing_seconds": pacing_seconds,
                "pacing_share": (pacing_seconds / total_seconds) if total_seconds else 0.0,
                "sec_per_req": (
                    total_seconds / requests_per_run_value
                    if requests_per_run_value else None
                ),
                "ms_per_krow": (
                    total_seconds * 1000 / rows_per_run if rows_per_run else None
                ),
                "bottleneck": classify(
                    (pacing_seconds / total_seconds) if total_seconds else 0.0,
                    int(rows_per_run),
                    requests_per_run_value,
                ),
            }
        )
    return records


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--days", type=int, default=14, help="统计窗口，默认 14 天")
    parser.add_argument(
        "--format", choices=("table", "csv"), default="table", help="输出格式"
    )
    parser.add_argument(
        "--profile",
        default=os.getenv("DB_PROFILE", "sync"),
        help="数据库连接 profile，默认 sync（只读查询）",
    )
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days 必须 >= 1")

    with database_connection(profile=args.profile) as connection:
        rows = connection.execute(SQL_SUMMARY, {"days": args.days}).fetchall()

    if not rows:
        print(f"近 {args.days} 天没有 meta.sync_run 记录", file=sys.stderr)
        return 1

    records = build_records(rows, args.days)
    total_requests = sum(item["requests"] for item in records)
    total_day = total_requests / args.days

    if args.format == "csv":
        print(
            "job_code,runs_per_day,requests_per_day,requests_per_run,"
            "seconds_per_run,pacing_share_pct,sec_per_req,ms_per_krow,"
            "bottleneck,request_share_pct"
        )
        for item in records:
            print(
                ",".join(
                    "" if value is None else str(value)
                    for value in (
                        item["job_code"],
                        round(item["runs_per_day"], 2),
                        int(round(item["requests_per_day"])),
                        round(item["requests_per_run"], 1),
                        round(item["seconds_per_run"], 1),
                        round(item["pacing_share"] * 100, 0),
                        None if item["sec_per_req"] is None
                        else round(item["sec_per_req"], 3),
                        None if item["ms_per_krow"] is None
                        else round(item["ms_per_krow"], 2),
                        item["bottleneck"],
                        round(
                            item["requests"] / total_requests * 100, 1
                        ) if total_requests else 0.0,
                    )
                )
            )
        return 0

    print(
        f"== 近 {args.days} 天：合计请求 {total_requests} 次，"
        f"约 {total_day:.0f} 次/天 =="
    )
    print()
    header = (
        f"{'job_code':32}{'次/天':>6}{'请求/天':>9}{'请求/次':>8}"
        f"{'秒/次':>8}{'限流占比':>9}{'秒/请求':>9}{'毫秒/千行':>10}"
        f"{'请求占比':>9}  瓶颈"
    )
    print(header)
    for item in records:
        share = (item["requests"] / total_requests * 100) if total_requests else 0.0
        print(
            f"{item['job_code']:32}"
            f"{item['runs_per_day']:>6.2f}"
            f"{int(round(item['requests_per_day'])):>9}"
            f"{item['requests_per_run']:>8.1f}"
            f"{item['seconds_per_run']:>8.1f}"
            f"{item['pacing_share'] * 100:>8.0f}%"
            f"{(item['sec_per_req'] or 0):>9.3f}"
            f"{(item['ms_per_krow'] or 0):>10.2f}"
            f"{share:>8.1f}%  {item['bottleneck']}"
        )

    print()
    print("== 接口口径（令牌桶容量取自 vendor/lingxing/docs/interfaces.jsonl）==")
    for item in records:
        if not item["requests"]:
            continue
        bucket, interval, note = ENDPOINTS.get(
            item["job_code"], ("未登记", DEFAULT_INTERVAL, "")
        )
        print(
            f"- {item['job_code']}: 容量 {bucket}｜本仓节流 {interval:g} 秒/次｜{note}"
        )
    print()
    print(
        "读法：'限流' 提额或放宽 interval 才有收益；'数据量' 先做批写/页大小优化，"
        "否则申请到的额度会被浪费；'上游/接口' 提额没用，只能并行或换更粗的接口。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
