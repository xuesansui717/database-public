BEGIN;

-- STG 始终表示货代接口本身返回的轨迹；尾程结果作为独立 DWD 事件保存。
ALTER TABLE stg.logistics_shipment
    ADD COLUMN IF NOT EXISTS tracking_source text NOT NULL DEFAULT 'provider';

-- 当前事实记录最终按事件时间选中的轨迹来源。
ALTER TABLE dwd.fact_logistics_shipment
    ADD COLUMN IF NOT EXISTS latest_tracking_source text NOT NULL DEFAULT 'provider';

-- 同一段轨迹文本可能被不同来源观察到，来源属于事件幂等键的一部分。
ALTER TABLE dwd.fact_logistics_tracking_event
    ADD COLUMN IF NOT EXISTS tracking_source text NOT NULL DEFAULT 'provider';

ALTER TABLE stg.logistics_shipment
    DROP CONSTRAINT IF EXISTS ck_logistics_stg_tracking_source;
ALTER TABLE stg.logistics_shipment
    ADD CONSTRAINT ck_logistics_stg_tracking_source
    CHECK (tracking_source IN ('provider', 'ups_tail_windows', '17track_frontend'));

ALTER TABLE dwd.fact_logistics_shipment
    DROP CONSTRAINT IF EXISTS ck_logistics_fact_tracking_source;
ALTER TABLE dwd.fact_logistics_shipment
    ADD CONSTRAINT ck_logistics_fact_tracking_source
    CHECK (
        latest_tracking_source IN (
            'provider', 'ups_tail_windows', '17track_frontend'
        )
    );

ALTER TABLE dwd.fact_logistics_tracking_event
    DROP CONSTRAINT IF EXISTS ck_logistics_event_tracking_source;
ALTER TABLE dwd.fact_logistics_tracking_event
    ADD CONSTRAINT ck_logistics_event_tracking_source
    CHECK (tracking_source IN ('provider', 'ups_tail_windows', '17track_frontend'));

ALTER TABLE dwd.fact_logistics_tracking_event
    DROP CONSTRAINT IF EXISTS uk_logistics_tracking_event;
ALTER TABLE dwd.fact_logistics_tracking_event
    ADD CONSTRAINT uk_logistics_tracking_event
    UNIQUE (logistics_fact_id, tracking_source, tracking_hash);

CREATE INDEX IF NOT EXISTS idx_logistics_tracking_event_source_time
    ON dwd.fact_logistics_tracking_event (
        tracking_source,
        event_at DESC NULLS LAST
    );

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
        latest_tracking_source,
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
    max(f.last_seen_at) AS last_synced_at,
    tr.latest_tracking_source AS tracking_source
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
    tr.latest_tracking_source,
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
    '自动录入'::text AS "录入方式",
    CASE
        WHEN tracking_source IS NULL THEN NULL
        WHEN tracking_source = 'ups_tail_windows' THEN 'UPS尾程（Windows）'
        WHEN tracking_source = '17track_frontend' THEN '17TRACK前端'
        ELSE '货代轨迹'
    END AS "轨迹来源"
FROM ads.logistics_shipment_overview;

COMMENT ON COLUMN stg.logistics_shipment.tracking_source IS
    'STG轨迹来源；当前货代原始层固定为 provider';
COMMENT ON COLUMN dwd.fact_logistics_shipment.latest_tracking_source IS
    '当前轨迹来源：provider=货代，ups_tail_windows=Windows UPS尾程';
COMMENT ON COLUMN dwd.fact_logistics_tracking_event.tracking_source IS
    '轨迹事件来源；与轨迹文本哈希共同构成来源内幂等键';
COMMENT ON VIEW ads.logistics_shipment_overview IS
    '按 FBA 汇总的物流当前状态，含当前轨迹来源，供报表/API 使用';
COMMENT ON VIEW ads_cn."物流货件总览" IS
    '多货代物流当前状态中文视图，含货代/UPS尾程轨迹来源';

COMMIT;
