#!/usr/bin/env python3
"""批量回填字段注释（2026-11-19）。

背景：AI 直接读库时完全依赖 `col_description`。实测 3,772 个字段无注释，
如果只靠人工逐条写，既慢又容易漏。

做法：
  1. 用两张表决定注释 —— `COMMON_COLUMNS`（跨表通用字段）+ `TABLE_PREFIX_RULES`
     （按表名给前缀，如 `fact_purchase_*` 的 `quantity_*` 都是采购口径）；
  2. 表名/字段名里出现的中文（ads_cn 视图）直接沿用中文名做说明；
  3. 匹配不到的一律**不写**（宁可空着也不瞎编），列进报告人工处理。

默认 dry-run；`--execute` 才写库。写库方式是 `COMMENT ON COLUMN`，不改结构。

用法：
  python scripts/backfill_column_comments.py                 # 预演 + 覆盖率
  python scripts/backfill_column_comments.py --unmatched     # 只看匹配不到的
  python scripts/backfill_column_comments.py --execute
"""
from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict

from check_connection import database_connection

# 跨表通用的技术字段与业务字段
COMMON_COLUMNS: dict[str, str] = {
    # 平台/血缘
    "source_account_id": "来源账号 ID（领星账号），对应 meta.source_account",
    "source_record_id": "来源记录唯一键；与 source_account_id 组成幂等键",
    "source_item_id": "来源行项目的 ID（订单行/货件行等）",
    "source_item_key": "来源行项目的业务键（拼接后的稳定标识）",
    "raw_id": "指向 ods.source_api_raw 的审计指针；**已允许悬空**（迁移 099），连接必须用 LEFT JOIN",
    "sync_run_id": "同步运行 ID，对应 meta.sync_run",
    "state_hash": "来源 payload 全量哈希，用于幂等判重",
    "balance_hash": "余额字段哈希（排除 average_age 等分析字段），只有它变化才记库存变化行",
    "observed_at": "本次观察时间（同步写入本行的时间）",
    "data_updated_at": "来源数据的更新时间；重复同步同一份数据不会刷新",
    "synced_at": "本行同步写入时间",
    "first_seen_at": "本行首次被观察到的时间",
    "last_seen_at": "本行最近一次被观察到的时间",
    "created_at": "建档/入库时间",
    "updated_at": "最后更新时间",
    "is_current": "是否当前有效版本（SCD2 用）",
    "first_synced_at": "首次同步时间",
    "last_synced_at": "最近同步时间",
    "attributes": "来源/扩展属性 JSONB",
    # 店铺 / Listing / 商品
    "store_id": "店铺内部 ID，对应 mdm.store",
    "store_name": "店铺名称",
    "country_name": "站点/国家名称",
    "sellers": "卖家标识",
    "seller": "卖家标识",
    "sid": "领星店铺/广告账号 ID",
    "channel_listing_id": "Listing 内部 ID，对应 mdm.channel_listing",
    "msku": "Amazon MSKU（= Listing.seller_sku，店铺内唯一）",
    "asin": "子 ASIN",
    "parent_asin": "父 ASIN（= 花色层级）",
    "fnsku": "FBA 标签码 FNSKU",
    "sku": "公司 SKU",
    "business_sku": "公司 SKU",
    "sku_name": "商品名称",
    "product_name": "商品名称（来源原值）",
    "product_sku_id": "公司 SKU 内部 ID，对应 mdm.product_sku",
    "spu_name": "SPU/花色名称",
    "brand_id": "品牌内部 ID",
    "brand_name": "品牌",
    "category_id": "分类 ID（来源）",
    "category_name": "分类名称",
    "style_code": "款号（canonical_style_code，领星 model 优先）",
    "colorway_code": "花色编码（规范为 款号-两位色号）",
    "color_code": "色号：作用域是工厂码不是款号，判颜色请用 colorway_code",
    "size_code": "尺码码（已归一 8Y→08Y）",
    "size_name": "尺码名称",
    "operator_name": "运营负责人",
    "current_operator": "当前运营负责人（按 Listing 负责人 SCD2 取当前）",
    "operator_names": "运营负责人（多个，逗号分隔）",
    "operator_employee_ids": "运营负责人内部 ID 列表",
    "ai_reason_category": "AI 归类的退货原因大类",
    "ai_reason_subcategory": "AI 归类的退货原因细分",
    "ai_confidence": "AI 归类置信度 0~1",
    "ai_model_name": "AI 归类所用模型",
    "ai_model_version": "AI 模型版本",
    "ai_taxonomy_version": "AI 分类体系版本",
    # 金额/数量通用
    "currency_code": "币种；金额一律保留原币，**不可跨币种直接相加**",
    "currency": "币种；金额保留原币，不跨币种相加",
    "quantity": "数量",
    "item_count": "商品行数",
    "sku_count": "SKU 数",
    "units_sold": "销量（件）",
    "sales_amount": "销售额（原币种）",
    "order_item_count": "订单商品件数",
    "average_selling_price": "平均售价 = 销售额/销量",
    "calculated_at": "本行计算/汇总时间",
    # 广告
    "impressions": "展示量",
    "view_impressions": "可见展示量（SP 专用）",
    "clicks": "点击量",
    "cost": "广告花费（原币种）",
    "ad_type": "广告类型：sp / sb / sd",
    "campaign_id": "广告活动 ID",
    "campaign_name": "广告活动名称",
    "ad_group_id": "广告组 ID",
    "ad_id": "广告 ID",
    "ctr": "CTR = 点击/展示",
    "cpc": "CPC = 花费/点击",
    "acos": "ACOS = 花费/归因销售额",
    "roas": "ROAS = 归因销售额/花费",
    "report_date": "广告报表日期",
    "profile_id": "Amazon Advertising Profile ID",
    # 库存
    "warehouse_id": "仓库内部 ID",
    "warehouse_name": "仓库名称",
    "wid": "领星仓库 ID（佛山仓 = 7386）",
    "local_available_qty": "本地仓可用量",
    "fba_available_qty": "FBA 可售数量",
    "fba_reserved_qty": "FBA 预留数量",
    "fba_unsellable_qty": "FBA 不可售数量",
    "snapshot_date": "快照/业务日期",
    # 采购/物流
    "supplier_id": "供应商内部 ID，对应 mdm.supplier",
    "supplier_name": "供应商名称",
    "purchase_order_sn": "采购单号",
    "purchase_order_item_id": "采购单行内部 ID",
    "plan_sn": "采购计划单号",
    "receipt_order_sn": "收货单号",
    "delivery_order_sn": "收货单号（质检单用此列名）",
    "inbound_order_sn": "入库单号",
    "qc_sn": "质检单号",
    "shipment_sn": "发货单号（系统 TO / SP 单）",
    "shipment_number": "FBA 货件编号",
    "fba_no": "FBA 货件编号",
    "tracking_number": "追踪号",
    "tracking_source": "轨迹来源：provider（货代）/ ups_tail_windows（UPS 尾程）",
    "provider_name": "货代名称",
    "shipping_at": "发货时间（领星发货单 shipment_time）",
    "expected_arrival_at": "预计到仓时间（按渠道自然日推算）",
    "delivered_at": "签收/送达时间",
    "remark": "备注（来源原值）",
}


