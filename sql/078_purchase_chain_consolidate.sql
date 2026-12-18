-- 078_purchase_chain_consolidate.sql
-- 采购链路视图收口：统一到「采购全链路明细」一条口径。
-- 1) ads.purchase_chain_trace 在原五级链路（计划→采购单→收货→质检→入库）上
--    追加 机器人送货单段（074定义）与 采购退货段（077定义），列插在 synced_at 之前，
--    CREATE OR REPLACE 不允许改列序，需级联重建。
-- 2) 下线 ads_cn."采购五段链路明细"（其底座 ads.purchase_chain_with_shipments
--    保留：supplier_ro.purchase_chain_current 依赖它，机器人 FDW 不受影响）。
-- 退货聚合口径沿用 077：按（采购单号, SKU）对齐采购单明细行，仅统计已处理单据（status=10）。

BEGIN;

DROP VIEW IF EXISTS ads_cn."采购全链路明细";
DROP VIEW IF EXISTS ads.purchase_chain_trace CASCADE;

CREATE VIEW ads.purchase_chain_trace AS
WITH receipt_agg AS (
    SELECT
        ri.purchase_order_item_id,
        count(*) AS receipt_item_count,
        array_agg(DISTINCT r.order_sn ORDER BY r.order_sn)
            FILTER (WHERE r.order_sn IS NOT NULL) AS receipt_order_sns,
        max(r.receive_time) AS last_receive_time,
        sum(COALESCE(ri.notice_num_total, 0)) AS notice_qty,
        sum(COALESCE(ri.product_receive_num, 0)) AS received_qty
    FROM dwd.fact_purchase_receipt_item AS ri
    JOIN dwd.fact_purchase_receipt AS r
      ON r.purchase_receipt_id = ri.purchase_receipt_id
    WHERE ri.is_current AND ri.purchase_order_item_id IS NOT NULL
    GROUP BY ri.purchase_order_item_id
),
qc_agg AS (
    SELECT
        qc.purchase_order_item_id,
        count(*) AS qc_record_count,
        array_agg(DISTINCT qc.qc_sn ORDER BY qc.qc_sn)
            FILTER (WHERE qc.qc_sn IS NOT NULL) AS qc_order_sns,
        max(qc.qc_time) AS last_qc_time,
        sum(COALESCE(qc.product_receive_num, 0)) AS qc_inspected_qty,
        sum(COALESCE(qc.product_good_num, 0)) AS qc_good_qty,
        sum(COALESCE(qc.product_bad_num, 0)) AS qc_bad_qty
    FROM dwd.fact_purchase_qc AS qc
    WHERE qc.purchase_order_item_id IS NOT NULL
    GROUP BY qc.purchase_order_item_id
),
inbound_agg AS (
    SELECT
        ii.purchase_order_item_id,
        count(*) AS inbound_item_count,
        array_agg(DISTINCT o.order_sn ORDER BY o.order_sn)
            FILTER (WHERE o.order_sn IS NOT NULL) AS inbound_order_sns,
        max(o.inbound_time) AS last_inbound_time,
        sum(COALESCE(ii.product_total, 0)) AS inbound_qty,
        sum(COALESCE(ii.product_good_num, 0)) AS good_qty,
        sum(COALESCE(ii.product_bad_num, 0)) AS bad_qty,
        sum(COALESCE(ii.product_qc_num, 0)) AS qc_qty,
        sum(COALESCE(ii.amount, 0)) AS inbound_cost,
        max(o.currency) AS currency
    FROM dwd.fact_inbound_order_item AS ii
    JOIN dwd.fact_inbound_order AS o
      ON o.inbound_order_id = ii.inbound_order_id
    WHERE ii.is_current AND ii.purchase_order_item_id IS NOT NULL
    GROUP BY ii.purchase_order_item_id
),
shipment_agg AS (
    -- 机器人送货单段（口径同 074/077）
    SELECT
        si.purchase_order_item_id,
        count(DISTINCT s.supplier_shipment_id) AS shipment_count,
        array_agg(DISTINCT s.source_submission_id::text ORDER BY s.source_submission_id::text)
            FILTER (WHERE s.source_submission_id IS NOT NULL) AS shipment_ids,
        max(COALESCE(si.ship_date, s.ship_date)) AS last_ship_date,
        sum(COALESCE(si.quantity_shipped, 0)) AS shipped_qty,
        sum(COALESCE(si.quantity_inspected, 0)) AS supplier_inspected_qty
    FROM dwd.fact_supplier_shipment_item AS si
    JOIN dwd.fact_supplier_shipment AS s
      ON s.supplier_shipment_id = si.supplier_shipment_id
    WHERE si.purchase_order_item_id IS NOT NULL
      AND s.status IN ('accepted', 'needs_input')
    GROUP BY si.purchase_order_item_id
),
return_agg AS (
    -- 采购退货段（口径同 077）：按（采购单号, SKU）对齐，仅统计已处理（status=10）
    SELECT
        ri.purchase_order_sn AS po,
        ri.sku,
        count(DISTINCT r.order_sn) AS return_order_count,
        sum(COALESCE(ri.return_good_num, 0) + COALESCE(ri.return_bad_num, 0)) AS returned_qty,
        sum(COALESCE(ri.return_bad_num, 0)) AS returned_bad_qty
    FROM dwd.fact_purchase_return_order AS r
    JOIN dwd.fact_purchase_return_order_item AS ri
      ON ri.purchase_return_order_id = r.purchase_return_order_id
    WHERE r.status = 10
    GROUP BY 1, 2
)
SELECT
    poi.purchase_order_item_id,
    poi.plan_sn,
    po.order_sn,
    po.status_text,
    po.status_shipped_text,
    poi.sku,
    ps.sku_name,
    poi.product_name,
    poi.quantity_plan,
    poi.quantity_real,
    poi.expect_arrive_time,
    COALESCE(ra.receipt_item_count, 0) AS receipt_item_count,
    ra.receipt_order_sns,
    ra.last_receive_time,
    ra.notice_qty,
    ra.received_qty,
    COALESCE(qa.qc_record_count, 0) AS qc_record_count,
    qa.qc_order_sns,
    qa.last_qc_time,
    qa.qc_inspected_qty,
    qa.qc_good_qty,
    qa.qc_bad_qty,
    CASE
        WHEN COALESCE(qa.qc_inspected_qty, 0) > 0
        THEN round(100.0 * qa.qc_bad_qty / qa.qc_inspected_qty, 2)
    END AS qc_bad_rate_percent,
    COALESCE(ia.inbound_item_count, 0) AS inbound_item_count,
    ia.inbound_order_sns,
    ia.last_inbound_time,
    ia.inbound_qty,
    ia.good_qty,
    ia.bad_qty,
    ia.qc_qty,
    ia.inbound_cost,
    ia.currency,
    COALESCE(sa.shipment_count, 0) AS shipment_count,
    sa.shipment_ids,
    sa.last_ship_date,
    sa.shipped_qty,
    sa.supplier_inspected_qty,
    COALESCE(vr.return_order_count, 0) AS return_order_count,
    COALESCE(vr.returned_qty, 0) AS returned_qty,
    COALESCE(vr.returned_bad_qty, 0) AS returned_bad_qty,
    COALESCE(poi.quantity_real, 0) - COALESCE(ia.inbound_qty, 0) AS pending_inbound_qty,
    poi.last_seen_at AS synced_at
