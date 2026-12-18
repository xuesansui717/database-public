-- 007_add_chinese_comments.sql
-- 目的：给所有表和字段添加中文注释，方便理解
-- 执行后，在 DBeaver 等工具中鼠标悬停可看到中文说明

BEGIN;

-- =====================================================================
-- 说明：本脚本为所有表和字段添加中文注释
-- 分层架构：ODS(原始) → STG(暂存) → MDM(主数据) → ADS(应用视图)
-- =====================================================================


-- ===================================================================
-- ODS层 - 原始数据
-- ===================================================================

-- ods.source_api_raw
COMMENT ON TABLE ods.source_api_raw IS '统一原始数据表 - 所有外部 API 的原始 JSON 数据存储在这里';
COMMENT ON COLUMN ods.source_api_raw.raw_id IS '原始记录唯一ID（自增主键）';
COMMENT ON COLUMN ods.source_api_raw.source_system_id IS '来源系统ID（1=领星）';
COMMENT ON COLUMN ods.source_api_raw.source_account_id IS '来源账号ID（领星账号）';
COMMENT ON COLUMN ods.source_api_raw.resource_code IS '资源类型（store=店铺, spu=SPU, product=产品, listing=Listing）';
COMMENT ON COLUMN ods.source_api_raw.source_record_id IS '来源记录ID（领星的 sid、product_id 等）';
COMMENT ON COLUMN ods.source_api_raw.source_record_version IS '记录版本号（默认为空）';
COMMENT ON COLUMN ods.source_api_raw.source_created_at IS '来源系统创建时间';
COMMENT ON COLUMN ods.source_api_raw.source_updated_at IS '来源系统更新时间';
COMMENT ON COLUMN ods.source_api_raw.operation_type IS '操作类型（snapshot=快照, delta=增量）';
COMMENT ON COLUMN ods.source_api_raw.payload IS 'API 返回的完整 JSON 数据';
COMMENT ON COLUMN ods.source_api_raw.payload_hash IS 'JSON 数据的哈希值（用于去重）';
COMMENT ON COLUMN ods.source_api_raw.sync_run_id IS '同步批次ID';
COMMENT ON COLUMN ods.source_api_raw.ingested_at IS '数据入库时间';


-- ===================================================================
-- STG层 - 暂存数据
-- ===================================================================

-- stg.lingxing_store
COMMENT ON TABLE stg.lingxing_store IS '领星店铺表 - 解析自领星 API 的店铺数据';
COMMENT ON COLUMN stg.lingxing_store.source_account_id IS '领星账号ID';
COMMENT ON COLUMN stg.lingxing_store.sid IS '领星店铺ID（店铺唯一标识）';
COMMENT ON COLUMN stg.lingxing_store.mid IS '领星市场ID';
COMMENT ON COLUMN stg.lingxing_store.store_name IS '店铺名称';
COMMENT ON COLUMN stg.lingxing_store.seller_id IS '卖家ID';
COMMENT ON COLUMN stg.lingxing_store.seller_account_id IS '卖家账号ID';
COMMENT ON COLUMN stg.lingxing_store.account_name IS '账号名称';
COMMENT ON COLUMN stg.lingxing_store.region IS '地区';
COMMENT ON COLUMN stg.lingxing_store.country IS '国家';
COMMENT ON COLUMN stg.lingxing_store.marketplace_id IS '市场ID';
COMMENT ON COLUMN stg.lingxing_store.has_ads_setting IS '是否有广告设置';
COMMENT ON COLUMN stg.lingxing_store.status IS '状态';
COMMENT ON COLUMN stg.lingxing_store.raw_id IS '关联的原始记录ID';
COMMENT ON COLUMN stg.lingxing_store.source_payload IS '完整 JSON 数据';
COMMENT ON COLUMN stg.lingxing_store.first_seen_at IS '首次入库时间';
COMMENT ON COLUMN stg.lingxing_store.last_seen_at IS '最后更新时间';

