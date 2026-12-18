-- 147_supplier_shipment_soft_delete.sql
-- 送货单同步增加「源头删除传播」：源库 company_bots.supplier_submissions 物理删行或
-- 去重/重编号后，数仓不再永久保留孤儿单据。做法是软删（is_current=false + deleted_at），
-- 不物理删除事实与明细；下游 6 个送货单/采购链视图统一过滤 is_current，旧行不再按
-- accepted 计入 shipped_qty 等指标。
--
-- 背景（2026-12-14 只读调查）：源头 11 月去重后，仓库残留 196 个源端已不存在的
-- source_submission_id（accepted 158 / 13,549 件），同步脚本只 upsert、无删除路径。
--
-- 执行：管理员账号（yzyw）在 company_data 执行；本仓 scripts/sync_company_bots_shipments.py
-- 与 scripts/reconcile_supplier_shipments.py 会发现这些列，自动启用软删/恢复逻辑。
-- 回滚：先恢复下列 6 个视图为 146 之前（072/078/087/089/090/107）的定义，再执行
--       ALTER TABLE dwd.fact_supplier_shipment
--           DROP COLUMN IF EXISTS deleted_reason,
--           DROP COLUMN IF EXISTS deleted_at,
--           DROP COLUMN IF EXISTS is_current;

BEGIN;

ALTER TABLE dwd.fact_supplier_shipment
    ADD COLUMN IF NOT EXISTS is_current boolean NOT NULL DEFAULT true;
ALTER TABLE dwd.fact_supplier_shipment
    ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
ALTER TABLE dwd.fact_supplier_shipment
    ADD COLUMN IF NOT EXISTS deleted_reason text;

COMMENT ON COLUMN dwd.fact_supplier_shipment.is_current IS
    '是否为源库当前仍存在的送货单；源头删除/重编号后由同步置 false，事实和明细保留供审计';
COMMENT ON COLUMN dwd.fact_supplier_shipment.deleted_at IS
    '软删时间；仅 is_current=false 的行有值';
COMMENT ON COLUMN dwd.fact_supplier_shipment.deleted_reason IS
    '软删原因；source_missing = 源库已不存在该 source_submission_id';

DO $constraint$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'fact_supplier_shipment_deleted_consistent'
          AND conrelid = 'dwd.fact_supplier_shipment'::regclass
    ) THEN
        ALTER TABLE dwd.fact_supplier_shipment
            ADD CONSTRAINT fact_supplier_shipment_deleted_consistent
            CHECK (is_current OR deleted_at IS NOT NULL) NOT VALID;
    END IF;
END $constraint$;
ALTER TABLE dwd.fact_supplier_shipment
    VALIDATE CONSTRAINT fact_supplier_shipment_deleted_consistent;

-- 软删查询按 source_submission_id 定位（已有唯一索引），额外给审计页一个部分索引。
CREATE INDEX IF NOT EXISTS idx_supplier_shipment_deleted
    ON dwd.fact_supplier_shipment (deleted_at)
    WHERE NOT is_current;

-- ---------------------------------------------------------------------------
-- 下游视图：只暴露 is_current 的送货单（列与顺序保持不变，FDW/BI 无感）
-- ---------------------------------------------------------------------------

CREATE OR REPLACE VIEW ads.supplier_shipment_overview AS
WITH item_rollup AS (
    SELECT
        supplier_shipment_id,
        count(*) AS item_count,
        count(DISTINCT NULLIF(sku, '')) AS sku_count,
        sum(COALESCE(quantity_shipped, 0)) AS shipped_qty,
        sum(COALESCE(quantity_inspected, 0)) AS inspected_qty
    FROM dwd.fact_supplier_shipment_item
    GROUP BY supplier_shipment_id
)
SELECT
    s.supplier_shipment_id,
    s.source_submission_id,
    s.supplier_id,
    s.purchase_order_sn,
    po.purchase_order_id,
    po.supplier_name AS purchase_order_supplier_name,
    s.tracking_no,
    s.ship_date,
    s.status,
    COALESCE(i.item_count, 0) AS item_count,
    COALESCE(i.sku_count, 0) AS sku_count,
    COALESCE(i.shipped_qty, 0) AS shipped_qty,
    COALESCE(i.inspected_qty, 0) AS inspected_qty,
    s.source_created_at,
    s.source_updated_at,
    s.last_synced_at
