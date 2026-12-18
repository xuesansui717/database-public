-- 121_colorway_override_loop.sql
--
-- 120 的 `mdm.apply_colorway_code_overrides()` 用单条 `UPDATE ... FROM` 批量改名，
-- 实测在 856 条覆盖上撞 `product_colorway_colorway_code_key`：
--   DETAIL: Key (colorway_code)=(AL002-01) already exists.
-- 原因是同一批里存在「两个来源指向同一目标」的组合，单条 UPDATE 无法逐条避让。
--
-- 本迁移把函数改为**逐条循环**：目标已存在则跳过并计入 conflicts，
-- 这样无论覆盖表里有什么组合都不会整批失败。
-- 同时把「候选间目标重复」的责任交回种子脚本（已去重），函数只做安全改名。

BEGIN;

CREATE OR REPLACE FUNCTION mdm.apply_colorway_code_overrides()
RETURNS TABLE (enabled_rows integer, renamed integer, conflicts integer)
LANGUAGE plpgsql
AS $$
DECLARE
    rec record;
    v_enabled integer;
    v_renamed integer := 0;
    v_conflicts integer := 0;
BEGIN
    SELECT count(*) INTO v_enabled FROM mdm.colorway_code_override WHERE enabled;

    FOR rec IN
        SELECT source_colorway_code, canonical_colorway_code
        FROM mdm.colorway_code_override
        WHERE enabled
        ORDER BY source_colorway_code
    LOOP
        -- 来源行已不存在（上一轮已改名或该花色已下线）
        IF NOT EXISTS (
            SELECT 1 FROM mdm.product_colorway AS c
            WHERE c.colorway_code = rec.source_colorway_code
        ) THEN
            CONTINUE;
        END IF;
        -- 目标已存在：属「两条花色需合并」，涉及 SKU 改挂与 Parent ASIN 归属
        IF EXISTS (
            SELECT 1 FROM mdm.product_colorway AS c
            WHERE c.colorway_code = rec.canonical_colorway_code
        ) THEN
            v_conflicts := v_conflicts + 1;
            CONTINUE;
        END IF;
        UPDATE mdm.product_colorway
        SET colorway_code = rec.canonical_colorway_code,
            updated_at = now()
        WHERE colorway_code = rec.source_colorway_code;
        v_renamed := v_renamed + 1;
    END LOOP;

    -- 业务表优先读 legacy_colorway_code，同步改写，否则仍显示旧编码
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

    RETURN QUERY SELECT v_enabled, v_renamed, v_conflicts;
END;
$$;

COMMENT ON FUNCTION mdm.apply_colorway_code_overrides() IS
    '应用花色编码覆盖（商品同步事务内调用，逐条循环）。目标已存在的合并场景只计入 conflicts，不动数据';

COMMIT;