-- stg.lingxing_spu
COMMENT ON TABLE stg.lingxing_spu IS '领星 SPU 表 - SPU 是款式+颜色的组合（对应运营的父 ASIN）';
COMMENT ON COLUMN stg.lingxing_spu.source_account_id IS '领星账号ID';
COMMENT ON COLUMN stg.lingxing_spu.ps_id IS '领星 SPU ID';
COMMENT ON COLUMN stg.lingxing_spu.spu IS 'SPU 编码（款式+颜色，如 KY001-01）';
COMMENT ON COLUMN stg.lingxing_spu.spu_name IS 'SPU 名称';
COMMENT ON COLUMN stg.lingxing_spu.model IS '款号（Model，如 KY001）';
COMMENT ON COLUMN stg.lingxing_spu.category_id IS '分类ID';
COMMENT ON COLUMN stg.lingxing_spu.brand_id IS '品牌ID';
COMMENT ON COLUMN stg.lingxing_spu.developer_uid IS '开发负责人UID';
COMMENT ON COLUMN stg.lingxing_spu.buyer_uid IS '采购负责人UID';
COMMENT ON COLUMN stg.lingxing_spu.purchase_price IS '采购单价';
COMMENT ON COLUMN stg.lingxing_spu.purchase_lead_time_days IS '采购交期（天）';
COMMENT ON COLUMN stg.lingxing_spu.status IS '状态';
COMMENT ON COLUMN stg.lingxing_spu.source_created_at IS '领星创建时间';
COMMENT ON COLUMN stg.lingxing_spu.raw_id IS '关联的原始记录ID';
COMMENT ON COLUMN stg.lingxing_spu.source_payload IS '完整 JSON 数据';
COMMENT ON COLUMN stg.lingxing_spu.first_seen_at IS '首次入库时间';
COMMENT ON COLUMN stg.lingxing_spu.last_seen_at IS '最后更新时间';

-- stg.lingxing_product
COMMENT ON TABLE stg.lingxing_product IS '领星产品表 - SKU 级别的产品数据（SPU+尺码）';
COMMENT ON COLUMN stg.lingxing_product.source_account_id IS '领星账号ID';
COMMENT ON COLUMN stg.lingxing_product.product_id IS '领星产品ID';
COMMENT ON COLUMN stg.lingxing_product.ps_id IS '所属 SPU ID';
COMMENT ON COLUMN stg.lingxing_product.spu IS 'SPU 编码';
COMMENT ON COLUMN stg.lingxing_product.sku IS 'SKU 编码（完整，如 KY001-01-M）';
COMMENT ON COLUMN stg.lingxing_product.sku_identifier IS 'SKU 标识符';
COMMENT ON COLUMN stg.lingxing_product.product_name IS '产品名称';
COMMENT ON COLUMN stg.lingxing_product.category_id IS '分类ID';
COMMENT ON COLUMN stg.lingxing_product.category_name IS '分类名称';
COMMENT ON COLUMN stg.lingxing_product.brand_id IS '品牌ID';
COMMENT ON COLUMN stg.lingxing_product.brand_name IS '品牌名称';
COMMENT ON COLUMN stg.lingxing_product.status IS '状态';
COMMENT ON COLUMN stg.lingxing_product.status_text IS '状态文本';
COMMENT ON COLUMN stg.lingxing_product.is_combo IS '是否组合商品';
COMMENT ON COLUMN stg.lingxing_product.purchase_price IS '采购单价';
COMMENT ON COLUMN stg.lingxing_product.purchase_lead_time_days IS '采购交期（天）';
COMMENT ON COLUMN stg.lingxing_product.source_created_at IS '领星创建时间';
COMMENT ON COLUMN stg.lingxing_product.source_updated_at IS '领星更新时间';
COMMENT ON COLUMN stg.lingxing_product.attributes IS '产品属性（JSON）';
COMMENT ON COLUMN stg.lingxing_product.custom_fields IS '自定义字段（JSON）';
COMMENT ON COLUMN stg.lingxing_product.supplier_quotes IS '供应商报价（JSON）';
COMMENT ON COLUMN stg.lingxing_product.developer_uid IS '开发负责人UID';
COMMENT ON COLUMN stg.lingxing_product.buyer_uid IS '采购负责人UID';
COMMENT ON COLUMN stg.lingxing_product.image_url IS '产品图片 URL';
COMMENT ON COLUMN stg.lingxing_product.enabled IS '是否启用';
COMMENT ON COLUMN stg.lingxing_product.global_tags IS '全局标签（JSON数组）';
COMMENT ON COLUMN stg.lingxing_product.purchase_shipping IS '采购运费';
COMMENT ON COLUMN stg.lingxing_product.raw_id IS '关联的原始记录ID';
COMMENT ON COLUMN stg.lingxing_product.source_payload IS '完整 JSON 数据';
COMMENT ON COLUMN stg.lingxing_product.first_seen_at IS '首次入库时间';
COMMENT ON COLUMN stg.lingxing_product.last_seen_at IS '最后更新时间';

