-- 063_backfill_fba_listing_mapping.sql
-- FBA 库存数据优先按店铺+MSKU/FNSKU/ASIN关联 Listing，修复 SKU 为空或旧编码时的产品映射。

BEGIN;

WITH candidates AS (
    SELECT
        f.fba_inventory_id,
        cl.channel_listing_id,
        cl.product_sku_id
    FROM dwd.fact_fba_inventory_current f
    JOIN mdm.entity_xref sx
      ON sx.source_account_id=f.source_account_id
     AND sx.source_entity_type='store'
     AND sx.source_record_id=f.sid::text
     AND sx.is_current
    JOIN LATERAL (
        SELECT cl.channel_listing_id, cl.product_sku_id
        FROM mdm.channel_listing cl
        WHERE cl.store_id=sx.entity_id
          AND (
              cl.seller_sku=f.msku
              OR (NULLIF(f.fnsku, '') IS NOT NULL AND cl.fnsku=f.fnsku)
              OR (NULLIF(f.asin, '') IS NOT NULL AND cl.asin=f.asin)
          )
          AND cl.product_sku_id IS NOT NULL
        ORDER BY
            CASE
                WHEN cl.seller_sku=f.msku THEN 1
                WHEN NULLIF(f.fnsku, '') IS NOT NULL AND cl.fnsku=f.fnsku THEN 2
                WHEN NULLIF(f.asin, '') IS NOT NULL AND cl.asin=f.asin THEN 3
                ELSE 4
            END,
            cl.updated_at DESC NULLS LAST,
            cl.channel_listing_id
        LIMIT 1
    ) cl ON true
    WHERE f.product_sku_id IS NULL
)
UPDATE dwd.fact_fba_inventory_current f
SET channel_listing_id=COALESCE(f.channel_listing_id,c.channel_listing_id),
    product_sku_id=c.product_sku_id
FROM candidates c
WHERE f.fba_inventory_id=c.fba_inventory_id
  AND f.product_sku_id IS NULL;

COMMIT;
