-- STG 事实层保留期与分批清理（2026-11-12）
--
-- 背景：082 的 ODS 保留策略收益被外键拦住——指向 `ods.source_api_raw` 的 50 个 FK
-- 全部是 NO ACTION，而 DWD/DWS 的永久事实把 ODS 钉住了（2026-11-12 抽样实测：
-- fba_order_item 100%、local_inventory 100%、fba_return 99.9%、fba_inventory 98.9%、
-- sales_daily 86.4%、ad_product_daily 80.7%）。同时 STG 事实层此前**没有任何保留期**，
-- 单独占 13~14 GB 并持续增长（其中旧的手工任务 stg.lingxing_product_performance
-- 已停写 2 个多月仍占 710 MB）。
--
-- 本迁移只处理"删了确实安全"的 7 张叶子 STG 事实表，安全性证据（均在 2026-11-12 实测）：
--   1) DWD/DWS 刷新一律按业务日期窗口 upsert，不回扫全历史
--      （例：sync_lingxing_sales.py 的 INSERT ... WHERE sales_date BETWEEN %s AND %s），
--      因此删除窗口外的 STG 行不会影响已落库的 DWD/DWS 事实；
--   2) 这 7 张表都是叶子表：没有任何表 FK 引用它们（有子表的父表
--      fba_shipment / purchase_order / purchase_receipt / inbound_shipment /
--      inbound_order / purchase_return 本次不动）；
--   3) 唯一读取 90 天以上 STG 历史的下游是 publish_business_data 与
--      publish_parent_asin_operations_daily，窗口固定 90 天（max_date - 89），
--      本迁移统一取 95 天保留，留 5 天余量。
--
-- 明确不做：
--   * 不删 ODS。ODS 删除仍走 082 的 `meta.purge_ods_resource()`，收益受 FK 限制，
--     要真正止血需另行决策把 DWD/DWS 的 raw_id 外键改为允许悬空（未在本迁移内）。
--   * 不执行 VACUUM FULL（RDS 2核4GB/100GB 配额禁止）。删除只把空间还给表内可复用区，
--     库体积不一定立即下降，但后续增长会复用这些空间。
--
-- 维护要求：新增 STG 事实表或调整保留天数，只改 `meta.stg_resource_retention` 的配置行，
-- 不新增迁移；新增清理对象必须确认它是叶子表（或把子表也纳入配置并先删子表）。
BEGIN;

CREATE TABLE IF NOT EXISTS meta.stg_resource_retention (
    resource_code text PRIMARY KEY,
    stg_table text NOT NULL,
    date_column text NOT NULL,
    retention_days integer NOT NULL CHECK (retention_days > 0),
    active boolean NOT NULL DEFAULT true,
    note text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE meta.stg_resource_retention IS
    'STG 事实表保留天数与用于判定的业务日期列；只对叶子事实表生效，清理前请确认无子表引用';
COMMENT ON COLUMN meta.stg_resource_retention.date_column IS
    '业务日期列（不是 first_seen_at/last_seen_at 这类同步时间），决定哪些行算超期';
COMMENT ON COLUMN meta.stg_resource_retention.active IS
    'false 可临时停掉某资源的清理，不删除配置行';

INSERT INTO meta.stg_resource_retention
    (resource_code, stg_table, date_column, retention_days, note)
VALUES
    ('ad_product_daily', 'stg.lingxing_ad_product_daily', 'report_date', 95,
     '广告商品日报明细；DWD 已落原子事实，90天对账+5天余量'),
    ('ad_campaign_daily', 'stg.lingxing_ad_campaign_daily', 'report_date', 95,
     '广告活动日报；同上'),
    ('sales_daily', 'stg.lingxing_sales_daily', 'sales_date', 95,
     '销量日报；DWS/MSKU 日汇总已独立落库'),
    ('sales_traffic_parent', 'stg.lingxing_sales_traffic_parent', 'report_date', 95,
     '父ASIN销售与流量；业务报告窗口90天'),
    ('product_performance', 'stg.lingxing_product_performance', 'performance_date', 95,
     '旧手工任务，已由 sales_traffic_parent 替代；仍被 publish_business_data 以90天窗口读取'),
    ('fba_order_item', 'stg.lingxing_fba_order_item', 'purchase_at', 95,
     'FBA订单明细；DWD 事实保留全部历史，STG 仅作幂等暂存'),
    ('fba_return', 'stg.lingxing_fba_return', 'return_at', 95,
     'FBA退货明细；同上')
ON CONFLICT (resource_code) DO UPDATE SET
    stg_table = EXCLUDED.stg_table,
    date_column = EXCLUDED.date_column,
    retention_days = EXCLUDED.retention_days,
    note = EXCLUDED.note,
    updated_at = now();

-- 清理审计日志（结构对齐 meta.ods_retention_log，便于同一张报表汇总）
CREATE TABLE IF NOT EXISTS meta.stg_retention_log (
    log_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    resource_code text NOT NULL,
    stg_table text NOT NULL,
    cutoff timestamptz NOT NULL,
    rows_deleted bigint NOT NULL DEFAULT 0,
    batches integer NOT NULL DEFAULT 0,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'success', 'failed')),
    detail text
);

COMMENT ON TABLE meta.stg_retention_log IS
    'STG 事实清理审计：每个资源一次记录，含 cutoff 与删除行数；失败由调用方写 detail';

-- 分批删除一个 STG 资源的超期行。每批独立提交，批间暂停避免把 RDS I/O 打满。
-- 必须在 autocommit 会话中 CALL（过程体内部有 COMMIT）。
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
EXCEPTION
    WHEN OTHERS THEN
        -- 记录失败并让调用方看到错误；日志本身尽力而为，不掩盖原始异常。
        BEGIN
            UPDATE meta.stg_retention_log
               SET finished_at = now(),
                   status = 'failed',
                   detail = left(SQLERRM, 500)
             WHERE log_id = v_log_id;
            COMMIT;
        EXCEPTION
            WHEN OTHERS THEN NULL;
        END;
        RAISE;
END;
$$;

COMMENT ON PROCEDURE meta.purge_stg_resource(text, integer, numeric) IS
    '分批删除STG叶子事实表的超期行；只在 autocommit 会话中CALL；每批独立提交并写 stg_retention_log';

-- 运营可直接查清理台账与配置（只读，不含业务明细）
GRANT SELECT ON meta.stg_resource_retention TO ro_metabase;
GRANT SELECT ON meta.stg_retention_log TO ro_metabase;

COMMIT;