-- stg.lingxing_listing
COMMENT ON TABLE stg.lingxing_listing IS '领星 Listing 表 - 亚马逊商品 Listing 数据（MSKU/ASIN 级别）';
COMMENT ON COLUMN stg.lingxing_listing.source_account_id IS '领星账号ID';
COMMENT ON COLUMN stg.lingxing_listing.sid IS '领星店铺ID';
COMMENT ON COLUMN stg.lingxing_listing.seller_sku IS '亚马逊MSKU（卖家SKU）';
COMMENT ON COLUMN stg.lingxing_listing.listing_id IS 'Listing ID';
COMMENT ON COLUMN stg.lingxing_listing.local_sku IS '领星本地SKU（对应公司SKU）';
COMMENT ON COLUMN stg.lingxing_listing.local_name IS '本地商品名称';
COMMENT ON COLUMN stg.lingxing_listing.asin IS '亚马逊商品唯一标识ASIN';
COMMENT ON COLUMN stg.lingxing_listing.parent_asin IS '父ASIN（变体组）';
COMMENT ON COLUMN stg.lingxing_listing.fnsku IS '亚马逊物流SKU';
COMMENT ON COLUMN stg.lingxing_listing.marketplace IS '市场';
COMMENT ON COLUMN stg.lingxing_listing.currency_code IS '币种';
COMMENT ON COLUMN stg.lingxing_listing.price IS '售价';
COMMENT ON COLUMN stg.lingxing_listing.status IS '状态';
COMMENT ON COLUMN stg.lingxing_listing.is_deleted IS '是否已删除';
COMMENT ON COLUMN stg.lingxing_listing.fulfillment_channel_type IS '配送方式（FBA/FBM）';
COMMENT ON COLUMN stg.lingxing_listing.source_opened_at IS '开售时间';
COMMENT ON COLUMN stg.lingxing_listing.source_updated_at IS '领星更新时间';
COMMENT ON COLUMN stg.lingxing_listing.pair_updated_at IS '配对更新时间';
COMMENT ON COLUMN stg.lingxing_listing.raw_id IS '关联的原始记录ID';
COMMENT ON COLUMN stg.lingxing_listing.source_payload IS '完整 JSON 数据';
COMMENT ON COLUMN stg.lingxing_listing.first_seen_at IS '首次入库时间';
COMMENT ON COLUMN stg.lingxing_listing.last_seen_at IS '最后更新时间';
COMMENT ON COLUMN stg.lingxing_listing.operator_info IS '运营负责人信息（JSON数组）';
COMMENT ON COLUMN stg.lingxing_listing.image_url IS '商品缩略图 URL';
COMMENT ON COLUMN stg.lingxing_listing.item_title IS 'Amazon Listing 标题';
COMMENT ON COLUMN stg.lingxing_listing.landed_price IS '实际到手价（含促销、运费）';
COMMENT ON COLUMN stg.lingxing_listing.listing_price IS '优惠价';
COMMENT ON COLUMN stg.lingxing_listing.shipping_fee IS '运费';
COMMENT ON COLUMN stg.lingxing_listing.global_tags IS '全局标签（JSON数组）';
COMMENT ON COLUMN stg.lingxing_listing.first_order_at IS '首单日期';
COMMENT ON COLUMN stg.lingxing_listing.category_rank IS 'BSR 类目排名（JSON数组）';


