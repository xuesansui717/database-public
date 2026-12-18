-- 115_sku_style_override_shell_rule.sql
--
-- 114 建立了 mdm.sku_style_override，只允许 5 个 reason_code。
-- 2026-11-17 对剩余冲突做逐对分析后发现第五类可安全自动处理的形态：
--
--   "空壳款"（S5_shell_style）：现款号名下**没有任何以自己命名的 SKU**
--   （即该 style 的所有 SKU，其 SKU 名前缀都指向另一个款号），而目标款号
--   确实有自己的 SKU。此时现款号是一行建档噪声，归并不会影响任何既有正确数据。
--
--   实例：GZ53 / GZ160 / GZ52 → EQ041（工厂码空壳）
--         Navy Floral / Flower08 → DH008（色名被当成款号）
--         DXO149 → DX0149（字母 O 与数字 0 混写）
--
--   反例（因此不能放宽成"任意不一致都归并"）：YPT632 ↔ YPT634 两边都有自己
--   命名的 SKU，且受影响 SKU 的色号+尺码在目标款下完全不存在 —— 属"名称与归属
--   不一致"的真冲突，必须人工，S5 规则天然排除它。
--
-- 本迁移只扩展 CHECK 约束，不改任何数据。

BEGIN;

ALTER TABLE mdm.sku_style_override
    DROP CONSTRAINT IF EXISTS sku_style_override_reason;

ALTER TABLE mdm.sku_style_override
    ADD CONSTRAINT sku_style_override_reason
    CHECK (reason_code IN (
        'S1_platform_prefix',      -- 90 / 20 / DH / MJT / YZ / CD
        'S2_numeric_style',        -- 3634 / 3367 等数字 id 被当款号
        'S3_factory_style_color',  -- GZ52-46 形式
        'S4_pseudo_prefixed',      -- 20-YT001 形式
        'S5_shell_style',          -- 现款号无自身命名 SKU 的空壳
        'manual'                   -- 人工确认后补录
    ));

COMMENT ON COLUMN mdm.sku_style_override.reason_code IS
    '归并依据：S1 平台前缀 / S2 数字款号 / S3 工厂款-色号 / S4 前缀拼接 / S5 空壳款（现款号无自身命名SKU）/ manual 人工';

COMMIT;
