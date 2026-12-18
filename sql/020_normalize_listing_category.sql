-- 020_normalize_listing_category.sql
-- 将领星 seller_category 从 JSON 数组字符串规范化为可直接展示的分类名称。

BEGIN;

UPDATE mdm.channel_listing AS cl
SET category_name = CASE
        WHEN NULLIF(btrim(l.source_payload->>'seller_category'), '') IS NULL THEN NULL
        WHEN btrim(l.source_payload->>'seller_category') ~ '^\[.*\]$'
            THEN NULLIF(
                btrim((l.source_payload->>'seller_category')::jsonb->>0),
                ''
            )
        ELSE NULLIF(btrim(l.source_payload->>'seller_category'), '')
    END,
    updated_at = now()
FROM stg.lingxing_listing AS l
JOIN mdm.entity_xref AS sx
  ON sx.source_account_id = l.source_account_id
 AND sx.source_entity_type = 'store'
 AND sx.source_record_id = l.sid::text
 AND sx.is_current
WHERE cl.store_id = sx.entity_id
  AND cl.seller_sku = l.seller_sku
  AND cl.category_name IS DISTINCT FROM CASE
        WHEN NULLIF(btrim(l.source_payload->>'seller_category'), '') IS NULL THEN NULL
        WHEN btrim(l.source_payload->>'seller_category') ~ '^\[.*\]$'
            THEN NULLIF(
                btrim((l.source_payload->>'seller_category')::jsonb->>0),
                ''
            )
        ELSE NULLIF(btrim(l.source_payload->>'seller_category'), '')
      END;

COMMIT;
