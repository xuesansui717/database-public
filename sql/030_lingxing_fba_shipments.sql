-- 030_lingxing_fba_shipments.sql
-- 领星【FBA > FBA货件】：
-- ODS 保存每次来源版本，STG 展开货件/商品/追踪号，DWD 保存当前原子事实，
-- ADS 提供货件列表与商品明细，并按 FBA 单号关联现有货代物流信息。

BEGIN;

-- ---------------------------------------------------------------------------
-- 来源与任务元数据
-- ---------------------------------------------------------------------------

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
    'fba_shipment',
    '领星FBA货件',
    '/erp/sc/data/fba_report/shipmentList',
    ARRAY['id'],
    '{
      "grain":"lingxing fba shipment record",
      "initial_backfill_days":365,
      "daily_update_lookback_days":30,
      "date_range_semantics":"left_closed_right_open",
      "token_bucket_capacity":1
    }'::jsonb
FROM meta.source_system
WHERE source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    settings = EXCLUDED.settings,
    enabled = true,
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
    'lingxing',
    'lingxing_fba_shipment',
    '领星FBA货件同步',
    '/erp/sc/data/fba_report/shipmentList',
    'dwd.fact_fba_shipment',
    'daily 06:00 Asia/Shanghai',
    '{
      "mode":"rolling_update_window",
      "initial_backfill_days":365,
      "creation_scope_days":365,
      "update_lookback_days":30,
      "page_size":1000,
      "end_exclusive":true
    }'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

