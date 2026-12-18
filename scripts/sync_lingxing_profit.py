#!/usr/bin/env python3
"""同步领星 MSKU 利润统计（累计毛利润）瘦身事实。

接口：POST /bd/profit/statistics/open/msku/list
口径：
* 每次请求只取一个完整自然日（startDate = endDate = data_date）；
* currencyCode 固定 CNY，不传 sids（领星返回全部店铺）；
* 分页 length=10000、offset 递增，解析 response.data["records"]；
* 不保存完整原始响应，只落 dwd.fact_profit_msku_daily 精简字段；
* 零销量/负毛利润/全部 records 原样保留，不按值过滤；
* 每个自然日一条 meta.sync_run，只有完整分页、非空且非 --max-pages 采样才把
  status 记为 success，供 --resume 跳过已完成日期；--resume 的日水位只表示
  “该日完整且非空 API 同步成功”，不包含运行级 meta.data_quality_result；
  质量检查在本次至少一个新成功日之后统一执行，若质量失败需排查后不带
  --resume 重跑受影响窗口；
* 最新完整自然日 T-1 返回 0 行时记为 partial（not_ready，不推进断点、不告警失败），
  历史日期 0 行仍算异常失败；失败/受控采样不推进断点。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from check_connection import database_connection
from lingxing_sdk import LingxingClient
from sync_lingxing_catalog import (
    RateLimitedLingxingClient,
    SourceContext,
    SyncStats,
    _finish_run,
    _source_context,
    _start_run,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
ENDPOINT = "/bd/profit/statistics/open/msku/list"
JOB_CODE = "lingxing_profit_daily"
PAGE_SIZE = 10_000
CURRENCY_CODE = "CNY"
CUMULATIVE_START = date(2024, 9, 1)
DEFAULT_LOOKBACK_DAYS = 7
MAX_PAGES_PER_DAY = 500

_UPSERT_SQL = """
INSERT INTO dwd.fact_profit_msku_daily (
    data_date, sid, msku, asin, local_sku, source_account_id,
    currency_code, total_sales_quantity, total_sales_amount,
    total_cost, cg_price, total_ads_cost, total_sales_refunds,
    refunds_quantity, total_storage_fee, gross_profit,
    gross_profit_with_tax, gross_rate, sync_run_id, ingested_at
)
VALUES (
    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
    %s, %s, %s, %s, now()
)
ON CONFLICT (data_date, sid, msku, asin) DO UPDATE
SET local_sku = EXCLUDED.local_sku,
    source_account_id = EXCLUDED.source_account_id,
    currency_code = EXCLUDED.currency_code,
    total_sales_quantity = EXCLUDED.total_sales_quantity,
    total_sales_amount = EXCLUDED.total_sales_amount,
    total_cost = EXCLUDED.total_cost,
    cg_price = EXCLUDED.cg_price,
    total_ads_cost = EXCLUDED.total_ads_cost,
    total_sales_refunds = EXCLUDED.total_sales_refunds,
    refunds_quantity = EXCLUDED.refunds_quantity,
    total_storage_fee = EXCLUDED.total_storage_fee,
    gross_profit = EXCLUDED.gross_profit,
    gross_profit_with_tax = EXCLUDED.gross_profit_with_tax,
    gross_rate = EXCLUDED.gross_rate,
    sync_run_id = EXCLUDED.sync_run_id,
    ingested_at = now()
"""

_REFRESH_TRACE_SQL = """
UPDATE dwd.fact_profit_msku_daily AS p
SET store_id = (
        SELECT sx.entity_id
        FROM mdm.entity_xref AS sx
        WHERE sx.source_account_id = p.source_account_id
          AND sx.source_entity_type = 'store'
          AND sx.source_record_id = p.sid::text
          AND sx.is_current
        ORDER BY sx.entity_xref_id DESC
        LIMIT 1
    ),
    channel_listing_id = (
        SELECT cl.channel_listing_id
        FROM mdm.entity_xref AS sx
        JOIN mdm.channel_listing AS cl
          ON cl.store_id = sx.entity_id
         AND cl.seller_sku = p.msku
        WHERE sx.source_account_id = p.source_account_id
          AND sx.source_entity_type = 'store'
          AND sx.source_record_id = p.sid::text
          AND sx.is_current
        ORDER BY
            CASE WHEN COALESCE(cl.asin, '') = p.asin THEN 0 ELSE 1 END,
            CASE WHEN COALESCE(cl.status, 'unknown') = 'deleted'
                THEN 1 ELSE 0 END,
            cl.channel_listing_id DESC
        LIMIT 1
    ),
    product_sku_id = (
        SELECT ps.product_sku_id
        FROM mdm.product_sku AS ps
        WHERE ps.business_sku = p.local_sku
        ORDER BY (ps.attributes->>'duplicate_of' IS NULL) DESC,
                 ps.product_sku_id
        LIMIT 1
    )
