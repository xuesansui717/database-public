-- 151_sellersprite_own_review_low_star_alerts.sql
--
-- 事项 189：新品评论低星提醒待发清单 + 工作台数据接口（2026-12-16）。
--
-- 前置：迁移 148 / 150 已执行；本迁移只新增对象，不改已执行迁移。
-- 边界：只生成“待发清单”，**不向运营/主管发送任何消息**，不接飞书/短信/邮件；
--       工作台读取沿用 ads_cn."父ASIN评论每日状态"（不重复造表）。
--
-- 关键口径：
--   * 稳定内容标识 review_content_key = sha256(marketplace|parent_asin|local_date|
--     normalized_title|normalized_content)，**不含星级**；评分从 4 降到 1 时
--     review_fingerprint 会变（旧指纹用于明细稳定），但内容标识不变，按“同一条评论”
--     处理，绝不把评分下降当成新评论提醒。
--   * 只有 1~3 星、站点当地日期 >= 生效日、是否历史补录=false 的评论才生成待发；
--     迟到评论（上线后发表、次日才入库）仍生成；重复采集/同批重跑不重复。
--   * 收件角色 operator（Listing 当前运营负责人，可多个/可空）与 supervisor
--     （运营主管映射表，初始为空、需 owner 提供名单），同一人同一角色发前去重。
--   * 同一评论 × 收件人 × 角色唯一；已存在且未被人工处理的行保持原样。
--
-- 执行：管理员账号在 company_data 执行；不调用卖家精灵/领星接口。
-- 回滚（按依赖倒序；先删视图再删表/函数/列）：
--   DROP VIEW IF EXISTS ads.sellersprite_own_review_alert_outbox;
--   DROP VIEW IF EXISTS ads_cn."低星评论提醒待发清单";
--   DROP TABLE IF EXISTS dws.sellersprite_own_review_alert_outbox;
--   DROP TABLE IF EXISTS dws.sellersprite_own_review_alert_seen;
--   DROP TABLE IF EXISTS mdm.sellersprite_review_alert_supervisor;
--   DROP TABLE IF EXISTS mdm.sellersprite_review_alert_effective_date;
--   DELETE FROM meta.sync_job WHERE job_code='sellersprite_own_review_alert_outbox';
--   ALTER TABLE stg.sellersprite_own_parent_review DROP COLUMN IF EXISTS review_content_key;
--   -- 注意：DROP COLUMN 会丢失内容标识回填值；如需保留请先备份该列。
--
-- 注意：现有 ads_cn."父ASIN近期评论" / "父ASIN评论每日状态" 的列和定义保持不变。

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. 明细表增加不含星级的稳定内容标识（评分下降不再被当成新评论）
-- ---------------------------------------------------------------------------

ALTER TABLE stg.sellersprite_own_parent_review
    ADD COLUMN IF NOT EXISTS review_content_key text;

-- 从已有行回填（不调接口）：规范化规则与 Python _normalize_text 一致
-- （首尾去空白、连续空白折叠为单个空格）；使用 UTC 日期 review_date，
-- 与运行期内容标识计算口径一致（同一条评论 review_date 不变）。
UPDATE stg.sellersprite_own_parent_review AS r
SET review_content_key = encode(
        sha256(
            convert_to(
                concat_ws(
                    '|', r.marketplace, r.parent_asin, r.review_date::text,
                    regexp_replace(btrim(coalesce(r.title, '')), '\s+', ' ', 'g'),
                    regexp_replace(btrim(coalesce(r.content, '')), '\s+', ' ', 'g')
                ),
                'UTF8'
            )
        ),
        'hex'
    )
WHERE r.review_content_key IS NULL;

-- 普通索引（不能建唯一索引：同一父体同一天存在标题/正文完全相同但星级不同、
-- review_fingerprint 不同的历史行，内容标识必然相同；去重交给 seen 登记表与 outbox 主键）
CREATE INDEX IF NOT EXISTS idx_sellersprite_own_review_content_key
    ON stg.sellersprite_own_parent_review
       (marketplace, parent_asin, review_content_key)
    WHERE review_content_key IS NOT NULL;

COMMENT ON COLUMN stg.sellersprite_own_parent_review.review_content_key IS
    '不含星级的内容标识：sha256(marketplace|父ASIN|review_date(UTC)|规范化标题|规范化正文)；评分下降后仍等于同一条评论，用于低星提醒去重（review_fingerprint 含星级，仅作明细稳定）';

