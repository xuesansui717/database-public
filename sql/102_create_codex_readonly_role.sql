-- 给 Codex（编码代理）开一个只读数据库账号：ro_codex（2026-11-12）
--
-- 定位：让编码代理**读业务数据**做分析/排障，权限对齐 `ro_metabase`
-- （`ads` + `ads_cn` + `业务`），不给 `dwd/dws/stg/ods/meta` 的 USAGE——
-- 那几层属于引擎内部，开放给代理会放大误用与泄露面。
--
-- 与已有角色的差别：
--   * `ro_metabase`：`ads`/`ads_cn`/`业务`，供 BI 与人工 DBeaver 查；
--   * `ro_ai`：只有 `serving` + `业务`（`serving` 里含客户原话，给退货分析智能体）；
--   * `ro_codex`（本迁移）：`ads`/`ads_cn`/`业务`，**不含** `serving`，
--     即拿不到 `customer_comment`/`review_content` 这类客户原话。
--
-- 安全设计（改动前务必保持）：
--   1) `default_transaction_read_only = on`——即使将来误授写权限也写不进去；
--   2) `statement_timeout = 60s` + `idle_in_transaction_session_timeout = 60s`，
--      防止代理挂住连接或跑重查询拖垮 2核4GB 实例；
--   3) `CONNECTION LIMIT 5`；
--   4) **显式 REVOKE `ads.return_analysis_detail`**——该对象含客户原话，
--      与 `ro_metabase` 同口径排除（`GRANT SELECT ON ALL TABLES` 会顺手带上，必须撤）；
--   5) 不建 DEFAULT PRIVILEGES：新对象默认不给代理，需要时由迁移显式授权，
--      避免以后新增含敏感字段的视图被自动放开。
--
-- 密码不在本文件里：角色先建成无密码状态（无法登录），
-- 随后由管理员用 `ALTER ROLE ro_codex PASSWORD '...'` 单独设置，
-- 密码只写进各环境被 gitignore 的 `.env`。设置前本角色等于不可用。
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_codex') THEN
        CREATE ROLE ro_codex LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS
            CONNECTION LIMIT 5;
    END IF;
END;
$$;

-- 会话级安全护栏（角色级默认值，连接即生效）
ALTER ROLE ro_codex SET default_transaction_read_only = on;
ALTER ROLE ro_codex SET statement_timeout = '60s';
ALTER ROLE ro_codex SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE ro_codex SET search_path = ads, ads_cn, "业务", pg_catalog;

-- 只读授权：业务出口三套
GRANT USAGE ON SCHEMA ads, ads_cn, "业务" TO ro_codex;
GRANT SELECT ON ALL TABLES IN SCHEMA ads TO ro_codex;
GRANT SELECT ON ALL TABLES IN SCHEMA ads_cn TO ro_codex;
GRANT SELECT ON ALL TABLES IN SCHEMA "业务" TO ro_codex;

-- 含客户原话的对象必须排除（与 ro_metabase 同口径）
REVOKE ALL ON ads.return_analysis_detail FROM ro_codex;

-- 断言：授权范围与安全属性必须符合预期，不满足直接报错
DO $$
DECLARE
    v_cnt integer;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_codex' AND rolcanlogin) THEN
        RAISE EXCEPTION 'ro_codex 不存在或不可登录';
    END IF;

    -- 引擎内部层一律不得有 USAGE
    SELECT count(*) INTO v_cnt
      FROM pg_namespace n
     WHERE n.nspname IN ('dwd', 'dws', 'stg', 'ods', 'meta', 'serving')
       AND has_schema_privilege('ro_codex', n.oid, 'USAGE');
    IF v_cnt <> 0 THEN
        RAISE EXCEPTION 'ro_codex 不应能访问 dwd/dws/stg/ods/meta/serving，实际有 % 个', v_cnt;
    END IF;

    -- 业务三层必须有 USAGE
    SELECT count(*) INTO v_cnt
      FROM pg_namespace n
     WHERE n.nspname IN ('ads', 'ads_cn', '业务')
       AND has_schema_privilege('ro_codex', n.oid, 'USAGE');
    IF v_cnt <> 3 THEN
        RAISE EXCEPTION 'ro_codex 缺少业务层 USAGE（期望 3 个，实际 %）', v_cnt;
    END IF;

    -- 含客户原话的对象必须不可读
    IF has_table_privilege('ro_codex', 'ads.return_analysis_detail', 'SELECT') THEN
        RAISE EXCEPTION 'ro_codex 不得读取 ads.return_analysis_detail（含客户原话）';
    END IF;

    -- 只读护栏必须生效
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles
         WHERE rolname = 'ro_codex'
           AND array_to_string(rolconfig, ',') LIKE '%default_transaction_read_only=on%'
    ) THEN
        RAISE EXCEPTION 'ro_codex 未设置 default_transaction_read_only=on';
    END IF;
END;
$$;

COMMIT;
