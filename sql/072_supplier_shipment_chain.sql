-- 072_supplier_shipment_chain.sql
-- 机器人送货单事实，以及供 company-bots 使用的五段采购链受控视图。
-- 采购计划/采购单/收货单/入库单仍由既有领星同步维护；
-- 本迁移只新增 company-bots 产生的送货单事实，不复制其他单据。

BEGIN;

-- 采购助手按计划创建人隔离；051 的 STG 已有该字段，此处补到 DWD。
ALTER TABLE dwd.fact_purchase_plan
    ADD COLUMN IF NOT EXISTS creator_real_name text;

CREATE TABLE IF NOT EXISTS dwd.fact_supplier_shipment (
    supplier_shipment_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_submission_id uuid NOT NULL UNIQUE,
    source_document_id uuid,
    org_id text NOT NULL,
    service_id text NOT NULL,
    supplier_id text NOT NULL,
    source_chat_id text NOT NULL,
    submitted_by text NOT NULL,
    source_message_id text,
    purchase_order_sn text,
    tracking_no text,
    ship_date date,
    status text NOT NULL,
    warnings jsonb NOT NULL DEFAULT '[]'::jsonb,
    source_created_at timestamptz NOT NULL,
    source_updated_at timestamptz NOT NULL,
    source_payload_hash text NOT NULL,
    first_synced_at timestamptz NOT NULL DEFAULT now(),
    last_synced_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_supplier_shipment_po
    ON dwd.fact_supplier_shipment (purchase_order_sn)
    WHERE NULLIF(purchase_order_sn, '') IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_supplier_shipment_supplier_date
    ON dwd.fact_supplier_shipment (supplier_id, ship_date DESC);
CREATE INDEX IF NOT EXISTS idx_supplier_shipment_source_updated
    ON dwd.fact_supplier_shipment (source_updated_at DESC);

CREATE TABLE IF NOT EXISTS dwd.fact_supplier_shipment_item (
    supplier_shipment_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_shipment_id bigint NOT NULL
        REFERENCES dwd.fact_supplier_shipment(supplier_shipment_id)
        ON DELETE CASCADE,
    source_item_key text NOT NULL,
    source_row_index integer,
    purchase_order_item_id bigint
        REFERENCES dwd.fact_purchase_order_item(purchase_order_item_id),
    sku text,
    style_name text,
    quantity_ordered numeric,
    quantity_shipped numeric,
    quantity_inspected numeric,
    box_no text,
    tracking_no text,
    ship_date date,
    warnings jsonb NOT NULL DEFAULT '[]'::jsonb,
    source_payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (supplier_shipment_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_supplier_shipment_item_po_item
    ON dwd.fact_supplier_shipment_item (purchase_order_item_id)
    WHERE purchase_order_item_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_supplier_shipment_item_sku
    ON dwd.fact_supplier_shipment_item (sku);

COMMENT ON TABLE dwd.fact_supplier_shipment IS
    'company-bots 产生的供应商送货单头事实；source_submission_id 是跨库幂等键';
COMMENT ON TABLE dwd.fact_supplier_shipment_item IS
    '供应商送货单明细；采购单+SKU唯一时解析 purchase_order_item_id，否则保持NULL';

-- 只为专用同步角色开放送货单事实写权，不开放其他 DWD 表。
DO $grant_sync$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'company_bots_shipment_sync') THEN
        EXECUTE 'GRANT USAGE ON SCHEMA dwd TO company_bots_shipment_sync';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON dwd.fact_supplier_shipment TO company_bots_shipment_sync';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON dwd.fact_supplier_shipment_item TO company_bots_shipment_sync';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA dwd TO company_bots_shipment_sync';
        EXECUTE 'GRANT SELECT ON dwd.fact_purchase_order, dwd.fact_purchase_order_item TO company_bots_shipment_sync';
    END IF;
END $grant_sync$;

GRANT SELECT, INSERT, UPDATE, DELETE ON
    dwd.fact_supplier_shipment,
    dwd.fact_supplier_shipment_item
TO rw_sync;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA dwd TO rw_sync;
GRANT SELECT ON dwd.fact_supplier_shipment, dwd.fact_supplier_shipment_item
TO ro_metabase, ro_ai;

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
  ON i.supplier_shipment_id = s.supplier_shipment_id;

-- 五段链路以采购单明细为粒度。各下游单据先聚合再连接，避免扇出重复计数。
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
      AND s.status IN ('accepted', 'needs_input')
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
        AS data_updated_at
FROM dwd.fact_purchase_order_item AS poi
JOIN dwd.fact_purchase_order AS po USING (purchase_order_id)
LEFT JOIN shipment_agg AS sa USING (purchase_order_item_id)
LEFT JOIN receipt_agg AS ra USING (purchase_order_item_id)
LEFT JOIN inbound_agg AS ia USING (purchase_order_item_id)
WHERE poi.is_current AND COALESCE(poi.is_delete, 0) = 0;

CREATE OR REPLACE VIEW ads_cn."供应商送货单列表" AS
SELECT
    source_submission_id::text AS "送货单ID",
    purchase_order_sn AS "采购单号",
    COALESCE(purchase_order_supplier_name, supplier_id) AS "供应商",
    tracking_no AS "物流单号",
    ship_date AS "送货日期",
    status AS "登记状态",
    shipped_qty AS "送货数量",
    inspected_qty AS "供应商填报质检数量",
    item_count AS "明细行数",
    sku_count AS "SKU数",
    source_updated_at AS "源数据更新时间",
    last_synced_at AS "数据刷新时间"
FROM ads.supplier_shipment_overview;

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
    data_updated_at AS "数据更新时间"
FROM ads.purchase_chain_with_shipments;

-- company-bots 的最小必要英文列受控视图。
CREATE OR REPLACE VIEW supplier_ro.purchase_order_items_current AS
SELECT
    po.order_sn,
    po.supplier_name,
    po.status_text AS order_status,
    i.sku,
    i.quantity_plan,
    i.quantity_real,
    i.quantity_entry,
    i.quantity_receive,
    i.expect_arrive_time,
    po.opt_realname AS owner_name,
    po.create_time,
    po.update_time,
    po.last_seen_at AS synced_at
FROM dwd.fact_purchase_order AS po
JOIN dwd.fact_purchase_order_item AS i USING (purchase_order_id)
WHERE i.is_current AND COALESCE(i.is_delete, 0) = 0;

CREATE OR REPLACE VIEW supplier_ro.purchase_plan_items_current AS
SELECT
    plan_sn, ppg_sn, status_text, sku, product_name, supplier_name,
    purchaser_name, cg_opt_username, creator_real_name, quantity_plan, expect_arrive_time,
    create_time, update_time, last_seen_at AS synced_at
FROM dwd.fact_purchase_plan
WHERE is_current;

CREATE OR REPLACE VIEW supplier_ro.purchase_receipt_items_current AS
SELECT
    r.order_sn AS receipt_order_sn,
    r.business_order_sn AS purchase_order_sn,
    r.status,
    r.receive_time,
    r.supplier_id,
    r.opt_realname,
    i.purchase_order_item_id,
    i.order_item_id,
    i.sku,
    i.notice_num_total,
    i.product_receive_num,
    i.quantity_qc_prepare,
    i.quantity_qc_already,
    i.quality_examine_status,
    r.last_seen_at AS synced_at
FROM dwd.fact_purchase_receipt AS r
JOIN dwd.fact_purchase_receipt_item AS i USING (purchase_receipt_id)
WHERE i.is_current;

CREATE OR REPLACE VIEW supplier_ro.inbound_order_items_current AS
SELECT
    o.order_sn AS inbound_order_sn,
    o.purchase_order_sn,
    o.receipt_order_sn,
    o.status,
    o.status_text,
    o.type,
    o.type_text,
    o.supplier_name,
    o.inbound_time,
    i.purchase_order_item_id,
    i.purchase_item_id,
    i.sku,
    i.product_total AS inbound_qty,
    i.product_good_num AS good_qty,
    i.product_bad_num AS bad_qty,
    i.product_qc_num AS qc_qty,
    o.last_seen_at AS synced_at
FROM dwd.fact_inbound_order AS o
JOIN dwd.fact_inbound_order_item AS i USING (inbound_order_id)
WHERE i.is_current;

CREATE OR REPLACE VIEW supplier_ro.supplier_shipment_items_current AS
SELECT
    s.source_submission_id,
    s.supplier_id,
    s.purchase_order_sn,
    s.tracking_no,
    s.ship_date,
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

CREATE OR REPLACE VIEW supplier_ro.purchase_chain_current AS
SELECT * FROM ads.purchase_chain_with_shipments;

GRANT SELECT ON
    ads.supplier_shipment_overview,
    ads.purchase_chain_with_shipments,
    ads_cn."供应商送货单列表",
    ads_cn."采购五段链路明细"
TO ro_metabase, ro_ai;

GRANT USAGE ON SCHEMA supplier_ro TO company_bots_fdw_ro;
GRANT SELECT ON
    supplier_ro.purchase_plan_items_current,
    supplier_ro.purchase_order_items_current,
    supplier_ro.purchase_receipt_items_current,
    supplier_ro.inbound_order_items_current,
    supplier_ro.supplier_shipment_items_current,
    supplier_ro.purchase_chain_current,
    supplier_ro.supplier_list
TO company_bots_fdw_ro;

COMMIT;
