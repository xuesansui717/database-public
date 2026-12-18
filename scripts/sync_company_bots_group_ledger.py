"""Incrementally copy bot group-ledger daily order snapshots into company_data.

源表是 company_bots.group_ledger_orders_daily（供应商机器人仓库 migration 0090）：
sheet-sync 每次生成新快照时按 (snapshot_date, purchase_order_sn) 幂等写入的
append-only 日快照，保留生产状态/供应商备注/跟单备注/逾期原因等人工字段。

增量策略：
  · 水位 = 事实表 max(snapshot_date)，自持不依赖 meta 状态；
  · 取数窗口 snapshot_date >= 水位，**包含最后一天**——sheet-sync 当天重跑
    会改写当天的行，必须按日「删 + 重灌」才不会漏掉当天的人工字段更新，
    这也让同日重跑天然幂等；
  · 每个 snapshot_date 独立事务提交：单日失败不影响已装载的其他日期，
    重跑从水位自动续传；
  · --start-date / --end-date 指定显式回填窗口（含端点），指定后忽略水位。
"""
from __future__ import annotations

import argparse
import json
from contextlib import contextmanager
from datetime import date
from typing import Any, Iterator

import psycopg
from psycopg.types.json import Jsonb

from check_connection import database_connection
from source_db import company_bots_source_connection, company_bots_source_settings


# 单日快照行数安全上限：一行 = 台账里一个在产采购单，正常远低于此数。
DAY_ROW_SAFETY_LIMIT = 50_000

# 源表与 DWD 表共用的业务列（同名直映，见 sql/144_group_ledger_orders_daily.sql）。
_DWD_COLUMNS: tuple[str, ...] = (
    "snapshot_date", "purchase_order_sn",
    "supplier_id", "supplier_name", "group_name", "group_chat_id", "ledger_url",
    "owner_name", "production_status", "supplier_note", "overdue_reason",
    "finish_note", "finish_status", "ledger_status", "ledger_progress",
    "order_type", "order_date", "expect_arrive_date", "expected_finish_date",
    "plan_ship_date", "plan_filled_nodes", "plan_total_nodes", "order_age_days",
    "quantity_ordered", "quantity_inbound", "quantity_pending",
    "raw", "captured_at",
)

# 需要清洗的文本列：strip 后空串统一写 NULL，「已填/未填」口径只看 IS NULL。
# 键列（snapshot_date / purchase_order_sn）原样保留，不在这里清洗。
_TEXT_COLUMNS: frozenset[str] = frozenset({
    "supplier_id", "supplier_name", "group_name", "group_chat_id", "ledger_url",
    "owner_name", "production_status", "supplier_note", "overdue_reason",
    "finish_note", "finish_status", "ledger_status", "ledger_progress",
    "order_type",
})

_INSERT_SQL = f"""
    INSERT INTO dwd.fact_group_ledger_orders_daily ({', '.join(_DWD_COLUMNS)})
    VALUES ({', '.join(f'%({column})s' for column in _DWD_COLUMNS)})
    ON CONFLICT (snapshot_date, purchase_order_sn) DO UPDATE SET
        {', '.join(
            f'{column} = EXCLUDED.{column}'
            for column in _DWD_COLUMNS
            if column not in ('snapshot_date', 'purchase_order_sn')
        )},
        synced_at = now()
"""


SOURCE_APPLICATION_NAME = "company-data-group-ledger-sync"


def _source_settings(environ: dict[str, str] | None = None) -> dict[str, object]:
    return company_bots_source_settings(SOURCE_APPLICATION_NAME, environ)


@contextmanager
def source_connection() -> Iterator[psycopg.Connection]:
    with company_bots_source_connection(SOURCE_APPLICATION_NAME) as connection:
        yield connection


