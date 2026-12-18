-- 087_purchase_chain_accepted_shipments.sql
-- 修正链路送货口径：shipped_qty / shipment_count / last_ship_date 只统计
-- status='accepted' 的已审核送货单；needs_input（待核验）不再冒充已发货。
-- 同时把 supplier_ro.supplier_shipment_items_current 的 ship_date 改为
-- COALESCE(明细日期, 单据日期)，并保留 079 的全部列和顺序。

BEGIN;

CREATE OR REPLACE VIEW ads.purchase_chain_with_shipments AS
WITH shipment_agg AS (
    SELECT
        si.purchase_order_item_id,
        count(DISTINCT s.supplier_shipment_id) AS shipment_count,
        array_agg(DISTINCT s.source_submission_id::text ORDER BY s.source_submission_id::text)
            AS shipment_ids,
        max(COALESCE(si.ship_date, s.ship_date)) AS last_ship_date,
        sum(COALESCE(si.quantity_shipped, 0)) AS shipped_qty,
        sum(COALESCE(si.quantity_inspected, 0)) AS supplier_inspected_qty
    FROM dwd.fact_supplier_shipment_item AS si
    JOIN dwd.fact_supplier_shipment AS s
      ON s.supplier_shipment_id = si.supplier_shipment_id
    WHERE si.purchase_order_item_id IS NOT NULL
      AND s.status = 'accepted'
    GROUP BY si.purchase_order_item_id
),
receipt_agg AS (
    SELECT
        ri.purchase_order_item_id,
        count(DISTINCT r.purchase_receipt_id) AS receipt_count,
        array_agg(DISTINCT r.order_sn ORDER BY r.order_sn) AS receipt_order_sns,
        max(r.receive_time) AS last_receive_time,
        sum(COALESCE(ri.notice_num_total, 0)) AS notice_qty,
        sum(COALESCE(ri.product_receive_num, 0)) AS received_qty
    FROM dwd.fact_purchase_receipt_item AS ri
    JOIN dwd.fact_purchase_receipt AS r USING (purchase_receipt_id)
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
        count(DISTINCT o.inbound_order_id) AS inbound_count,
        array_agg(DISTINCT o.order_sn ORDER BY o.order_sn) AS inbound_order_sns,
        max(o.inbound_time) AS last_inbound_time,
        sum(COALESCE(ii.product_total, 0)) AS inbound_qty,
        sum(COALESCE(ii.product_good_num, 0)) AS good_qty,
        sum(COALESCE(ii.product_bad_num, 0)) AS bad_qty,
        sum(COALESCE(ii.product_qc_num, 0)) AS qc_qty
    FROM dwd.fact_inbound_order_item AS ii
    JOIN dwd.fact_inbound_order AS o USING (inbound_order_id)
    WHERE ii.is_current AND ii.purchase_order_item_id IS NOT NULL
    GROUP BY ii.purchase_order_item_id
),
plan_agg AS (
    SELECT
        poi.purchase_order_item_id,
        (array_agg(pp.creator_real_name ORDER BY pp.creator_real_name)
            FILTER (WHERE pp.creator_real_name IS NOT NULL AND pp.creator_real_name <> ''))[1]
            AS plan_creator_name,
        count(DISTINCT pp.creator_real_name) AS plan_creator_count
    FROM dwd.fact_purchase_order_item AS poi
    LEFT JOIN dwd.fact_purchase_plan AS pp ON pp.plan_sn = poi.plan_sn
    GROUP BY poi.purchase_order_item_id
),
po_return_agg AS (
    SELECT purchase_order_sn AS po, count(DISTINCT order_sn) AS return_order_count_po
        FROM dwd.fact_purchase_return_order
       WHERE status = 10 GROUP BY 1
),
po_replenishment_agg AS (
    SELECT purchase_order_sn AS po,
           count(DISTINCT order_sn) AS replenishment_order_count_po
      FROM dwd.fact_purchase_return_order
     WHERE status = 10 AND return_method = 2
     GROUP BY 1
),
return_agg AS (
    SELECT
        ri.purchase_order_sn AS po,
        ri.sku,
        count(DISTINCT r.order_sn) AS return_order_count_sku,
        sum(COALESCE(ri.return_good_num, 0) + COALESCE(ri.return_bad_num, 0)) AS returned_qty,
        sum(COALESCE(ri.return_bad_num, 0)) AS returned_bad_qty,
        sum(COALESCE(ri.replenish_num, 0))
            FILTER (WHERE r.return_method = 2) AS replenishment_qty
    FROM dwd.fact_purchase_return_order AS r
    JOIN dwd.fact_purchase_return_order_item AS ri
      ON ri.purchase_return_order_id = r.purchase_return_order_id
    WHERE r.status = 10
    GROUP BY 1, 2
)
SELECT
    poi.purchase_order_item_id,
    poi.plan_sn,
    po.order_sn AS purchase_order_sn,
    po.supplier_name,
    po.opt_realname AS purchase_owner_name,
    po.status_text AS purchase_order_status,
    po.status_shipped_text AS arrival_status,
    poi.sku,
    poi.product_name,
    poi.quantity_plan,
    poi.quantity_real,
    poi.expect_arrive_time,
    COALESCE(sa.shipment_count, 0) AS shipment_count,
    sa.shipment_ids,
    sa.last_ship_date,
    COALESCE(sa.shipped_qty, 0) AS shipped_qty,
    COALESCE(sa.supplier_inspected_qty, 0) AS supplier_inspected_qty,
    COALESCE(ra.receipt_count, 0) AS receipt_count,
    ra.receipt_order_sns,
    ra.last_receive_time,
    COALESCE(ra.notice_qty, 0) AS notice_qty,
    COALESCE(ra.received_qty, 0) AS received_qty,
    COALESCE(ia.inbound_count, 0) AS inbound_count,
    ia.inbound_order_sns,
    ia.last_inbound_time,
    COALESCE(ia.inbound_qty, 0) AS inbound_qty,
    COALESCE(ia.good_qty, 0) AS good_qty,
    COALESCE(ia.bad_qty, 0) AS bad_qty,
    COALESCE(ia.qc_qty, 0) AS qc_qty,
    GREATEST(COALESCE(poi.quantity_real, 0) - COALESCE(sa.shipped_qty, 0), 0)
        AS pending_shipment_qty,
    GREATEST(COALESCE(sa.shipped_qty, 0) - COALESCE(ra.received_qty, 0), 0)
        AS pending_receipt_qty,
    GREATEST(COALESCE(ra.received_qty, 0) - COALESCE(ia.inbound_qty, 0), 0)
        AS pending_inbound_qty,
    GREATEST(poi.last_seen_at,
             COALESCE((SELECT max(last_synced_at) FROM dwd.fact_supplier_shipment), poi.last_seen_at))
        AS data_updated_at,
    COALESCE(qa.qc_record_count, 0) AS qc_record_count,
    qa.qc_order_sns,
    qa.last_qc_time,
    COALESCE(qa.qc_inspected_qty, 0) AS qc_inspected_qty,
    COALESCE(qa.qc_good_qty, 0) AS qc_good_qty,
    COALESCE(qa.qc_bad_qty, 0) AS qc_bad_qty,
    CASE
        WHEN COALESCE(qa.qc_inspected_qty, 0) > 0
        THEN round(100.0 * qa.qc_bad_qty / qa.qc_inspected_qty, 2)
    END AS qc_bad_rate_percent,
    CASE
        WHEN COALESCE(pa.plan_creator_count, 0) > 1
        THEN (pa.plan_creator_name || '+')
        ELSE pa.plan_creator_name
    END AS plan_creator_name,
    COALESCE(pra.return_order_count_po, 0) AS return_order_count,
    COALESCE(reta.returned_qty, 0) AS returned_qty,
    COALESCE(reta.returned_bad_qty, 0) AS returned_bad_qty,
    COALESCE(prea.replenishment_order_count_po, 0) AS replenishment_order_count,
    COALESCE(reta.replenishment_qty, 0) AS replenishment_qty
