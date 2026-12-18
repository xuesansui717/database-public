#!/usr/bin/env python3
"""将中文业务库存总览按店铺归属同步到飞书部门电子表格。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_connection import database_connection  # noqa: E402
from lark_cli_runner import (  # noqa: E402
    LARK_RETRY_DELAYS,
    is_retryable_lark_error,
    run_lark_cli,
)
from publish_business_data import BUSINESS_TABLE, COLUMNS as BUSINESS_COLUMNS  # noqa: E402


# Store ownership is intentionally independent of the current operator name.
# Keep this mapping explicit so a personnel change cannot move a whole store
# between Feishu departments unexpectedly.
STORE_TO_DEPARTMENT = {
    # 运营中心-运营一部（童装1部）
    **{name: "运营中心-运营一部（童装1部）" for name in (
        "Alakuoti-CA", "Alakuoti-MX", "Alakuoti-US",
        "Belovance-CA", "Belovance-MX", "Belovance-US",
        "CHUMI-CA", "CHUMI-MX", "CHUMI-US",
        "DAXIANG-CA", "DAXIANG-EU-DE", "DAXIANG-EU-FR", "DAXIANG-EU-IT",
        "DAXIANG-MX", "DAXIANG-US",
        "EQSJIU-CA", "EQSJIU-MX", "EQSJIU-US",
        "HZS-CA", "HZS-MX", "HZS-US",
        "XIAOMOSHA-AE", "XIAOMOSHA-CA", "XIAOMOSHA-DE", "XIAOMOSHA-ES",
        "XIAOMOSHA-FR", "XIAOMOSHA-IE", "XIAOMOSHA-IT", "XIAOMOSHA-NL",
        "XIAOMOSHA-SA", "XIAOMOSHA-SE", "XIAOMOSHA-UK", "XIAOMOSHA-US",
    )},
    # 运营中心-运营二部（童装2部）
    **{name: "运营中心-运营二部（童装2部）" for name in (
        "HOZIY-BR", "HOZIY-CA", "HOZIY-MX", "DESHUI-CA", "DESHUI-MX", "DESHUI-US",
    )},
    # 运营中心-运营三部（女装2部）
    **{name: "运营中心-运营三部（女装2部）" for name in (
        "HUSKARY-MX", "HUSKARY-US", "Anrilita-CA", "Anrilita-MX", "Anrilita-US",
        "Camdoria-CA", "Camdoria-MX", "Camdoria-US", "Arolina沙特-SA", "Arolina阿联酋-AE",
    )},
    # 运营中心-运营四部（女装1部）
    **{name: "运营中心-运营四部（女装1部）" for name in (
        "BhzHJ-CA", "Gracyoga-CA", "Gracyoga-US", "Arolina-CA", "Arolina-MX", "Riluence-US",
    )},
    # User-confirmed store overrides for 运营中心-运营五部（女装3部）.
    **{name: "运营中心-运营五部（女装3部）" for name in (
        "Arolina-US", "HOZIY-US", "Mojituo-US", "Mojituo-MX", "Mojituo-CA",
    )},
}

TEXT_COLUMNS = {
    "店铺", "SKU", "子ASIN", "父ASIN", "国内库存口径", "款号", "花色",
    "运营（创建人）", "图片", "FBA仓库", "FBA MSKU", "FBA FNSKU", "FBA原始SKU",
    "FBA ASIN", "FBA品名/SKU", "FBA负责人", "FBA图片",
    "FBA商品名称", "FBA商品图片", "FBA品牌", "FBA品类", "FBA配送渠道",
    "FBA库存健康度", "FBA低库存费状态", "FBA建议动作", "FBA共享库存明细", "FBA预警状态",
}
PROFIT_COLUMN = "累计毛利润(CNY)"
DECIMAL_COLUMNS = {
    "FBA库存成本", "FBA单位成本", "FBA预计冗余", "FBA预计下月仓储费",
    "FBA最低库存水平", "FBA库存天数", "FBA短期库存天数", "FBA长期库存天数", "FBA售罄率",
    PROFIT_COLUMN,
}
DATE_COLUMNS = {"销量统计日期"}
TIMESTAMP_COLUMNS = {"数据更新时间", "业务表发布时间"}
EXCEL_EPOCH = datetime(1899, 12, 30)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
SHEET_NAME = "商品销售库存总览"
FOSHAN_SOURCE_WAREHOUSE_ID = 7386
FIFTH_DEPARTMENT = "运营中心-运营五部（女装3部）"
# 五部款号匹配仍参考全部既有店铺，避免排除店铺记录时误删店铺为空的共享库存补充行。
FIFTH_DEPARTMENT_STORES = {
    "Arolina-US", "HOZIY-US", "Mojituo-US", "Mojituo-MX", "Mojituo-CA",
}
# 这两个店铺仍是平台业务表中的有效数据，只从五部门飞书库存表出口排除。
# 单独维护排除集，避免删除映射后被误判为“未配置店铺”并中断整条流水线。
EXCLUDED_FEISHU_INVENTORY_STORES = {"Mojituo-MX", "Mojituo-CA"}

# 库里存在、但业务确认**不归属任何运营部门**的店铺（2026-11-24 逐个查库分类）：
# 均为空壳或已停用，0 在售 / 0 销量 / 0 FBA 库存 / 0 货件。
# 显式声明而不是“碰巧没数据所以没报错”，避免将来开始卖货时静默丢弃或整步失败。
# 若这些店铺恢复经营，需业务重新指定部门并从这里移除。
UNASSIGNED_STORES = {
    # 未开通市场（0 Listing）：巴西/墨西哥
    "Anrilita-BR", "Arolina-BR", "Camdoria-BR", "得水-BR",
    "HUSKARY-BR", "Riluence-BR", "Riluence-CA", "Riluence-MX",
    "Gracyoga-BR", "Gracyoga-MX",
    # 曾上架但已全部下架（在售 0，最后更新 2026-04~06）
    "XIAOMOSHA-BE", "XIAOMOSHA-MX", "XIAOMOSHA-PL", "XIAOMOSHA-TR",
    # 已停用：26 行 FBA 库存记录可用/预留/在途全为 0，最后更新 2026-04-17
    "HUSKARY-CA",
    # 领星店铺授权失败（store status=2）；恢复后需业务重新定部门
    "BhzHJ-BR", "BhzHJ-MX", "BhzHJ-US",
}
SUPPLEMENT_PREFIX_RULES = (
    ("MJT规则", ("SE", "MJT")),
    ("Arolina规则", ("20", "AR")),
    ("Hoziy规则", ("KY", "HZ")),
)
DOMESTIC_COLUMNS = (
    "未质检", "次品量", "国内库存", "可用锁定量", "在途库存",
    "国内0-15天库龄", "国内16-30天库龄", "国内31-90天库龄", "国内91天以上库龄",
)
SALES_COLUMNS = ("今天销量", "近3天销量", "近7天销量", "近14天销量", "近30天销量")
HISTORY_COLUMN = "历史销量"
# 飞书库存表把历史销量放右侧，并在最右边追加只读派生列「累计毛利润(CNY)」；
# 数据库业务表列结构不变（不改物理表），利润列由 ads.msku_profit_cumulative 联表计算。
COLUMNS = (
    tuple(column for column in BUSINESS_COLUMNS if column != HISTORY_COLUMN)
    + (HISTORY_COLUMN, PROFIT_COLUMN)
)

# 每批写入飞书的行数：单批 payload 约 2-4MB，lark-cli 内存占用可控
CHUNK_ROWS = 2000
# 写前自动扩列只容忍小幅补列（生产已知 57→58、56→58）；网格列数远小于
# 目标列数说明不是预期的模板，直接报错而不是把既有列整体错位重写。
MAX_COLUMN_GROW = 8
TARGETS_ENV = "FEISHU_BUSINESS_INVENTORY_TARGETS_FILE"
# 20008 瞬时形态：文档所有者/协作者含已删除用户时，读接口
# 间歇性报 "The user does not exist."（2026-09-11 运营一部库存表实测），
# 概率性失败可经重试穿透；若为持续性权限问题则重试后仍会失败。
BUSINESS_RETRYABLE_MARKERS = ("the user does not exist", " 20008")


def _is_retryable_lark_error(message: str) -> bool:
    return is_retryable_lark_error(message, BUSINESS_RETRYABLE_MARKERS)


def _json_value(value: Any, column: str) -> Any:
    if isinstance(value, datetime):
        if column in TIMESTAMP_COLUMNS:
            local_value = value.astimezone(SHANGHAI_TZ).replace(tzinfo=None)
            return (local_value - EXCEL_EPOCH).total_seconds() / 86400
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _dtypes() -> dict[str, str]:
    return {
        column: (
            "datetime64[ns]" if column in DATE_COLUMNS
            else "object" if column in TEXT_COLUMNS
            else "float64" if column in TIMESTAMP_COLUMNS
            else "float64" if column in DECIMAL_COLUMNS
            else "int64"
        )
        for column in COLUMNS
    }


def _supplement_route(style: Any, sku: Any, known_styles: set[str]) -> str | None:
    """Return the fifth-department route; style matching has priority over SKU prefixes."""
    normalized_style = str(style or "").strip()
    if normalized_style and normalized_style in known_styles:
        return "款号匹配"
    normalized_sku = str(sku or "").strip().upper()
    for route, prefixes in SUPPLEMENT_PREFIX_RULES:
        if normalized_sku.startswith(prefixes):
            return route
    return None


def _department_for_store(store: str) -> str | None:
    """Return the Feishu destination, or None for an excluded/unassigned store."""
    if store in EXCLUDED_FEISHU_INVENTORY_STORES:
        return None
    department = STORE_TO_DEPARTMENT.get(store)
    if department is None:
        if store in UNASSIGNED_STORES:
            return None
        raise RuntimeError(f"未配置店铺部门映射: {store}")
    return department


def _local_inventory_query() -> str:
    return f"""
    SELECT
        ps.business_sku,
        COALESCE(NULLIF(ps.attributes->>'legacy_style_code', ''), pst.style_code) AS style_code,
        COALESCE(NULLIF(ps.attributes->>'legacy_colorway_code', ''), cw.colorway_code) AS colorway_code,
        cw.parent_asin,
        ps.image_url,
        sum(COALESCE(f.product_qc_num, 0))::bigint AS uninspected_qty,
        sum(COALESCE(f.product_bad_num, 0))::bigint AS bad_qty,
        -- 飞书“国内库存”与业务表保持一致，取领星“可用量”。
        sum(COALESCE(f.product_valid_num, 0))::bigint AS total_qty,
        sum(COALESCE(f.good_lock_num, 0))::bigint AS good_locked_qty,
        sum(COALESCE(f.quantity_receive, 0) + COALESCE(f.product_onway, 0))::bigint AS onway_qty,
        sum(COALESCE(age.age_0_15, 0))::bigint AS age_0_15,
        sum(COALESCE(age.age_16_30, 0))::bigint AS age_16_30,
        sum(COALESCE(age.age_31_90, 0))::bigint AS age_31_90,
        sum(COALESCE(age.age_91_plus, 0))::bigint AS age_91_plus,
        max(f.data_updated_at) AS data_updated_at
    FROM dwd.fact_local_inventory_current f
    JOIN mdm.warehouse w ON w.warehouse_id = f.warehouse_id
    JOIN mdm.product_sku ps ON ps.product_sku_id = f.product_sku_id
    LEFT JOIN mdm.product_style pst ON pst.product_style_id = ps.product_style_id
    LEFT JOIN mdm.product_colorway cw ON cw.product_colorway_id = ps.product_colorway_id
    LEFT JOIN LATERAL (
        SELECT
            sum(CASE WHEN item->>'name' = '0-15天库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age_0_15,
            sum(CASE WHEN item->>'name' = '16-30天库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age_16_30,
            sum(CASE WHEN item->>'name' = '31-90天库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age_31_90,
            sum(CASE WHEN item->>'name' = '91天以上库龄'
                THEN COALESCE(NULLIF(item->>'qty', '')::bigint, 0) ELSE 0 END) AS age_91_plus
        FROM jsonb_array_elements(COALESCE(f.stock_age_list, '[]'::jsonb)) AS item
    ) AS age ON true
    WHERE f.product_sku_id IS NOT NULL
      AND w.source_warehouse_id = {FOSHAN_SOURCE_WAREHOUSE_ID}
    GROUP BY
        ps.business_sku,
        ps.attributes->>'legacy_style_code', pst.style_code,
        ps.attributes->>'legacy_colorway_code', cw.colorway_code,
        cw.parent_asin, ps.image_url
    ORDER BY ps.business_sku
    """


def _local_inventory_by_sku(connection: Any) -> dict[str, dict[str, Any]]:
    columns = (
        "business_sku", "style_code", "colorway_code", "parent_asin", "image_url",
        "uninspected_qty", "bad_qty", "total_qty", "good_locked_qty", "onway_qty",
        "age_0_15", "age_16_30", "age_31_90", "age_91_plus", "data_updated_at",
    )
    return {
        str(row[0]): dict(zip(columns, row))
        for row in connection.execute(_local_inventory_query()).fetchall()
    }


def _apply_domestic(row: list[Any], local: dict[str, Any] | None) -> None:
    mapping = {
        "未质检": "uninspected_qty", "次品量": "bad_qty", "国内库存": "total_qty",
        "可用锁定量": "good_locked_qty", "在途库存": "onway_qty",
        "国内0-15天库龄": "age_0_15", "国内16-30天库龄": "age_16_30",
        "国内31-90天库龄": "age_31_90", "国内91天以上库龄": "age_91_plus",
    }
    for column, key in mapping.items():
        row[COLUMNS.index(column)] = _json_value((local or {}).get(key, 0), column)


def _split_fba_mskus(value: Any) -> list[str]:
    """拆分业务表 FBA MSKU 列：按顿号分隔，去空、去重并保持原顺序。"""
    parts: list[str] = []
    for part in str(value or "").split("、"):
        text = part.strip()
        if text and text not in parts:
            parts.append(text)
    return parts


def _profit_indexes(
    connection: Any,
) -> tuple[dict[tuple[str, str], list[Decimal | None]], dict[tuple[str, str], set[str]]]:
    """读取累计利润只读视图，构造 (店铺,MSKU) 精确索引与 (店铺,SKU) 候选索引。"""
    rows = connection.execute(
        """
        SELECT store_name, msku, sku, gross_profit_cny
        FROM ads.msku_profit_cumulative
        WHERE COALESCE(store_name, '') <> ''
          AND COALESCE(msku, '') <> ''
        """
    ).fetchall()
    exact: dict[tuple[str, str], list[Decimal | None]] = {}
    sku_mskus: dict[tuple[str, str], set[str]] = {}
    for store_name, msku, sku, gross_profit in rows:
        store = str(store_name or "").strip()
        msku_text = str(msku or "").strip()
        sku_text = str(sku or "").strip()
        value = gross_profit if isinstance(gross_profit, Decimal) else (
            None if gross_profit is None else Decimal(str(gross_profit))
        )
        exact.setdefault((store, msku_text), []).append(value)
        if sku_text:
            sku_mskus.setdefault((store, sku_text), set()).add(msku_text)
    return exact, sku_mskus


def match_cumulative_gross_profit(
    store: Any,
    sku: Any,
    fba_msku: Any,
    exact_index: dict[tuple[str, str], list[Decimal | None]],
    sku_msku_index: dict[tuple[str, str], set[str]],
) -> Decimal | None:
    """按业务行返回累计毛利润(CNY)，匹配不到/歧义/无数据一律 None（展示留空）。

    规则：
    * 无店铺（五部门无店铺补充行/未归属）一律 None；
    * FBA MSKU 非空：按「、」拆分为多个 MSKU，全部精确命中 (店铺,MSKU) 才求和；
      任一段未命中、命中多条或值为空，整行留空；
    * FBA MSKU 为空：按 (店铺,SKU) 唯一候选 MSKU 回退；候选不唯一或映射不上留空；
    * 真实 0 值/负毛利润原样返回，不写作空白；空值才留空。
    """
    store_text = str(store or "").strip()
    if not store_text:
        return None
    parts = _split_fba_mskus(fba_msku)
    if parts:
        total = Decimal("0")
        for msku in parts:
            candidates = exact_index.get((store_text, msku))
            if not candidates or len(candidates) != 1:
                return None
            value = candidates[0]
            if value is None:
                return None
            total += value
        return total
    sku_text = str(sku or "").strip()
    if not sku_text:
        return None
    mskus = sku_msku_index.get((store_text, sku_text))
    if not mskus or len(mskus) != 1:
        return None
    candidates = exact_index.get((store_text, next(iter(mskus))))
    if not candidates or len(candidates) != 1:
        return None
    return candidates[0]


def _supplemental_row(
    local: dict[str, Any], data_updated_at: Any | None = None
) -> list[Any]:
    values: dict[str, Any] = {column: None for column in COLUMNS}
    values.update({column: 0 for column in SALES_COLUMNS})
    values.update({column: 0 for column in DOMESTIC_COLUMNS})
    values.update({
        "店铺": "",
        "SKU": local["business_sku"],
        "父ASIN": local.get("parent_asin"),
        "国内库存口径": "公司SKU共享",
        "款号": local.get("style_code"),
        "花色": local.get("colorway_code"),
        "图片": local.get("image_url"),
        # Supplemental rows do not exist in the business table, so use the
        # same global freshness anchor as the published business table.
        "数据更新时间": data_updated_at or local.get("data_updated_at"),
    })
    for column in COLUMNS:
        if column == PROFIT_COLUMN:
            # 五部门补充行（无店铺）无利润归属，必须保持空白而非 0。
            continue
        if column in TEXT_COLUMNS or column in DATE_COLUMNS or column in TIMESTAMP_COLUMNS:
            continue
        if column in DECIMAL_COLUMNS:
            values[column] = 0.0
        elif values[column] is None:
            values[column] = 0
    row = [_json_value(values[column], column) for column in COLUMNS]
    # Supplemental rows do not come from the business table, so apply the
    # same Foshan inventory mapping used for normal store rows.  Without this
    # step all domestic fields remain at the initialization value of zero.
    _apply_domestic(row, local)
    return row


def fetch_rows() -> dict[str, list[list[Any]]]:
    # 物理表只有 BUSINESS_COLUMNS；历史销量与新增利润列只在输出层重排/派生。
    quoted = ", ".join(
        '"' + column.replace('"', '""') + '"' for column in BUSINESS_COLUMNS
    )
    query = f'SELECT {quoted} FROM {BUSINESS_TABLE} ORDER BY "店铺", "SKU", "子ASIN"'
    grouped: dict[str, list[list[Any]]] = {name: [] for name in sorted(set(STORE_TO_DEPARTMENT.values()))}
    seen_stores: set[str] = set()
    base_rows: list[list[Any]] = []
    fifth_styles: set[str] = set()
    business_skus: set[str] = set()
    with database_connection("sync") as connection:
        with connection.cursor(name="feishu_business_inventory_by_department") as cursor:
            cursor.execute(query)
            while rows := cursor.fetchmany(2000):
                for row in rows:
                    physical = dict(zip(BUSINESS_COLUMNS, row))
                    ordered = [
                        physical.get(column) if column != PROFIT_COLUMN else None
                        for column in COLUMNS
                    ]
                    store = str(physical.get("店铺") or "")
                    seen_stores.add(store)
                    style = str(physical.get("款号") or "").strip()
                    sku = str(physical.get("SKU") or "").strip()
                    if store in FIFTH_DEPARTMENT_STORES and style:
                        fifth_styles.add(style)
                    if sku:
                        business_skus.add(sku)
                    department = _department_for_store(store)
                    if department is None:
                        continue
                    base_rows.append([
                        _json_value(value, column)
                        for column, value in zip(COLUMNS, ordered)
                    ])
        local_by_sku = _local_inventory_by_sku(connection)
        profit_exact, profit_sku_mskus = _profit_indexes(connection)
        global_data_updated_at = connection.execute(
            f'SELECT max("数据更新时间") FROM {BUSINESS_TABLE}'
        ).fetchone()[0]

    profit_index = COLUMNS.index(PROFIT_COLUMN)
    for row in base_rows:
        sku = str(row[COLUMNS.index("SKU")] or "").strip()
        store = str(row[COLUMNS.index("店铺")] or "")
        profit = match_cumulative_gross_profit(
            store,
            sku,
            row[COLUMNS.index("FBA MSKU")],
            profit_exact,
            profit_sku_mskus,
        )
        row[profit_index] = _json_value(profit, PROFIT_COLUMN)
        _apply_domestic(row, local_by_sku.get(sku))
        grouped[STORE_TO_DEPARTMENT[store]].append(row)

    supplement_counts: dict[str, int] = {}
    for sku, local in local_by_sku.items():
        if sku in business_skus:
            continue
        route = _supplement_route(local.get("style_code"), sku, fifth_styles)
        if route is None:
            continue
        grouped[FIFTH_DEPARTMENT].append(
            _supplemental_row(local, global_data_updated_at)
        )
        supplement_counts[route] = supplement_counts.get(route, 0) + 1
    if supplement_counts:
        detail = "、".join(f"{key}={value}" for key, value in sorted(supplement_counts.items()))
        print(f"{FIFTH_DEPARTMENT}补充无店铺SKU={sum(supplement_counts.values())}（{detail}）")
    missing = sorted(set(STORE_TO_DEPARTMENT) - seen_stores)
    if missing:
        print(f"映射表中本轮无数据的店铺: {', '.join(missing)}", file=sys.stderr)
    return grouped


def typed_sheet(name: str, rows: list[list[Any]]) -> dict[str, Any]:
    formats = {}
    for column in COLUMNS:
        if column == "销量统计日期":
            formats[column] = "yyyy-mm-dd"
        elif column in TIMESTAMP_COLUMNS:
            formats[column] = "yyyy-mm-dd hh:mm:ss"
        elif column in DECIMAL_COLUMNS:
            formats[column] = "0.00"
        elif column not in TEXT_COLUMNS:
            formats[column] = "0"
    return {
        "name": name,
        "mode": "overwrite",
        "header": True,
        "allow_overwrite": True,
        "columns": list(COLUMNS),
        "data": rows,
        "dtypes": _dtypes(),
        "formats": formats,
    }


def _write_header(token: str) -> None:
    last_column = _column_name(len(COLUMNS))
    run_lark(
        [
            "sheets", "+cells-set", "--spreadsheet-token", token,
            "--sheet-name", SHEET_NAME, "--range", f"A1:{last_column}1",
            "--cells", "-",
        ],
        [[{"value": column} for column in COLUMNS]],
    )


def run_lark(args: list[str], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return run_lark_cli(
        args,
        payload=payload,
        identity="bot",
        protocol="cli",
        retryable_markers=BUSINESS_RETRYABLE_MARKERS,
    )


def _column_name(column_number: int) -> str:
    if column_number < 1:
        raise ValueError("column_number must be positive")
    name = ""
    current = column_number
    while current:
        current, remainder = divmod(current - 1, 26)
        name = chr(ord("A") + remainder) + name
    return name


def inspect_target(token: str) -> dict[str, int | str]:
    if not token:
        raise RuntimeError("飞书工作簿 token 为空")
    result = run_lark([
        "sheets", "+workbook-info", "--spreadsheet-token", token,
    ])
    sheets = result.get("data", {}).get("sheets", [])
    target = next(
        (sheet for sheet in sheets if sheet.get("sheet_name") == SHEET_NAME),
        None,
    )
    if target is None:
        raise RuntimeError(f"飞书工作簿缺少工作表: {SHEET_NAME}")
    return {
        "sheet_id": str(target.get("sheet_id", "")),
        "row_count": int(target.get("row_count", 0) or 0),
        "column_count": int(target.get("column_count", 0) or 0),
    }


def ensure_column_capacity(
    token: str,
    info: dict[str, int | str] | None = None,
    *,
    required_columns: int = len(COLUMNS),
) -> dict[str, int | str]:
    """写表头前确保网格列数 >= required_columns。

    飞书 ``+dim-insert`` 只能在既有范围内“之前插入”，position 不能等于
    column_count（最后一列之后会报 ``invalid insert position``）。因此在
    **最后一列现有列之前**插入 grow 列：57 列 (A..BE) 时 position=BE，
    原 BE「历史销量」右移到 BF，总列数变为 58。随后清空 BF 列（因为
    ``+table-put`` 的 None 不会清除单元格旧内容），再由 ``publish`` 的
    ``_write_header``（A1:BF1）与每块 ``+table-put``（按 COLUMNS 全量 58 列）
    把 BE 重写为「历史销量」、BF 重写为「累计毛利润(CNY)」并套用格式，
    旧 BE 数据不残留。
    """
    current = info if info is not None else inspect_target(token)
    if required_columns < 1:
        raise RuntimeError(f"目标列数非法: {required_columns}")
    raw_count = current.get("column_count")
    try:
        column_count = int(raw_count)
    except (TypeError, ValueError):
        raise RuntimeError(
            f"飞书工作表 {SHEET_NAME} 网格列数异常: {raw_count!r}"
        ) from None
    if column_count <= 0:
        raise RuntimeError(
            f"飞书工作表 {SHEET_NAME} 网格列数异常: {column_count}"
        )
    if column_count >= required_columns:
        return current
    grow = required_columns - column_count
    if grow > MAX_COLUMN_GROW:
        raise RuntimeError(
            f"飞书工作表 {SHEET_NAME} 网格列数异常: 当前 {column_count}，"
            f"目标 {required_columns}，一次扩列 {grow} 超过上限 {MAX_COLUMN_GROW}"
        )
    # position 指向最后一列现有列（如 57 列时为 BE，0-based index 56），在其之前插入
    # grow 列；原最后一列落到 required_columns-1（BF，index 57），被随后的全列重写覆盖。
    run_lark([
        "sheets", "+dim-insert",
        "--spreadsheet-token", token,
        "--sheet-name", SHEET_NAME,
        "--position", _column_name(column_count),
        "--count", str(grow),
        "--inherit-style", "before",
    ])
    updated = inspect_target(token)
    updated_count = int(updated.get("column_count", 0) or 0)
    if updated_count < required_columns:
        raise RuntimeError(
            f"飞书扩列后列数仍不足: {updated_count} < {required_columns}"
        )
    if updated_count != required_columns:
        raise RuntimeError(
            f"飞书扩列后列数不匹配: {updated_count} != {required_columns}"
        )
    # 飞书 +table-put 对 None/空值不会清掉单元格原有内容。在最后一列前插入后，
    # 原最后一列（历史销量）的数据落到新的最后一列 BF；新利润列该行为空时，
    # 旧历史销量会残留在 BF，并被 0.00 格式显示成伪值（2026-12-17 临时工作簿实测）。
    # 因此扩列后先清空 BF 列全部内容（表头随后由 _write_header 重写），再由
    # publish 按 COLUMNS 全列写入；插入出来的中间列本身是空白列，无需清理。
    last_column = _column_name(required_columns)
    row_count = int(updated.get("row_count", 0) or 0)
    if row_count > 0:
        run_lark([
            "sheets", "+cells-clear",
            "--spreadsheet-token", token,
            "--sheet-name", SHEET_NAME,
            "--range", f"{last_column}1:{last_column}{row_count}",
            "--scope", "content", "--yes",
        ])
    print(
        f"飞书工作表 {SHEET_NAME} 扩列: {column_count} -> {updated_count}",
        flush=True,
    )
    return updated


def _numeric_cell_matches(expected: Any, actual: Any) -> bool:
    """严格 numeric 对账：空白只匹配空白，0/负数必须真实数值，不允许 None↔0 混同。"""
    expected_blank = expected is None or (isinstance(expected, str) and not expected.strip())
    actual_blank = actual is None or (isinstance(actual, str) and not actual.strip())
    if expected_blank:
        return actual_blank
    if actual_blank:
        return False
    try:
        return Decimal(str(expected)) == Decimal(str(actual))
    except (InvalidOperation, TypeError, ValueError):
        return False


def validate_published_rows(token: str, rows: list[list[Any]]) -> None:
    checks = [(1, "店铺")]
    if rows:
        checks.extend(((2, str(rows[0][0])), (len(rows) + 1, str(rows[-1][0]))))
    for row_number, expected in checks:
        result = run_lark([
            "sheets", "+csv-get", "--spreadsheet-token", token,
            "--sheet-name", SHEET_NAME,
            "--range", f"A{row_number}:A{row_number}",
            "--max-chars", "2000",
        ])
        actual = result.get("data", {}).get("annotated_csv", "")
        if expected not in actual:
            raise RuntimeError(
                f"飞书写后回读不一致: row={row_number}, expected={expected!r}"
            )

    profit_index = COLUMNS.index(PROFIT_COLUMN)
    sample_indexes: set[int] = set()
    if rows:
        sample_indexes.update((0, len(rows) - 1))
    for index, row in enumerate(rows):
        if not row[0]:
            sample_indexes.add(index)
            break
    for index, row in enumerate(rows):
        if any(row[COLUMNS.index(column)] not in (None, 0, "") for column in DOMESTIC_COLUMNS):
            sample_indexes.add(index)
            break
    for predicate in (
        lambda value: value is None or value == "",
        lambda value: value is not None and value != "",
        lambda value: isinstance(value, (int, float, Decimal)) and value < 0,
    ):
        for index, row in enumerate(rows):
            if predicate(row[profit_index]):
                sample_indexes.add(index)
                break

    sample_columns = (
        0,
        1,
        COLUMNS.index(HISTORY_COLUMN),
        profit_index,
        *range(COLUMNS.index("国内库存"), COLUMNS.index("国内91天以上库龄") + 1),
    )
    numeric_sample_columns = {
        COLUMNS.index(HISTORY_COLUMN),
        profit_index,
        *range(COLUMNS.index("国内库存"), COLUMNS.index("国内91天以上库龄") + 1),
    }
    sample_width = len(COLUMNS)
    for index in sorted(sample_indexes):
        row_number = index + 2
        result = run_lark([
            "sheets", "+cells-get", "--spreadsheet-token", token,
            "--sheet-name", SHEET_NAME,
            "--range", f"A{row_number}:{_column_name(sample_width)}{row_number}",
            "--include", "value",
        ])
        ranges = result.get("data", {}).get("ranges", [])
        cells = ranges[0].get("cells", []) if ranges else []
        actual_row = cells[0] if cells else []
        if len(actual_row) < sample_width:
            raise RuntimeError(f"飞书抽样对账失败: row={row_number}, 返回列数不足")
        for column_index in sample_columns:
            expected = rows[index][column_index]
            actual = actual_row[column_index].get("value") if isinstance(actual_row[column_index], dict) else None
            if column_index in numeric_sample_columns:
                if not _numeric_cell_matches(expected, actual):
                    raise RuntimeError(
                        f"飞书抽样对账失败: row={row_number}, "
                        f"column={COLUMNS[column_index]}, expected={expected!r}, actual={actual!r}"
                    )
            elif str(expected or "") != str(actual or ""):
                raise RuntimeError(
                    f"飞书抽样对账失败: row={row_number}, "
                    f"column={COLUMNS[column_index]}, expected={expected!r}, actual={actual!r}"
                )
    print(f"飞书抽样对账通过: samples={len(sample_indexes)}", flush=True)

def publish(
    token: str,
    rows: list[list[Any]],
    *,
    create: bool = False,
    folder_token: str = "",
    target_info: dict[str, int | str] | None = None,
) -> dict[str, Any]:
    if create:
        payload = {"sheets": [typed_sheet(SHEET_NAME, rows)]}
        return run_lark(
            ["sheets", "+workbook-create", "--title", "商品销售库存总览表",
             "--folder-token", folder_token, "--sheets", "-"],
            payload,
        )
    ensure_column_capacity(token, target_info)
    _write_header(token)
    # 分批写入：整部门一次 table-put 会让 lark-cli 把全部数据载入内存，
    # 在流水线内存配额下被内核限流卡死（2026-08-28 事故），改为逐块定位写。
    result: dict[str, Any] = {}
    for start in range(0, max(len(rows), 1), CHUNK_ROWS):
        chunk = rows[start : start + CHUNK_ROWS]
        sheet = typed_sheet(SHEET_NAME, chunk)
        if start:
            sheet["header"] = False
            sheet["start_cell"] = f"A{start + 2}"  # 第1行表头，数据从第2行起
        result = run_lark(
            ["sheets", "+table-put", "--spreadsheet-token", token, "--sheets", "-"],
            {"sheets": [sheet]},
        )
        time.sleep(0.35)
    return result


def clear_stale_rows(token: str, *, rows: int, clear_rows: int, clear_columns: int) -> None:
    """Remove old trailing rows only after the new sheet passed reconciliation."""
    new_last_row = rows + 1
    if clear_rows <= new_last_row:
        return
    last_column = _column_name(max(clear_columns, 1))
    run_lark([
        "sheets", "+cells-clear", "--spreadsheet-token", token,
        "--sheet-name", SHEET_NAME,
        "--range", f"A{new_last_row + 1}:{last_column}{clear_rows}",
        "--scope", "content", "--yes",
    ])


def sync_feishu_business_inventory(
    targets: dict[str, dict[str, Any]],
    *,
    dry_run: bool = False,
    departments: set[str] | None = None,
) -> dict[str, Any]:
    expected_departments = set(STORE_TO_DEPARTMENT.values())
    if set(targets) != expected_departments:
        missing = sorted(expected_departments - set(targets))
        extra = sorted(set(targets) - expected_departments)
        raise RuntimeError(f"飞书部门目标配置不完整: missing={missing}, extra={extra}")

    tokens = [str(target.get("token", "")) for target in targets.values()]
    if any(not token for token in tokens):
        raise RuntimeError("飞书部门目标配置存在空 token")
    if len(tokens) != len(set(tokens)):
        raise RuntimeError("飞书部门目标配置存在重复 token")
    selected_departments = departments or expected_departments
    unknown_departments = selected_departments - expected_departments
    if unknown_departments:
        raise RuntimeError(f"未配置飞书部门: {sorted(unknown_departments)}")

    target_info = (
        {}
        if dry_run
        else {
            department: inspect_target(str(target["token"]))
            for department, target in targets.items()
            if department in selected_departments
        }
    )
    grouped = fetch_rows()
    total = sum(len(grouped[department]) for department in selected_departments)
    print(f"业务表总行数={total}")
    published = 0
    for department, target in targets.items():
        if department not in selected_departments:
            continue
        rows = grouped[department]
        print(f"{department}: rows={len(rows)}", flush=True)
        if dry_run:
            continue
        token = str(target["token"])
        info = ensure_column_capacity(token, target_info[department])
        publish(
            token,
            rows,
            target_info=info,
        )
        validate_published_rows(token, rows)
        clear_stale_rows(
            token,
            rows=len(rows),
            clear_rows=int(info["row_count"]),
            clear_columns=max(int(info["column_count"]), len(COLUMNS)),
        )
        published += len(rows)
        print(f"{department}: published", flush=True)
    if not dry_run and published != total:
        raise RuntimeError(
            f"部门发布行数不一致: published={published}, total={total}"
        )
    return {
        "rows": total,
        "departments": len(targets),
        "published_rows": published,
        "dry_run": dry_run,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tokens-file", type=Path)
    parser.add_argument("--targets-json")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--department", action="append", choices=sorted(set(STORE_TO_DEPARTMENT.values())),
        help="只同步指定部门；可重复传入多个部门，默认同步全部五部门",
    )
    args = parser.parse_args()
    env_tokens_file = os.getenv(TARGETS_ENV, "")
    if not args.tokens_file and not args.targets_json and not env_tokens_file:
        parser.error("必须提供 --tokens-file 或 --targets-json")
    targets = (
        json.loads(args.targets_json)
        if args.targets_json
        else json.loads(
            (args.tokens_file or Path(env_tokens_file)).read_text(encoding="utf-8")
        )
    )
    sync_feishu_business_inventory(
        targets,
        dry_run=args.dry_run,
        departments=set(args.department) if args.department else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
