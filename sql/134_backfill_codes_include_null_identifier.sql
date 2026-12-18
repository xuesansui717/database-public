-- 134_backfill_codes_include_null_identifier.sql
--
-- 133 的 CTE 仍带 `WHERE s.sku_identifier IS NOT NULL`，于是「识别码为空」但
-- 「SKU 名标准三段」的 58 条（色号+尺码）还是补不上。
-- 按业务规则（SKU 名标准即按 SKU 名），识别码为空更应该用 SKU 名补。
--
-- 本迁移去掉该限制。

BEGIN;

WITH std AS (
    SELECT
        s.product_sku_id,
        substring(stripped.s from '^[A-Za-z][A-Za-z0-9]*-([0-9]{1,2})-[A-Za-z0-9]+$') AS name_color,
        substring(stripped.s from '^[A-Za-z][A-Za-z0-9]*-[0-9]{1,2}-([A-Za-z0-9]+)$') AS name_size
    FROM mdm.product_sku AS s
    CROSS JOIN LATERAL (
        SELECT regexp_replace(btrim(s.business_sku), '^(20|90|DH|CD|MJT|YZ)-', '') AS s
    ) AS stripped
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
