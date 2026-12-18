-- 127_column_comments_core.sql
--
-- 体检结论（2026-11-19）：表级注释 160/160 已齐全，但**字段级几乎空白**——
--   ads 991/995、dwd 942/984、业务 121/142、mdm 217/263 没有注释。
-- 结果是"光看库不知道字段什么意思"，今天 SKU 三要素治理里踩过的坑
-- （款号以 model 为准、色号作用域是工厂码、花色编码必须是 款号-色号）
-- 只写在 AGENTS.md，查库的人看不到，还会重复踩。
--
-- 本迁移补齐**核心 13 个对象的 253 个字段**：
--   mdm.product_sku / product_style / product_colorway
--   业务 4 张物理表
--   ads 6 个有真实 BI/AI 消费的视图
-- 其余（dwd/stg 明细字段）按 `reports/数据字典-<date>.csv` 分批补，不进本迁移。
--
-- 只加 COMMENT，不改结构、不改数据。

BEGIN;

-- ---------------------------------------------------------------------------
-- mdm：SKU 三要素的权威层
-- ---------------------------------------------------------------------------
COMMENT ON COLUMN mdm.product_sku.product_sku_id IS '公司内部 SKU 主键；对外/跨系统一律用它，不要用领星 product_id';
COMMENT ON COLUMN mdm.product_sku.sku_name IS '商品名称（领星 product_name 原值）';
COMMENT ON COLUMN mdm.product_sku.brand_id IS '品牌，关联 mdm.brand';
COMMENT ON COLUMN mdm.product_sku.product_category_id IS '分类，关联 mdm.product_category';
COMMENT ON COLUMN mdm.product_sku.color_name IS '颜色名称（来自领星，可为空；颜色展示请优先用花色的 colorway_name）';
COMMENT ON COLUMN mdm.product_sku.lifecycle_status IS '生命周期：active 在售 / discontinued 停售 / developing 开发中 / clearance 清仓 / unknown';
COMMENT ON COLUMN mdm.product_sku.is_combo IS '是否组合装（套装）';
COMMENT ON COLUMN mdm.product_sku.source_updated_at IS '来源系统最后修改时间（领星 update_time）';
COMMENT ON COLUMN mdm.product_sku.attributes IS '原始属性 JSONB：含 lingxing_product_id、source_attributes、size_code_raw（尺码归一前原值）、legacy_sku_grandfathered（冻结日前的存量标记）、duplicate_of（重复建档已合并标记）';
COMMENT ON COLUMN mdm.product_sku.created_at IS '在本库建档时间；2026-08-24 前的存量 SKU 适用历史编码冻结规则';
COMMENT ON COLUMN mdm.product_sku.updated_at IS '本行最后更新时间（同步覆盖也会刷新）';
COMMENT ON COLUMN mdm.product_sku.global_tags IS '领星全局标签原值';
COMMENT ON COLUMN mdm.product_sku.purchase_shipping IS '采购运费（领星原值，币种见来源）';

COMMENT ON COLUMN mdm.product_style.product_style_id IS '公司内部款号主键';
COMMENT ON COLUMN mdm.product_style.style_name IS '款号名称（同步时写入，通常与 style_code 相同）';
COMMENT ON COLUMN mdm.product_style.brand_id IS '品牌，关联 mdm.brand';
COMMENT ON COLUMN mdm.product_style.product_category_id IS '分类，关联 mdm.product_category';
COMMENT ON COLUMN mdm.product_style.lifecycle_status IS '生命周期：active / discontinued / developing / clearance / unknown';
COMMENT ON COLUMN mdm.product_style.source_updated_at IS '来源最后修改时间';
COMMENT ON COLUMN mdm.product_style.attributes IS '原始属性 JSONB：derived_from_identifier=true 表示该款号是从识别码解析出来的';
COMMENT ON COLUMN mdm.product_style.created_at IS '建档时间';
COMMENT ON COLUMN mdm.product_style.updated_at IS '最后更新时间';
COMMENT ON COLUMN mdm.product_style.model IS '领星产品管理的「型号 model」，**款号的权威来源**（业务 2026-11-18 确认）。注意：仍有 342 行为空、161 行填的是 SPU 码，读数请看 canonical_style_code';

