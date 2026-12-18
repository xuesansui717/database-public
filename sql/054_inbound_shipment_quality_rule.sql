-- 为领星发货单同步增加受控质量检查。
BEGIN;

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code, query_key,
    comparison_operator, threshold_value, failure_severity, owner_role, details
)
VALUES (
    'inbound_shipment_fact_nonempty', '发货单事实非空',
    'dwd.fact_lingxing_inbound_shipment', 'lingxing_inbound_shipment',
    'inbound_shipment_fact_count', 'gte', 1, 'fail', 'logistics',
    '{"description":"领星发货单首次或日常同步完成后，当前事实必须至少保留一条记录"}'::jsonb
)
ON CONFLICT (rule_code) DO UPDATE
SET rule_name = EXCLUDED.rule_name,
    checked_table = EXCLUDED.checked_table,
    scope_job_code = EXCLUDED.scope_job_code,
    query_key = EXCLUDED.query_key,
    comparison_operator = EXCLUDED.comparison_operator,
    threshold_value = EXCLUDED.threshold_value,
    failure_severity = EXCLUDED.failure_severity,
    owner_role = EXCLUDED.owner_role,
    details = EXCLUDED.details,
    updated_at = now();

COMMIT;
