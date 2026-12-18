-- 007_add_chinese_comments.sql
-- 给核心表和字段添加中文注释

BEGIN;

-- ========================================
-- Schema 注释
-- ========================================
COMMENT ON SCHEMA ods IS '原始数据层 - 存储外部系统返回的原始 JSON，永不修改';
COMMENT ON SCHEMA stg IS '暂存层 - 从 ODS 解析的表结构化数据，可重跑刷新';
COMMENT ON SCHEMA mdm IS '主数据层 - 公司统一的核心业务实体，唯一真相源';
COMMENT ON SCHEMA ads IS '应用层 - 给业务查询用的视图（英文）';
COMMENT ON SCHEMA ads_cn IS '应用层 - 给运营/BI 查询用的视图（中文）';

-- ========================================
-- ODS 层
-- ========================================
COMMENT ON TABLE ods.source_api_raw IS '统一原始数据表 - 所有外部 API 的原始 JSON 数据';

-- ========================================
-- STG 层
-- ========================================
COMMENT ON TABLE stg.lingxing_store IS '领星店铺表 - 从领星 API 同步的店铺数据';
COMMENT ON TABLE stg.lingxing_spu IS '领星 SPU 表 - SPU = 款式+颜色（对应运营父 ASIN）';
COMMENT ON TABLE stg.lingxing_product IS '领星产品表 - SKU 级别数据（SPU+尺码）';
COMMENT ON TABLE stg.lingxing_listing IS '领星 Listing 表 - 亚马逊 MSKU/ASIN 数据';

-- ========================================
-- MDM 层 - 核心表
-- ========================================

-- 商品三层（款号 → 花色 → SKU）
COMMENT ON TABLE mdm.product_style IS '款号层 - 公司统一的款式主数据，style_code 是稳定款号';
COMMENT ON COLUMN mdm.product_style.product_style_id IS '款号ID（主键）';
COMMENT ON COLUMN mdm.product_style.style_code IS '款号代码（如 KY001）';
COMMENT ON COLUMN mdm.product_style.style_name IS '款号名称';
COMMENT ON COLUMN mdm.product_style.brand_id IS '品牌ID';
COMMENT ON COLUMN mdm.product_style.product_category_id IS '分类ID';
COMMENT ON COLUMN mdm.product_style.lifecycle_status IS '生命周期状态';
COMMENT ON COLUMN mdm.product_style.source_updated_at IS '来源更新时间';
COMMENT ON COLUMN mdm.product_style.attributes IS '扩展属性（JSON）';
COMMENT ON COLUMN mdm.product_style.created_at IS '创建时间';
COMMENT ON COLUMN mdm.product_style.updated_at IS '更新时间';

COMMENT ON TABLE mdm.product_colorway IS '花色/SPU 层 - 款号+颜色，运营父 ASIN 聚合单位';
COMMENT ON COLUMN mdm.product_colorway.product_colorway_id IS '花色ID（主键）';
COMMENT ON COLUMN mdm.product_colorway.colorway_code IS 'SPU花色编码（如 KY001-01）';
COMMENT ON COLUMN mdm.product_colorway.product_style_id IS '所属款号ID';
COMMENT ON COLUMN mdm.product_colorway.color_code IS '颜色码（如 01）';
COMMENT ON COLUMN mdm.product_colorway.color_name IS '颜色名称';
COMMENT ON COLUMN mdm.product_colorway.colorway_name IS '花色名称';
COMMENT ON COLUMN mdm.product_colorway.parent_asin IS '亚马逊父ASIN';
COMMENT ON COLUMN mdm.product_colorway.lifecycle_status IS '生命周期状态';
COMMENT ON COLUMN mdm.product_colorway.source_updated_at IS '来源更新时间';
COMMENT ON COLUMN mdm.product_colorway.attributes IS '扩展属性（JSON）';
COMMENT ON COLUMN mdm.product_colorway.created_at IS '创建时间';
COMMENT ON COLUMN mdm.product_colorway.updated_at IS '更新时间';

COMMENT ON TABLE mdm.product_sku IS '公司统一产品 SKU 主数据 - business_sku 对应公司SKU';
COMMENT ON COLUMN mdm.product_sku.product_sku_id IS 'SKU ID（主键）';
COMMENT ON COLUMN mdm.product_sku.business_sku IS '公司SKU编码（如 KY001-01-M）';
COMMENT ON COLUMN mdm.product_sku.sku_name IS 'SKU名称';
COMMENT ON COLUMN mdm.product_sku.product_style_id IS '所属款号ID';
COMMENT ON COLUMN mdm.product_sku.product_colorway_id IS '所属花色ID';
COMMENT ON COLUMN mdm.product_sku.brand_id IS '品牌ID';
COMMENT ON COLUMN mdm.product_sku.product_category_id IS '分类ID';
COMMENT ON COLUMN mdm.product_sku.color_code IS '颜色码（从 SKU 解析）';
COMMENT ON COLUMN mdm.product_sku.color_name IS '颜色名称';
COMMENT ON COLUMN mdm.product_sku.size_code IS '尺码码（从 SKU 解析）';
COMMENT ON COLUMN mdm.product_sku.size_name IS '尺码名称（关联尺码对照表）';
COMMENT ON COLUMN mdm.product_sku.lifecycle_status IS '生命周期状态';
COMMENT ON COLUMN mdm.product_sku.source_updated_at IS '来源更新时间';
COMMENT ON COLUMN mdm.product_sku.purchase_price IS '采购单价';
COMMENT ON COLUMN mdm.product_sku.purchase_lead_time_days IS '采购交期（天）';
COMMENT ON COLUMN mdm.product_sku.developer_uid IS '开发负责人UID';
COMMENT ON COLUMN mdm.product_sku.buyer_uid IS '采购负责人UID';
COMMENT ON COLUMN mdm.product_sku.attributes IS '扩展属性（JSON）';
COMMENT ON COLUMN mdm.product_sku.created_at IS '创建时间';
COMMENT ON COLUMN mdm.product_sku.updated_at IS '更新时间';

