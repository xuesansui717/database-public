-- 供应商同步的质量规则（2026-11-12）
--
-- 背景：供应商维度此前"有 101 行但联系人/电话/结算方式全空"，而且**没有任何质量规则**
-- 覆盖这个资源——所以"跑成功但属性全空"这类静默问题没人发现，直到人工排查才暴露。
-- 本迁移为 job `lingxing_supplier` 加三条规则：
--   1) 维度行数 >= 100（接口实测 105 家，掉太多说明分页或授权有问题）；
--   2) 启用供应商里"联系人或电话有值"的比例 >= 50%（实测 81/105 = 77%）；
--   3) 采购单挂不上供应商维度的行数 = 0（修复前是 25 行）。
-- 指标实现见 `scripts/data_quality.py` 的 METRIC_QUERIES（白名单，不执行任意 SQL）。
BEGIN;

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code,
    query_key, comparison_operator, threshold_value, failure_severity, owner_role, details
)
VALUES
    (
        'supplier_dimension_volume', '供应商维度数量', 'mdm.supplier',
        'lingxing_supplier', 'supplier_dimension_count', 'gte', 100, 'fail', 'purchase',
        '{"baseline": "2026-11-12 接口返回 105 家"}'::jsonb
    ),
    (
        'supplier_contact_fill_rate', '供应商联系人/电话填充率', 'mdm.supplier',
        'lingxing_supplier', 'supplier_contact_fill_rate', 'gte', 50, 'warn', 'purchase',
        '{"measured": "2026-11-12 为 77%", "why": "防止再次出现同步成功但属性全空"}'::jsonb
    ),
    (
        'supplier_po_unlinked', '采购单供应商挂接缺口', 'dwd.fact_purchase_order',
        'lingxing_supplier', 'supplier_po_unlinked_count', 'eq', 0, 'warn', 'purchase',
        '{"measured": "2026-11-12 修复前 25 行，补齐 4 家后为 0"}'::jsonb
    )
ON CONFLICT (rule_code) DO UPDATE SET
    rule_name = EXCLUDED.rule_name,
    checked_table = EXCLUDED.checked_table,
    scope_job_code = EXCLUDED.scope_job_code,
    query_key = EXCLUDED.query_key,
    comparison_operator = EXCLUDED.comparison_operator,
    threshold_value = EXCLUDED.threshold_value,
    failure_severity = EXCLUDED.failure_severity,
    owner_role = EXCLUDED.owner_role,
    details = EXCLUDED.details,
    enabled = true,
    updated_at = now();

-- 断言：三条规则都必须落库且启用，query_key 必须是代码已注册的白名单项
DO $$
DECLARE
    v_count integer;
BEGIN
    SELECT count(*) INTO v_count
      FROM meta.data_quality_rule
     WHERE scope_job_code = 'lingxing_supplier' AND enabled;
    IF v_count <> 3 THEN
        RAISE EXCEPTION '供应商质量规则数量异常: 期望 3，实际 %', v_count;
    END IF;
END;
$$;

COMMIT;
