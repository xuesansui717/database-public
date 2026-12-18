-- 035_adjust_returns_sync_schedule.sql
-- 根据全年实测数量降低日常重复拉取频率：
-- 订单近14日约9.7万行，退货近7日约2.6万行，不适合小时级重复扫描。

BEGIN;

UPDATE meta.sync_job
SET schedule_expression = 'daily 07:00 Asia/Shanghai',
    settings = settings || '{"frequency":"daily","lookback_days":14}'::jsonb,
    updated_at = now()
WHERE job_code = 'lingxing_fba_order_item';

UPDATE meta.sync_job
SET schedule_expression = 'daily 07:45 Asia/Shanghai',
    settings = settings || '{"frequency":"daily","update_lookback_days":7}'::jsonb,
    updated_at = now()
WHERE job_code = 'lingxing_fba_return';

COMMIT;
