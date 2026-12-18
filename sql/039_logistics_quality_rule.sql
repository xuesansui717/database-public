BEGIN;

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code, query_key,
    comparison_operator, threshold_value, failure_severity, owner_role, details
)
VALUES (
    'logistics_fact_nonempty', '物流货件事实非空',
    'dwd.fact_logistics_shipment', 'logistics_shipment',
    'logistics_fact_count', 'gte', 1, 'fail', 'logistics', '{}'::jsonb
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
