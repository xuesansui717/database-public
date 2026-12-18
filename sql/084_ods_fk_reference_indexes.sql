-- ODS 保留期清理的前置迁移：为所有引用 ods.source_api_raw(raw_id) 的
-- 子表 FK 列建索引。
--
-- 背景（2026-10-30 发现）：53 张 STG/DWD/DWS/MDM 子表的 raw_id FK 均无索引，
-- meta.purge_ods_resource() 的 DELETE 会对每个待删行触发全部 FK 的子表
-- 顺序扫描（最大子表 600 万行），第一批即可拖垮 2核4G RDS。
-- 这些索引同时服务于"从 raw_id 反查业务行"的审计查询。
--
-- 注意：CREATE INDEX CONCURRENTLY 不能在事务内执行，本文件必须以
-- autocommit 逐条执行（deploy 脚本已按语句拆分），失败的单条可重跑
-- （CONCURRENTLY 幂等性由 IF NOT EXISTS 保证；若遗留 INVALID 索引
-- 需先 DROP INDEX 再重建）。

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_store_raw_id ON stg.lingxing_store (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_spu_raw_id ON stg.lingxing_spu (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_product_raw_id ON stg.lingxing_product (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_listing_raw_id ON stg.lingxing_listing (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_logistics_shipment_raw_id ON stg.logistics_shipment (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_logistics_shipment_raw_id ON dwd.fact_logistics_shipment (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_logistics_tracking_event_raw_id ON dwd.fact_logistics_tracking_event (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_sales_daily_raw_id ON stg.lingxing_sales_daily (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_msku_sales_daily_raw_id ON dws.msku_sales_daily (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_fba_shipment_raw_id ON stg.lingxing_fba_shipment (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_fba_shipment_raw_id ON dwd.fact_fba_shipment (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_account_raw_id ON stg.lingxing_account (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_channel_listing_owner_assignment_raw_id ON mdm.channel_listing_owner_assignment (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_fba_order_item_raw_id ON stg.lingxing_fba_order_item (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_fba_return_raw_id ON stg.lingxing_fba_return (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_sales_order_item_raw_id ON dwd.fact_sales_order_item (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_return_event_raw_id ON dwd.fact_return_event (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_voice_of_buyer_raw_id ON stg.lingxing_voice_of_buyer (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_customer_experience_snapshot_raw_id ON dwd.fact_customer_experience_snapshot (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_product_review_raw_id ON stg.lingxing_product_review (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_product_review_raw_id ON dwd.fact_product_review (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_local_inventory_current_raw_id ON stg.lingxing_local_inventory_current (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_fba_inventory_current_raw_id ON stg.lingxing_fba_inventory_current (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_local_inventory_current_raw_id ON dwd.fact_local_inventory_current (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_fba_inventory_current_raw_id ON dwd.fact_fba_inventory_current (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_inventory_balance_change_previous_raw_id ON dwd.fact_inventory_balance_change (previous_raw_id) WHERE previous_raw_id IS NOT NULL;
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_inventory_balance_change_current_raw_id ON dwd.fact_inventory_balance_change (current_raw_id) WHERE current_raw_id IS NOT NULL;
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_ad_account_current_raw_id ON stg.lingxing_ad_account_current (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_ad_campaign_current_raw_id ON stg.lingxing_ad_campaign_current (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_ad_campaign_daily_raw_id ON stg.lingxing_ad_campaign_daily (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_ad_product_daily_raw_id ON stg.lingxing_ad_product_daily (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_ad_campaign_daily_raw_id ON dwd.fact_ad_campaign_daily (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_ad_product_daily_raw_id ON dwd.fact_ad_product_daily (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_purchase_order_raw_id ON stg.lingxing_purchase_order (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_purchase_plan_raw_id ON stg.lingxing_purchase_plan (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_purchase_order_raw_id ON dwd.fact_purchase_order (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_purchase_plan_raw_id ON dwd.fact_purchase_plan (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_inbound_shipment_raw_id ON stg.lingxing_inbound_shipment (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_lingxing_inbound_shipment_raw_id ON dwd.fact_lingxing_inbound_shipment (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_sales_traffic_parent_raw_id ON stg.lingxing_sales_traffic_parent (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_ad_group_current_raw_id ON stg.lingxing_ad_group_current (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_dim_lingxing_supplier_raw_id ON dwd.dim_lingxing_supplier (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_purchase_receipt_raw_id ON stg.lingxing_purchase_receipt (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_inbound_order_raw_id ON stg.lingxing_inbound_order (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_purchase_receipt_raw_id ON dwd.fact_purchase_receipt (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_inbound_order_raw_id ON dwd.fact_inbound_order (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_purchase_qc_raw_id ON stg.lingxing_purchase_qc (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_purchase_qc_raw_id ON dwd.fact_purchase_qc (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_lingxing_purchase_return_raw_id ON stg.lingxing_purchase_return (raw_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_fact_purchase_return_order_raw_id ON dwd.fact_purchase_return_order (raw_id);
