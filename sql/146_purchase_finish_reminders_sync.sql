-- 146_purchase_finish_reminders_sync.sql
--
-- 采购交期提醒任务镜像（门户供应商协同用）。
--
-- 源表是供应商机器人仓库 migration 0095 建、0097/0098 扩展的
-- company_bots.purchase_finish_reminders：采购单「预计全部送出日期」的
-- T-7 / T-3 / ND / OVERDUE 提醒任务，记录群卡、跟单卡、主管卡的发送进度，
-- 供应商点按 / 跟单处理结果与闭环原因。发送本身走 bots 的 outbox，本表只存
-- 任务状态与回调结果。
--
-- 本迁移只建数仓对象与授权，不写业务数据；由
-- `python scripts/data_platform.py sync-finish-reminders`
-- 按 id 全量 upsert（任务表小、只增不删，全量镜像最简单）。
--
-- 注意：只镜像任务进度字段；源表 0095 里的响应时效与免责字段
-- （supplier_response_at / owner_response_hours / response_kind / exempt_reason 等）
-- 不在本次范围，需要时再向前追加迁移补列。

BEGIN;

CREATE TABLE IF NOT EXISTS dwd.fact_purchase_finish_reminders (
    id uuid PRIMARY KEY,
    org_id text NOT NULL,
    service_id text NOT NULL,
    milestone text NOT NULL,
    purchase_order_sn text NOT NULL,
    supplier_id text,
    supplier_name text,
    chat_id text,
    ledger_url text,
    owner_name text,
    owner_open_id text,
    expected_finish_date date,
    baseline_date date,
    baseline_note text,
    stage text,
    status text,
    group_sent_at timestamptz,
    group_attempts integer,
    owner_sent_at timestamptz,
    owner_confirm_sent_at timestamptz,
    supervisor_sent_at timestamptz,
    owner_renudge_count integer,
    owner_renudged_at timestamptz,
    next_action_at timestamptz,
    supplier_ack_at timestamptz,
    supplier_ack_by text,
    supplier_ack_date date,
    owner_decision text,
    owner_decided_at timestamptz,
    owner_decided_by text,
    close_reason text,
    closed_at timestamptz,
    created_at timestamptz,
    updated_at timestamptz,
    group_message_id text,
    synced_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_purchase_finish_reminders_po
    ON dwd.fact_purchase_finish_reminders (purchase_order_sn, expected_finish_date);
CREATE INDEX IF NOT EXISTS idx_purchase_finish_reminders_open
    ON dwd.fact_purchase_finish_reminders (status, expected_finish_date)
    WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_purchase_finish_reminders_owner
    ON dwd.fact_purchase_finish_reminders (owner_open_id, updated_at DESC);

COMMENT ON TABLE dwd.fact_purchase_finish_reminders IS
    '采购交期提醒任务：从 company_bots.purchase_finish_reminders 按 id 全量 upsert；'
    '每个(采购单,节点,预计日期)一条，记录群卡/跟单卡/主管卡进度、供应商点按、跟单处理与闭环原因';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.id IS
    '任务ID（源表 uuid 主键，全量 upsert 的幂等键）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.org_id IS
    '租户ID（bots 侧 org_id）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.service_id IS
    '服务ID；当前固定 purchase_assistant';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.milestone IS
    '提醒节点：T-7/T-3（按预计日期）；ND（台账未填项，每个工作日一轮）；'
    'OVERDUE（已过预计送出日期仍未全部送出，每个工作日一轮，0098 扩展）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.purchase_order_sn IS
    '领星采购单号；可与 dwd.fact_purchase_order.order_sn、群台账快照关联';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.supplier_id IS
    '供应商ID（bots 侧标识，文本）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.supplier_name IS
    '供应商名称';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.chat_id IS
    '供应商群 chat_id';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.ledger_url IS
    '群台账表格链接（钻取用）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.owner_name IS
    '跟单/采购负责人姓名';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.owner_open_id IS
    '跟单负责人飞书 open_id（发送跟单卡用）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.expected_finish_date IS
    '本轮节点的「预计全部送出日期」（台账人工填写）；ND/OVERDUE 轨道记本轮触发日，保证唯一键可用';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.baseline_date IS
    '群通知时的台账「预计全部送出日期」基线；只有日期变化才算有效更新';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.baseline_note IS
    '群通知时的备注基线';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.stage IS
    '提醒阶段：group 群卡 / owner 跟单卡 / supervisor 主管升级卡';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.status IS
    '任务状态：open 进行中 / closed 已闭环';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.group_sent_at IS
    '群卡（T-7/T-3 群卡或 ND 群清单卡）发出时间';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.group_attempts IS
    '群卡尝试次数；连续失败/群未绑定达到上限后改发负责人卡';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.owner_sent_at IS
    '跟单卡发出时间';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.owner_confirm_sent_at IS
    '供应商在负责人卡之后点「可按期」时补发的通知卡时间';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.supervisor_sent_at IS
    '主管升级卡发出时间';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.owner_renudge_count IS
    '主管卡「再次提醒跟单」次数（1 分钟内重复点击只算一次）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.owner_renudged_at IS
    '最近一次「再次提醒跟单」时间';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.next_action_at IS
    '下一次调度动作时间（bots 扫描 stage/next_action_at 决定何时发卡）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.supplier_ack_at IS
    '供应商点按/确认时间';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.supplier_ack_by IS
    '供应商确认人（bots 侧标识）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.supplier_ack_date IS
    '供应商确认的日期';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.owner_decision IS
    '跟单处理结果：handled 已处理 / verified 核查完成';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.owner_decided_at IS
    '跟单处理时间';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.owner_decided_by IS
    '跟单处理人（bots 侧标识）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.close_reason IS
    '闭环原因：rescheduled/order_closed/date_passed/owner_handled/owner_verified/'
    'date_filled/new_round/normal_production/owner_nd_handled';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.closed_at IS
    '闭环时间';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.created_at IS
    '任务创建时间（源表）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.updated_at IS
    '任务最后更新时间（源表）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.group_message_id IS
    '群卡片发出后的飞书 message_id（0097 新增，审计/后续定位用）';
COMMENT ON COLUMN dwd.fact_purchase_finish_reminders.synced_at IS
    '数仓本轮同步时间；全量 upsert 每轮刷新';

-- 同步任务写权限
GRANT SELECT, INSERT, UPDATE, DELETE
    ON dwd.fact_purchase_finish_reminders TO rw_sync;

-- 108 之后新增对象没有默认权限，ro_all 需显式授予
DO $grant_ro_all$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_all') THEN
        EXECUTE 'GRANT SELECT ON dwd.fact_purchase_finish_reminders TO ro_all';
    END IF;
END
$grant_ro_all$;

-- 门户入口：保留任务表全部字段，供供应商协同页面展示卡片进度与闭环结果。
CREATE OR REPLACE VIEW ads.purchase_finish_reminder_tasks AS
SELECT
    id,
    org_id,
    service_id,
    milestone,
    purchase_order_sn,
    supplier_id,
    supplier_name,
    chat_id,
    ledger_url,
    owner_name,
    owner_open_id,
    expected_finish_date,
    baseline_date,
    baseline_note,
    stage,
    status,
    group_sent_at,
    group_attempts,
    owner_sent_at,
    owner_confirm_sent_at,
    supervisor_sent_at,
    owner_renudge_count,
    owner_renudged_at,
    next_action_at,
    supplier_ack_at,
    supplier_ack_by,
    supplier_ack_date,
    owner_decision,
    owner_decided_at,
    owner_decided_by,
    close_reason,
    closed_at,
    created_at,
    updated_at,
    group_message_id,
    synced_at
FROM dwd.fact_purchase_finish_reminders;

COMMENT ON VIEW ads.purchase_finish_reminder_tasks IS
    '采购交期提醒任务（门户用，一行=采购单×节点×预计日期）：群卡/跟单卡/主管卡的发送时间、'
    '供应商点按（supplier_ack_*）、跟单处理（owner_decision/owner_decided_*）与闭环原因'
    '（close_reason/closed_at）；milestone 含 T-7/T-3/ND/OVERDUE';

CREATE OR REPLACE VIEW ads_cn."采购交期提醒任务" AS
SELECT
    purchase_order_sn AS "采购单号",
    milestone AS "提醒节点",
    status AS "任务状态",
    stage AS "提醒阶段",
    supplier_id AS "供应商ID",
    supplier_name AS "供应商",
    owner_name AS "跟单",
    expected_finish_date AS "预计全部送出日期",
    baseline_date AS "基线日期",
    group_sent_at AS "群卡发送时间",
    group_attempts AS "群卡尝试次数",
    owner_sent_at AS "跟单卡发送时间",
    owner_confirm_sent_at AS "供应商确认通知时间",
    supervisor_sent_at AS "主管卡发送时间",
    owner_renudge_count AS "再次提醒次数",
    supplier_ack_at AS "供应商确认时间",
    supplier_ack_date AS "供应商确认日期",
    owner_decision AS "跟单处理结果",
    owner_decided_at AS "跟单处理时间",
    close_reason AS "闭环原因",
    closed_at AS "闭环时间",
    next_action_at AS "下次动作时间",
    updated_at AS "更新时间"
FROM ads.purchase_finish_reminder_tasks;

COMMENT ON VIEW ads_cn."采购交期提醒任务" IS
    '采购交期提醒任务（中文入口，常用列）：群卡/跟单卡/主管卡发送进度、供应商确认、'
    '跟单处理与闭环原因；完整字段见 ads.purchase_finish_reminder_tasks';

-- BI 只读 ads/ads_cn，不直接读 dwd
GRANT SELECT ON
    ads.purchase_finish_reminder_tasks,
    ads_cn."采购交期提醒任务"
TO ro_metabase;

-- 108 之后新增对象没有默认权限，ro_all 需显式授予
DO $grant_ro_all_views$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_all') THEN
        EXECUTE 'GRANT SELECT ON ads.purchase_finish_reminder_tasks,
            ads_cn."采购交期提醒任务" TO ro_all';
    END IF;
END
$grant_ro_all_views$;

COMMIT;