FROM dwd.fact_purchase_order_item AS poi
JOIN dwd.fact_purchase_order AS po USING (purchase_order_id)
LEFT JOIN shipment_agg AS sa USING (purchase_order_item_id)
LEFT JOIN receipt_agg AS ra USING (purchase_order_item_id)
LEFT JOIN qc_agg AS qa USING (purchase_order_item_id)
LEFT JOIN inbound_agg AS ia USING (purchase_order_item_id)
LEFT JOIN plan_agg AS pa USING (purchase_order_item_id)
LEFT JOIN return_agg AS reta
  ON reta.po = po.order_sn AND reta.sku = poi.sku
LEFT JOIN po_return_agg AS pra ON pra.po = po.order_sn
LEFT JOIN po_replenishment_agg AS prea ON prea.po = po.order_sn
WHERE poi.is_current AND COALESCE(poi.is_delete, 0) = 0;

COMMENT ON VIEW ads.purchase_chain_with_shipments IS
    '采购七段链路（计划→采购→送货→收货→质检→入库→退货），行级对齐采购单明细；'
    '送货只统计已审核(accepted)单据，待核验(needs_input)不计入 shipped_qty；'
    '072 送货聚合、074 质检聚合、075 计划创建人(运营归属)、077/078 退货聚合(仅已处理单据,单数为PO级去重)';

