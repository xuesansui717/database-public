-- 供应商主数据迁入 mdm（2026-11-12，第二批：dwd 侧降级为兼容视图）
--
-- 前置：迁移 105 已建 `mdm.supplier` / `mdm.supplier_payment` 并回填 + 写 entity_xref，
-- 代码（`sync_lingxing_supplier.py`）已改为写 mdm，质量规则也已改读 mdm。
-- 本迁移收尾：
--   1) `dwd.dim_lingxing_supplier` 表 → **同名兼容视图**（`supplier_id` = 领星 ID），
--      保证仍按"领星 supplier_id"写查询的老脚本/临时 SQL 不破；
--   2) 删除 `dwd.dim_lingxing_supplier_payment`（敏感信息已在 `mdm.supplier_payment`）；
--   3) 断言：dwd 侧不再是表、敏感子表不可被 ro_* 读取、视图行数 = mdm 行数。
-- 此时 `supplier_ro.supplier_list` 已在 105 指向 `mdm.supplier`，不受本次改表影响。
BEGIN;

ALTER TABLE dwd.dim_lingxing_supplier RENAME TO dim_lingxing_supplier_legacy;

CREATE VIEW dwd.dim_lingxing_supplier AS
SELECT
    source_supplier_id AS supplier_id,
    supplier_code,
    supplier_name,
    link_man,
    tel_phone,
    email,
    status,
    status_text,
    is_delete,
    level_text,
    settlement_type_text,
    period_config_key,
    period_config_text,
    wid,
    w_name,
    receipt_wid,
    receipt_wid_text,
    credit_code,
    address_all,
    remark,
    settlement_description,
    prepay_percent,
    payment_method_text,
    purchaser_id,
    purchaser_id_text,
    employees,
    employees_text,
    pc_name,
    contract_template_id,
    contract_template_name,
    qq,
    url,
    fax,
    customer_supplier_id,
    source_account_id,
    raw_id,
    first_seen_at,
    last_seen_at
FROM mdm.supplier;

COMMENT ON VIEW dwd.dim_lingxing_supplier IS
    '兼容视图：供应商维度（supplier_id 为领星 ID，指向 mdm.supplier.source_supplier_id）。主数据以 mdm.supplier 为准，内部 ID 见 mdm.entity_xref';

GRANT SELECT ON dwd.dim_lingxing_supplier TO rw_sync;

DROP TABLE dwd.dim_lingxing_supplier_legacy;
DROP TABLE IF EXISTS dwd.dim_lingxing_supplier_payment;

DO $$
DECLARE
    v_kind "char";
    v_view_rows integer;
    v_mdm_rows integer;
    v_role text;
BEGIN
    SELECT relkind INTO v_kind FROM pg_class
     WHERE oid = 'dwd.dim_lingxing_supplier'::regclass;
    IF v_kind <> 'v' THEN
        RAISE EXCEPTION 'dwd.dim_lingxing_supplier 应为视图，实际 relkind=%', v_kind;
    END IF;

    IF to_regclass('dwd.dim_lingxing_supplier_payment') IS NOT NULL THEN
        RAISE EXCEPTION 'dwd.dim_lingxing_supplier_payment 应已删除（敏感信息已迁 mdm）';
    END IF;

    SELECT count(*) INTO v_view_rows FROM dwd.dim_lingxing_supplier;
    SELECT count(*) INTO v_mdm_rows FROM mdm.supplier;
    IF v_view_rows <> v_mdm_rows THEN
        RAISE EXCEPTION '兼容视图与 mdm 行数不一致: view=% mdm=%', v_view_rows, v_mdm_rows;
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
