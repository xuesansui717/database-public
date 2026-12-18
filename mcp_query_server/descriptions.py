"""业务入口说明表（mcp_query_server，人工维护）。

catalog 工具给每个对象的一句话业务说明，来源：
* docs/runbooks/codex-数据库只读访问提示词.md「常用入口」一节；
* AGENTS.md §2 各模块说明与 ads_cn / 业务 视图定义的归纳。
允许人工维护：新增视图若没有登记，catalog 会回退到数据库对象注释，
再回退到「（暂无人工说明，可用 describe 看列与示例行）」。

2026-11-12 权限现状下 ro_codex 可读 82 个对象：
ads 41 / ads_cn 37 / 业务 4。以库内实际可见为准，本表允许少于实际对象。
"""
from __future__ import annotations

# (schema, name) -> 一句话业务说明
DESCRIPTIONS: dict[tuple[str, str], str] = {
    # ---------------- 业务（中文物理表，业务人员直接用） ----------------
    ("业务", "商品销售库存总览"): (
        "销售+库存总览，粒度=店铺+公司SKU+子ASIN。国内库存是公司共享库存，"
        "跨店铺/跨子ASIN汇总时不能相加（会重复计算）；金额/销量以本表日期窗口为准"
    ),
    ("业务", "业务报告（父ASIN）"): (
        "美国站父ASIN销售与流量日报（日期+店铺+站点+父ASIN粒度，滚动保留近90天，USD）"
    ),
    ("业务", "广告报告（父ASIN）"): (
        "父ASIN广告业务报告（SP+SD+SB，日期+店铺+父ASIN粒度，花费与广告总账一致，USD）"
    ),
    ("业务", "数据更新状态"): (
        "各数据模块最近运行/成功时间与数据截至日期；查『最近数据』前先看这张，"
        "不要假设数据是实时的"
    ),
    # ---------------- ads_cn（中文业务视图） ----------------
    ("ads_cn", "销售日报"): (
        "销售日报，粒度=日期+店铺+子ASIN+MSKU+币种；金额保留原币种，跨币种不得直接相加"
    ),
    ("ads_cn", "销量趋势"): ("销量按日聚合趋势（看大盘走势用）"),
    ("ads_cn", "商品Listing总览"): (
        "商品与Listing总览（Listing粒度），含款号/花色/色号/尺码解析结论与运营负责人；"
        "一个SKU可能对应多行Listing"
    ),
    ("ads_cn", "商品映射日报"): ("商品目录与Listing映射覆盖情况日报"),
    ("ads_cn", "未配对Listing异常"): ("Listing未配对SKU的异常清单"),
    ("ads_cn", "Listing缺SKU运营处理清单"): (
        "未配对SKU的Listing处理清单，P0在售/P1未删除/P2已删除，含店铺/MSKU/ASIN与运营负责人"
    ),
    ("ads_cn", "Listing运营负责人"): ("Listing当前运营负责人（店铺+MSKU粒度）"),
    ("ads_cn", "广告活动日报"): (
        "Amazon广告活动日报（SP/SB/SD，含1/7/14/30天归因口径，默认展示14天，金额原币种）"
    ),
    ("ads_cn", "广告商品日报"): (
        "Amazon广告商品日报（MSKU粒度，金额原币种）；SB无稳定MSKU归属不在此表"
    ),
    ("ads_cn", "FBA货件列表"): ("FBA货件列表（货件粒度：编号/店铺/状态/发货收货数量）"),
    ("ads_cn", "FBA货件MSKU明细"): (
        "FBA货件MSKU明细，粒度=店铺+货件编号+MSKU，可关联货代物流信息"
    ),
    ("ads_cn", "FBA货件商品明细"): ("FBA货件商品明细（最低粒度，同货件内多行不合并）"),
    ("ads_cn", "FBA系统TO映射"): ("领星发货单（系统TO/SP）与FBA货件的多对多映射"),
    ("ads_cn", "发货单列表"): (
        "领星发货单列表（系统TO/SP，状态：-1待配货/0待发货/1已发货/3已作废）"
    ),
    ("ads_cn", "全仓库存总览"): ("全仓库存总览（本地仓+FBA，SKU粒度当前快照）"),
    ("ads_cn", "本地仓库存明细"): ("本地仓库存明细（当前快照，佛山仓等）"),
    ("ads_cn", "FBA库存明细"): ("FBA库存明细（当前快照，可售/预留/在途）"),
    ("ads_cn", "库存变化"): ("库存余额变化历史（分析口径）"),
    ("ads_cn", "库存余额变化"): ("库存余额变化流水（哪天哪SKU哪个仓变了多少）"),
    ("ads_cn", "断货预警"): ("断货风险预警（按当前销量趋势与库存）"),
    ("ads_cn", "物流货件总览"): (
        "货代物流货件总览（轨迹/时效，按FBA货件编号关联，不混合来源事实）"
    ),
    ("ads_cn", "采购计划列表"): ("采购计划列表"),
    ("ads_cn", "采购单列表"): ("采购单列表（含含税单价）"),
    ("ads_cn", "采购全链路明细"): (
        "采购全链路明细（计划→采购单→送货→收货→质检→入库→退货七段，PO明细粒度）"
    ),
    ("ads_cn", "采购在途明细"): ("采购在途明细（已下单未入库部分）"),
    ("ads_cn", "收货单列表"): ("采购收货单列表"),
    ("ads_cn", "质检单列表"): ("采购质检单列表（状态：0待质检/1已质检/2已免检/10已质检撤销）"),
    ("ads_cn", "入库单列表"): ("仓储入库单列表（含入库成本与良次品数量）"),
    ("ads_cn", "供应商送货单列表"): ("机器人提交的供应商送货单（company_bots产生）"),
    ("ads_cn", "运营退货问题清单"): (
        "退货整改问题清单（按运营负责人归口，含退货原因与Listing评分辅助信号）"
    ),
    ("ads_cn", "商品评价明细"): ("Amazon商品Review明细（2016年至今，ASIN级评价）"),
    ("ads_cn", "商品评价分析"): ("商品评价分析（低星汇总/按SKU聚合）"),
    ("ads_cn", "买家之声风险清单"): (
        "买家之声/NCX风险清单（仅最新一天快照；目前领星接口仅返回 3 个店铺 Arolina-US/HOZIY-US/Mojituo-US，接口未返回不代表没风险）"
    ),
    ("ads_cn", "买家之声历史"): (
        "买家之声/NCX每日历史快照（全部快照日期，粒度=快照日期+店铺+MSKU；"
        "按日期范围回看用本视图，列与最新清单一致；不满意率/退货率为百分比；"
        "目前领星接口仅返回 3 个店铺 Arolina-US/HOZIY-US/Mojituo-US，接口未返回不代表没风险）"
    ),
    ("ads_cn", "类目市场月报"): ("卖家精灵类目市场月报（外部类目，每月一次）"),
    ("ads_cn", "类目需求趋势日表"): ("卖家精灵类目需求趋势日表（外部类目）"),
    ("ads_cn", "类目价格带月报"): ("卖家精灵类目价格带月报（外部类目价格分布）"),
    ("ads_cn", "外部竞品月报"): (
        "卖家精灵外部竞品月报（非自家ASIN的竞品榜，与自家销量无关）"
    ),
    # ---------------- ads（英文数据产品，可选展示） ----------------
    ("ads", "sales_daily"): (
        "sales daily facts: date+store+child ASIN+MSKU+currency; amounts in original currency, never sum across currencies"
    ),
    ("ads", "advertising_campaign_daily"): (
        "Amazon ad campaign daily (SP/SB/SD, 1/7/14/30-day attribution columns; default 14-day)"
    ),
    ("ads", "advertising_msku_daily"): (
        "Amazon ad daily at MSKU granularity; amounts in original currency"
    ),
    ("ads", "catalog_mapping_exception"): ("catalog/listing mapping exceptions"),
    ("ads", "fba_inventory_current"): ("current FBA inventory snapshot (per SKU, per warehouse)"),
    ("ads", "fba_shipment_inbound_number"): ("mapping of FBA shipments to inbound shipment numbers"),
    ("ads", "fba_shipment_item_detail"): ("FBA shipment item detail (lowest granularity)"),
    ("ads", "fba_shipment_msku_detail"): (
        "FBA shipment detail at store+shipment+MSKU granularity, carrier info joinable"
    ),
    ("ads", "fba_shipment_overview"): ("FBA shipment overview (one row per shipment)"),
    ("ads", "inbound_order_overview"): ("warehouse inbound order overview (with costs and QC counts)"),
    ("ads", "inbound_shipment_overview"): (
        "LingXing inbound shipments (system TO/SP; status -1/0/1/3)"
    ),
    ("ads", "inventory_change"): ("inventory balance change history"),
    ("ads", "inventory_overview"): ("all-warehouse inventory overview (local + FBA, per SKU)"),
    ("ads", "listing_owner_current"): ("current listing operator (store+MSKU)"),
    ("ads", "listing_sku_exception_worklist"): (
        "worklist of listings missing SKU pairing (P0 on-sale / P1 active / P2 deleted)"
    ),
    ("ads", "local_inventory_current"): ("current local-warehouse inventory snapshot"),
    ("ads", "logistics_shipment_overview"): (
        "freight-forwarder logistics shipment overview (tracking/lead time, joined by FBA number)"
    ),
    ("ads", "product_listing_overview"): (
        "product & listing overview (listing granularity, style/color/size resolution); one SKU may span multiple rows"
    ),
    ("ads", "product_review_detail"): ("Amazon product review detail (since 2016, ASIN-level)"),
    ("ads", "product_review_monitor"): ("product review monitoring summary"),
    ("ads", "purchase_chain_diagnostics"): ("purchase chain diagnostics (unlinked items etc.)"),
    ("ads", "purchase_chain_over_shipment_items"): (
        "purchase chain items overshipped vs ordered"
    ),
    ("ads", "purchase_chain_trace"): (
        "purchase full-chain trace: plan→PO→supplier shipment→receipt→QC→inbound→return"
    ),
    ("ads", "purchase_chain_with_shipments"): (
        "purchase chain with bot supplier shipments (kept for FDW compatibility)"
    ),
    ("ads", "purchase_inbound_pipeline"): ("purchase-to-inbound pipeline (pending inbound qty)"),
    ("ads", "purchase_order_overview"): ("purchase order overview (taxed unit price)"),
    ("ads", "purchase_plan_overview"): ("purchase plan overview"),
    ("ads", "purchase_qc_overview"): ("purchase QC order overview"),
    ("ads", "purchase_receipt_overview"): ("purchase receipt overview"),
    ("ads", "return_owner_worklist"): (
        "return remediation worklist by owner, with review-score signals"
    ),
    ("ads", "sellersprite_category_demand_daily"): (
        "Sellersprite external category demand daily (external market data)"
    ),
    ("ads", "sellersprite_category_monthly"): (
        "Sellersprite external category market monthly"
    ),
    ("ads", "sellersprite_category_price_distribution_monthly"): (
        "Sellersprite external category price-band monthly"
    ),
    ("ads", "sellersprite_category_summary_monthly"): (
        "Sellersprite external category summary monthly"
    ),
    ("ads", "sellersprite_competitor_monthly"): (
        "Sellersprite external competitor monthly (non-house ASINs)"
    ),
    ("ads_cn", "父ASIN近期评论"): (
        "卖家精灵补充的自有父ASIN近期评论（父ASIN粒度、默认近90天，含站点/当地日期/UTC日期/"
        "原始时间戳/日期精度/是否历史补录）；不能归因到子ASIN/MSKU/店铺，不可并入领星商品评价事实"
    ),
    ("ads_cn", "父ASIN评论每日状态"): (
        "卖家精灵自家父ASIN评论每日采集状态（完整/进行中/部分覆盖/失败/未知）；"
        "完整只证明翻页覆盖到该日且明细对账一致，不代表Amazon没有更多评论；"
        "非完整行计数为NULL，不可当0"
    ),
    ("ads", "sellersprite_own_parent_review_daily"): (
        "Sellersprite own parent-ASIN review daily collection status (complete/partial/failed/unknown)"
    ),
    ("ads", "stg_purge_storage_health"): ("STG storage purge health (ops)"),
    ("ads", "supplier_shipment_exceptions"): ("supplier shipment exceptions (bot submissions)"),
    ("ads", "supplier_shipment_overview"): ("supplier shipment overview (bot submissions)"),
    ("ads", "sync_pipeline_step_health"): ("pipeline step-level health audit (ops)"),
    ("ads", "sync_run_health"): ("sync run health (ops; last runs per task)"),
    ("ads", "voc_risk_monitor"): (
        "voice-of-buyer / NCX risk monitor (latest snapshot day only; API currently returns only 3 stores: Arolina-US, HOZIY-US, Mojituo-US; absent does not mean no risk)"
    ),
    ("ads", "voc_risk_history"): (
        "voice-of-buyer / NCX daily snapshot history (all snapshot_date days; "
        "grain=snapshot_date+store+MSKU(+ASIN/FNSKU); same columns as voc_risk_monitor; "
        "API currently returns only 3 stores: Arolina-US, HOZIY-US, Mojituo-US)"
    ),
}

_FALLBACK = "（暂无人工说明，可用 describe 看列与示例行）"


def describe_entry(schema: str, name: str, db_comment: str) -> str:
    """catalog 的说明优先级：人工表 > 数据库对象注释 > 兜底提示。"""
    manual = DESCRIPTIONS.get((schema, name))
    if manual:
        return manual
    comment = (db_comment or "").strip()
    if comment:
        return comment
    return _FALLBACK
