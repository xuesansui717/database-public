-- 129_fix_sku_style_conflict_lateral.sql
--
-- 128 用了 `CROSS JOIN LATERAL mdm.parse_sku_identifier(...)`，识别码解析不出三段时
-- 函数返回 0 行，**整条 SKU 被 JOIN 过滤掉** —— 例如 `20-YSS667-00-14Y` 的识别码
-- 只有两段（`YSS667-00`），在视图里查不到。这类恰恰是最该暴露的。
--
-- 改为 LEFT JOIN LATERAL ... ON TRUE，并把「解析不出」也纳入 issue_type。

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
    LEFT JOIN LATERAL mdm.parse_sku_identifier(s.sku_identifier) AS p ON TRUE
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
        WHEN x.identifier_style IS NULL
            THEN 'identifier_unparsable'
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
WHERE x.sku_identifier IS NULL
   OR btrim(x.sku_identifier) = ''
   OR x.identifier_style IS NULL
   OR x.identifier_style IS DISTINCT FROM x.canonical_style_code;

COMMENT ON VIEW ads.sku_style_conflict IS
    'SKU 款号一致性检查。issue_type：factory_code 工厂码(正常) / prefix_only 仅前缀差异(非问题) / real_conflict 真不一致(需业务确认) / identifier_unparsable 识别码解析不出 / identifier_missing 识别码为空';

GRANT SELECT ON ads.sku_style_conflict TO rw_sync, rw_app, ro_metabase, ro_ai, ro_all;

COMMIT;