-- ---------------------------------------------------------------------------
-- 2. 运营主管映射表（当前库里没有；初始留空，需 owner 提供名单）
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS mdm.sellersprite_review_alert_supervisor (
    marketplace text NOT NULL,
    parent_asin text NOT NULL,
    supervisor_name text NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    source text NOT NULL DEFAULT 'manual',
    note text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    updated_by text,
    PRIMARY KEY (marketplace, parent_asin, supervisor_name),
    CHECK (marketplace IN ('US', 'UK')),
    CHECK (btrim(parent_asin) <> ''),
    CHECK (btrim(supervisor_name) <> '')
);

COMMENT ON TABLE mdm.sellersprite_review_alert_supervisor IS
    '低星评论提醒用运营主管映射：站点+父ASIN → 主管姓名（可多个）；初始为空，名单由 owner 提供；不得用公司 bots 的跟单主管替代';
COMMENT ON COLUMN mdm.sellersprite_review_alert_supervisor.marketplace IS
    'Amazon 站点代码 US/UK；与父ASIN、主管姓名共同组成唯一键';
COMMENT ON COLUMN mdm.sellersprite_review_alert_supervisor.parent_asin IS
    '父 ASIN；一条评论只按所属站点+父体查找主管，不跨站点混用';
COMMENT ON COLUMN mdm.sellersprite_review_alert_supervisor.supervisor_name IS
    '运营主管姓名（收件人标识，与运营负责人同名同角色时去重）';
COMMENT ON COLUMN mdm.sellersprite_review_alert_supervisor.enabled IS
    '是否参与提醒；false 表示暂停该主管的提醒';
COMMENT ON COLUMN mdm.sellersprite_review_alert_supervisor.source IS
    '名单来源：manual/CLI/CSV导入等，仅作审计';
COMMENT ON COLUMN mdm.sellersprite_review_alert_supervisor.note IS
    '人工备注（组织/岗位/变更依据）';
COMMENT ON COLUMN mdm.sellersprite_review_alert_supervisor.created_at IS
    '首次维护时间';
COMMENT ON COLUMN mdm.sellersprite_review_alert_supervisor.updated_at IS
    '最近维护时间';
COMMENT ON COLUMN mdm.sellersprite_review_alert_supervisor.updated_by IS
    '最近维护人/程序标识';

-- ---------------------------------------------------------------------------
-- 3. 站点生效日配置（站点当地自然日；US 默认 2026-12-16，UK 待接入时配置）
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS mdm.sellersprite_review_alert_effective_date (
    marketplace text PRIMARY KEY,
    effective_from date NOT NULL,
    note text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (marketplace IN ('US', 'UK'))
);

INSERT INTO mdm.sellersprite_review_alert_effective_date
    (marketplace, effective_from, note)
VALUES
    ('US', DATE '2026-12-16', '美国站低星提醒生效日（站点当地自然日，owner 2026-12-16 给定）')
ON CONFLICT (marketplace) DO NOTHING;

COMMENT ON TABLE mdm.sellersprite_review_alert_effective_date IS
    '各站点低星提醒生效日（站点当地自然日）；发表日早于生效日的历史/上线前评论不发提醒；未来英国站接入时在此配置';
COMMENT ON COLUMN mdm.sellersprite_review_alert_effective_date.marketplace IS
    '站点代码 US/UK';
COMMENT ON COLUMN mdm.sellersprite_review_alert_effective_date.effective_from IS
    '生效起始当地日期（含）；评论 local_date >= 本值才有提醒资格';
COMMENT ON COLUMN mdm.sellersprite_review_alert_effective_date.note IS
    '配置依据/备注';
COMMENT ON COLUMN mdm.sellersprite_review_alert_effective_date.updated_at IS
    '最近配置时间';

-- ---------------------------------------------------------------------------
-- 3.1 已见评论登记（防“仅评分下降”被当成新评论）
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dws.sellersprite_own_review_alert_seen (
    review_content_key text PRIMARY KEY,
    marketplace text NOT NULL,
    parent_asin text NOT NULL,
    review_date date,
    first_star integer NOT NULL,
    current_star integer NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (first_star BETWEEN 1 AND 5),
    CHECK (current_star BETWEEN 1 AND 5)
);

