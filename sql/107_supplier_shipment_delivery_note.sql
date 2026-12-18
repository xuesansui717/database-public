-- 107_supplier_shipment_delivery_note.sql
-- 送货单事实补「供应商送货单号」，让下游（质检报告/采购链路）能显示 PO...-NN，
-- 而不是领星收货单号 CR... 或内部登记号 SH-...。
--
-- 背景：机器人（company_bots）在供应商群里登记送货单时，会把供应商填的
-- `fields->>'delivery_note_no'`（缺省时由系统按「采购单号-批次序号」发号）写进
-- supplier_submissions。本迁移把它落到 dwd 事实并在 supplier_ro 视图末尾透出。
--
-- 执行：管理员账号（yzyw）在 company_data 执行；本仓 scripts/sync_company_bots_shipments.py
-- 已同步改成写入该列（旧脚本不会写，但不影响运行）。
-- 回滚：ALTER TABLE dwd.fact_supplier_shipment DROP COLUMN delivery_note_no;
--       并把 supplier_ro.supplier_shipment_items_current 重建为不含该列的版本。

BEGIN;

ALTER TABLE dwd.fact_supplier_shipment
    ADD COLUMN IF NOT EXISTS delivery_note_no text;

COMMENT ON COLUMN dwd.fact_supplier_shipment.delivery_note_no IS
    '供应商填写的送货单号（PO...-NN）；未填写时是系统按批次发的号';

-- 视图新增列追加在末尾，保持既有列顺序不变（FDW 按列名映射，前端无感）。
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
JOIN dwd.fact_supplier_shipment_item AS i USING (supplier_shipment_id);

COMMIT;
