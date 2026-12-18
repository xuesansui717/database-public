-- 143_store_department_master.sql
--
-- 把「店铺 → 运营部门」从代码常量收敛成数据库主数据，并把「款号 → 部门」
-- 显式建成可查询的维度表。
--
-- 背景（2026-11-26）：
--   1. FBA发货飞书表、五部门飞书库存表、ABA 部门工作簿都靠 "店铺 → 部门" 这层
--      关系，此前只存在于 sync_feishu_business_inventory_by_department.py 的
--      STORE_TO_DEPARTMENT 常量里，业务无法维护、库里也查不到。
--   2. 业务确认（2026-11-26）的权威口径是：
--        FBA货件自带 store_id → 店铺 → 公司运营部门
--      不允许从 MSKU 反推店铺：全库有 28,649 个 MSKU 跨店铺重复
--      （如 XMS-071-Black-140-FBA 出现在 14 个店铺），按 MSKU 猜店铺会串部门。
--   3. 款号层面**不保证唯一部门**：全历史 622 个出现在 FBA 里的款号中，19 个跨部门
--      （全部是一部/五部，涉及 36,159 条明细）。因此款维度必须同时保留
--      「主部门」和「兼营部门」，不能用单值部门覆盖店铺归属。
--
-- 本迁移只建对象与初始数据（初始值严格照抄现有代码常量，不做任何推断），
-- 后续维护走 scripts/sync_store_department_master.py（飞书台账 → 主数据）。

BEGIN;

-- ---------------------------------------------------------------- 店铺维度

