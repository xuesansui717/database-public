#!/usr/bin/env python3
"""一次性批量导出：领星【产品管理】所有在售产品的详情（productInfo）。

背景：2026-11-26 业务要求把领星所有在售 SKU 的产品基本信息批量取回并放到飞书。
详情接口 `POST /erp/sc/routing/data/local_inventory/productInfo` 每请求只能查一个产品，
令牌桶容量 1（间隔 1.05s），在售约 3.45 万个产品，全量约 10 小时。

设计：
* 产品清单来自 `stg.lingxing_product`（status=1 在售），按 product_id 升序逐个查询；
* 原始响应逐条写入 JSONL（可断点续跑：已成功的 product_id 直接跳过）；
* 限流/临时错误（code 103 / 3001008 / 429）按退避重试，最终失败记入 failed 文件；
* 全部完成后（或中途 Ctrl-C 后）可用 `--flatten-only` 把 JSONL 展平成 CSV，
  CSV 再上传飞书（上传步骤单独执行，不在本脚本内）。

在 ECS 上运行（生产白名单直连）::

    cd /opt/shujuku/current
    set -a; source /opt/shujuku/shared/.env; set +a
    /opt/shujuku/venv/bin/python scripts/fetch_lingxing_product_details.py

"""
from __future__ import annotations

import argparse
import asyncio
import csv
import sys
import time
from pathlib import Path
from typing import Any

import orjson

# 允许脚本放在发布目录之外（如 /opt/shujuku/shared）运行
_CANDIDATE_ROOTS = [
    Path(__file__).resolve().parents[1],
    Path("/opt/shujuku/current"),
    Path.cwd(),
]
for _root in _CANDIDATE_ROOTS:
    for _path in (_root / "scripts", _root):
        if str(_path) not in sys.path:
            sys.path.append(str(_path))

from lingxing_sdk import LingxingClient  # noqa: E402
from lingxing_limits import interval_for  # noqa: E402
from check_connection import database_connection  # noqa: E402

ENDPOINT = "/erp/sc/routing/data/local_inventory/productInfo"
INTERVAL = 1.05  # 令牌桶容量 1

OUT_DIR = Path(
    __import__("os").getenv(
        "PRODUCT_DETAILS_OUT_DIR",
        "/opt/shujuku/shared/run/product-details",
    )
)
JSONL_PATH = OUT_DIR / "products.jsonl"
FAILED_PATH = OUT_DIR / "failed.jsonl"
CSV_PATH = OUT_DIR / "product_details.csv"

RETRY_CODES = {103, 3001008, 429, 500, 502, 503}
RETRY_DELAYS = (2, 5, 10, 30, 60)

STATUS_TEXT = {0: "停售", 1: "在售", 2: "开发中", 3: "清仓"}
SPECIAL_ATTR = {1: "含电", 2: "纯电", 3: "液体", 4: "粉末", 5: "膏体", 6: "带磁"}
QC_METHOD = {1: "抽检", 2: "全检", 3: "免检"}

CSV_FIELDS = [
    "产品ID", "SKU", "SKU识别码", "产品名称", "款号(model)", "状态", "单位",
    "分类", "完整分类", "品牌", "开发者", "负责人", "采购员",
    "采购成本(人民币)", "采购交期(天)", "材质",
    "产品长(CM)", "产品宽(CM)", "产品高(CM)", "净重(G)", "毛重(G)",
    "包装长(CM)", "包装宽(CM)", "包装高(CM)",
    "外箱长(CM)", "外箱宽(CM)", "外箱高(CM)", "外箱实重(KG)", "单箱数量",
    "是否组合产品", "特殊属性", "质检方式",
    "中文报关名", "英文报关名", "申报单价", "中国HS Code", "美国HS Code", "美国税率(%)",
    "美国头程成本(含税)", "头程币种", "美国清关价格", "清关币种",
    "首选供应商", "首选供应商交期", "首选供应商含税单价", "报价币种", "报价备注",
    "采购备注", "产品描述", "产品图片", "标签",
]


def _load_done_ids() -> set[int]:
    done: set[int] = set()
    if JSONL_PATH.exists():
        with JSONL_PATH.open("rb") as fh:
            for line in fh:
                try:
                    rec = orjson.loads(line)
                except Exception:
                    continue
                if rec.get("ok") and rec.get("id") is not None:
                    done.add(int(rec["id"]))
    return done


