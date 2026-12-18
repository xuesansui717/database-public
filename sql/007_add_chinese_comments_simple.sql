-- 007_add_chinese_comments_simple.sql
-- 给核心表添加中文注释（超精简版，只注释表和关键字段）

BEGIN;

-- Schema 注释
COMMENT ON SCHEMA ods IS '原始数据层 - 存储外部系统返回的原始 JSON，永不修改';
COMMENT ON SCHEMA stg IS '暂存层 - 从 ODS 解析的表结构化数据，可重跑刷新';
COMMENT ON SCHEMA mdm IS '主数据层 - 公司统一的核心业务实体，唯一真相源';
COMMENT ON SCHEMA ads IS '应用层 - 给业务查询用的视图（英文）';
COMMENT ON SCHEMA ads_cn IS '应用层 - 给运营/BI 查询用的视图（中文）';

-- ODS 层
COMMENT ON TABLE ods.source_api_raw IS '统一原始数据表 - 所有外部 API 的原始 JSON 数据';

-- STG 层
COMMENT ON TABLE stg.lingxing_store IS '领星店铺表 - 从领星 API 同步的店铺数据';
COMMENT ON TABLE stg.lingxing_spu IS '领星 SPU 表 - SPU = 款式+颜色（对应运营父 ASIN）';
COMMENT ON TABLE stg.lingxing_product IS '领星产品表 - SKU 级别数据（SPU+尺码）';
COMMENT ON TABLE stg.lingxing_listing IS '领星 Listing 表 - 亚马逊 MSKU/ASIN 数据';

-- MDM 层 - 商品三层
COMMENT ON TABLE mdm.product_style IS '款号层 - 公司统一的款式主数据，style_code 是稳定款号';
COMMENT ON COLUMN mdm.product_style.style_code IS '款号代码（如 KY001）';
COMMENT ON COLUMN mdm.product_style.model IS 'Model 款号（从领星同步，可能不唯一）';

COMMENT ON TABLE mdm.product_colorway IS '花色/SPU 层 - 款号+颜色，运营父 ASIN 聚合单位';
COMMENT ON COLUMN mdm.product_colorway.colorway_code IS 'SPU花色编码（如 KY001-01）';
COMMENT ON COLUMN mdm.product_colorway.color_code IS '颜色码（如 01）';
COMMENT ON COLUMN mdm.product_colorway.parent_asin IS '亚马逊父ASIN';

COMMENT ON TABLE mdm.product_sku IS 'SKU 层 - 公司统一产品 SKU，business_sku 对应公司SKU';
COMMENT ON COLUMN mdm.product_sku.business_sku IS '公司SKU编码（如 KY001-01-M）';
COMMENT ON COLUMN mdm.product_sku.product_style_id IS '所属款号ID';
COMMENT ON COLUMN mdm.product_sku.product_colorway_id IS '所属花色ID';
COMMENT ON COLUMN mdm.product_sku.color_code IS '颜色码（从 SKU 解析）';
COMMENT ON COLUMN mdm.product_sku.size_code IS '尺码码（从 SKU 解析）';
COMMENT ON COLUMN mdm.product_sku.size_name IS '尺码名称（关联尺码对照表）';

-- 尺码表
COMMENT ON TABLE mdm.size_code IS '标准尺码对照表 - 供应链维护，SKU 尺码码的校验枚举集';
COMMENT ON COLUMN mdm.size_code.size_code IS '尺码码（如 M、L、06Y）';
COMMENT ON COLUMN mdm.size_code.size_group IS '尺码分组（kids=童装、adult=成人、plus=大码）';
COMMENT ON COLUMN mdm.size_code.size_name IS '尺码名称（如 2XL、12 Women）';

-- 渠道/店铺
COMMENT ON TABLE mdm.marketplace IS '市场/站点表 - 亚马逊各国站点（美国、日本、英国等）';
COMMENT ON COLUMN mdm.marketplace.marketplace_name IS '市场名称（如"美国"、"日本"）';
COMMENT ON COLUMN mdm.marketplace.country_code IS '国家代码（如 US、JP）';
COMMENT ON COLUMN mdm.marketplace.domain IS 'Amazon 站点域名（如 amazon.com）';

COMMENT ON TABLE mdm.store IS '店铺主数据 - 公司统一的店铺信息';
COMMENT ON COLUMN mdm.store.store_name IS '店铺名称';
COMMENT ON COLUMN mdm.store.country_name IS '国家名称';

COMMENT ON TABLE mdm.channel_listing IS '渠道 Listing 主数据 - 店铺+MSKU+ASIN 与公司SKU的关系';
COMMENT ON COLUMN mdm.channel_listing.seller_sku IS '亚马逊MSKU（卖家SKU）';
COMMENT ON COLUMN mdm.channel_listing.asin IS '亚马逊商品唯一标识ASIN';
COMMENT ON COLUMN mdm.channel_listing.parent_asin IS '父ASIN（变体组）';
COMMENT ON COLUMN mdm.channel_listing.fnsku IS '亚马逊物流SKU';
COMMENT ON COLUMN mdm.channel_listing.main_image_url IS 'Amazon 主图 URL（原图）';

-- 映射表
COMMENT ON TABLE mdm.entity_xref IS '实体跨系统映射表 - 外部系统ID与公司内部ID的对应关系';
COMMENT ON COLUMN mdm.entity_xref.source_system_id IS '来源系统ID（1=领星）';
COMMENT ON COLUMN mdm.entity_xref.entity_type IS '内部实体类型（store、product_sku等）';
COMMENT ON COLUMN mdm.entity_xref.entity_id IS '内部实体ID（关联 mdm 表）';

-- 其他配置表
COMMENT ON TABLE mdm.brand IS '品牌表';
COMMENT ON TABLE mdm.channel IS '渠道表 - 销售渠道（Amazon、eBay等）';
COMMENT ON TABLE mdm.product_category IS '产品分类表';

COMMIT;
