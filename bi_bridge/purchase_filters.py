"""看板筛选条件：只做解析与校验，不碰数据库、不碰 HTTP。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


ALLOWED_DAYS = (7, 30, 90)
ALLOWED_STATUSES = {
    "all": "全部状态",
    "accepted": "已收下",
    "needs_input": "待补资料",
    "rejected": "已拒收",
}
MAX_GROUP_LENGTH = 80


@dataclass(frozen=True)
class Filters:
    group: str = ""
    days: int = 30
    status: str = "all"

    @property
    def status_label(self) -> str:
        return ALLOWED_STATUSES.get(self.status, ALLOWED_STATUSES["all"])

    @property
    def statuses(self) -> tuple[str, ...]:
        """当前筛选对应的送货单状态集合（趋势/按群收单使用）。"""
        if self.status == "all":
            return ("accepted", "needs_input", "rejected")
        return (self.status,)

    @property
    def group_label(self) -> str:
        return self.group or "全部"

    @classmethod
    def from_query(cls, params: Mapping[str, str]) -> "Filters":
        raw_days = str(params.get("days") or "").strip()
        days = int(raw_days) if raw_days.isdigit() else 30
        if days not in ALLOWED_DAYS:
            days = 30
        status = str(params.get("status") or "").strip()
        if status not in ALLOWED_STATUSES:
            status = "all"
        group = " ".join(str(params.get("group") or "").split())
        if len(group) > MAX_GROUP_LENGTH:
            group = group[:MAX_GROUP_LENGTH]
        return cls(group=group, days=days, status=status)

    def query(self, **overrides: object) -> str:
        """生成保留当前筛选的查询串（GET 链接用）。"""
        values = {
            "group": self.group,
            "days": str(self.days),
            "status": self.status,
        }
        values.update({key: str(value) for key, value in overrides.items()})
        return "&".join(
            f"{key}={_quote(value)}" for key, value in values.items() if value
        )

    def cache_params(self) -> tuple[str, ...]:
        """缓存 key 只放**真正影响 SQL** 的参数。

        ``group`` / ``status`` 只在内存里过滤（见 ``purchase_metrics._matches`` 与
        ``statuses``），取回的数据集完全相同。把它们放进 key 会让每个不同的
        ``?group=`` 各缓存一份完整结果，属于可被重复请求放大的内存开销。
        """
        return (str(self.days),)


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")