COMMENT ON TABLE dws.sellersprite_own_review_alert_seen IS
    '低星提醒用已见评论登记（按不含星级的内容标识）；首次见到即为低星才生成待发，之后仅评分下降不新增提醒';

-- ---------------------------------------------------------------------------
-- 4. 待发清单（dws 表 + 中文视图；发出状态仅人工标记，不实际发送）
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dws.sellersprite_own_review_alert_outbox (
    alert_key text PRIMARY KEY,
    marketplace text NOT NULL,
    parent_asin text NOT NULL,
    review_date date NOT NULL,
    star integer NOT NULL,
    review_content_key text NOT NULL,
    review_fingerprint text NOT NULL,
    recipient_name text NOT NULL,
    recipient_role text NOT NULL,
    send_status text NOT NULL DEFAULT 'pending',
    recipient_missing boolean NOT NULL DEFAULT false,
    note text,
    first_generated_at timestamptz NOT NULL DEFAULT now(),
    last_generated_at timestamptz NOT NULL DEFAULT now(),
    processed_at timestamptz,
    CHECK (marketplace IN ('US','UK')),
    CHECK (star BETWEEN 1 AND 3),
    CHECK (recipient_role IN ('operator','supervisor')),
    CHECK (send_status IN ('pending','processed')),
    CHECK (btrim(recipient_name) <> ''),
    CHECK (btrim(review_content_key) <> '')
);

CREATE INDEX IF NOT EXISTS idx_sellersprite_own_review_alert_outbox_status
    ON dws.sellersprite_own_review_alert_outbox (send_status, first_generated_at);

CREATE INDEX IF NOT EXISTS idx_sellersprite_own_review_alert_outbox_content
    ON dws.sellersprite_own_review_alert_outbox
       (marketplace, parent_asin, review_content_key);

COMMENT ON TABLE dws.sellersprite_own_review_alert_outbox IS
    '新品低星（1~3星）评论提醒待发清单；每条评论×每个收件人×每个收件角色一行；只生成待发、不实际发送消息；运营负责人和主管同人同角色去重';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.alert_key IS
    '去重键：sha256(marketplace|parent_asin|review_content_key|recipient_role|recipient_name)；唯一约束保证同一评论同一收件人同一角色只一行';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.marketplace IS
    'Amazon 站点代码 US/UK';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.parent_asin IS
    '自家父 ASIN（只到父体粒度，不归因到子ASIN/店铺）';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.review_date IS
    '评论当地发表日期（站点展示日期口径）';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.star IS
    '首次生成时的星级（最早观测星级，仅 1~3 星；不随后续评分变化更新；当前星级见 seen.current_star）';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.review_content_key IS
    '不含星级的稳定内容标识（见 stg.review_content_key）；评分下降后不变';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.review_fingerprint IS
    '原含星级指纹（明细稳定用；评分下降会变，但不会因此新增提醒行）';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.recipient_name IS
    '收件人姓名：运营负责人（当前 Listing owner）或运营主管；空值不造人，以占位标记保留可核查行';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.recipient_role IS
    '收件角色：operator=运营负责人、supervisor=运营主管；两者各自生成一条';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.send_status IS
    '发出状态：pending=待发（默认）/ processed=已处理（仅人工标记，本链路不发送任何消息）';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.recipient_missing IS
    'true=该角色无可用收件人（运营负责人未配置或主管名单未提供），仅保留可核查标记行，不造人';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.note IS
    '备注（如生效日/角色来源/空缺原因）';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.first_generated_at IS
    '该待发行首次生成时间（重复执行不推进）';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.last_generated_at IS
    '与 first_generated_at 同时写入；当前为 ON CONFLICT DO NOTHING 幂等插入，不随后续重跑更新，实际等于首次生成时间';
COMMENT ON COLUMN dws.sellersprite_own_review_alert_outbox.processed_at IS
    '人工标记已处理的时间；本链路不写该列以外的人工状态';

CREATE OR REPLACE VIEW ads.sellersprite_own_review_alert_outbox AS
SELECT
    alert_key, marketplace, parent_asin, review_date, star,
    review_content_key, review_fingerprint, recipient_name, recipient_role,
    send_status, recipient_missing, note,
    first_generated_at, last_generated_at, processed_at
FROM dws.sellersprite_own_review_alert_outbox;