-- ===================================================================
-- MDM层 - 主数据
-- ===================================================================

-- mdm.store
COMMENT ON TABLE mdm.store IS '店铺主数据 - 公司统一的店铺信息';
COMMENT ON COLUMN mdm.store.store_id IS '店铺ID（主键）';
COMMENT ON COLUMN mdm.store.channel_id IS '渠道ID';
COMMENT ON COLUMN mdm.store.marketplace_id IS '市场ID';
COMMENT ON COLUMN mdm.store.store_name IS '店铺名称';
COMMENT ON COLUMN mdm.store.store_code IS '店铺代码';
COMMENT ON COLUMN mdm.store.seller_id IS '卖家ID';
COMMENT ON COLUMN mdm.store.country_name IS '国家名称';
COMMENT ON COLUMN mdm.store.status IS '状态';
COMMENT ON COLUMN mdm.store.attributes IS '扩展属性（JSON）';
COMMENT ON COLUMN mdm.store.created_at IS '创建时间';
COMMENT ON COLUMN mdm.store.updated_at IS '更新时间';

-- mdm.marketplace
COMMENT ON TABLE mdm.marketplace IS '市场/站点表 - 亚马逊各国站点（美国、日本、英国等）';
COMMENT ON COLUMN mdm.marketplace.marketplace_id IS '市场ID（主键）';
COMMENT ON COLUMN mdm.marketplace.channel_id IS '渠道ID';
COMMENT ON COLUMN mdm.marketplace.external_marketplace_id IS '外部市场ID';
COMMENT ON COLUMN mdm.marketplace.marketplace_name IS '市场名称（如 美国、日本）';
COMMENT ON COLUMN mdm.marketplace.country_code IS '国家代码（ISO，如 US、JP）';
COMMENT ON COLUMN mdm.marketplace.currency_code IS '币种（USD、JPY）';
COMMENT ON COLUMN mdm.marketplace.domain IS 'Amazon 站点域名（如 amazon.com）';
COMMENT ON COLUMN mdm.marketplace.created_at IS '创建时间';
COMMENT ON COLUMN mdm.marketplace.updated_at IS '更新时间';

-- mdm.product_style
COMMENT ON TABLE mdm.product_style IS '款号层 - 产品款式主数据（第一层：款号）';
COMMENT ON COLUMN mdm.product_style.product_style_id IS '款式ID（主键）';
COMMENT ON COLUMN mdm.product_style.style_code IS '款号（Model，如 KY001）';
COMMENT ON COLUMN mdm.product_style.style_name IS '款式名称';
COMMENT ON COLUMN mdm.product_style.category_id IS '分类ID';
COMMENT ON COLUMN mdm.product_style.brand_id IS '品牌ID';
COMMENT ON COLUMN mdm.product_style.developer_uid IS '开发负责人UID';
COMMENT ON COLUMN mdm.product_style.buyer_uid IS '采购负责人UID';
COMMENT ON COLUMN mdm.product_style.status IS '状态';
COMMENT ON COLUMN mdm.product_style.attributes IS '扩展属性（JSON）';
COMMENT ON COLUMN mdm.product_style.created_at IS '创建时间';
COMMENT ON COLUMN mdm.product_style.updated_at IS '更新时间';

