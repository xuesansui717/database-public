-- 006_补充高频字段.sql
-- 目的:基于真实数据填充情况,补充 Listing 与产品管理的高频业务字段
-- 依据:scripts/inspect_sample_pair.py 的字段覆盖率分析结果
-- 本迁移只做加法(ADD COLUMN),不删除既有字段;向前执行,勿修改已执行过的旧迁移。

BEGIN;

-- =====================================================================
-- 1. Listing 补充字段(运营、价格、标签、排名)
-- =====================================================================
ALTER TABLE stg.lingxing_listing
    ADD COLUMN IF NOT EXISTS operator_info       jsonb,     -- 运营负责人数组(principal_info)
    ADD COLUMN IF NOT EXISTS image_url           text,      -- 商品缩略图(small_image_url)
    ADD COLUMN IF NOT EXISTS item_title          text,      -- 标题(item_name)
    ADD COLUMN IF NOT EXISTS landed_price        numeric,   -- 实际到手价(含促销/运费/积分)
    ADD COLUMN IF NOT EXISTS listing_price       numeric,   -- 优惠价
    ADD COLUMN IF NOT EXISTS shipping_fee        numeric,   -- 运费(shipping)
    ADD COLUMN IF NOT EXISTS global_tags         jsonb,     -- 全局业务标签
    ADD COLUMN IF NOT EXISTS first_order_at      date,      -- 首单时间
    ADD COLUMN IF NOT EXISTS category_rank       jsonb;     -- BSR 类目排名数组(small_rank)

COMMENT ON COLUMN stg.lingxing_listing.operator_info IS '运营负责人信息数组:principal_uid、principal_name';
COMMENT ON COLUMN stg.lingxing_listing.image_url IS '商品缩略图 URL';
COMMENT ON COLUMN stg.lingxing_listing.item_title IS 'Amazon Listing 标题';
COMMENT ON COLUMN stg.lingxing_listing.landed_price IS '实际到手价(含促销、运费、积分)';
COMMENT ON COLUMN stg.lingxing_listing.listing_price IS '优惠价';
COMMENT ON COLUMN stg.lingxing_listing.category_rank IS 'BSR 类目排名数组(small_rank),含 category、rank、link';

-- =====================================================================
-- 2. 产品管理补充字段(开发人、采购员、图片、启用状态)
-- =====================================================================
ALTER TABLE stg.lingxing_product
    ADD COLUMN IF NOT EXISTS developer_uid       int,       -- 开发人员 id(product_developer_uid)
    ADD COLUMN IF NOT EXISTS buyer_uid           int,       -- 采购员 id(cg_opt_uid)
    ADD COLUMN IF NOT EXISTS image_url           text,      -- 产品图片(pic_url)
    ADD COLUMN IF NOT EXISTS enabled             bool,      -- 启用状态(open_status):true=启用
    ADD COLUMN IF NOT EXISTS global_tags         jsonb,     -- 全局业务标签
    ADD COLUMN IF NOT EXISTS purchase_shipping   numeric;   -- 采购运输成本(cg_transport_costs)

COMMENT ON COLUMN stg.lingxing_product.developer_uid IS '开发人员 uid,关联 account/lists';
COMMENT ON COLUMN stg.lingxing_product.buyer_uid IS '采购员 uid,关联 account/lists';
COMMENT ON COLUMN stg.lingxing_product.image_url IS '产品图片 URL';
COMMENT ON COLUMN stg.lingxing_product.enabled IS '产品启用状态(open_status),区别于 status 停售';
COMMENT ON COLUMN stg.lingxing_product.global_tags IS '产品全局标签(与 Listing 标签打通)';

-- =====================================================================
-- 3. mdm 层同步冗余(非外键字段直接落地)
-- =====================================================================
ALTER TABLE mdm.channel_listing
    ADD COLUMN IF NOT EXISTS image_url           text,
    ADD COLUMN IF NOT EXISTS item_title          text,
    ADD COLUMN IF NOT EXISTS landed_price        numeric,
    ADD COLUMN IF NOT EXISTS listing_price       numeric,
    ADD COLUMN IF NOT EXISTS global_tags         jsonb,
    ADD COLUMN IF NOT EXISTS first_order_at      date,
    ADD COLUMN IF NOT EXISTS category_rank       jsonb,
    ADD COLUMN IF NOT EXISTS main_image_url      text;  -- Amazon 主图(从 small_image_url 计算)

ALTER TABLE mdm.product_sku
    ADD COLUMN IF NOT EXISTS image_url           text,
    ADD COLUMN IF NOT EXISTS enabled             bool,
    ADD COLUMN IF NOT EXISTS global_tags         jsonb,
    ADD COLUMN IF NOT EXISTS purchase_shipping   numeric;

COMMENT ON COLUMN mdm.channel_listing.image_url IS 'Listing 缩略图(75px),来源 stg.small_image_url';
COMMENT ON COLUMN mdm.channel_listing.main_image_url IS 'Amazon 主图 URL(原图,从 image_url 去除尺寸后缀计算)';
COMMENT ON COLUMN mdm.channel_listing.item_title IS 'Amazon 标题';
COMMENT ON COLUMN mdm.channel_listing.category_rank IS 'BSR 类目排名(竞品分析用)';
COMMENT ON COLUMN mdm.product_sku.image_url IS '产品图片';
COMMENT ON COLUMN mdm.product_sku.enabled IS '产品启用状态';

-- 注:运营负责人/开发人/采购员的外键(operator_employee_id / developer_employee_id / buyer_employee_id)
-- 留到阶段2同步 account/lists 并建 mdm.employee 表后再加,本迁移只落 uid 到 stg。

-- =====================================================================
-- 4. marketplace 补充 domain 字段(用于拼接 Amazon 商品链接)
-- =====================================================================
ALTER TABLE mdm.marketplace
    ADD COLUMN IF NOT EXISTS domain text;  -- amazon.com / amazon.co.jp 等

COMMENT ON COLUMN mdm.marketplace.domain IS 'Amazon 站点域名,用于拼接商品详情页 URL';

-- 根据领星中文站点名映射域名(常用站点)
UPDATE mdm.marketplace
SET domain = CASE marketplace_name
    WHEN '美国' THEN 'amazon.com'
    WHEN '日本' THEN 'amazon.co.jp'
    WHEN '英国' THEN 'amazon.co.uk'
    WHEN '德国' THEN 'amazon.de'
    WHEN '法国' THEN 'amazon.fr'
    WHEN '意大利' THEN 'amazon.it'
    WHEN '西班牙' THEN 'amazon.es'
    WHEN '加拿大' THEN 'amazon.ca'
    WHEN '墨西哥' THEN 'amazon.com.mx'
    WHEN '澳大利亚' THEN 'amazon.com.au'
    WHEN '印度' THEN 'amazon.in'
    WHEN '巴西' THEN 'amazon.com.br'
    WHEN '新加坡' THEN 'amazon.sg'
    WHEN '荷兰' THEN 'amazon.nl'
    WHEN '瑞典' THEN 'amazon.se'
    WHEN '波兰' THEN 'amazon.pl'
    WHEN '土耳其' THEN 'amazon.com.tr'
    WHEN '阿联酋' THEN 'amazon.ae'
    WHEN '沙特' THEN 'amazon.sa'
    ELSE NULL  -- 未知站点留空,视图里会显示 NULL
END,
updated_at = now()
WHERE channel_id = (SELECT channel_id FROM mdm.channel WHERE channel_code = 'amazon');

COMMIT;
