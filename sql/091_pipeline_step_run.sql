-- 091_pipeline_step_run.sql
-- 目的：把夜间串行流水线的「每一班 / 每一步」落库，替代只存在 journald 的步级耗时。
-- 背景：2026-11-05 运维盘点发现 21 步的耗时、失败与跳过原因只写在 journald
--      （31 天轮转），无法做趋势与回归分析；10-31~11-02 一次发布缺文件导致
--      5 班 × 20~21 步全量秒失败，事后只能翻日志逐条人工统计。
-- 口径：只新增对象，不改动 meta.sync_run（任务级事实保持原样）。

BEGIN;

CREATE TABLE IF NOT EXISTS meta.pipeline_run (
    pipeline_run_id bigserial PRIMARY KEY,
    pipeline_code text NOT NULL,
    status text NOT NULL DEFAULT 'running',
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    total_steps integer NOT NULL DEFAULT 0,
    success_steps integer NOT NULL DEFAULT 0,
    failed_steps integer NOT NULL DEFAULT 0,
    aborted boolean NOT NULL DEFAULT false,
    hostname text,
    release_name text,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT pipeline_run_status_check
        CHECK (status IN ('running', 'success', 'failed', 'aborted'))
);

COMMENT ON TABLE meta.pipeline_run IS
    '夜间串行流水线一次执行的汇总；一个 cron 班次一行，供审计单班时长与失败规模';
COMMENT ON COLUMN meta.pipeline_run.pipeline_code IS '流水线代码，当前固定 company-data-nightly';
COMMENT ON COLUMN meta.pipeline_run.aborted IS '是否被断路器或整班时间预算提前中止';
COMMENT ON COLUMN meta.pipeline_run.release_name IS '执行时 current 软链指向的发布目录名';

CREATE INDEX IF NOT EXISTS idx_pipeline_run_started_at
    ON meta.pipeline_run (started_at DESC);
CREATE INDEX IF NOT EXISTS idx_pipeline_run_code_status
    ON meta.pipeline_run (pipeline_code, status);

CREATE TABLE IF NOT EXISTS meta.pipeline_step_run (
    pipeline_step_run_id bigserial PRIMARY KEY,
    pipeline_run_id bigint NOT NULL
        REFERENCES meta.pipeline_run (pipeline_run_id) ON DELETE CASCADE,
    step_index integer NOT NULL,
    step_name text NOT NULL,
    command text NOT NULL,
    status text NOT NULL,
    exit_code integer,
    elapsed_seconds numeric(12, 1),
    attempt integer NOT NULL DEFAULT 1,
    timeout_seconds integer,
    message text,
    started_at timestamptz NOT NULL,
    finished_at timestamptz,
    CONSTRAINT pipeline_step_run_status_check
        CHECK (status IN ('success', 'failed', 'timeout', 'skipped', 'paused', 'aborted'))
);

COMMENT ON TABLE meta.pipeline_step_run IS
    '夜间流水线的单步执行结果：状态、耗时、退出码、超时上限与中文说明';
COMMENT ON COLUMN meta.pipeline_step_run.step_index IS '该班次内的步骤序号（1 起）';
COMMENT ON COLUMN meta.pipeline_step_run.attempt IS '流水线内自动重试后的最终尝试序号';
COMMENT ON COLUMN meta.pipeline_step_run.message IS '跳过/暂停原因或失败日志尾部';

CREATE INDEX IF NOT EXISTS idx_pipeline_step_run_run
    ON meta.pipeline_step_run (pipeline_run_id, step_index);
CREATE INDEX IF NOT EXISTS idx_pipeline_step_run_name_started
    ON meta.pipeline_step_run (step_name, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_pipeline_step_run_status
    ON meta.pipeline_step_run (status, started_at DESC);

-- BI 只读视图：每步最近 14 天的耗时分布与失败数，可直接做同步健康看板。
CREATE OR REPLACE VIEW ads.sync_pipeline_step_health AS
SELECT
    step_name,
    count(*) AS runs,
    count(*) FILTER (WHERE status = 'success') AS success_runs,
    count(*) FILTER (WHERE status IN ('failed', 'timeout')) AS failed_runs,
    count(*) FILTER (WHERE status IN ('skipped', 'paused')) AS skipped_runs,
    count(*) FILTER (WHERE status = 'aborted') AS aborted_runs,
    round(avg(elapsed_seconds) FILTER (WHERE status = 'success') / 60.0, 1)
        AS avg_minutes,
    round(max(elapsed_seconds) / 60.0, 1) AS max_minutes,
    max(started_at) AS last_started_at,
    max(finished_at) FILTER (WHERE status = 'success') AS last_success_at
FROM meta.pipeline_step_run
WHERE started_at > now() - interval '14 days'
GROUP BY step_name;

COMMENT ON VIEW ads.sync_pipeline_step_health IS
    'BI同步健康只读数据产品；夜间流水线每步近14天的耗时、失败与跳过分布';

GRANT SELECT ON ads.sync_pipeline_step_health TO ro_metabase;
GRANT SELECT ON ads.sync_pipeline_step_health TO ro_ai;

COMMIT;
