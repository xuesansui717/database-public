BEGIN;

ALTER TABLE app.bi_portal_user
    ADD COLUMN IF NOT EXISTS metabase_user_id integer,
    ADD COLUMN IF NOT EXISTS metabase_email varchar(320),
    ADD COLUMN IF NOT EXISTS metabase_provisioned_at timestamptz;

CREATE UNIQUE INDEX IF NOT EXISTS uq_bi_portal_metabase_user
ON app.bi_portal_user (metabase_user_id)
WHERE metabase_user_id IS NOT NULL;

COMMENT ON COLUMN app.bi_portal_user.metabase_user_id
IS '自动创建的Metabase编辑后台用户ID';
COMMENT ON COLUMN app.bi_portal_user.metabase_email
IS 'Metabase登录邮箱；无企业邮箱时使用稳定的门户专用邮箱';

COMMIT;
