-- 132_backfill_codes_from_sku_name.sql
--
-- 业务规则（2026-11-19）：SKU 名是标准三段时以 SKU 名为准。
-- 实测 `20-YSS667-00-14Y` 的识别码只有 `YSS667-00`（缺尺码段），
-- 于是 color_code / size_code 一直为空，但 SKU 名里其实写全了（00 / 14Y）。
--
-- 本迁移对**识别码解析不出色号或尺码、但 SKU 名标准三段**的 SKU 做一次性回填：
--   color_code = SKU 名第 2 段（补零两位）
--   size_code  = SKU 名第 3 段（按 normalize_size_code 归一）
-- 原值留痕到 attributes（code_source='sku_name'）。
--
-- 为什么不会被下轮同步覆盖：
--   `_refresh_mdm` 的 upsert 用 `color_code = COALESCE(EXCLUDED.color_code, 现有值)`，
--   识别码解析不出时 EXCLUDED 为 NULL → 保留本次回填值。
--
-- 根治仍需领星补全识别码（把 `YSS667-00` 补成 `YSS667-00-14Y`），
-- 否则这类 SKU 永远依赖 SKU 名。

BEGIN;

WITH parsed AS (
    SELECT
        s.product_sku_id,
        s.business_sku,
        s.color_code AS old_color,
        s.size_code AS old_size,
        regexp_replace(btrim(s.business_sku), '^(20|90|DH|CD|MJT|YZ)-', '') AS stripped
    FROM mdm.product_sku AS s
    WHERE s.business_sku ~ '^(20|90|DH|CD|MJT|YZ)-'
      AND s.sku_identifier IS NOT NULL
),
std AS (
    SELECT p.*,
           substring(p.stripped from '^[A-Za-z][A-Za-z0-9]*-([0-9]{1,2})-[A-Za-z0-9]+$') AS name_color,
           substring(p.stripped from '^[A-Za-z][A-Za-z0-9]*-[0-9]{1,2}-([A-Za-z0-9]+)$') AS name_size
    FROM parsed AS p
)
UPDATE mdm.product_sku AS s
SET color_code = COALESCE(s.color_code, lpad(st.name_color, 2, '0')),
    size_code = COALESCE(s.size_code,
        (SELECT ns.normalized FROM mdm.normalize_size_code(st.name_size) AS ns
         WHERE ns.status IN ('normalized', 'padded'))),
    attributes = coalesce(s.attributes, '{}'::jsonb) || jsonb_build_object(
        'code_source', 'sku_name',
        'code_filled_at', now()),
    updated_at = now()
FROM std AS st
WHERE s.product_sku_id = st.product_sku_id
  AND st.name_color IS NOT NULL
  AND st.name_size IS NOT NULL
  AND (s.color_code IS NULL OR s.size_code IS NULL);

COMMIT;
