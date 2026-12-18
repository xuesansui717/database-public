-- 供应商维度补字段 + 财务敏感信息隔离（2026-11-12）
--
-- 背景：`dwd.dim_lingxing_supplier` 有 101 行，但关键属性几乎全空——原因是
-- ①三个字段**映射漏了**（API `contact_person`/`contact_number`/`address_full`
--   未写入 `link_man`/`tel_phone`/`address_all`）；
-- ②一个**字段名写错**（API 是 `settlement_method_text`，表里叫 `settlement_type_text`，
--   所以 101 家全部为空）；
-- ③另有十来个接口字段（预付比例、支付方式、采购方、规模、合同模板等）**没建列**；
-- ④银行账户类字段（户名/开户行/卡号/收款账户组）属于财务敏感，不能混在通用维度里。
--
-- 实测（2026-11-12，接口 `/erp/sc/data/local_inventory/supplier`）：
-- 共 105 家供应商、39 个字段；原始 payload 里 contact_person 77 家有值、
-- contact_number 73、address_full 75、settlement_method_text 101、
-- prepay_percent 101、payment_method_text 65、account_name 91、open_bank 90。
--
-- 本迁移只加列与新建敏感子表，不改已有列名：
-- * `settlement_type_text` 保留原名（`supplier_ro.supplier_list` 依赖它），
--   只把语义澄清为"来自 API 的 settlement_method_text"；
-- * 敏感字段单独落 `dwd.dim_lingxing_supplier_payment`，**不授任何 ro_* 角色**
--   （`ro_metabase`/`ro_codex` 能读 `ads`/`ads_cn`/`业务`，将来某个视图一旦引用就会泄露）。
BEGIN;

-- 1) 通用（非敏感）属性补列
ALTER TABLE dwd.dim_lingxing_supplier
    ADD COLUMN IF NOT EXISTS settlement_description text,
    ADD COLUMN IF NOT EXISTS period_config_key text,
    ADD COLUMN IF NOT EXISTS prepay_percent numeric(9, 4),
    ADD COLUMN IF NOT EXISTS payment_method_text text,
    ADD COLUMN IF NOT EXISTS purchaser_id bigint,
    ADD COLUMN IF NOT EXISTS purchaser_id_text text,
    ADD COLUMN IF NOT EXISTS employees integer,
    ADD COLUMN IF NOT EXISTS employees_text text,
    ADD COLUMN IF NOT EXISTS pc_name text,
    ADD COLUMN IF NOT EXISTS contract_template_id bigint,
    ADD COLUMN IF NOT EXISTS contract_template_name text,  -- 取 API 的 template_name
    ADD COLUMN IF NOT EXISTS qq text,
    ADD COLUMN IF NOT EXISTS url text,
    ADD COLUMN IF NOT EXISTS fax text,
    ADD COLUMN IF NOT EXISTS customer_supplier_id text;

COMMENT ON COLUMN dwd.dim_lingxing_supplier.settlement_type_text IS
    '结算方式，取 API 的 settlement_method_text（列名历史原因叫 type）';
COMMENT ON COLUMN dwd.dim_lingxing_supplier.link_man IS '联系人，取 API 的 contact_person';
COMMENT ON COLUMN dwd.dim_lingxing_supplier.tel_phone IS '联系电话，取 API 的 contact_number';
COMMENT ON COLUMN dwd.dim_lingxing_supplier.address_all IS '详细地址，取 API 的 address_full';
COMMENT ON COLUMN dwd.dim_lingxing_supplier.prepay_percent IS '预付比例，取 API 的 prepay_percent';
COMMENT ON COLUMN dwd.dim_lingxing_supplier.contract_template_id IS
    '新采购合同模板 ID，取 API 的 template_id';

-- 2) 财务敏感信息单独存放：银行账户
CREATE TABLE IF NOT EXISTS dwd.dim_lingxing_supplier_payment (
    supplier_id bigint PRIMARY KEY,
    source_account_id bigint NOT NULL,
    account_name text,
    open_bank text,
    bank_card_number text,
    payment_account_group jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE dwd.dim_lingxing_supplier_payment IS
    '供应商银行收款账户（户名/开户行/卡号/收款账户组）。财务敏感：只授 rw_sync 与管理账号，不进 ads/ads_cn/业务，也不进 supplier_ro FDW';
COMMENT ON COLUMN dwd.dim_lingxing_supplier_payment.payment_account_group IS
    'API payment_account_group 原样 JSON 数组（可含多个收款账户，含默认账户标记）';

-- 只给同步账号与管理员；刻意不给 ro_metabase / ro_codex / ro_ai
GRANT SELECT ON dwd.dim_lingxing_supplier_payment TO rw_sync;

-- 3) 断言：敏感表不得被只读角色读到
DO $$
DECLARE
    v_role text;
BEGIN
    FOREACH v_role IN ARRAY ARRAY['ro_metabase', 'ro_ai', 'ro_codex'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role)
           AND has_table_privilege(v_role, 'dwd.dim_lingxing_supplier_payment', 'SELECT') THEN
            RAISE EXCEPTION '% 不得读取 dwd.dim_lingxing_supplier_payment（财务敏感）', v_role;
        END IF;
    END LOOP;

    IF NOT has_table_privilege('rw_sync', 'dwd.dim_lingxing_supplier_payment', 'SELECT') THEN
        RAISE EXCEPTION 'rw_sync 需要能读 dwd.dim_lingxing_supplier_payment（同步要用）';
    END IF;
END;
$$;

COMMIT;
