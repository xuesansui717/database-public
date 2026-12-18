BEGIN;

-- Compatibility phase for removing STG JSON that duplicates ODS payload.
-- Existing writers may continue to send source_payload, while the new writers
-- can omit it.  ODS remains the authoritative immutable raw record referenced
-- by raw_id.
ALTER TABLE stg.lingxing_fba_order_item
    ALTER COLUMN source_payload DROP NOT NULL;
ALTER TABLE stg.lingxing_fba_return
    ALTER COLUMN source_payload DROP NOT NULL;
ALTER TABLE stg.lingxing_sales_daily
    ALTER COLUMN source_payload DROP NOT NULL;

COMMENT ON COLUMN stg.lingxing_fba_order_item.source_payload IS
    'Deprecated compatibility column; authoritative raw JSON is ods.source_api_raw.payload via raw_id';
COMMENT ON COLUMN stg.lingxing_fba_return.source_payload IS
    'Deprecated compatibility column; authoritative raw JSON is ods.source_api_raw.payload via raw_id';
COMMENT ON COLUMN stg.lingxing_sales_daily.source_payload IS
    'Deprecated compatibility column; authoritative raw JSON is ods.source_api_raw.payload via raw_id';

COMMIT;
