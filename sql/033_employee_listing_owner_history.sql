-- 033_employee_listing_owner_history.sql
-- 领星账号、公司人员主数据与 Listing 运营负责人历史。
-- 负责人来源为 Listing.principal_info；支持多人负责和有效期，不在事实表冗余姓名。

BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint,
    source_key_fields, settings
)
SELECT
    source_system_id,
    'account',
    '领星ERP用户',
    '/erp/sc/data/account/lists',
    ARRAY['uid'],
    '{"grain":"lingxing erp account","mode":"full_snapshot"}'::jsonb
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
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, settings
)
VALUES (
    'lingxing',
    'lingxing_account',
    '领星账号与Listing负责人同步',
    '/erp/sc/data/account/lists',
    'mdm.employee',
    'daily 04:30 Asia/Shanghai',
    '{"mode":"full_snapshot","refresh_listing_owner_history":true}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

CREATE TABLE IF NOT EXISTS stg.lingxing_account (
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    uid bigint NOT NULL,
    zid bigint,
    real_name text,
    username text,
    email text,
    mobile text,
    status integer,
    role_name text,
    seller_permissions text,
    is_master integer,
    login_count integer,
    last_login_at timestamptz,
    source_created_at timestamptz,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    source_payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, uid)
);

CREATE INDEX IF NOT EXISTS idx_lingxing_account_status
    ON stg.lingxing_account (status, uid);

CREATE TABLE IF NOT EXISTS mdm.employee (
    employee_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    employee_code text NOT NULL UNIQUE,
    full_name text NOT NULL,
    username text,
    email text,
    mobile text,
    department_name text,
    job_title text,
    role_name text,
    employment_status text NOT NULL DEFAULT 'active'
        CHECK (employment_status IN ('active', 'inactive', 'unknown')),
    feishu_open_id text UNIQUE,
    feishu_user_id text UNIQUE,
    source_updated_at timestamptz,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_employee_name
    ON mdm.employee (full_name);

CREATE TABLE IF NOT EXISTS mdm.channel_listing_owner_assignment (
    channel_listing_owner_assignment_id bigint
        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_listing_id bigint NOT NULL
        REFERENCES mdm.channel_listing(channel_listing_id),
    employee_id bigint NOT NULL REFERENCES mdm.employee(employee_id),
    role_code text NOT NULL DEFAULT 'operator',
    source_system_id smallint NOT NULL
        REFERENCES meta.source_system(source_system_id),
    source_account_id bigint NOT NULL
        REFERENCES meta.source_account(source_account_id),
    source_user_id text NOT NULL,
    valid_from timestamptz NOT NULL,
    valid_to timestamptz,
    is_current boolean NOT NULL DEFAULT true,
    raw_id bigint REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (valid_to IS NULL OR valid_to > valid_from),
    CHECK ((is_current AND valid_to IS NULL) OR (NOT is_current AND valid_to IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS uk_listing_owner_current
    ON mdm.channel_listing_owner_assignment (
        channel_listing_id, employee_id, role_code
    )
    WHERE is_current;

CREATE INDEX IF NOT EXISTS idx_listing_owner_asof
    ON mdm.channel_listing_owner_assignment (
        channel_listing_id, valid_from, valid_to
    );

CREATE INDEX IF NOT EXISTS idx_listing_owner_employee_current
    ON mdm.channel_listing_owner_assignment (employee_id, channel_listing_id)
    WHERE is_current;

CREATE OR REPLACE VIEW ads.listing_owner_current AS
SELECT
    a.channel_listing_owner_assignment_id,
    a.channel_listing_id,
    cl.store_id,
    s.store_name,
    cl.seller_sku AS msku,
    cl.product_sku_id,
    ps.business_sku AS sku,
    a.employee_id,
    e.full_name AS operator_name,
    a.source_user_id AS lingxing_operator_uid,
    a.role_code,
    a.valid_from,
    a.last_seen_at
FROM mdm.channel_listing_owner_assignment AS a
JOIN mdm.channel_listing AS cl
  ON cl.channel_listing_id = a.channel_listing_id
JOIN mdm.store AS s ON s.store_id = cl.store_id
JOIN mdm.employee AS e ON e.employee_id = a.employee_id
LEFT JOIN mdm.product_sku AS ps
  ON ps.product_sku_id = cl.product_sku_id
WHERE a.is_current;

CREATE OR REPLACE VIEW ads_cn."Listing运营负责人" AS
SELECT
    store_name AS "店铺名称",
    msku AS "MSKU",
    sku AS "SKU",
    operator_name AS "运营负责人",
    lingxing_operator_uid AS "领星运营UID",
    valid_from AS "负责开始时间",
    last_seen_at AS "最近确认时间"
FROM ads.listing_owner_current;

COMMENT ON TABLE stg.lingxing_account IS
    '领星ERP账号当前标准化状态；邮箱和手机号仅限受控层使用';
COMMENT ON TABLE mdm.employee IS
    '公司内部人员主数据；领星和飞书身份通过内部employee_id汇合';
COMMENT ON TABLE mdm.channel_listing_owner_assignment IS
    'Listing运营负责人SCD2历史，支持多人负责和按时间追责';
COMMENT ON COLUMN mdm.channel_listing_owner_assignment.valid_from IS
    '首次观察到该负责人状态的时间，不等同于业务系统人工设置时间';
COMMENT ON VIEW ads.listing_owner_current IS
    'Listing当前运营负责人；不暴露邮箱、手机号等联系方式';

GRANT SELECT, INSERT, UPDATE, DELETE
    ON stg.lingxing_account,
       mdm.employee,
       mdm.channel_listing_owner_assignment
    TO rw_sync;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA stg, mdm TO rw_sync;
GRANT SELECT ON ads.listing_owner_current TO ro_metabase, ro_ai, rw_sync;
GRANT SELECT ON ads_cn."Listing运营负责人" TO ro_metabase, ro_ai, rw_sync;

COMMIT;
