-- 库存 DWD 写入的关联匹配索引（2026-10-30 性能诊断，已执行）。
--
-- 背景：sync_lingxing_inventory.py 的 FBA 当前事实写入对每行执行
--   WHERE cl.store_id = <店铺> AND (cl.seller_sku = msku OR cl.fnsku = fnsku OR cl.asin = asin)
-- 原有索引只有 (store_id, seller_sku)，OR 的三个分支无法各自走索引，退化为
-- 按 store_id 取该店铺全部 Listing 再逐行过滤（实测单行 ~310ms 冷缓存，
-- 每次扫描 1500+ 行），10.3 万行 × ~10ms ≈ 17.7 分钟，是库存步骤最大瓶颈。
--
-- 关键点：OR 的每个分支都要能独立索引化，规划器才会选 BitmapOr。实际生效的
-- 三个分支索引是：既有唯一索引 (store_id, seller_sku)、单列 fnsku、
-- (store_id, asin)。实测三列齐备后单行 0.77ms；FBA 库存步骤 17.7→11.0 分钟。
-- 不需要额外的 (store_id, fnsku)/(seller_sku)/(asin) 单列索引（会与既有索引重复）。

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_channel_listing_store_asin
    ON mdm.channel_listing (store_id, asin);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_channel_listing_fnsku
    ON mdm.channel_listing (fnsku);