COMMENT ON COLUMN mdm.product_colorway.product_colorway_id IS '公司内部花色（SPU）主键，= Amazon Parent ASIN 层';
COMMENT ON COLUMN mdm.product_colorway.product_style_id IS '所属款号；注意历史上部分花色挂到了假款号（`20`/`90`/GZ 工厂码），业务看款号请用 SKU 的 canonical_style_code';
COMMENT ON COLUMN mdm.product_colorway.color_name IS '颜色名称（领星 SPU 名里的颜色描述，可为空）';
COMMENT ON COLUMN mdm.product_colorway.colorway_name IS '花色名称（领星 spu_name 原值，如「EQ007黑色」）';
COMMENT ON COLUMN mdm.product_colorway.lifecycle_status IS '生命周期状态';
COMMENT ON COLUMN mdm.product_colorway.source_updated_at IS '来源最后修改时间';
COMMENT ON COLUMN mdm.product_colorway.attributes IS '原始属性 JSONB';
COMMENT ON COLUMN mdm.product_colorway.created_at IS '建档时间';
COMMENT ON COLUMN mdm.product_colorway.updated_at IS '最后更新时间';
COMMENT ON COLUMN mdm.product_colorway.colorway_code IS '花色编码。规范格式为「款号-两位色号」（如 YT101-05）。⚠️ 历史数据仍有色名式（YT101-Camel）与工厂码式；已规范化的见 mdm.colorway_code_override。**颜色唯一标识用本列或 Parent ASIN，不要用 color_code 单列判断**';

-- 今天确立的规则，直接写在关键字段上
COMMENT ON COLUMN mdm.product_sku.color_code IS '颜色码：取自识别码第 2 段（1~2 位数字，单数字已补零）。⚠️ **作用域是工厂码，不是款号**——同一款由多个工厂生产时各自从 01 编号，所以「同款同色号」可能是不同颜色（如 EQ5001-08 的 BlueMermaid 与 Purple）。判颜色请用 product_colorway_id 或 colorway_code';
COMMENT ON COLUMN mdm.product_sku.size_code IS '尺码码：取自识别码第 3 段并归一（8Y→08Y、3T→03T，见 mdm.normalize_size_code）；`0XL`/`00L`/`170` 等含义待业务定义，保持原写法';
COMMENT ON COLUMN mdm.product_sku.sku_identifier IS '领星产品管理的「识别码」= 工厂码-色号-尺码，**编码解析的唯一权威来源**。business_sku（=领星 sku）只是 Listing 配对键，带 20-/90-/DH- 历史前缀，**不能用于解析**';
COMMENT ON COLUMN mdm.product_style.canonical_style_code IS '款号权威值 = COALESCE(model, style_code)（生成列，自动跟随 model）。对外展示/汇总款号一律用本列；style_code 上仍有 SPU 码、工厂码、空壳数字，不可直接用';

COMMENT ON COLUMN mdm.sku_style_override.canonical_style_code IS '该 SKU 应归属的正确款号（人工/规则确认）。enabled=false 即回滚到领星来源值；由 mdm.apply_sku_style_overrides() 在商品同步事务内应用';

