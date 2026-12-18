#!/usr/bin/env python3
"""领星接口的容量表、节流间隔与请求预算——**单一事实来源**。

以前每个同步脚本各自硬编码 `minimum_interval=1.05`，结果是：

* 容量 1 的接口（大多数 `/erp/sc/*`）用 1.05 秒是对的；
* 容量 3 的 `/erp/sc/routing/fba/fbaStock/fbaList` 也按 1.05 秒发，白等 2/3 的时间；
* 容量 5 的销量接口在某个脚本里单独写了 0.22 秒，参数散落在代码里，
  没人知道还有哪些接口的余量没吃满。

本模块把这些集中成一张表，改一处即全平台生效：

* 容量 → 间隔：`interval = 1.05 / 容量`（下限 0.12 秒，避免突发）。
  这正是"容量 5 → 0.22 秒"那条经验公式的推广；文档没列的 path 保守按容量 1。
* 可用环境变量统一放慢，不用改代码：
  `LINGXING_MIN_INTERVAL_FACTOR`（默认 1.0，>1 放慢，例如领星临时收紧时设 2）
  `LINGXING_MIN_INTERVAL_FLOOR`（默认 0，全局下限秒数）
* 单次任务的请求预算：`LINGXING_MAX_REQUESTS_PER_RUN`（默认 0 = 不限）。
  超出即抛错——防止某个 bug（例如循环条件写错）把接口额度打穿，
  这个问题在 2026-11-09 的库存限流事故里真实出现过。

容量数据来源：`vendor/lingxing/docs/interfaces.jsonl` 的 `rate_limit` 字段
（领星开放平台文档的"令牌桶容量"）。领星调额后只需更新 `CAPACITY_BY_PATH`。
"""
from __future__ import annotations

import os
from typing import Any

# 容量 1 接口的间隔，也是未知 path 的保守默认值（AGENTS.md §10.12：不得调小）。
BASE_INTERVAL = 1.05
# 任何接口都不快于这个间隔，避免"容量 10 就全速"造成突发。
MIN_INTERVAL = 0.12

# path -> 领星文档口径的令牌桶容量
CAPACITY_BY_PATH: dict[str, int] = {
    # 广告：9 个 path 各自容量 10
    "/basicOpen/baseData/account/list": 10,
    "/pb/openapi/newad/spCampaigns": 10,
    "/pb/openapi/newad/hsaCampaigns": 10,
    "/pb/openapi/newad/sdCampaigns": 10,
    "/pb/openapi/newad/spCampaignReports": 10,
    "/pb/openapi/newad/hsaCampaignReports": 10,
    "/pb/openapi/newad/sdCampaignReports": 10,
    "/pb/openapi/newad/spProductAdReports": 10,
    "/pb/openapi/newad/sdProductAdReports": 10,
    "/pb/openapi/newad/spAdGroups": 10,
    # 销量与 FBA 库存是少数容量 >1 的业务接口
    "/erp/sc/data/sales_report/sales": 5,
    "/erp/sc/routing/fba/fbaStock/fbaList": 3,
    # 利润统计：文档令牌桶容量 10（按日逐请求，页 10000）
    "/bd/profit/statistics/open/msku/list": 10,
    # 商品与店铺主数据
    "/erp/sc/data/seller/lists": 1,
    "/erp/sc/routing/storage/spu/spuList": 1,
    "/erp/sc/routing/data/local_inventory/productList": 1,
    "/erp/sc/data/mws/listing": 1,
    "/erp/sc/data/account/lists": 1,
    # 仓储与单据
    "/erp/sc/data/fba_report/shipmentList": 1,
    "/erp/sc/routing/storage/shipment/getInboundShipmentList": 1,
    "/erp/sc/routing/data/local_inventory/inventoryDetails": 1,
    "/erp/sc/routing/data/local_inventory/purchaseOrderList": 1,
    "/erp/sc/routing/data/local_inventory/getPurchasePlans": 1,
    "/erp/sc/routing/deliveryReceipt/PurchaseReceiptOrder/getOrderList": 1,
    "/erp/sc/routing/storage/inbound/getOrders": 1,
    "/erp/sc/routing/deliveryReceipt/ReceiptOrderQc/getOrderList": 1,
    "/erp/sc/routing/purchase/purchase_return_order/getPurchaseReturnOrderList": 1,
    "/erp/sc/data/local_inventory/supplier": 1,
    # 报表与客服
    "/erp/sc/data/mws_report/fbaOrders": 1,
    "/erp/sc/data/mws_report/refundOrders": 1,
    "/basicOpen/customerService/voiceOfBuyer/list": 1,
    "/basicOpen/openapi/service/v3/data/mws/reviews": 1,
    "/basicOpen/report/create/reportExportTask": 1,
    "/basicOpen/report/query/reportExportTask": 1,
    "/basicOpen/report/amazonReportExportTask": 1,
    "/basicOpen/purchase/orderModifyRemark": 1,
}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        print(f"忽略非法 {name}={raw!r}，按 {default} 处理", flush=True)
        return default
    return value if value > 0 else default


