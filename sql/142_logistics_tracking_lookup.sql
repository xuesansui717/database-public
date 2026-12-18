-- 142_logistics_tracking_lookup.sql
--
-- 物流跟踪多维表（YOUR4a5d4b0071f1a86be7232fe / tblffc2209e312b5）的结构化三字段
-- （物流商 / 渠道类型 / 派送方式）落成一张查询表，供 FBA发货飞书表
-- 自动判定「物流方式」。判定规则见 scripts/sync_logistics_tracking.py 的 classify()。
--
-- 只做对象创建与授权，不写任何业务数据；数据由
-- `data_platform.py sync-logistics-tracking` 全量 upsert。

BEGIN;

CREATE TABLE IF NOT EXISTS meta.logistics_tracking_lookup (
    fba_number     text PRIMARY KEY,
    carrier        text NOT NULL DEFAULT '',
    channel_type   text NOT NULL DEFAULT '',
    delivery_mode  text NOT NULL DEFAULT '',
    method         text NOT NULL DEFAULT '',
    synced_at      timestamptz NOT NULL DEFAULT now()
);

-- 早期手工建过一版无默认值的同名表：补齐默认值，避免同步时因 0 行/旧结构报错
ALTER TABLE meta.logistics_tracking_lookup
    ALTER COLUMN carrier       SET DEFAULT '',
    ALTER COLUMN channel_type  SET DEFAULT '',
    ALTER COLUMN delivery_mode SET DEFAULT '',
    ALTER COLUMN method        SET DEFAULT '';

COMMENT ON TABLE meta.logistics_tracking_lookup IS
    '物流跟踪多维表(FBA号→物流商/渠道类型/派送方式)快照；method 是按业务规则判定的物流方式(FBA发货表用)';
COMMENT ON COLUMN meta.logistics_tracking_lookup.fba_number IS
    '亚马逊FBA货件号(多维表「FBA号」)，一票货件一行';
COMMENT ON COLUMN meta.logistics_tracking_lookup.carrier IS
    '物流商，如 AGL / 长河 / 聆风 / 珩远 / 昂泰 / 斑马 / 方拓 / 达威 / 万邦 / 九方';
COMMENT ON COLUMN meta.logistics_tracking_lookup.channel_type IS
    '渠道类型：海运 / 空运 / 红单 / 铁路（可能为空）';
COMMENT ON COLUMN meta.logistics_tracking_lookup.delivery_mode IS
    '派送方式：快递 / 卡派（可能为空）';
COMMENT ON COLUMN meta.logistics_tracking_lookup.method IS
    '按业务规则判定的物流方式：AGL/快递/快船/慢船；判不出为空串，不猜';
COMMENT ON COLUMN meta.logistics_tracking_lookup.synced_at IS
    '本轮同步时间；每轮全量 upsert 后据此识别陈旧行';

CREATE INDEX IF NOT EXISTS idx_logistics_tracking_lookup_method
    ON meta.logistics_tracking_lookup (method);

-- 同步任务需要写权限
GRANT SELECT, INSERT, UPDATE, DELETE
    ON meta.logistics_tracking_lookup TO rw_sync;

-- 授权给定责运维/分析的只读角色（注意：ro_ai 不得读 meta 层，这里不授）
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_all') THEN
        EXECUTE 'GRANT SELECT ON meta.logistics_tracking_lookup TO ro_all';
    END IF;
END $$;

COMMIT;
