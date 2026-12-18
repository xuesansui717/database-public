from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from check_connection import database_connection


SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class UpstreamRequirement:
    job_code: str
    require_today: bool = True
    max_age_hours: int = 30


def require_upstream_success(
    current_job: str,
    requirements: tuple[UpstreamRequirement, ...],
) -> None:
    """阻止下游在上游当天未成功或已陈旧时继续运行。"""
    now = datetime.now(SHANGHAI)
    today_start = datetime.combine(now.date(), time.min, tzinfo=SHANGHAI)
    failures: list[str] = []
    with database_connection(profile="sync") as connection:
        for requirement in requirements:
            row = connection.execute(
                """
                SELECT sync_run_id, finished_at
                FROM meta.sync_run
                WHERE job_code = %s
                  AND status = 'success'
                  AND finished_at IS NOT NULL
                ORDER BY sync_run_id DESC
                LIMIT 1
                """,
                (requirement.job_code,),
            ).fetchone()
            if row is None:
                failures.append(f"{requirement.job_code}=从未成功")
                continue
            run_id, finished_at = row
            if requirement.require_today and finished_at < today_start:
                failures.append(
                    f"{requirement.job_code}=今日未成功(last_run={run_id}, "
                    f"finished_at={finished_at})"
                )
                continue
            if finished_at < now - timedelta(hours=requirement.max_age_hours):
                failures.append(
                    f"{requirement.job_code}=已过期(last_run={run_id}, "
                    f"finished_at={finished_at})"
                )
    if failures:
        raise RuntimeError(
            f"上游数据就绪门禁阻止 {current_job}: " + "; ".join(failures)
        )


CATALOG_READY = (UpstreamRequirement("lingxing_listing"),)
ORDER_READY = CATALOG_READY
FBA_READY = CATALOG_READY
RETURN_READY = (UpstreamRequirement("lingxing_fba_order_item"),)
# 买家之声是独立快照（只做 Listing 映射），不依赖退货事实。
# 2026-11-10 前这里挂了 lingxing_fba_return，导致退货失败会连带阻塞一个
# 与它无关的数据源；已收窄为只管 Listing。
VOC_READY = (UpstreamRequirement("lingxing_listing"),)