-- mdm.product_colorway
COMMENT ON TABLE mdm.product_colorway IS '花色/SPU层 - 款号+颜色组合（第二层：运营父ASIN单位）';
COMMENT ON COLUMN mdm.product_colorway.product_colorway_id IS 'SPU ID（主键）';
COMMENT ON COLUMN mdm.product_colorway.product_style_id IS '所属款号ID';
COMMENT ON COLUMN mdm.product_colorway.colorway_code IS '花色编码（如 01、02）';
COMMENT ON COLUMN mdm.product_colorway.colorway_name IS '花色名称';
COMMENT ON COLUMN mdm.product_colorway.category_id IS '分类ID';
COMMENT ON COLUMN mdm.product_colorway.brand_id IS '品牌ID';
COMMENT ON COLUMN mdm.product_colorway.developer_uid IS '开发负责人UID';
COMMENT ON COLUMN mdm.product_colorway.buyer_uid IS '采购负责人UID';
COMMENT ON COLUMN mdm.product_colorway.purchase_price IS '采购单价';
COMMENT ON COLUMN mdm.product_colorway.purchase_lead_time_days IS '采购交期（天）';
COMMENT ON COLUMN mdm.product_colorway.status IS '状态';
COMMENT ON COLUMN mdm.product_colorway.attributes IS '扩展属性（JSON）';
COMMENT ON COLUMN mdm.product_colorway.created_at IS '创建时间';
COMMENT ON COLUMN mdm.product_colorway.updated_at IS '更新时间';

-- mdm.product_sku
COMMENT ON TABLE mdm.product_sku IS 'SKU层 - 公司统一产品SKU主数据（第三层：花色+尺码）';
COMMENT ON COLUMN mdm.product_sku.product_sku_id IS 'SKU ID（主键）';
COMMENT ON COLUMN mdm.product_sku.product_colorway_id IS '所属花色ID';
COMMENT ON COLUMN mdm.product_sku.product_style_id IS '所属款号ID';
COMMENT ON COLUMN mdm.product_sku.business_sku IS '公司SKU（唯一，如 KY001-01-M）';
COMMENT ON COLUMN mdm.product_sku.sku_name IS 'SKU 名称';
COMMENT ON COLUMN mdm.product_sku.color_code IS '颜色码（从SKU解析，如 01）';
COMMENT ON COLUMN mdm.product_sku.size_code IS '尺码码（从SKU解析，如 M、03T）';
COMMENT ON COLUMN mdm.product_sku.category_id IS '分类ID';
COMMENT ON COLUMN mdm.product_sku.brand_id IS '品牌ID';
COMMENT ON COLUMN mdm.product_sku.developer_uid IS '开发负责人UID';
COMMENT ON COLUMN mdm.product_sku.buyer_uid IS '采购负责人UID';
COMMENT ON COLUMN mdm.product_sku.purchase_price IS '采购单价';
COMMENT ON COLUMN mdm.product_sku.purchase_lead_time_days IS '采购交期（天）';
COMMENT ON COLUMN mdm.product_sku.status IS '状态';
COMMENT ON COLUMN mdm.product_sku.attributes IS '扩展属性（JSON）';
COMMENT ON COLUMN mdm.product_sku.image_url IS '产品图片URL';
COMMENT ON COLUMN mdm.product_sku.enabled IS '是否启用';
COMMENT ON COLUMN mdm.product_sku.global_tags IS '全局标签（JSON）';
COMMENT ON COLUMN mdm.product_sku.purchase_shipping IS '采购运费';
COMMENT ON COLUMN mdm.product_sku.created_at IS '创建时间';
COMMENT ON COLUMN mdm.product_sku.updated_at IS '更新时间';

-- mdm.size_code
COMMENT ON TABLE mdm.size_code IS '标准尺码对照表 - SKU尺码码的校验枚举集与名称来源';
COMMENT ON COLUMN mdm.size_code.size_code IS '尺码码（主键，如 M、03T、12W）';
COMMENT ON COLUMN mdm.size_code.size_group IS '尺码分组（kids=童装, adult=成人, plus=大码）';
COMMENT ON COLUMN mdm.size_code.size_name IS '国际尺码名称（如 2XL）';
COMMENT ON COLUMN mdm.size_code.description IS '尺码描述（如 加加大、2-3岁）';
COMMENT ON COLUMN mdm.size_code.age_range IS '适用年龄（童装专用）';
COMMENT ON COLUMN mdm.size_code.height_cm IS '适用身高（童装专用）';
COMMENT ON COLUMN mdm.size_code.sort_order IS '排序号';
COMMENT ON COLUMN mdm.size_code.status IS '状态';
COMMENT ON COLUMN mdm.size_code.created_at IS '创建时间';
COMMENT ON COLUMN mdm.size_code.updated_at IS '更新时间';

