-- 供应商主数据迁入 mdm（2026-11-12，第一批：建主数据表 + 回填 + 映射）
--
-- 现状问题：供应商维度一直是 `dwd.dim_lingxing_supplier`（101→105 行），而 `mdm` 里没有
-- supplier——违反 AGENTS §10.4「内部实体用公司内部 ID，来源 ID 只作 mdm.entity_xref 映射键」。
--
-- 本迁移做四件事（**不动 dwd 侧**，避免与正在运行的同步抢写）：
--   1) 建 `mdm.supplier`（内部 ID + `source_supplier_id` = 领星 ID）与
--      `mdm.supplier_payment`（银行账户类，财务敏感，只授 rw_sync）；
--   2) 从 dwd 现有维度/敏感表回填；
--   3) 写 `mdm.entity_xref`（source_entity_type='supplier'，source_record_id=领星 supplier_id）；
--   4) 把机器人 FDW 视图 `supplier_ro.supplier_list` 改为读 `mdm.supplier`。
--
-- 拆成两个迁移的理由：dwd 侧表要等代码改成写 mdm 之后再降级为视图（迁移 106），
-- 否则 07:00 那班 `sync-purchase` 会写到一个已变成视图的对象上直接失败。
BEGIN;

-- 1) 主数据表
CREATE TABLE IF NOT EXISTS mdm.supplier (
    supplier_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL,
    source_supplier_id bigint NOT NULL,
    supplier_code text,
    supplier_name text NOT NULL,
    link_man text,
    tel_phone text,
    email text,
    status integer,
    status_text text,
    is_delete integer NOT NULL DEFAULT 0,
    level_text text,
    settlement_type_text text,
    period_config_key text,
    period_config_text text,
    wid bigint,
    w_name text,
    receipt_wid bigint,
    receipt_wid_text text,
    credit_code text,
    address_all text,
    remark text,
    settlement_description text,
    prepay_percent numeric(9, 4),
    payment_method_text text,
    purchaser_id bigint,
    purchaser_id_text text,
    employees integer,
    employees_text text,
    pc_name text,
    contract_template_id bigint,
    contract_template_name text,
    qq text,
    url text,
    fax text,
    customer_supplier_id text,
    raw_id bigint,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE mdm.supplier IS
    '供应商主数据（公司口径）。supplier_id 为内部 ID；source_supplier_id 是领星系统供应商 ID，仅作来源键，见 mdm.entity_xref';
COMMENT ON COLUMN mdm.supplier.settlement_type_text IS
    '结算方式，取领星 settlement_method_text（列名沿用历史叫法 type）';

CREATE UNIQUE INDEX IF NOT EXISTS uk_mdm_supplier_source
    ON mdm.supplier (source_account_id, source_supplier_id);
CREATE INDEX IF NOT EXISTS idx_mdm_supplier_code ON mdm.supplier (supplier_code);
CREATE INDEX IF NOT EXISTS idx_mdm_supplier_name ON mdm.supplier (supplier_name);
CREATE INDEX IF NOT EXISTS idx_mdm_supplier_raw ON mdm.supplier (raw_id);

-- 2) 财务敏感子表（与 dwd 侧同结构，主键改为内部 ID）
CREATE TABLE IF NOT EXISTS mdm.supplier_payment (
    supplier_id bigint PRIMARY KEY REFERENCES mdm.supplier (supplier_id) ON DELETE CASCADE,
    account_name text,
    open_bank text,
    bank_card_number text,
    payment_account_group jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE mdm.supplier_payment IS
    '供应商银行收款账户。财务敏感：只授 rw_sync 与管理账号，不进 ads/ads_cn/业务，也不进 supplier_ro FDW';

GRANT SELECT ON mdm.supplier TO rw_sync, ro_metabase, ro_ai, ro_codex;
GRANT SELECT ON mdm.supplier_payment TO rw_sync;

-- 3) 回填主数据（来源：dwd 侧现有维度）
INSERT INTO mdm.supplier (
    source_account_id, source_supplier_id, supplier_code, supplier_name,
    link_man, tel_phone, email, status, status_text, is_delete,
    level_text, settlement_type_text, period_config_key, period_config_text,
    wid, w_name, receipt_wid, receipt_wid_text, credit_code, address_all, remark,
    settlement_description, prepay_percent, payment_method_text,
    purchaser_id, purchaser_id_text, employees, employees_text, pc_name,
    contract_template_id, contract_template_name, qq, url, fax, customer_supplier_id, raw_id,
    first_seen_at, last_seen_at
)
SELECT
    d.source_account_id, d.supplier_id, d.supplier_code, d.supplier_name,
    d.link_man, d.tel_phone, d.email, d.status, d.status_text, d.is_delete,
    d.level_text, d.settlement_type_text, d.period_config_key, d.period_config_text,
    d.wid, d.w_name, d.receipt_wid, d.receipt_wid_text, d.credit_code, d.address_all, d.remark,
    d.settlement_description, d.prepay_percent, d.payment_method_text,
    d.purchaser_id, d.purchaser_id_text, d.employees, d.employees_text, d.pc_name,
    d.contract_template_id, d.contract_template_name, d.qq, d.url, d.fax, d.customer_supplier_id, d.raw_id,
    d.first_seen_at, d.last_seen_at
