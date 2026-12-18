-- 120_colorway_code_override.sql
--
-- 背景（2026-11-18 花色编码规范）
--   业务确认：花色编码必须是 `款号-色号`（`YT101-05`），不能是色名
--   （`YT101-Camel`、`AL001-BlueBow`）。
--
--   实测 `mdm.product_colorway` 14,443 行：
--     编号式 xxx-NN        7,945（合规）
--     含字母（色名/工厂码）  4,204  ← 问题
--     单数字 xxx-N         2,352
--     其他                    2
--
--   含字母那批里，从 SKU（已按 114 归位）能唯一反推出 款号 + 色号 的情况：
--     可安全改名（目标编码不存在）     856
--     目标编码已存在（需合并两条花色） 3,900
--     色号不唯一（历史残留色名混杂）       9
--     其下无 SKU（历史空壳）          6,211
--
-- 为什么不能直接 UPDATE mdm.product_colorway.colorway_code
--   `sync_lingxing_catalog._refresh_mdm()` 每班按**领星 SPU 编码**重建花色
--   （`INSERT ... ON CONFLICT (colorway_code) DO UPDATE`）。直接改名后，
--   下一班会把 SPU 原码当成新花色插回来，导致同一花色出现两条 —— 与
--   114 款号归位被冲回是同一个坑。
--
-- 本迁移：
--   1. 建 `mdm.colorway_code_override`（来源编码 → 规范编码）；
--   2. 建 `mdm.apply_colorway_code_overrides()`，在商品同步事务内执行，
--      **只处理「目标编码不存在」的安全改名**；目标已存在的合并场景
--      故意留空（会返回 conflicts 计数），因为合并要改 SKU 归属与
--      Parent ASIN 关系，需业务确认后单独处理；
--   3. 同时更新 `product_sku.attributes.legacy_colorway_code`，否则
--      `业务."商品销售库存总览"` 仍会优先显示旧编码。
--
-- 回滚：`UPDATE mdm.colorway_code_override SET enabled = false;`
--       下一班同步即按 SPU 原码恢复。

BEGIN;

CREATE TABLE IF NOT EXISTS mdm.colorway_code_override (
    source_colorway_code   text PRIMARY KEY,
    canonical_colorway_code text NOT NULL,
    reason_code            text NOT NULL,
    evidence               text,
    enabled                boolean NOT NULL DEFAULT true,
    applied_at             timestamp with time zone,
    created_at             timestamp with time zone NOT NULL DEFAULT now(),
    CONSTRAINT colorway_code_override_not_self
        CHECK (source_colorway_code <> canonical_colorway_code),
    CONSTRAINT colorway_code_override_reason
        CHECK (reason_code IN (
            'C1_color_name',      -- 色名式 `YT101-Camel` → `YT101-05`
            'C2_prefix',          -- 历史前缀 `20-YT001-04` → `YT001-04`
            'C3_single_digit',    -- 单数字 `BL807-1` → `BL807-01`（需合并时不会被自动应用）
            'manual'
        ))
);

COMMENT ON TABLE mdm.colorway_code_override IS
    '花色编码覆盖表：把色名式/带前缀/单数字的花色编码规范为 款号-色号。商品同步在同一事务内应用；关闭 enabled 即回滚到领星 SPU 原码';
COMMENT ON COLUMN mdm.colorway_code_override.canonical_colorway_code IS
    '规范编码 = SKU 已归位款号 + SKU 识别码解析出的色号（如 AL001-BlueBow → AL001-26）';

CREATE INDEX IF NOT EXISTS idx_colorway_code_override_canonical
    ON mdm.colorway_code_override (canonical_colorway_code);

CREATE OR REPLACE FUNCTION mdm.apply_colorway_code_overrides()
RETURNS TABLE (enabled_rows integer, renamed integer, conflicts integer)
LANGUAGE plpgsql
AS $$
DECLARE
    v_enabled integer;
    v_renamed integer := 0;
    v_conflicts integer := 0;
BEGIN
    SELECT count(*) INTO v_enabled FROM mdm.colorway_code_override WHERE enabled;

    -- 目标编码已存在：属"两条花色需合并"，涉及 SKU 改挂与 Parent ASIN 归属，
    -- 必须业务确认，函数只统计不动数据。
    SELECT count(*) INTO v_conflicts
    FROM mdm.colorway_code_override AS o
    WHERE o.enabled
      AND EXISTS (SELECT 1 FROM mdm.product_colorway AS c
                  WHERE c.colorway_code = o.source_colorway_code)
      AND EXISTS (SELECT 1 FROM mdm.product_colorway AS c2
                  WHERE c2.colorway_code = o.canonical_colorway_code);

    UPDATE mdm.product_colorway AS c
    SET colorway_code = o.canonical_colorway_code,
        updated_at = now()
    FROM mdm.colorway_code_override AS o
    WHERE o.enabled
      AND c.colorway_code = o.source_colorway_code
      AND NOT EXISTS (
          SELECT 1 FROM mdm.product_colorway AS x
          WHERE x.colorway_code = o.canonical_colorway_code
      );
    GET DIAGNOSTICS v_renamed = ROW_COUNT;

    -- 业务表优先读 legacy_colorway_code，必须同步改写，否则仍显示旧编码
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
    '应用花色编码覆盖（商品同步事务内调用）。只做目标不存在的安全改名；目标已存在的合并场景只计入 conflicts，不动数据';

GRANT SELECT, INSERT, UPDATE ON mdm.colorway_code_override TO rw_sync;
GRANT EXECUTE ON FUNCTION mdm.apply_colorway_code_overrides() TO rw_sync;
GRANT SELECT ON mdm.colorway_code_override TO ro_all;

COMMIT;
