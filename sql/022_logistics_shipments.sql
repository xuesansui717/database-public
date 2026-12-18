-- 022_logistics_shipments.sql
-- 多货代物流履约：原始数据复用 ods.source_api_raw，新增统一明细、原子事实、
-- 跟踪号/轨迹事件历史，以及面向业务的 FBA 汇总视图。

BEGIN;

-- ---------------------------------------------------------------------------
-- 来源与任务元数据
-- ---------------------------------------------------------------------------

INSERT INTO meta.source_system (source_code, source_name)
VALUES ('logistics', '多货代物流系统')
ON CONFLICT (source_code) DO UPDATE
SET source_name = EXCLUDED.source_name,
    enabled = true,
    updated_at = now();

WITH source AS (
    SELECT source_system_id
    FROM meta.source_system
    WHERE source_code = 'logistics'
),
accounts(account_code, account_name, kind) AS (
    VALUES
        ('lfgjwl',   '聆风',   'parcelos'),
        ('angtai',   '昂泰',   'parcelos'),
        ('sxt',      '深鑫通', 'parcelos'),
        ('fangtuo',  '方拓',   'parcelos'),
        ('maichuang','迈创',   'parcelos'),
        ('chhto',    '长河',   'chhto'),
        ('zebra',    '斑马',   'itdida'),
        ('hengyuan', '珩远',   'hengyuan')
)
INSERT INTO meta.source_account (
    source_system_id,
    account_code,
    account_name,
    settings
)
SELECT
    source.source_system_id,
    accounts.account_code,
    accounts.account_name,
    jsonb_build_object('kind', accounts.kind)
FROM source
CROSS JOIN accounts
ON CONFLICT (source_system_id, account_code) DO UPDATE
SET account_name = EXCLUDED.account_name,
    enabled = true,
    settings = meta.source_account.settings || EXCLUDED.settings,
    updated_at = now();

WITH source AS (
    SELECT source_system_id
    FROM meta.source_system
    WHERE source_code = 'logistics'
)
INSERT INTO meta.source_resource (
    source_system_id,
    resource_code,
    resource_name,
    endpoint,
    source_key_fields,
    settings
)
SELECT
    source_system_id,
    'shipment',
    '货代物流单',
    'multiple-provider-apis',
    ARRAY['source_record_id', 'fba_no'],
    '{"grain":"provider source record + FBA","window_days":90}'::jsonb
FROM source
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    enabled = true,
    settings = meta.source_resource.settings || EXCLUDED.settings,
    updated_at = now();

INSERT INTO meta.sync_job (
    source_code,
    job_code,
    job_name,
    endpoint,
    target_table,
    schedule_expression,
    settings
)
VALUES (
    'logistics',
    'logistics_shipment',
    '同步八家货代物流单',
    'multiple-provider-apis',
    'dwd.fact_logistics_shipment',
    '0 8 * * *; 30 12 * * *',
    '{
      "mode":"rolling_window",
      "window_days":90,
      "providers":["lfgjwl","angtai","sxt","fangtuo","maichuang","chhto","zebra","hengyuan"],
      "preserve_existing_on_blank":true,
      "tracking_monotonic":true
    }'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET source_code = EXCLUDED.source_code,
    job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    enabled = true,
    settings = EXCLUDED.settings,
    updated_at = now();