WHERE p.source_account_id = %s
  AND p.data_date = %s
  AND p.sync_run_id = %s
"""


def _integer(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _decimal(
    value: Any,
    *,
    field: str = "",
    issues: dict[str, int] | None = None,
) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        if issues is not None:
            key = field or "unknown"
            issues[key] = issues.get(key, 0) + 1
        return None
    if not number.is_finite():
        if issues is not None:
            key = field or "unknown"
            issues[key] = issues.get(key, 0) + 1
        return None
    return number


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _optional_text(value: Any) -> str | None:
    text = _text(value)
    return text or None


def _parse_date(value: Any, *, field: str = "dataDate") -> date | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError as error:
        raise ValueError(f"profit record has invalid {field}: {value!r}") from error


def _records_and_total(response: Any) -> tuple[list[dict[str, Any]], int | None]:
    """解析利润统计响应：data 为 {records, total} 字典，不是 list。"""
    data = getattr(response, "data", None)
    if not isinstance(data, dict):
        raise ValueError(
            f"profit response data must be a dict with records/total, got {type(data).__name__}"
        )
    records = data.get("records")
    if records is None:
        records = []
    if not isinstance(records, list):
        raise ValueError(
            f"profit response data.records must be a list, got {type(records).__name__}"
        )
    for record in records:
        if not isinstance(record, dict):
            raise ValueError(
                f"profit response record must be a dict, got {type(record).__name__}"
            )
    total_raw = data.get("total")
    total = _integer(total_raw)
    if total is not None and total < 0:
        total = None
    return records, total


def _fact_row(
    record: dict[str, Any],
    requested_date: date,
    context: SourceContext,
    sync_run_id: int,
    *,
    numeric_issues: dict[str, int] | None = None,
) -> tuple[Any, ...]:
    """把一个 API record 转成精简事实行（不含原始 payload）。

    numeric_issues 收集非空但非数字/非有限的金额字段，避免静默转 NULL。
    """
    record_date = _parse_date(record.get("dataDate")) or requested_date
    if record_date != requested_date:
        raise ValueError(
            f"profit record dataDate {record_date} != requested {requested_date}"
        )
    sid = _integer(record.get("sid"))
    if sid is None:
        raise ValueError(f"profit record missing sid: {record.get('msku')!r}")
    msku = _text(record.get("msku"))
    if not msku:
        raise ValueError(f"profit record missing msku for sid={sid}")
    asin = _text(record.get("asin"))
    currency_code = _text(record.get("currencyCode")).upper() or CURRENCY_CODE
    return (
        record_date,
        sid,
        msku,
        asin,
        _optional_text(record.get("localSku")),
        int(context.source_account_id),
        currency_code,
        _decimal(
            record.get("totalSalesQuantity"),
            field="totalSalesQuantity",
            issues=numeric_issues,
        ),
        _decimal(
            record.get("totalSalesAmount"),
            field="totalSalesAmount",
            issues=numeric_issues,
        ),
        _decimal(
            record.get("totalCost"), field="totalCost", issues=numeric_issues
        ),
        _decimal(record.get("cgPrice"), field="cgPrice", issues=numeric_issues),
        _decimal(
            record.get("totalAdsCost"), field="totalAdsCost", issues=numeric_issues
        ),
        _decimal(
            record.get("totalSalesRefunds"),
            field="totalSalesRefunds",
            issues=numeric_issues,
        ),
        _decimal(
            record.get("refundsQuantity"),
            field="refundsQuantity",
            issues=numeric_issues,
        ),
        _decimal(
            record.get("totalStorageFee"),
            field="totalStorageFee",
            issues=numeric_issues,
        ),
        _decimal(
            record.get("grossProfit"), field="grossProfit", issues=numeric_issues
        ),
        _decimal(
            record.get("grossProfitWithTax"),
            field="grossProfitWithTax",
            issues=numeric_issues,
        ),
        _decimal(record.get("grossRate"), field="grossRate", issues=numeric_issues),
        int(sync_run_id),
    )


def _dedupe_rows(rows: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """同页重复业务键保留最后一条，避免 ON CONFLICT 同语句二次命中。"""
    by_key: dict[tuple[date, int, str, str], tuple[Any, ...]] = {}
    for row in rows:
        by_key[(row[0], row[1], row[2], row[3])] = row
    return list(by_key.values())


def _upsert_rows(connection: Any, rows: list[tuple[Any, ...]]) -> None:
    if not rows:
        return
    cursor = connection.cursor()
    try:
        for start in range(0, len(rows), 500):
            cursor.executemany(_UPSERT_SQL, rows[start : start + 500])
    finally:
        close = getattr(cursor, "close", None)
        if callable(close):
            close()


def _completed_days(
    connection: Any, context: SourceContext, start_date: date, end_date: date
) -> set[date]:
    """已有成功日运行的自然日集合（--resume 断点，按账户隔离）。

    只有完整分页且非空的日同步写 status='success'；运行级质量检查在日同步
    之后执行，不写回该日状态，因此断点不等同于“质量已通过”。
    """
    rows = connection.execute(
        """
        SELECT DISTINCT details->>'data_date'
        FROM meta.sync_run
        WHERE job_code = %s
          AND status = 'success'
          AND source_account_id = %s
          AND details->>'data_date' IS NOT NULL
          AND (details->>'data_date')::date BETWEEN %s AND %s
        """,
        (
            JOB_CODE,
            context.source_account_id,
            start_date,
            end_date,
        ),
    ).fetchall()
    completed: set[date] = set()
    for row in rows:
        value = _parse_date(row[0], field="details.data_date")
        if value is not None:
            completed.add(value)
    return completed


def default_window(lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> tuple[date, date]:
    """默认回看：Asia/Shanghai 的 T-7 至 T-1（不含当日进行中数据）。"""
    if lookback_days < 1:
        raise ValueError("lookback_days must be >= 1")
    end_date = datetime.now(SHANGHAI).date() - timedelta(days=1)
    return max(CUMULATIVE_START, end_date - timedelta(days=lookback_days - 1)), end_date


def validate_window(
    start_date: date, end_date: date, *, today: date | None = None
) -> None:
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")
    if start_date < CUMULATIVE_START:
        raise ValueError(
            f"start_date must be >= cumulative start {CUMULATIVE_START.isoformat()}"
        )
    reference_day = today or datetime.now(SHANGHAI).date()
    latest_complete = reference_day - timedelta(days=1)
    if end_date > latest_complete:
        raise ValueError(
            "end_date must be <= latest complete Asia/Shanghai day "
            f"{latest_complete.isoformat()}"
        )


def _iter_days(start_date: date, end_date: date) -> list[date]:
    return [
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
    ]


async def sync_profit(
    start_date: date,
    end_date: date,
    *,
    resume: bool = False,
    max_pages: int | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    validate_window(start_date, end_date, today=today)
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be >= 1")

    reference_today = today or datetime.now(SHANGHAI).date()
    latest_complete_day = reference_today - timedelta(days=1)
    client = LingxingClient()
    api = RateLimitedLingxingClient(client, budget_label=JOB_CODE)
    total_stats = SyncStats()
    pages_fetched = 0
    days_processed = 0
    days_succeeded = 0
    days_partial = 0
    days_skipped = 0
    not_ready_days = 0
    total_numeric_issues: dict[str, int] = {}
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            completed = (
                _completed_days(connection, context, start_date, end_date)
                if resume
                else set()
            )
            for day in _iter_days(start_date, end_date):
                if resume and day in completed:
                    days_skipped += 1
                    print(f"profit date={day} resume skip (already success)", flush=True)
                    continue

                run_id = _start_run(connection, context, JOB_CODE, day.isoformat())
                connection.execute(
                    """
                    UPDATE meta.sync_run
                    SET window_start = %s::date::timestamptz,
                        window_end = (%s::date + 1)::timestamptz,
                        details = details || jsonb_build_object(
                            'data_date', %s::text,
                            'currency_code', %s::text,
                            'page_size', %s::integer,
                            'mode', 'daily_by_data_date',
                            'max_pages', %s::integer
                        )
                    WHERE sync_run_id = %s
                    """,
                    (
                        day,
                        day,
                        day.isoformat(),
                        CURRENCY_CODE,
                        PAGE_SIZE,
                        max_pages,
                        run_id,
                    ),
                )
                connection.commit()

                day_stats = SyncStats()
                day_numeric_issues: dict[str, int] = {}
                try:
                    offset = 0
                    page = 0
                    last_total: int | None = None
                    day_complete = False
                    limited = False
                    while True:
                        if max_pages is not None and pages_fetched >= max_pages:
                            limited = True
                            break
                        if page >= MAX_PAGES_PER_DAY:
                            if max_pages is not None:
                                limited = True
                                break
                            raise RuntimeError(
                                f"profit pagination exceeded hard cap "
                                f"{MAX_PAGES_PER_DAY} pages for {day}; "
                                f"offset={offset}, total={last_total} "
                                "(possible missing total or ignored offset)"
                            )
                        page += 1
                        response = await api.request(
                            "POST",
                            ENDPOINT,
                            body={
                                "startDate": day.isoformat(),
                                "endDate": day.isoformat(),
                                "offset": offset,
                                "length": PAGE_SIZE,
                                "currencyCode": CURRENCY_CODE,
                            },
                        )
                        pages_fetched += 1
                        day_stats.request_count += 1
                        total_stats.request_count += 1
                        records, total = _records_and_total(response)
                        last_total = total
                        raw_rows = [
                            _fact_row(
                                record,
                                day,
                                context,
                                run_id,
                                numeric_issues=day_numeric_issues,
                            )
                            for record in records
                        ]
                        rows = _dedupe_rows(raw_rows)
                        _upsert_rows(connection, rows)
                        day_stats.rows_read += len(records)
                        day_stats.rows_inserted += len(rows)
                        day_stats.rows_skipped += len(records) - len(rows)
                        total_stats.rows_read += len(records)
                        total_stats.rows_inserted += len(rows)
                        total_stats.rows_skipped += len(records) - len(rows)
                        connection.execute(
                            """
                            UPDATE meta.sync_run
                            SET rows_read = %s, rows_inserted = %s,
                                rows_skipped = %s, request_count = %s
                            WHERE sync_run_id = %s
                            """,
                            (
                                day_stats.rows_read,
                                day_stats.rows_inserted,
                                day_stats.rows_skipped,
                                day_stats.request_count,
                                run_id,
                            ),
                        )
                        connection.commit()
                        print(
                            f"profit date={day} page={page} offset={offset} "
                            f"rows={len(records)} total={total}",
                            flush=True,
                        )
                        if day_numeric_issues:
                            print(
                                f"WARNING profit date={day} invalid numeric values: "
                                f"{day_numeric_issues}",
                                file=sys.stderr,
                                flush=True,
                            )
                        offset += len(records)
                        if not records:
                            day_complete = True
                            break
                        if len(records) < PAGE_SIZE:
                            day_complete = True
                            break
                        if total is not None and offset >= total:
                            day_complete = True
                            break

                    if day_numeric_issues:
                        for field, count in day_numeric_issues.items():
                            total_numeric_issues[field] = (
                                total_numeric_issues.get(field, 0) + count
                            )

                    if day_complete and max_pages is None:
                        if day_stats.rows_read == 0:
                            if day == latest_complete_day:
                                reason = (
                                    f"profit API returned zero records for latest "
                                    f"T-1 day {day} (not ready); partial, "
                                    "checkpoint unchanged"
                                )
                                connection.execute(
                                    """
                                    UPDATE meta.sync_run
                                    SET details = details || jsonb_build_object(
                                        'completed', false,
                                        'pages', %s::integer,
                                        'not_ready', true,
                                        'reason', %s::text
                                    )
                                    WHERE sync_run_id = %s
                                    """,
                                    (page, reason, run_id),
                                )
                                connection.commit()
                                _finish_run(
                                    connection, run_id, "partial", day_stats, reason
                                )
                                days_processed += 1
                                days_partial += 1
                                not_ready_days += 1
                                print(
                                    f"WARNING {reason}",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                continue
                            raise RuntimeError(
                                f"profit API returned zero records for historical "
                                f"date {day}; do not advance checkpoint"
                            )
                        connection.execute(
                            _REFRESH_TRACE_SQL,
                            (context.source_account_id, day, run_id),
                        )
                        connection.execute(
                            """
                            UPDATE meta.sync_run
                            SET details = details || jsonb_build_object(
                                'completed', true,
                                'pages', %s::integer,
                                'invalid_numeric_count', %s::integer,
                                'invalid_numeric_fields', %s::jsonb
                            )
                            WHERE sync_run_id = %s
                            """,
                            (
                                page,
                                sum(day_numeric_issues.values()),
                                json.dumps(
                                    day_numeric_issues, ensure_ascii=False
                                ),
                                run_id,
                            ),
                        )
                        connection.commit()
                        _finish_run(connection, run_id, "success", day_stats)
                        days_processed += 1
                        days_succeeded += 1
                        continue

                    if max_pages is not None:
                        if limited or not day_complete:
                            reason = (
                                f"--max-pages={max_pages} 受控采样达到页数上限，"
                                "不推进断点、不执行质量规则"
                            )
                        else:
                            reason = (
                                f"--max-pages={max_pages} 受控采样，即使当日分页完整"
                                "也不推进断点、不执行质量规则"
                            )
                        connection.execute(
                            """
                            UPDATE meta.sync_run
                            SET details = details || jsonb_build_object(
                                'completed', %s::boolean,
                                'pages', %s::integer,
                                'sampled', true,
                                'max_pages_hit', %s::boolean
                            )
                            WHERE sync_run_id = %s
                            """,
                            (
                                day_complete,
                                page,
                                limited or pages_fetched >= max_pages,
                                run_id,
                            ),
                        )
                        connection.commit()
                        _finish_run(connection, run_id, "partial", day_stats, reason)
                        days_processed += 1
                        days_partial += 1
                        if pages_fetched >= max_pages:
                            break
                    else:
                        raise RuntimeError(
                            f"profit pagination ended unexpectedly for {day}"
                        )
                except Exception as error:
                    connection.rollback()
                    _finish_run(connection, run_id, "failed", day_stats, str(error))
                    raise

            if total_numeric_issues:
                print(
                    f"WARNING profit invalid numeric values total: "
                    f"{total_numeric_issues}",
                    file=sys.stderr,
                    flush=True,
                )
            return {
                "days_processed": days_processed,
                "days_succeeded": days_succeeded,
                "days_partial": days_partial,
                "days_skipped": days_skipped,
                "not_ready_days": not_ready_days,
                "rows_read": total_stats.rows_read,
                "rows_upserted": total_stats.rows_inserted,
                "duplicate_keys_collapsed": total_stats.rows_skipped,
                "requests": total_stats.request_count,
                "invalid_numeric_values": sum(total_numeric_issues.values()),
                "invalid_numeric_fields": total_numeric_issues,
            }
    finally:
        await client.close()


def main() -> None:
    default_start, default_end = default_window()
    parser = argparse.ArgumentParser(description="同步领星MSKU利润统计到DWD瘦身事实")
    parser.add_argument("--start-date", default=default_start.isoformat())
    parser.add_argument("--end-date", default=default_end.isoformat())
    parser.add_argument(
        "--resume",
        action="store_true",
        help="跳过已有成功 run 的 data_date（断点续跑）",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        help="受控采样页数；不推进成功断点、不执行质量规则",
    )
    args = parser.parse_args()
    result = asyncio.run(
        sync_profit(
            date.fromisoformat(args.start_date),
            date.fromisoformat(args.end_date),
            resume=args.resume,
            max_pages=args.max_pages,
        )
    )
    for key, value in result.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
