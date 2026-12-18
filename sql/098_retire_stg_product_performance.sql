-- 退役 stg.lingxing_product_performance（2026-11-12）
--
-- 背景：这张表是领星「产品表现」接口（子ASIN 级会话/浏览/转化/广告转化/小类排名）的暂存层，
-- 最后一次成功同步是 2026-08-31，之后既没有 timer 也没有流水线步骤（新鲜度守卫把它显式
-- 排除为"已被父ASIN销售流量报告替代的手动任务"），但仍占 1,128,191 行 / 710 MB。
--
-- 退役前完成的零消费者核验（2026-11-12）：
--   1) 视图/函数：`pg_views` 与 `pg_proc` 定义中零引用；
--   2) 代码：唯一读取方是 `scripts/publish_business_data.py` 的 `DAILY_POPULATE_SQL`，
--      而该 SQL 所属的 `publish_product_operations_daily()` **从未被调用**
--      —— `publish_business_data()` 实际调用的是
--      `publish_parent_asin_operations_daily()`（读取 stg.lingxing_sales_traffic_parent）。
--      该段死代码（258 行）、死函数与 `sync-product-performance` 命令已在同日删除；
--   3) Metabase 33 张卡片零命中；服务器三仓库（/opt/shujuku、/opt/logistics-sync-db、
--      /opt/size-sheet-automation）零引用。
--
-- 口径说明：这张表是**子ASIN 级**，而替代它的 `stg.lingxing_sales_traffic_parent` 是
-- **父ASIN 级**，两者不能互相替代（父级数字摊到子 ASIN 属于伪造数据）。当前
-- `业务."业务报告（父ASIN）"` 用的是父ASIN 源，不受本迁移影响；若将来业务需要
-- 子ASIN 级会话/广告转化率，必须重新接入该接口并补新建模，不能依赖本表复活。
--
-- 保留 ODS：`ods.source_api_raw` 里 resource_code='product_performance' 的历史原始响应
-- 不动（仍在 ODS 保留策略覆盖范围内，需要时可据此重建）。
BEGIN;

-- 先清掉清理配置，避免 meta.purge_stg_resource() 指向已删除的表
DELETE FROM meta.stg_resource_retention WHERE resource_code = 'product_performance';

DROP TABLE IF EXISTS stg.lingxing_product_performance;

DO $$
BEGIN
    IF to_regclass('stg.lingxing_product_performance') IS NOT NULL THEN
        RAISE EXCEPTION 'stg.lingxing_product_performance 仍然存在，退役失败';
    END IF;
    IF EXISTS (
        SELECT 1 FROM meta.stg_resource_retention WHERE resource_code = 'product_performance'
    ) THEN
        RAISE EXCEPTION 'stg_resource_retention 仍残留 product_performance 配置';
    END IF;
END;
$$;

COMMIT;
