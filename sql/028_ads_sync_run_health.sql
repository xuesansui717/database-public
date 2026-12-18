BEGIN;

CREATE OR REPLACE VIEW ads.sync_run_health AS
SELECT
    sync_run_id,
    job_code,
    status,
    started_at,
    finished_at,
    rows_read,
    rows_inserted,
    rows_updated,
    rows_skipped,
    rows_failed,
    request_count,
    error_message
FROM meta.sync_run;

COMMENT ON VIEW ads.sync_run_health
IS 'BI同步健康只读数据产品；仅暴露任务状态、耗时、行数与错误摘要';

GRANT SELECT ON ads.sync_run_health TO ro_metabase;
GRANT SELECT ON ads.sync_run_health TO ro_ai;

COMMIT;