# 扩充：明细表高频字段（宁可留空，也不写"数量""编码"这类没信息量的注释）
COMMON_COLUMNS.update({
    # 时间
    "create_time": "来源创建时间",
    "update_time": "来源更新时间",
    "order_time": "单据创建时间",
    "inbound_time": "入库时间",
    "receive_time": "收货时间",
    "qc_time": "质检时间",
    "increment_time": "来源增量时间（增量拉取用这个字段过滤）",
    "gmt_create": "来源创建时间（领星原始字段）",
    "gmt_modified": "来源修改时间（领星原始字段）",
    "source_created_at": "来源创建时间",
    "source_updated_at": "来源最后修改时间",
    "purchase_at": "下单时间",
    "payment_at": "付款时间",
    "shipment_at": "发货时间",
    "reporting_at": "报表上报时间",
    "estimated_arrival_at": "预计到仓时间",
    "return_at": "退货时间（来源）",
    "return_local_date": "退货业务日期（按店铺当地时区）",
    "purchase_local_date": "下单业务日期（按店铺当地时区）",
    "latest_return_date": "最近一次退货日期",
    "shipment_date": "货件发货日期",
    "working_at": "货件进入 WORKING 状态时间",
    "shipped_at": "货件 SHIPPED 时间",
    "receiving_at": "货件 RECEIVING 时间",
    "closed_at": "货件 CLOSED 时间",
    "expect_arrive_time": "采购单预计到货时间",
    "earliest_pending_arrival": "未到货行中最早的预计到货时间",
    "latest_expect_arrival": "最晚的预计到货时间",
    "last_receive_time": "最近一次收货时间",
    "last_inbound_time": "最近一次入库时间",
    "last_qc_time": "最近一次质检时间",
    "last_ship_date": "最近一次发货日期",
    "first_seen_at": "首次观察到的时间",
    "last_seen_at": "最近观察到的时间",
    # 状态
    "status": "状态（来源原始值）",
    "status_text": "状态中文说明",
    "status_label": "状态中文说明",
    "listing_status": "Listing 状态：active / inactive / deleted / unknown",
    "shipment_status": "FBA 货件状态（WORKING/SHIPPED/RECEIVING/CLOSED 等）",
    "is_closed": "是否已完成/关闭",
    "risk_level": "风险等级",
    "vendor_code": "供应商编码",
    # 采购数量口径
    "quantity_plan": "计划采购数量",
    "quantity_real": "实际采购数量",
    "quantity_entry": "已录入数量",
    "quantity_receive": "已收货数量",
    "notice_qty": "收货单通知数量",
    "received_qty": "实际收货数量",
    "pending_inbound_qty": "待入库量 = 实采 - 已入库",
    "qc_num": "质检数量",
    "qc_bad_num": "质检次品数量",
    "product_good_num": "良品数量",
    "product_bad_num": "次品数量",
    "product_receive_num": "收货数量",
    "product_entry_total": "入库总量",
    "not_qc_num": "未质检数量",
    "qc_rate": "质检不良率",
    "qc_inspected_qty": "已质检数量",
    "qc_good_qty": "质检良品数量",
    "qc_bad_qty": "质检次品数量",
    "qc_bad_rate_percent": "质检次品率（百分比 0~100）",
    "received_item_count": "已收货商品行数",
    "qc_item_count": "已质检商品行数",
    "inbound_item_count": "已入库商品行数",
    "returned_item_count": "已退货商品行数",
    "planned_qty": "计划数量",
    "purchased_qty": "已采购数量",
    "inbound_qty": "入库数量",
    "good_qty": "良品数量",
    "bad_qty": "次品数量",
    "returned_qty": "退货数量",
    "returned_bad_qty": "退货中的次品数量",
    "replenishment_qty": "补货数量",
    "replenishment_order_count": "补货单数量",
    "return_order_count": "关联退货单数",
    "overage_qty": "超发数量",
    "unlinked_qty": "未关联行数量",
    "unlinked_line_count": "未关联的明细行数",
    # 货件
    "initial_quantity_shipped": "初始申报发货量",
    "quantity_shipped": "当前申报发货量",
    "quantity_shipped_local": "本地实际已发货量",
    "quantity_received": "亚马逊签收量",
    "quantity_outstanding": "未签收量",
    "quantity_in_case": "每箱数量",
    "receipt_rate_percent": "签收率（百分比 0~100）",
    "shipment_plan_numbers": "关联的发货计划单号",
    "tracking_numbers": "追踪号（多个，逗号分隔）",
    "destination_fulfillment_center_id": "目的亚马逊物流中心代码",
    "shipping_mode": "运输方式",
    "shipping_solution": "承运方案",
    "freight_provider_name": "货代名称",
    "freight_tracking_numbers": "货代跟踪单号",
    "freight_latest_tracking": "货代最新轨迹",
    "freight_latest_tracking_at": "货代轨迹时间",
    "freight_expected_arrival_at": "货代预计到达时间",
    "freight_delivered_at": "货代送达时间",
    # 库存
    "product_total": "库存总量",
    "product_valid_num": "可用量（业务口径的「可用库存」）",
    "expect_valid_num": "预计可用量",
    "product_lock_num": "锁定量",
    "good_lock_num": "良品锁定量",
    "bad_lock_num": "次品锁定量",
    "product_qc_num": "待质检量",
    "product_bad_num": "次品量",
    "product_onway": "在途量",
    "expect_pending_num": "待到货量",
    "quantity_receive": "已收货数量",
    "available_inventory_box_qty": "可用库存箱数",
    "stock_cost_total": "库存总成本",
    "stock_cost": "库存成本",
    "purchase_price": "采购价",
    "price": "单价",
    "average_age": "平均库龄（天）；**不参与余额哈希**，避免每日+1 产生伪版本",
    "stock_age_list": "库龄分布（原始 JSON）",
    "third_inventory": "第三方库存",
    "afn_fulfillable_quantity": "FBA 可售数量",
    "afn_reserved_quantity": "FBA 预留数量",
    "afn_unsellable_quantity": "FBA 不可售数量",
    "reserved_fc_transfers": "预留-调仓中",
    "reserved_fc_processing": "预留-处理中",
    "reserved_customerorders": "预留-客户订单",
    "total_fulfillable_quantity": "FBA 总可用量",
    "afn_inbound_working_quantity": "FBA 入库中（working）",
    "afn_inbound_shipped_quantity": "FBA 已发货在途",
    "afn_inbound_receiving_quantity": "FBA 接收中",
    "afn_erp_real_shipped_quantity": "FBA 实际在途",
    "afn_researching_quantity": "FBA 调查中",
    "estimated_excess_quantity": "预计冗余数量",
    "sell_through": "售出率",
    "recommended_action": "亚马逊建议动作",
    "inv_age_0_to_30_days": "FBA 库龄 0-30 天数量",
    "inv_age_31_to_60_days": "FBA 库龄 31-60 天数量",
    "inv_age_61_to_90_days": "FBA 库龄 61-90 天数量",
    "inv_age_91_to_180_days": "FBA 库龄 91-180 天数量",
    "inv_age_181_to_270_days": "FBA 库龄 181-270 天数量",
    "inv_age_271_to_330_days": "FBA 库龄 271-330 天数量",
    "inv_age_331_to_365_days": "FBA 库龄 331-365 天数量",
    "inv_age_365_plus_days": "FBA 库龄 365 天以上数量",
    # 退货 / VOC / 评价
    "return_reason": "退货原因（来源原值）",
    "detailed_disposition": "退货处理方式（Amazon 判定）",
    "return_status": "退货状态",
    "customer_comment": "客户退货原话（敏感：仅 serving.ai_* 与 ODS 可见）",
    "return_event_count_30d": "近 30 天退货事件数",
    "returned_units_30d": "近 30 天退货件数",
    "returned_orders_30d": "近 30 天退货订单数",
    "units_sold_30d": "近 30 天销量",
    "return_rate": "退货率 0~1（展示需乘 100）",
    "ncx_rate": "NCX 不满意率 0~1（展示需乘 100）",
    "ncx_count": "不满意订单数",
    "order_count": "订单总数",
    "star_rating": "星级评分 0~5",
    "review_id": "Amazon 评价 ID",
    "review_date": "评价日期",
    "review_title": "评价标题",
    "review_content": "评价正文（敏感：仅 serving.ai_* 可见）",
    "star": "星级 1~5",
    "review_likes": "评价点赞数",
    "review_count": "评价数量",
    "rating_score": "评分 0~5",
    "review_count_30d": "近 30 天评价数",
    "low_rating_review_count_30d": "近 30 天 1-3 星评价数",
    "average_star_30d": "近 30 天平均星级",
    "latest_review_date": "最近评价日期",
    # 采购/单据主体
    "order_sn": "单据号（来源）",
    "custom_order_sn": "自定义单号",
    "custom_purchase_order_sn": "自定义采购单号",
    "source_sn": "来源单号",
    "ppg_sn": "采购计划单号",
    "opt_realname": "跟单员/操作人姓名",
    "receive_realname": "收货人姓名",
    "cg_realname": "采购员姓名",
    "purchaser_name": "采购员姓名",
    "purchase_owner_name": "采购负责人",
    "opt_username": "操作人账号",
    "cg_opt_username": "采购操作人账号",
    "qc_realname": "质检人姓名",
    "create_user": "创建人",
    "created_by_username": "创建人账号",
    "principal_user": "负责人",
    "role_code": "负责人角色代码",
    "employee_id": "人员内部 ID，对应 mdm.employee",
    "lingxing_operator_uid": "领星运营负责人 UID",
})

