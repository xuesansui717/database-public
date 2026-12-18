"""门户首页（驾驶舱）的域注册表。

新增一个业务域 = 往 ``DOMAINS`` 里加一条。``online=False`` 的域在首页渲染为
「即将上线」占位卡，不给入口；``entry`` 为空即视为未上线。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Domain:
    code: str
    title: str
    description: str
    entry: str
    icon: str
    accent: str
    online: bool = False
    soon_note: str = "即将上线"


DOMAINS: tuple[Domain, ...] = (
    Domain(
        code="purchase-fulfillment",
        title="采购履约",
        description="送货单收单、拒收与补资料、货到没发单、台账日期与预计送出",
        entry="/feishu/dashboard/purchase-fulfillment",
        icon="◈",
        accent="#257de0",
        online=True,
    ),
    Domain(
        code="catalog-listing",
        title="商品与 Listing",
        description="款号、花色、SKU 三要素，Listing 配对与运营负责人",
        entry="",
        icon="◇",
        accent="#00b894",
    ),
    Domain(
        code="sales-analysis",
        title="销量分析",
        description="按店铺、MSKU、款号看销量、广告与退货",
        entry="",
        icon="↗",
        accent="#f47230",
    ),
    Domain(
        code="logistics-fulfillment",
        title="物流履约",
        description="FBA 货件、货代轨迹、预计到仓与签收时效",
        entry="",
        icon="⌁",
        accent="#257de0",
    ),
    Domain(
        code="sync-health",
        title="数据健康",
        description="同步任务运行、数据时效与质量检查结果",
        entry="",
        icon="✓",
        accent="#12b76a",
    ),
)


def online_domains() -> tuple[Domain, ...]:
    return tuple(domain for domain in DOMAINS if domain.online and domain.entry)


def find_domain(code: str) -> Domain | None:
    for domain in DOMAINS:
        if domain.code == code:
            return domain
    return None
