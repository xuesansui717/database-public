#!/usr/bin/env python3
"""探测领星分页/节流上限（**只读**，不写库）。

为什么需要它：`PAGE_SIZE` 这类常量如果小于接口真实上限，就会白白多打几倍
请求（例如发货单 20/页，629 行要 32 次请求）。但**不能凭猜改常量**——
分页过大可能被接口静默截断、返回空列表或直接报错，所以改动前先探测。

本脚本只用 `LingxingClient.request` 发只读查询，不触碰 `database_connection`，
不写 ODS/STG，可随时在生产 ECS 上安全运行。

用法：
    python scripts/probe_endpoint_limits.py --endpoint inbound_shipment \\
        --start-date 2026-10-01 --end-date 2026-11-13 --sizes 20,200,500
    python scripts/probe_endpoint_limits.py --endpoint fba_inventory --throttle 0.35 --rounds 8
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import date, timedelta
from typing import Any

from lingxing_sdk import LingxingClient


def _date(value: str) -> date:
    return date.fromisoformat(value)


def _default_window(days: int = 45) -> tuple[date, date]:
    end = date.today()
    return end - timedelta(days=days), end


def build_body(
    endpoint: str, *, start: date, end: date, offset: int, length: int
) -> dict[str, Any]:
    """按各同步脚本的真实 body 复刻请求参数（改常量时请同步这里）。"""
    if endpoint == "inbound_shipment":
        return {
            "time_type": 2,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "offset": offset,
            "length": length,
            "is_delete": 0,
        }
    if endpoint == "receipt":
        return {
            "date_type": 4,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "offset": offset,
            "length": length,
        }
    if endpoint == "inbound_order":
        return {
            "search_field_time": "increment_time",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "offset": offset,
            "length": length,
        }
    if endpoint == "purchase_order":
        return {
            "search_field_time": "update_time",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "offset": offset,
            "length": length,
        }
    if endpoint == "qc":
        # 质检单只接受 date_type=3（创建时间）或 1（质检时间）；传 4 会回
        # code=500 内部错误（2026-11-13 实测），不要按收货单的枚举套用。
        return {
            "date_type": 3,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "offset": offset,
            "length": length,
        }
    if endpoint == "purchase_return":
        return {
            "search_field_time": "create_time",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "offset": offset,
            "length": length,
        }
    if endpoint == "fba_shipment":
        return {
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "offset": offset,
            "length": length,
        }
    if endpoint == "fba_inventory":
        # FBA 库存要求 sid 列表；探针只验证节流，sid 由调用方用 --sid 传入。
        return {"offset": offset, "length": length}
    raise SystemExit(f"未知 endpoint: {endpoint}")


ENDPOINTS = {
    "inbound_shipment": "/erp/sc/routing/storage/shipment/getInboundShipmentList",
    "receipt": "/erp/sc/routing/deliveryReceipt/PurchaseReceiptOrder/getOrderList",
    "inbound_order": "/erp/sc/routing/storage/inbound/getOrders",
    "purchase_order": "/erp/sc/routing/data/local_inventory/purchaseOrderList",
    "qc": "/erp/sc/routing/deliveryReceipt/ReceiptOrderQc/getOrderList",
    "purchase_return":
        "/erp/sc/routing/purchase/purchase_return_order/getPurchaseReturnOrderList",
    "fba_shipment": "/erp/sc/data/fba_report/shipmentList",
    "fba_inventory": "/erp/sc/routing/fba/fbaStock/fbaList",
}


def _rows(response: Any) -> list[dict]:
    data = response.data
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("list", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


async def probe_page_sizes(
    client: LingxingClient,
    endpoint: str,
    *,
    start: date,
    end: date,
    sizes: list[int],
    sid: str | None,
    interval: float,
) -> int:
    path = ENDPOINTS[endpoint]
    print(f"== 分页上限探测: {endpoint} -> {path}")
    print(f"   窗口: {start} ~ {end}   节流: {interval:g}s")
    print(f"{'length':>8}{'返回行数':>10}{'total':>10}{'耗时(s)':>10}  结果")
    failures = 0
    baseline: int | None = None
    for index, size in enumerate(sizes):
        if index:
            await asyncio.sleep(interval)
        body = build_body(endpoint, start=start, end=end, offset=0, length=size)
        if sid:
            body["sid"] = sid
        started = time.monotonic()
        try:
            response = await client.request("POST", path, body=body)
        except Exception as error:  # noqa: BLE001 - 探测脚本，异常即结论
            print(f"{size:>8}{'-':>10}{'-':>10}{'-':>10}  异常 {type(error).__name__}: {error}")
            failures += 1
            continue
        elapsed = time.monotonic() - started
        rows = _rows(response)
        total = response.total if hasattr(response, "total") else None
        if rows and baseline is None:
            baseline = len(rows) if size == sizes[0] else None
        verdict = "OK"
        if not response.ok:
            verdict = f"接口报错 code={response.code} {response.message[:60]}"
            failures += 1
        elif not rows:
            verdict = "返回空列表（可能被静默截断，勿采用）"
            failures += 1
        elif len(rows) < size and size > (sizes[0]):
            verdict = f"只回 {len(rows)} 行，小于 length（上限可能就在这附近）"
        print(
            f"{size:>8}{len(rows):>10}"
            f"{(total if total is not None else '-'):>10}{elapsed:>10.2f}  {verdict}"
        )
    return failures


async def probe_throttle(
    client: LingxingClient,
    endpoint: str,
    *,
    start: date,
    end: date,
    length: int,
    interval: float,
    rounds: int,
    sid: str | None,
) -> int:
    """用指定间隔连打 rounds 次，验证是否会触发 3001008/103。"""
    path = ENDPOINTS[endpoint]
    print(f"== 节流探测: {endpoint} 间隔 {interval:g}s × {rounds} 次")
    failures = 0
    last = 0.0
    for index in range(1, rounds + 1):
        wait = last + interval - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        last = time.monotonic()
        body = build_body(endpoint, start=start, end=end, offset=0, length=length)
        if sid:
            body["sid"] = sid
        try:
            response = await client.request("POST", path, body=body)
        except Exception as error:  # noqa: BLE001
            print(f"  #{index} 异常 {type(error).__name__}: {error}")
            failures += 1
            continue
        ok = response.ok
        print(
            f"  #{index} code={response.code} rows={len(_rows(response))}"
            + ("" if ok else f" message={response.message[:70]}")
        )
        if not ok:
            failures += 1
    print(
        "  结论: "
        + (
            "全部成功，该间隔可用"
            if not failures
            else f"{failures}/{rounds} 次被限流，请放慢间隔"
        )
    )
    return failures


async def main_async(args: argparse.Namespace) -> int:
    if args.endpoint not in ENDPOINTS:
        raise SystemExit(f"--endpoint 必须是: {', '.join(sorted(ENDPOINTS))}")
    start, end = (
        (date.fromisoformat(args.start_date), date.fromisoformat(args.end_date))
        if args.start_date and args.end_date
        else _default_window(args.days)
    )
    if end < start:
        raise SystemExit("--end-date 必须不早于 --start-date")

    client = LingxingClient(default_timeout=120)
    try:
        failures = 0
        if args.sizes:
            sizes = sorted({int(item) for item in args.sizes.split(",") if item.strip()})
            failures += await probe_page_sizes(
                client,
                args.endpoint,
                start=start,
                end=end,
                sizes=sizes,
                sid=args.sid,
                interval=args.interval,
            )
        if args.throttle is not None:
            failures += await probe_throttle(
                client,
                args.endpoint,
                start=start,
                end=end,
                length=args.throttle_length,
                interval=args.throttle,
                rounds=args.rounds,
                sid=args.sid,
            )
        return 1 if failures else 0
    finally:
        await client.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--endpoint", required=True, choices=sorted(ENDPOINTS))
    parser.add_argument("--start-date", help="窗口开始（默认 45 天前）")
    parser.add_argument("--end-date", help="窗口结束（默认今天）")
    parser.add_argument("--days", type=int, default=45, help="未指定窗口时的回看天数")
    parser.add_argument("--sizes", help="分页大小候选，逗号分隔，例如 20,200,500")
    parser.add_argument(
        "--interval", type=float, default=2.0, help="分页探测时两次请求的间隔，默认 2s"
    )
    parser.add_argument(
        "--throttle", type=float, default=None, help="节流探测使用的间隔（秒）"
    )
    parser.add_argument(
        "--throttle-length", type=int, default=20, help="节流探测用的页大小"
    )
    parser.add_argument("--rounds", type=int, default=8, help="节流探测轮数")
    parser.add_argument("--sid", help="店铺 sid（FBA 库存等按店铺查询的接口必填）")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
