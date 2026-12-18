-- 135_backfill_size_from_two_segment_identifier.sql
--
-- 实测在售有 327 个 SKU 缺 size_code，原因是识别码只有两段：`工厂码-尺码`
-- （`GZ100-150`、`YZ47-80`、`YZ63-100`），没有颜色段。SKU 名也是色名写法
-- （`EQ003-Floral-150`），所以按「SKU 名标准三段」的规则不适用。
--
-- 这里能确定的只有**尺码**：两段识别码的第 2 段就是尺码。
-- 色号无法确定（工厂码内没有编号信息），保持为空并记录原因，需领星补识别码。

BEGIN;

UPDATE mdm.product_sku AS s
SET size_code = ns.normalized,
    attributes = coalesce(s.attributes, '{}'::jsonb) || jsonb_build_object(
        'size_source', 'identifier_2nd_segment',
        'size_filled_at', now()),
    updated_at = now()
FROM (
    SELECT
        s2.product_sku_id,
        split_part(btrim(s2.sku_identifier), '-', 2) AS seg2
    FROM mdm.product_sku AS s2
    WHERE s2.size_code IS NULL
      AND s2.sku_identifier IS NOT NULL
      AND array_length(string_to_array(btrim(s2.sku_identifier), '-'), 1) = 2
) AS t
CROSS JOIN LATERAL mdm.normalize_size_code(t.seg2) AS ns
WHERE s.product_sku_id = t.product_sku_id
  AND ns.status IN ('normalized', 'padded');

-- 色号补不了，把原因写进 attributes，便于后续出清单
UPDATE mdm.product_sku AS s
SET attributes = coalesce(s.attributes, '{}'::jsonb) || jsonb_build_object(
        'color_code_missing_reason', 'identifier_has_no_color_segment'),
    updated_at = now()
WHERE s.color_code IS NULL
  AND s.sku_identifier IS NOT NULL
  AND array_length(string_to_array(btrim(s.sku_identifier), '-'), 1) = 2;

COMMIT;