-- mdm.channel_listing
COMMENT ON TABLE mdm.channel_listing IS 'Listing主数据 - 亚马逊MSKU/ASIN与公司SKU的对应关系';
COMMENT ON COLUMN mdm.channel_listing.channel_listing_id IS 'Listing ID（主键）';
COMMENT ON COLUMN mdm.channel_listing.store_id IS '店铺ID';
COMMENT ON COLUMN mdm.channel_listing.product_sku_id IS '公司SKU ID';
COMMENT ON COLUMN mdm.channel_listing.seller_sku IS '亚马逊MSKU（卖家SKU）';
COMMENT ON COLUMN mdm.channel_listing.listing_id IS 'Listing ID';
COMMENT ON COLUMN mdm.channel_listing.asin IS 'ASIN';
COMMENT ON COLUMN mdm.channel_listing.parent_asin IS '父ASIN';
COMMENT ON COLUMN mdm.channel_listing.fnsku IS 'FNSKU';
COMMENT ON COLUMN mdm.channel_listing.listing_name IS 'Listing名称';
COMMENT ON COLUMN mdm.channel_listing.currency_code IS '币种';
COMMENT ON COLUMN mdm.channel_listing.current_price IS '当前售价';
COMMENT ON COLUMN mdm.channel_listing.fulfillment_type IS '配送方式';
COMMENT ON COLUMN mdm.channel_listing.status IS '状态';
COMMENT ON COLUMN mdm.channel_listing.source_updated_at IS '来源更新时间';
COMMENT ON COLUMN mdm.channel_listing.attributes IS '扩展属性（JSON）';
COMMENT ON COLUMN mdm.channel_listing.image_url IS '缩略图URL';
COMMENT ON COLUMN mdm.channel_listing.item_title IS 'Amazon标题';
COMMENT ON COLUMN mdm.channel_listing.landed_price IS '实际到手价';
COMMENT ON COLUMN mdm.channel_listing.listing_price IS '优惠价';
COMMENT ON COLUMN mdm.channel_listing.global_tags IS '全局标签（JSON）';
COMMENT ON COLUMN mdm.channel_listing.first_order_at IS '首单日期';
COMMENT ON COLUMN mdm.channel_listing.category_rank IS 'BSR排名（JSON）';
COMMENT ON COLUMN mdm.channel_listing.main_image_url IS 'Amazon主图URL（原图）';
COMMENT ON COLUMN mdm.channel_listing.created_at IS '创建时间';
COMMENT ON COLUMN mdm.channel_listing.updated_at IS '更新时间';

-- mdm.entity_xref
COMMENT ON TABLE mdm.entity_xref IS '实体跨系统映射表 - 外部系统ID与公司内部ID的对应关系';
COMMENT ON COLUMN mdm.entity_xref.entity_xref_id IS '映射ID（主键）';
COMMENT ON COLUMN mdm.entity_xref.source_system_id IS '来源系统ID（1=领星）';
COMMENT ON COLUMN mdm.entity_xref.source_account_id IS '来源账号ID';
COMMENT ON COLUMN mdm.entity_xref.source_entity_type IS '来源实体类型（store=店铺等）';
COMMENT ON COLUMN mdm.entity_xref.source_record_id IS '来源记录ID';
COMMENT ON COLUMN mdm.entity_xref.source_record_version IS '来源记录版本';
COMMENT ON COLUMN mdm.entity_xref.entity_type IS '内部实体类型';
COMMENT ON COLUMN mdm.entity_xref.entity_id IS '内部实体ID（关联mdm表）';
COMMENT ON COLUMN mdm.entity_xref.is_current IS '是否当前有效映射';
COMMENT ON COLUMN mdm.entity_xref.valid_from IS '生效时间';
COMMENT ON COLUMN mdm.entity_xref.valid_to IS '失效时间';
COMMENT ON COLUMN mdm.entity_xref.attributes IS '扩展属性（JSON）';
COMMENT ON COLUMN mdm.entity_xref.created_at IS '创建时间';

COMMIT;