-- ---------------------------------------------------------------------------
-- STG：当前标准化状态。ODS 中仍保留每次来源版本。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS stg.lingxing_fba_shipment (
    fba_shipment_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    lingxing_shipment_id bigint,
    sid bigint,
    seller text,
    created_by_user_id bigint,
    created_by_username text,
    shipment_id text,
    shipment_name text,
    sta_shipment_id text,
    sta_inbound_plan_id text,
    sta_plan_name text,
    is_closed boolean,
    shipment_status text,
    destination_fulfillment_center_id text,
    is_synchronous boolean,
    is_uploaded_box boolean,
    is_sta boolean,
    shipping_mode text,
    shipping_solution text,
    alpha_code text,
    alpha_name text,
    shipment_date date,
    delivery_window_start timestamptz,
    delivery_window_end timestamptz,
    bill_of_lading_number text,
    freight_bill_number text,
    working_at timestamptz,
    shipped_at timestamptz,
    receiving_at timestamptz,
    closed_at timestamptz,
    reference_id text,
    ship_from_address jsonb NOT NULL DEFAULT '{}'::jsonb,
    ship_to_address jsonb NOT NULL DEFAULT '{}'::jsonb,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_lingxing_fba_shipment_sid_created
    ON stg.lingxing_fba_shipment (sid, source_created_at DESC);

CREATE INDEX IF NOT EXISTS idx_lingxing_fba_shipment_status_updated
    ON stg.lingxing_fba_shipment (shipment_status, source_updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_lingxing_fba_shipment_number
    ON stg.lingxing_fba_shipment (shipment_id)
    WHERE NULLIF(shipment_id, '') IS NOT NULL;

CREATE TABLE IF NOT EXISTS stg.lingxing_fba_shipment_item (
    fba_shipment_item_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fba_shipment_stg_id bigint NOT NULL
        REFERENCES stg.lingxing_fba_shipment(fba_shipment_stg_id)
        ON DELETE CASCADE,
    source_item_key text NOT NULL,
    source_item_id bigint,
    msku text,
    fnsku text,
    sku text,
    quantity_shipped integer,
    initial_quantity_shipped integer,
    quantity_received integer,
    quantity_shipped_local integer,
    quantity_in_case integer,
    prep_details jsonb NOT NULL DEFAULT 'null'::jsonb,
    prep_instruction text,
    prep_owner text,
    prep_label_owner text,
    expiration_date date,
    release_date date,
    warehouse_storage_id bigint,
    shipment_plan_numbers text[] NOT NULL DEFAULT '{}'::text[],
    source_payload jsonb NOT NULL,
    UNIQUE (fba_shipment_stg_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_lingxing_fba_item_msku
    ON stg.lingxing_fba_shipment_item (msku);

CREATE INDEX IF NOT EXISTS idx_lingxing_fba_item_sku
    ON stg.lingxing_fba_shipment_item (sku);

CREATE TABLE IF NOT EXISTS stg.lingxing_fba_shipment_tracking (
    fba_shipment_tracking_stg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fba_shipment_stg_id bigint NOT NULL
        REFERENCES stg.lingxing_fba_shipment(fba_shipment_stg_id)
        ON DELETE CASCADE,
    box_id text NOT NULL DEFAULT '',
    tracking_number text NOT NULL,
    source_payload jsonb NOT NULL,
    UNIQUE (fba_shipment_stg_id, box_id, tracking_number)
);

-- ---------------------------------------------------------------------------
-- DWD：内部稳定 ID + 来源唯一键；商品和追踪号保留观察历史。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dwd.fact_fba_shipment (
    fba_shipment_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    store_id bigint REFERENCES mdm.store(store_id),
    lingxing_shipment_id bigint,
    sid bigint,
    seller text,
    created_by_user_id bigint,
    created_by_username text,
    shipment_number text,
    shipment_name text,
    sta_shipment_id text,
    sta_inbound_plan_id text,
    sta_plan_name text,
    is_closed boolean,
    shipment_status text,
    destination_fulfillment_center_id text,
    is_synchronous boolean,
    is_uploaded_box boolean,
    is_sta boolean,
    shipping_mode text,
    shipping_solution text,
    alpha_code text,
    alpha_name text,
    shipment_date date,
    delivery_window_start timestamptz,
    delivery_window_end timestamptz,
    bill_of_lading_number text,
    freight_bill_number text,
    working_at timestamptz,
    shipped_at timestamptz,
    receiving_at timestamptz,
    closed_at timestamptz,
    reference_id text,
    ship_from_address jsonb NOT NULL DEFAULT '{}'::jsonb,
    ship_to_address jsonb NOT NULL DEFAULT '{}'::jsonb,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_fact_fba_shipment_store_created
    ON dwd.fact_fba_shipment (store_id, source_created_at DESC);

CREATE INDEX IF NOT EXISTS idx_fact_fba_shipment_status_updated
    ON dwd.fact_fba_shipment (shipment_status, source_updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_fact_fba_shipment_number
    ON dwd.fact_fba_shipment (shipment_number)
    WHERE NULLIF(shipment_number, '') IS NOT NULL;

CREATE TABLE IF NOT EXISTS dwd.fact_fba_shipment_item (
    fba_shipment_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fba_shipment_id bigint NOT NULL
        REFERENCES dwd.fact_fba_shipment(fba_shipment_id),
    source_item_key text NOT NULL,
    source_item_id bigint,
    channel_listing_id bigint
        REFERENCES mdm.channel_listing(channel_listing_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    msku text,
    fnsku text,
    sku text,
    quantity_shipped integer,
    initial_quantity_shipped integer,
    quantity_received integer,
    quantity_shipped_local integer,
    quantity_in_case integer,
    prep_details jsonb NOT NULL DEFAULT 'null'::jsonb,
    prep_instruction text,
    prep_owner text,
    prep_label_owner text,
    expiration_date date,
    release_date date,
    warehouse_storage_id bigint,
    shipment_plan_numbers text[] NOT NULL DEFAULT '{}'::text[],
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    is_current boolean NOT NULL DEFAULT true,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (fba_shipment_id, source_item_key)
);

CREATE INDEX IF NOT EXISTS idx_fact_fba_item_listing
    ON dwd.fact_fba_shipment_item (channel_listing_id)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_fba_item_product
    ON dwd.fact_fba_shipment_item (product_sku_id)
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_fact_fba_item_msku
    ON dwd.fact_fba_shipment_item (msku)
    WHERE is_current;

CREATE TABLE IF NOT EXISTS dwd.fact_fba_shipment_tracking_number (
    fba_shipment_tracking_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fba_shipment_id bigint NOT NULL
        REFERENCES dwd.fact_fba_shipment(fba_shipment_id),
    box_id text NOT NULL DEFAULT '',
    tracking_number text NOT NULL,
    is_current boolean NOT NULL DEFAULT true,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (fba_shipment_id, box_id, tracking_number)
);

CREATE INDEX IF NOT EXISTS idx_fact_fba_tracking_number
    ON dwd.fact_fba_shipment_tracking_number (tracking_number)
    WHERE is_current;

COMMENT ON TABLE dwd.fact_fba_shipment IS
    '领星FBA货件原子事实，一条来源货件记录一个内部稳定ID';
COMMENT ON TABLE dwd.fact_fba_shipment_item IS
    'FBA货件商品明细；is_current标识来源当前返回的商品';
COMMENT ON COLUMN dwd.fact_fba_shipment.source_created_at IS
    '领星gmt_create，接口创建日期筛选以此为准';
COMMENT ON COLUMN dwd.fact_fba_shipment.source_updated_at IS
    '领星gmt_modified，日常任务按最近30天修改窗口刷新';

-- ---------------------------------------------------------------------------
-- ADS：货件列表和商品明细；货代信息只在查询层关联，不混淆来源事实。
-- ---------------------------------------------------------------------------

CREATE OR REPLACE VIEW ads.fba_shipment_overview AS
WITH item_rollup AS (
    SELECT
        fba_shipment_id,
        count(*) AS item_count,
        count(DISTINCT NULLIF(msku, '')) AS msku_count,
        sum(COALESCE(initial_quantity_shipped, 0)) AS initial_quantity_shipped,
        sum(COALESCE(quantity_shipped, 0)) AS quantity_shipped,
        sum(COALESCE(quantity_shipped_local, 0)) AS quantity_shipped_local,
        sum(COALESCE(quantity_received, 0)) AS quantity_received
    FROM dwd.fact_fba_shipment_item
    WHERE is_current
    GROUP BY fba_shipment_id
),
tracking_rollup AS (
    SELECT
        fba_shipment_id,
        string_agg(
            CASE
                WHEN box_id <> '' THEN box_id || ': ' || tracking_number
                ELSE tracking_number
            END,
            E'\n' ORDER BY box_id, tracking_number
        ) AS tracking_numbers
    FROM dwd.fact_fba_shipment_tracking_number
    WHERE is_current
    GROUP BY fba_shipment_id
)
SELECT
    f.fba_shipment_id,
    f.source_record_id,
    f.lingxing_shipment_id,
    f.store_id,
    s.store_name,
    s.country_name,
    f.sid,
    f.seller,
    f.shipment_number,
    f.shipment_name,
    f.shipment_status,
    f.is_closed,
    f.created_by_user_id,
    f.created_by_username,
    f.destination_fulfillment_center_id,
    f.is_synchronous,
    f.is_uploaded_box,
    f.is_sta,
    f.sta_shipment_id,
    f.sta_inbound_plan_id,
    f.sta_plan_name,
    f.shipping_mode,
    f.shipping_solution,
    f.alpha_code,
    f.alpha_name,
    f.shipment_date,
    f.delivery_window_start,
    f.delivery_window_end,
    f.bill_of_lading_number,
    f.freight_bill_number,
    f.working_at,
    f.shipped_at,
    f.receiving_at,
    f.closed_at,
    f.reference_id,
    f.ship_from_address,
    f.ship_to_address,
    COALESCE(i.item_count, 0) AS item_count,
    COALESCE(i.msku_count, 0) AS msku_count,
    COALESCE(i.initial_quantity_shipped, 0) AS initial_quantity_shipped,
    COALESCE(i.quantity_shipped, 0) AS quantity_shipped,
    COALESCE(i.quantity_shipped_local, 0) AS quantity_shipped_local,
    COALESCE(i.quantity_received, 0) AS quantity_received,
    COALESCE(i.quantity_shipped, 0) -
        COALESCE(i.quantity_received, 0) AS quantity_outstanding,
    CASE
        WHEN COALESCE(i.quantity_shipped, 0) > 0
        THEN round(
            100.0 * COALESCE(i.quantity_received, 0) /
            i.quantity_shipped,
            2
        )
    END AS receipt_rate_percent,
    t.tracking_numbers,
    l.provider_name AS freight_provider_name,
    l.carrier_tracking_no AS freight_tracking_numbers,
    l.latest_tracking AS freight_latest_tracking,
    l.latest_tracking_at AS freight_latest_tracking_at,
    l.expected_arrival_at AS freight_expected_arrival_at,
    l.delivered_at AS freight_delivered_at,
    f.source_created_at,
    f.source_updated_at,
    f.last_seen_at AS synced_at
FROM dwd.fact_fba_shipment AS f
LEFT JOIN mdm.store AS s ON s.store_id = f.store_id
LEFT JOIN item_rollup AS i ON i.fba_shipment_id = f.fba_shipment_id
LEFT JOIN tracking_rollup AS t ON t.fba_shipment_id = f.fba_shipment_id
LEFT JOIN ads.logistics_shipment_overview AS l
  ON l.fba_no = NULLIF(f.shipment_number, '');

CREATE OR REPLACE VIEW ads.fba_shipment_item_detail AS
SELECT
    f.fba_shipment_id,
    f.shipment_number,
    f.shipment_name,
    f.shipment_status,
    f.source_created_at AS shipment_created_at,
    f.source_updated_at AS shipment_updated_at,
    s.store_name,
    s.country_name,
    i.fba_shipment_item_id,
    i.source_item_id,
    i.channel_listing_id,
    i.product_sku_id,
    i.msku,
    i.fnsku,
    COALESCE(i.sku, ps.business_sku) AS sku,
    ps.sku_name,
    i.initial_quantity_shipped,
    i.quantity_shipped,
    i.quantity_shipped_local,
    i.quantity_received,
    COALESCE(i.quantity_shipped, 0) -
        COALESCE(i.quantity_received, 0) AS quantity_outstanding,
    i.quantity_in_case,
    i.prep_instruction,
    i.prep_owner,
    i.prep_label_owner,
    i.expiration_date,
    i.release_date,
    i.warehouse_storage_id,
    array_to_string(i.shipment_plan_numbers, ', ') AS shipment_plan_numbers,
    i.last_seen_at AS synced_at
FROM dwd.fact_fba_shipment_item AS i
JOIN dwd.fact_fba_shipment AS f
  ON f.fba_shipment_id = i.fba_shipment_id
LEFT JOIN mdm.store AS s ON s.store_id = f.store_id
LEFT JOIN mdm.product_sku AS ps
  ON ps.product_sku_id = i.product_sku_id
WHERE i.is_current;

CREATE OR REPLACE VIEW ads_cn."FBA货件列表" AS
SELECT
    store_name AS "店铺名称",
    country_name AS "国家或站点",
    shipment_number AS "FBA货件编号",
    shipment_name AS "货件名称",
    CASE shipment_status
        WHEN 'UNCONFIRMED' THEN '未确认'
        WHEN 'WORKING' THEN '工作中'
        WHEN 'READY_TO_SHIP' THEN '待发货'
        WHEN 'SHIPPED' THEN '已发货'
        WHEN 'IN_TRANSIT' THEN '运输中'
        WHEN 'DELIVERED' THEN '已送达'
        WHEN 'CHECK_IN' THEN '已登记'
        WHEN 'CHECKED_IN' THEN '已登记'
        WHEN 'RECEIVING' THEN '接收中'
        WHEN 'CLOSED' THEN '已完成'
        WHEN 'CANCELLED' THEN '已取消'
        WHEN 'DELETE' THEN '已删除'
        WHEN 'DELETED' THEN '已删除'
        WHEN 'ABANDONED' THEN '已放弃'
        WHEN 'ERROR' THEN '异常'
        ELSE shipment_status
    END AS "货件状态",
    is_closed AS "是否完成",
    created_by_username AS "创建人",
    destination_fulfillment_center_id AS "亚马逊物流中心",
    CASE shipping_mode
        WHEN 'GROUND_SMALL_PARCEL' THEN '小包裹快递_SPD'
        WHEN 'FREIGHT_LTL' THEN '汽运零担_LTL'
        ELSE shipping_mode
    END AS "货件类型",
    CASE shipping_solution
        WHEN 'USE_YOUR_OWN_CARRIER' THEN '其他承运人'
        WHEN 'AMAZON_PARTNERED_CARRIER' THEN '亚马逊合作承运人'
        ELSE shipping_solution
    END AS "承运方案",
    alpha_name AS "承运方式",
    shipment_date AS "发货日期",
    source_created_at AS "货件创建时间",
    source_updated_at AS "货件更新时间",
    working_at AS "WORKING时间",
    shipped_at AS "SHIPPED时间",
    receiving_at AS "RECEIVING时间",
    closed_at AS "CLOSED时间",
    item_count AS "商品行数",
    msku_count AS "MSKU数",
    initial_quantity_shipped AS "初始申报量",
    quantity_shipped AS "当前申报量",
    quantity_shipped_local AS "本地已发货量",
    quantity_received AS "亚马逊签收量",
    quantity_outstanding AS "未签收量",
    receipt_rate_percent AS "签收率_百分比",
    tracking_numbers AS "领星追踪编号",
    bill_of_lading_number AS "提货单号_BOL",
    freight_bill_number AS "跟踪编号_PRO",
    ship_from_address->>'country_code' AS "发货国家",
    ship_from_address->>'city' AS "发货城市",
    ship_to_address->>'country_code' AS "收货国家",
    ship_to_address->>'city' AS "收货城市",
    freight_provider_name AS "货代",
    freight_tracking_numbers AS "货代跟踪单号",
    freight_latest_tracking AS "货代最新轨迹",
    freight_latest_tracking_at AS "货代轨迹时间",
    freight_expected_arrival_at AS "货代预计到达时间",
    freight_delivered_at AS "货代送达时间",
    synced_at AS "数据刷新时间"
FROM ads.fba_shipment_overview;

CREATE OR REPLACE VIEW ads_cn."FBA货件商品明细" AS
SELECT
    store_name AS "店铺名称",
    country_name AS "国家或站点",
    shipment_number AS "FBA货件编号",
    shipment_name AS "货件名称",
    shipment_status AS "货件状态代码",
    shipment_created_at AS "货件创建时间",
    shipment_updated_at AS "货件更新时间",
    msku AS "MSKU",
    fnsku AS "FNSKU",
    sku AS "SKU",
    sku_name AS "商品名称",
    initial_quantity_shipped AS "初始申报量",
    quantity_shipped AS "当前申报量",
    quantity_shipped_local AS "本地已发货量",
    quantity_received AS "亚马逊签收量",
    quantity_outstanding AS "未签收量",
    quantity_in_case AS "每箱数量",
    prep_instruction AS "预处理操作",
    prep_owner AS "预处理方",
    prep_label_owner AS "标签方",
    expiration_date AS "有效期",
    release_date AS "生产日期",
    shipment_plan_numbers AS "关联发货计划单号",
    synced_at AS "数据刷新时间"
FROM ads.fba_shipment_item_detail;

COMMENT ON VIEW ads.fba_shipment_overview IS
    '领星FBA货件列表；按FBA货件编号关联货代物流当前状态';
COMMENT ON VIEW ads_cn."FBA货件列表" IS
    '领星【FBA > FBA货件】业务查询视图，日期字段采用上海时区来源语义';
COMMENT ON VIEW ads_cn."FBA货件商品明细" IS
    '领星FBA货件商品最低粒度明细，不丢弃未映射SKU';

GRANT SELECT ON ads.fba_shipment_overview TO ro_metabase, ro_ai;
GRANT SELECT ON ads.fba_shipment_item_detail TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."FBA货件列表" TO ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."FBA货件商品明细" TO ro_metabase, ro_ai;

COMMIT;
