-- 139_fix_colorway_style_ownership.sql
--
-- `ads.sku_master` 建好后立刻暴露：**4,884 个 SKU（在售 1,591）的花色所属款号与 SKU 款号不一致**。
-- 原因是款号归位（迁移 114/131）只改了 `product_sku.product_style_id`，
-- 没改 `product_colorway.product_style_id` —— 于是 SKU 说 YSS670、花色还挂 YSS508，
-- 按花色汇总会串到别的款。
--
-- 本迁移修正花色归属：对一个花色下的 SKU **全部属于同一款号**的情况（7,305 个花色里
-- 有 884 个不一致），把 `product_colorway.product_style_id` 改成该款号。
--
-- 安全边界：
--   * 只处理「花色下 SKU 款号唯一」的花色；跨多款号的 13 个不动；
--   * 改动后若与该款号下已有同色号花色冲突的 16 个跳过（保持原状，留给人工）；
--   * **不改 colorway_code**（编码与 Parent ASIN 归属相关，另案处理）。

BEGIN;

WITH fix AS (
    SELECT
        cw.product_colorway_id,
        cw.color_code,
        (SELECT st.product_style_id
         FROM mdm.product_sku AS s
         JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
         WHERE s.product_colorway_id = cw.product_colorway_id
         GROUP BY st.product_style_id
         LIMIT 1) AS target_style_id
    FROM mdm.product_colorway AS cw
    WHERE EXISTS (
        SELECT 1 FROM mdm.product_sku AS s
        JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
        WHERE s.product_colorway_id = cw.product_colorway_id
          AND st.product_style_id <> cw.product_style_id
    )
),
safe AS (
    SELECT f.product_colorway_id, f.target_style_id
    FROM fix AS f
    WHERE f.target_style_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM mdm.product_colorway AS c2
          WHERE c2.product_style_id = f.target_style_id
            AND c2.color_code IS NOT DISTINCT FROM f.color_code
            AND c2.product_colorway_id <> f.product_colorway_id
      )
)
UPDATE mdm.product_colorway AS cw
SET product_style_id = safe.target_style_id,
    attributes = coalesce(cw.attributes, '{}'::jsonb) || jsonb_build_object(
        'style_ownership_fixed_at', now(),
        'style_ownership_prev', cw.product_style_id),
    updated_at = now()
FROM safe
WHERE cw.product_colorway_id = safe.product_colorway_id;

COMMIT;