FROM dwd.fact_supplier_shipment AS s
LEFT JOIN dwd.fact_purchase_order AS po
  ON po.order_sn = s.purchase_order_sn
LEFT JOIN item_rollup AS i
  ON i.supplier_shipment_id = s.supplier_shipment_id
WHERE s.is_current;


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
      AND s.is_current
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
             COALESCE((SELECT max(last_synced_at) FROM dwd.fact_supplier_shipment
                           WHERE is_current), poi.last_seen_at))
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

CREATE OR REPLACE VIEW ads.purchase_chain_trace AS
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
      AND s.is_current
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

CREATE OR REPLACE VIEW ads.supplier_shipment_exceptions AS
WITH po_supplier AS (
    SELECT order_sn, max(NULLIF(trim(supplier_name), '')) AS supplier_code
    FROM dwd.fact_purchase_order
    GROUP BY order_sn
)
SELECT
    s.supplier_id,
    s.purchase_order_sn AS purchase_order_sn_raw,
    COALESCE(s.purchase_order_sn_normalized, s.purchase_order_sn) AS purchase_order_sn,
    s.source_submission_id,
    i.supplier_shipment_item_id,
    i.sku,
    i.style_name,
    i.quantity_shipped,
    COALESCE(i.ship_date, s.ship_date) AS ship_date,
    i.purchase_order_item_id,
    i.link_status,
    i.link_reason,
    i.match_method,
    s.source_created_at,
    s.source_updated_at,
    s.first_synced_at,
    s.last_synced_at,
    p.supplier_code AS po_supplier_code,
    CASE
        WHEN COALESCE(trim(s.supplier_id), '') = '' THEN 'shipment_supplier_unknown'
        WHEN COALESCE(trim(p.supplier_code), '') = '' THEN 'po_supplier_unknown'
        WHEN p.supplier_code ~ '[一-鿿]' OR s.supplier_id ~ '[一-鿿]' THEN 'uncomparable'
        WHEN upper(trim(p.supplier_code)) = upper(trim(s.supplier_id)) THEN 'match'
        ELSE 'mismatch'
    END AS supplier_match_status,
    CASE
        WHEN i.quantity_ordered IS NULL THEN 0
        ELSE GREATEST(
            COALESCE(i.quantity_shipped, 0) - i.quantity_ordered,
            0
        )
    END AS line_overage_qty,
    i.quantity_ordered IS NOT NULL
        AND COALESCE(i.quantity_shipped, 0) > i.quantity_ordered
        AS possible_over_shipment,
    i.alternate_po_match_status,
    i.alternate_po_sns,
    i.alternate_match_method,
    array_remove(ARRAY[
        CASE WHEN i.quantity_ordered IS NOT NULL
              AND COALESCE(i.quantity_shipped, 0) > i.quantity_ordered
             THEN 'possible_over_shipment' END,
        CASE WHEN i.alternate_po_match_status IN (
            'unique_item', 'unique_po', 'ambiguous_po'
        ) THEN 'possible_same_supplier_other_po' END,
        CASE WHEN COALESCE(trim(s.supplier_id), '') <> ''
              AND COALESCE(trim(p.supplier_code), '') <> ''
              AND p.supplier_code !~ '[一-鿿]'
              AND s.supplier_id !~ '[一-鿿]'
              AND upper(trim(p.supplier_code)) <> upper(trim(s.supplier_id))
             THEN 'shipment_supplier_mismatch' END
    ], NULL)::text[] AS business_label_codes,
    COALESCE(i.alternate_checked_at, i.link_checked_at) AS evidence_checked_at,
    s.source_chat_id,
    s.source_message_id
FROM dwd.fact_supplier_shipment_item AS i
JOIN dwd.fact_supplier_shipment AS s
  ON s.supplier_shipment_id = i.supplier_shipment_id
LEFT JOIN po_supplier AS p
  ON p.order_sn = COALESCE(s.purchase_order_sn_normalized, s.purchase_order_sn)
WHERE s.status = 'accepted'
  AND i.purchase_order_item_id IS NULL
  AND s.is_current;