COMMENT ON VIEW ads.sellersprite_own_review_alert_outbox IS
    'SellerSprite low-star (1-3) review alert outbox (pending rows only; no messages are sent by the pipeline)';

CREATE OR REPLACE VIEW ads_cn."低星评论提醒待发清单" AS
SELECT
    alert_key AS "去重键",
    marketplace AS "站点",
    parent_asin AS "父ASIN",
    review_date AS "发表日",
    star AS "星级",
    review_content_key AS "内容标识",
    review_fingerprint AS "明细指纹",
    recipient_name AS "收件人",
    CASE recipient_role WHEN 'operator' THEN '运营负责人' ELSE '运营主管' END AS "收件角色",
    CASE send_status WHEN 'pending' THEN '待发' ELSE '已处理' END AS "发出状态",
    recipient_missing AS "收件人缺失",
    note AS "备注",
    first_generated_at AS "生成时间",
    last_generated_at AS "最近命中时间",
    processed_at AS "处理时间"
FROM dws.sellersprite_own_review_alert_outbox;

COMMENT ON VIEW ads_cn."低星评论提醒待发清单" IS
    '新品1~3星评论提醒待发清单（运营负责人+运营主管各一条，同人同角色去重）；只供联调核对，不发送消息；发送状态仅人工标记';
COMMENT ON COLUMN ads_cn."低星评论提醒待发清单"."去重键" IS
    '同一评论×同一收件人×同一收件角色的唯一键';
COMMENT ON COLUMN ads_cn."低星评论提醒待发清单"."星级" IS
    '首次生成时的星级（最早观测星级，仅 1~3 星）；不随后续评分变化更新';
COMMENT ON COLUMN ads_cn."低星评论提醒待发清单"."最近命中时间" IS
    '当前幂等插入不更新，实际等于首次生成时间（字段名保留兼容）';
COMMENT ON COLUMN ads_cn."低星评论提醒待发清单"."内容标识" IS
    '不含星级的内容标识；评分下降不会改变该值，因此不会重复提醒';
COMMENT ON COLUMN ads_cn."低星评论提醒待发清单"."收件人缺失" IS
    'true 表示该角色没有可用收件人，仅作可核查标记（占位行），不自动造人或发送';
COMMENT ON COLUMN ads_cn."低星评论提醒待发清单"."发出状态" IS
    '待发/已处理；本链路只生成待发，已处理仅由人工标记';

-- ---------------------------------------------------------------------------
-- 5. 任务登记与授权（沿用现有 ro_* 只读角色，不新建角色）
-- ---------------------------------------------------------------------------

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, enabled, settings
)
VALUES (
    'sellersprite', 'sellersprite_own_review_alert_outbox',
    '新品低星评论提醒待发清单生成（不发送消息）',
    'internal://sellersprite_own_review_alert_outbox',
    'dws.sellersprite_own_review_alert_outbox',
    NULL,
    true,
    '{"mode":"local_only","no_messaging":true,"low_star_only":true,"content_key_excludes_star":true}'::jsonb
)
ON CONFLICT (job_code) DO NOTHING;

GRANT SELECT, INSERT, UPDATE, DELETE ON dws.sellersprite_own_review_alert_outbox TO rw_sync;
GRANT SELECT, INSERT, UPDATE, DELETE ON dws.sellersprite_own_review_alert_seen TO rw_sync;
GRANT SELECT, INSERT, UPDATE, DELETE ON mdm.sellersprite_review_alert_supervisor TO rw_sync;
GRANT SELECT, INSERT, UPDATE, DELETE ON mdm.sellersprite_review_alert_effective_date TO rw_sync;
GRANT SELECT ON ads.sellersprite_own_review_alert_outbox TO ro_metabase, ro_codex, ro_all;
GRANT SELECT ON ads_cn."低星评论提醒待发清单" TO ro_metabase, ro_codex, ro_all;
GRANT SELECT ON mdm.sellersprite_review_alert_supervisor TO rw_app, ro_codex, ro_all;
GRANT SELECT ON mdm.sellersprite_review_alert_effective_date TO rw_app, ro_codex, ro_all;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_colleague') THEN
        GRANT SELECT ON ads.sellersprite_own_review_alert_outbox TO ro_colleague;
        GRANT SELECT ON ads_cn."低星评论提醒待发清单" TO ro_colleague;
    END IF;
END
$$;

COMMIT;