def _text(value: Any) -> str | None:
    """文本列统一 strip；空串写 NULL，让「已填/未填」口径只看 IS NULL。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _map_row(row: dict[str, Any]) -> dict[str, Any]:
    """把一条源表行映射成 DWD 插入参数（同名直映 + 文本清洗）。"""
    mapped: dict[str, Any] = {}
    for column in _DWD_COLUMNS:
        value = row.get(column)
        if column in _TEXT_COLUMNS:
            mapped[column] = _text(value)
        elif column == "raw" and value is not None:
            # jsonb 列必须用 Jsonb 包装；psycopg 不能直接适配裸 dict
            mapped[column] = Jsonb(value)
        else:
            mapped[column] = value
    return mapped


def _watermark(target) -> date:
    """水位 = 事实表已装载的最大快照日期；空表从 1970-01-01 起全量。"""
    row = target.execute(
        "SELECT max(snapshot_date) FROM dwd.fact_group_ledger_orders_daily"
    ).fetchone()
    value = row[0] if row else None
    return value if value is not None else date(1970, 1, 1)


def _pending_days(source, *, lower: date, end_date: date | None) -> list[date]:
    """列出待装载的快照日期（升序，保证水位单调推进）。

    lower 为水位时窗口是 `>=`：最后一天要重读，捕捉 sheet-sync 当日重跑
    对当天行的改写（同日幂等靠按日删+重灌）。
    """
    sql = (
        "SELECT DISTINCT snapshot_date FROM company_bots.group_ledger_orders_daily "
        "WHERE snapshot_date >= %s"
    )
    params: list[Any] = [lower]
    if end_date is not None:
        sql += " AND snapshot_date <= %s"
        params.append(end_date)
    sql += " ORDER BY snapshot_date"
    return [
        row["snapshot_date"]
        for row in source.execute(sql, tuple(params)).fetchall()
    ]


def _fetch_day(source, day: date) -> list[dict[str, Any]]:
    rows = source.execute(
        f"SELECT {', '.join(_DWD_COLUMNS)} "
        "FROM company_bots.group_ledger_orders_daily "
        "WHERE snapshot_date = %s ORDER BY purchase_order_sn",
        (day,),
    ).fetchall()
    return [dict(row) for row in rows]


def _load_day(target, day: date, rows: list[dict[str, Any]]) -> int:
    """按日删 + 重灌；调用方负责提交。"""
    target.execute(
        "DELETE FROM dwd.fact_group_ledger_orders_daily WHERE snapshot_date = %s",
        (day,),
    )
    if rows:
        # psycopg3 的 executemany 在 cursor 上，Connection 没有该方法
        with target.cursor() as cursor:
            cursor.executemany(_INSERT_SQL, [_map_row(row) for row in rows])
    return len(rows)


def _run_sync(
    source,
    target,
    *,
    start_date: date | None,
    end_date: date | None,
) -> dict[str, Any]:
    watermark = _watermark(target)
    stats: dict[str, Any] = {
        "read": 0,
        "days_loaded": 0,
        "rows_deleted": 0,
        "rows_loaded": 0,
        "watermark_before": watermark.isoformat(),
        "watermark_after": watermark.isoformat(),
        "backfill": int(start_date is not None),
    }
    # 显式回填窗口忽略水位；否则水位当天起（含当天）重新装载。
    lower = start_date if start_date is not None else watermark
    days = _pending_days(source, lower=lower, end_date=end_date)
    for day in days:
        rows = _fetch_day(source, day)
        stats["read"] += len(rows)
        if len(rows) > DAY_ROW_SAFETY_LIMIT:
            raise RuntimeError(
                f"snapshot {day.isoformat()} has {len(rows)} rows, over the "
                f"{DAY_ROW_SAFETY_LIMIT}-row safety limit; investigate the source"
            )
        deleted = target.execute(
            "SELECT count(*) FROM dwd.fact_group_ledger_orders_daily "
            "WHERE snapshot_date = %s",
            (day,),
        ).fetchone()[0]
        loaded = _load_day(target, day, rows)
        target.commit()
        stats["days_loaded"] += 1
        stats["rows_deleted"] += int(deleted)
        stats["rows_loaded"] += loaded
        stats["watermark_after"] = day.isoformat()
    return stats


def sync_group_ledger(
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    source=None,
    target=None,
) -> dict[str, Any]:
    """把群台账日快照增量复制进 dwd.fact_group_ledger_orders_daily。

    `source` / `target` 仅供测试注入假连接；生产不传，按 sync 配置打开真连接。
    """
    if source is not None and target is not None:
        return _run_sync(
            source, target, start_date=start_date, end_date=end_date,
        )
    with database_connection(profile="sync") as real_target, \
            source_connection() as real_source:
        return _run_sync(
            real_source, real_target, start_date=start_date, end_date=end_date,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--start-date",
        help="回填起始快照日期（含，YYYY-MM-DD）；指定后忽略水位",
    )
    parser.add_argument(
        "--end-date",
        help="回填截止快照日期（含，YYYY-MM-DD）；默认到最新",
    )
    args = parser.parse_args()
    result = sync_group_ledger(
        start_date=date.fromisoformat(args.start_date) if args.start_date else None,
        end_date=date.fromisoformat(args.end_date) if args.end_date else None,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
