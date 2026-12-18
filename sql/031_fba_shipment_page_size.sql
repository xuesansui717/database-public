-- 031_fba_shipment_page_size.sql
-- FBA货件包含多层商品/追踪号，1000条大页会形成超大事务；固定为100条/页。

BEGIN;

UPDATE meta.sync_job
SET settings = jsonb_set(settings, '{page_size}', '100'::jsonb, true),
    updated_at = now()
WHERE job_code = 'lingxing_fba_shipment';

UPDATE meta.source_resource
SET settings = settings || '{"page_size":100}'::jsonb,
    updated_at = now()
WHERE resource_code = 'fba_shipment'
  AND source_system_id = (
      SELECT source_system_id
      FROM meta.source_system
      WHERE source_code = 'lingxing'
  );

COMMIT;
