-- 088_supplier_shipment_link_diagnostics.sql
-- 把“送货明细未关联采购明细”从静默 NULL 变成可解释状态：
--   1. 保存送货单原始 PO 与规范化 PO，避免 P0/尾数等写法丢失；
--   2. 给每条送货明细记录 link_status / link_reason / match_method；
--   3. 提供异常明细视图和按 PO 的链路诊断视图，供采购助手直接解释“为什么少”；
--   4. 预留人工确认的别名表，后续可把颜色/编码别名做成可维护规则。
-- 只新增列/视图，不改变既有 46 列链路视图和机器人 FDW 列顺序。

BEGIN;

ALTER TABLE dwd.fact_supplier_shipment
    ADD COLUMN IF NOT EXISTS purchase_order_sn_raw text,
    ADD COLUMN IF NOT EXISTS purchase_order_sn_normalized text;

UPDATE dwd.fact_supplier_shipment
   SET purchase_order_sn_raw = COALESCE(purchase_order_sn_raw, purchase_order_sn)
 WHERE purchase_order_sn_raw IS NULL;

CREATE INDEX IF NOT EXISTS idx_supplier_shipment_po_normalized
    ON dwd.fact_supplier_shipment (purchase_order_sn_normalized)
    WHERE NULLIF(purchase_order_sn_normalized, '') IS NOT NULL;

ALTER TABLE dwd.fact_supplier_shipment_item
    ADD COLUMN IF NOT EXISTS link_status text,
    ADD COLUMN IF NOT EXISTS link_reason text,
    ADD COLUMN IF NOT EXISTS match_method text,
    ADD COLUMN IF NOT EXISTS link_checked_at timestamptz;

CREATE INDEX IF NOT EXISTS idx_supplier_shipment_item_link_status
    ON dwd.fact_supplier_shipment_item (link_status)
    WHERE link_status IS NOT NULL;

COMMENT ON COLUMN dwd.fact_supplier_shipment.purchase_order_sn_raw IS
    '供应商送货单上填写的原始采购单号，保留 P0/尾数等写法';
COMMENT ON COLUMN dwd.fact_supplier_shipment.purchase_order_sn_normalized IS
    '只用于匹配的规范化采购单号；展示仍使用原始值';
COMMENT ON COLUMN dwd.fact_supplier_shipment_item.link_status IS
    '采购明细关联状态：linked_exact/linked_normalized/linked_alias/'
    'linked_product_name/linked_sku_identifier，'
    '或 unlinked_missing_po/unlinked_missing_sku/unlinked_ambiguous/'
    'unlinked_style_conflict/unlinked_sku_not_in_po';
COMMENT ON COLUMN dwd.fact_supplier_shipment_item.link_reason IS
    '未关联原因的中文业务说明；已关联时为空';
COMMENT ON COLUMN dwd.fact_supplier_shipment_item.match_method IS
    '实际命中的匹配方式：exact/normalized/alias/product_name/sku_identifier';

-- 人工确认的 SKU/款式别名。supplier_id 为空字符串表示全公司通用。
-- normalized_value 使用与同步脚本一致的规范化键，canonical_sku 是采购明细的 SKU。
CREATE TABLE IF NOT EXISTS dwd.supplier_link_alias (
    alias_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id text NOT NULL DEFAULT '',
    alias_kind text NOT NULL DEFAULT 'sku',
    raw_value text NOT NULL,
    normalized_value text NOT NULL,
    canonical_sku text NOT NULL,
    note text,
    enabled boolean NOT NULL DEFAULT true,
    created_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (supplier_id, alias_kind, normalized_value, canonical_sku)
);

CREATE INDEX IF NOT EXISTS idx_supplier_link_alias_lookup
    ON dwd.supplier_link_alias (supplier_id, alias_kind, normalized_value)
    WHERE enabled;

COMMENT ON TABLE dwd.supplier_link_alias IS
    '供应商 SKU/款式别名，人工确认后由同步器用于唯一匹配；不自动猜测';
COMMENT ON COLUMN dwd.supplier_link_alias.alias_kind IS
    'sku 或 style；后续可扩展 product_name';
COMMENT ON COLUMN dwd.supplier_link_alias.normalized_value IS
    '与 sync_company_bots_shipments._normalize_sku 一致的规范化键';

-- 未关联的已审核送货明细：每条都有原因，不再只有 NULL。
CREATE OR REPLACE VIEW ads.supplier_shipment_exceptions AS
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
    s.last_synced_at
FROM dwd.fact_supplier_shipment_item AS i
JOIN dwd.fact_supplier_shipment AS s
  ON s.supplier_shipment_id = i.supplier_shipment_id
WHERE s.status = 'accepted'
  AND i.purchase_order_item_id IS NULL;

COMMENT ON VIEW ads.supplier_shipment_exceptions IS
    '已审核但未关联采购明细的送货明细；按 link_reason 人工确认归属或发起采购行补充';

-- 按采购单的诊断汇总：助手回答“为什么只到货/少发”时先看这里。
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
    END AS diagnostic_status
FROM chain AS c
LEFT JOIN ship AS s USING (purchase_order_sn)
LEFT JOIN unlinked AS u USING (purchase_order_sn)
LEFT JOIN dates AS d USING (purchase_order_sn);

COMMENT ON VIEW ads.purchase_chain_diagnostics IS
    '按采购单的链路完整性诊断：未关联送货、待核验、待收货/入库/质检的原因和数量';

-- supplier_ro 透传视图；新增列追加在末尾，保持既有列顺序不变。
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
    i.match_method
FROM dwd.fact_supplier_shipment AS s
JOIN dwd.fact_supplier_shipment_item AS i USING (supplier_shipment_id);

CREATE OR REPLACE VIEW supplier_ro.supplier_shipment_exceptions AS
SELECT * FROM ads.supplier_shipment_exceptions;

CREATE OR REPLACE VIEW supplier_ro.purchase_chain_diagnostics AS
SELECT * FROM ads.purchase_chain_diagnostics;

GRANT SELECT ON
    ads.supplier_shipment_exceptions,
    ads.purchase_chain_diagnostics
TO ro_metabase, ro_ai;

GRANT USAGE ON SCHEMA supplier_ro TO company_bots_fdw_ro;
GRANT SELECT ON
    supplier_ro.supplier_shipment_items_current,
    supplier_ro.supplier_shipment_exceptions,
    supplier_ro.purchase_chain_diagnostics
TO company_bots_fdw_ro;

-- 同步器只需要读别名；别名维护由管理员完成，避免脚本自行改规则。
-- 生产 company_data 的同步角色是 rw_sync；不要再引用未创建的
-- company_bots_shipment_sync（那是 company_bots 源库的导出角色）。
GRANT SELECT ON dwd.supplier_link_alias TO ro_metabase, ro_ai;
GRANT SELECT, INSERT, UPDATE, DELETE ON dwd.supplier_link_alias TO rw_sync;
GRANT USAGE, SELECT ON SEQUENCE dwd.supplier_link_alias_alias_id_seq TO rw_sync;

COMMIT;