CREATE TABLE IF NOT EXISTS mdm.store_department (
    store_name       text PRIMARY KEY,
    department       text,
    status           text NOT NULL DEFAULT '已确认',
    note             text NOT NULL DEFAULT '',
    is_active        boolean NOT NULL DEFAULT true,
    source           text NOT NULL DEFAULT 'code_constant',
    synced_at        timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE mdm.store_department
    DROP CONSTRAINT IF EXISTS store_department_status_check;
ALTER TABLE mdm.store_department
    ADD CONSTRAINT store_department_status_check
    CHECK (status IN ('已确认', '待确认', '已忽略'));

-- 已确认的必须有部门；待确认/已忽略允许为空
ALTER TABLE mdm.store_department
    DROP CONSTRAINT IF EXISTS store_department_department_check;
ALTER TABLE mdm.store_department
    ADD CONSTRAINT store_department_department_check
    CHECK (status <> '已确认' OR (department IS NOT NULL AND department <> ''));

CREATE INDEX IF NOT EXISTS idx_store_department_department
    ON mdm.store_department (department);

COMMENT ON TABLE mdm.store_department IS
    '店铺 → 公司运营部门主数据；FBA发货表/库存飞书表/ABA部门表的唯一部门来源';
COMMENT ON COLUMN mdm.store_department.store_name IS
    '店铺名称，对应 mdm.store.store_name（FBA货件自带 store_id 连到这里）';
COMMENT ON COLUMN mdm.store_department.department IS
    '运营部门全称，如 运营中心-运营五部（女装3部）；status=已确认 时不得为空';
COMMENT ON COLUMN mdm.store_department.status IS
    '已确认/待确认/已忽略；已忽略表示空壳或停用店铺，不写任何部门出口';
COMMENT ON COLUMN mdm.store_department.note IS
    '业务备注；已忽略店铺必须写清判定依据，禁止无依据忽略';
COMMENT ON COLUMN mdm.store_department.is_active IS
    '是否参与部门出口计算；status=已忽略 时为 false';
COMMENT ON COLUMN mdm.store_department.source IS
    '来源：code_constant（历史常量快照）/ feishu_base（店铺部门归属多维表）';

-- 初始值严格照抄代码常量，不做推断；已忽略店铺的判定依据照抄既有注释。
INSERT INTO mdm.store_department (store_name, department, status, note, is_active, source)
VALUES
    -- 运营中心-运营一部（童装1部）
    ('Alakuoti-CA', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('Alakuoti-MX', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('Alakuoti-US', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('Belovance-CA', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('Belovance-MX', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('Belovance-US', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('CHUMI-CA', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('CHUMI-MX', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('CHUMI-US', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('DAXIANG-CA', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('DAXIANG-EU-DE', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('DAXIANG-EU-FR', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('DAXIANG-EU-IT', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('DAXIANG-MX', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('DAXIANG-US', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('EQSJIU-CA', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('EQSJIU-MX', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('EQSJIU-US', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('HZS-CA', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('HZS-MX', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('HZS-US', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-AE', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-CA', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-DE', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-ES', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-FR', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-IE', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-IT', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-NL', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-SA', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-SE', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-UK', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    ('XIAOMOSHA-US', '运营中心-运营一部（童装1部）', '已确认', '', true, 'code_constant'),
    -- 运营中心-运营二部（童装2部）
    ('HOZIY-BR', '运营中心-运营二部（童装2部）', '已确认', '', true, 'code_constant'),
    ('HOZIY-CA', '运营中心-运营二部（童装2部）', '已确认', '', true, 'code_constant'),
    ('HOZIY-MX', '运营中心-运营二部（童装2部）', '已确认', '', true, 'code_constant'),
    ('DESHUI-CA', '运营中心-运营二部（童装2部）', '已确认', '', true, 'code_constant'),
    ('DESHUI-MX', '运营中心-运营二部（童装2部）', '已确认', '', true, 'code_constant'),
    ('DESHUI-US', '运营中心-运营二部（童装2部）', '已确认', '', true, 'code_constant'),
    -- 运营中心-运营三部（女装2部）
    ('HUSKARY-MX', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    ('HUSKARY-US', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    ('Anrilita-CA', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    ('Anrilita-MX', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    ('Anrilita-US', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    ('Camdoria-CA', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    ('Camdoria-MX', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    ('Camdoria-US', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    ('Arolina沙特-SA', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    ('Arolina阿联酋-AE', '运营中心-运营三部（女装2部）', '已确认', '', true, 'code_constant'),
    -- 运营中心-运营四部（女装1部）
    ('BhzHJ-CA', '运营中心-运营四部（女装1部）', '已确认', '', true, 'code_constant'),
    ('Gracyoga-CA', '运营中心-运营四部（女装1部）', '已确认', '', true, 'code_constant'),
    ('Gracyoga-US', '运营中心-运营四部（女装1部）', '已确认', '', true, 'code_constant'),
    ('Arolina-CA', '运营中心-运营四部（女装1部）', '已确认', '', true, 'code_constant'),
    ('Arolina-MX', '运营中心-运营四部（女装1部）', '已确认', '', true, 'code_constant'),
    ('Riluence-US', '运营中心-运营四部（女装1部）', '已确认', '', true, 'code_constant'),
    -- 运营中心-运营五部（女装3部，业务已确认）
    ('Arolina-US', '运营中心-运营五部（女装3部）', '已确认', '', true, 'code_constant'),
    ('HOZIY-US', '运营中心-运营五部（女装3部）', '已确认', '', true, 'code_constant'),
    ('Mojituo-US', '运营中心-运营五部（女装3部）', '已确认', '', true, 'code_constant'),
    ('Mojituo-MX', '运营中心-运营五部（女装3部）', '已确认', '', true, 'code_constant'),
    ('Mojituo-CA', '运营中心-运营五部（女装3部）', '已确认', '', true, 'code_constant'),
    -- 已忽略：业务确认不归属任何运营部门（空壳 / 已停用 / 授权失败）
    ('Anrilita-BR', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('Arolina-BR', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('Camdoria-BR', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('得水-BR', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('HUSKARY-BR', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('Riluence-BR', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('Riluence-CA', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('Riluence-MX', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('Gracyoga-BR', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('Gracyoga-MX', NULL, '已忽略', '未开通市场，0 Listing', false, 'code_constant'),
    ('XIAOMOSHA-BE', NULL, '已忽略', '曾上架但已全部下架，在售 0', false, 'code_constant'),
    ('XIAOMOSHA-MX', NULL, '已忽略', '曾上架但已全部下架，在售 0', false, 'code_constant'),
    ('XIAOMOSHA-PL', NULL, '已忽略', '曾上架但已全部下架，在售 0', false, 'code_constant'),
    ('XIAOMOSHA-TR', NULL, '已忽略', '曾上架但已全部下架，在售 0', false, 'code_constant'),
    ('HUSKARY-CA', NULL, '已忽略', '已停用：FBA库存可用/预留/在途全为0，最后更新 2026-04-17', false, 'code_constant'),
    ('BhzHJ-BR', NULL, '待确认', '领星店铺授权失败(store status=2)，恢复后需业务重新定部门', false, 'code_constant'),
    ('BhzHJ-MX', NULL, '待确认', '领星店铺授权失败(store status=2)，恢复后需业务重新定部门', false, 'code_constant'),
    ('BhzHJ-US', NULL, '待确认', '领星店铺授权失败(store status=2)，恢复后需业务重新定部门', false, 'code_constant')
ON CONFLICT (store_name) DO NOTHING;

-- ---------------------------------------------------------------- 款号维度

CREATE TABLE IF NOT EXISTS mdm.style_department (
    style_code        text PRIMARY KEY,
    main_department   text,
    secondary_departments text NOT NULL DEFAULT '',
    department_count  integer,
    sales_90d         numeric(18, 4),
    dominant_share    numeric(8, 4),
    assignment_method text NOT NULL DEFAULT '',
    updated_at        timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE mdm.style_department IS
    '款号 → 部门维度（主部门 + 兼营部门）；款号不保证唯一部门，禁止用它替代店铺归属';
COMMENT ON COLUMN mdm.style_department.style_code IS
    '款号，对应 mdm.product_style.canonical_style_code';
COMMENT ON COLUMN mdm.style_department.main_department IS
    '主部门：该款近90天销量占比最高的部门；款跨部门时仅代表主导归属，不代表全部';
COMMENT ON COLUMN mdm.style_department.secondary_departments IS
    '兼营部门：除主部门外还经营该款的部门，顿号分隔；空串表示只属一个部门';
COMMENT ON COLUMN mdm.style_department.department_count IS
    '该款涉及的部门数；>1 说明款号跨部门，不能当作唯一部门使用';
COMMENT ON COLUMN mdm.style_department.sales_90d IS
    '生成该归属时统计的近90天销量';
COMMENT ON COLUMN mdm.style_department.dominant_share IS
    '主部门销量占比 0~1；用于判断“每款一个部门”是否成立';
COMMENT ON COLUMN mdm.style_department.assignment_method IS
    '归属依据：自动-单部门 / 自动-销量主导 / 需人工复核 / 无部门数据';

CREATE INDEX IF NOT EXISTS idx_style_department_main
    ON mdm.style_department (main_department);

-- ---------------------------------------------------------------- 只读出口视图

CREATE OR REPLACE VIEW mdm.v_store_department_conflict AS
SELECT
    d.store_name,
    d.department AS mapped_department,
    d.status,
    s.store_id
FROM mdm.store_department AS d
LEFT JOIN mdm.store AS s ON s.store_name = d.store_name
WHERE d.status <> '已确认' OR d.department IS NULL;

COMMENT ON VIEW mdm.v_store_department_conflict IS
    '店铺部门主数据不等于"已确认且有部门"的清单；有行时部门出口可能产生空值，需业务处理';

-- ---------------------------------------------------------------- 权限

GRANT SELECT, INSERT, UPDATE, DELETE ON mdm.store_department TO rw_sync;
GRANT SELECT, INSERT, UPDATE, DELETE ON mdm.style_department TO rw_sync;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_codex') THEN
        EXECUTE 'GRANT SELECT ON mdm.store_department TO ro_codex';
        EXECUTE 'GRANT SELECT ON mdm.style_department TO ro_codex';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_all') THEN
        EXECUTE 'GRANT SELECT ON mdm.store_department TO ro_all';
        EXECUTE 'GRANT SELECT ON mdm.style_department TO ro_all';
        EXECUTE 'GRANT SELECT ON mdm.v_store_department_conflict TO ro_all';
    END IF;
END $$;

COMMIT;
