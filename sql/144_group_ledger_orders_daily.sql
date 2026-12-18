-- 144_group_ledger_orders_daily.sql
--
-- 把群台账订单日快照（company_bots.group_ledger_orders_daily）落入数仓 dwd，
-- 并建 BI 看板（看板 #76 第一步）直接使用的汇总视图。
--
-- 源表（供应商机器人仓库 migrations/0090）：sheet-sync 每次生成新快照时按
-- (snapshot_date, purchase_order_sn) 幂等写入的 append-only 日快照，保留
-- 生产状态/供应商备注/跟单备注/逾期原因等人工字段——单子完成移出在产区域后，
-- 最后一次快照仍留有这些字段，历史可追溯。
--
-- 本迁移只建对象与授权，不写业务数据；数据由
-- `python scripts/data_platform.py sync-group-ledger` 按 snapshot_date 水位
-- 增量复制（同日重跑按日「删 + 重灌」，幂等）。

BEGIN;

CREATE TABLE IF NOT EXISTS dwd.fact_group_ledger_orders_daily (
    group_ledger_orders_daily_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_date date NOT NULL,
    purchase_order_sn text NOT NULL,
    supplier_id text,
    supplier_name text,
    group_name text,
    group_chat_id text,
    ledger_url text,
    owner_name text,
    production_status text,
    supplier_note text,
    overdue_reason text,
    finish_note text,
    finish_status text,
    ledger_status text,
    ledger_progress text,
    order_type text,
    order_date date,
    expect_arrive_date date,
    expected_finish_date date,
    plan_ship_date date,
    plan_filled_nodes integer,
    plan_total_nodes integer,
    order_age_days integer,
    quantity_ordered numeric,
    quantity_inbound numeric,
    quantity_pending numeric,
    raw jsonb,
    captured_at timestamptz NOT NULL,
    synced_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (snapshot_date, purchase_order_sn)
);

CREATE INDEX IF NOT EXISTS idx_group_ledger_orders_daily_po
    ON dwd.fact_group_ledger_orders_daily (purchase_order_sn, snapshot_date DESC);

COMMENT ON TABLE dwd.fact_group_ledger_orders_daily IS
    '群台账订单日快照：从 company_bots.group_ledger_orders_daily 按日复制，保留生产状态/供应商备注/跟单备注等人工字段；(快照日期,采购单号) 唯一，append-only';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.group_ledger_orders_daily_id IS
    '内部自增主键；业务键是 (snapshot_date, purchase_order_sn)';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.snapshot_date IS
    '快照日期；sheet-sync 每生成一次新快照写一天，同日同单幂等覆盖';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.purchase_order_sn IS
    '领星采购单号（群台账的业务键，可与 dwd.fact_purchase_order.order_sn 关联）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.supplier_id IS
    '供应商ID（bots 侧标识，文本）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.supplier_name IS
    '供应商名称';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.group_name IS
    '供应商群/台账群名称';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.group_chat_id IS
    '飞书群 chat_id';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.ledger_url IS
    '台账表格链接（钻取用）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.owner_name IS
    '跟单/采购负责人';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.production_status IS
    '生产状态（台账人工填写）；同步时空串统一转 NULL';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.supplier_note IS
    '供应商备注（人工填写）；同步时空串统一转 NULL';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.overdue_reason IS
    '逾期原因（人工填写）；同步时空串统一转 NULL';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.finish_note IS
    '跟单备注（人工填写）；同步时空串统一转 NULL';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.finish_status IS
    '完成状态（人工填写）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.ledger_status IS
    '台账口径的进度状态（已逾期/未逾期等，自由文本）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.ledger_progress IS
    '台账进度描述（自由文本）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.order_type IS
    '订单类型';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.order_date IS
    '下单日期';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.expect_arrive_date IS
    '预计到仓日期';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.expected_finish_date IS
    '预计完成日期';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.plan_ship_date IS
    '预计全部送出日期（看板「已填/未填」「最早未完成预计送出」口径字段）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.plan_filled_nodes IS
    '已填节点数';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.plan_total_nodes IS
    '计划总节点数';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.order_age_days IS
    '下单至今天数（台账侧计算）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.quantity_ordered IS
    '采购数量（台账侧口径；采购事实仍以领星 dwd.fact_purchase_order 为准）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.quantity_inbound IS
    '已入库数量（台账侧口径）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.quantity_pending IS
    '待入库数量（台账侧口径）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.raw IS
    '源系统原始订单对象（jsonb，兜底追溯用）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.captured_at IS
    'bots 侧捕获时间（源表写入时间）';
