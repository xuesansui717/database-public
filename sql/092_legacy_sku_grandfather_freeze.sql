-- 历史存量 SKU 冻结补齐（2026-11-09）
--
-- 背景：2026-08-24 已冻结"当天之前建档且不符合编码规范"的产品 SKU，但一次性回填
-- 只覆盖能解析出层级关系的 3,560 个；其余 35k+ 个存量 SKU 没有
-- `legacy_sku_grandfathered` 标记，导致每天商品同步都把它们的
-- `sku_format_invalid` 异常重新打开（2026-11-09 实测 42,308 行 open，
-- 其中 35,844 行属于冻结日之前建档）。本迁移补齐标记并关闭对应异常；
-- 之后的日常同步改用"属性标记 OR 建档时间早于冻结日"双重判定
-- （见 scripts/sync_lingxing_catalog.py 的 SKU_FORMAT_EXCEPTION_*_SQL）。
--
-- 只新增/更新数据，不删表不改结构；可重复执行。
BEGIN;

UPDATE mdm.product_sku AS ps
SET attributes = ps.attributes || '{"legacy_sku_grandfathered": true}'::jsonb,
    updated_at = now()
WHERE ps.created_at < DATE '2026-08-24'
  AND trim(ps.business_sku) !~ '^[A-Z]{2}[0-9]{3}[A-Z][0-9]{2}-[0-9]{2}-[A-Z0-9]{1,4}$'
  AND NOT COALESCE((ps.attributes ->> 'legacy_sku_grandfathered')::boolean, false);

UPDATE meta.data_exception AS e
SET status = 'resolved',
    resolved_at = now(),
    updated_at = now()
WHERE e.exception_code = 'sku_format_invalid'
  AND e.status IN ('open', 'assigned')
  AND EXISTS (
      SELECT 1
      FROM mdm.product_sku AS ps
      WHERE ps.business_sku = trim(e.details ->> 'sku')
        AND COALESCE((ps.attributes ->> 'legacy_sku_grandfathered')::boolean, false)
  );

COMMIT;
