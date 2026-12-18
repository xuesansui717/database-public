-- 下线幽灵视图 ads_cn."采购五段链路明细"（2026-11-12）
--
-- 背景：078_purchase_chain_consolidate.sql 的收口目标是「采购域只保留一条中文链路视图」，
-- 并在文件末尾写了 `DROP VIEW IF EXISTS ads_cn."采购五段链路明细"`。2026-11-12 巡检发现
-- 该视图**依然存在**，且列数 42（正是 077 的含退货段版本），说明 078 之后又有旧迁移
-- （072/074/075/077）被重放过，或 078 的收尾语句未生效。079~093 期间迁移台账（094）
-- 尚未建立，无法从库内追溯是谁重放的。
--
-- 删除前已完成的零消费者核验（2026-11-12）：
--   1) 视图依赖：`pg_views` 中没有任何视图定义引用它；
--   2) 代码引用：本仓 scripts/ 与服务器上 /opt/logistics-sync-db、/opt/size-sheet-automation、
--      /opt/shujuku/current 全部零命中；
--   3) BI 使用：Metabase 33 张未归档卡片零命中（BI 只用到 ads.sales_daily、
--      ads_cn.商品Listing总览、ads.logistics_shipment_overview、ads.sync_run_health 四个对象）；
--   4) 底座保留：`ads.purchase_chain_with_shipments` 仍在，`supplier_ro.purchase_chain_current`
--      依赖它，机器人 FDW 不受影响（与 078 的约定一致）。
--
-- 同时加断言：删除后视图不得存在，且唯一入口 `ads_cn."采购全链路明细"` 必须在。
-- 以后再有人重放旧迁移导致复活，本迁移重跑会直接报错暴露出来，不会静默留垃圾。
BEGIN;

DROP VIEW IF EXISTS ads_cn."采购五段链路明细";

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_views
         WHERE schemaname = 'ads_cn' AND viewname = '采购五段链路明细'
    ) THEN
        RAISE EXCEPTION '幽灵视图 ads_cn."采购五段链路明细" 仍然存在，删除失败';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_views
         WHERE schemaname = 'ads_cn' AND viewname = '采购全链路明细'
    ) THEN
        RAISE EXCEPTION '唯一采购链路入口 ads_cn."采购全链路明细" 缺失，请先检查 078';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_views
         WHERE schemaname = 'ads' AND viewname = 'purchase_chain_trace'
    ) THEN
        RAISE EXCEPTION 'ads.purchase_chain_trace 缺失，supplier_ro FDW 与业务视图会断';
    END IF;
END;
$$;

COMMIT;
