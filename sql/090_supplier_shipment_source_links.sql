-- 090_supplier_shipment_source_links.sql
-- 给未关联送货异常追加来源群/消息标识，供机器人回到群内原始送货单。
-- 只追加只读定位列，不改变既有列顺序，也不改送货归属。

BEGIN;

-- 前 26 列与 089 完全一致，仅末尾追加 source_chat_id/source_message_id。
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
  AND i.purchase_order_item_id IS NULL;

COMMENT ON VIEW ads.supplier_shipment_exceptions IS
    '已审核但未关联采购明细的送货明细；含未关联原因、业务诊断标签和群内原始消息定位';

-- supplier_ro 透传；新列追加在末尾，保持既有列顺序。
CREATE OR REPLACE VIEW supplier_ro.supplier_shipment_exceptions AS
SELECT * FROM ads.supplier_shipment_exceptions;

GRANT SELECT ON ads.supplier_shipment_exceptions TO ro_metabase, ro_ai;

GRANT USAGE ON SCHEMA supplier_ro TO company_bots_fdw_ro;
GRANT SELECT ON supplier_ro.supplier_shipment_exceptions TO company_bots_fdw_ro;

COMMIT;