-- ---------------------------------------------------------------------------
-- 业务.商品销售库存总览（中文物理表）
-- ---------------------------------------------------------------------------
COMMENT ON COLUMN "业务"."商品销售库存总览"."店铺" IS 'Amazon 店铺名；运营五部补充行可能为空（无店铺 SKU）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."SKU" IS '公司 SKU（= 领星产品管理「产品 SKU」）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."款号" IS '款号（取 canonical_style_code，即领星 model 优先）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."花色" IS '花色编码（优先取历史回填的 legacy_colorway_code，否则取 mdm.product_colorway.colorway_code）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."运营（创建人）" IS '当前 Listing 运营负责人；多人负责时取其中一个';
COMMENT ON COLUMN "业务"."商品销售库存总览"."图片" IS 'Listing 主图 URL';
COMMENT ON COLUMN "业务"."商品销售库存总览"."销量统计日期" IS '销量数据的截止业务日期（不是本表生成时间）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."近3天销量" IS '截至销量统计日、最近 3 个自然日的销量（件）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."近7天销量" IS '最近 7 个自然日销量（件）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."近14天销量" IS '最近 14 个自然日销量（件）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."近30天销量" IS '最近 30 个自然日销量（件）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."未质检" IS '采购到货未质检数量（来自入库单）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."次品量" IS '质检判定的次品数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."国内库存" IS '佛山仓（wid=7386）可用量 product_valid_num。⚠️ 属公司 SKU 共享库存，在关联店铺/子ASIN 行重复展示，**不可跨店铺或跨子ASIN 相加**';
COMMENT ON COLUMN "业务"."商品销售库存总览"."可用锁定量" IS '佛山仓中被锁定但可用的数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."国内0-15天库龄" IS '佛山仓库龄 0-15 天的数量（原始库龄分布，可能含锁定库存）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."国内16-30天库龄" IS '佛山仓库龄 16-30 天数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."国内31-90天库龄" IS '佛山仓库龄 31-90 天数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."国内91天以上库龄" IS '佛山仓库龄 91 天以上数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA可售" IS 'FBA 可售数量 afn_fulfillable_quantity';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA调仓中" IS 'FBA 调仓中数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA计划入库" IS 'FBA 计划入库数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA预留" IS 'FBA 预留数量 afn_reserved_quantity';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA入库中" IS 'FBA 入库中数量（working + receiving 合计）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA0-30天库龄" IS 'FBA 库龄 0-30 天数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA31-60天库龄" IS 'FBA 库龄 31-60 天数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA61-90天库龄" IS 'FBA 库龄 61-90 天数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA91-180天库龄" IS 'FBA 库龄 91-180 天数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA181-270天库龄" IS 'FBA 库龄 181-270 天数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA271-330天库龄" IS 'FBA 库龄 271-330 天数量（开始产生长期仓储费）';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA331-365天库龄" IS 'FBA 库龄 331-365 天数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA365天以上库龄" IS 'FBA 库龄 365 天以上数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA仓库" IS 'FBA 仓库/配送中心代码';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA MSKU" IS 'FBA 库存对应的 MSKU';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA FNSKU" IS 'FBA 标签码 FNSKU';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA待发货" IS 'FBA 待发货数量';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA不可售" IS 'FBA 不可售数量 afn_unsellable_quantity';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA调查中" IS 'FBA 调查中数量 afn_researching_quantity';
COMMENT ON COLUMN "业务"."商品销售库存总览"."FBA图片" IS 'FBA 库存列表返回的商品图';

