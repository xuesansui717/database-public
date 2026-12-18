-- Inventory history must track business balance changes, not every volatile
-- analytics field returned by the current-state APIs.
BEGIN;

ALTER TABLE stg.lingxing_local_inventory_current
    ADD COLUMN IF NOT EXISTS balance_hash text;
ALTER TABLE stg.lingxing_fba_inventory_current
    ADD COLUMN IF NOT EXISTS balance_hash text;
ALTER TABLE dwd.fact_local_inventory_current
    ADD COLUMN IF NOT EXISTS balance_hash text;
ALTER TABLE dwd.fact_fba_inventory_current
    ADD COLUMN IF NOT EXISTS balance_hash text;

-- Backfill the hash from the fields used by the new synchronizer.  The
-- existing state_hash remains the complete-payload hash for audit/dedup.
UPDATE stg.lingxing_local_inventory_current
SET balance_hash = md5(concat_ws(E'\x1f',
    coalesce(product_total::text, '<null>'), coalesce(product_valid_num::text, '<null>'),
    coalesce(expect_valid_num::text, '<null>'), coalesce(product_bad_num::text, '<null>'),
    coalesce(product_qc_num::text, '<null>'), coalesce(product_lock_num::text, '<null>'),
    coalesce(good_lock_num::text, '<null>'), coalesce(bad_lock_num::text, '<null>'),
    coalesce(quantity_receive::text, '<null>'), coalesce(expect_pending_num::text, '<null>'),
    coalesce(product_onway::text, '<null>'), coalesce(available_inventory_box_qty::text, '<null>'),
    CASE WHEN stock_cost_total IS NULL THEN '<null>' ELSE trim(trailing '.' FROM trim(trailing '0' FROM stock_cost_total::text)) END
))
WHERE balance_hash IS NULL;

UPDATE stg.lingxing_fba_inventory_current
SET balance_hash = md5(concat_ws(E'\x1f',
    coalesce(afn_fulfillable_quantity::text, '<null>'), coalesce(reserved_fc_transfers::text, '<null>'),
    coalesce(reserved_fc_processing::text, '<null>'), coalesce(reserved_customerorders::text, '<null>'),
    coalesce(total_fulfillable_quantity::text, '<null>'), coalesce(afn_reserved_quantity::text, '<null>'),
    coalesce(afn_unsellable_quantity::text, '<null>'), coalesce(afn_inbound_working_quantity::text, '<null>'),
    coalesce(afn_inbound_shipped_quantity::text, '<null>'), coalesce(afn_inbound_receiving_quantity::text, '<null>'),
    coalesce(afn_erp_real_shipped_quantity::text, '<null>'), coalesce(afn_researching_quantity::text, '<null>'),
    CASE WHEN stock_cost_total IS NULL THEN '<null>' ELSE trim(trailing '.' FROM trim(trailing '0' FROM stock_cost_total::text)) END,
    CASE WHEN cost IS NULL THEN '<null>' ELSE trim(trailing '.' FROM trim(trailing '0' FROM cost::text)) END
))
WHERE balance_hash IS NULL;

UPDATE dwd.fact_local_inventory_current
SET balance_hash = md5(concat_ws(E'\x1f',
    coalesce(product_total::text, '<null>'), coalesce(product_valid_num::text, '<null>'),
    coalesce(expect_valid_num::text, '<null>'), coalesce(product_bad_num::text, '<null>'),
    coalesce(product_qc_num::text, '<null>'), coalesce(product_lock_num::text, '<null>'),
    coalesce(good_lock_num::text, '<null>'), coalesce(bad_lock_num::text, '<null>'),
    coalesce(quantity_receive::text, '<null>'), coalesce(expect_pending_num::text, '<null>'),
    coalesce(product_onway::text, '<null>'), coalesce(available_inventory_box_qty::text, '<null>'),
    CASE WHEN stock_cost_total IS NULL THEN '<null>' ELSE trim(trailing '.' FROM trim(trailing '0' FROM stock_cost_total::text)) END
))
WHERE balance_hash IS NULL;

UPDATE dwd.fact_fba_inventory_current
SET balance_hash = md5(concat_ws(E'\x1f',
    coalesce(afn_fulfillable_quantity::text, '<null>'), coalesce(reserved_fc_transfers::text, '<null>'),
    coalesce(reserved_fc_processing::text, '<null>'), coalesce(reserved_customerorders::text, '<null>'),
    coalesce(total_fulfillable_quantity::text, '<null>'), coalesce(afn_reserved_quantity::text, '<null>'),
    coalesce(afn_unsellable_quantity::text, '<null>'), coalesce(afn_inbound_working_quantity::text, '<null>'),
    coalesce(afn_inbound_shipped_quantity::text, '<null>'), coalesce(afn_inbound_receiving_quantity::text, '<null>'),
    coalesce(afn_erp_real_shipped_quantity::text, '<null>'), coalesce(afn_researching_quantity::text, '<null>'),
    CASE WHEN stock_cost_total IS NULL THEN '<null>' ELSE trim(trailing '.' FROM trim(trailing '0' FROM stock_cost_total::text)) END,
    CASE WHEN cost IS NULL THEN '<null>' ELSE trim(trailing '.' FROM trim(trailing '0' FROM cost::text)) END
))
WHERE balance_hash IS NULL;

ALTER TABLE stg.lingxing_local_inventory_current
    ALTER COLUMN balance_hash SET NOT NULL;
ALTER TABLE stg.lingxing_fba_inventory_current
    ALTER COLUMN balance_hash SET NOT NULL;
ALTER TABLE dwd.fact_local_inventory_current
    ALTER COLUMN balance_hash SET NOT NULL;
ALTER TABLE dwd.fact_fba_inventory_current
    ALTER COLUMN balance_hash SET NOT NULL;

COMMENT ON COLUMN dwd.fact_local_inventory_current.balance_hash IS
    '业务库存余额哈希；排除库龄、建议动作等易变分析字段';
COMMENT ON COLUMN dwd.fact_fba_inventory_current.balance_hash IS
    '业务库存余额哈希；排除库龄、建议动作等易变分析字段';

COMMIT;
