BEGIN;

UPDATE meta.data_exception
SET exception_code = 'listing_local_sku_missing',
    message = 'Listing 缺少领星产品管理 local_sku 配对',
    fingerprint = md5(
        'listing_local_sku_missing:' || source_account_id::text || ':' || source_record_id
    ),
    updated_at = now()
WHERE exception_code = 'listing_product_unmapped'
  AND NULLIF(trim(details ->> 'local_sku'), '') IS NULL;

UPDATE meta.data_exception
SET exception_code = 'listing_product_outside_sample',
    severity = 'info',
    status = 'ignored',
    message = 'Listing.local_sku 不在本次受控产品样本中，完成产品全量同步后再判断',
    resolved_at = now(),
    updated_at = now()
WHERE exception_code = 'listing_product_unmapped'
  AND NULLIF(trim(details ->> 'local_sku'), '') IS NOT NULL;

CREATE OR REPLACE VIEW ads.catalog_mapping_exception AS
SELECT
    data_exception_id,
    severity,
    status,
    resource_code,
    source_record_id,
    message,
    details,
    first_seen_at,
    last_seen_at,
    exception_code
FROM meta.data_exception
WHERE exception_code IN ('listing_local_sku_missing', 'listing_product_unmapped')
  AND status IN ('open', 'assigned');

COMMIT;