-- ---------------------------------------------------------------------------
-- 业务.业务报告（父ASIN）
-- ---------------------------------------------------------------------------
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."日期" IS '业务日期（Amazon 报表日期）';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."店铺" IS 'Amazon 店铺名';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."站点" IS 'marketplace 站点代码（当前只采集美国站 ATVPDKIKX0DER）';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."父ASIN" IS 'Amazon 父 ASIN（= 花色的 Amazon 侧标识）';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."标题" IS '商品标题';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话次数 – 移动应用" IS 'Sessions 移动应用端（GET_SALES_AND_TRAFFIC_REPORT）';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话次数 – 移动应用 – B2B" IS 'Sessions 移动应用端 B2B';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话次数 – 浏览器" IS 'Sessions 浏览器端';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话次数 – 浏览器 – B2B" IS 'Sessions 浏览器端 B2B';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话次数 – 总计" IS 'Sessions 合计';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话次数 – 总计 – B2B" IS 'Sessions 合计 B2B';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话百分比 – 移动应用" IS '移动端会话占比，0~1 比率（展示需乘 100）';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话百分比 – 移动应用 – B2B" IS '移动端 B2B 会话占比，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话百分比 – 浏览器" IS '浏览器端会话占比，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话百分比 – 浏览器 – B2B" IS '浏览器端 B2B 会话占比，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话百分比 – 总计" IS '会话占比合计，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."会话百分比 – 总计 – B2B" IS 'B2B 会话占比合计，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量 – 移动应用" IS 'Page views 移动应用端';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量 – 移动应用 – B2B" IS 'Page views 移动端 B2B';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量 – 浏览器" IS 'Page views 浏览器端';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量 – 浏览器 – B2B" IS 'Page views 浏览器端 B2B';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量 – 总计" IS 'Page views 合计';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量 – 总计 – B2B" IS 'Page views 合计 B2B';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量百分比 – 移动应用" IS '移动端浏览占比，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量百分比 – 移动应用 – B2B" IS '移动端 B2B 浏览占比，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量百分比 – 浏览器" IS '浏览器端浏览占比，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量百分比 – 浏览器 – B2B" IS '浏览器端 B2B 浏览占比，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量百分比 – 总计" IS '浏览占比合计，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."页面浏览量百分比 – 总计 – B2B" IS 'B2B 浏览占比合计，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."推荐报价（购买按钮）百分比" IS 'Featured Offer (Buy Box) 占比，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."推荐报价（购买按钮）百分比 – B2B" IS 'Featured Offer 占比 B2B，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."已订购商品数量" IS 'Units ordered 已订购件数';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."已订购商品数量 - B2B" IS 'Units ordered B2B';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."商品会话百分比" IS 'Unit session percentage = 已订购件数/会话数，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."商品会话百分比 - B2B" IS 'Unit session percentage B2B，0~1';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."已订购商品销售额" IS 'Ordered product sales，币种 USD';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."已订购商品销售额 - B2B" IS 'Ordered product sales B2B，USD';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."订单商品总数" IS 'Total order items';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."订单商品总数 - B2B" IS 'Total order items B2B';
COMMENT ON COLUMN "业务"."业务报告（父ASIN）"."业务表发布时间" IS '本表生成完成时间，不代表数据截止日';

-- ---------------------------------------------------------------------------
-- 业务.广告报告（父ASIN）
-- ---------------------------------------------------------------------------
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."日期" IS '广告报表业务日期';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."店铺" IS 'Amazon 店铺名';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."站点" IS 'marketplace 站点';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."父ASIN" IS '父 ASIN；SB 广告以活动汇总行并入时本列为空（不分摊到 SKU）';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."广告组合ID" IS 'Portfolio ID';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."广告类型" IS 'sp / sd / sb';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."货币" IS '广告花费币种（保留原币，不跨币种相加）';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."广告活动ID" IS 'Campaign ID';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."广告活动名称" IS 'Campaign 名称';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."国家/地区" IS '投放国家/地区';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."广告组ID" IS 'Ad group ID';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."广告组名称" IS 'Ad group 名称';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."零售商" IS 'Retailer（Amazon）';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."投放" IS 'Targeting 表达式';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."匹配类型" IS '匹配类型：exact / phrase / broad / 商品定向等';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."展示量" IS 'Impressions';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."搜索结果首页首位展示量份额" IS 'Top-of-search impression share，0~1';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."点击量" IS 'Clicks';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."点击率(CTR)" IS 'CTR = 点击/展示，0~1';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."每次点击成本(CPC)" IS 'CPC = 花费/点击';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."花费" IS '广告花费（原币种）';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."广告投入产出比 (ACOS) 总计" IS 'ACOS = 花费/销售额，0~1';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."总广告投资回报率 (ROAS)" IS 'ROAS = 销售额/花费';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."7天总销售额" IS '7 天归因销售额（原币种）';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."7天总订单数(#)" IS '7 天归因订单数';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."7天总销售量(#)" IS '7 天归因销量';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."7天的转化率" IS '7 天转化率，0~1';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."7天内广告SKU销售量(#)" IS '7 天内广告 SKU 销量';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."7天内广告SKU销售额" IS '7 天内广告 SKU 销售额（原币种）';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."数据更新时间" IS '来源数据最后更新时间';
COMMENT ON COLUMN "业务"."广告报告（父ASIN）"."业务表发布时间" IS '本表生成完成时间';

