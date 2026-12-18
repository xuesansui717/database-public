-- 给同事（员工）开一个只读数据库账号：ro_colleague（2026-12-16）
--
-- 定位：owner 2026-12-16 明确要求给同事开只看库存和评论的只读账号。
-- 权限对齐 `ro_metabase` / `ro_codex`：只读 `ads` + `ads_cn` + `业务`，
-- 可查 `ads_cn."父ASIN近期评论"` 等中文/英文业务视图；不给
-- `dwd/dws/stg/ods/meta/serving` 的 USAGE——引擎内部层和客户原话都不对个人开放。
--
-- 与已有角色的关系：
--   * `ro_metabase`：BI 与人工查数正在使用，本迁移**不改动、不轮换**其密码；
--   * `ro_codex`：编码代理专用；
--   * `ro_ai`：只有 `serving` + `业务`（含客户原话）；
--   * `ro_colleague`（本迁移）：给同事的一次性人工只读查询，独立角色与密码，
--     离职/回收时只需 `ALTER ROLE ro_colleague NOLOGIN` 或轮换密码，
--     不影响 Metabase / BI / 编码代理。
--
-- 安全设计（改动前务必保持）：
--   1) `default_transaction_read_only = on`——即使将来误授写权限也写不进去；
--   2) `statement_timeout = 60s` + `idle_in_transaction_session_timeout = 60s`；
--   3) `CONNECTION LIMIT 5`；
--   4) **显式 REVOKE `ads.return_analysis_detail`**——该对象含客户原话，
--      `GRANT SELECT ON ALL TABLES` 会顺手带上，必须撤掉；
--   5) 不建 DEFAULT PRIVILEGES：新对象默认不给个人账号，需要时由迁移显式授权。
--
-- 密码不在本文件里：角色先建成无密码状态（无法登录），
-- 随后由管理员运行：
--   python scripts/set_role_password.py --role ro_colleague --env-var PWD_RO_COLLEAGUE
-- 密码只写进各环境被 gitignore 的 `.env`。设置前本角色等于不可用。
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_colleague') THEN
        CREATE ROLE ro_colleague LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS
            CONNECTION LIMIT 5;
    END IF;
END;
$$;

-- 会话级安全护栏（角色级默认值，连接即生效）
ALTER ROLE ro_colleague SET default_transaction_read_only = on;
ALTER ROLE ro_colleague SET statement_timeout = '60s';
ALTER ROLE ro_colleague SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE ro_colleague SET search_path = ads, ads_cn, "业务", pg_catalog;

-- 只读授权：业务出口三套（对已有对象生效，含 ads_cn."父ASIN近期评论"）
GRANT USAGE ON SCHEMA ads, ads_cn, "业务" TO ro_colleague;
GRANT SELECT ON ALL TABLES IN SCHEMA ads TO ro_colleague;
GRANT SELECT ON ALL TABLES IN SCHEMA ads_cn TO ro_colleague;
GRANT SELECT ON ALL TABLES IN SCHEMA "业务" TO ro_colleague;

-- 含客户原话的对象必须排除（与 ro_metabase / ro_codex 同口径）
REVOKE ALL ON ads.return_analysis_detail FROM ro_colleague;

-- 断言：授权范围与安全属性必须符合预期，不满足直接报错
DO $$
DECLARE
    v_cnt integer;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_colleague' AND rolcanlogin) THEN
        RAISE EXCEPTION 'ro_colleague 不存在或不可登录';
    END IF;

    -- 引擎内部层与 serving 一律不得有 USAGE
    SELECT count(*) INTO v_cnt
      FROM pg_namespace n
     WHERE n.nspname IN ('dwd', 'dws', 'stg', 'ods', 'meta', 'serving')
       AND has_schema_privilege('ro_colleague', n.oid, 'USAGE');
    IF v_cnt <> 0 THEN
        RAISE EXCEPTION 'ro_colleague 不应能访问 dwd/dws/stg/ods/meta/serving，实际有 % 个', v_cnt;
    END IF;

    -- 业务三层必须有 USAGE
    SELECT count(*) INTO v_cnt
      FROM pg_namespace n
     WHERE n.nspname IN ('ads', 'ads_cn', '业务')
       AND has_schema_privilege('ro_colleague', n.oid, 'USAGE');
    IF v_cnt <> 3 THEN
        RAISE EXCEPTION 'ro_colleague 缺少业务层 USAGE（期望 3 个，实际 %）', v_cnt;
    END IF;

    -- 含客户原话的对象必须不可读
    IF has_table_privilege('ro_colleague', 'ads.return_analysis_detail', 'SELECT') THEN
        RAISE EXCEPTION 'ro_colleague 不得读取 ads.return_analysis_detail（含客户原话）';
    END IF;

    -- 只读护栏必须生效
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles
         WHERE rolname = 'ro_colleague'
           AND array_to_string(rolconfig, ',') LIKE '%default_transaction_read_only=on%'
    ) THEN
        RAISE EXCEPTION 'ro_colleague 未设置 default_transaction_read_only=on';
    END IF;
END;
$$;

COMMIT;
