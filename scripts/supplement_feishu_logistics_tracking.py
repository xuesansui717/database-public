#!/usr/bin/env python3
"""将物流跟踪-v2中缺失的FBA货件追加到业务物流跟踪表。"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from typing import Any


SOURCE_BASE_TOKEN = "YOURc4568a787ac219abd161770"
SOURCE_TABLE_ID = "tblf8a41f60a13f1"
TARGET_BASE_TOKEN = "YOUR4a5d4b0071f1a86be7232fe"
TARGET_TABLE_ID = "tblffc2209e312b5"

SOURCE_FIELDS = (
    "FBA单号",
    "货件状态",
    "店铺",
    "运营",
    "货代",
    "跟踪单号",
    "送达时间",
    "系统TO",
    "国家",
    "发货日期",
)
TARGET_FIELDS = (
    "FBA号",
    "货件状态",
    "店铺",
    "运营",
    "物流商",
    "跟踪单号",
    "开始送达时间",
    "系统TO",
    "国家",
    "发货日期",
)

STATUS_MAPPING = {
    "卖家已创建货件，但尚未发货": "WORKING",
    "货件已就绪，等待承运人取件": "READY_TO_SHIP",
    "承运人已取件": "SHIPPED",
    "承运人已通知亚马逊配送中心，如既货件的存在": "IN_TRANSIT",
    "承运人已将货件配送至亚马逊配送中心": "DELIVERED",
    "货件已在亚马逊配送中心的收货区域登记": "CHECKED_IN",
    "货件已到达亚马逊配送中心，但有部分商品尚未标记为已收到": "RECEIVING",
    "货件已到达亚马逊配送中心，且所有商品已标记为已收到": "CLOSED",
    "卖家在将货件发送至亚马逊配送中心后取消了货件": "CANCELLED",
    "卖家在将货件发送至亚马逊配送中心前取消了货件": "CANCELLED",
}
COUNTRY_MAPPING = {
    "美国": "US",
    "加拿大": "CA",
    "英国": "UK",
    "阿联酋": "阿联酋",
    "沙特阿拉伯": "沙特",
    "沙特": "沙特",
}


def _run_lark(arguments: list[str]) -> dict[str, Any]:
    result = subprocess.run(
        ["lark-cli", *arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    start = result.stdout.find("{")
    if start < 0:
        raise RuntimeError("lark-cli did not return a JSON response")
    return json.loads(result.stdout[start:])


def _list_records(
    base_token: str,
    table_id: str,
    fields: tuple[str, ...],
) -> list[list[Any]]:
    records: list[list[Any]] = []
    offset = 0
    while True:
        arguments = [
            "base",
            "+record-list",
            "--base-token",
            base_token,
            "--table-id",
            table_id,
            "--offset",
            str(offset),
            "--limit",
            "200",
            "--format",
            "json",
            "--as",
            "user",
        ]
        for field in fields:
            arguments.extend(("--field-id", field))

        payload = _run_lark(arguments)["data"]
        page = payload.get("data") or []
        records.extend(page)
        if not payload.get("has_more") or not page:
            break
        offset += len(page)
    return records


def _datetime_value(value: Any) -> str | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _operator_value(value: Any) -> list[dict[str, str]] | None:
    if not value:
        return None
    operators = [{"id": item["id"]} for item in value if item.get("id")]
    return operators or None


def _target_row(source: list[Any]) -> list[Any]:
    return [
        source[0],
        STATUS_MAPPING.get(source[1], source[1]) if source[1] else None,
        source[2] or None,
        _operator_value(source[3]),
        source[4] or None,
        source[5] or None,
        _datetime_value(source[6]),
        source[7] or None,
        COUNTRY_MAPPING.get(source[8], source[8]) if source[8] else None,
        _datetime_value(source[9]),
    ]


def main() -> None:
    source_records = _list_records(
        SOURCE_BASE_TOKEN, SOURCE_TABLE_ID, SOURCE_FIELDS
    )
    target_records = _list_records(
        TARGET_BASE_TOKEN, TARGET_TABLE_ID, ("FBA号",)
    )
    existing_fba = {
        str(record[0]).strip()
        for record in target_records
        if record and record[0]
    }
    missing = [
        record
        for record in source_records
        if record and record[0] and str(record[0]).strip() not in existing_fba
    ]

    print(
        f"来源={len(source_records)} 目标唯一FBA={len(existing_fba)} "
        f"待新增={len(missing)}"
    )
    for start in range(0, len(missing), 200):
        rows = [_target_row(record) for record in missing[start : start + 200]]
        _run_lark(
            [
                "base",
                "+record-batch-create",
                "--base-token",
                TARGET_BASE_TOKEN,
                "--table-id",
                TARGET_TABLE_ID,
                "--json",
                json.dumps({"fields": TARGET_FIELDS, "rows": rows}, ensure_ascii=False),
                "--format",
                "json",
                "--as",
                "user",
            ]
        )
        print(f"新增批次 {start // 200 + 1}: {len(rows)} 条")

    # “物流状态-新版”是目标表Lookup字段，会按FBA号自动读取来源表“轨迹信息”。
    print(f"完成：新增 {len(missing)} 条，未修改或删除已有记录")


if __name__ == "__main__":
    main()
