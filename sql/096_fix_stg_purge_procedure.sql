-- 修正 meta.purge_stg_resource() 无法执行的问题（2026-11-12）
--
-- 现象：迁移 095 里的过程一调用就报
--   ERROR: cannot commit while a subtransaction is active
--   CONTEXT: PL/pgSQL function meta.purge_stg_resource(text,integer,numeric) line 43 at COMMIT
-- 原因：PL/pgSQL 中**带 EXCEPTION 分支的块整体运行在一个子事务里**，子事务内禁止 COMMIT。
-- 095 的过程体为了写失败日志加了 `EXCEPTION WHEN OTHERS`，导致循环里的分批 COMMIT 全部非法。
-- psql 与 psycopg 都一样失败，与客户端无关。
--
-- 处理（保持 095 不可修改，按 AGENTS §10 向前追加）：
--   1) 用 CREATE OR REPLACE 重建过程，去掉 EXCEPTION 块 —— 与已在生产跑了多轮的
--      `meta.purge_ods_resource()`（082）结构保持一致；
--   2) 每批提交前顺带更新 stg_retention_log 的进度，异常时进度不丢；
--   3) 失败日志改由调用方写（见 scripts/purge_storage.py）：
--      异常发生后把该资源状态 running 的行置为 failed 并记录 detail。
--   4) 补一个巡检视图 ads.stg_purge_storage_health，方便看最近清理是否成功。
BEGIN;

CREATE OR REPLACE PROCEDURE meta.purge_stg_resource(
    p_resource_code text,
    p_batch_rows integer DEFAULT 20000,
    p_pause_seconds numeric DEFAULT 0.5
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_table text;
    v_column text;
    v_cutoff timestamptz;
    v_deleted bigint := 0;
    v_batch_deleted bigint;
    v_batches integer := 0;
    v_log_id bigint;
BEGIN
    -- 注意：本过程体不得加 EXCEPTION 分支，否则子事务会让下面的 COMMIT 非法。
    SELECT stg_table, quote_ident(date_column), now() - (retention_days || ' days')::interval
      INTO v_table, v_column, v_cutoff
      FROM meta.stg_resource_retention
     WHERE resource_code = p_resource_code
       AND active;
    IF v_table IS NULL THEN
        RAISE EXCEPTION 'STG 资源 % 未配置保留策略或已停用', p_resource_code;
    END IF;
    IF to_regclass(v_table) IS NULL THEN
        RAISE EXCEPTION 'STG 资源 % 对应的表 % 不存在', p_resource_code, v_table;
    END IF;

    INSERT INTO meta.stg_retention_log (resource_code, stg_table, cutoff, started_at)
    VALUES (p_resource_code, v_table, v_cutoff, now())
    RETURNING log_id INTO v_log_id;
    COMMIT;

    LOOP
        EXECUTE format(
            'WITH candidates AS (
                 SELECT ctid FROM %s
                  WHERE %s < $1
                  ORDER BY %s
                  LIMIT $2
                  FOR UPDATE SKIP LOCKED
             )
             DELETE FROM %s t USING candidates c WHERE t.ctid = c.ctid',
            v_table, v_column, v_column, v_table
        ) USING v_cutoff, p_batch_rows;
        GET DIAGNOSTICS v_batch_deleted = ROW_COUNT;
        EXIT WHEN v_batch_deleted = 0;
        v_deleted := v_deleted + v_batch_deleted;
        v_batches := v_batches + 1;
        -- 每批提交前落进度，异常中断时也能看到已删了多少。
        UPDATE meta.stg_retention_log
           SET rows_deleted = v_deleted,
               batches = v_batches
         WHERE log_id = v_log_id;
        COMMIT;
        PERFORM pg_sleep(p_pause_seconds);
    END LOOP;

    UPDATE meta.stg_retention_log
       SET rows_deleted = v_deleted,
           batches = v_batches,
           finished_at = now(),
           status = 'success'
     WHERE log_id = v_log_id;
    COMMIT;
END;
$$;

COMMENT ON PROCEDURE meta.purge_stg_resource(text, integer, numeric) IS
    '分批删除STG叶子事实表的超期行；每批独立提交并记录进度；过程体禁止加EXCEPTION分支；失败由调用方置failed';

-- 清理健康视图：最近一次清理结果 + 是否卡在 running（供 BI/巡检直接看）。
CREATE OR REPLACE VIEW ads.stg_purge_storage_health AS
WITH latest AS (
    SELECT DISTINCT ON (resource_code)
           resource_code, stg_table, cutoff, rows_deleted, batches,
           started_at, finished_at, status, detail
      FROM meta.stg_retention_log
     ORDER BY resource_code, log_id DESC
)
SELECT
    l.resource_code,
    l.stg_table,
    l.status                       AS last_status,
    l.rows_deleted                 AS last_rows_deleted,
    l.batches                      AS last_batches,
    l.started_at                   AS last_started_at,
    l.finished_at                  AS last_finished_at,
    round(extract(epoch FROM l.finished_at - l.started_at) / 60.0, 1) AS last_minutes,
    l.detail,
    r.retention_days,
    r.date_column,
    r.active,
    CASE
        WHEN l.status = 'running'
             AND l.started_at > now() - interval '6 hours' THEN 'running'
        WHEN l.status = 'running' THEN 'stuck'
        WHEN l.status = 'failed'  THEN 'failed'
        WHEN l.finished_at IS NULL THEN 'never'
        ELSE 'ok'
    END AS health
FROM latest l
JOIN meta.stg_resource_retention r USING (resource_code)
ORDER BY l.resource_code;

COMMENT ON VIEW ads.stg_purge_storage_health IS
    'STG 事实清理健康：每资源最近一次清理的状态/行数/耗时；stuck 表示 running 超过6小时';

GRANT SELECT ON ads.stg_purge_storage_health TO ro_metabase;

COMMIT;
