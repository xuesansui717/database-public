BEGIN;

-- Final phase after all production writers have stopped referencing these
-- columns.  DROP COLUMN is metadata-only; physical disk reclamation is handled
-- separately with an online table rewrite during a maintenance window.
ALTER TABLE stg.lingxing_fba_order_item
    DROP COLUMN source_payload;
ALTER TABLE stg.lingxing_fba_return
    DROP COLUMN source_payload;
ALTER TABLE stg.lingxing_sales_daily
    DROP COLUMN source_payload;

COMMIT;
