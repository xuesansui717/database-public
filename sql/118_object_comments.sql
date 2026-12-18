-- 118_object_comments.sql
--
-- 背景（2026-11-18 清理体检）
--   体检结论：结构本身**不脏**——重复索引 0、闲置大索引 0、死元组 3% 以内、
--   零引用死对象 0。真正缺的是**元数据**：3,499 个字段里 3,369 个没有注释，
--   67 个表/视图连表级说明都没有。这才是"看着乱"的真正原因。
--
--   本迁移只补 `COMMENT ON TABLE`（67 条）与一个字段注释，**不改任何结构、
--   不改任何数据**。字段级注释（3,369 个）属于长期维护，按
--   `reports/数据字典-<date>.csv` 逐步补，不进本迁移。
--
--   说明文字只描述「这是什么数据 / 粒度 / 从哪来」，不写未经确认的业务口径。

BEGIN;

-- ---------------------------------------------------------------------------
-- ads（英文数据产品层）
-- ---------------------------------------------------------------------------
COMMENT ON VIEW ads.sales_daily IS '销售日报：日期×店铺×MSKU×币种，金额保持原币不跨币种相加；BI 在用（Metabase 12 张卡片）';
COMMENT ON VIEW ads.advertising_campaign_daily IS '广告活动日报：日期×广告账号×活动×币种，含 1/7/14/30 天归因字段';
COMMENT ON VIEW ads.advertising_msku_daily IS '广告 MSKU 日报：广告活动/商品事实按 MSKU 汇总，SB 无稳定 MSKU 归属不分摊';
COMMENT ON VIEW ads.fba_inventory_current IS 'FBA 库存当前快照：每次库存同步完整分页成功后发布，非历史累积';
COMMENT ON VIEW ads.local_inventory_current IS '本地仓库存当前快照：含库龄、成本、锁定量，佛山仓 wid=7386';
COMMENT ON VIEW ads.inventory_overview IS '全仓库存总览：本地仓 + FBA 合并口径，供「全仓库存总览」中文视图使用';
COMMENT ON VIEW ads.inventory_change IS '库存余额变化：只记录 balance_hash 变化的行（排除 average_age 等分析字段波动）';
COMMENT ON VIEW ads.fba_shipment_item_detail IS 'FBA 货件商品明细：货件×商品行，最低粒度事实';
COMMENT ON VIEW ads.product_review_monitor IS '商品评价监控：Review 按 Listing/SKU 聚合的评分与数量';
COMMENT ON VIEW ads.purchase_order_overview IS '采购单列表：采购单主表 + 供应商/金额；领星采购单';
COMMENT ON VIEW ads.purchase_plan_overview IS '采购计划列表：采购计划主表；领星采购计划';
COMMENT ON VIEW ads.supplier_shipment_overview IS '供应商送货单：仅 company_bots 产生的送货单，领星侧单据不在本表';

-- ---------------------------------------------------------------------------
-- ads_cn（中文兼容层，一一包装 ads）
-- ---------------------------------------------------------------------------
COMMENT ON VIEW ads_cn."商品Listing总览" IS '中文 Listing 总览：款号取 canonical_style_code，颜色看花色，色号/尺码取 MDM 结论';
COMMENT ON VIEW ads_cn."FBA系统TO映射" IS 'FBA 货件与系统 TO/SP 发货单的多对多映射';
COMMENT ON VIEW ads_cn."Listing运营负责人" IS 'Listing 当前运营负责人（SCD2 当前有效行）';
COMMENT ON VIEW ads_cn."买家之声风险清单" IS '买家之声 VOC 风险监控：NCX 与退货率为 0~1 比率，展示时乘 100';
COMMENT ON VIEW ads_cn."供应商送货单列表" IS '机器人送货单中文视图';
COMMENT ON VIEW ads_cn."全仓库存总览" IS '全仓库存中文视图（本地仓 + FBA）';
COMMENT ON VIEW ads_cn."发货单列表" IS '领星发货单（系统 TO/SP 单号）中文视图，与 FBA 货件的关系见「FBA系统TO映射」';
COMMENT ON VIEW ads_cn."商品评价分析" IS '商品评价汇总分析（按 SKU/Listing 聚合）';
COMMENT ON VIEW ads_cn."商品评价明细" IS '商品评价明细：不含买家身份/邮箱/订单号（只在受限 ODS）';
COMMENT ON VIEW ads_cn."广告活动日报" IS '广告活动日报中文视图，金额保留原币种';
COMMENT ON VIEW ads_cn."广告商品日报" IS '广告商品（MSKU）日报中文视图，金额保留原币种';
COMMENT ON VIEW ads_cn."库存余额变化" IS '库存余额变化中文视图（仅余额字段变化才记行）';
COMMENT ON VIEW ads_cn."本地仓库存明细" IS '本地仓库存明细中文视图（当前快照）';
COMMENT ON VIEW ads_cn."运营退货问题清单" IS '退货整改清单：按运营负责人汇总退货原因与 AI 分类';