def _active_products() -> list[tuple[int, str]]:
    with database_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT DISTINCT product_id, sku
            FROM stg.lingxing_product
            WHERE status = 1
            ORDER BY product_id
            """
        )
        return [(int(r[0]), r[1]) for r in cur.fetchall()]


async def _fetch_one(client: LingxingClient, product_id: int) -> dict[str, Any]:
    body = {"id": product_id}
    for attempt, delay in enumerate([0, *RETRY_DELAYS]):
        if delay:
            await asyncio.sleep(delay)
        try:
            resp = await client.post(ENDPOINT, body=body)
        except Exception as exc:  # 网络层异常，走退避
            message = str(exc)
            if "获取 access_token 失败" in message:
                # 凭证/白名单问题，重试无用
                return {"id": product_id, "ok": False, "code": -3, "message": message}
            if attempt >= len(RETRY_DELAYS):
                return {"id": product_id, "ok": False, "code": -1, "message": f"transport: {exc}"}
            continue
        if resp.code == 0 and isinstance(resp.data, dict) and resp.data:
            return {"id": product_id, "ok": True, "code": 0, "data": resp.data}
        if resp.code in RETRY_CODES:
            continue
        # 非重试类业务错误（如产品已删除）
        return {"id": product_id, "ok": False, "code": resp.code, "message": resp.message}
    return {"id": product_id, "ok": False, "code": -2, "message": "retry exhausted"}


async def fetch_all(limit: int | None = None) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    products = _active_products()
    done = _load_done_ids()
    todo = [(pid, sku) for pid, sku in products if pid not in done]
    if limit:
        todo = todo[:limit]
    print(f"在售产品 {len(products)}，已完成 {len(done)}，本次待取 {len(todo)}", flush=True)
    if not todo:
        return

    client = LingxingClient()
    ok = fail = 0
    t0 = time.time()
    with JSONL_PATH.open("ab") as out, FAILED_PATH.open("ab") as ferr:
        for idx, (pid, sku) in enumerate(todo, 1):
            rec = await _fetch_one(client, pid)
            if rec.get("ok"):
                ok += 1
                out.write(orjson.dumps(rec) + b"\n")
                out.flush()
            else:
                fail += 1
                rec["sku"] = sku
                ferr.write(orjson.dumps(rec) + b"\n")
                ferr.flush()
                print(f"[{idx}/{len(todo)}] 失败 id={pid} sku={sku} "
                      f"code={rec.get('code')} {rec.get('message')}", flush=True)
            if idx % 500 == 0:
                elapsed = time.time() - t0
                eta = elapsed / idx * (len(todo) - idx)
                print(f"[{idx}/{len(todo)}] ok={ok} fail={fail} "
                      f"elapsed={elapsed/60:.1f}min eta={eta/60:.1f}min", flush=True)
            await asyncio.sleep(INTERVAL)
    print(f"完成：ok={ok} fail={fail} 用时 {(time.time()-t0)/60:.1f} 分钟", flush=True)


# ── 展平 ─────────────────────────────────────────────────────


def _num(value: Any) -> Any:
    if value in (None, ""):
        return ""
    return value


def _names(items: Any, key: str) -> str:
    if not isinstance(items, list):
        return ""
    return "、".join(str(i.get(key) or "") for i in items if isinstance(i, dict) and i.get(key))


def _logistics(d: dict[str, Any], country: str) -> dict[str, Any]:
    for item in d.get("product_logistics_relation") or []:
        if isinstance(item, dict) and f"{country}_cg_transport_costs" in item:
            return item
    return {}


def _primary_quote(d: dict[str, Any]) -> dict[str, Any]:
    quotes = d.get("supplier_quote") or []
    for q in quotes:
        if q.get("is_primary") == 1:
            return q
    return quotes[0] if quotes else {}


def _first_step_price(quote: dict[str, Any]) -> tuple[Any, Any]:
    for q in quote.get("quotes") or []:
        steps = q.get("step_prices") or []
        if steps:
            # 取 MOQ 最小的一档
            best = sorted(steps, key=lambda s: s.get("moq") or 0)[0]
            return best.get("price_with_tax"), q.get("currency")
    return "", ""


def flatten_row(rec: dict[str, Any]) -> dict[str, Any]:
    d = rec["data"]
    us = _logistics(d, "US")
    quote = _primary_quote(d)
    price_tax, quote_ccy = _first_step_price(quote)
    special = d.get("special_attr") or []
    special_text = "、".join(SPECIAL_ATTR.get(int(s), str(s)) for s in special if str(s).strip() != "")
    nqc = d.get("new_qc_standard") or {}
    return {
        "产品ID": d.get("id"),
        "SKU": d.get("sku"),
        "SKU识别码": d.get("sku_identifier"),
        "产品名称": d.get("product_name"),
        "款号(model)": d.get("model"),
        "状态": STATUS_TEXT.get(d.get("status"), d.get("status")),
        "单位": d.get("unit"),
        "分类": d.get("category_name"),
        "完整分类": d.get("category_full_name"),
        "品牌": d.get("brand_name"),
        "开发者": d.get("product_developer"),
        "负责人": _names(d.get("permission_user_info"), "permission_user_name"),
        "采购员": d.get("cg_opt_username"),
        "采购成本(人民币)": _num(d.get("cg_price")),
        "采购交期(天)": _num(d.get("cg_delivery")),
        "材质": d.get("cg_product_material"),
        "产品长(CM)": _num(d.get("cg_product_length")),
        "产品宽(CM)": _num(d.get("cg_product_width")),
        "产品高(CM)": _num(d.get("cg_product_height")),
        "净重(G)": _num(d.get("cg_product_net_weight")),
        "毛重(G)": _num(d.get("cg_product_gross_weight")),
        "包装长(CM)": _num(d.get("cg_package_length")),
        "包装宽(CM)": _num(d.get("cg_package_width")),
        "包装高(CM)": _num(d.get("cg_package_height")),
        "外箱长(CM)": _num(d.get("cg_box_length")),
        "外箱宽(CM)": _num(d.get("cg_box_width")),
        "外箱高(CM)": _num(d.get("cg_box_height")),
        "外箱实重(KG)": _num(d.get("cg_box_weight")),
        "单箱数量": _num(d.get("cg_box_pcs")),
        "是否组合产品": "是" if d.get("is_combo") == 1 else "否",
        "特殊属性": special_text,
        "质检方式": nqc.get("qc_method_text") or QC_METHOD.get(nqc.get("qc_method"), ""),
        "中文报关名": d.get("bg_customs_export_name"),
        "英文报关名": d.get("bg_customs_import_name"),
        "申报单价": _num(d.get("bg_customs_import_price")),
        "中国HS Code": d.get("bg_export_hs_code"),
        "美国HS Code": d.get("bg_import_hs_code"),
        "美国税率(%)": _num(d.get("bg_tax_rate")),
        "美国头程成本(含税)": _num(us.get("US_cg_transport_costs")),
        "头程币种": us.get("US_currency"),
        "美国清关价格": _num(us.get("US_clearance_price")),
        "清关币种": us.get("US_clearance_price_currency"),
        "首选供应商": quote.get("supplier_name"),
        "首选供应商交期": _num(quote.get("quote_cg_delivery")),
        "首选供应商含税单价": _num(price_tax),
        "报价币种": quote_ccy,
        "报价备注": quote.get("quote_remark"),
        "采购备注": d.get("purchase_remark"),
        "产品描述": (d.get("description") or "")[:1000],
        "产品图片": d.get("pic_url"),
        "标签": _names(d.get("global_tags"), "tag_name"),
    }


def flatten() -> int:
    rows = 0
    with JSONL_PATH.open("rb") as fh, CSV_PATH.open("w", newline="", encoding="utf-8-sig") as out:
        writer = csv.DictWriter(out, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for line in fh:
            try:
                rec = orjson.loads(line)
            except Exception:
                continue
            if not rec.get("ok"):
                continue
            writer.writerow(flatten_row(rec))
            rows += 1
    print(f"CSV 写出 {rows} 行 → {CSV_PATH}")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=None, help="只取前 N 个（受控测试）")
    parser.add_argument("--flatten-only", action="store_true", help="不抓接口，只把 JSONL 展平成 CSV")
    args = parser.parse_args()
    if args.flatten_only:
        flatten()
        return
    asyncio.run(fetch_all(limit=args.limit))
    flatten()


if __name__ == "__main__":
    main()