FROM dwd.dim_lingxing_supplier AS d
ON CONFLICT (source_account_id, source_supplier_id) DO NOTHING;

-- 4) 回填敏感子表（dwd.supplier_id 是领星 ID，这里换成内部 ID）
INSERT INTO mdm.supplier_payment (
    supplier_id, account_name, open_bank, bank_card_number, payment_account_group,
    raw_id, first_seen_at, last_seen_at
)
SELECT s.supplier_id, p.account_name, p.open_bank, p.bank_card_number,
       p.payment_account_group, p.raw_id, p.first_seen_at, p.last_seen_at
FROM dwd.dim_lingxing_supplier_payment AS p
JOIN mdm.supplier AS s ON s.source_supplier_id = p.supplier_id
ON CONFLICT (supplier_id) DO NOTHING;

-- 5) 来源映射（领星 supplier_id → 内部 supplier_id）
INSERT INTO mdm.entity_xref (
    entity_type, entity_id, source_system_id, source_account_id,
    source_entity_type, source_record_id, source_business_code,
    is_current
)
SELECT 'supplier', s.supplier_id, 1, s.source_account_id,
       'supplier', s.source_supplier_id::text, s.supplier_code,
       true
FROM mdm.supplier AS s
ON CONFLICT DO NOTHING;

-- 6) 机器人 FDW 视图改读 mdm（字段与原先一致，外部机器人无感）
CREATE OR REPLACE VIEW supplier_ro.supplier_list AS
SELECT supplier_id,
       supplier_code,
       supplier_name,
       link_man,
       status_text,
       level_text,
       settlement_type_text,
       w_name
FROM mdm.supplier
WHERE is_delete = 0;

COMMENT ON VIEW supplier_ro.supplier_list IS
    '机器人 FDW 只读视图：供应商列表（读 mdm.supplier，2026-11-12 起）';

-- 7) 断言
DO $$
DECLARE
    v_mdm integer;
    v_dwd integer;
    v_xref integer;
    v_role text;
BEGIN
    SELECT count(*) INTO v_mdm FROM mdm.supplier WHERE is_delete = 0;
    SELECT count(*) INTO v_dwd FROM dwd.dim_lingxing_supplier WHERE is_delete = 0;
    IF v_mdm <> v_dwd THEN
        RAISE EXCEPTION '供应商回填不完整: mdm=% dwd=%', v_mdm, v_dwd;
    END IF;

    SELECT count(*) INTO v_xref FROM mdm.entity_xref
     WHERE source_entity_type = 'supplier' AND is_current;
    IF v_xref <> v_mdm THEN
        RAISE EXCEPTION '供应商 xref 映射缺失: xref=% mdm=%', v_xref, v_mdm;
    END IF;

    FOREACH v_role IN ARRAY ARRAY['ro_metabase', 'ro_ai', 'ro_codex'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role)
           AND has_table_privilege(v_role, 'mdm.supplier_payment', 'SELECT') THEN
            RAISE EXCEPTION '% 不得读取 mdm.supplier_payment（财务敏感）', v_role;
        END IF;
    END LOOP;
END;
$$;

COMMIT;
