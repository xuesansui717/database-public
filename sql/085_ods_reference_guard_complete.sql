-- 修正 meta.ods_raw_still_referenced()：保护清单从 9 张表补全为
-- 全部 53 个引用 ods.source_api_raw 的 FK（2026-10-30 listing 清理首批即因
-- mdm.channel_listing_owner_assignment 引用 2097 行过期 listing raw 被 FK
-- 拦下而暴露）。084 已为全部 FK 列建索引，行级 EXISTS 检查代价可控。
--
-- 维护要求：新增引用 ods.source_api_raw(raw_id) 的表时，必须同步在
-- 本函数补 EXISTS 分支，否则 purge 会被 FK 拦截（安全方向失败，但清理中断）。

CREATE OR REPLACE FUNCTION meta.ods_raw_still_referenced(p_raw_id bigint)
RETURNS boolean
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
    SELECT EXISTS (SELECT 1 FROM stg.lingxing_store s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_spu s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_product s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_listing s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.logistics_shipment s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_logistics_shipment d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_logistics_tracking_event d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_sales_daily s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dws.msku_sales_daily d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_shipment s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_fba_shipment d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_account s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM mdm.channel_listing_owner_assignment m WHERE m.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_order_item s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_return s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_sales_order_item d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_return_event d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_voice_of_buyer s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_customer_experience_snapshot d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_product_review s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_product_review d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_local_inventory_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_inventory_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_local_inventory_current d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_fba_inventory_current d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_inventory_balance_change d WHERE d.previous_raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_inventory_balance_change d WHERE d.current_raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_account_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_campaign_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_campaign_daily s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_product_daily s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_ad_campaign_daily d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_ad_product_daily d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_order s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_plan s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_purchase_order d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_purchase_plan d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_inbound_shipment s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_lingxing_inbound_shipment d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_sales_traffic_parent s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_group_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.dim_lingxing_supplier d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_receipt s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_inbound_order s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_purchase_receipt d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_inbound_order d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_qc s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_purchase_qc d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_return s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_purchase_return_order d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_local_inventory_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_inventory_current s WHERE s.raw_id = p_raw_id);
$$;

COMMENT ON FUNCTION meta.ods_raw_still_referenced(bigint) IS
    'raw_id 是否仍被任何业务表引用（53 个 FK 全量清单）；新增 FK 表必须同步维护';
