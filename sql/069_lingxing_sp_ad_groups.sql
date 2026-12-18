-- 接入SP广告组当前信息，用于父ASIN广告业务报告补充广告组名称。
BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint,
    source_key_fields, settings
)
SELECT source_system_id, 'ad_group', '领星SP广告组当前信息',
       '/pb/openapi/newad/spAdGroups',
       ARRAY['sid','campaign_id','ad_group_id']::text[],
       '{"ad_type":"SP","mode":"full_current_scan","page_size":1000,"api_version":2}'::jsonb
FROM meta.source_system
WHERE source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

CREATE TABLE IF NOT EXISTS stg.lingxing_ad_group_current (
    source_account_id bigint NOT NULL REFERENCES meta.source_account(source_account_id),
    source_record_id text NOT NULL,
    sid bigint NOT NULL,
    profile_id text,
    campaign_id text NOT NULL,
    ad_group_id text NOT NULL,
    ad_group_name text,
    default_bid numeric(20,6),
    state text,
    serving_status text,
    optimization text,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    raw_id bigint NOT NULL REFERENCES ods.source_api_raw(raw_id),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_account_id, source_record_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_ad_group_lookup
    ON stg.lingxing_ad_group_current (source_account_id, sid, campaign_id, ad_group_id);

GRANT SELECT, INSERT, UPDATE, DELETE ON stg.lingxing_ad_group_current TO rw_sync;
GRANT SELECT ON stg.lingxing_ad_group_current TO ro_metabase, ro_ai;

COMMENT ON TABLE stg.lingxing_ad_group_current IS
    '领星SP广告组当前信息；用于广告商品事实补充广告组名称';

COMMIT;
