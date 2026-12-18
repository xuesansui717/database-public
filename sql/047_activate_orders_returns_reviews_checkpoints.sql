BEGIN;

UPDATE meta.sync_job
SET settings = settings || jsonb_build_object(
        'checkpoint_rollout', 'enabled',
        'checkpoint_enabled', true,
        'activated_at', now()
    ),
    updated_at = now()
WHERE job_code IN (
    'lingxing_fba_order_item',
    'lingxing_fba_return',
    'lingxing_product_review'
);

UPDATE meta.source_resource
SET settings = settings || jsonb_build_object(
        'checkpoint_rollout', 'enabled',
        'checkpoint_enabled', true
    ),
    updated_at = now()
WHERE resource_code IN ('fba_order_item', 'fba_return', 'product_review');

COMMIT;
