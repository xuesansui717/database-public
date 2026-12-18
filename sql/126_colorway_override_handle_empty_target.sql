-- 126_colorway_override_handle_empty_target.sql
--
-- 实测「源为色名式、目标编码已存在」的组里，绝大多数（3,648 组）目标其实是**空壳**：
--   YT101-05        0 个 SKU、0 个 xref   ← 历史遗留空行
--   YT101-Camel     9 个 SKU              ← 真实在卖
-- 121/125 的钩子遇到「目标已存在」只会合并，但空壳目标没有 SKU 可并，结果源永远改不过来。
--
-- 本迁移让钩子先判断目标是否空壳：空壳 → 删掉目标行，源直接改名；否则 → 合并。
-- 另 193 组「目标有 SKU 且工厂码有交集」也走合并（同一颜色的不同写法）。
-- 工厂码无交集的（不同颜色，色号跨工厂复用）一律不动。

BEGIN;

CREATE OR REPLACE FUNCTION mdm.apply_colorway_code_overrides()
RETURNS TABLE (enabled_rows integer, renamed integer, conflicts integer)
LANGUAGE plpgsql
AS $$
DECLARE
    rec record;
    v_enabled integer;
    v_renamed integer := 0;
    v_merged integer := 0;
    v_target_id bigint;
    v_source_id bigint;
    v_target_empty boolean;
BEGIN
    SELECT count(*) INTO v_enabled FROM mdm.colorway_code_override WHERE enabled;

    FOR rec IN
        SELECT source_colorway_code AS src, canonical_colorway_code AS dst
        FROM mdm.colorway_code_override
        WHERE enabled
        ORDER BY source_colorway_code
    LOOP
        SELECT c.product_colorway_id INTO v_source_id
        FROM mdm.product_colorway AS c WHERE c.colorway_code = rec.src;
        CONTINUE WHEN v_source_id IS NULL;

        SELECT c.product_colorway_id INTO v_target_id
        FROM mdm.product_colorway AS c WHERE c.colorway_code = rec.dst;

        IF v_target_id IS NOT NULL THEN
            -- 目标是空壳（无 SKU、无 xref）→ 删掉，让源直接改名，避免留下孤儿编码
            SELECT NOT EXISTS (
                       SELECT 1 FROM mdm.product_sku
                       WHERE product_colorway_id = v_target_id
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM mdm.entity_xref
                       WHERE entity_type = 'product_colorway' AND entity_id = v_target_id
                   )
            INTO v_target_empty;

            IF v_target_empty THEN
                DELETE FROM mdm.product_colorway WHERE product_colorway_id = v_target_id;
                v_target_id := NULL;
            END IF;
        END IF;

        IF v_target_id IS NULL THEN
            UPDATE mdm.product_colorway
            SET colorway_code = rec.dst, updated_at = now()
            WHERE product_colorway_id = v_source_id;
            v_renamed := v_renamed + 1;
        ELSE
            UPDATE mdm.product_sku
            SET product_colorway_id = v_target_id, updated_at = now()
            WHERE product_colorway_id = v_source_id;

            UPDATE mdm.entity_xref
            SET entity_id = v_target_id, updated_at = now()
            WHERE entity_type = 'product_colorway' AND entity_id = v_source_id;

            UPDATE mdm.product_sku
            SET attributes = attributes || jsonb_build_object('legacy_colorway_code', rec.dst),
                updated_at = now()
            WHERE product_colorway_id = v_target_id
              AND attributes ->> 'legacy_colorway_code' = rec.src;

            DELETE FROM mdm.product_colorway WHERE product_colorway_id = v_source_id;
            v_merged := v_merged + 1;
        END IF;
    END LOOP;

    UPDATE mdm.product_sku AS s
    SET attributes = s.attributes || jsonb_build_object(
            'legacy_colorway_code', o.canonical_colorway_code),
        updated_at = now()
    FROM mdm.colorway_code_override AS o
    WHERE o.enabled
      AND s.attributes ->> 'legacy_colorway_code' = o.source_colorway_code;

    UPDATE mdm.colorway_code_override AS o
    SET applied_at = now()
    WHERE o.enabled
      AND EXISTS (SELECT 1 FROM mdm.product_colorway AS c
                  WHERE c.colorway_code = o.canonical_colorway_code);

    RETURN QUERY SELECT v_enabled, v_renamed, v_merged;
END;
$$;

COMMENT ON FUNCTION mdm.apply_colorway_code_overrides() IS
    '应用花色编码覆盖：目标不存在或为空壳则改名（空壳先删），目标有SKU则合并。商品同步事务内调用';

GRANT EXECUTE ON FUNCTION mdm.apply_colorway_code_overrides() TO rw_sync;

COMMIT;