COMMENT ON VIEW ads.supplier_shipment_exceptions IS
    '已审核但未关联采购明细的送货明细；含未关联原因、业务诊断标签和群内原始消息定位';


CREATE OR REPLACE VIEW ads.purchase_chain_diagnostics AS
WITH chain AS (
    SELECT
        purchase_order_sn AS purchase_order_sn,
        max(supplier_name) AS supplier_name,
        max(purchase_order_status) AS purchase_order_status,
        max(purchase_owner_name) AS purchase_owner_name,
        count(*) AS item_count,
        count(*) FILTER (WHERE COALESCE(shipment_count, 0) > 0) AS shipped_item_count,
        count(*) FILTER (WHERE COALESCE(receipt_count, 0) > 0) AS received_item_count,
        count(*) FILTER (WHERE COALESCE(qc_record_count, 0) > 0) AS qc_item_count,
        count(*) FILTER (WHERE COALESCE(inbound_count, 0) > 0) AS inbound_item_count,
        count(*) FILTER (WHERE COALESCE(return_order_count, 0) > 0) AS returned_item_count,
        sum(COALESCE(quantity_plan, 0)) AS planned_qty,
        sum(COALESCE(quantity_real, 0)) AS purchased_qty,
        sum(COALESCE(shipped_qty, 0)) AS shipped_qty,
        sum(COALESCE(received_qty, 0)) AS received_qty,
        sum(COALESCE(qc_inspected_qty, 0)) AS qc_inspected_qty,
        sum(COALESCE(inbound_qty, 0)) AS inbound_qty,
        sum(COALESCE(returned_qty, 0)) AS returned_qty,
        max(data_updated_at) AS data_updated_at
    FROM ads.purchase_chain_with_shipments
    GROUP BY 1
),
ship AS (
    SELECT
        COALESCE(s.purchase_order_sn_normalized, s.purchase_order_sn) AS purchase_order_sn,
        count(*) FILTER (WHERE s.status = 'accepted') AS accepted_shipment_count,
        count(*) FILTER (WHERE s.status = 'needs_input') AS needs_input_shipment_count,
        count(*) FILTER (WHERE s.status = 'rejected') AS rejected_shipment_count,
        max(COALESCE(i.ship_date, s.ship_date)) FILTER (WHERE s.status = 'accepted')
            AS last_ship_date
    FROM dwd.fact_supplier_shipment AS s
    LEFT JOIN dwd.fact_supplier_shipment_item AS i
      ON i.supplier_shipment_id = s.supplier_shipment_id
    WHERE s.is_current
    GROUP BY 1
),
unlinked AS (
    SELECT
        COALESCE(s.purchase_order_sn_normalized, s.purchase_order_sn) AS purchase_order_sn,
        count(*) AS unlinked_line_count,
        sum(COALESCE(i.quantity_shipped, 0)) AS unlinked_qty,
        count(*) FILTER (WHERE i.link_status = 'unlinked_missing_po') AS missing_po_count,
        count(*) FILTER (WHERE i.link_status = 'unlinked_missing_sku') AS missing_sku_count,
        count(*) FILTER (WHERE i.link_status = 'unlinked_ambiguous') AS ambiguous_count,
        count(*) FILTER (WHERE i.link_status = 'unlinked_style_conflict') AS style_conflict_count,
        count(*) FILTER (WHERE i.link_status = 'unlinked_sku_not_in_po') AS sku_not_in_po_count
    FROM dwd.fact_supplier_shipment AS s
    JOIN dwd.fact_supplier_shipment_item AS i
      ON i.supplier_shipment_id = s.supplier_shipment_id
    WHERE s.status = 'accepted'
      AND i.purchase_order_item_id IS NULL
      AND s.is_current
    GROUP BY 1
),
dates AS (
    SELECT
        COALESCE(s.purchase_order_sn_normalized, s.purchase_order_sn) AS purchase_order_sn,
        count(*) FILTER (
            WHERE s.status = 'accepted'
              AND COALESCE(i.ship_date, s.ship_date) IS NULL
        ) AS missing_ship_date_count
    FROM dwd.fact_supplier_shipment AS s
    JOIN dwd.fact_supplier_shipment_item AS i
      ON i.supplier_shipment_id = s.supplier_shipment_id
    WHERE s.is_current
    GROUP BY 1
),
labels AS (
    SELECT
        purchase_order_sn,
        count(*) FILTER (WHERE possible_over_shipment) AS possible_over_shipment_line_count,
        sum(line_overage_qty) FILTER (WHERE possible_over_shipment) AS line_overage_qty,
        count(*) FILTER (WHERE alternate_po_match_status IN (
            'unique_item', 'unique_po', 'ambiguous_po'
        )) AS possible_other_po_line_count,
        sum(quantity_shipped) FILTER (WHERE alternate_po_match_status IN (
            'unique_item', 'unique_po', 'ambiguous_po'
        )) AS possible_other_po_qty,
        count(*) FILTER (WHERE alternate_po_match_status = 'unique_item') AS other_po_unique_item_count,
        count(*) FILTER (WHERE alternate_po_match_status = 'unique_po') AS other_po_unique_po_count,
        count(*) FILTER (WHERE alternate_po_match_status = 'ambiguous_po') AS other_po_ambiguous_count,
        count(*) FILTER (WHERE supplier_match_status = 'mismatch') AS supplier_mismatch_line_count,
        sum(quantity_shipped) FILTER (WHERE supplier_match_status = 'mismatch') AS supplier_mismatch_qty,
        max(po_supplier_code) FILTER (WHERE supplier_match_status = 'mismatch') AS po_supplier_code,
        array_agg(DISTINCT supplier_id) FILTER (WHERE supplier_match_status = 'mismatch')
            AS shipment_supplier_codes,
        max(evidence_checked_at) AS checked_at
    FROM ads.supplier_shipment_exceptions
    GROUP BY 1
),
overage AS (
    SELECT
        purchase_order_sn,
        count(*) AS po_overage_item_count,
        sum(overage_qty) AS po_overage_qty,
        max(checked_at) AS checked_at
    FROM ads.purchase_chain_over_shipment_items
    GROUP BY 1
)
SELECT
    c.purchase_order_sn,
    c.supplier_name,
    c.purchase_order_status,
    c.purchase_owner_name,
    c.item_count,
    c.shipped_item_count,
    c.received_item_count,
    c.qc_item_count,
    c.inbound_item_count,
    c.returned_item_count,
    c.planned_qty,
    c.purchased_qty,
    c.shipped_qty,
    c.received_qty,
    c.qc_inspected_qty,
    c.inbound_qty,
    c.returned_qty,
    c.data_updated_at,
    (SELECT max(last_synced_at) FROM dwd.fact_supplier_shipment
          WHERE is_current)
        AS shipment_last_synced_at,
    COALESCE(s.accepted_shipment_count, 0) AS accepted_shipment_count,
    COALESCE(s.needs_input_shipment_count, 0) AS needs_input_shipment_count,
    COALESCE(s.rejected_shipment_count, 0) AS rejected_shipment_count,
    s.last_ship_date,
    COALESCE(u.unlinked_line_count, 0) AS unlinked_line_count,
    COALESCE(u.unlinked_qty, 0) AS unlinked_qty,
    COALESCE(u.missing_po_count, 0) AS missing_po_count,
    COALESCE(u.missing_sku_count, 0) AS missing_sku_count,
    COALESCE(u.ambiguous_count, 0) AS ambiguous_count,
    COALESCE(u.style_conflict_count, 0) AS style_conflict_count,
    COALESCE(u.sku_not_in_po_count, 0) AS sku_not_in_po_count,
    COALESCE(d.missing_ship_date_count, 0) AS missing_ship_date_count,
    CASE
        WHEN COALESCE(u.unlinked_line_count, 0) > 0 THEN 'unlinked_shipment'
        WHEN COALESCE(s.needs_input_shipment_count, 0) > 0 THEN 'needs_input_shipment'
        WHEN c.purchased_qty > c.shipped_qty THEN 'pending_shipment'
        WHEN c.shipped_qty > c.received_qty THEN 'pending_receipt'
        WHEN c.received_qty > c.inbound_qty THEN 'pending_inbound'
        WHEN c.received_qty > c.qc_inspected_qty THEN 'pending_qc'
        ELSE 'complete'
    END AS diagnostic_status,
    COALESCE(l.possible_over_shipment_line_count, 0) AS possible_over_shipment_line_count,
    COALESCE(l.line_overage_qty, 0) AS line_overage_qty,
    COALESCE(o.po_overage_item_count, 0) AS po_overage_item_count,
    COALESCE(o.po_overage_qty, 0) AS po_overage_qty,
    COALESCE(l.possible_other_po_line_count, 0) AS possible_other_po_line_count,
    COALESCE(l.possible_other_po_qty, 0) AS possible_other_po_qty,
    COALESCE(l.other_po_unique_item_count, 0) AS other_po_unique_item_count,
    COALESCE(l.other_po_unique_po_count, 0) AS other_po_unique_po_count,
    COALESCE(l.other_po_ambiguous_count, 0) AS other_po_ambiguous_count,
    COALESCE(l.supplier_mismatch_line_count, 0) AS supplier_mismatch_line_count,
    COALESCE(l.supplier_mismatch_qty, 0) AS supplier_mismatch_qty,
    COALESCE(l.po_supplier_code, c.supplier_name) AS po_supplier_code,
    l.shipment_supplier_codes,
    array_remove(ARRAY[
        CASE WHEN COALESCE(l.possible_over_shipment_line_count, 0) > 0
              OR COALESCE(o.po_overage_item_count, 0) > 0
             THEN 'possible_over_shipment' END,
        CASE WHEN COALESCE(l.possible_other_po_line_count, 0) > 0
             THEN 'possible_same_supplier_other_po' END,
        CASE WHEN COALESCE(l.supplier_mismatch_line_count, 0) > 0
             THEN 'shipment_supplier_mismatch' END
    ], NULL)::text[] AS business_label_codes,
    COALESCE(l.checked_at, o.checked_at) AS business_labels_checked_at
