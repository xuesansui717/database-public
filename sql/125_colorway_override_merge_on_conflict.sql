-- 125_colorway_override_merge_on_conflict.sql
--
-- 121 的 apply 函数遇到「目标编码已存在」只 `CONTINUE` 跳过，实测留下问题：
--   * 同步按领星 SPU 原码插回 `AL001-BlueBow`（新 id、挂 6 个 SKU）；
--   * 钩子发现目标 `AL001-26` 已存在 → 跳过；
--   * 结果两个花色并存，SKU 挂在非规范编码上。
--
-- 本迁移让钩子在冲突时**执行合并**：把源花色的 SKU 改挂目标、xref 改指目标、
-- 删掉源行。合并的是「同一 SKU 的两种花色写法」，不涉及不同商品，安全。
--
-- 配合 sync_lingxing_catalog 的写入侧改造（插入时就用规范编码），
-- 从此不会再有源编码被插回来。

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
        CONTINUE WHEN v_source_id IS NULL;      -- 源已不存在（上一轮已处理）

        SELECT c.product_colorway_id INTO v_target_id
        FROM mdm.product_colorway AS c WHERE c.colorway_code = rec.dst;

        IF v_target_id IS NULL THEN
            -- 目标不存在：直接改名
            UPDATE mdm.product_colorway
            SET colorway_code = rec.dst, updated_at = now()
            WHERE product_colorway_id = v_source_id;
            v_renamed := v_renamed + 1;
        ELSE
            -- 目标已存在：合并（搬 SKU → 改 xref → 删源）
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

    -- 业务表优先读 legacy_colorway_code，统一改写为规范编码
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
    '应用花色编码覆盖：目标不存在则改名，目标已存在则合并（搬SKU+xref改指+删源）。商品同步事务内调用';

GRANT EXECUTE ON FUNCTION mdm.apply_colorway_code_overrides() TO rw_sync;

COMMIT;