# 后缀规则收紧：只有 base 能解释时才用，避免「数量」「编码」这种泛化注释
SUFFIX_RULES = (
    ("_qty", "数量"),
    ("_quantity", "数量"),
    ("_amount", "金额"),
    ("_rate", "比率（0~1）"),
    ("_count", "计数"),
    ("_sn", "单据号"),
)


# 第二批：明细/业务字段（2026-11-19 按剩余清单逐项补）
COMMON_COLUMNS.update({
    # ads_cn 大写列
    "MSKU": "Amazon MSKU", "SKU": "公司 SKU", "ASIN": "子 ASIN", "FNSKU": "FBA 标签码",
    "ACOS": "ACOS = 花费/销售额", "ROAS": "ROAS = 销售额/花费",
    # 采购链
    "shipped_qty": "已发货数量", "receipt_item_count": "收货明细行数",
    "receipt_order_sns": "关联收货单号", "qc_record_count": "质检记录数",
    "qc_order_sns": "关联质检单号", "inbound_order_sns": "关联入库单号",
    "shipment_count": "关联送货单数", "shipment_ids": "关联送货单 ID 列表",
    "supplier_inspected_qty": "供应商自检数量", "pending_shipment_qty": "待发货量",
    "pending_receipt_qty": "待收货量", "arrival_status": "到货状态",
    "inbound_count": "入库单数", "receipt_count": "收货单数",
    "plan_creator_name": "计划创建人", "status_shipped": "发货状态代码",
    "status_shipped_text": "发货状态说明", "pay_status_text": "付款状态",
    "purchase_currency": "采购币种", "purchase_type_text": "采购类型",
    "amount_total": "采购金额合计", "total_price": "总价",
    "quantity_total": "采购数量合计", "source_warehouse_name": "来源仓库名",
    "order_type": "单据类型代码", "order_type_label": "单据类型说明",
    "qc_type": "质检类型代码", "qc_type_label": "质检类型说明",
    "qc_method": "质检方式代码", "qc_method_label": "质检方式说明",
    "qc_rate_pass": "质检通过率", "qc_remark": "质检备注",
    "whb_code_good": "良品仓位编码", "whb_code_bad": "次品仓位编码",
    "business_order_sn": "业务单号（收货单）", "purchase_order_order_sn": "采购单号",
    "expect_arrival_time": "预计到货时间", "logistics_company": "物流公司",
    "logistics_order_no": "物流单号", "shipping_currency": "运费币种",
    "shipping_cost": "运费", "other_currency": "其他费用币种", "other_fee": "其他费用",
    "qc_done_qty": "已质检数量", "qc_pending_qty": "待质检数量",
    "freight_fee": "运费", "goods_value": "货值", "inbound_cost": "入库成本",
    "order_amount": "单据金额", "custom_type_name": "自定义类型名",
    "fee_part_type_text": "费用分摊方式", "inbound_idempotent_code": "入库单幂等码",
    "opt_time": "操作时间", "type": "类型代码", "type_text": "类型说明",
    # 货件
    "shipment_name": "货件名称", "ship_from_address": "发货地址", "ship_to_address": "收货地址",
    "bill_of_lading_number": "提货单号 BOL", "freight_bill_number": "运费单号",
    "reference_id": "参考 ID", "delivery_window_start": "送达窗口开始",
    "delivery_window_end": "送达窗口结束", "alpha_code": "Alpha 代码（货件标识）",
    "alpha_name": "Alpha 名称", "is_sta": "是否 STA 货件", "is_synchronous": "是否同步货件",
    "is_uploaded_box": "是否已上传箱信息", "sta_shipment_id": "STA 货件 ID",
    "sta_inbound_plan_id": "STA 入库计划 ID", "sta_plan_name": "STA 计划名称",
    "lingxing_shipment_id": "领星货件 ID", "created_by_user_id": "创建人用户 ID",
    "expiration_date": "有效期", "release_date": "上市日期",
    "prep_instruction": "预处理操作", "prep_owner": "预处理方", "prep_label_owner": "标签方",
    "warehouse_storage_id": "仓储 ID", "shipment_created_at": "货件创建时间",
    "shipment_updated_at": "货件更新时间", "fnsku_list": "FNSKU 列表",
    "product_name_list": "商品名称列表", "sku_list": "SKU 列表",
    "source_item_count": "来源商品行数", "inbound_shipment_count": "关联发货单数",
    "latest_update_time": "最近更新时间", "fba_count": "关联 FBA 货件数",
    "fba_numbers": "关联 FBA 货件号", "logistics_channel_name": "物流渠道",
    "logistics_provider_id": "物流商 ID", "logistics_provider_name": "物流商名称",
    "shipment_time": "发货时间", "tracking_no": "物流单号", "ship_date": "送货日期",
    "inspected_qty": "已质检数量",
    # 库存
    "local_bad_qty": "本地仓次品量", "local_qc_qty": "本地仓待质检量",
    "local_locked_qty": "本地仓锁定量", "local_pending_qty": "本地仓待到货量",
    "local_onway_qty": "本地仓在途量", "local_stock_cost": "本地仓库存成本",
    "fba_stock_cost": "FBA 库存成本", "fba_actual_onway_qty": "FBA 实际在途",
    "fba_inbound_working_qty": "FBA 入库中", "fba_inbound_shipped_qty": "FBA 已发货在途",
    "fba_inbound_receiving_qty": "FBA 接收中", "fba_researching_qty": "FBA 调查中",
    "immediately_sellable_qty": "立即可售总量", "future_supply_qty": "未来供给量",
    "risk_qty": "风险库存", "head_stock_price": "头程成本单价",
    "stock_price": "库存成本单价", "transit_head_cost": "在途头程成本",
    "warehouse_code": "仓库编码", "source_product_id": "来源商品 ID",
    "inventory_domain": "库存域：local / fba", "change_type": "变化类型",
    "changed_at": "变化观察时间", "previous_raw_id": "变化前的 ODS 原始行",
    "current_raw_id": "变化后的 ODS 原始行", "previous_values": "变化前余额字段 JSON",
    "current_values": "变化后余额字段 JSON",
    "estimated_storage_cost_next_month": "预计下月仓储费",
    "fba_minimum_inventory_level": "FBA 最低库存水平",
    "fba_inventory_level_health_status": "FBA 库存健康度",
    "historical_days_of_supply": "库存可售天数",
    "short_term_historical_days_of_supply": "短期可售天数",
    "long_term_historical_days_of_supply": "长期可售天数",
    "inv_age_0_to_90_days": "FBA 库龄 0-90 天数量",
    "inv_age_271_to_365_days": "FBA 库龄 271-365 天数量",
    "low_inventory_level_fee_applied": "是否触发低库存费",
    "fulfillment_channel_name": "配送渠道（FBA/FBM）", "share_type": "库存共享类型",
    "shared_inventory": "共享库存", "wname": "仓库名称（来源字段）",
    "name": "名称（来源字段）", "product_image": "商品图片 URL",
    # VOC / 评价
    "voc_health": "买家之声健康度", "voc_ncx_rate": "NCX 不满意率 0~1",
    "voc_ncx_count": "不满意订单数", "voc_order_count": "订单总数",
    "voc_primary_return_reason": "主要退货原因", "voc_return_badge": "退货标记",
    "voc_return_rate": "退货率 0~1", "voc_risk_level": "VOC 风险等级",
    "voc_event_date": "VOC 事件日期", "review_count_90d": "近 90 天评价数",
    "low_rating_review_count_90d": "近 90 天 1-3 星评价数",
    "average_star_90d": "近 90 天平均星级", "review_count_loaded": "已加载评价总数",
    "low_rating_review_count_loaded": "已加载 1-3 星评价数",
    "average_star_loaded": "已加载平均星级",
    "product_review_count_90d": "商品评价数（近 90 天）",
    "product_review_average_star_90d": "商品平均星级（近 90 天）",
    "latest_product_review_date": "最近商品评价日期", "review_url": "评价链接",
    "image_urls": "评价图片 URL 列表", "video_urls": "评价视频 URL 列表",
    "is_verified_purchase": "是否 VP 评价", "is_vine": "是否 Vine 评价",
    "is_active": "评价是否仍有效", "review_modified_status": "评价修改状态",
    "marketplace": "站点", "parent_asins": "关联父 ASIN 列表",
    "seller_skus": "关联 MSKU 列表", "local_skus": "关联公司 SKU 列表",
    "skus": "关联公司 SKU 列表", "mskus": "关联 MSKU 列表",
    "store_names": "关联店铺列表", "channel_listing_ids": "关联 Listing ID 列表",
    "product_sku_ids": "关联 SKU ID 列表", "current_operators": "关联运营负责人",
    "amazon_order_id": "Amazon 订单号", "local_sku": "Listing 上的公司 SKU（local_sku）",
    "operator_at_return": "退货当时的运营负责人（按 SCD2 回溯）", "tags": "标签",
    "analysis_reason": "分析用的退货原因", "comment_count_30d": "近 30 天客户留言数",
    "ai_size_issue": "AI 判定是否尺码问题", "ai_quality_issue": "AI 判定是否质量问题",
    "ai_color_issue": "AI 判定是否颜色问题", "ai_material_issue": "AI 判定是否面料问题",
    "most_common_return_reason_bucket": "最常见的退货原因归类",
    "pcx_health_text": "商品体验健康度", "return_badge": "退货标记",
    "listing_exists": "Listing 是否仍存在", "listing_mapped": "Listing 是否已关联",
    "sku_mapped": "SKU 是否已关联", "store_mapped": "店铺是否已关联",
    "last_action_date": "最近动作日期", "event_date": "事件日期",
    "fulfillment_channel": "配送渠道",
    # 异常 / 运维
    "exception_code": "异常类型代码", "severity": "严重级别", "message": "异常说明",
    "details": "异常详情 JSONB", "resource_code": "来源资源代码",
    "data_exception_id": "异常记录 ID", "exception_status": "异常处理状态",
    "priority_code": "优先级：P0 在售 / P1 未删除 / P2 已删除",
    "is_deleted": "Listing 是否已删除", "item_title": "Listing 标题",
    "lingxing_store_id": "领星店铺 ID", "open_days": "待处理天数",
    "operator_employee_id": "运营负责人 ID", "step_name": "流水线步骤名",
    "runs": "运行次数", "success_runs": "成功次数", "failed_runs": "失败次数",
    "skipped_runs": "跳过次数", "aborted_runs": "断路器中止次数",
    "avg_minutes": "平均耗时（分钟）", "max_minutes": "最长耗时（分钟）",
    "last_started_at": "最近开始时间", "last_success_at": "最近成功时间",
    "last_status": "最近状态", "last_rows_deleted": "最近删除行数",
    "last_batches": "最近批次数", "last_finished_at": "最近结束时间",
    "last_minutes": "最近耗时（分钟）", "detail": "详情",
    "retention_days": "保留天数", "date_column": "用于判定的日期列",
    "active": "是否启用", "health": "健康状态", "stg_table": "STG 表名",
    "channel_listing_owner_assignment_id": "负责人关系记录 ID",
    "valid_from": "负责人关系生效时间",
    "source_submission_id": "机器人提交记录 ID（幂等键）",
    "supplier_shipment_item_id": "送货单明细 ID",
    "purchase_order_sn_raw": "采购单号原文", "link_status": "关联状态",
    "link_reason": "关联原因", "match_method": "匹配方式",
    "po_supplier_code": "采购单供应商编码", "supplier_match_status": "供应商匹配状态",
    "line_overage_qty": "行超发数量", "possible_over_shipment": "是否可能超发",
    "alternate_po_match_status": "备选采购单匹配状态", "alternate_po_sns": "备选采购单号",
    "alternate_match_method": "备选匹配方式", "business_label_codes": "业务标签编码",
    "evidence_checked_at": "证据核对时间", "source_chat_id": "来源群 ID",
    "source_message_id": "来源消息 ID", "style_name": "款号名称",
    "purchase_order_supplier_name": "采购单上的供应商名",
    "purchase_order_id": "采购单内部 ID", "fba_shipment_id": "FBA 货件内部 ID",
    "fba_shipment_item_id": "FBA 货件商品行 ID", "inbound_order_id": "入库单内部 ID",
    "inbound_shipment_id": "发货单内部 ID", "purchase_plan_id": "采购计划内部 ID",
    "purchase_qc_id": "质检单内部 ID", "purchase_receipt_id": "收货单内部 ID",
    "local_inventory_id": "本地库存行 ID", "fba_inventory_id": "FBA 库存行 ID",
    "inventory_change_id": "库存变化行 ID", "product_review_id": "评价内部 ID",
    "return_event_id": "退货事件 ID", "supplier_shipment_id": "送货单 ID",
    "diagnostic_status": "诊断结论", "purchase_order_status": "采购单状态",
    "accepted_shipment_count": "已接受的送货单数",
    "needs_input_shipment_count": "待补录的送货单数",
    "rejected_shipment_count": "被拒绝的送货单数",
    "missing_po_count": "找不到采购单的行数", "missing_sku_count": "找不到 SKU 的行数",
    "ambiguous_count": "多义匹配行数", "style_conflict_count": "款号冲突行数",
    "sku_not_in_po_count": "SKU 不在采购单内的行数",
    "missing_ship_date_count": "缺发货日期的行数",
    "possible_over_shipment_line_count": "疑似超发的行数",
    "po_overage_item_count": "采购单超量行数", "po_overage_qty": "采购单超量数量",
    "possible_other_po_line_count": "疑似属于其他采购单的行数",
    "possible_other_po_qty": "疑似其他采购单的数量",
    "other_po_unique_item_count": "唯一其他采购单明细数",
    "other_po_unique_po_count": "唯一其他采购单数",
    "other_po_ambiguous_count": "其他采购单多义数",
    "supplier_mismatch_line_count": "供应商不一致的行数",
    "supplier_mismatch_qty": "供应商不一致的数量",
    "shipment_supplier_codes": "送货单供应商编码",
    "shipment_last_synced_at": "送货单最近同步时间",
    "shipped_item_count": "已发货商品行数", "checked_at": "核对时间",
})