COMMENT ON COLUMN dwd.fact_group_ledger_orders_daily.synced_at IS
    '数仓本轮同步时间；同日重灌后为最后一次装载时间';

-- 同步任务写权限
GRANT SELECT, INSERT, UPDATE, DELETE
    ON dwd.fact_group_ledger_orders_daily TO rw_sync;

-- 全库只读角色（108 之后新增对象默认不授权，需显式授予；BI 角色不读 dwd 层，
-- 看板一律走下面的 ads/ads_cn 视图）
DO $grant_ro_all$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_all') THEN
        EXECUTE 'GRANT SELECT ON dwd.fact_group_ledger_orders_daily TO ro_all';
    END IF;
END
$grant_ro_all$;

-- 每个采购单取最新快照行，并标记「在产」：最新快照日期 = 全表最大快照日期。
-- 单子完成会被移出在产区域，之后不再出现在新快照里，其最新快照停留在
-- 历史日期，is_active = false；这就是「在产单」的唯一判定口径。
CREATE OR REPLACE VIEW ads.group_ledger_po_latest AS
SELECT
    latest.purchase_order_sn,
    latest.snapshot_date AS latest_snapshot_date,
    (
        latest.snapshot_date
        = (SELECT max(snapshot_date) FROM dwd.fact_group_ledger_orders_daily)
    ) AS is_active,
    latest.supplier_id,
    latest.supplier_name,
    latest.group_name,
    latest.group_chat_id,
    latest.owner_name,
    latest.production_status,
    latest.supplier_note,
    latest.overdue_reason,
    latest.finish_note,
    latest.finish_status,
    latest.ledger_status,
    latest.ledger_progress,
    latest.order_type,
    latest.order_date,
    latest.expect_arrive_date,
    latest.expected_finish_date,
    latest.plan_ship_date,
    latest.plan_filled_nodes,
    latest.plan_total_nodes,
    latest.order_age_days,
    latest.quantity_ordered,
    latest.quantity_inbound,
    latest.quantity_pending,
    latest.ledger_url,
    latest.captured_at
FROM (
    SELECT DISTINCT ON (purchase_order_sn) *
    FROM dwd.fact_group_ledger_orders_daily
    ORDER BY purchase_order_sn, snapshot_date DESC
) AS latest;

COMMENT ON VIEW ads.group_ledger_po_latest IS
    '群台账采购单最新快照（每采购单一行）：is_active=true 表示仍在产（最新快照日期=全表最大快照日期）；看板明细/钻取入口';

-- 看板汇总：在产单按 群 × 跟单 聚合。列口径：
--   在产单数                 = is_active 的采购单数
--   预计全部送出日期已填/未填 = plan_ship_date IS [NOT] NULL（在产单内计数）
--   供应商备注已填/未填       = supplier_note 去 trim 后非空/空（在产单内计数）
--   生产状态分布             = production_status 计数（空值/空串计为「未填」），jsonb
--   最早未完成预计送出日期    = 在产单中 plan_ship_date 已填的最小值
--     （完成送出的单会移出在产区域，因此「仍在产 + 已填日期」即「未送完」）
CREATE OR REPLACE VIEW ads.group_ledger_daily_summary AS
WITH active AS (
    SELECT *
    FROM ads.group_ledger_po_latest
    WHERE is_active
),
-- 基础计数与生产状态分布分开聚合后再按群×跟单关联，
-- 避免状态分布的多行把 count(*) 扇出放大。
base_counts AS (
    SELECT
        group_name,
        group_chat_id,
        owner_name,
        count(*) AS active_order_count,
        count(*) FILTER (WHERE plan_ship_date IS NOT NULL)
            AS plan_ship_date_filled_count,
        count(*) FILTER (WHERE plan_ship_date IS NULL)
            AS plan_ship_date_missing_count,
        count(*) FILTER (
            WHERE NULLIF(btrim(COALESCE(supplier_note, '')), '') IS NOT NULL
        ) AS supplier_note_filled_count,
        count(*) FILTER (
            WHERE NULLIF(btrim(COALESCE(supplier_note, '')), '') IS NULL
        ) AS supplier_note_missing_count,
        min(plan_ship_date) AS earliest_pending_plan_ship_date
    FROM active
    GROUP BY group_name, group_chat_id, owner_name
),
status_counts AS (
    SELECT
        group_name,
        group_chat_id,
        owner_name,
        jsonb_object_agg(status_key, status_count ORDER BY status_key)
            AS production_status_counts
    FROM (
        SELECT
            group_name,
            group_chat_id,
            owner_name,
            COALESCE(NULLIF(btrim(COALESCE(production_status, '')), ''), '未填')
                AS status_key,
            count(*) AS status_count
        FROM active
        GROUP BY group_name, group_chat_id, owner_name, status_key
    ) AS statuses
    GROUP BY group_name, group_chat_id, owner_name
)
SELECT
    b.group_name,
    b.group_chat_id,
    b.owner_name,
    (SELECT max(snapshot_date) FROM dwd.fact_group_ledger_orders_daily)
        AS snapshot_date,
    b.active_order_count,
    b.plan_ship_date_filled_count,
    b.plan_ship_date_missing_count,
    b.supplier_note_filled_count,
    b.supplier_note_missing_count,
    COALESCE(sc.production_status_counts, '[]'::jsonb)
        AS production_status_counts,
    b.earliest_pending_plan_ship_date