-- ---------------------------------------------------------------------------
-- dwd / dws
-- ---------------------------------------------------------------------------
COMMENT ON TABLE dwd.fact_lingxing_inbound_shipment IS '领星发货单（系统 TO/SP 发货单号），一行一张发货单';
COMMENT ON TABLE dwd.bridge_lingxing_inbound_shipment_fba IS '发货单 ↔ FBA 货件桥接表（多对多）';
COMMENT ON TABLE dwd.fact_fba_shipment_tracking_number IS 'FBA 货件追踪号（一票货件可多个追踪号）';
COMMENT ON VIEW dws.msku_voc_daily IS 'MSKU 买家之声日汇总（快照式）';
COMMENT ON VIEW dws.product_review_daily IS '商品 Review 日汇总';

-- ---------------------------------------------------------------------------
-- mdm
-- ---------------------------------------------------------------------------
COMMENT ON TABLE mdm.warehouse IS '仓库主数据（本地仓/海外仓/FBA/AWD），source_warehouse_id = 领星 wid';

-- ---------------------------------------------------------------------------
-- meta（平台内核）
-- ---------------------------------------------------------------------------
COMMENT ON TABLE meta.source_system IS '来源系统注册（领星 ERP、Amazon 等）';
COMMENT ON TABLE meta.source_account IS '来源账号注册：物流/广告等按 account_code 解析，缺行会导致记录被静默丢弃';
COMMENT ON TABLE meta.source_resource IS '来源资源注册：resource_code 与保留期策略的关联入口';
COMMENT ON TABLE meta.sync_job IS '同步任务定义（job_code → 命令/来源/资源）';
COMMENT ON TABLE meta.sync_run IS '每次同步运行的审计记录：rows_read / facts_upserted / status / 错误';
COMMENT ON TABLE meta.sync_checkpoint IS '增量断点（全局摘要）；实际分区水位在 meta.sync_job_partition';
COMMENT ON TABLE meta.sync_job_partition IS '增量断点分区水位（如 sid:<店铺ID>）；成功且质量通过才推进';
COMMENT ON TABLE meta.data_exception IS '数据异常队列：原始数据永不拒收，映射冲突/格式异常在此登记并跟踪状态';
COMMENT ON TABLE meta.data_quality_result IS '质量规则执行结果（每班同步后写入），失败会推飞书告警';
COMMENT ON TABLE meta.ods_retention_log IS 'ODS 保留期清理台账（每轮删除行数与耗时）';

-- ---------------------------------------------------------------------------
-- stg（领星接口展开层）
-- ---------------------------------------------------------------------------
COMMENT ON TABLE stg.lingxing_ad_account_current IS '领星广告账号当前列表（59 个正常账号）';
COMMENT ON TABLE stg.lingxing_ad_campaign_current IS '领星广告活动当前维表';
COMMENT ON TABLE stg.lingxing_ad_campaign_daily IS '领星广告活动日报（SP/SB/SD 活动层）';
COMMENT ON TABLE stg.lingxing_ad_product_daily IS '领星广告商品日报（SP/SD 商品层，含 1/7/14/30 天归因）';
COMMENT ON TABLE stg.lingxing_fba_inventory_current IS '领星 FBA 库存列表（fbaStock/fbaList）展开结果';
COMMENT ON TABLE stg.lingxing_local_inventory_current IS '领星本地仓库存明细（inventoryDetails）展开结果';
COMMENT ON TABLE stg.lingxing_fba_order_item IS '领星 FBA 订单商品行（最低粒度，订单/退货模块共用）';
COMMENT ON TABLE stg.lingxing_fba_return IS '领星 FBA 退货行（按修改日期增量回看 2 天）';
COMMENT ON TABLE stg.lingxing_fba_shipment IS '领星 FBA 货件主表';
COMMENT ON TABLE stg.lingxing_fba_shipment_item IS '领星 FBA 货件商品明细';
COMMENT ON TABLE stg.lingxing_fba_shipment_tracking IS '领星 FBA 货件追踪号';
COMMENT ON TABLE stg.lingxing_inbound_order IS '领星入库单（仓储入库，与发货单完全无关）';
COMMENT ON TABLE stg.lingxing_inbound_order_item IS '领星入库单商品明细（含入库成本与良次品量）';
COMMENT ON TABLE stg.lingxing_inbound_shipment IS '领星发货单（storage/shipment/getInboundShipmentList）';
COMMENT ON TABLE stg.lingxing_inbound_shipment_relation IS '领星发货单与 FBA 货件的关联';
COMMENT ON TABLE stg.lingxing_purchase_order IS '领星采购单';
COMMENT ON TABLE stg.lingxing_purchase_order_item IS '领星采购单商品明细（含税单价，行粒度）';
COMMENT ON TABLE stg.lingxing_purchase_order_logistics IS '领星采购单物流信息（实测量极小，多为空）';
COMMENT ON TABLE stg.lingxing_purchase_plan IS '领星采购计划';
COMMENT ON TABLE stg.lingxing_purchase_qc IS '领星采购质检单（扁平结构，一行一个 qc_sn）';
COMMENT ON TABLE stg.lingxing_purchase_receipt IS '领星收货单';
COMMENT ON TABLE stg.lingxing_purchase_receipt_item IS '领星收货单商品明细';
COMMENT ON TABLE stg.lingxing_purchase_return IS '领星采购退货单';
COMMENT ON TABLE stg.lingxing_purchase_return_item IS '领星采购退货单商品明细';
COMMENT ON TABLE stg.lingxing_sales_traffic_parent IS '领星父 ASIN 销售与流量日报（美国站 GET_SALES_AND_TRAFFIC_REPORT）';

COMMIT;