-- ---------------------------------------------------------------------------
-- 业务.数据更新状态
-- ---------------------------------------------------------------------------
COMMENT ON COLUMN "业务"."数据更新状态"."数据模块" IS '模块中文名（销量/库存/广告/采购…）';
COMMENT ON COLUMN "业务"."数据更新状态"."任务代码" IS '对应 meta.sync_job.job_code';
COMMENT ON COLUMN "业务"."数据更新状态"."最近运行状态" IS 'success / failed / skipped / running';
COMMENT ON COLUMN "业务"."数据更新状态"."最近运行开始时间" IS '最近一次运行开始时间（Asia/Shanghai）';
COMMENT ON COLUMN "业务"."数据更新状态"."最近运行完成时间" IS '最近一次运行结束时间';
COMMENT ON COLUMN "业务"."数据更新状态"."最近成功时间" IS '最近一次成功完成时间；判断数据新鲜度用这个';
COMMENT ON COLUMN "业务"."数据更新状态"."读取行数" IS '最近一次运行从来源读取的行数';
COMMENT ON COLUMN "业务"."数据更新状态"."新增或变化行数" IS '最近一次运行实际写入/更新的行数';
COMMENT ON COLUMN "业务"."数据更新状态"."数据截至日期" IS '该模块数据的业务截止日期（如销量的最大 sales_date）';
COMMENT ON COLUMN "业务"."数据更新状态"."说明" IS '补充说明/失败原因';
COMMENT ON COLUMN "业务"."数据更新状态"."状态表更新时间" IS '本状态表自身刷新时间（每班无论成败都会刷新）';

-- ---------------------------------------------------------------------------
-- ads：BI 实际在用的视图
-- ---------------------------------------------------------------------------
COMMENT ON COLUMN ads.sales_daily.sales_date IS '业务日期';
COMMENT ON COLUMN ads.sales_daily.store_name IS '店铺名';
COMMENT ON COLUMN ads.sales_daily.country_name IS '站点国家';
COMMENT ON COLUMN ads.sales_daily.msku IS 'Amazon MSKU（店铺内唯一）';
COMMENT ON COLUMN ads.sales_daily.asin IS '子 ASIN';
COMMENT ON COLUMN ads.sales_daily.sku IS '公司 SKU';
COMMENT ON COLUMN ads.sales_daily.sku_name IS '商品名称';
COMMENT ON COLUMN ads.sales_daily.currency_code IS '币种；金额保持原币，**不可跨币种直接汇总**';
COMMENT ON COLUMN ads.sales_daily.order_item_count IS '订单商品件数（order items）';
COMMENT ON COLUMN ads.sales_daily.units_sold IS '销量（件）';
COMMENT ON COLUMN ads.sales_daily.sales_amount IS '销售额（原币种）';
COMMENT ON COLUMN ads.sales_daily.average_selling_price IS '平均售价 = 销售额/销量';
COMMENT ON COLUMN ads.sales_daily.calculated_at IS '本行计算/写入时间';