-- 中文业务视图同步透出（列追加在计划创建人之后）
CREATE OR REPLACE VIEW ads_cn."采购五段链路明细" AS
SELECT
    plan_sn AS "采购计划号",
    purchase_order_sn AS "采购单号",
    supplier_name AS "供应商",
    purchase_owner_name AS "采购负责人",
    purchase_order_status AS "采购单状态",
    arrival_status AS "到货状态",
    sku AS "SKU",
    product_name AS "品名",
    quantity_plan AS "计划采购量",
    quantity_real AS "实际采购量",
    shipment_count AS "送货单数",
    array_to_string(shipment_ids, ',') AS "送货单ID",
    last_ship_date AS "最近送货日期",
    shipped_qty AS "送货数量",
    receipt_count AS "收货单数",
    array_to_string(receipt_order_sns, ',') AS "收货单号",
    last_receive_time AS "最近收货时间",
    received_qty AS "实收数量",
    inbound_count AS "入库单数",
    array_to_string(inbound_order_sns, ',') AS "入库单号",
    last_inbound_time AS "最近入库时间",
    inbound_qty AS "入库数量",
    good_qty AS "良品数",
    bad_qty AS "次品数",
    qc_qty AS "待检数",
    pending_shipment_qty AS "待送货量",
    pending_receipt_qty AS "待收货量",
    pending_inbound_qty AS "待入库量",
    expect_arrive_time AS "期待到货时间",
    data_updated_at AS "数据更新时间",
    array_to_string(qc_order_sns, ',') AS "质检单号",
    last_qc_time AS "最近质检时间",
    qc_inspected_qty AS "质检量",
    qc_good_qty AS "质检良品数",
    qc_bad_qty AS "质检次品数",
    qc_bad_rate_percent AS "质检次品率_百分比",
    plan_creator_name AS "计划创建人_运营",
    return_order_count AS "退货单数",
    returned_qty AS "已退数量",
    returned_bad_qty AS "其中次品退货",
    replenishment_order_count AS "退货补货单数",
    replenishment_qty AS "退货补货数量"
FROM ads.purchase_chain_with_shipments;

COMMENT ON VIEW ads_cn."采购五段链路明细" IS
    '采购七段链路（计划→采购→送货→收货→质检→入库→退货）业务查询视图，'
    '行级对齐采购单明细，退货列为077追加（仅统计已处理退货单）';

-- 送货明细的日期优先取明细行；只有明细没填时才回退到单据头。
CREATE OR REPLACE VIEW supplier_ro.supplier_shipment_items_current AS
SELECT
    s.source_submission_id,
    s.supplier_id,
    s.purchase_order_sn,
    s.tracking_no,
    COALESCE(i.ship_date, s.ship_date) AS ship_date,
    s.status,
    i.purchase_order_item_id,
    i.source_item_key,
    i.sku,
    i.quantity_ordered,
    i.quantity_shipped,
    i.quantity_inspected,
    i.box_no,
    s.source_updated_at,
    s.last_synced_at AS synced_at
FROM dwd.fact_supplier_shipment AS s
JOIN dwd.fact_supplier_shipment_item AS i USING (supplier_shipment_id);

-- supplier_ro 透传视图重新固化列清单（SELECT * 需重建才能带出新列）
CREATE OR REPLACE VIEW supplier_ro.purchase_chain_current AS
SELECT * FROM ads.purchase_chain_with_shipments;

COMMIT;