-- 尺码表
COMMENT ON TABLE mdm.size_code IS '标准尺码对照表 - 供应链维护，SKU 尺码码的校验枚举集';
COMMENT ON COLUMN mdm.size_code.size_code IS '尺码码（如 M、L、06Y）';
COMMENT ON COLUMN mdm.size_code.size_group IS '尺码分组（kids=童装、adult=成人、plus=大码）';
COMMENT ON COLUMN mdm.size_code.size_name IS '尺码名称（如 2XL、12 Women）';
COMMENT ON COLUMN mdm.size_code.description IS '描述（如"加加大"、"5-6岁"）';
COMMENT ON COLUMN mdm.size_code.age_range IS '童装年龄范围';
COMMENT ON COLUMN mdm.size_code.height_cm IS '童装适用身高';
COMMENT ON COLUMN mdm.size_code.sort_order IS '排序号';
COMMENT ON COLUMN mdm.size_code.status IS '状态';
COMMENT ON COLUMN mdm.size_code.created_at IS '创建时间';
COMMENT ON COLUMN mdm.size_code.updated_at IS '更新时间';

-- 渠道/店铺
COMMENT ON TABLE mdm.marketplace IS '市场/站点表 - 亚马逊各国站点（美国、日本、英国等）';
COMMENT ON COLUMN mdm.marketplace.marketplace_id IS '市场ID（主键）';
COMMENT ON COLUMN mdm.marketplace.marketplace_name IS '市场名称（如"美国"、"日本"）';
COMMENT ON COLUMN mdm.marketplace.country_code IS '国家代码（如 US、JP）';
COMMENT ON COLUMN mdm.marketplace.currency_code IS '货币代码（如 USD、JPY）';
COMMENT ON COLUMN mdm.marketplace.domain IS 'Amazon 站点域名（如 amazon.com）';

COMMENT ON TABLE mdm.store IS '店铺主数据 - 公司统一的店铺信息';
COMMENT ON COLUMN mdm.store.store_id IS '店铺ID（主键）';
COMMENT ON COLUMN mdm.store.store_name IS '店铺名称';
COMMENT ON COLUMN mdm.store.marketplace_id IS '所属市场ID';
COMMENT ON COLUMN mdm.store.country_name IS '国家名称';

COMMENT ON TABLE mdm.channel_listing IS '渠道 Listing 主数据 - 店铺+MSKU+ASIN 与公司SKU的关系';
COMMENT ON COLUMN mdm.channel_listing.channel_listing_id IS 'Listing ID（主键）';
COMMENT ON COLUMN mdm.channel_listing.store_id IS '店铺ID（关联 mdm.store）';
COMMENT ON COLUMN mdm.channel_listing.product_sku_id IS '公司SKU ID（关联 mdm.product_sku）';
COMMENT ON COLUMN mdm.channel_listing.seller_sku IS '亚马逊MSKU（卖家SKU）';
COMMENT ON COLUMN mdm.channel_listing.asin IS '亚马逊商品唯一标识ASIN';
COMMENT ON COLUMN mdm.channel_listing.parent_asin IS '父ASIN（变体组）';
COMMENT ON COLUMN mdm.channel_listing.fnsku IS '亚马逊物流SKU';
COMMENT ON COLUMN mdm.channel_listing.listing_name IS 'Listing 名称';
COMMENT ON COLUMN mdm.channel_listing.currency_code IS '货币代码';
COMMENT ON COLUMN mdm.channel_listing.current_price IS '当前售价';
COMMENT ON COLUMN mdm.channel_listing.status IS '状态';
COMMENT ON COLUMN mdm.channel_listing.image_url IS '商品缩略图 URL';
COMMENT ON COLUMN mdm.channel_listing.item_title IS 'Amazon Listing 标题';
COMMENT ON COLUMN mdm.channel_listing.main_image_url IS 'Amazon 主图 URL（原图）';

-- 实体映射
COMMENT ON TABLE mdm.entity_xref IS '实体跨系统映射表 - 外部系统ID与公司内部ID的对应关系';
COMMENT ON COLUMN mdm.entity_xref.entity_xref_id IS '映射ID（主键）';
COMMENT ON COLUMN mdm.entity_xref.entity_type IS '内部实体类型（store、product_sku等）';
COMMENT ON COLUMN mdm.entity_xref.entity_id IS '内部实体ID（mdm 表的主键）';
COMMENT ON COLUMN mdm.entity_xref.source_system_id IS '来源系统ID（1=领星）';
COMMENT ON COLUMN mdm.entity_xref.source_account_id IS '来源账号ID';
COMMENT ON COLUMN mdm.entity_xref.source_entity_type IS '来源实体类型（store、product等）';
COMMENT ON COLUMN mdm.entity_xref.source_record_id IS '来源记录ID（领星的 sid、product_id）';
COMMENT ON COLUMN mdm.entity_xref.is_current IS '是否当前有效映射';

-- ========================================
-- ADS 层视图
-- ========================================
COMMENT ON VIEW ads.product_listing_overview IS '商品与 Listing 关系总览 - 含 Amazon 商品链接和主图';
COMMENT ON VIEW ads_cn."商品Listing总览" IS '商品 Listing 总览（中文）- 款号→花色→SKU→MSKU/ASIN 完整链路';

COMMIT;
