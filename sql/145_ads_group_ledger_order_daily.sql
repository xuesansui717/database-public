-- 145_ads_group_ledger_order_daily.sql
--
-- 群台账逐日快照的只读出口（门户供应商协同用）。
--
-- 事实来源是 dwd.fact_group_ledger_orders_daily（迁移 144）：sheet-sync 每次
-- 生成新快照时按 (snapshot_date, purchase_order_sn) 写入的 **append-only 日快照**，
-- 保留生产状态 / 供应商备注 / 预计全部送出日期等人工字段。本迁移只从它派生
-- ads/ads_cn 视图，不新增采集、不复制业务事实。
--
-- 用途：按「采购单号 + 快照日期」观察生产状态停留与停滞天数。典型口径：
--   · 某单当前生产状态从哪天开始一直没变（按 snapshot_date 连续计数）；
--   · 某单最近一次快照距今天数（单子离开在产区后不再出现新快照）；
--   · 供应商备注 / 预计送出日期与生产计划出货日期的变化轨迹。
-- 逐日粒度即事实层粒度，不做 DISTINCT ON 折叠——折叠会丢掉「停留天数」。
--
-- 权限口径与迁移 144 一致：dwd 层只授 rw_sync / ro_all；BI（ro_metabase）只读
-- ads/ads_cn 视图。144 未给 ro_codex 授权，本迁移保持同一口径（不授 ro_codex）。

BEGIN;

-- 逐日明细：一行 = 一个采购单在某一天的一份快照。
-- 只暴露门户需要的列；overdue_reason / finish_note / quantity_ordered 等
-- 仍留在 dwd，按需再扩，避免一次开太多自由文本字段。
CREATE OR REPLACE VIEW ads.group_ledger_order_daily AS
SELECT
    purchase_order_sn,
    snapshot_date,
    production_status,
    owner_name,
    group_name,
    supplier_id,
    supplier_name,
    expected_finish_date,
    supplier_note,
    plan_ship_date,
    order_date,
    order_age_days,
    quantity_inbound,
    quantity_pending
FROM dwd.fact_group_ledger_orders_daily;

COMMENT ON VIEW ads.group_ledger_order_daily IS
    '群台账逐日快照（append-only，一行=采购单×快照日期）：用于计算生产状态停留/停滞天数、'
    '供应商备注与预计日期的逐日变化；不重复采集业务事实，采购数量/入库仍以领星事实为准';

COMMENT ON COLUMN ads.group_ledger_order_daily.purchase_order_sn IS
    '领星采购单号；与 dwd.fact_purchase_order.order_sn 可关联';
COMMENT ON COLUMN ads.group_ledger_order_daily.snapshot_date IS
    '快照日期；同一采购单每天最多一行，同日重跑由源侧幂等覆盖';
COMMENT ON COLUMN ads.group_ledger_order_daily.production_status IS
    '生产状态（台账人工填写）；空值表示当天未填';
COMMENT ON COLUMN ads.group_ledger_order_daily.owner_name IS
    '跟单/采购负责人（台账侧，非 Listing 运营负责人）';
COMMENT ON COLUMN ads.group_ledger_order_daily.group_name IS
    '供应商群/台账群名称';
COMMENT ON COLUMN ads.group_ledger_order_daily.supplier_id IS
    '供应商ID（bots 侧标识，文本）';
COMMENT ON COLUMN ads.group_ledger_order_daily.supplier_name IS
    '供应商名称';
COMMENT ON COLUMN ads.group_ledger_order_daily.expected_finish_date IS
    '预计全部送出日期（台账人工填写）——提醒系统 T-7/T-3/ND/OVERDUE 使用的唯一承诺字段';
COMMENT ON COLUMN ads.group_ledger_order_daily.supplier_note IS
    '供应商备注（台账人工填写）';
COMMENT ON COLUMN ads.group_ledger_order_daily.plan_ship_date IS
    '生产计划出货日期（生产计划表「出货日期」列；与台账「预计全部送出日期」不是同一字段）';
COMMENT ON COLUMN ads.group_ledger_order_daily.order_date IS
    '下单日期';
COMMENT ON COLUMN ads.group_ledger_order_daily.order_age_days IS
    '下单至快照日的天数（台账侧计算）';
COMMENT ON COLUMN ads.group_ledger_order_daily.quantity_inbound IS
    '已入库数量（台账侧口径；正式入库事实仍以领星为准）';
COMMENT ON COLUMN ads.group_ledger_order_daily.quantity_pending IS
    '待入库数量（台账侧口径）';

CREATE OR REPLACE VIEW ads_cn."群台账逐日快照" AS
SELECT
    purchase_order_sn AS "采购单号",
    snapshot_date AS "快照日期",
    production_status AS "生产状态",
    owner_name AS "跟单",
    group_name AS "群名称",
    supplier_id AS "供应商ID",
    supplier_name AS "供应商",
    expected_finish_date AS "预计全部送出日期",
    supplier_note AS "供应商备注",
    plan_ship_date AS "生产计划出货日期",
    order_date AS "下单日期",
    order_age_days AS "下单至今天数",
    quantity_inbound AS "已入库数量",
    quantity_pending AS "待入库数量"
FROM ads.group_ledger_order_daily;

COMMENT ON VIEW ads_cn."群台账逐日快照" IS
    '群台账逐日快照（中文入口，采购单×快照日期粒度）：append-only，用于生产状态停留/停滞分析；'
    '不重复采集业务事实';

-- BI 只读 ads/ads_cn，不直接读 dwd
GRANT SELECT ON
    ads.group_ledger_order_daily,
    ads_cn."群台账逐日快照"
TO ro_metabase;

-- 108 之后新增对象没有默认权限，ro_all 需显式授予
DO $grant_ro_all$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_all') THEN
        EXECUTE 'GRANT SELECT ON ads.group_ledger_order_daily,
            ads_cn."群台账逐日快照" TO ro_all';
    END IF;
END
$grant_ro_all$;

COMMIT;
