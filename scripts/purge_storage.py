#!/usr/bin/env python3
"""STG 事实层存储清理（迁移 095 的执行入口）。

默认是**只读的 dry-run**：按 `meta.stg_resource_retention` 的配置统计每个资源
「超过保留期」的行数与体积，不删任何数据。加 `--execute` 才真正删除。

历史背景：ODS 的保留策略（迁移 082）原本被外键拦住——指向 `ods.source_api_raw`
的 50 个 FK 全是 NO ACTION，DWD/DWS 的永久事实钉住了 80~100% 的超期行，只清 ODS
几乎没有收益。2026-11-12 已用迁移 099 解耦（删 23 个 DWD/DWS/MDM 外键、保留列与索引），
ODS 清理这才真正生效，详见 `docs/runbooks/存储回收运行手册.md` §7。

注意：ODS 清理带 STG 引用守卫，实测约 4 万行/分钟。**白天补跑不要加 flock**——
它会长时间占用夜间锁挡住采购刷新（2026-11-12 曾挡住 16:00 一轮）；周日 03:00 的
自动任务不受影响。

安全边界（改动前务必保持）：
* 只删 `meta.stg_resource_retention` 里配置的叶子事实表，且按**业务日期列**判定，
  不用 `first_seen_at`/`last_seen_at` 这类同步时间；
* 删除走 `meta.purge_stg_resource()`，分批 + 批间暂停 + 每批独立提交；
* 不在主流水线的锁内并发跑：默认经 `flock` 等待 `company-data-nightly.lock`，
  抢不到就跳过本班（由下周补跑）。

关于表内空壳：分批 DELETE 只把空间还给表内可复用区。对**增长慢**的表，这些空间
几年都用不掉（实测 4 张 STG 表清理后锁着 12.3 GB 空壳）。因此本脚本另提供两条
只针对"活数据很小、空壳很大"的表的维护动作：

* `--report-bloat`：只读，估算每张表的可回收空间（不扫表，用 pg_stats 行宽估算）；
* `--reclaim-table tbl [--execute]`：对指定表执行 `VACUUM (FULL, ANALYZE)`。
  默认 dry-run；活数据超过 `--max-live-gb`（默认 3 GB）会直接拒绝，避免在
  2核4GB 的 RDS 上重写大表。执行前请确认该表当前没有写入任务在跑。

用法::

    python scripts/purge_storage.py                     # dry-run，打印可回收量
    python scripts/purge_storage.py --execute           # 真正删除（默认全资源）
    python scripts/purge_storage.py --execute --resource ad_product_daily
    python scripts/purge_storage.py --execute --with-ods  # 删完 STG 再清一轮 ODS
    python scripts/purge_storage.py --execute --max-minutes 45   # 整轮墙钟上限

退出码：0 成功（含"没有可删行"）；1 有资源失败。
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from check_connection import database_connection  # noqa: E402

DEFAULT_BATCH_ROWS = 20000
DEFAULT_PAUSE_SECONDS = 0.5
DEFAULT_MAX_MINUTES = 60.0


@dataclass
class ResourcePlan:
    resource_code: str
    stg_table: str
    date_column: str
    retention_days: int
    expired_rows: int
    expired_bytes: int
    total_rows: int
    table_bytes: int

    @property
    def expired_pct(self) -> float:
        return 100.0 * self.expired_rows / self.total_rows if self.total_rows else 0.0


def _size(value: int | None) -> str:
    number = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if number < 1024 or unit == "TB":
            return f"{number:.1f}{unit}"
        number /= 1024
    return f"{number:.1f}TB"


def load_plans(connection, only: list[str] | None = None) -> list[ResourcePlan]:
    """读取配置并统计每个资源的超期行数/体积（只读）。"""
    rows = connection.execute(
        """
        SELECT resource_code, stg_table, date_column, retention_days
        FROM meta.stg_resource_retention
        WHERE active
        ORDER BY resource_code
        """
    ).fetchall()
    plans: list[ResourcePlan] = []
    for resource_code, stg_table, date_column, retention_days in rows:
        if only and resource_code not in only:
            continue
        expired_rows, expired_bytes = connection.execute(
            f"""
            SELECT count(*), COALESCE(sum(pg_column_size(t.*)), 0)
            FROM {stg_table} t
            WHERE {date_column} < now() - interval '{int(retention_days)} days'
            """
        ).fetchone()
        total_rows, table_bytes = connection.execute(
            f"SELECT count(*), pg_total_relation_size('{stg_table}') FROM {stg_table}"
        ).fetchone()
        plans.append(
            ResourcePlan(
                resource_code=resource_code,
                stg_table=stg_table,
                date_column=date_column,
                retention_days=int(retention_days),
                expired_rows=int(expired_rows),
                expired_bytes=int(expired_bytes),
                total_rows=int(total_rows),
                table_bytes=int(table_bytes),
            )
        )
    return plans


def print_plans(plans: list[ResourcePlan]) -> None:
    if not plans:
        print("没有匹配的资源（检查 --resource 或 meta.stg_resource_retention）")
        return
    print(f"{'资源':22s}{'保留':>6s}{'超期行':>12s}{'占比':>8s}{'超期数据':>11s}{'表大小':>10s}")
    total_expired_bytes = 0
    for plan in plans:
        total_expired_bytes += plan.expired_bytes
        print(
            f"{plan.resource_code:22s}{plan.retention_days:5d}d"
            f"{plan.expired_rows:12,d}{plan.expired_pct:7.1f}%"
            f"{_size(plan.expired_bytes):>11s}{_size(plan.table_bytes):>10s}"
        )
    print(f"{'合计':22s}{'':6s}{sum(p.expired_rows for p in plans):12,d}"
          f"{'':8s}{_size(total_expired_bytes):>11s}")


def run_purge(
    connection,
    plans: list[ResourcePlan],
    *,
    batch_rows: int,
    pause_seconds: float,
    max_minutes: float,
    deadline: float | None = None,
) -> int:
    """逐个资源执行 CALL；返回失败数量。"""
    failures = 0
    deadline = deadline or (time.monotonic() + max_minutes * 60)
    for index, plan in enumerate(plans, start=1):
        if plan.expired_rows == 0:
            print(f"[{index}/{len(plans)}] {plan.resource_code}: 无超期行，跳过")
            continue
        if time.monotonic() > deadline:
            print(f"[{index}/{len(plans)}] 已达整轮时间上限 {max_minutes:.0f} 分钟，"
                  f"剩余资源留给下一轮")
            break
        started = time.monotonic()
        print(f"[{index}/{len(plans)}] {plan.resource_code}: 开始清理 "
              f"(保留 {plan.retention_days}d, 预计 {plan.expired_rows:,} 行)")
        try:
            connection.execute(
                "CALL meta.purge_stg_resource(%s, %s, %s::numeric)",
                (plan.resource_code, batch_rows, pause_seconds),
            )
        except Exception as error:  # noqa: BLE001 - 单资源失败不应中断其余资源
            failures += 1
            message = str(error).splitlines()[0]
            print(f"    失败: {type(error).__name__}: {message}")
            # 过程体不能带 EXCEPTION 分支（子事务与分批 COMMIT 冲突），
            # 所以失败状态由调用方把残留的 running 行置为 failed。
            connection.execute(
                """
                UPDATE meta.stg_retention_log
                   SET status = 'failed', finished_at = now(), detail = %s
                 WHERE resource_code = %s AND status = 'running'
                """,
                (message[:500], plan.resource_code),
            )
            continue
        elapsed = time.monotonic() - started
        deleted = connection.execute(
            """
            SELECT rows_deleted, batches FROM meta.stg_retention_log
            WHERE resource_code = %s ORDER BY log_id DESC LIMIT 1
            """,
            (plan.resource_code,),
        ).fetchone()
        print(f"    完成: 删除 {deleted[0]:,} 行 / {deleted[1]} 批 / {elapsed:.1f} 秒")
    return failures


@dataclass
class BloatRow:
    table: str
    file_bytes: int
    live_estimate_bytes: int

    @property
    def dead_estimate_bytes(self) -> int:
        return max(self.file_bytes - self.live_estimate_bytes, 0)

    @property
    def dead_pct(self) -> float:
        return 100.0 * self.dead_estimate_bytes / self.file_bytes if self.file_bytes else 0.0


def load_bloat_estimates(connection, min_bytes: int = 100 * 1024 * 1024) -> list[BloatRow]:
    """用 reltuples × 平均行宽估算活数据，避免 pgstattuple 全表扫描。

    行宽取 `pg_stats.avg_width` 之和；对没有统计信息的表退回 0（会被判为全是空壳，
    因此结果只用于挑选候选表，最终以 VACUUM 前后的真实体积为准）。
    """
    rows = connection.execute(
        """
        SELECT n.nspname || '.' || c.relname AS tbl,
               pg_total_relation_size(c.oid) AS file_bytes,
               (SELECT COALESCE(sum(s.avg_width), 0)
                  FROM pg_stats s
                 WHERE s.schemaname = n.nspname AND s.tablename = c.relname) AS row_width,
               GREATEST(c.reltuples, 0)::bigint AS live_rows
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r'
          AND n.nspname IN ('stg', 'dwd', 'dws', 'ods', 'mdm')
          AND pg_total_relation_size(c.oid) > %s
        ORDER BY pg_total_relation_size(c.oid) DESC
        """,
        (min_bytes,),
    ).fetchall()
    return [
        BloatRow(tbl, int(file_bytes), int(row_width) * int(live_rows))
        for tbl, file_bytes, row_width, live_rows in rows
    ]


def print_bloat_report(rows: list[BloatRow], threshold_pct: float = 50.0) -> None:
    candidates = [row for row in rows if row.dead_pct >= threshold_pct]
    if not rows:
        print("没有超过阈值的表")
        return
    print(f"{'表':40s}{'文件':>9s}{'估算活数据':>11s}{'可回收':>10s}")
    for row in sorted(candidates, key=lambda r: -r.dead_estimate_bytes):
        print(f"{row.table:40s}{_size(row.file_bytes):>9s}"
              f"{_size(row.live_estimate_bytes):>11s}{_size(row.dead_estimate_bytes):>10s}")
    print(f"\n候选 {len(candidates)} 张；对单表执行："
          f"`--reclaim-table <表名> --execute`（活数据须 < --max-live-gb）")


def reclaim_table(
    connection,
    table: str,
    *,
    execute: bool,
    max_live_gb: float,
) -> bool:
    """对单表执行 VACUUM (FULL, ANALYZE)；返回是否成功。"""
    row = connection.execute(
        """
        SELECT pg_total_relation_size(c.oid),
               (SELECT COALESCE(sum(s.avg_width), 0) FROM pg_stats s
                 WHERE s.schemaname = n.nspname AND s.tablename = c.relname) *
               GREATEST(c.reltuples, 0)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname || '.' || c.relname = %s AND c.relkind = 'r'
        """,
        (table,),
    ).fetchone()
    if row is None:
        print(f"{table}: 表不存在或不是普通表")
        return False
    file_bytes, live_bytes = int(row[0]), int(row[1] or 0)
    if live_bytes > max_live_gb * 1024**3:
        print(f"{table}: 估算活数据 {_size(live_bytes)} 超过上限 {max_live_gb:g}GB，"
              f"拒绝执行（RDS 2核4GB 不适合重写大表）")
        return False
    print(f"{table}: 文件 {_size(file_bytes)} / 估算活数据 {_size(live_bytes)}"
          f"{'' if execute else ' —— dry-run，未执行'}")
    if not execute:
        return True
    started = time.monotonic()
    connection.execute(f"VACUUM (FULL, ANALYZE) {table}")
    after = connection.execute(
        "SELECT pg_total_relation_size(%s::regclass)", (table,)
    ).fetchone()[0]
    print(f"{table}: {_size(file_bytes)} -> {_size(after)}"
          f"，回收 {_size(max(file_bytes - after, 0))}，{time.monotonic() - started:.0f} 秒")
    return True


def purge_ods(
    connection,
    *,
    deadline: float,
    per_call_minutes: float,
) -> int:
    """在整轮与单资源双重墙钟内清理 ODS；返回真正失败的资源数。

    `meta.purge_ods_resource()` 内部会分批 COMMIT，单个资源积压较多时一个
    CALL 可能持续数小时。旧代码的 `--max-minutes` 只约束 STG，进入 ODS 后失效；
    systemd 杀掉 Python 客户端后，RDS 后端仍可能继续执行。这里用 PostgreSQL
    statement_timeout 直接约束服务端 CALL，超时视为“本轮预算耗尽、下周续跑”，
    不污染 systemd failed；其它 SQL 错误仍计失败。
    """
    failures = 0
    resources = [
        row[0]
        for row in connection.execute(
            """
            SELECT resource_code FROM meta.ods_resource_retention
            WHERE retention_days < 3650 ORDER BY resource_code
            """
        ).fetchall()
    ]
    for index, resource_code in enumerate(resources, start=1):
        remaining_seconds = deadline - time.monotonic()
        if remaining_seconds <= 0:
            print(
                f"  ODS 已达整轮时间上限，剩余 {len(resources) - index + 1} "
                "个资源留给下一轮"
            )
            break
        timeout_seconds = max(
            1,
            int(min(per_call_minutes * 60, remaining_seconds)),
        )
        try:
            # set_config 可安全带参数；SET statement_timeout 不支持绑定参数。
            connection.execute(
                "SELECT set_config('statement_timeout', %s, false)",
                (f"{timeout_seconds * 1000}ms",),
            )
            print(
                f"  ODS [{index}/{len(resources)}] {resource_code}: "
                f"服务端上限 {timeout_seconds // 60} 分钟",
                flush=True,
            )
            connection.execute("CALL meta.purge_ods_resource(%s)", (resource_code,))
        except Exception as error:  # noqa: BLE001
            message = str(error).splitlines()[0]
            is_timeout = getattr(error, "sqlstate", None) == "57014"
            connection.execute(
                """
                UPDATE meta.ods_retention_log
                   SET status='failed', finished_at=now(), detail=%s
                 WHERE resource_code=%s AND status='running'
                """,
                (
                    (
                        f"deferred: statement timeout after {timeout_seconds}s"
                        if is_timeout
                        else message[:500]
                    ),
                    resource_code,
                ),
            )
            if is_timeout:
                print(
                    f"    到达单资源时间上限，已提交批次保留；"
                    f"{resource_code} 下周续跑",
                    flush=True,
                )
            else:
                failures += 1
                print(f"  ODS {resource_code} 失败: {message}")
        finally:
            connection.execute(
                "SELECT set_config('statement_timeout', '0', false)"
            )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true",
                        help="真正删除；不加则只统计（dry-run）")
    parser.add_argument("--resource", action="append", default=None,
                        help="只处理指定资源，可重复")
    parser.add_argument("--batch-rows", type=int, default=DEFAULT_BATCH_ROWS)
    parser.add_argument("--pause-seconds", type=float, default=DEFAULT_PAUSE_SECONDS)
    parser.add_argument("--max-minutes", type=float, default=DEFAULT_MAX_MINUTES,
                        help="STG+ODS 整轮墙钟上限，超过则剩余资源留给下一轮")
    parser.add_argument("--ods-call-max-minutes", type=float, default=30.0,
                        help="单个 ODS CALL 的服务端上限，默认 30 分钟")
    parser.add_argument("--with-ods", action="store_true",
                        help="STG 清理后再跑一轮 ODS 清理（收益受外键限制）")
    parser.add_argument("--report-bloat", action="store_true",
                        help="只读：列出「活数据很小、表内空壳很大」的表（不扫表）")
    parser.add_argument("--bloat-scope", choices=("purged", "all"), default="purged",
                        help="bloat 报告范围：purged=只看清理配置里的表（默认），all=全库")
    parser.add_argument("--reclaim-table", action="append", default=None,
                        help="对指定表执行 VACUUM FULL，可重复；需配合 --execute")
    parser.add_argument("--max-live-gb", type=float, default=3.0,
                        help="VACUUM FULL 的活数据上限（GB），超过直接拒绝")
    args = parser.parse_args(argv)
    if args.max_minutes <= 0 or args.ods_call_max_minutes <= 0:
        parser.error("--max-minutes 和 --ods-call-max-minutes 必须大于 0")
    overall_deadline = time.monotonic() + args.max_minutes * 60

    # 过程体内有 COMMIT，VACUUM FULL 也不能在事务块内，统一用 autocommit 会话。
    with database_connection() as connection:
        connection.autocommit = True
        if args.report_bloat:
            rows = load_bloat_estimates(connection)
            if args.bloat_scope == "purged":
                # 只有被保留期清理过的表才会出现"空壳且不再增长"，这才是值得重写的对象；
                # 普通的 upsert 表（mdm.channel_listing 等）会自然复用空间，不该动。
                purged = {
                    row[0]
                    for row in connection.execute(
                        "SELECT stg_table FROM meta.stg_resource_retention"
                    ).fetchall()
                }
                rows = [row for row in rows if row.table in purged]
            print_bloat_report(rows)
            return 0
        if args.reclaim_table:
            failures = 0
            for table in args.reclaim_table:
                if not reclaim_table(
                    connection,
                    table,
                    execute=args.execute,
                    max_live_gb=args.max_live_gb,
                ):
                    failures += 1
            return 1 if failures else 0
        size_before = connection.execute(
            "SELECT pg_database_size(current_database())"
        ).fetchone()[0]
        plans = load_plans(connection, args.resource)
        if not plans:
            print("没有匹配的 STG 保留配置；请确认已执行迁移 095")
            return 1
        print(f"库体积: {_size(size_before)}  模式: {'执行删除' if args.execute else 'dry-run'}")
        print_plans(plans)
        if not args.execute:
            print("\n未删除任何数据。确认无误后加 --execute 执行。")
            return 0
        if not any(plan.expired_rows for plan in plans):
            print("\n没有超期 STG 行。")
            if not args.with_ods:
                return 0
        else:
            print()
        failures = run_purge(
            connection,
            plans,
            batch_rows=args.batch_rows,
            pause_seconds=args.pause_seconds,
            max_minutes=args.max_minutes,
            deadline=overall_deadline,
        )
        if args.with_ods:
            print("\n开始 ODS 清理（每资源一次 CALL，受整轮/单资源双重墙钟限制）")
            failures += purge_ods(
                connection,
                deadline=overall_deadline,
                per_call_minutes=args.ods_call_max_minutes,
            )
        size_after = connection.execute(
            "SELECT pg_database_size(current_database())"
        ).fetchone()[0]
        print(f"\n库体积: {_size(size_before)} → {_size(size_after)}"
              f"（删除释放的是表内可复用空间，未做 VACUUM FULL，文件不一定立即变小）")
        if failures:
            print(f"失败资源数: {failures}")
        return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