FROM chain AS c
LEFT JOIN ship AS s USING (purchase_order_sn)
LEFT JOIN unlinked AS u USING (purchase_order_sn)
LEFT JOIN dates AS d USING (purchase_order_sn)
LEFT JOIN labels AS l USING (purchase_order_sn)
LEFT JOIN overage AS o USING (purchase_order_sn);

COMMENT ON VIEW ads.purchase_chain_diagnostics IS
    '按采购单的链路完整性诊断：未关联送货、待核验、待收货/入库/质检，以及多发/错 PO/供应商不一致标签';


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
    s.last_synced_at AS synced_at,
    s.purchase_order_sn_raw,
    s.purchase_order_sn_normalized,
    i.link_status,
    i.link_reason,
    i.match_method,
    s.delivery_note_no
FROM dwd.fact_supplier_shipment AS s
JOIN dwd.fact_supplier_shipment_item AS i USING (supplier_shipment_id)
WHERE s.is_current;

-- 视图必须真的带上 is_current 过滤；否则本迁移视为失败。
DO $checks$
DECLARE
    view_name text;
    view_def text;
    expected integer;
BEGIN
    FOREACH view_name IN ARRAY ARRAY[
        'ads.supplier_shipment_overview',
        'ads.purchase_chain_with_shipments',
        'ads.purchase_chain_trace',
        'ads.supplier_shipment_exceptions',
        'ads.purchase_chain_diagnostics',
        'supplier_ro.supplier_shipment_items_current'
    ] LOOP
        SELECT pg_get_viewdef(view_name::regclass, true) INTO view_def;
        -- 反解析器会把别名改写成 s_1 / 直接写表名，因此按"过滤条件个数"校验：
        -- with_shipments 另有 data_updated_at 子查询，diagnostics 有 3 个送货 CTE
        -- 加 1 个 freshness 子查询，其余视图各 1 处。
        expected := CASE view_name
            WHEN 'ads.purchase_chain_with_shipments' THEN 2
            WHEN 'ads.purchase_chain_diagnostics' THEN 4
            ELSE 1
        END;
        IF regexp_count(
               view_def,
               '\ms(_[0-9]+)?\.is_current\M|\mfact_supplier_shipment\.is_current\M'
           ) < expected THEN
            RAISE EXCEPTION 'view % does not filter is_current', view_name;
        END IF;
    END LOOP;
END $checks$;

COMMIT;
