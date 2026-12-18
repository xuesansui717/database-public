-- 005_product_colorway_size.sql
-- 目的:按《编码规范-产品SPU-SKU-v1》把商品主数据修正为正确三层
--   款号 Model(product_style) -> SPU 花色(product_colorway,新增) -> SKU(product_sku)
-- 并落地《尺码对照表》(附件 A)。
-- 本迁移只做加法(新表、加列、seed、重建视图),不删除既有对象;
-- product_style 的粒度修正在 scripts/sync_lingxing_catalog.py 的 _refresh_mdm 中完成。
-- 仅向前执行,勿修改已在生产执行过的旧迁移。

BEGIN;

-- =====================================================================
-- 1. 尺码对照表(附件 A)
-- =====================================================================
CREATE TABLE IF NOT EXISTS mdm.size_code (
    size_code   text PRIMARY KEY,               -- SKU 尾段,如 06Y / S / XXL / 12W
    size_group  text NOT NULL,                  -- kids / adult / plus
    size_name   text,                           -- 国际名称,如 2XL / 3XL / 12 Women
    description text,                            -- 描述,如 加加大 / 5-6 岁
    age_range   text,                           -- 童装年龄
    height_cm   text,                           -- 童装适用身高
    sort_order  integer,
    status      text NOT NULL DEFAULT 'active',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE mdm.size_code IS '标准尺码对照表(供应链维护),SKU 尺码码的校验枚举集与名称来源';

INSERT INTO mdm.size_code
    (size_code, size_group, size_name, description, age_range, height_cm, sort_order)
VALUES
    -- A.1 童装(按年龄/身高)
    ('12M', 'kids', NULL, '9-12 个月',   '9-12 个月',   '74-80',  110),
    ('18M', 'kids', NULL, '12-18 个月',  '12-18 个月',  '80-84',  120),
    ('02T', 'kids', NULL, '18M-2 岁',    '18M-2 岁',    '84-91',  130),
    ('03T', 'kids', NULL, '2-3 岁',      '2-3 岁',      '91-99',  140),
    ('04T', 'kids', NULL, '3-4 岁',      '3-4 岁',      '99-106', 150),
    ('05T', 'kids', NULL, '4-5 岁',      '4-5 岁',      '106-114',160),
    ('06Y', 'kids', NULL, '5-6 岁',      '5-6 岁',      '114-122',170),
    ('07Y', 'kids', NULL, '6-7 岁',      '6-7 岁',      '122-130',180),
    ('08Y', 'kids', NULL, '7-8 岁',      '7-8 岁',      '130-137',190),
    ('10Y', 'kids', NULL, '9-10 岁',     '9-10 岁',     '137-145',200),
    ('12Y', 'kids', NULL, '10-11 岁',    '10-11 岁',    '145-152',210),
    ('14Y', 'kids', NULL, '11-12 岁',    '11-12 岁',    '152-158',220),
    ('16Y', 'kids', NULL, '12-13 岁',    '12-13 岁',    '158-164',230),
    -- A.2 服装通用(成人)
    ('XS',   'adult', 'XS',  '加小',   NULL, NULL, 310),
    ('S',    'adult', 'S',   '小码',   NULL, NULL, 320),
    ('M',    'adult', 'M',   '中码',   NULL, NULL, 330),
    ('L',    'adult', 'L',   '大码',   NULL, NULL, 340),
    ('XL',   'adult', 'XL',  '加大',   NULL, NULL, 350),
    ('XXL',  'adult', '2XL', '加加大', NULL, NULL, 360),
    ('XXXL', 'adult', '3XL', '3 加大', NULL, NULL, 370),
    -- A.3 大码(女装)
    ('12W', 'plus', '12 Women', '大码(12 号)', NULL, NULL, 410),
    ('14W', 'plus', '14 Women', '大码(14 号)', NULL, NULL, 420),
    ('16W', 'plus', '16 Women', '大码(16 号)', NULL, NULL, 430),
    ('18W', 'plus', '18 Women', '大码(18 号)', NULL, NULL, 440),
    ('20W', 'plus', '20 Women', '大码(20 号)', NULL, NULL, 450),
    ('22W', 'plus', '22 Women', '大码(22 号)', NULL, NULL, 460),
    ('24W', 'plus', '24 Women', '大码(24 号)', NULL, NULL, 470),
    ('26W', 'plus', '26 Women', '大码(26 号)', NULL, NULL, 480),
    ('28W', 'plus', '28 Women', '大码(28 号)', NULL, NULL, 490),
    ('30W', 'plus', '30 Women', '大码(30 号)', NULL, NULL, 500),
    ('32W', 'plus', '32 Women', '大码(32 号)', NULL, NULL, 510)
ON CONFLICT (size_code) DO UPDATE
SET size_group  = EXCLUDED.size_group,
    size_name   = EXCLUDED.size_name,
    description = EXCLUDED.description,
    age_range   = EXCLUDED.age_range,
    height_cm   = EXCLUDED.height_cm,
    sort_order  = EXCLUDED.sort_order,
    updated_at  = now();

-- =====================================================================
-- 2. 花色 / SPU 层(款号 与 SKU 之间),= 运营父 ASIN 聚合单位
-- =====================================================================
CREATE TABLE IF NOT EXISTS mdm.product_colorway (
    product_colorway_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    colorway_code    text NOT NULL UNIQUE,       -- SPU,如 KY041S26-01
    product_style_id bigint REFERENCES mdm.product_style(product_style_id),
    color_code       text,                       -- 颜色码,如 01(顺序数字,无全局色卡)
    color_name       text,                       -- 颜色名,取自领星或留空
    colorway_name    text,
    parent_asin      text,                       -- 一个 SPU 对应一个 Parent ASIN
    lifecycle_status text,
    source_updated_at timestamptz,
    attributes       jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_product_colorway_style
    ON mdm.product_colorway (product_style_id);

COMMENT ON TABLE mdm.product_colorway IS '花色/SPU 层(款号+颜色),运营父 ASIN 聚合单位,来源领星 spu';

-- =====================================================================
-- 3. product_sku 挂到花色层
-- =====================================================================
ALTER TABLE mdm.product_sku
    ADD COLUMN IF NOT EXISTS product_colorway_id bigint
        REFERENCES mdm.product_colorway(product_colorway_id);

CREATE INDEX IF NOT EXISTS idx_product_sku_colorway
    ON mdm.product_sku (product_colorway_id);

-- =====================================================================
-- 4. 权限
-- =====================================================================
GRANT SELECT, INSERT, UPDATE, DELETE ON mdm.size_code, mdm.product_colorway TO rw_sync;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA mdm TO rw_sync;

-- =====================================================================
-- 5. 重建商品 Listing 总览视图,补 款号/花色/颜色/尺码 + Amazon 链接 + 主图
-- =====================================================================
DROP VIEW IF EXISTS ads.product_listing_overview CASCADE;

CREATE VIEW ads.product_listing_overview AS
SELECT
    s.store_name,
    s.country_name,
    ps.business_sku,
    ps.sku_name,
    pst.style_code,
    cw.colorway_code,
    ps.color_code,
    ps.size_code,
    sc.description AS size_name,
    cl.seller_sku,
    cl.asin,
    cl.parent_asin,
    cl.fnsku,
    cl.status AS listing_status,
    cl.current_price,
    cl.currency_code,
    CASE
        WHEN mp.domain IS NOT NULL AND cl.asin IS NOT NULL
        THEN 'https://www.' || mp.domain || '/dp/' || cl.asin
        ELSE NULL
    END AS amazon_url,
    cl.main_image_url AS amazon_main_image,
    cl.source_updated_at
FROM mdm.channel_listing AS cl
JOIN mdm.store AS s ON s.store_id = cl.store_id
LEFT JOIN mdm.marketplace AS mp ON mp.marketplace_id = s.marketplace_id
LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = cl.product_sku_id
LEFT JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN mdm.product_style AS pst ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.size_code AS sc ON sc.size_code = ps.size_code;

COMMENT ON VIEW ads.product_listing_overview IS
    '标准商品与 Amazon Listing 关系总览,含商品详情页链接(amazon_url)与主图 URL(amazon_main_image)';

-- =====================================================================
-- 6. 重建中文业务视图(因为依赖 ads.product_listing_overview)
-- =====================================================================
CREATE OR REPLACE VIEW ads_cn."商品Listing总览" AS
SELECT
    store_name AS "店铺名称",
    country_name AS "国家或站点",
    style_code AS "款号Model",
    colorway_code AS "SPU花色",
    color_code AS "颜色码",
    size_code AS "尺码码",
    size_name AS "尺码名",
    business_sku AS "公司SKU",
    sku_name AS "商品名称",
    seller_sku AS "亚马逊SKU_MSKU",
    parent_asin AS "Parent_ASIN",
    asin AS "ASIN",
    fnsku AS "FNSKU",
    amazon_url AS "Amazon商品链接",
    amazon_main_image AS "Amazon主图",
    CASE listing_status
        WHEN 'active' THEN '在售'
        WHEN 'inactive' THEN '停售'
        WHEN 'deleted' THEN '已删除'
        ELSE '未知'
    END AS "Listing状态",
    current_price AS "当前售价",
    currency_code AS "币种",
    source_updated_at AS "来源更新时间"
FROM ads.product_listing_overview;

COMMENT ON VIEW ads_cn."商品Listing总览" IS
    '运营查看 款号→SPU花色→SKU→MSKU/ASIN 完整链路的中文对照表(含颜色/尺码/Amazon链接/主图)';


COMMIT;
