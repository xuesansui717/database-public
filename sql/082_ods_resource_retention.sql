-- ODS 分资源保留策略：配置表 + 分批清理函数（2026-10-29 设计 v1 第一版）。
-- 只创建对象，不自动执行删除；删除由 data_platform.py maintenance 分资源手动触发。
BEGIN;

CREATE TABLE IF NOT EXISTS meta.ods_resource_retention (
    resource_code text PRIMARY KEY,
    retention_days integer NOT NULL CHECK (retention_days > 0),
    category text NOT NULL CHECK (category IN ('long_fact', 'periodic_fact', 'current_state', 'config')),
    note text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE meta.ods_resource_retention IS
    'ODS 原始层各资源保留天数；删除只作用于超过保留期且不被 STG current 引用的 raw 行';
COMMENT ON COLUMN meta.ods_resource_retention.category IS
    'long_fact=长期事实 periodic_fact=周期事实(原子层已汇总) current_state=当前态快照 config=微量配置';

-- 保留天数口径见 docs/ODS与库存容量治理设计-v1.md §1 第二层。
INSERT INTO meta.ods_resource_retention (resource_code, retention_days, category, note) VALUES
    ('fba_order_item',      400, 'long_fact',     '订单回溯365天+余量'),
    ('fba_return',          400, 'long_fact',     '退货回溯365天+余量'),
    ('product_review',      400, 'long_fact',     'Review 全量历史'),
    ('voice_of_buyer',      400, 'long_fact',     'VOC 回溯窗口'),
    ('purchase_order',      400, 'long_fact',     '采购链对账'),
    ('purchase_plan',       400, 'long_fact',     '采购链对账'),
    ('purchase_receipt',    400, 'long_fact',     '采购链对账'),
    ('purchase_qc',         400, 'long_fact',     '采购链对账'),
    ('purchase_return',     400, 'long_fact',     '采购链对账'),
    ('inbound_order',       400, 'long_fact',     '入库链对账'),
    ('inbound_shipment',    400, 'long_fact',     '入库链对账'),
    ('fba_shipment',        400, 'long_fact',     'FBA货件对账'),
    ('shipment',            400, 'long_fact',     '货代发货单'),
    ('ad_product_daily',     95, 'periodic_fact', '广告原子层30天口径+90天对账'),
    ('ad_campaign_daily',    95, 'periodic_fact', '同上'),
    ('sales_daily',          95, 'periodic_fact', '销量日事实已在dws'),
    ('sales_traffic_parent', 95, 'periodic_fact', '父ASIN流量日事实'),
    ('local_inventory',      60, 'current_state', '当前态在STG/DWD current；伪版本重灾区'),
    ('fba_inventory',        60, 'current_state', '同上'),
    ('listing',              60, 'current_state', '当前态在STG/DWD current'),
    ('product',              60, 'current_state', '当前态在STG/DWD current'),
    ('spu',                  60, 'current_state', '当前态在STG/DWD current'),
    ('ad_campaign',          60, 'current_state', '当前态在STG current'),
    ('ad_group',             60, 'current_state', '当前态在STG current'),
    ('store',              3650, 'config',        '体积极小不值得删'),
    ('account',            3650, 'config',        '体积极小不值得删'),
    ('supplier',           3650, 'config',        '体积极小不值得删'),
    ('ad_account',         3650, 'config',        '体积极小不值得删')
ON CONFLICT (resource_code) DO UPDATE SET
    retention_days = EXCLUDED.retention_days,
    category = EXCLUDED.category,
    note = EXCLUDED.note,
    updated_at = now();

-- 清理审计日志（幂等创建；与 038 的治理日志分开，专记 ODS 删除）。
CREATE TABLE IF NOT EXISTS meta.ods_retention_log (
    log_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    resource_code text NOT NULL,
    cutoff timestamptz NOT NULL,
    rows_deleted bigint NOT NULL,
    batches integer NOT NULL,
    started_at timestamptz NOT NULL,
    finished_at timestamptz,
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'success', 'failed')),
    detail text
);

-- STG/DWD current 表引用的最新 raw 版本必须保留；各 current 表统一 raw_id 列名。
-- 注意 stg.lingxing_listing/lingxing_product/lingxing_spu 是全量快照表（每账户全行），
-- 它们的 raw_id 指向每行最近一次 payload，同样只保留被引用的最新版本。
-- 新增 current/快照表时在此函数中补一行，防止误删仍被引用的 raw。
CREATE OR REPLACE FUNCTION meta.ods_raw_still_referenced(p_raw_id bigint)
RETURNS boolean
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
    SELECT EXISTS (SELECT 1 FROM stg.lingxing_local_inventory_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_inventory_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_listing s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_product s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_spu s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_campaign_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_group_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_local_inventory_current d WHERE d.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM dwd.fact_fba_inventory_current d WHERE d.raw_id = p_raw_id);
$$;

-- 分批删除一个资源超期的 raw 行（每批 max_rows，批间暂停避免 I/O 打满）。
-- 返回总删除行数。失败抛错，由调用方记 ods_retention_log。
CREATE OR REPLACE PROCEDURE meta.purge_ods_resource(
    p_resource_code text,
    p_batch_rows integer DEFAULT 50000,
    p_pause_seconds numeric DEFAULT 1.0
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_cutoff timestamptz;
    v_deleted bigint := 0;
    v_batch_deleted bigint;
    v_batches integer := 0;
    v_log_id bigint;
BEGIN
    SELECT now() - (retention_days || ' days')::interval
      INTO v_cutoff
      FROM meta.ods_resource_retention
     WHERE resource_code = p_resource_code;
    IF v_cutoff IS NULL THEN
        RAISE EXCEPTION 'resource % 未配置保留策略', p_resource_code;
    END IF;

    INSERT INTO meta.ods_retention_log (resource_code, cutoff, rows_deleted, batches, started_at)
    VALUES (p_resource_code, v_cutoff, 0, 0, now())
    RETURNING log_id INTO v_log_id;

    LOOP
        WITH candidates AS (
            SELECT raw_id
            FROM ods.source_api_raw
            WHERE resource_code = p_resource_code
              AND ingested_at < v_cutoff
              AND NOT meta.ods_raw_still_referenced(raw_id)
            ORDER BY raw_id
            LIMIT p_batch_rows
            FOR UPDATE SKIP LOCKED
        )
        DELETE FROM ods.source_api_raw r
         USING candidates c
         WHERE r.raw_id = c.raw_id;
        GET DIAGNOSTICS v_batch_deleted = ROW_COUNT;
        EXIT WHEN v_batch_deleted = 0;
        v_deleted := v_deleted + v_batch_deleted;
        v_batches := v_batches + 1;
        COMMIT;
        PERFORM pg_sleep(p_pause_seconds);
    END LOOP;

    UPDATE meta.ods_retention_log
       SET rows_deleted = v_deleted,
           batches = v_batches,
           finished_at = now(),
           status = 'success'
     WHERE log_id = v_log_id;
END;
$$;

COMMENT ON PROCEDURE meta.purge_ods_resource(text, integer, numeric) IS
    '分批删除ODS超期raw行；跳过仍被STG/DWD current引用的raw_id；每批独立提交';

COMMIT;
