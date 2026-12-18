-- 133_backfill_codes_all_prefixes.sql
--
-- 132 的 WHERE 条件写成了 `business_sku ~ '^(20|90|DH|CD|MJT|YZ)-'`（只处理带历史前缀的），
-- 漏掉了本来就干净写法的 SKU（如 `YSS516-15-16W`、`20-YSS629-00-S` 之外的那些）。
-- 实测漏 58 条色号 + 58 条尺码（都不在售）。
--
-- 本迁移去掉前缀限制：只要「识别码解析不出色号/尺码」且「SKU 名标准三段」，就用 SKU 名补。

BEGIN;

WITH parsed AS (
    SELECT
        s.product_sku_id,
        s.business_sku,
        regexp_replace(btrim(s.business_sku), '^(20|90|DH|CD|MJT|YZ)-', '') AS stripped
    FROM mdm.product_sku AS s
    WHERE s.sku_identifier IS NOT NULL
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
