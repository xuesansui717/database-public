BEGIN;

-- 保留现有中文列顺序，新增业务字段追加在末尾，避免影响已有看板和查询。
CREATE OR REPLACE VIEW ads_cn."FBA库存明细" AS
SELECT
    store_name AS "店铺",
    wname AS "FBA仓库",
    msku AS "MSKU",
    sku AS "SKU",
    fnsku AS "FNSKU",
    asin AS "ASIN",
    afn_fulfillable_quantity AS "FBA可售",
    afn_reserved_quantity AS "FBA预留",
    afn_unsellable_quantity AS "FBA不可售",
    afn_inbound_working_quantity AS "计划入库",
    afn_inbound_shipped_quantity AS "FBA在途",
    afn_inbound_receiving_quantity AS "入库中",
    afn_erp_real_shipped_quantity AS "实际在途",
    inv_age_365_plus_days AS "365天以上库龄",
    estimated_excess_quantity AS "预计冗余",
    estimated_storage_cost_next_month AS "预计下月仓储费",
    fba_inventory_level_health_status AS "库存健康度",
    data_updated_at AS "数据更新时间",
    total_fulfillable_quantity AS "FBA总可用库存",
    reserved_fc_transfers AS "FBA中转",
    reserved_fc_processing AS "FBA调仓中",
    reserved_customerorders AS "FBA待发货",
    afn_researching_quantity AS "FBA调查中",
    historical_days_of_supply AS "FBA库存天数",
    short_term_historical_days_of_supply AS "FBA短期库存天数",
    long_term_historical_days_of_supply AS "FBA长期库存天数",
    inv_age_0_to_30_days AS "0-30天库龄",
    inv_age_31_to_60_days AS "31-60天库龄",
    inv_age_61_to_90_days AS "61-90天库龄",
    inv_age_91_to_180_days AS "91-180天库龄",
    inv_age_181_to_270_days AS "181-270天库龄",
    inv_age_271_to_330_days AS "271-330天库龄",
    inv_age_331_to_365_days AS "331-365天库龄"
FROM ads.fba_inventory_current;

COMMENT ON VIEW ads_cn."FBA库存明细" IS
    'FBA库存中文业务明细；库龄字段按领星实际区间展示。FBA总可用库存为领星 total_fulfillable_quantity，预计冗余为领星预测冗余量，不等同于物理总库存或实际结余。';

GRANT SELECT ON ads_cn."FBA库存明细" TO ro_metabase, ro_ai, rw_sync;

COMMIT;
