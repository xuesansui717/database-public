-- 089_supplier_shipment_business_labels.sql
-- 给未关联送货增加业务诊断标签：可能多发、可能同供应商其他采购单、
-- 送货供应商与采购单供应商不一致。所有标签都是只读证据，不自动改归属。
-- 只新增列/视图，既有事实表和 088 视图的列顺序保持不变。

BEGIN;

ALTER TABLE dwd.fact_supplier_shipment_item
    ADD COLUMN IF NOT EXISTS alternate_po_match_status text,
    ADD COLUMN IF NOT EXISTS alternate_po_sns text[],
    ADD COLUMN IF NOT EXISTS alternate_match_method text,
    ADD COLUMN IF NOT EXISTS alternate_checked_at timestamptz;

COMMENT ON COLUMN dwd.fact_supplier_shipment_item.alternate_po_match_status IS
    '同供应商其他采购单候选状态：none/unique_item/unique_po/ambiguous_po；仅诊断，不改归属';
COMMENT ON COLUMN dwd.fact_supplier_shipment_item.alternate_po_sns IS
    '同供应商其他采购单候选单号；仅诊断，不改归属';
COMMENT ON COLUMN dwd.fact_supplier_shipment_item.alternate_match_method IS
    '候选命中方式：exact/normalized/alias/product_name';
COMMENT ON COLUMN dwd.fact_supplier_shipment_item.alternate_checked_at IS
    '候选证据最近计算时间';

-- 未关联送货的业务标签。前 17 列与 088 完全一致，新列只追加在末尾。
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
    COALESCE(i.alternate_checked_at, i.link_checked_at) AS evidence_checked_at
FROM dwd.fact_supplier_shipment_item AS i
JOIN dwd.fact_supplier_shipment AS s
  ON s.supplier_shipment_id = i.supplier_shipment_id
LEFT JOIN po_supplier AS p
  ON p.order_sn = COALESCE(s.purchase_order_sn_normalized, s.purchase_order_sn)
WHERE s.status = 'accepted'
  AND i.purchase_order_item_id IS NULL;

COMMENT ON VIEW ads.supplier_shipment_exceptions IS
    '已审核但未关联采购明细的送货明细；含未关联原因和业务诊断标签，仅作证据';

-- 整单超发：按采购明细聚合，避免一个 SKU 超发掩盖另一个 SKU 少发。
CREATE OR REPLACE VIEW ads.purchase_chain_over_shipment_items AS
SELECT
    purchase_order_sn,
    purchase_order_item_id,
    sku,
    product_name,
    COALESCE(quantity_real, quantity_plan, 0) AS purchased_qty,
    COALESCE(shipped_qty, 0) AS shipped_qty,
    GREATEST(
        COALESCE(shipped_qty, 0) - COALESCE(quantity_real, quantity_plan, 0),
        0
    ) AS overage_qty,
    data_updated_at AS checked_at
FROM ads.purchase_chain_with_shipments
WHERE COALESCE(quantity_real, quantity_plan) IS NOT NULL
  AND GREATEST(
      COALESCE(shipped_qty, 0) - COALESCE(quantity_real, quantity_plan),
      0
  ) > 0;

COMMENT ON VIEW ads.purchase_chain_over_shipment_items IS
    '按采购明细聚合的整单超发明细；只统计已审核送货，不与异常行口径相加';

-- 按采购单的诊断汇总。前 32 列与 088 完全一致，新列只追加在末尾。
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
    (SELECT max(last_synced_at) FROM dwd.fact_supplier_shipment)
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

-- supplier_ro 透传；新列追加在末尾，保持既有列顺序。
CREATE OR REPLACE VIEW supplier_ro.supplier_shipment_exceptions AS
SELECT * FROM ads.supplier_shipment_exceptions;

CREATE OR REPLACE VIEW supplier_ro.purchase_chain_over_shipment_items AS
SELECT * FROM ads.purchase_chain_over_shipment_items;

CREATE OR REPLACE VIEW supplier_ro.purchase_chain_diagnostics AS
SELECT * FROM ads.purchase_chain_diagnostics;

GRANT SELECT ON
    ads.supplier_shipment_exceptions,
    ads.purchase_chain_over_shipment_items,
    ads.purchase_chain_diagnostics
TO ro_metabase, ro_ai;

GRANT USAGE ON SCHEMA supplier_ro TO company_bots_fdw_ro;
GRANT SELECT ON
    supplier_ro.supplier_shipment_exceptions,
    supplier_ro.purchase_chain_over_shipment_items,
    supplier_ro.purchase_chain_diagnostics
TO company_bots_fdw_ro;

COMMIT;