FROM dwd.fact_purchase_order_item AS poi
JOIN dwd.fact_purchase_order AS po
  ON po.purchase_order_id = poi.purchase_order_id
LEFT JOIN mdm.product_sku AS ps
  ON ps.product_sku_id = poi.product_sku_id
LEFT JOIN receipt_agg AS ra
  ON ra.purchase_order_item_id = poi.purchase_order_item_id
LEFT JOIN qc_agg AS qa
  ON qa.purchase_order_item_id = poi.purchase_order_item_id
LEFT JOIN inbound_agg AS ia
  ON ia.purchase_order_item_id = poi.purchase_order_item_id
LEFT JOIN shipment_agg AS sa
  ON sa.purchase_order_item_id = poi.purchase_order_item_id
LEFT JOIN return_agg AS vr
  ON vr.po = po.order_sn
 AND vr.sku = poi.sku
WHERE poi.is_current
  AND COALESCE(poi.is_delete, 0) = 0;

CREATE VIEW ads_cn."采购全链路明细" AS
SELECT
    plan_sn AS "采购计划号",
    order_sn AS "采购单号",
    status_text AS "采购单状态",
    status_shipped_text AS "到货状态",
    sku AS "SKU",
    sku_name AS "商品名称",
    product_name AS "品名",
    quantity_plan AS "计划采购量",
    quantity_real AS "实际采购量",
    pending_inbound_qty AS "待入库量",
    expect_arrive_time AS "期待到货时间",
    array_to_string(receipt_order_sns, ',') AS "收货单号",
    last_receive_time AS "最近收货时间",
    notice_qty AS "通知收货量",
    received_qty AS "实收数量",
    array_to_string(qc_order_sns, ',') AS "质检单号",
    last_qc_time AS "最近质检时间",
    qc_inspected_qty AS "质检量",
    qc_good_qty AS "质检良品数",
    qc_bad_qty AS "质检次品数",
    qc_bad_rate_percent AS "质检次品率_百分比",
    array_to_string(inbound_order_sns, ',') AS "入库单号",
    last_inbound_time AS "最近入库时间",
    inbound_qty AS "入库量",
    good_qty AS "良品数",
    bad_qty AS "次品数",
    qc_qty AS "待检数",
    inbound_cost AS "入库成本",
    currency AS "币种",
    shipment_count AS "送货单数",
    array_to_string(shipment_ids, ',') AS "送货单ID",
    last_ship_date AS "最近送货日期",
    shipped_qty AS "送货数量",
    supplier_inspected_qty AS "供应商已质检数量",
    return_order_count AS "退货单数",
    returned_qty AS "已退数量",
    returned_bad_qty AS "其中次品退货",
    synced_at AS "数据刷新时间"
FROM ads.purchase_chain_trace;

COMMENT ON VIEW ads.purchase_chain_trace IS
    '采购八段链路（计划→采购单→送货→收货→质检→入库→退货）PO明细粒度行级对账视图，'
    '为本采购域唯一业务链路视图；机器人FDW仍读 ads.purchase_chain_with_shipments';
COMMENT ON VIEW ads_cn."采购全链路明细" IS
    '采购计划→采购单→送货→收货→质检→入库→退货全链路行级对账，'
    '待入库量=实采-入库；退货段仅统计已处理（status=10）单据';

GRANT SELECT ON
    ads.purchase_chain_trace,
    ads_cn."采购全链路明细"
TO ro_metabase, ro_ai;

-- 下线另一口径的中文链路视图；底座 with_shipments 保留给机器人 FDW
DROP VIEW IF EXISTS ads_cn."采购五段链路明细";

COMMIT;
