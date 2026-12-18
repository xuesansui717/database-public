-- 113_logistics_add_jiufang_agl_accounts.sql
-- 补齐多货代物流的九方(jiufang) / AGL 来源账号。
--
-- 背景：022 建立物流来源账号时只有 8 家（聆风/昂泰/深鑫通/方拓/迈创/长河/斑马/珩远）。
-- 之后 /home/user/code/物流发货 侧接入了九方（2026-10 上线）和 AGL（2026-11-02 上线），
-- 抓取与飞书写入都正常，但 meta.source_account 一直没登记这两家。
-- 而物流入口 logistics/database.py 的 _INSERT_RAW_SQL / _UPSERT_STAGING_SQL 是
-- INNER JOIN meta.source_account ON account_code = input.provider_code，
-- 没有账号行 → 记录被**静默丢弃**，meta.sync_run 仍记 success：
--   2026-11-17 07:30 那轮 rows_read=1260，facts_upserted=1191，
--   差值 ≈ 九方 48 + AGL 13 + 少量取消单，与日志吻合。
--
-- 本迁移只新增两条来源账号，不改任何既有对象；登记后下一轮 logistics-sync
-- （--days 90）会自动把窗口内九方/AGL 记录补进 ods/stg/dwd，无需单独回溯脚本。
BEGIN;

WITH source AS (
    SELECT source_system_id
    FROM meta.source_system
    WHERE source_code = 'logistics'
),
accounts(account_code, account_name, kind) AS (
    VALUES
        ('jiufang', '九方', 'jiufang'),
        ('agl',     'AGL',  'agl')
)
INSERT INTO meta.source_account (
    source_system_id,
    account_code,
    account_name,
    settings
)
SELECT
    source.source_system_id,
    accounts.account_code,
    accounts.account_name,
    jsonb_build_object('kind', accounts.kind)
FROM source
CROSS JOIN accounts
ON CONFLICT (source_system_id, account_code) DO UPDATE
SET account_name = EXCLUDED.account_name,
    enabled = true,
    settings = meta.source_account.settings || EXCLUDED.settings,
    updated_at = now();

-- 断言：两家账号必须存在且启用，否则上面说的 INNER JOIN 仍会静默丢数。
DO $$
DECLARE
    missing text;
BEGIN
    SELECT string_agg(expected.code, ', ' ORDER BY expected.code)
    INTO missing
    FROM (VALUES ('agl'), ('jiufang')) AS expected(code)
    WHERE NOT EXISTS (
        SELECT 1
        FROM meta.source_account AS account
        JOIN meta.source_system AS system
          ON system.source_system_id = account.source_system_id
        WHERE system.source_code = 'logistics'
          AND account.account_code = expected.code
          AND account.enabled
    );

    IF missing IS NOT NULL THEN
        RAISE EXCEPTION '物流来源账号缺失或未启用: %', missing;
    END IF;
END;
$$;

COMMIT;
