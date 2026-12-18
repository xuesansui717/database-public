-- 128_sku_style_conflict_view.sql
--
-- 背景（2026-11-19）：业务看到「SKU 名 / mdm 款号 / override」三列对比时问"这是什么表"。
-- 答案是：不是单表，而是 `mdm.product_sku`（SKU 与识别码）
--   + `mdm.product_style`（库内款号 canonical_style_code）
--   + `mdm.sku_style_override`（款号归位覆盖）
--   + `mdm.parse_sku_identifier()`（识别码解析出的款号/色号/尺码）
-- 的关联结果。这类检查每天都在人工拼 SQL，固化成视图供 AI/业务直接查。
--
-- 分类（issue_type）：
--   prefix_only        识别码首段带 20-/90-/DH-/CD-/MJT- 等前缀，去前缀后与库内款号一致 → **不是问题**
--   factory_code       识别码首段是 GZ/GZY 工厂码 → 正常（色号作用域是工厂码）
--   real_conflict      去掉前缀后仍不一致 → **需要业务确认**
--   identifier_missing 识别码为空/解析不出 → 需领星补录
--
-- 只读视图，不改任何数据。

BEGIN;

CREATE OR REPLACE VIEW ads.sku_style_conflict AS
WITH base AS (
    SELECT
        s.product_sku_id,
        s.business_sku,
        s.sku_identifier,
        st.style_code AS stored_style_code,
        st.canonical_style_code,
        cw.colorway_code,
        s.color_code,
        s.size_code,
        o.canonical_style_code AS override_style_code,
        p.style_code AS identifier_style,
        p.color_code AS identifier_color,
        p.size_code AS identifier_size
    FROM mdm.product_sku AS s
    LEFT JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
    LEFT JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = s.product_colorway_id
    LEFT JOIN mdm.sku_style_override AS o
           ON o.business_sku = s.business_sku AND o.enabled
    CROSS JOIN LATERAL mdm.parse_sku_identifier(s.sku_identifier) AS p
),
stripped AS (
    SELECT b.*,
           regexp_replace(coalesce(b.identifier_style, ''), '^(20|90|DH|CD|MJT|YZ)-', '') AS ident_stripped
    FROM base AS b
)
SELECT
    x.product_sku_id,
    x.business_sku,
    x.sku_identifier,
    x.identifier_style,
    x.ident_stripped,
    x.stored_style_code,
    x.canonical_style_code,
    x.override_style_code,
    x.colorway_code,
    x.color_code,
    x.size_code,
    x.identifier_color,
    x.identifier_size,
    CASE
        WHEN x.sku_identifier IS NULL OR btrim(x.sku_identifier) = ''
            THEN 'identifier_missing'
        WHEN x.identifier_style ~ '^(GZ|GZY)'
            THEN 'factory_code'
        WHEN x.ident_stripped = x.canonical_style_code
            THEN 'prefix_only'
        WHEN x.canonical_style_code IS NULL
            THEN 'style_missing'
        ELSE 'real_conflict'
    END AS issue_type,
    (x.product_sku_id IN (
        SELECT DISTINCT d.product_sku_id FROM dws.msku_sales_daily AS d
        WHERE d.sales_date >= current_date - 90 AND d.product_sku_id IS NOT NULL
    )) AS is_active_90d,
    (SELECT sum(d.units_sold) FROM dws.msku_sales_daily AS d
     WHERE d.product_sku_id = x.product_sku_id AND d.sales_date >= current_date - 90) AS units_90d
FROM stripped AS x
WHERE x.identifier_style IS DISTINCT FROM x.canonical_style_code
   OR x.sku_identifier IS NULL
   OR btrim(x.sku_identifier) = '';

COMMENT ON VIEW ads.sku_style_conflict IS
    'SKU 款号一致性检查：识别码解析出的款号 vs 库内款号(canonical_style_code) 不一致的清单。issue_type 区分 prefix_only(非问题)/factory_code(正常)/real_conflict(需业务确认)/identifier_missing(需补录)';

GRANT SELECT ON ads.sku_style_conflict TO rw_sync, rw_app, ro_metabase, ro_ai, ro_all;

COMMIT;
