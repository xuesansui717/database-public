-- 114_sku_style_override.sql
--
-- 背景（2026-11-17 只读审计）：
--   领星商品建档里有一批 SPU 的 `model` 填的是"平台前缀/工厂码/内部数字 id"，不是款号：
--     `90`、`20`、`DH`、`MJT`、`YZ`、`CD`  ——  同一个"款号"下挂了 4~13 个真实款
--     `3634`、`3367`、`3023`              ——  数字 id 被当成款号
--     `GZ52-46`、`20-YT001`               ——  工厂款 + 色号 / 前缀拼接
--   结果：在售 22,232 个 SKU 里约 1,729 个（8.0% 销量）的款号维度被并入假款号，
--   按款号做汇总会把不同款的销售、退货、库存加在一起。
--
-- 为什么不直接改 mdm / 不改领星：
--   1. 直接在库里改 `mdm.product_sku.product_style_id` 无效 ——
--      `sync_lingxing_catalog._refresh_mdm` 每班会用
--      `product_style_id = COALESCE(EXCLUDED.product_style_id, 现有值)`
--      把来源值写回，手工修改在下一班 07:00 前会被覆盖。
--   2. 改 `mdm.product_style.style_code`（例如 90 → YP157）会撞主键：
--      正确款号 `YP157` 已存在，同步会直接报错。
--   3. 回写领星 model 属于"写回业务系统"，需单独审批（AGENTS §10.1），不在本迁移范围。
--
-- 本迁移的做法：在数据平台内部加一层可审计、可开关、可自动生效的覆盖表。
--   * `mdm.sku_style_override` 按 **SKU** 记录"应归属的正确款号"（不是按来源款号，
--     因为同一个假款号 `90` 要拆到 13 个不同真款号上，一对多，无法用款号级映射表达）。
--   * `mdm.apply_sku_style_overrides()` 在商品同步的同一事务内、SKU upsert 之后执行，
--     把覆盖项 re-point 到正确款号。
--   * 关闭某条覆盖（enabled=false）后，下一班同步即按来源值恢复 —— 可回滚。
--   * 只收"当前款号可证明是假款号"的类别（平台前缀/纯数字/工厂款-色号），
--     差一字符等有歧义的一律不收，留给人工。
--
-- 幂等：可重复执行；重复 apply 不产生额外写入。

BEGIN;

CREATE TABLE IF NOT EXISTS mdm.sku_style_override (
    business_sku text PRIMARY KEY,
    canonical_style_code text NOT NULL
        REFERENCES mdm.product_style (style_code) ON UPDATE CASCADE,
    source_style_code text NOT NULL,
    reason_code text NOT NULL,
    evidence text,
    enabled boolean NOT NULL DEFAULT true,
    created_by text NOT NULL DEFAULT current_user,
    created_at timestamp with time zone NOT NULL DEFAULT now(),
    updated_at timestamp with time zone NOT NULL DEFAULT now(),
    applied_at timestamp with time zone,
    CONSTRAINT sku_style_override_not_self
        CHECK (canonical_style_code <> source_style_code),
    CONSTRAINT sku_style_override_reason
        CHECK (reason_code IN (
            'S1_platform_prefix',   -- 90 / 20 / DH / MJT / YZ / CD
            'S2_numeric_style',     -- 3634 / 3367 等数字 id 被当款号
            'S3_factory_style_color', -- GZ52-46 形式
            'S4_pseudo_prefixed',   -- 20-YT001 形式
            'manual'                -- 人工确认后补录
        ))
);

COMMENT ON TABLE mdm.sku_style_override IS
    'SKU→款号人工/规则覆盖表。按 SKU 记录应按哪个款号归属；商品同步在同一事务内应用。用于纠正领星 model 填成平台前缀/工厂码导致的款号合并，关闭 enabled 即回滚到来源值。';
COMMENT ON COLUMN mdm.sku_style_override.source_style_code IS
    '建立覆盖时 mdm.product_style.style_code 的原值，仅作审计留痕，不参与匹配';
COMMENT ON COLUMN mdm.sku_style_override.applied_at IS
    '最近一次被 apply_sku_style_overrides() 处理的时间';

CREATE INDEX IF NOT EXISTS idx_sku_style_override_canonical
    ON mdm.sku_style_override (canonical_style_code);

CREATE OR REPLACE FUNCTION mdm.apply_sku_style_overrides()
RETURNS TABLE (enabled_rows integer, moved integer, missing_sku integer)
LANGUAGE plpgsql
AS $$
DECLARE
    v_enabled integer;
    v_moved integer;
    v_missing integer;
BEGIN
    SELECT count(*) INTO v_enabled
    FROM mdm.sku_style_override
    WHERE enabled;

    -- 覆盖项指向的 SKU 可能已不存在（领星删档），计数留痕但不报错
    SELECT count(*) INTO v_missing
    FROM mdm.sku_style_override AS o
    WHERE o.enabled
      AND NOT EXISTS (
          SELECT 1 FROM mdm.product_sku AS ps
          WHERE ps.business_sku = o.business_sku
      );

    UPDATE mdm.product_sku AS ps
    SET product_style_id = st.product_style_id,
        updated_at = now()
    FROM mdm.sku_style_override AS o
    JOIN mdm.product_style AS st ON st.style_code = o.canonical_style_code
    WHERE o.enabled
      AND ps.business_sku = o.business_sku
      AND ps.product_style_id IS DISTINCT FROM st.product_style_id;
    GET DIAGNOSTICS v_moved = ROW_COUNT;

    UPDATE mdm.sku_style_override
    SET applied_at = now(), updated_at = now()
    WHERE enabled
      AND applied_at IS NULL;

    RETURN QUERY SELECT v_enabled, v_moved, v_missing;
END;
$$;

COMMENT ON FUNCTION mdm.apply_sku_style_overrides() IS
    '把 mdm.sku_style_override 中启用的覆盖应用到 mdm.product_sku.product_style_id；幂等，返回(启用条数,本次移动条数,SKU已不存在条数)';

-- 权限：同步账号需要读写；全库只读账号可查（mdm 不对 BI/AI 开放）
GRANT SELECT, INSERT, UPDATE, DELETE ON mdm.sku_style_override TO rw_sync;
GRANT EXECUTE ON FUNCTION mdm.apply_sku_style_overrides() TO rw_sync;
GRANT SELECT ON mdm.sku_style_override TO ro_all;

COMMIT;
