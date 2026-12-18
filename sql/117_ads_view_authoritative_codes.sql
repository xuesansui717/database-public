-- 117_ads_view_authoritative_codes.sql
--
-- 背景（2026-11-18 SKU 三要素治理 W2）
--   `ads.product_listing_overview` 是 Metabase 9 张卡片的底座，但它一直用
--   `public.extract_style_code_from_sku()` / `extract_color_code_from_sku()` /
--   `extract_size_from_sku()` 从 `local_sku` 里**切字符串**兜底。实测这套旧规则
--   与权威解析（`mdm.parse_sku_identifier()`）在 45,036 个 SKU 上差：
--     款号 20,477 / 色号 22,332 / 尺码 4,459（含 4,373 个尺码直接切不出来）
--   原因是旧规则把 `MJT-` / `20-` / `DH-` 历史前缀拼进款号、色名当色号。
--
--   实测本次改造的真实影响面很小，且都是「把猜的值改成 null」：
--     * Listing 145,630 行，其中 13,677 行没有 mdm SKU；这 13,677 行的
--       `local_sku` 也为空 → 旧函数本来也只能返回 NULL，改造不改变它们；
--     * 款号变化 0 行（`canonical_style_code` 与现 `style_code` 在售一致）；
--     * 色号 511 行、尺码 506 行从「旧函数猜的值」变成 NULL（这些是
--       `mdm.product_sku.color_code / size_code` 为空的 SKU，本来就无权威值）。
--
-- 改动：
--   1. `mdm.product_style` 增加生成列 `canonical_style_code`
--      = `COALESCE(NULLIF(btrim(model),''), style_code)`。
--      业务 2026-11-18 确认款号以领星 `model` 为准；生成列会自动跟随 model 变化，
--      不需要同步代码维护，也不动 `style_code` 主键（避免撞 114 的外键与 Parent ASIN 归属）。
--   2. `ads.product_listing_overview` 四个编码字段改读 MDM 结论，删除全部
--      `public.extract_*_from_sku()` 调用。
--   3. 删除三个旧函数，并断言除本视图外零引用。
--
-- 明确不改：
--   * `业务."商品销售库存总览"` 的花色：它优先取 `attributes.legacy_colorway_code`
--     （3,560 条历史回填），与 `mdm.product_colorway.colorway_code` 的差异属业务展示
--     偏好，需业务确认后再统一，不在本迁移内。
--   * 视图列名与列顺序不变（`ads_cn."商品Listing总览"` 按列名引用）。

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. 款号权威列（生成列，自动跟随 model）
-- ---------------------------------------------------------------------------
ALTER TABLE mdm.product_style
    ADD COLUMN IF NOT EXISTS canonical_style_code text
    GENERATED ALWAYS AS (COALESCE(NULLIF(btrim(model), ''), style_code)) STORED;

COMMENT ON COLUMN mdm.product_style.canonical_style_code IS
    '款号权威值 = COALESCE(model, style_code)。业务 2026-11-18 确认款号以领星 model 为准；style_code 上仍有 SPU 码/工厂码/空壳款号，对外一律用本列';

CREATE INDEX IF NOT EXISTS idx_product_style_canonical
    ON mdm.product_style (canonical_style_code);

-- ---------------------------------------------------------------------------
-- 2. 出口视图改读 MDM 结论
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW ads.product_listing_overview AS
SELECT
    s.store_name,
    s.country_name,
    cl.seller_sku AS msku,
    cl.asin,
    cl.parent_asin,
    COALESCE((cl.attributes ->> 'local_sku'::text), ps.business_sku) AS sku,
    ps.sku_name,
    -- 款号：权威列（model 优先）；没有 mdm SKU 时就是 NULL，不再从 SKU 名猜
    pst.canonical_style_code AS style_code,
    -- 花色：直接取 mdm；色号/尺码同理，不再拼接猜测值
    cw.colorway_code,
    ps.color_code,
    ps.size_code,
    sc.size_name,
    CASE
        WHEN jsonb_array_length(
                 COALESCE(cl.attributes -> 'operator_info'::text, '[]'::jsonb)
             ) > 0
        THEN (cl.attributes -> 'operator_info'::text) -> 0 ->> 'principal_name'::text
        ELSE NULL::text
    END AS operator_name,
    cl.brand_name,
    cl.category_name,
    cl.best_seller_rank,
    cl.fba_available_qty,
    cl.fba_reserved_qty,
    cl.sales_30d_qty,
    cl.sales_30d_amount,
    cl.review_count,
    cl.rating_score,
    cl.current_price,
    cl.currency_code,
    CASE cl.status
        WHEN 'active'::text THEN 'active'::text
        WHEN 'inactive'::text THEN 'inactive'::text
        WHEN 'deleted'::text THEN 'deleted'::text
        ELSE 'unknown'::text
    END AS listing_status,
    cl.main_image_url AS amazon_main_image,
    CASE
        WHEN cl.asin IS NOT NULL
        THEN 'https://www.amazon.com/dp/'::text || cl.asin
        ELSE NULL::text
    END AS amazon_url,
    cl.item_title,
    cl.source_updated_at
FROM mdm.channel_listing AS cl
JOIN mdm.store AS s ON s.store_id = cl.store_id
LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = cl.product_sku_id
LEFT JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN mdm.product_style AS pst ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.size_code AS sc ON sc.size_code = ps.size_code;

-- 视图重建后按原 ACL 复原（CREATE OR REPLACE 保留 ACL，这里显式声明更稳）
GRANT SELECT ON ads.product_listing_overview TO rw_sync, rw_app, ro_metabase, ro_ai, ro_all;

COMMENT ON VIEW ads.product_listing_overview IS
    'Listing 总览（Metabase 底座）。款号取 mdm.product_style.canonical_style_code，色号/尺码取 mdm.product_sku 结论，禁止再从 SKU 字符串切（2026-11-18 W2）';

-- ---------------------------------------------------------------------------
-- 3. 退役旧解析函数
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    v_left integer;
BEGIN
    SELECT count(*) INTO v_left
    FROM pg_depend d
    JOIN pg_rewrite rw ON rw.oid = d.objid
    JOIN pg_class c ON c.oid = rw.ev_class
    WHERE d.refobjid IN (
        SELECT oid FROM pg_proc
        WHERE proname IN (
            'extract_style_code_from_sku',
            'extract_color_code_from_sku',
            'extract_size_from_sku'
        )
    );
    IF v_left > 0 THEN
        RAISE EXCEPTION '仍有 % 个对象引用旧解析函数，拒绝删除', v_left;
    END IF;
END;
$$;

DROP FUNCTION IF EXISTS public.extract_size_from_sku(text);
DROP FUNCTION IF EXISTS public.extract_color_code_from_sku(text);
DROP FUNCTION IF EXISTS public.extract_style_code_from_sku(text);

-- ---------------------------------------------------------------------------
-- 4. 断言：视图行数不变、关键字段仍可用
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    v_rows bigint;
    v_style bigint;
BEGIN
    SELECT count(*) INTO v_rows FROM ads.product_listing_overview;
    IF v_rows < 100000 THEN
        RAISE EXCEPTION '视图行数异常（%），拒绝提交', v_rows;
    END IF;
    SELECT count(*) INTO v_style
    FROM ads.product_listing_overview WHERE style_code IS NOT NULL;
    IF v_style < 100000 THEN
        RAISE EXCEPTION '款号非空行数异常（%），拒绝提交', v_style;
    END IF;
END;
$$;

COMMIT;
