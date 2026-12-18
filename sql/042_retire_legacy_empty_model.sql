BEGIN;

-- 001_init.sql created an early dimensional model before the platform settled
-- on stable internal MDM identifiers.  The objects below have never received
-- production data and are isolated from the active MDM/DWD pipeline.
--
-- Guard against accidental data loss: if any legacy table has gained rows,
-- stop the migration and require a fresh dependency/migration review.
DO $$
DECLARE
    target regclass;
    row_exists boolean;
BEGIN
    FOREACH target IN ARRAY ARRAY[
        'ods.lingxing_api_raw'::regclass,
        'dwd.dim_shop'::regclass,
        'dwd.dim_sku'::regclass,
        'dwd.fact_order'::regclass,
        'dwd.fact_order_item'::regclass,
        'dwd.fact_inventory_snapshot'::regclass,
        'dwd.fact_purchase_order'::regclass,
        'dwd.fact_purchase_order_item'::regclass,
        'dwd.fact_fee_detail'::regclass,
        'dwd.fact_sku_cost'::regclass,
        'dwd.dim_exchange_rate'::regclass,
        'dws.shop_day'::regclass,
        'dws.shop_sku_day'::regclass
    ]
    LOOP
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM %s LIMIT 1)', target)
            INTO row_exists;
        IF row_exists THEN
            RAISE EXCEPTION
                'Refusing to retire non-empty legacy table %', target;
        END IF;
    END LOOP;
END
$$;

-- This ADS view is the only reporting object on the retired model.  Metabase
-- has no cards or saved queries referencing it.
DROP VIEW ads.shop_daily_profit;

-- Drop children before parents and keep RESTRICT semantics.  Any unexpected
-- dependency therefore aborts the transaction instead of being cascaded.
DROP TABLE dws.shop_sku_day;
DROP TABLE dws.shop_day;

DROP TABLE dwd.fact_fee_detail;
DROP TABLE dwd.fact_sku_cost;
DROP TABLE dwd.fact_inventory_snapshot;
DROP TABLE dwd.fact_purchase_order_item;
DROP TABLE dwd.fact_purchase_order;
DROP TABLE dwd.fact_order_item;
DROP TABLE dwd.fact_order;
DROP TABLE dwd.dim_exchange_rate;
DROP TABLE dwd.dim_sku;
DROP TABLE dwd.dim_shop;

DROP TABLE ods.lingxing_api_raw;

-- These namespaces were abandoned before any objects were created.  RESTRICT
-- is intentional so a later object cannot be removed implicitly.
DROP SCHEMA core RESTRICT;
DROP SCHEMA raw RESTRICT;
DROP SCHEMA serving RESTRICT;

COMMIT;