COMMENT ON COLUMN ads.product_listing_overview.store_name IS '店铺名';
COMMENT ON COLUMN ads.product_listing_overview.country_name IS '站点国家';
COMMENT ON COLUMN ads.product_listing_overview.msku IS 'Amazon MSKU（= Listing.seller_sku，店铺内唯一）';
COMMENT ON COLUMN ads.product_listing_overview.asin IS '子 ASIN';
COMMENT ON COLUMN ads.product_listing_overview.parent_asin IS '父 ASIN（= 花色层级）';
COMMENT ON COLUMN ads.product_listing_overview.sku IS '公司 SKU（Listing.local_sku；无配对时为空，对应"Listing缺SKU"清单）';
COMMENT ON COLUMN ads.product_listing_overview.sku_name IS '商品名称';
COMMENT ON COLUMN ads.product_listing_overview.style_code IS '款号（= mdm.product_style.canonical_style_code，领星 model 优先）；**无配对 SKU 时为 NULL，不再从 SKU 名猜**';
COMMENT ON COLUMN ads.product_listing_overview.colorway_code IS '花色编码（mdm.product_colorway.colorway_code）';
COMMENT ON COLUMN ads.product_listing_overview.color_code IS '色号：作用域是**工厂码**不是款号，同款多工厂会重号，判颜色请用 colorway_code';
COMMENT ON COLUMN ads.product_listing_overview.size_code IS '尺码码（已归一，8Y→08Y）';
COMMENT ON COLUMN ads.product_listing_overview.size_name IS '尺码名称（查 mdm.size_code）';
COMMENT ON COLUMN ads.product_listing_overview.operator_name IS 'Listing 运营负责人';
COMMENT ON COLUMN ads.product_listing_overview.brand_name IS '品牌';
COMMENT ON COLUMN ads.product_listing_overview.category_name IS '分类';
COMMENT ON COLUMN ads.product_listing_overview.best_seller_rank IS 'Best Sellers 排名（领星快照值）';
COMMENT ON COLUMN ads.product_listing_overview.fba_available_qty IS 'Listing 快照里的 FBA 可售数量（实时库存请看库存视图）';
COMMENT ON COLUMN ads.product_listing_overview.fba_reserved_qty IS 'Listing 快照里的 FBA 预留数量';
COMMENT ON COLUMN ads.product_listing_overview.sales_30d_qty IS 'Listing 快照里的近 30 天销量';
COMMENT ON COLUMN ads.product_listing_overview.sales_30d_amount IS 'Listing 快照里的近 30 天销售额';
COMMENT ON COLUMN ads.product_listing_overview.review_count IS '累计评论数';
COMMENT ON COLUMN ads.product_listing_overview.rating_score IS '评分（0~5）';
COMMENT ON COLUMN ads.product_listing_overview.current_price IS '当前售价';
COMMENT ON COLUMN ads.product_listing_overview.currency_code IS '售价币种';
COMMENT ON COLUMN ads.product_listing_overview.listing_status IS 'active / inactive / deleted / unknown';
COMMENT ON COLUMN ads.product_listing_overview.amazon_main_image IS 'Amazon 主图 URL';
COMMENT ON COLUMN ads.product_listing_overview.amazon_url IS 'Amazon 商品链接';
COMMENT ON COLUMN ads.product_listing_overview.item_title IS 'Listing 标题';
COMMENT ON COLUMN ads.product_listing_overview.source_updated_at IS '来源最后修改时间';

