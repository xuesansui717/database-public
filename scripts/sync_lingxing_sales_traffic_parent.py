#!/usr/bin/env python3
"""同步亚马逊销售与流量报告（美国站、父 ASIN 粒度）。

领星的报告导出接口异步生成 Amazon ``GET_SALES_AND_TRAFFIC_REPORT``，本脚本按
店铺创建报告，下载 TSV/GZIP 文件后原样写入 ODS，再写入父 ASIN STG。报告字段
百分比统一按 0~1 保存，销售额限定为美国站 USD。
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import io
import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_connection import database_connection  # noqa: E402
from lingxing_sdk import ApiResponse, LingxingClient  # noqa: E402
from sync_lingxing_catalog import (  # noqa: E402
    SHANGHAI,
    RateLimitedLingxingClient,
    SyncStats,
    _finish_run,
    _source_context,
    _start_run,
)
from sync_lingxing_returns import (  # noqa: E402
    _payload_hash,
    _persist_raw_page,
)


CREATE_REPORT_ENDPOINT = "/basicOpen/report/create/reportExportTask"
QUERY_REPORT_ENDPOINT = "/basicOpen/report/query/reportExportTask"
RENEW_REPORT_ENDPOINT = "/basicOpen/report/amazonReportExportTask"
REPORT_TYPE = "GET_SALES_AND_TRAFFIC_REPORT"
LEGACY_PERFORMANCE_ENDPOINT = "/bd/productPerformance/openApi/asinList"
JOB_CODE = "lingxing_sales_traffic_parent"
RESOURCE_CODE = "sales_traffic_parent"
US_MARKETPLACE_ID = "ATVPDKIKX0DER"
US_SITE_CODE = "US"
REPORT_REGION = "na"
INITIAL_DAYS = 90
DEFAULT_DAYS = 10
POLL_INTERVAL_SECONDS = 10.0
POLL_TIMEOUT_SECONDS = 20 * 60
# 当前业务日报先限定到运营五部已确认的三个美国店铺；后续扩展店铺时
# 通过配置/需求显式增加，避免某个未开通亚马逊报告权限的店铺阻断整条链路。
TARGET_STORE_NAMES = ("Arolina-US", "Mojituo-US", "HOZIY-US")


STG_COLUMNS = (
    "source_account_id", "report_date", "sid", "seller_id", "marketplace_id",
    "site_code", "parent_asin", "title",
    "sessions_mobile_app", "sessions_mobile_app_b2b", "sessions_browser",
    "sessions_browser_b2b", "sessions_total", "sessions_total_b2b",
    "session_percentage_mobile_app", "session_percentage_mobile_app_b2b",
    "session_percentage_browser", "session_percentage_browser_b2b",
    "session_percentage_total", "session_percentage_total_b2b",
    "page_views_mobile_app", "page_views_mobile_app_b2b", "page_views_browser",
    "page_views_browser_b2b", "page_views_total", "page_views_total_b2b",
    "page_views_percentage_mobile_app", "page_views_percentage_mobile_app_b2b",
    "page_views_percentage_browser", "page_views_percentage_browser_b2b",
    "page_views_percentage_total", "page_views_percentage_total_b2b",
    "buy_box_percentage", "buy_box_percentage_b2b", "units_ordered",
    "units_ordered_b2b", "unit_session_percentage", "unit_session_percentage_b2b",
    "ordered_product_sales", "ordered_product_sales_b2b", "total_order_items",
    "total_order_items_b2b", "raw_id", "sync_run_id",
)

INTEGER_FIELDS = {
    "sessions_mobile_app", "sessions_mobile_app_b2b", "sessions_browser",
    "sessions_browser_b2b", "sessions_total", "sessions_total_b2b",
    "page_views_mobile_app", "page_views_mobile_app_b2b", "page_views_browser",
    "page_views_browser_b2b", "page_views_total", "page_views_total_b2b",
    "units_ordered", "units_ordered_b2b", "total_order_items", "total_order_items_b2b",
}
RATIO_FIELDS = {
    "session_percentage_mobile_app", "session_percentage_mobile_app_b2b",
    "session_percentage_browser", "session_percentage_browser_b2b",
    "session_percentage_total", "session_percentage_total_b2b",
    "page_views_percentage_mobile_app", "page_views_percentage_mobile_app_b2b",
    "page_views_percentage_browser", "page_views_percentage_browser_b2b",
    "page_views_percentage_total", "page_views_percentage_total_b2b",
    "buy_box_percentage", "buy_box_percentage_b2b",
    "unit_session_percentage", "unit_session_percentage_b2b",
}
MONEY_FIELDS = {"ordered_product_sales", "ordered_product_sales_b2b"}

HEADER_ALIASES = {
    "report_date": ("Date",),
    "parent_asin": ("Parent ASIN",),
    "title": ("Title",),
    "sessions_mobile_app": ("Sessions - Mobile App",),
    "sessions_mobile_app_b2b": ("Sessions - Mobile App - B2B",),
    "sessions_browser": ("Sessions - Browser",),
    "sessions_browser_b2b": ("Sessions - Browser - B2B",),
    "sessions_total": ("Sessions - Total",),
    "sessions_total_b2b": ("Sessions - Total - B2B",),
    "session_percentage_mobile_app": ("Session Percentage - Mobile App",),
    "session_percentage_mobile_app_b2b": ("Session Percentage - Mobile App - B2B",),
    "session_percentage_browser": ("Session Percentage - Browser",),
    "session_percentage_browser_b2b": ("Session Percentage - Browser - B2B",),
    "session_percentage_total": ("Session Percentage - Total",),
    "session_percentage_total_b2b": ("Session Percentage - Total - B2B",),
    "page_views_mobile_app": ("Page Views - Mobile App",),
    "page_views_mobile_app_b2b": ("Page Views - Mobile App - B2B",),
    "page_views_browser": ("Page Views - Browser",),
    "page_views_browser_b2b": ("Page Views - Browser - B2B",),
    "page_views_total": ("Page Views - Total",),
    "page_views_total_b2b": ("Page Views - Total - B2B",),
    "page_views_percentage_mobile_app": ("Page Views Percentage - Mobile App",),
    "page_views_percentage_mobile_app_b2b": ("Page Views Percentage - Mobile App - B2B",),
    "page_views_percentage_browser": ("Page Views Percentage - Browser",),
    "page_views_percentage_browser_b2b": ("Page Views Percentage - Browser - B2B",),
    "page_views_percentage_total": ("Page Views Percentage - Total",),
    "page_views_percentage_total_b2b": ("Page Views Percentage - Total - B2B",),
    "buy_box_percentage": ("Buy Box Percentage",),
    "buy_box_percentage_b2b": ("Buy Box Percentage - B2B",),
    "units_ordered": ("Units Ordered",),
    "units_ordered_b2b": ("Units Ordered - B2B",),
    "unit_session_percentage": ("Unit Session Percentage",),
    "unit_session_percentage_b2b": ("Unit Session Percentage - B2B",),
    "ordered_product_sales": ("Ordered Product Sales",),
    "ordered_product_sales_b2b": ("Ordered Product Sales - B2B",),
    "total_order_items": ("Total Order Items",),
    "total_order_items_b2b": ("Total Order Items - B2B",),
}


def _clean_header(value: str) -> str:
    return re.sub(r"\s+", " ", value.lstrip("\ufeff").strip())


def _number_text(value: Any) -> str:
    return str(value or "").strip().replace(",", "")


def _integer(value: Any) -> int:
    text = _number_text(value)
    if not text or text in {"-", "—", "–"}:
        return 0
    try:
        return int(Decimal(text.replace("%", "")))
    except (InvalidOperation, ValueError):
        return 0


def _ratio(value: Any) -> Decimal:
    text = _number_text(value)
    if not text or text in {"-", "—", "–"}:
        return Decimal("0")
    has_percent = "%" in text
    text = text.replace("%", "")
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError):
        return Decimal("0")
    if has_percent or parsed > 1:
        parsed /= 100
    return parsed


def _money(value: Any) -> Decimal:
    text = _number_text(value)
    if not text or text in {"-", "—", "–"}:
        return Decimal("0")
    negative = text.startswith("(") and text.endswith(")")
    text = re.sub(r"[^0-9.\-]", "", text)
    try:
        parsed = Decimal(text or "0")
    except (InvalidOperation, ValueError):
        return Decimal("0")
    return -parsed if negative else parsed


def _report_date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text or text in {"-", "—", "–"}:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        for fmt in ("%b %d, %Y", "%m/%d/%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
    return None


def _parse_tsv_report(text: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    if not reader.fieldnames:
        return []
    headers = {_clean_header(name): name for name in reader.fieldnames if name}
    missing = [
        alias for field, aliases in HEADER_ALIASES.items()
        for alias in aliases if _clean_header(alias) not in headers
    ]
    if missing:
        actual = ", ".join(_clean_header(name) for name in reader.fieldnames if name)
        raise RuntimeError(
            f"销售与流量报告缺少字段: {', '.join(missing[:8])}; "
            f"实际表头: {actual[:1200]}"
        )

    def value(row: dict[str, str], field: str) -> Any:
        for alias in HEADER_ALIASES[field]:
            source_name = headers.get(_clean_header(alias))
            if source_name is not None:
                return row.get(source_name)
        return None

    parsed: list[dict[str, Any]] = []
    for row in reader:
        item: dict[str, Any] = {}
        report_day = _report_date(value(row, "report_date"))
        parent_asin = str(value(row, "parent_asin") or "").strip()
        if report_day is None or not parent_asin or parent_asin in {"-", "—", "–"}:
            continue
        item["report_date"] = report_day
        item["parent_asin"] = parent_asin
        item["title"] = str(value(row, "title") or "").strip() or None
        for field in HEADER_ALIASES:
            if field in {"report_date", "parent_asin", "title"}:
                continue
            raw = value(row, field)
            if field in INTEGER_FIELDS:
                item[field] = _integer(raw)
            elif field in RATIO_FIELDS:
                item[field] = _ratio(raw)
            elif field in MONEY_FIELDS:
                item[field] = _money(raw)
        parsed.append(item)
    return parsed


def _parse_json_report(text: str, default_date: date) -> list[dict[str, Any]]:
    payload = json.loads(text)
    rows = payload.get("salesAndTrafficByAsin") or []
    if not rows:
        raise RuntimeError(
            "销售与流量JSON报告没有父ASIN明细: "
            f"keys={sorted(payload)[:20]}, "
            f"by_date_rows={len(payload.get('salesAndTrafficByDate') or [])}"
        )
    parsed: list[dict[str, Any]] = []
    traffic_map = {
        "sessions_mobile_app": "mobileAppSessions",
        "sessions_mobile_app_b2b": "mobileAppSessionsB2B",
        "sessions_browser": "browserSessions",
        "sessions_browser_b2b": "browserSessionsB2B",
        "sessions_total": "sessions",
        "sessions_total_b2b": "sessionsB2B",
        "session_percentage_mobile_app": "mobileAppSessionPercentage",
        "session_percentage_mobile_app_b2b": "mobileAppSessionPercentageB2B",
        "session_percentage_browser": "browserSessionPercentage",
        "session_percentage_browser_b2b": "YOUR7c67213e7843ea57b7096ea",
        "session_percentage_total": "sessionPercentage",
        "session_percentage_total_b2b": "sessionPercentageB2B",
        "page_views_mobile_app": "mobileAppPageViews",
        "page_views_mobile_app_b2b": "mobileAppPageViewsB2B",
        "page_views_browser": "browserPageViews",
        "page_views_browser_b2b": "browserPageViewsB2B",
        "page_views_total": "pageViews",
        "page_views_total_b2b": "pageViewsB2B",
        "page_views_percentage_mobile_app": "mobileAppPageViewsPercentage",
        "page_views_percentage_mobile_app_b2b": "mobileAppPageViewsPercentageB2B",
        "page_views_percentage_browser": "browserPageViewsPercentage",
        "page_views_percentage_browser_b2b": "browserPageViewsPercentageB2B",
        "page_views_percentage_total": "pageViewsPercentage",
        "page_views_percentage_total_b2b": "pageViewsPercentageB2B",
        "buy_box_percentage": "buyBoxPercentage",
        "buy_box_percentage_b2b": "buyBoxPercentageB2B",
        "unit_session_percentage": "unitSessionPercentage",
        "unit_session_percentage_b2b": "unitSessionPercentageB2B",
    }
    for row in rows:
        if not isinstance(row, dict):
            continue
        parent_asin = str(row.get("parentAsin") or "").strip()
        if not parent_asin:
            continue
        traffic = row.get("trafficByAsin") or {}
        sales = row.get("salesByAsin") or {}
        item: dict[str, Any] = {
            "report_date": _report_date(row.get("date")) or default_date,
            "parent_asin": parent_asin,
            "title": str(row.get("title") or "").strip() or None,
        }
        for field, source_name in traffic_map.items():
            raw = traffic.get(source_name)
            if field in INTEGER_FIELDS:
                item[field] = _integer(raw)
            else:
                item[field] = _ratio(raw)
        for field, source_name in (
            ("units_ordered", "unitsOrdered"),
            ("units_ordered_b2b", "unitsOrderedB2B"),
            ("total_order_items", "totalOrderItems"),
            ("total_order_items_b2b", "totalOrderItemsB2B"),
        ):
            item[field] = _integer(sales.get(source_name))
        for field, source_name in (
            ("ordered_product_sales", "orderedProductSales"),
            ("ordered_product_sales_b2b", "orderedProductSalesB2B"),
        ):
            value = sales.get(source_name)
            item[field] = _money(value.get("amount") if isinstance(value, dict) else value)
        parsed.append(item)
    if not parsed:
        first = rows[0] if rows else {}
        raise RuntimeError(
            "销售与流量JSON报告父ASIN行无法解析: "
            f"by_asin_rows={len(rows)}, first_keys={sorted(first)[:20]}"
        )
    return parsed


def _parse_report(text: str, default_date: date | None = None) -> list[dict[str, Any]]:
    stripped = text.lstrip()
    if stripped.startswith("{"):
        if default_date is None:
            raise RuntimeError("JSON销售与流量报告缺少单日日期上下文")
        return _parse_json_report(text, default_date)
    return _parse_tsv_report(text)


def _response_data(response: ApiResponse) -> dict[str, Any]:
    if not response.ok:
        raise RuntimeError(
            f"领星报告接口失败: code={response.code}, message={response.message}, "
            f"request_id={response.request_id}"
        )
    if not isinstance(response.data, dict):
        raise RuntimeError(f"领星报告接口返回格式异常: {type(response.data).__name__}")
    return response.data


async def _create_and_download(
    api: RateLimitedLingxingClient,
    client: LingxingClient,
    *,
    seller_id: str,
    marketplace_id: str,
    start_day: date,
    end_day: date,
) -> str:
    retry_delays = (10.0, 30.0, 60.0)
    created = await api.request(
        "POST",
        CREATE_REPORT_ENDPOINT,
        body={
            "seller_id": seller_id,
            "report_type": REPORT_TYPE,
            "data_start_time": f"{start_day.isoformat()}T00:00:00Z",
            "data_end_time": f"{end_day.isoformat()}T23:59:59Z",
            "marketplace_ids": [marketplace_id],
            "region": REPORT_REGION,
            "report_options": {"dateGranularity": "DAY", "asinGranularity": "PARENT"},
        },
        retry_delays=retry_delays,
    )
    task_id = str((_response_data(created).get("task_id") or "")).strip()
    if not task_id:
        raise RuntimeError(f"领星报告创建未返回task_id: seller_id={seller_id}")

    deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
    unknown_polls = 0
    while time.monotonic() < deadline:
        queried = await api.request(
            "POST",
            QUERY_REPORT_ENDPOINT,
            body={"seller_id": seller_id, "task_id": task_id, "region": REPORT_REGION},
            retry_delays=retry_delays,
        )
        data = _response_data(queried)
        status = str(data.get("progress_status") or "").upper()
        if status == "DONE":
            url = str(data.get("url") or "").strip()
            if not url and data.get("report_document_id"):
                renewed = await api.request(
                    "POST",
                    RENEW_REPORT_ENDPOINT,
                    body={
                        "region": REPORT_REGION,
                        "seller_id": seller_id,
                        "report_document_id": data["report_document_id"],
                    },
                    retry_delays=retry_delays,
                )
                url = str(_response_data(renewed).get("url") or "").strip()
            if not url:
                raise RuntimeError(f"报告已完成但没有下载地址: task_id={task_id}")
            session = await client._get_session()
            async with session.get(url, timeout=client.default_timeout) as response:
                if response.status != 200:
                    raise RuntimeError(f"报告下载失败: HTTP {response.status}")
                content = await response.read()
            if content[:2] == b"\x1f\x8b":
                content = gzip.decompress(content)
            return content.decode("utf-8-sig", errors="replace")
        if status == "UNKNOWN":
            # 领星任务刚创建时偶发先返回 UNKNOWN，随后才进入 IN_QUEUE；
            # 给任务传播留出一分钟，连续未知才判定为真正失败。
            unknown_polls += 1
            if unknown_polls <= 12:
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                continue
        if status in {"FATAL", "CANCELLED", "UNKNOWN"}:
            raise RuntimeError(
                f"报告生成失败: task_id={task_id}, status={status}, "
                f"details={data}"
            )
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
    raise TimeoutError(f"报告生成超时: task_id={task_id}, seller_id={seller_id}")


async def _create_and_download_with_retry(
    api: RateLimitedLingxingClient,
    client: LingxingClient,
    *,
    seller_id: str,
    marketplace_id: str,
    start_day: date,
    end_day: date,
) -> str:
    last_error: BaseException | None = None
    for attempt in range(1, 4):
        try:
            return await _create_and_download(
                api,
                client,
                seller_id=seller_id,
                marketplace_id=marketplace_id,
                start_day=start_day,
                end_day=end_day,
            )
        except (RuntimeError, TimeoutError) as error:
            last_error = error
            if attempt == 3:
                break
            print(
                f"sales-traffic report retry seller_id={seller_id} "
                f"attempt={attempt + 1}/3 reason={error}",
                flush=True,
            )
            await asyncio.sleep(10 * attempt)
    assert last_error is not None
    raise last_error


def _store_rows(
    connection: Any, store_names: tuple[str, ...] = TARGET_STORE_NAMES
) -> list[tuple[int, str, str, str]]:
    rows = connection.execute(
        """
        SELECT sid, seller_id, marketplace_id
        FROM stg.lingxing_store
        WHERE COALESCE(status, 1) <> 0
          AND seller_id IS NOT NULL AND seller_id <> ''
          AND marketplace_id = %s
          AND store_name = ANY(%s)
        ORDER BY sid
        """,
        (US_MARKETPLACE_ID, list(store_names)),
    ).fetchall()
    return [
        (int(sid), str(seller_id), str(marketplace_id), US_SITE_CODE)
        for sid, seller_id, marketplace_id in rows
    ]


async def _fetch_legacy_parent_rows(
    api: RateLimitedLingxingClient,
    stores: list[tuple[int, str, str, str]],
    report_day: date,
) -> list[dict[str, Any]]:
    """从领星产品表现接口按父ASIN聚合兜底。

    当前三个账号的 Amazon 标准导出报告只返回 salesAndTrafficByDate，
    salesAndTrafficByAsin 为空；产品表现接口仍返回父ASIN关联和完整的
    销售/流量字段，因此用它生成同一业务粒度，并将缺失的B2B流量字段保留为0。
    """
    groups: dict[tuple[int, str], dict[str, Any]] = {}
    # 领星此接口按销量排序，length=10000 是单次响应上限。多个店铺合并请求时，
    # 总行数可能超过上限，排在后面的低销量商品会被静默截断；必须按店铺拆请求。
    for store_sid, _, _, _ in stores:
        response = await api.request(
            "POST",
            LEGACY_PERFORMANCE_ENDPOINT,
            body={
                "offset": 0,
                "length": 10000,
                "sort_field": "volume",
                "sort_type": "desc",
                "sid": [store_sid],
                "start_date": report_day.isoformat(),
                "end_date": report_day.isoformat(),
                "summary_field": "asin",
            },
            retry_delays=(60.0, 180.0, 300.0),
        )
        raw = response._raw if isinstance(response._raw, dict) else {}
        if int(raw.get("code", -1)) not in {0, 200}:
            raise RuntimeError(f"产品表现兜底接口失败: {str(raw)[:500]}")
        data = raw.get("data") or {}
        records = data.get("list") or []
        for record in records:
            if not isinstance(record, dict):
                continue
            parent_entries = record.get("parent_asins") or []
            if not isinstance(parent_entries, list):
                continue
            for parent_entry in parent_entries:
                if not isinstance(parent_entry, dict):
                    continue
                parent_asin = str(parent_entry.get("parent_asin") or "").strip()
                sid_value = parent_entry.get("sid")
                if not parent_asin or sid_value in (None, ""):
                    continue
                sid = int(sid_value)
                key = (sid, parent_asin)
                group = groups.setdefault(
                    key,
                    {
                        "report_date": report_day,
                        "parent_asin": parent_asin,
                        "title": str(record.get("item_name") or "").strip() or None,
                        "sessions_mobile_app": 0,
                        "sessions_browser": 0,
                        "sessions_total": 0,
                        "page_views_mobile_app": 0,
                        "page_views_browser": 0,
                        "page_views_total": 0,
                        "units_ordered": 0,
                        "units_ordered_b2b": 0,
                        "ordered_product_sales": Decimal("0"),
                        "ordered_product_sales_b2b": Decimal("0"),
                        "total_order_items": 0,
                        "total_order_items_b2b": 0,
                        "buy_box_weight": Decimal("0"),
                        "buy_box_denominator": 0,
                    },
                )
                if not group.get("title"):
                    group["title"] = str(record.get("item_name") or "").strip() or None
                sessions_total = _integer(record.get("sessions_total"))
                group["sessions_mobile_app"] += _integer(record.get("sessions_mobile"))
                group["sessions_browser"] += _integer(record.get("sessions"))
                group["sessions_total"] += sessions_total
                group["page_views_mobile_app"] += _integer(record.get("page_views_mobile"))
                group["page_views_browser"] += _integer(record.get("page_views"))
                group["page_views_total"] += _integer(record.get("page_views_total"))
                group["units_ordered"] += _integer(record.get("volume"))
                group["units_ordered_b2b"] += _integer(record.get("b2b_volume"))
                group["ordered_product_sales"] += _money(record.get("amount"))
                group["ordered_product_sales_b2b"] += _money(record.get("b2b_amount"))
                group["total_order_items"] += _integer(record.get("order_items"))
                group["total_order_items_b2b"] += _integer(record.get("b2b_order_items"))
                group["buy_box_weight"] += (
                    _ratio(record.get("buy_box_percentage")) * sessions_total
                )
                group["buy_box_denominator"] += sessions_total
                group["_source_payload"] = record

    totals: dict[int, dict[str, int]] = {}
    for (sid, _), group in groups.items():
        totals.setdefault(sid, {"sessions": 0, "page_views": 0})
        totals[sid]["sessions"] += group["sessions_total"]
        totals[sid]["page_views"] += group["page_views_total"]
    result: list[dict[str, Any]] = []
    for (sid, _), group in sorted(groups.items()):
        total_sessions = totals[sid]["sessions"]
        total_page_views = totals[sid]["page_views"]
        group["session_percentage_mobile_app"] = (
            Decimal(group["sessions_mobile_app"]) / total_sessions
            if total_sessions else Decimal("0")
        )
        group["session_percentage_browser"] = (
            Decimal(group["sessions_browser"]) / total_sessions
            if total_sessions else Decimal("0")
        )
        group["session_percentage_total"] = (
            Decimal(group["sessions_total"]) / total_sessions
            if total_sessions else Decimal("0")
        )
        group["page_views_percentage_mobile_app"] = (
            Decimal(group["page_views_mobile_app"]) / total_page_views
            if total_page_views else Decimal("0")
        )
        group["page_views_percentage_browser"] = (
            Decimal(group["page_views_browser"]) / total_page_views
            if total_page_views else Decimal("0")
        )
        group["page_views_percentage_total"] = (
            Decimal(group["page_views_total"]) / total_page_views
            if total_page_views else Decimal("0")
        )
        group["buy_box_percentage"] = (
            group["buy_box_weight"] / group["buy_box_denominator"]
            if group["buy_box_denominator"] else Decimal("0")
        )
        group["unit_session_percentage"] = (
            Decimal(group["units_ordered"]) / group["sessions_total"]
            if group["sessions_total"] else Decimal("0")
        )
        for field in (
            "sessions_mobile_app_b2b", "sessions_browser_b2b", "sessions_total_b2b",
            "session_percentage_mobile_app_b2b", "session_percentage_browser_b2b",
            "session_percentage_total_b2b", "page_views_mobile_app_b2b",
            "page_views_browser_b2b", "page_views_total_b2b",
            "page_views_percentage_mobile_app_b2b", "page_views_percentage_browser_b2b",
            "page_views_percentage_total_b2b", "buy_box_percentage_b2b",
            "unit_session_percentage_b2b",
        ):
            group.setdefault(field, Decimal("0") if "percentage" in field else 0)
        result.append({
            key: value for key, value in group.items() if not key.startswith("_")
        } | {"sid": sid, "_source_payload": group.get("_source_payload", {})})
    return result


def _stg_upsert(connection: Any, rows: list[tuple[Any, ...]]) -> None:
    columns = ", ".join(STG_COLUMNS)
    placeholders = ", ".join(["%s"] * len(STG_COLUMNS))
    updates = ", ".join(
        f"{column} = EXCLUDED.{column}"
        for column in STG_COLUMNS
        if column not in {"source_account_id", "report_date", "sid", "parent_asin", "first_seen_at"}
        and column not in {"raw_id"}
    )
    sql = f"""
        INSERT INTO stg.lingxing_sales_traffic_parent ({columns})
        VALUES ({placeholders})
        ON CONFLICT (report_date, sid, parent_asin) DO UPDATE SET
            {updates}, raw_id = EXCLUDED.raw_id, last_seen_at = now()
    """
    with connection.cursor() as cursor:
        cursor.executemany(sql, rows)


async def sync_sales_traffic_parent(
    *, days: int, initial: bool = False,
    store_names: tuple[str, ...] | None = None,
) -> dict[str, int]:
    lookback = INITIAL_DAYS if initial else max(days, 1)
    today = datetime.now(SHANGHAI).date()
    start_day = today - timedelta(days=lookback)
    end_day = today - timedelta(days=1)
    client = LingxingClient(default_timeout=180)
    # 产品表现接口令牌桶严格，按单日窗口请求并固定 60 秒间隔。
    # 2026-10-30 复测：15 秒间隔在真实载荷（length=10000）下触发多次 code=103，
    # 重试后退避反而更慢（20.3 分钟 vs 15.7 分钟）；小载荷探测不能代表真实限流，
    # 60 秒是该步骤约 15.7 分钟的硬下限，不得调小。
    api = RateLimitedLingxingClient(client, minimum_interval=60.0)
    result = {"stores": 0, "report_rows": 0, "stored_rows": 0, "days": lookback}
    try:
        with database_connection(profile="sync") as connection:
            context = _source_context(connection)
            stores = _store_rows(connection, store_names or TARGET_STORE_NAMES)
            if not stores:
                raise RuntimeError("没有可用的美国站点店铺")
            run_id = _start_run(connection, context, JOB_CODE, "US")
            stats = SyncStats()
            try:
                store_by_sid = {
                    sid: (seller_id, marketplace_id, site_code)
                    for sid, seller_id, marketplace_id, site_code in stores
                }
                for report_day in (
                    start_day + timedelta(days=offset)
                    for offset in range((end_day - start_day).days + 1)
                ):
                    print(
                        f"sales-traffic stores={len(stores)} day={report_day}",
                        flush=True,
                    )
                    report_rows = await _fetch_legacy_parent_rows(
                        api, stores, report_day
                    )
                    prepared = []
                    stg_rows = []
                    for report_row in report_rows:
                        sid = int(report_row["sid"])
                        seller_id, marketplace_id, site_code = store_by_sid[sid]
                        payload = {
                            "source_mode": "lingxing_product_performance_parent_fallback",
                            "seller_id": seller_id,
                            "marketplace_id": marketplace_id,
                            "sid": sid,
                            "site_code": site_code,
                            "source_payload": report_row.get("_source_payload", {}),
                            "report": {
                                "report_date": report_row["report_date"].isoformat(),
                                "parent_asin": report_row["parent_asin"],
                                "title": report_row.get("title"),
                            },
                        }
                        source_record_id = (
                            f"{sid}:{report_row['report_date']}:{report_row['parent_asin']}"
                        )
                        payload_hash = _payload_hash(payload)
                        prepared.append((source_record_id, payload, None, None, payload_hash))
                    raw_map, _ = _persist_raw_page(
                        connection, context, RESOURCE_CODE, prepared, run_id
                    ) if prepared else ({}, 0)
                    for report_row, prepared_row in zip(report_rows, prepared):
                        sid = int(report_row["sid"])
                        seller_id, marketplace_id, site_code = store_by_sid[sid]
                        source_record_id, _, _, _, payload_hash = prepared_row
                        raw_id = raw_map[(source_record_id, payload_hash)]
                        stg_rows.append(
                            (
                                context.source_account_id,
                                report_row["report_date"], sid, seller_id, marketplace_id,
                                site_code, report_row["parent_asin"], report_row["title"],
                                *(
                                    report_row.get(column, 0)
                                    for column in STG_COLUMNS[8:-2]
                                ),
                                raw_id, run_id,
                            )
                        )
                    if stg_rows:
                        _stg_upsert(connection, stg_rows)
                    connection.commit()
                    result["report_rows"] += len(report_rows)
                    result["stored_rows"] += len(stg_rows)
                    stats.rows_read += len(report_rows)
                    stats.rows_inserted += len(stg_rows)
                    stats.request_count += 1
                result["stores"] = len(stores)
                if result["stored_rows"] <= 0:
                    raise RuntimeError("美国站父ASIN销售与流量报告没有写入任何明细")
                _finish_run(connection, run_id, "success", stats)
            except BaseException as error:
                connection.rollback()
                _finish_run(connection, run_id, "failed", stats, f"{type(error).__name__}: {error}")
                raise
    finally:
        await client.close()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="同步美国站亚马逊父ASIN销售与流量报告")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="回看天数，默认10天")
    parser.add_argument("--initial", action="store_true", help="首次回溯最近90天")
    parser.add_argument("--store-name", action="append", help="只验证指定店铺，可重复传入")
    args = parser.parse_args()
    result = asyncio.run(
        sync_sales_traffic_parent(
            days=args.days,
            initial=args.initial,
            store_names=tuple(args.store_name) if args.store_name else TARGET_STORE_NAMES,
        )
    )
    print(
        f"美国站父ASIN销售与流量报告同步成功: stores={result['stores']}, "
        f"report_rows={result['report_rows']}, stored_rows={result['stored_rows']}, "
        f"days={result['days']}"
    )


if __name__ == "__main__":
    main()
