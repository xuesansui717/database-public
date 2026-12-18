-- 迁移执行台账（2026-11-09）
--
-- 背景：此前 `data_platform.py migrate <id>` 只执行 SQL 文件，没有任何"是否已执行"的记录。
-- 2026-11-09 同日连续上线 092/093 时，无法从库内确认哪些迁移已应用；一旦有人重复执行
-- 或修改已执行过的迁移文件（AGENTS §10 明确禁止），只能靠人肉记忆。
-- 本迁移只新增一张台账表，不改任何业务对象；执行记录由 run_migration() 自动写入。
BEGIN;

CREATE TABLE IF NOT EXISTS meta.schema_migration (
    filename text PRIMARY KEY,
    checksum text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now(),
    applied_by text
);

COMMENT ON TABLE meta.schema_migration IS
    '向前迁移执行台账：文件名 + 文件 sha256 + 执行时间；checksum 变化说明已执行过的迁移被改过';
COMMENT ON COLUMN meta.schema_migration.checksum IS
    '迁移文件内容的 sha256（前16位）；与库内记录不一致时 run_migration 拒绝重复执行';

COMMIT;
