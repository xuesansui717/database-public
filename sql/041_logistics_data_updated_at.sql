BEGIN;

-- “数据更新时间”表示当前轨迹文本第一次被平台观察到的时间。
-- 同一轨迹重复同步不会刷新；只有最终选中的轨迹内容变化后才推进。
CREATE OR REPLACE VIEW ads.logistics_shipment_overview AS
WITH active AS (
    SELECT *
    FROM dwd.fact_logistics_shipment
    WHERE NOT is_cancelled
),
tracking_ranked AS (
    SELECT
        fact.fba_no,
        fact.latest_tracking,
        fact.latest_tracking_at,
        fact.latest_tracking_source,
        fact.last_seen_at,
        COALESCE(observed.first_observed_at, fact.first_seen_at)
            AS data_updated_at,
        row_number() OVER (
            PARTITION BY fact.fba_no
            ORDER BY
                (fact.latest_tracking_at IS NOT NULL) DESC,
                fact.latest_tracking_at DESC NULLS LAST,
                fact.last_seen_at DESC,
                fact.logistics_fact_id DESC
        ) AS tracking_rank
    FROM active AS fact
    LEFT JOIN LATERAL (
        SELECT event.first_observed_at
        FROM dwd.fact_logistics_tracking_event AS event
        WHERE event.logistics_fact_id = fact.logistics_fact_id
          AND event.tracking_source = fact.latest_tracking_source
          AND event.tracking_text = fact.latest_tracking
        ORDER BY event.first_observed_at
        LIMIT 1
    ) AS observed ON true
    WHERE NULLIF(btrim(fact.latest_tracking), '') IS NOT NULL
),
tracking_numbers AS (
    SELECT
        fact.fba_no,
        string_agg(
            DISTINCT number.tracking_number,
            E'\n' ORDER BY number.tracking_number
        ) AS carrier_tracking_no
    FROM active AS fact
    JOIN dwd.fact_logistics_tracking_number AS number
      ON number.logistics_fact_id = fact.logistics_fact_id
    GROUP BY fact.fba_no
)
SELECT
    fact.fba_no,
    max(fact.shipping_at) AS shipping_at,
    string_agg(
        DISTINCT NULLIF(btrim(fact.service_channel), ''),
        '; ' ORDER BY NULLIF(btrim(fact.service_channel), '')
    ) AS service_channel,
    tracking.latest_tracking,
    tracking.latest_tracking_at,
    string_agg(
        DISTINCT fact.provider_name,
        '; ' ORDER BY fact.provider_name
    ) AS provider_name,
    numbers.carrier_tracking_no,
    max(fact.expected_arrival_at) AS expected_arrival_at,
    max(fact.delivered_at) AS delivered_at,
    'automatic'::text AS input_method,
    count(*) AS source_record_count,
    max(fact.last_seen_at) AS last_synced_at,
    tracking.latest_tracking_source AS tracking_source,
    tracking.data_updated_at
FROM active AS fact
LEFT JOIN tracking_ranked AS tracking
  ON tracking.fba_no = fact.fba_no
 AND tracking.tracking_rank = 1
LEFT JOIN tracking_numbers AS numbers
  ON numbers.fba_no = fact.fba_no
GROUP BY
    fact.fba_no,
    tracking.latest_tracking,
    tracking.latest_tracking_at,
    tracking.latest_tracking_source,
    tracking.data_updated_at,
    numbers.carrier_tracking_no;

CREATE OR REPLACE VIEW ads_cn."物流货件总览" AS
SELECT
    fba_no AS "FBA单号",
    to_char(shipping_at AT TIME ZONE 'Asia/Shanghai', 'YYYY/MM/DD')
        AS "发货时间",
    service_channel AS "收货渠道",
    latest_tracking AS "轨迹信息",
    provider_name AS "货代",
    carrier_tracking_no AS "跟踪单号",
    to_char(
        expected_arrival_at AT TIME ZONE 'Asia/Shanghai',
        'YYYY/MM/DD'
    ) AS "到港时间",
    to_char(delivered_at AT TIME ZONE 'Asia/Shanghai', 'YYYY/MM/DD')
        AS "签收时间",
    '自动录入'::text AS "录入方式",
    CASE
        WHEN tracking_source IS NULL THEN NULL
        WHEN tracking_source = 'ups_tail_windows' THEN 'UPS尾程（Windows）'
        WHEN tracking_source = '17track_frontend' THEN '17TRACK前端'
        ELSE '货代轨迹'
    END AS "轨迹来源",
    to_char(
        data_updated_at AT TIME ZONE 'Asia/Shanghai',
        'YYYY/MM/DD HH24:MI:SS'
    ) AS "数据更新时间"
FROM ads.logistics_shipment_overview;

COMMENT ON COLUMN ads.logistics_shipment_overview.data_updated_at IS
    '当前轨迹文本第一次被平台观察到的时间；重复同步不刷新';
COMMENT ON VIEW ads_cn."物流货件总览" IS
    '多货代物流当前状态中文视图，含当前轨迹来源及数据更新时间';

COMMIT;