# 第三批：广告归因 / 供应商 / 物流 / 主键
COMMON_COLUMNS.update({
    "supplier_code": "供应商编码（领星）", "link_man": "联系人", "tel_phone": "联系电话",
    "email": "邮箱", "is_delete": "来源是否已删除", "level_text": "供应商等级",
    "settlement_type_text": "结算方式（领星字段 settlement_method_text 的中文值）",
    "period_config_key": "账期配置键", "period_config_text": "账期说明",
    "w_name": "关联仓库名", "receipt_wid": "收货仓库 ID", "receipt_wid_text": "收货仓库名",
    "credit_code": "统一社会信用代码", "address_all": "完整地址",
    "settlement_description": "结算说明", "prepay_percent": "预付比例（0~1）",
    "payment_method_text": "支付方式", "purchaser_id": "采购员 ID",
    "purchaser_id_text": "采购员姓名", "employees": "关联员工 ID 列表",
    "employees_text": "关联员工姓名", "pc_name": "采购方名称",
    "contract_template_id": "合同模板 ID", "contract_template_name": "合同模板名称",
    "qq": "QQ", "url": "网址", "fax": "传真",
    "customer_supplier_id": "客户侧供应商 ID",
    "source_system_id": "来源系统 ID，对应 meta.source_system",
    "provider_code": "货代编码（对应 meta.source_account.account_code）",
    "shipment_no": "货代运单号", "customer_no": "客户单号", "reference_no": "参考号",
    "service_channel": "物流渠道", "is_cancelled": "是否取消",
    "latest_tracking": "最新轨迹文本", "depot": "仓库/场站",
    "country_code": "目的国家代码", "postal_code": "邮编",
    "pieces": "件数", "actual_weight": "实重", "chargeable_weight": "计费重",
    "volume_cbm": "体积（CBM）", "amount": "金额",
    "received_at": "收货时间", "picked_at": "提货时间",
    "event_description": "轨迹事件描述", "tracking_text": "轨迹原文",
    "tracking_hash": "轨迹文本哈希（事件唯一键组成部分）",
    "first_observed_at": "首次观察到该事件的时间",
    "country": "国家", "title": "标题", "image_url": "图片 URL", "asin_url": "ASIN 链接",
    "prep_details": "预处理详情 JSON", "box_id": "箱号",
    "custom_type_id": "自定义类型 ID", "ware_house_name": "仓库名称",
    "opt_uid": "操作人 UID", "commit_time": "提交时间", "revoke_time": "撤销时间",
    "cg_uid": "采购员 UID", "fee_part_type": "费用分摊方式代码",
    "origin_purchase_rate": "原始采购汇率", "origin_shipping_currency": "原始运费币种",
    "origin_shipping_fee": "原始运费", "custom_fields": "自定义字段 JSON",
    "purchase_item_id": "采购单明细 ID", "fee_cost": "费用成本",
    "product_amounts": "商品金额", "product_onshelf_num": "上架数量",
    "product_shelf_num": "已上架数量", "single_fee": "单件费用",
    "single_stock_cost": "单件入库成本", "unit_head_fee": "单件头程费",
    "head_way_fee": "头程费用", "product_remark": "商品备注",
    "primary_product_sku_id": "主关联 SKU（多 ASIN 时取主）",
    "small_image_url": "小图 URL", "crawled_at": "抓取时间",
    "processing_status": "处理状态", "is_early_reviewer": "是否早期评论人",
    "is_top_contributor": "是否 Top Contributor", "is_top_reviewer": "是否 Top Reviewer",
    "pay_status": "付款状态代码", "purchase_rate": "采购汇率",
    "purchase_type": "采购类型代码", "principal_uids": "负责人 UID 列表",
    "fba_number": "FBA 货件编号", "inbound_shipment_fba_id": "桥接行 ID",
    "business_labels_checked_at": "业务标签核对时间",
})

