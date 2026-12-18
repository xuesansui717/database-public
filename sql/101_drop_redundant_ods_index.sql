-- 删除 ODS 上冗余的复合索引（2026-11-12，迁移 101）
--
-- `idx_source_api_raw_record` = (source_account_id, resource_code, source_record_id)，
-- 2,022 MB；而同一张表上已有唯一索引
-- `source_api_raw_source_account_id_resource_code_source_recor_key`
-- = (source_account_id, resource_code, source_record_id, source_record_version, payload_hash)。
--
-- 前者的三列是后者五列的**严格前缀**，任何能用前者服务的查询（等值/前缀匹配）都能用后者，
-- 后者只是多两列、略大一点。实测使用量：唯一索引 1.10 亿次扫描，冗余索引 3,000 万次
-- ——那些扫描会自动转移到唯一索引上，不会产生功能缺失。
--
-- 收益：释放约 2 GB；`ods.source_api_raw` 每次写入少维护一棵 2 GB 的 btree
-- （该表每天写入数万行，写入放大明显）。删除前已确认没有查询只按
-- `resource_code` 或 `source_record_id` 单独过滤依赖它
-- （那类查询用 `idx_source_api_raw_resource_time` 的 (source_account_id, resource_code) 前缀）。
BEGIN;

DROP INDEX IF EXISTS ods.idx_source_api_raw_record;

DO $$
BEGIN
    IF to_regclass('ods.idx_source_api_raw_record') IS NOT NULL THEN
        RAISE EXCEPTION 'ods.idx_source_api_raw_record 仍存在，删除失败';
    END IF;
    IF to_regclass('ods.source_api_raw_source_account_id_resource_code_source_recor_key') IS NULL THEN
        RAISE EXCEPTION '唯一索引缺失：冗余索引是它的前缀，它必须存在';
    END IF;
END;
$$;

COMMIT;
