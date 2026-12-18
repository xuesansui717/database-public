-- 领星「发货单」(系统TO/SP发货单号)：保存发货单头及其关联FBA货件。
BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint,
    source_key_fields, settings
)
SELECT source_system_id, 'inbound_shipment', '领星发货单',
       '/erp/sc/routing/storage/shipment/getInboundShipmentList',
       ARRAY['id'],
       '{"grain":"one inbound shipment with related FBA numbers","initial_backfill_months":4,"page_size":20}'::jsonb
FROM meta.source_system WHERE source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name, endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields, settings = EXCLUDED.settings,
    enabled = true, updated_at = now();

INSERT INTO meta.sync_job (source_code, job_code, job_name, endpoint, target_table,
                           schedule_expression, settings)
VALUES ('lingxing', 'lingxing_inbound_shipment', '领星发货单同步',
        '/erp/sc/routing/storage/shipment/getInboundShipmentList',
        'dwd.fact_lingxing_inbound_shipment', 'daily 01:00 Asia/Shanghai',
        '{"mode":"rolling_creation_window","initial_backfill_months":4,"page_size":20}'::jsonb)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name, endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table, settings = EXCLUDED.settings,
    enabled = true, updated_at = now();

CREATE TABLE IF NOT EXISTS stg.lingxing_inbound_shipment (
    inbound_shipment_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    shipment_sn text,
    shipment_status text,
    create_time timestamptz,
    update_time timestamptz,
    gmt_create timestamptz,
    gmt_modified timestamptz,
    remark text,
    wid bigint,
    warehouse_name text,
    create_user text,
    principal_user text,
    logistics_channel_name text,
    logistics_provider_id bigint,
    logistics_provider_name text,
    relate_list jsonb NOT NULL DEFAULT '[]'::jsonb,
    not_relate_list jsonb NOT NULL DEFAULT '[]'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE TABLE IF NOT EXISTS stg.lingxing_inbound_shipment_relation (
    inbound_shipment_relation_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    inbound_shipment_stg_id bigint NOT NULL REFERENCES stg.lingxing_inbound_shipment(inbound_shipment_stg_id) ON DELETE CASCADE,
    fba_number text NOT NULL,
    sid bigint,
    store_name text,
    msku text,
    sku text,
    asin text,
    quantity integer,
    source_payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (inbound_shipment_stg_id, fba_number)
);

CREATE INDEX IF NOT EXISTS idx_stg_inbound_shipment_sn
    ON stg.lingxing_inbound_shipment (shipment_sn);
CREATE INDEX IF NOT EXISTS idx_stg_inbound_relation_fba
    ON stg.lingxing_inbound_shipment_relation (fba_number);

CREATE TABLE IF NOT EXISTS dwd.fact_lingxing_inbound_shipment (
    inbound_shipment_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    shipment_sn text,
    shipment_status text,
    create_time timestamptz,
    update_time timestamptz,
    gmt_create timestamptz,
    gmt_modified timestamptz,
    remark text,
    wid bigint,
    warehouse_name text,
    create_user text,
    principal_user text,
    logistics_channel_name text,
    logistics_provider_id bigint,
    logistics_provider_name text,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE TABLE IF NOT EXISTS dwd.bridge_lingxing_inbound_shipment_fba (
    inbound_shipment_fba_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    inbound_shipment_id bigint NOT NULL REFERENCES dwd.fact_lingxing_inbound_shipment(inbound_shipment_id) ON DELETE CASCADE,
    fba_number text NOT NULL,
    fba_shipment_id bigint REFERENCES dwd.fact_fba_shipment(fba_shipment_id),
    sid bigint,
    store_name text,
    msku text,
    sku text,
    asin text,
    quantity integer,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (inbound_shipment_id, fba_number)
);

CREATE INDEX IF NOT EXISTS idx_bridge_inbound_fba_number
    ON dwd.bridge_lingxing_inbound_shipment_fba (fba_number);
CREATE INDEX IF NOT EXISTS idx_bridge_inbound_shipment_id
    ON dwd.bridge_lingxing_inbound_shipment_fba (inbound_shipment_id);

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
    i.last_seen_at AS synced_at
FROM dwd.fact_lingxing_inbound_shipment i
LEFT JOIN dwd.bridge_lingxing_inbound_shipment_fba b
  ON b.inbound_shipment_id = i.inbound_shipment_id
GROUP BY i.inbound_shipment_id;

CREATE OR REPLACE VIEW ads.fba_shipment_inbound_number AS
SELECT
    b.fba_number,
    string_agg(DISTINCT i.shipment_sn, ', ' ORDER BY i.shipment_sn) AS shipment_sn,
    count(DISTINCT i.inbound_shipment_id) AS inbound_shipment_count,
    max(i.update_time) AS latest_update_time,
    max(i.last_seen_at) AS synced_at
FROM dwd.bridge_lingxing_inbound_shipment_fba b
JOIN dwd.fact_lingxing_inbound_shipment i
  ON i.inbound_shipment_id = b.inbound_shipment_id
WHERE NULLIF(btrim(i.shipment_sn), '') IS NOT NULL
GROUP BY b.fba_number;

CREATE OR REPLACE VIEW ads_cn."发货单列表" AS
SELECT
    shipment_sn AS "系统TO_发货单号",
    CASE shipment_status
        WHEN '1' THEN '待审核' WHEN '2' THEN '已审核'
        WHEN '3' THEN '已发货' WHEN '4' THEN '已完成'
        WHEN '0' THEN '草稿' ELSE shipment_status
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
    synced_at AS "数据刷新时间"
FROM ads.inbound_shipment_overview;

CREATE OR REPLACE VIEW ads_cn."FBA系统TO映射" AS
SELECT fba_number AS "FBA号", shipment_sn AS "系统TO_发货单号",
       inbound_shipment_count AS "发货单数量", latest_update_time AS "更新时间",
       synced_at AS "数据刷新时间"
FROM ads.fba_shipment_inbound_number;

COMMENT ON VIEW ads.inbound_shipment_overview IS '领星发货单头及其关联FBA货件，系统TO来源为shipment_sn';
COMMENT ON VIEW ads.fba_shipment_inbound_number IS 'FBA货件到领星系统TO/SP发货单号的映射';
GRANT SELECT ON ads.inbound_shipment_overview, ads.fba_shipment_inbound_number TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."发货单列表", ads_cn."FBA系统TO映射" TO ro_metabase, ro_ai;

COMMIT;