# 广告归因字段：orders_7d / sales_14d / units_30d 等批量生成
ATTRIBUTION_PATTERNS = (
    (re.compile(r"^orders(?:_(\d+)d)?$"),
     lambda m: f"{m.group(1)} 天归因订单数" if m.group(1) else "归因订单数（默认口径）"),
    (re.compile(r"^sales(?:_(\d+)d)?$"),
     lambda m: f"{m.group(1)} 天归因销售额（原币种）" if m.group(1) else "归因销售额（默认口径）"),
    (re.compile(r"^units(?:_(\d+)d)?$"),
     lambda m: f"{m.group(1)} 天归因销量" if m.group(1) else "归因销量（默认口径）"),
    (re.compile(r"^same_orders(?:_(\d+)d)?$"),
     lambda m: f"{m.group(1)} 天同 ASIN 归因订单数" if m.group(1) else "同 ASIN 归因订单数"),
    (re.compile(r"^same_sales(?:_(\d+)d)?$"),
     lambda m: f"{m.group(1)} 天同 ASIN 归因销售额" if m.group(1) else "同 ASIN 归因销售额"),
    (re.compile(r"^same_units(?:_(\d+)d)?$"),
     lambda m: f"{m.group(1)} 天同 ASIN 归因销量" if m.group(1) else "同 ASIN 归因销量"),
    (re.compile(r"^new_to_brand_orders$"), lambda m: "品牌新客归因订单数"),
    (re.compile(r"^new_to_brand_sales$"), lambda m: "品牌新客归因销售额"),
    (re.compile(r"^new_to_brand_units$"), lambda m: "品牌新客归因销量"),
)


# 第四批：主键与零散业务字段
COMMON_COLUMNS.update({
    "qc_qty": "质检数量",
    "relation_purchase_plan": "关联的采购计划单号",
    "product_id": "来源（领星）商品 ID，对应 mdm.entity_xref 的 source_record_id",
    "spu": "领星 SPU 编码（花色的来源编码）",
    "quantity_qc": "质检数量",
    "quantity_per_case": "每箱数量",
    "cases_num": "箱数",
    "cg_box_pcs": "每箱件数",
    "is_combo": "是否组合装",
    "is_aux": "是否辅料",
    "plan_remark": "计划备注",
    "creator_real_name": "创建人姓名",
    "order_item_id": "来源订单行 ID",
    "delivery_item_id": "收货单行 ID",
    "receive_uid": "收货人 UID",
    "qc_uid": "质检人 UID",
    "create_uid": "创建人 UID",
    "buyer_uid": "采购员 UID",
    "create_realname": "创建人姓名",
    "buyer_realname": "采购员姓名",
    "product_box_good_num": "整箱良品数",
    "item_id": "来源行项目 ID",
    "notice_num_total": "通知收货总量",
    "quantity_qc_prepare": "待质检数量",
    "quantity_qc_already": "已质检数量",
    "quality_examine_status": "质检状态",
    "return_amount_total": "退货金额合计",
    "shipping_price": "运费",
    "last_time": "最后操作时间",
    "receipt_funds_order_sn": "收款单号",
    "sales_order_item_id": "订单明细内部 ID（退货关联用）",
    "amazon_order_item_id": "Amazon 订单行 ID",
    "shipment_id": "Amazon 货件 ID",
    "shipment_item_id": "Amazon 货件行 ID",
    "item_price": "商品金额",
    "item_tax": "商品税费",
    "shipping_tax": "运费税费",
    "gift_wrap_price": "礼品包装费",
    "gift_wrap_tax": "礼品包装税费",
    "item_promotion_discount": "商品促销折扣",
    "shipping_promotion_discount": "运费促销折扣",
    "ship_service_level": "配送服务等级",
    "carrier": "承运商",
    "source_document_id": "来源单据 ID",
    "org_id": "组织 ID",
    "service_id": "服务 ID",
    "submitted_by": "提交人",
    "warnings": "校验警告信息",
    "source_payload_hash": "来源 payload 哈希（幂等键）",
    "fulfillment_center_id": "配送中心 ID",
    "license_plate_number": "Amazon 退货授权码（License Plate Number）",
})

