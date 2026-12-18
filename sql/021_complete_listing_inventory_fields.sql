-- 021_complete_listing_inventory_fields.sql
-- 补齐 Listing 的 FBM/FBA 不可售/在途库存，并回填当前全量数据。

BEGIN;

ALTER TABLE mdm.channel_listing
    ADD COLUMN IF NOT EXISTS fbm_available_qty integer,
    ADD COLUMN IF NOT EXISTS fba_unsellable_qty integer,
    ADD COLUMN IF NOT EXISTS fba_inbound_qty integer;

ALTER TABLE dws.listing_daily_snapshot
    ADD COLUMN IF NOT EXISTS fbm_available_qty integer;

COMMENT ON COLUMN mdm.channel_listing.fbm_available_qty IS 'FBM 可售库存，来源 Listing.quantity';
COMMENT ON COLUMN mdm.channel_listing.fba_unsellable_qty IS 'FBA 不可售库存';
COMMENT ON COLUMN mdm.channel_listing.fba_inbound_qty IS 'FBA 在途库存：shipped + working + receiving';
COMMENT ON COLUMN dws.listing_daily_snapshot.fbm_available_qty IS 'FBM 可售库存（快照时点）';

UPDATE mdm.channel_listing AS cl
SET fbm_available_qty = NULLIF(l.source_payload->>'quantity', '')::integer,
    fba_unsellable_qty = NULLIF(l.source_payload->>'afn_unsellable_quantity', '')::integer,
    fba_inbound_qty =
        COALESCE(NULLIF(l.source_payload->>'afn_inbound_shipped_quantity', '')::integer, 0)
      + COALESCE(NULLIF(l.source_payload->>'afn_inbound_working_quantity', '')::integer, 0)
      + COALESCE(NULLIF(l.source_payload->>'afn_inbound_receiving_quantity', '')::integer, 0),
    category_name = COALESCE(
        NULLIF(NULLIF(btrim(l.source_payload->'seller_category_new'->>0), ''), '[]'),
        CASE
            WHEN NULLIF(btrim(l.source_payload->>'seller_category'), '') IS NULL THEN NULL
            WHEN btrim(l.source_payload->>'seller_category') ~ '^\[.*\]$'
                THEN NULLIF(
                    NULLIF(
                        btrim((l.source_payload->>'seller_category')::jsonb->>0),
                        ''
                    ),
                    '[]'
                )
            ELSE NULLIF(btrim(l.source_payload->>'seller_category'), '')
        END
    ),
    updated_at = now()
FROM stg.lingxing_listing AS l
JOIN mdm.entity_xref AS sx
  ON sx.source_account_id = l.source_account_id
 AND sx.source_entity_type = 'store'
 AND sx.source_record_id = l.sid::text
 AND sx.is_current
WHERE cl.store_id = sx.entity_id
  AND cl.seller_sku = l.seller_sku;

COMMIT;
