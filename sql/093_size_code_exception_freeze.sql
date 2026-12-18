-- 尺码码异常同样适用历史存量冻结（2026-11-09）
--
-- 背景：`size_code_unknown`（SKU 尺码码不在《尺码对照表》内）自 2026-07 起累计 279 行
-- open，全部属于 2026-08-24 冻结日之前建档的历史 SKU（2T~5T、6Y/7Y/8Y/18Y、
-- 00M/00S/00L/0XL 等旧尺码），且此前只有 INSERT、没有自动关闭语句，异常会永久挂着。
-- 本迁移关闭这些历史存量；日常同步已改为"冻结日之后新建的 SKU 才告警"，
-- 并在尺码补进 mdm.size_code 后自动关闭。
BEGIN;

UPDATE meta.data_exception AS e
SET status = 'resolved',
    resolved_at = now(),
    updated_at = now()
WHERE e.exception_code = 'size_code_unknown'
  AND e.status IN ('open', 'assigned')
  AND EXISTS (
      SELECT 1
      FROM mdm.product_sku AS ps
      WHERE ps.business_sku = trim(e.details ->> 'sku')
        AND (
            COALESCE((ps.attributes ->> 'legacy_sku_grandfathered')::boolean, false)
            OR ps.created_at < DATE '2026-08-24'
        )
  );

COMMIT;