# 自增主键统一说明
PRIMARY_KEY_RE = re.compile(r"^(.*)_id$")
TABLE_LABELS = {
    "fact_ad_campaign_daily": "广告活动日报", "fact_ad_product_daily": "广告商品日报",
    "fact_customer_experience_snapshot": "买家之声快照", "fact_fba_shipment_tracking_number": "FBA 追踪号",
    "fact_inbound_order_item": "入库单明细", "fact_logistics_shipment": "物流货件",
    "fact_logistics_tracking_event": "物流轨迹事件", "fact_logistics_tracking_number": "物流追踪号",
    "fact_purchase_receipt_item": "收货单明细", "fact_purchase_return_order": "采购退货单",
    "fact_purchase_return_order_item": "采购退货明细", "fact_sales_order_item": "订单明细",
}


# 第五批：收尾（DWS 汇总 / serving / 分类表）
COMMON_COLUMNS.update({
    "logistics_fact_id": "物流货件行 ID（对应 dwd.fact_logistics_shipment）",
    "source_row_index": "来源提交里的行序号",
    "quantity_ordered": "下单数量", "quantity_inspected": "已检数量",
    "box_no": "箱号", "source_payload": "机器人提交的原始 payload JSON",
    "link_checked_at": "关联核对时间",
    "alias_id": "别名记录 ID", "raw_value": "别名原始值",
    "canonical_sku": "映射到的规范公司 SKU", "note": "备注",
    "enabled": "是否启用", "created_by": "创建人",
    "current_json_size": "当前存储 JSON 字节数", "slim_json_size": "窄化后 JSON 字节数",
    "metric_date": "统计日期",
    "store_count": "店铺数", "style_count": "款号数", "listing_count": "Listing 数",
    "mapped_listing_count": "已映射 Listing 数",
    "unmapped_listing_count": "未映射 Listing 数",
    "missing_style_sku_count": "缺 SPU 关系的 SKU 数",
    "sales_7d_qty": "近 7 天销量", "sales_7d_amount": "近 7 天销售额",
    "sales_14d_qty": "近 14 天销量", "sales_14d_amount": "近 14 天销售额",
    "sales_30d_amount": "近 30 天销售额",
    "fba_inbound_qty": "FBA 在途量",
    "current_price": "当前售价", "listing_price": "Listing 标价",
    "landed_price": "到手价", "best_seller_rank": "Best Sellers 排名",
    "fulfillment_type": "配送方式（FBA/FBM）",
    "attributed_orders_14d": "14 天归因订单数",
    "attributed_sales_14d": "14 天归因销售额（原币种）",
    "attributed_units_14d": "14 天归因销量",
    "sales_date": "业务日期",
    "source_store_name": "来源店铺名（领星原值）",
    "source_country": "来源国家/站点（领星原值）",
    "low_rating_review_count": "1-3 星评价数",
    "average_star": "平均星级",
    "one_star_count": "1 星评价数", "two_star_count": "2 星评价数",
    "three_star_count": "3 星评价数", "four_star_count": "4 星评价数",
    "five_star_count": "5 星评价数",
    "return_ai_classification_id": "分类记录 ID",
    "model_provider": "AI 模型提供方", "model_name": "AI 模型名称",
    "model_version": "AI 模型版本", "taxonomy_version": "分类体系版本",
    "reason_category": "退货原因大类", "reason_subcategory": "退货原因细分",
    "size_issue": "是否尺码问题", "quality_issue": "是否质量问题",
    "color_issue": "是否颜色问题", "material_issue": "是否面料问题",
    "sentiment": "情感倾向", "confidence": "置信度 0~1",
    "explanation": "AI 判定说明", "input_hash": "输入哈希（去重用）",
    "prompt_hash": "提示词哈希", "classified_at": "分类时间",
    "source_name": "数据来源名称", "latest_data_date": "数据最新业务日期",
    "latest_sync_at": "最近同步时间", "row_count": "行数",
    "product_title": "商品标题", "product_url": "商品链接",
    "listing_count": "关联 Listing 数", "mapping_conflict": "映射是否存在冲突",
    "size_chart_version": "尺码表版本", "size_chart_effective_date": "尺码表生效日期",
    "return_date": "退货日期", "purchase_date": "下单日期",
    "size_direction": "尺码偏大/偏小方向", "body_part": "涉及身体部位",
    "primary_reason": "主要退货原因", "health_text": "健康度文本",
    "source_return_rate": "来源退货率 0~1",
})


# 第六批：mdm / meta 平台内核字段
COMMON_COLUMNS.update({
    "channel_id": "渠道内部 ID（Amazon 等）",
    "channel_code": "渠道代码（如 amazon）",
    "channel_name": "渠道名称",
    "listing_id": "来源 Listing ID（领星）",
    "listing_name": "Listing 名称",
    "global_tags": "全局标签 JSON",
    "first_order_at": "首次出单时间",
    "sales_30d_qty": "近 30 天销量（来源快照值）",
    "source_user_id": "来源用户 ID（领星运营 UID）",
    "valid_to": "失效时间（NULL 表示当前有效）",
    "source_colorway_code": "来源花色编码（将被规范化）",
    "reason_code": "覆盖原因代码",
    "evidence": "判定依据说明",
    "applied_at": "最近一次被应用的时间",
    "employee_code": "员工工号/编码",
    "full_name": "姓名",
    "username": "登录名",
    "mobile": "手机号",
    "department_name": "部门名称",
    "job_title": "职位",
    "role_name": "角色名称",
    "employment_status": "在职状态：active / inactive / unknown",
    "feishu_open_id": "飞书 open_id（用于通知）",
    "feishu_user_id": "飞书 user_id",
    "entity_xref_id": "映射记录 ID",
    "source_entity_type": "来源实体类型（product/spu/listing/supplier 等）",
    "source_business_code": "来源业务编码",
    "external_marketplace_id": "Amazon marketplace ID（美国站 ATVPDKIKX0DER）",
    "product_category_id": "分类内部 ID",
    "description": "说明",
    "age_range": "适龄范围",
    "height_cm": "身高区间（cm）",
    "sort_order": "排序序号（尺码从大到小/从小到大）",
    "dup_kind": "重复类型：identifier / colorway_size",
    "dup_key": "重复键值",
    "keep_sku": "建议保留的 SKU",
    "drop_sku": "建议废弃的（已标记 duplicate_of）",
    "keep_evidence": "保留方证据",
    "drop_evidence": "废弃方证据",
    "drop_listings": "废弃方关联 Listing 数（应为 0）",
    "drop_stock": "废弃方库存（应为 0）",
    "planned_at": "方案生成时间",
    "executed_at": "执行时间（空表示仅评估）",
    "store_code": "店铺编码",
    "external_seller_id": "Amazon seller ID",
    "region_code": "区域代码",
    "source_supplier_id": "领星供应商 ID",
    "account_name": "开户名（**敏感：仅 rw_sync 可读**）",
    "open_bank": "开户行（**敏感**）",
    "bank_card_number": "银行卡号（**敏感**）",
    "payment_account_group": "收款账户组（**敏感**）",
    "source_warehouse_id": "来源仓库 ID（领星 wid）",
    "warehouse_type": "仓库类型：local / overseas / fba / awd / unknown",
    "entity_type": "实体类型",
    "entity_id": "实体内部 ID",
    "fingerprint": "异常指纹（幂等去重用）",
    "resolved_at": "异常关闭时间",
    "quality_result_id": "质量结果行 ID",
    "check_code": "检查项代码",
    "checked_table": "被检查的表",
    "affected_rows": "受影响行数/指标值",
    "data_quality_rule_id": "规则 ID",
    "job_code": "任务代码",
    "metric_value": "指标实际值",
    "threshold_value": "阈值",
    "rule_code": "规则代码",
    "rule_name": "规则名称",
    "scope_job_code": "适用任务代码",
    "query_key": "白名单查询键（规则只引用预置查询，不执行任意 SQL）",
    "comparison_operator": "比较运算符：gte/lte/eq",
    "failure_severity": "失败时的严重级别",
    "owner_role": "责任人角色",
    "write_log_id": "回写日志行 ID",
    "source_system": "来源系统",
    "api_path": "接口路径",
    "request_body": "请求体",
    "response_body": "响应体",
    "success": "是否成功",
    "error_message": "错误信息",
    "run_id": "对应的 sync_run / pipeline_run ID",
    "operator": "操作人",
    "log_id": "清理日志行 ID",
    "cutoff": "清理截止时间",
    "rows_deleted": "删除行数",
    "batches": "批次数",
    "started_at": "开始时间",
    "finished_at": "结束时间",
    "pipeline_run_id": "流水线运行 ID",
    "total_steps": "步骤总数",
    "success_steps": "成功步骤数",
    "failed_steps": "失败步骤数",
    "hostname": "执行主机名",
    "pipeline_step_run_id": "步级运行 ID",
    "command": "执行的命令",
    "exit_code": "退出码",
    "elapsed_seconds": "耗时（秒）",
    "timeout_seconds": "超时上限（秒）",
    "filename": "迁移文件名",
    "applied_by": "执行人",
    "account_code": "账号代码（物流侧按它解析 source_account_id，**缺行会导致记录被静默丢弃**）",
    "settings": "账号配置 JSON",
    "source_resource_id": "资源 ID",
    "resource_name": "资源名称",
    "endpoint": "接口地址",
    "source_key_fields": "来源主键字段（幂等键组成）",
})