-- ---------------------------------------------------------------------------
-- STG：货代统一字段。缺 FBA/取消单仍保留，不能因业务问题丢弃原始数据。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS stg.logistics_shipment (
    logistics_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_system_id smallint NOT NULL
        REFERENCES meta.source_system(source_system_id),
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    provider_code text NOT NULL,
    provider_name text NOT NULL,
    shipment_no text,
    customer_no text,
    fba_no text,
    reference_no text,
    carrier_tracking_no text,
    service_channel text,
    shipment_status text,
    is_cancelled boolean NOT NULL DEFAULT false,
    latest_tracking text,
    latest_tracking_at timestamptz,
    depot text,
    warehouse_code text,
    warehouse_name text,
    country_code text,
    postal_code text,
    pieces numeric(20, 6),
    actual_weight numeric(20, 6),
    chargeable_weight numeric(20, 6),
    volume_cbm numeric(20, 6),
    amount numeric(20, 6),
    currency_code text,
    shipping_at timestamptz,
    source_created_at timestamptz,
    received_at timestamptz,
    picked_at timestamptz,
    expected_arrival_at timestamptz,
    delivered_at timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uk_logistics_stg_source_fba
    ON stg.logistics_shipment (
        source_account_id,
        source_record_id,
        (COALESCE(fba_no, ''))
    );

CREATE INDEX IF NOT EXISTS idx_logistics_stg_fba
    ON stg.logistics_shipment (fba_no)
    WHERE fba_no IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_logistics_stg_tracking_time
    ON stg.logistics_shipment (latest_tracking_at DESC);

-- ---------------------------------------------------------------------------
-- DWD：一家货代的一张来源货件单对应一个 FBA，是物流履约的最低业务粒度。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dwd.fact_logistics_shipment (
    logistics_fact_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_system_id smallint NOT NULL
        REFERENCES meta.source_system(source_system_id),
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    fba_no text NOT NULL,
    provider_code text NOT NULL,
    provider_name text NOT NULL,
    shipment_no text,
    customer_no text,
    reference_no text,
    service_channel text,
    shipment_status text,
    is_cancelled boolean NOT NULL DEFAULT false,
    latest_tracking text,
    latest_tracking_at timestamptz,
    depot text,
    warehouse_code text,
    warehouse_name text,
    country_code text,
    postal_code text,
    pieces numeric(20, 6),
    actual_weight numeric(20, 6),
    chargeable_weight numeric(20, 6),
    volume_cbm numeric(20, 6),
    amount numeric(20, 6),
    currency_code text,
    shipping_at timestamptz,
    source_created_at timestamptz,
    received_at timestamptz,
    picked_at timestamptz,
    expected_arrival_at timestamptz,
    delivered_at timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_logistics_fact_fba
        CHECK (fba_no ~ '^FBA[A-Z0-9]+$'),
    CONSTRAINT uk_logistics_fact_source_fba
        UNIQUE (source_account_id, source_record_id, fba_no)
);

CREATE INDEX IF NOT EXISTS idx_logistics_fact_fba
    ON dwd.fact_logistics_shipment (fba_no);

CREATE INDEX IF NOT EXISTS idx_logistics_fact_provider_shipping
    ON dwd.fact_logistics_shipment (provider_code, shipping_at DESC);

CREATE INDEX IF NOT EXISTS idx_logistics_fact_tracking_time
    ON dwd.fact_logistics_shipment (latest_tracking_at DESC);

-- 一张货件可以有多个箱号/承运商跟踪号。只增不删，保留曾观察到的号码。
CREATE TABLE IF NOT EXISTS dwd.fact_logistics_tracking_number (
    tracking_number_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    logistics_fact_id bigint NOT NULL
        REFERENCES dwd.fact_logistics_shipment(logistics_fact_id)
        ON DELETE CASCADE,
    tracking_number text NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uk_logistics_tracking_number
        UNIQUE (logistics_fact_id, tracking_number)
);

CREATE INDEX IF NOT EXISTS idx_logistics_tracking_number_value
    ON dwd.fact_logistics_tracking_number (tracking_number);

-- 来源接口通常只返回“最新一条轨迹”。每次同步保存不同的最新快照，逐步积累事件历史。
-- event_at 能解析时按事件时间排序；不能解析的状态文本只作为无时间轨迹的兜底。
CREATE TABLE IF NOT EXISTS dwd.fact_logistics_tracking_event (
    tracking_event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    logistics_fact_id bigint NOT NULL
        REFERENCES dwd.fact_logistics_shipment(logistics_fact_id)
        ON DELETE CASCADE,
    event_at timestamptz,
    event_description text,
    tracking_text text NOT NULL,
    tracking_hash text NOT NULL,
    shipment_status text,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    first_observed_at timestamptz NOT NULL DEFAULT now(),
    last_observed_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uk_logistics_tracking_event
        UNIQUE (logistics_fact_id, tracking_hash)
);

CREATE INDEX IF NOT EXISTS idx_logistics_tracking_event_latest
    ON dwd.fact_logistics_tracking_event (
        logistics_fact_id,
        event_at DESC NULLS LAST,
        last_observed_at DESC
    );

-- ---------------------------------------------------------------------------
-- ADS：按 FBA 汇总当前状态。只汇总有效、未取消的原子事实。
-- ---------------------------------------------------------------------------

CREATE OR REPLACE VIEW ads.logistics_shipment_overview AS
WITH active AS (
    SELECT *
    FROM dwd.fact_logistics_shipment
    WHERE NOT is_cancelled
),
tracking_ranked AS (
    SELECT
        fba_no,
        latest_tracking,
        latest_tracking_at,
        last_seen_at,
        row_number() OVER (
            PARTITION BY fba_no
            ORDER BY
                (latest_tracking_at IS NOT NULL) DESC,
                latest_tracking_at DESC NULLS LAST,
                last_seen_at DESC,
                logistics_fact_id DESC
        ) AS tracking_rank
    FROM active
    WHERE NULLIF(btrim(latest_tracking), '') IS NOT NULL
),
tracking_numbers AS (
    SELECT
        f.fba_no,
        string_agg(
            DISTINCT n.tracking_number,
            E'\n' ORDER BY n.tracking_number
        ) AS carrier_tracking_no
    FROM active AS f
    JOIN dwd.fact_logistics_tracking_number AS n
      ON n.logistics_fact_id = f.logistics_fact_id
    GROUP BY f.fba_no
)
SELECT
    f.fba_no,
    max(f.shipping_at) AS shipping_at,
    string_agg(
        DISTINCT NULLIF(btrim(f.service_channel), ''),
        '; ' ORDER BY NULLIF(btrim(f.service_channel), '')
    ) AS service_channel,
    tr.latest_tracking,
    tr.latest_tracking_at,
    string_agg(
        DISTINCT f.provider_name,
        '; ' ORDER BY f.provider_name
    ) AS provider_name,
    tn.carrier_tracking_no,
    max(f.expected_arrival_at) AS expected_arrival_at,
    max(f.delivered_at) AS delivered_at,
    'automatic'::text AS input_method,
    count(*) AS source_record_count,
    max(f.last_seen_at) AS last_synced_at
FROM active AS f
LEFT JOIN tracking_ranked AS tr
  ON tr.fba_no = f.fba_no
 AND tr.tracking_rank = 1
LEFT JOIN tracking_numbers AS tn
  ON tn.fba_no = f.fba_no
GROUP BY
    f.fba_no,
    tr.latest_tracking,
    tr.latest_tracking_at,
    tn.carrier_tracking_no;

CREATE OR REPLACE VIEW ads_cn."物流货件总览" AS
SELECT
    fba_no AS "FBA单号",
    to_char(shipping_at AT TIME ZONE 'Asia/Shanghai', 'YYYY/MM/DD') AS "发货时间",
    service_channel AS "收货渠道",
    latest_tracking AS "轨迹信息",
    provider_name AS "货代",
    carrier_tracking_no AS "跟踪单号",
    to_char(expected_arrival_at AT TIME ZONE 'Asia/Shanghai', 'YYYY/MM/DD') AS "到港时间",
    to_char(delivered_at AT TIME ZONE 'Asia/Shanghai', 'YYYY/MM/DD') AS "签收时间",
    '自动录入'::text AS "录入方式"
FROM ads.logistics_shipment_overview;

-- ---------------------------------------------------------------------------
-- 注释与权限
-- ---------------------------------------------------------------------------

COMMENT ON TABLE stg.logistics_shipment IS
    '八家货代接口统一字段层；保留缺 FBA 和取消单，支持追溯与重放';
COMMENT ON TABLE dwd.fact_logistics_shipment IS
    '物流货件原子事实；粒度为货代账号+来源货件单+FBA';
COMMENT ON TABLE dwd.fact_logistics_tracking_number IS
    '货件箱级/承运商跟踪号明细；历史号码只增不删';
COMMENT ON TABLE dwd.fact_logistics_tracking_event IS
    '货件轨迹事件快照历史；按来源事件时间防止轨迹倒退';
COMMENT ON VIEW ads.logistics_shipment_overview IS
    '按 FBA 汇总的物流当前状态，供报表/API 使用';
COMMENT ON VIEW ads_cn."物流货件总览" IS
    '多货代物流当前状态中文视图，字段口径与现有飞书物流表一致';

COMMENT ON COLUMN dwd.fact_logistics_shipment.latest_tracking_at IS
    '从轨迹文本解析出的来源事件时间；当前轨迹只能向更晚时间推进';
COMMENT ON COLUMN dwd.fact_logistics_tracking_event.event_at IS
    '轨迹事件自身时间，不使用数据库写入时间代替';
COMMENT ON COLUMN dwd.fact_logistics_tracking_event.last_observed_at IS
    '最近一次在货代接口中观察到同一轨迹的时间';

GRANT SELECT, INSERT, UPDATE, DELETE
    ON stg.logistics_shipment,
       dwd.fact_logistics_shipment,
       dwd.fact_logistics_tracking_number,
       dwd.fact_logistics_tracking_event
    TO rw_sync;

GRANT USAGE, SELECT
    ON ALL SEQUENCES IN SCHEMA stg, dwd
    TO rw_sync;

GRANT SELECT ON ads.logistics_shipment_overview TO rw_sync, ro_metabase, ro_ai;
GRANT USAGE ON SCHEMA ads_cn TO rw_sync, ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."物流货件总览" TO rw_sync, ro_metabase, ro_ai;

COMMIT;
