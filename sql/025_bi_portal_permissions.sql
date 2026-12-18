BEGIN;

CREATE TABLE IF NOT EXISTS app.bi_portal_user (
    open_id varchar(128) PRIMARY KEY,
    union_id varchar(128),
    name varchar(200) NOT NULL,
    email varchar(320),
    avatar_url text,
    status varchar(20) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'active', 'disabled')),
    is_admin boolean NOT NULL DEFAULT false,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app.bi_portal_role (
    role_code varchar(64) PRIMARY KEY,
    role_name varchar(100) NOT NULL,
    description text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app.bi_portal_dashboard (
    dashboard_code varchar(100) PRIMARY KEY,
    title varchar(200) NOT NULL,
    description text,
    metabase_dashboard_id integer NOT NULL CHECK (metabase_dashboard_id > 0),
    locked_params jsonb NOT NULL DEFAULT '{}'::jsonb,
    display_order integer NOT NULL DEFAULT 100,
    is_enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app.bi_portal_user_role (
    open_id varchar(128) NOT NULL
        REFERENCES app.bi_portal_user(open_id) ON DELETE CASCADE,
    role_code varchar(64) NOT NULL
        REFERENCES app.bi_portal_role(role_code) ON DELETE CASCADE,
    granted_by varchar(128) NOT NULL,
    granted_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (open_id, role_code)
);

CREATE TABLE IF NOT EXISTS app.bi_portal_role_dashboard (
    role_code varchar(64) NOT NULL
        REFERENCES app.bi_portal_role(role_code) ON DELETE CASCADE,
    dashboard_code varchar(100) NOT NULL
        REFERENCES app.bi_portal_dashboard(dashboard_code) ON DELETE CASCADE,
    PRIMARY KEY (role_code, dashboard_code)
);

CREATE TABLE IF NOT EXISTS app.bi_portal_audit_log (
    audit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_open_id varchar(128) NOT NULL,
    action varchar(100) NOT NULL,
    target_type varchar(50) NOT NULL,
    target_id varchar(200) NOT NULL,
    before_value jsonb,
    after_value jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO app.bi_portal_role (role_code, role_name, description)
VALUES
    ('business_viewer', '业务查看', '查看通用经营、商品和销量看板'),
    ('operations', '运营分析', '查看商品、销量和库存运营看板'),
    ('logistics', '物流查看', '查看物流履约和货件看板'),
    ('management', '管理看板', '查看管理层经营总览'),
    ('analyst', 'BI分析员', '保留完整 Metabase 账号的分析人员')
ON CONFLICT (role_code) DO UPDATE
SET role_name = EXCLUDED.role_name,
    description = EXCLUDED.description;

COMMENT ON TABLE app.bi_portal_user IS '飞书BI门户用户；新用户默认待授权';
COMMENT ON TABLE app.bi_portal_dashboard IS '允许通过飞书门户签名嵌入的Metabase看板白名单';
COMMENT ON TABLE app.bi_portal_audit_log IS 'BI门户权限修改审计日志';

COMMIT;