COMMENT ON COLUMN ads.logistics_shipment_overview.fba_no IS 'FBA 货件编号';
COMMENT ON COLUMN ads.logistics_shipment_overview.store_id IS '店铺内部 ID';
COMMENT ON COLUMN ads.logistics_shipment_overview.store_name IS '店铺名';
COMMENT ON COLUMN ads.logistics_shipment_overview.country_name IS '目的国家';
COMMENT ON COLUMN ads.logistics_shipment_overview.shipping_at IS '发货时间（领星发货单 shipment_time，**飞书物流表的"发货日期"取此列**，无值时不回退到货件创建时间）';
COMMENT ON COLUMN ads.logistics_shipment_overview.service_channel IS '物流渠道（货代渠道/快船/慢船/美森/AGL 等）';
COMMENT ON COLUMN ads.logistics_shipment_overview.latest_tracking IS '最新轨迹文本';
COMMENT ON COLUMN ads.logistics_shipment_overview.latest_tracking_at IS '最新轨迹时间';
COMMENT ON COLUMN ads.logistics_shipment_overview.provider_name IS '货代名称';
COMMENT ON COLUMN ads.logistics_shipment_overview.carrier_tracking_no IS '承运商跟踪号';
COMMENT ON COLUMN ads.logistics_shipment_overview.expected_arrival_at IS '预计到仓时间（按渠道自然日推算）';
COMMENT ON COLUMN ads.logistics_shipment_overview.delivered_at IS '签收/送达时间';
COMMENT ON COLUMN ads.logistics_shipment_overview.input_method IS '数据录入方式（来源标识）';
COMMENT ON COLUMN ads.logistics_shipment_overview.source_record_count IS '该货件对应的来源记录数';
COMMENT ON COLUMN ads.logistics_shipment_overview.last_synced_at IS '最近同步时间';
COMMENT ON COLUMN ads.logistics_shipment_overview.tracking_source IS '轨迹来源：provider（货代）/ ups_tail_windows（UPS 尾程）';

COMMENT ON COLUMN ads.sync_run_health.sync_run_id IS '同步运行记录 ID';
COMMENT ON COLUMN ads.sync_run_health.job_code IS '任务代码（对应 meta.sync_job）';
COMMENT ON COLUMN ads.sync_run_health.status IS 'success / failed / skipped / running';
COMMENT ON COLUMN ads.sync_run_health.started_at IS '开始时间';
COMMENT ON COLUMN ads.sync_run_health.finished_at IS '结束时间';
COMMENT ON COLUMN ads.sync_run_health.rows_read IS '从来源读取行数（"跑成功但读到 0 行"要靠它发现）';
COMMENT ON COLUMN ads.sync_run_health.rows_inserted IS '新增行数';
COMMENT ON COLUMN ads.sync_run_health.rows_updated IS '更新行数';
COMMENT ON COLUMN ads.sync_run_health.rows_skipped IS '跳过行数';
COMMENT ON COLUMN ads.sync_run_health.rows_failed IS '失败行数';
COMMENT ON COLUMN ads.sync_run_health.request_count IS '本轮接口请求次数';
COMMENT ON COLUMN ads.sync_run_health.error_message IS '错误信息（失败时）';

COMMENT ON COLUMN ads.advertising_msku_daily.report_date IS '广告报表日期';
COMMENT ON COLUMN ads.advertising_msku_daily.ad_type IS 'sp / sb / sd';
COMMENT ON COLUMN ads.advertising_msku_daily.store_id IS '店铺内部 ID';
COMMENT ON COLUMN ads.advertising_msku_daily.store_name IS '店铺名';
COMMENT ON COLUMN ads.advertising_msku_daily.channel_listing_id IS 'Listing 内部 ID';
COMMENT ON COLUMN ads.advertising_msku_daily.product_sku_id IS '公司 SKU 内部 ID（映射率非 100%，缺口见异常队列）';
COMMENT ON COLUMN ads.advertising_msku_daily.msku IS 'Amazon MSKU';
COMMENT ON COLUMN ads.advertising_msku_daily.asin IS '子 ASIN';
COMMENT ON COLUMN ads.advertising_msku_daily.business_sku IS '公司 SKU';
COMMENT ON COLUMN ads.advertising_msku_daily.sku_name IS '商品名称';
COMMENT ON COLUMN ads.advertising_msku_daily.currency_code IS '币种；金额原币保存，不跨币种相加';
COMMENT ON COLUMN ads.advertising_msku_daily.impressions IS '展示量';
COMMENT ON COLUMN ads.advertising_msku_daily.view_impressions IS '可见展示量（SP 专用）';
COMMENT ON COLUMN ads.advertising_msku_daily.clicks IS '点击量';
COMMENT ON COLUMN ads.advertising_msku_daily.cost IS '广告花费（原币种）';
COMMENT ON COLUMN ads.advertising_msku_daily.attributed_orders_14d IS '14 天归因订单数（默认展示口径）';
COMMENT ON COLUMN ads.advertising_msku_daily.attributed_sales_14d IS '14 天归因销售额';
COMMENT ON COLUMN ads.advertising_msku_daily.attributed_units_14d IS '14 天归因销量';
COMMENT ON COLUMN ads.advertising_msku_daily.ctr IS 'CTR = 点击/展示';
COMMENT ON COLUMN ads.advertising_msku_daily.cpc IS 'CPC = 花费/点击';
COMMENT ON COLUMN ads.advertising_msku_daily.conversion_rate IS '转化率 = 归因订单/点击';
COMMENT ON COLUMN ads.advertising_msku_daily.acos IS 'ACOS = 花费/归因销售额';
COMMENT ON COLUMN ads.advertising_msku_daily.roas IS 'ROAS = 归因销售额/花费';
COMMENT ON COLUMN ads.advertising_msku_daily.data_updated_at IS '本行数据更新时间';

