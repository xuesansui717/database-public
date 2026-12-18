-- 创建全库只读账号 ro_all（2026-11-12，业务方明确授权）
--
-- 权限范围：company_data 当前全部业务 schema 的所有表、分区表、视图、物化视图、
-- 外部表和序列，包括 ODS 原始响应、客户原话、供应商支付信息等敏感数据。
--
-- 阿里云 RDS 的管理员 yzyw 没有内置角色 pg_read_all_data 的 ADMIN OPTION，不能
-- `GRANT pg_read_all_data TO ro_all`。因此本迁移采用等价的显式授权，并为当前对象
-- 创建者 yzyw/rw_app/rw_sync 配置默认权限，使这些现有 schema 中未来新增的数据对象
-- 自动可读。未来若新增一个全新的 schema，仍需在创建该 schema 的迁移中补：
--   GRANT USAGE ON SCHEMA <new_schema> TO ro_all;
--   ALTER DEFAULT PRIVILEGES ... GRANT SELECT ... TO ro_all;
--
-- 密码不写入迁移。迁移后运行：
--   python scripts/set_role_password.py --role ro_all --env-var PWD_RO_ALL
-- 随机密码只写入被 gitignore 的本地 .env。
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_all') THEN
        CREATE ROLE ro_all LOGIN INHERIT
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
            CONNECTION LIMIT 3
            PASSWORD NULL;
    END IF;
END;
$$;

-- 若角色已存在，幂等收紧属性；不在迁移中覆盖或清空已有密码。
ALTER ROLE ro_all LOGIN INHERIT
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    CONNECTION LIMIT 3;

GRANT CONNECT ON DATABASE company_data TO ro_all;

-- 当前所有非系统 schema 和数据对象均可读。
DO $$
DECLARE
    v_schema record;
BEGIN
    FOR v_schema IN
        SELECT nspname
          FROM pg_namespace
         WHERE nspname NOT LIKE 'pg\_%' ESCAPE '\'
           AND nspname <> 'information_schema'
    LOOP
        EXECUTE format('GRANT USAGE ON SCHEMA %I TO ro_all', v_schema.nspname);
        EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO ro_all', v_schema.nspname);
        EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO ro_all', v_schema.nspname);
    END LOOP;
END;
$$;

-- 现有 schema 中未来由这三个工程角色创建的对象自动可读。
DO $$
DECLARE
    v_schema record;
    v_owner text;
BEGIN
    FOREACH v_owner IN ARRAY ARRAY['yzyw', 'rw_app', 'rw_sync']
    LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_owner) THEN
            FOR v_schema IN
                SELECT nspname
                  FROM pg_namespace
                 WHERE nspname NOT LIKE 'pg\_%' ESCAPE '\'
                   AND nspname <> 'information_schema'
            LOOP
                EXECUTE format(
                    'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT SELECT ON TABLES TO ro_all',
                    v_owner, v_schema.nspname
                );
                EXECUTE format(
                    'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT SELECT ON SEQUENCES TO ro_all',
                    v_owner, v_schema.nspname
                );
            END LOOP;
        END IF;
    END LOOP;
END;
$$;

-- 会话级护栏：即便以后有人误授写权限，默认事务仍拒绝持久数据写入。
ALTER ROLE ro_all SET default_transaction_read_only = on;
ALTER ROLE ro_all SET statement_timeout = '5min';
ALTER ROLE ro_all SET lock_timeout = '15s';
ALTER ROLE ro_all SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE ro_all SET search_path = public, ads, ads_cn, "业务", serving, dws, dwd, mdm, stg, ods, meta, app, size_sheet_automation, supplier_ro, pg_catalog;

-- 断言：安全属性和现有对象覆盖必须符合预期。
DO $$
DECLARE
    v_missing_schemas integer;
    v_missing_tables integer;
    v_missing_sequences integer;
    v_write_tables integer;
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_roles
         WHERE rolname = 'ro_all'
           AND rolcanlogin
           AND rolinherit
           AND NOT rolsuper
           AND NOT rolcreatedb
           AND NOT rolcreaterole
           AND NOT rolreplication
           AND NOT rolbypassrls
           AND rolconnlimit = 3
    ) THEN
        RAISE EXCEPTION 'ro_all 角色安全属性不符合预期';
    END IF;

    IF pg_has_role('ro_all', 'pg_write_all_data', 'MEMBER') THEN
        RAISE EXCEPTION 'ro_all 不得继承 pg_write_all_data';
    END IF;

    IF NOT has_database_privilege('ro_all', current_database(), 'CONNECT') THEN
        RAISE EXCEPTION 'ro_all 缺少数据库 CONNECT 权限';
    END IF;

    SELECT count(*) INTO v_missing_schemas
      FROM pg_namespace n
     WHERE n.nspname NOT LIKE 'pg\_%' ESCAPE '\'
       AND n.nspname <> 'information_schema'
       AND NOT has_schema_privilege('ro_all', n.oid, 'USAGE');
    IF v_missing_schemas <> 0 THEN
        RAISE EXCEPTION 'ro_all 有 % 个现有 schema 缺少 USAGE', v_missing_schemas;
    END IF;

    SELECT count(*) INTO v_missing_tables
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname NOT LIKE 'pg\_%' ESCAPE '\'
       AND n.nspname <> 'information_schema'
       AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
       AND NOT has_table_privilege('ro_all', c.oid, 'SELECT');
    IF v_missing_tables <> 0 THEN
        RAISE EXCEPTION 'ro_all 有 % 个现有表/视图不可读', v_missing_tables;
    END IF;

    -- 必须先 MATERIALIZED 出纯序列清单：优化器可能重排 AND 条件，若直接在
    -- pg_class 上调用 has_sequence_privilege，会对 TOAST 表提前求值并报 WrongObjectType。
    WITH sequences AS MATERIALIZED (
        SELECT c.oid
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname NOT LIKE 'pg\_%' ESCAPE '\'
           AND n.nspname <> 'information_schema'
           AND c.relkind = 'S'
    )
    SELECT count(*) INTO v_missing_sequences
      FROM sequences
     WHERE NOT has_sequence_privilege('ro_all', oid, 'SELECT');
    IF v_missing_sequences <> 0 THEN
        RAISE EXCEPTION 'ro_all 有 % 个现有序列不可读', v_missing_sequences;
    END IF;

    SELECT count(*) INTO v_write_tables
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname NOT LIKE 'pg\_%' ESCAPE '\'
       AND n.nspname <> 'information_schema'
       AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
       AND (
            has_table_privilege('ro_all', c.oid, 'INSERT')
         OR has_table_privilege('ro_all', c.oid, 'UPDATE')
         OR has_table_privilege('ro_all', c.oid, 'DELETE')
         OR has_table_privilege('ro_all', c.oid, 'TRUNCATE')
       );
    IF v_write_tables <> 0 THEN
        RAISE EXCEPTION 'ro_all 意外获得 % 个对象的持久写权限', v_write_tables;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_roles
         WHERE rolname = 'ro_all'
           AND array_to_string(rolconfig, ',') LIKE '%default_transaction_read_only=on%'
    ) THEN
        RAISE EXCEPTION 'ro_all 未设置 default_transaction_read_only=on';
    END IF;
END;
$$;

COMMIT;
