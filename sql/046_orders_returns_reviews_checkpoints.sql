BEGIN;

-- Register the guarded rollout plan. Runtime activation remains controlled by
-- EnvironmentFile flags so the existing fixed windows are the instant rollback.
UPDATE meta.sync_job
SET settings = settings || jsonb_build_object(
        'checkpoint_table', 'meta.sync_job_partition',
        'checkpoint_rollout', 'shadow',
        'checkpoint_lookback_days', 2,
        'incremental_date_type', 2,
        'weekly_reconciliation_days', 30,
        'weekly_reconciliation_date_type', 1
    ),
    updated_at = now()
WHERE job_code = 'lingxing_fba_order_item';

UPDATE meta.sync_job
SET settings = settings || jsonb_build_object(
        'checkpoint_table', 'meta.sync_job_partition',
        'checkpoint_rollout', 'shadow',
        'checkpoint_lookback_days', 2,
        'incremental_date_type', 2,
        'weekly_reconciliation_days', 30,
        'weekly_reconciliation_date_type', 1
    ),
    updated_at = now()
WHERE job_code = 'lingxing_fba_return';

UPDATE meta.sync_job
SET settings = settings || jsonb_build_object(
        'checkpoint_table', 'meta.sync_job_partition',
        'checkpoint_rollout', 'shadow',
        'checkpoint_lookback_days', 2,
        'incremental_date_field', 'last_update_time',
        'monthly_reconciliation_days', 90,
        'reconciliation_date_field', 'review_time'
    ),
    updated_at = now()
WHERE job_code = 'lingxing_product_review';

UPDATE meta.source_resource
SET settings = settings || jsonb_build_object(
        'checkpoint_supported', true,
        'checkpoint_lookback_days', 2,
        'checkpoint_rollout', 'shadow'
    ),
    updated_at = now()
WHERE resource_code IN ('fba_order_item', 'fba_return', 'product_review');

COMMIT;