COMMENT ON COLUMN ads.advertising_campaign_daily.report_date IS '广告报表日期';
COMMENT ON COLUMN ads.advertising_campaign_daily.ad_type IS 'sp / sb / sd';
COMMENT ON COLUMN ads.advertising_campaign_daily.sid IS '领星广告账号 ID';
COMMENT ON COLUMN ads.advertising_campaign_daily.store_name IS '店铺名';
COMMENT ON COLUMN ads.advertising_campaign_daily.profile_id IS 'Amazon Advertising Profile ID';
COMMENT ON COLUMN ads.advertising_campaign_daily.campaign_id IS '广告活动 ID';
COMMENT ON COLUMN ads.advertising_campaign_daily.campaign_name IS '广告活动名称';
COMMENT ON COLUMN ads.advertising_campaign_daily.campaign_state IS '活动状态（enabled/paused/archived）';
COMMENT ON COLUMN ads.advertising_campaign_daily.serving_status IS '投放状态';
COMMENT ON COLUMN ads.advertising_campaign_daily.budget IS '活动预算（原币种）';
COMMENT ON COLUMN ads.advertising_campaign_daily.budget_type IS '预算类型（daily/lifetime）';
COMMENT ON COLUMN ads.advertising_campaign_daily.currency_code IS '币种';
COMMENT ON COLUMN ads.advertising_campaign_daily.impressions IS '展示量';
COMMENT ON COLUMN ads.advertising_campaign_daily.view_impressions IS '可见展示量';
COMMENT ON COLUMN ads.advertising_campaign_daily.clicks IS '点击量';
COMMENT ON COLUMN ads.advertising_campaign_daily.cost IS '花费（原币种）';
COMMENT ON COLUMN ads.advertising_campaign_daily.attributed_orders_14d IS '14 天归因订单数';
COMMENT ON COLUMN ads.advertising_campaign_daily.attributed_sales_14d IS '14 天归因销售额';
COMMENT ON COLUMN ads.advertising_campaign_daily.attributed_units_14d IS '14 天归因销量';
COMMENT ON COLUMN ads.advertising_campaign_daily.ctr IS 'CTR';
COMMENT ON COLUMN ads.advertising_campaign_daily.cpc IS 'CPC';
COMMENT ON COLUMN ads.advertising_campaign_daily.clicks_per_order IS '每单点击成本';
COMMENT ON COLUMN ads.advertising_campaign_daily.acos IS 'ACOS';
COMMENT ON COLUMN ads.advertising_campaign_daily.roas IS 'ROAS';
COMMENT ON COLUMN ads.advertising_campaign_daily.data_updated_at IS '本行数据更新时间';

COMMIT;