def capacity_for(path: str) -> int:
    """返回该 path 的令牌桶容量；未知 path 保守按 1。"""
    return CAPACITY_BY_PATH.get(path, 1)


def interval_factor() -> float:
    """全局放慢系数（>=1 放慢）。领星临时收紧限流时用环境变量调，不改代码。"""
    return max(_env_float("LINGXING_MIN_INTERVAL_FACTOR", 1.0), 1.0)


def interval_for(path: str, *, floor: float | None = None) -> float:
    """返回该 path 的最小请求间隔（秒）。

    * 表内 path：由容量推出 `1.05 / 容量`；`floor`（调用方的显式下限，例如
      父ASIN 报告硬性要求 60 秒）**只会放慢、不会加速**。
    * 表外 path：没有容量依据时，`floor` 直接作为间隔（保持旧行为，便于测试和
      临时接口），否则保守按容量 1 的 1.05 秒。
    * 结果再乘 `LINGXING_MIN_INTERVAL_FACTOR`，并不早于 `MIN_INTERVAL` /
      `LINGXING_MIN_INTERVAL_FLOOR`。
    """
    capacity = CAPACITY_BY_PATH.get(path)
    if capacity is None:
        # 表外 path 没有容量依据，调用方给什么就用什么（旧行为）；
        # 这里不套 MIN_INTERVAL，否则显式传入更小间隔的调用方会被静默改成 0.12。
        limit = (
            float(floor) if floor is not None else BASE_INTERVAL
        ) * interval_factor()
    else:
        base = BASE_INTERVAL / max(capacity, 1)
        if floor is not None:
            base = max(base, float(floor))
        limit = max(base, MIN_INTERVAL) * interval_factor()
    global_floor = _env_float("LINGXING_MIN_INTERVAL_FLOOR", 0.0)
    return max(limit, global_floor)


def default_interval() -> float:
    """不关心具体 path 时的保守间隔（容量 1 口径）。"""
    return max(BASE_INTERVAL * interval_factor(), MIN_INTERVAL)


class RequestBudget:
    """单次任务的请求配额守卫。

    `LINGXING_MAX_REQUESTS_PER_RUN` 默认 0（不限）。设成有限值后，一旦某次任务
    发出的请求超过配额就抛 `RuntimeError`，让任务显式失败——宁可失败告警，
    也不要把领星额度悄悄打完（2026-11-09 库存限流事故的教训）。
    """

    ENV = "LINGXING_MAX_REQUESTS_PER_RUN"

    def __init__(self, limit: int | None = None, *, label: str = "") -> None:
        if limit is None:
            raw = os.getenv(self.ENV, "").strip()
            try:
                limit = int(raw) if raw else 0
            except ValueError:
                print(f"忽略非法 {self.ENV}={raw!r}，按不限处理", flush=True)
                limit = 0
        self.limit = max(int(limit), 0)
        self.label = label
        self.count = 0

    def add(self, amount: int = 1, *, path: str = "") -> None:
        pending = self.count + max(int(amount), 0)
        if self.limit and pending > self.limit:
            raise RuntimeError(
                f"领星请求预算超限: 已发 {self.count}，本请求将达 {pending} > "
                f"{self.limit}"
                f"（{self.ENV}）"
                + (f", 任务={self.label}" if self.label else "")
                + (f", 最近 path={path}" if path else "")
            )
        self.count = pending

    def summary(self) -> dict[str, Any]:
        return {"limit": self.limit, "count": self.count}