# 第七批：stg 领星原始字段 + meta 断点
COMMON_COLUMNS.update({
    "source_code": "来源系统代码（lingxing / amazon 等）",
    "cursor_value": "断点水位值（增量拉取从这里继续）",
    "last_success_run_id": "最近一次成功推进水位的运行 ID",
    "sync_job_id": "同步任务 ID",
    "job_name": "任务名称",
    "target_table": "落库目标表",
    "schedule_expression": "调度表达式（systemd OnCalendar）",
    "sync_job_partition_id": "分区水位记录 ID",
    "partition_key": "分区键（如 sid:<店铺ID>；default 表示全局）",
    "window_start": "本次拉取时间窗口开始",
    "window_end": "本次拉取时间窗口结束",
    "source_record_version": "来源记录版本号（同 record_id 的多次快照）",
    "operation_type": "来源操作类型（INSERT/UPDATE/DELETE 等）",
    "payload": "来源响应原文 JSON（**可重放的数据基础**）",
    "payload_hash": "payload 哈希（与幂等键组成去重条件，实测拦掉 98.7% 重复写入）",
    "ingested_at": "入库时间",
    "uid": "领星用户 UID",
    "zid": "领星租户 ID",
    "real_name": "真实姓名",
    "seller_permissions": "店铺权限 JSON",
    "is_master": "是否主账号",
    "login_count": "登录次数",
    "last_login_at": "最近登录时间",
    "account_type": "广告账号类型",
    "state": "状态（enabled/paused/archived）",
    "targeting_type": "定向类型",
    "tactic": "SB 投放战术（如 T00020）",
    "budget": "预算",
    "portfolio_id": "广告组合 ID",
    "start_date": "活动开始日期",
    "end_date": "活动结束日期",
    "ad_group_name": "广告组名称",
    "default_bid": "默认竞价",
    "optimization": "优化目标",
    "commit_uid": "提交人 UID",
    "commit_realname": "提交人姓名",
    "revoke_uid": "撤销人 UID",
    "revoke_realname": "撤销人姓名",
    "return_price": "运费（领星字段名为 return_price，实为运费）",
    "relate_list": "已关联的发货单列表 JSON",
    "not_relate_list": "未关联的发货单列表 JSON",
    "seller_sku": "Amazon MSKU（= Listing.seller_sku）",
    "local_name": "本地商品名",
    "fulfillment_channel_type": "配送渠道类型（FBA/FBM）",
    "source_opened_at": "Listing 上线时间",
    "pair_updated_at": "配对关系最后更新时间",
    "shipping_fee": "运费",
    "ps_id": "领星 SPU 主键（ps_id）",
    "purchase_lead_time_days": "采购交期（天）",
    "supplier_quotes": "供应商报价 JSON",
})


# 第八批：收尾
COMMON_COLUMNS.update({
    "rows_read": "从来源读取行数（跑成功但读到 0 行要靠它发现）",
    "rows_inserted": "新增行数",
    "rows_updated": "更新行数",
    "rows_skipped": "跳过行数（幂等判重等）",
    "rows_failed": "失败行数",
    "request_count": "接口请求次数",
    "serving_status": "投放状态",
    "budget_type": "预算类型（daily / lifetime）",
    "sku_identifier": "领星产品管理识别码（工厂码-色号-尺码），编码解析的权威来源",
    "purchase_shipping": "采购运费",
})


# 第九批：最后收尾（stg 采购/评价原始字段）
COMMON_COLUMNS.update({
    "seller_names": "卖家/店铺名称列表",
    "item_names": "商品名称列表",
    "local_info": "本地配对信息 JSON",
    "auditor_uid": "审核人 UID",
    "auditor_realname": "审核人姓名",
    "last_uid": "最后操作人 UID",
    "last_realname": "最后操作人姓名",
    "is_tax": "是否含税",
    "payment": "付款方式",
    "icon": "图标 URL",
    "alibaba_order_sn": "1688 订单号",
    "settlement_method": "结算方式代码",
    "reason": "原因说明",
    "auditor_time": "审核时间",
    "model": "领星「型号 model」，**款号的权威来源**",
    "tax_rate": "税率",
    "quantity_return": "退货数量",
    "quantity_exchange": "换货数量",
    "attribute": "属性 JSON",
    "source_logistics_key": "来源物流记录键（幂等键）",
    "pol_id": "领星采购单物流记录 ID",
    "creator_uid": "创建人 UID",
    "is_related_process_plan": "是否关联加工计划",
    "pic_url": "图片 URL",
    "file": "附件",
    "return_method": "退货方式",
    "replenish_method": "补货方式",
})