FROM base_counts AS b
LEFT JOIN status_counts AS sc
  ON sc.group_name IS NOT DISTINCT FROM b.group_name
 AND sc.group_chat_id IS NOT DISTINCT FROM b.group_chat_id
 AND sc.owner_name IS NOT DISTINCT FROM b.owner_name;

COMMENT ON VIEW ads.group_ledger_daily_summary IS
    '群台账在产单汇总（群×跟单一行）：在产单数/预计全部送出日期与供应商备注的已填未填数/生产状态分布/最早未完成预计送出日期；看板 #76 直接使用';

CREATE OR REPLACE VIEW ads_cn."群台账在产单汇总" AS
SELECT
    group_name AS "群名称",
    group_chat_id AS "群ID",
    owner_name AS "跟单",
    snapshot_date AS "快照日期",
    active_order_count AS "在产单数",
    plan_ship_date_filled_count AS "预计全部送出日期已填数",
    plan_ship_date_missing_count AS "预计全部送出日期未填数",
    supplier_note_filled_count AS "供应商备注已填数",
    supplier_note_missing_count AS "供应商备注未填数",
    production_status_counts AS "生产状态分布",
    earliest_pending_plan_ship_date AS "最早未完成预计送出日期"
FROM ads.group_ledger_daily_summary;

COMMENT ON VIEW ads_cn."群台账在产单汇总" IS
    '群台账在产单汇总（中文入口，群×跟单粒度）；看板 #76 直接使用';

CREATE OR REPLACE VIEW ads_cn."群台账采购单最新快照" AS
SELECT
    purchase_order_sn AS "采购单号",
    latest_snapshot_date AS "最新快照日期",
    is_active AS "在产中",
    supplier_name AS "供应商",
    group_name AS "群名称",
    owner_name AS "跟单",
    production_status AS "生产状态",
    supplier_note AS "供应商备注",
    overdue_reason AS "逾期原因",
    finish_note AS "跟单备注",
    finish_status AS "完成状态",
    ledger_status AS "台账进度状态",
    ledger_progress AS "台账进度",
    order_type AS "订单类型",
    order_date AS "下单日期",
    expect_arrive_date AS "预计到仓日期",
    expected_finish_date AS "预计完成日期",
    plan_ship_date AS "预计全部送出日期",
    plan_filled_nodes AS "已填节点数",
    plan_total_nodes AS "计划总节点数",
    order_age_days AS "下单至今天数",
    quantity_ordered AS "采购数量",
    quantity_inbound AS "已入库数量",
    quantity_pending AS "待入库数量",
    ledger_url AS "台账链接",
    captured_at AS "源采集时间"
FROM ads.group_ledger_po_latest;

COMMENT ON VIEW ads_cn."群台账采购单最新快照" IS
    '群台账采购单最新快照（中文入口，每采购单一行，含已完成单的最后一次快照）；「在产中」=false 表示单子已移出在产区域';

-- BI 只读 ads/ads_cn，不直接读 dwd
GRANT SELECT ON
    ads.group_ledger_po_latest,
    ads.group_ledger_daily_summary,
    ads_cn."群台账在产单汇总",
    ads_cn."群台账采购单最新快照"
TO ro_metabase;

DO $grant_ro_all_views$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_all') THEN
        EXECUTE 'GRANT SELECT ON ads.group_ledger_po_latest,
            ads.group_ledger_daily_summary,
            ads_cn."群台账在产单汇总",
            ads_cn."群台账采购单最新快照" TO ro_all';
    END IF;
END
$grant_ro_all_views$;

COMMIT;
