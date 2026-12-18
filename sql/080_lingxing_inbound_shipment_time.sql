-- 领星发货单补齐真实发货时间：从已有原始响应回填，不重新请求历史接口。
BEGIN;

ALTER TABLE stg.lingxing_inbound_shipment
    ADD COLUMN IF NOT EXISTS shipment_time timestamptz;
ALTER TABLE dwd.fact_lingxing_inbound_shipment
    ADD COLUMN IF NOT EXISTS shipment_time timestamptz;

-- 优先精确到秒的 shipment_time_second，缺失时回退到 shipment_time。
UPDATE stg.lingxing_inbound_shipment AS target
SET shipment_time = CASE
    WHEN btrim(coalesce(target.source_payload->>'shipment_time_second', ''))
         ~ '^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?$'
        THEN (btrim(target.source_payload->>'shipment_time_second'))::timestamp
             AT TIME ZONE 'Asia/Shanghai'
    WHEN btrim(coalesce(target.source_payload->>'shipment_time', ''))
         ~ '^\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?$'
        THEN (btrim(target.source_payload->>'shipment_time'))::timestamp
             AT TIME ZONE 'Asia/Shanghai'
END
WHERE target.shipment_time IS NULL;

UPDATE dwd.fact_lingxing_inbound_shipment AS target
SET shipment_time = stg.shipment_time,
    updated_at = now()
FROM stg.lingxing_inbound_shipment AS stg
WHERE stg.source_account_id = target.source_account_id
  AND stg.source_record_id = target.source_record_id
  AND stg.shipment_time IS NOT NULL
  AND target.shipment_time IS DISTINCT FROM stg.shipment_time;

CREATE INDEX IF NOT EXISTS idx_fact_inbound_shipped_time
    ON dwd.fact_lingxing_inbound_shipment
       (shipment_time DESC, update_time DESC, inbound_shipment_id DESC)
    WHERE shipment_status = '1';

CREATE OR REPLACE VIEW ads.inbound_shipment_overview AS
SELECT
    i.inbound_shipment_id,
    i.source_record_id,
    i.shipment_sn,
    i.shipment_status,
    i.create_time,
    i.update_time,
    i.gmt_create,
    i.gmt_modified,
    i.remark,
    i.wid,
    i.warehouse_name,
    i.create_user,
    i.principal_user,
    i.logistics_channel_name,
    i.logistics_provider_id,
    i.logistics_provider_name,
    string_agg(DISTINCT b.fba_number, ', ' ORDER BY b.fba_number) AS fba_numbers,
    count(DISTINCT b.fba_number) AS fba_count,
    i.last_seen_at AS synced_at,
    i.shipment_time
FROM dwd.fact_lingxing_inbound_shipment i
LEFT JOIN dwd.bridge_lingxing_inbound_shipment_fba b
  ON b.inbound_shipment_id = i.inbound_shipment_id
GROUP BY i.inbound_shipment_id;

CREATE OR REPLACE VIEW ads_cn."发货单列表" AS
SELECT
    shipment_sn AS "系统TO_发货单号",
    CASE shipment_status
        WHEN '-1' THEN '待配货' WHEN '0' THEN '待发货'
        WHEN '1' THEN '已发货' WHEN '3' THEN '已作废'
        ELSE shipment_status
    END AS "发货单状态",
    warehouse_name AS "仓库",
    create_user AS "创建人",
    principal_user AS "负责人",
    logistics_channel_name AS "物流渠道",
    logistics_provider_name AS "物流商",
    fba_numbers AS "FBA号",
    fba_count AS "FBA数量",
    create_time AS "创建时间",
    update_time AS "更新时间",
    synced_at AS "数据刷新时间",
    shipment_time AS "发货时间"
FROM ads.inbound_shipment_overview;

COMMENT ON VIEW ads.inbound_shipment_overview IS '领星发货单头及其关联FBA货件，系统TO来源为shipment_sn';
COMMENT ON VIEW ads.fba_shipment_inbound_number IS 'FBA货件到领星系统TO/SP发货单号的映射';
GRANT SELECT ON ads.inbound_shipment_overview, ads.fba_shipment_inbound_number TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."发货单列表", ads_cn."FBA系统TO映射" TO ro_metabase, ro_ai;

COMMIT;