# 第十批：父ASIN流量报表 + 最后零散
COMMON_COLUMNS.update({
    "return_good_num": "退货良品数量", "return_bad_num": "退货次品数量",
    "replenish_num": "补货数量", "deduction_amount": "扣款金额",
    "site_code": "站点代码",
    "sessions_mobile_app": "会话数-移动应用端",
    "sessions_mobile_app_b2b": "会话数-移动应用端 B2B",
    "sessions_browser": "会话数-浏览器端",
    "sessions_browser_b2b": "会话数-浏览器端 B2B",
    "sessions_total": "会话数合计", "sessions_total_b2b": "会话数合计 B2B",
    "session_percentage_mobile_app": "会话占比-移动端 0~1",
    "session_percentage_mobile_app_b2b": "会话占比-移动端 B2B 0~1",
    "session_percentage_browser": "会话占比-浏览器 0~1",
    "session_percentage_browser_b2b": "会话占比-浏览器 B2B 0~1",
    "session_percentage_total": "会话占比合计 0~1",
    "session_percentage_total_b2b": "会话占比合计 B2B 0~1",
    "page_views_mobile_app": "浏览量-移动端",
    "page_views_mobile_app_b2b": "浏览量-移动端 B2B",
    "page_views_browser": "浏览量-浏览器端",
    "page_views_browser_b2b": "浏览量-浏览器端 B2B",
    "page_views_total": "浏览量合计", "page_views_total_b2b": "浏览量合计 B2B",
    "page_views_percentage_mobile_app": "浏览占比-移动端 0~1",
    "page_views_percentage_mobile_app_b2b": "浏览占比-移动端 B2B 0~1",
    "page_views_percentage_browser": "浏览占比-浏览器 0~1",
    "page_views_percentage_browser_b2b": "浏览占比-浏览器 B2B 0~1",
    "page_views_percentage_total": "浏览占比合计 0~1",
    "page_views_percentage_total_b2b": "浏览占比合计 B2B 0~1",
    "buy_box_percentage": "推荐报价（Buy Box）占比 0~1",
    "buy_box_percentage_b2b": "推荐报价占比 B2B 0~1",
    "units_ordered": "已订购件数",
    "units_ordered_b2b": "已订购件数 B2B",
    "unit_session_percentage": "商品会话百分比 0~1",
    "unit_session_percentage_b2b": "商品会话百分比 B2B 0~1",
    "ordered_product_sales": "已订购商品销售额（USD）",
    "ordered_product_sales_b2b": "已订购商品销售额 B2B（USD）",
    "total_order_items": "订单商品总数",
    "total_order_items_b2b": "订单商品总数 B2B",
    "developer_uid": "开发人 UID",
    "mid": "Amazon marketplace ID",
    "seller_account_id": "Amazon 卖家账号 ID",
    "region": "区域",
    "has_ads_setting": "是否配置广告账号",
    "carrier_tracking_no": "承运商跟踪号",
})

# 按表名前缀给出的上下文，用于解释 `quantity_*`、`*_qty` 这类同名字段
TABLE_CONTEXT: tuple[tuple[str, str], ...] = (
    ("fact_purchase_order", "采购单"),
    ("fact_purchase_receipt", "收货单"),
    ("fact_inbound_order", "入库单"),
    ("fact_purchase_qc", "质检单"),
    ("fact_purchase_return", "采购退货单"),
    ("fact_purchase_plan", "采购计划"),
    ("fact_fba_shipment", "FBA 货件"),
    ("fact_ad_", "广告"),
    ("fact_return_event", "退货"),
    ("fact_sales_order_item", "订单"),
    ("fact_local_inventory", "本地仓库存"),
    ("fact_fba_inventory", "FBA 库存"),
    ("fact_inventory_balance", "库存余额变化"),
    ("fact_customer_experience", "买家之声"),
    ("fact_product_review", "商品评价"),
    ("fact_logistics", "物流轨迹"),
    ("fact_supplier_shipment", "供应商送货单"),
    ("fact_lingxing_inbound_shipment", "发货单"),
    ("bridge_", "关系桥接表"),
    ("dim_", "维度"),
)

# 通用后缀规则
SUFFIX_RULES: tuple[tuple[str, str], ...] = (
    ("_qty", "数量"),
    ("_quantity", "数量"),
    ("_amount", "金额"),
    ("_price", "价格"),
    ("_rate", "比率（0~1）"),
    ("_percent", "百分比（0~100）"),
    ("_at", "时间点"),
    ("_date", "日期"),
    ("_time", "时间"),
    ("_count", "计数"),
    ("_num", "数量"),
    ("_sn", "单据号"),
    ("_code", "编码"),
    ("_name", "名称"),
    ("_status", "状态"),
    ("_id", "内部 ID"),
)

CJK = re.compile(r"[\u4e00-\u9fff]")


def table_context(table: str) -> str:
    for prefix, label in TABLE_CONTEXT:
        if table.startswith(prefix):
            return label
    return ""


def describe(schema: str, table: str, column: str) -> str | None:
    if column in COMMON_COLUMNS:
        return COMMON_COLUMNS[column]
    # ads_cn 是中文视图：字段名本身就是说明，补一句口径即可
    if schema == "ads_cn" and CJK.search(column):
        return f"中文视图列：{column}（口径见同名 ads 视图对应字段）"
    # STG 暂存表行 ID
    if column.endswith("_stg_id"):
        return "STG 暂存行 ID（本表自增主键，供下游按暂存行关联）"
    # 自增主键：<表>_id 统一说明
    pk = PRIMARY_KEY_RE.match(column)
    if pk and table.endswith("_id") is False and column.endswith("_id"):
        label = TABLE_LABELS.get(table)
        if label and pk.group(1) in table:
            return f"{label}行 ID（本表自增主键）"
    for pattern, render in ATTRIBUTION_PATTERNS:
        match = pattern.match(column)
        if match:
            return render(match)
    context = table_context(table)
    for suffix, label in SUFFIX_RULES:
        if column.endswith(suffix) and len(column) > len(suffix):
            base = column[: -len(suffix)]
            if base in COMMON_COLUMNS:
                return f"{COMMON_COLUMNS[base]}的{label}"
            # 「表上下文 + 后缀」的组合容易出错（如 sta_plan_name 会被写成"货件名称"），
            # 宁可不写
    # 匹配不到就留空：宁可没注释，也不写「数量」「编码」这类没信息量的话
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="批量回填字段注释（默认 dry-run）")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--unmatched", action="store_true", help="只输出匹配不到的字段")
    parser.add_argument("--schemas", default="dwd,dws,ads,ads_cn,serving")
    args = parser.parse_args()
    schemas = [s.strip() for s in args.schemas.split(",")]

    # 写注释需要对象 owner 权限（sync 账号没有），读取用 sync 即可
    profile = "admin" if args.execute else "sync"
    with database_connection(profile=profile) as connection:
        cur = connection.cursor()
        cur.execute(
            """
            SELECT n.nspname, c.relname, a.attname
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = ANY(%s) AND c.relkind IN ('r','v')
              AND a.attnum > 0 AND NOT a.attisdropped
              AND col_description(a.attrelid, a.attnum) IS NULL
            ORDER BY 1, 2, a.attnum
            """,
            (schemas,),
        )
        rows = cur.fetchall()

        plans: list[tuple[str, str, str, str]] = []
        unmatched: Counter = Counter()
        for schema, table, column in rows:
            text = describe(schema, table, column)
            if text:
                plans.append((schema, table, column, text))
            else:
                unmatched[f"{schema}.{table}"] += 1

        print(f"待补字段 {len(rows)} 个")
        print(f"  可自动生成注释 {len(plans)}（{len(plans)/len(rows)*100:.0f}%）")
        print(f"  匹配不到 {sum(unmatched.values())}（{len(unmatched)} 张表）")

        if args.unmatched:
            print("\n匹配不到的表（需人工）:")
            for table, count in unmatched.most_common(20):
                print(f"  {table:52} {count}")
            return

        if args.execute:
            written = 0
            from psycopg import sql as pgsql

            for schema, table, column, text in plans:
                # COMMENT 语句不支持参数占位，用 sql.Literal 安全转义
                cur.execute(
                    pgsql.SQL("COMMENT ON COLUMN {}.{}.{} IS {}").format(
                        pgsql.Identifier(schema),
                        pgsql.Identifier(table),
                        pgsql.Identifier(column),
                        pgsql.Literal(text),
                    )
                )
                written += 1
            connection.commit()
            print(f"已写入 {written} 条注释")
            cur.execute(
                """
                SELECT count(*) FROM pg_attribute a
                JOIN pg_class c ON c.oid = a.attrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = ANY(%s) AND c.relkind IN ('r','v')
                  AND a.attnum > 0 AND NOT a.attisdropped
                  AND col_description(a.attrelid, a.attnum) IS NULL
                """,
                (schemas,),
            )
            print("剩余无注释字段:", cur.fetchone()[0])
            if unmatched:
                print("\n仍需人工的表:")
                for table, count in unmatched.most_common(15):
                    print(f"  {table:52} {count}")


if __name__ == "__main__":
    main()
