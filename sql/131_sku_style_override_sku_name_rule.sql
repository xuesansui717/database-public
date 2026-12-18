-- 131_sku_style_override_sku_name_rule.sql
--
-- 规则变更（业务 2026-11-19 确认）：
--   「如果 SKU 是标准的 款号-色号-尺码，就按照 SKU 来」
--
-- 背景：`AGENTS §3` 冻结的规则是「识别码 sku_identifier 才是编码解析权威字段」。
-- 但实测存在一批 SKU，**SKU 名与识别码都说同一个款号，只有库内款号是错的**：
--
--   SKU=YPT634-06-2XL    SKU名款号=YPT634  识别码款号=YPT634  库内=YPT632  ← 库内错
--   SKU=MJT-YSS586-11-12Y SKU名款号=YSS586 识别码款号=MJT-YSS586 库内=MJT-YSS586 ← 前缀污染
--
-- 因此新增 `S6_sku_name_standard`：当 SKU 名去掉历史前缀后符合
-- `款号-1~2位数字色号-尺码` 且目标款号已存在时，以 SKU 名的款号为准。
--
-- 优先级（新）：SKU 名标准三段 > 识别码 > 库内款号
-- 注意：SKU 名是「色名写法」（如 `EQ007-Black-140`）时**不适用**本规则，
-- 仍以识别码为准。

BEGIN;

ALTER TABLE mdm.sku_style_override
    DROP CONSTRAINT IF EXISTS sku_style_override_reason;

ALTER TABLE mdm.sku_style_override
    ADD CONSTRAINT sku_style_override_reason
    CHECK (reason_code IN (
        'S1_platform_prefix',
        'S2_numeric_style',
        'S3_factory_style_color',
        'S4_pseudo_prefixed',
        'S5_shell_style',
        'S6_sku_name_standard',
        'manual'
    ));

COMMENT ON COLUMN mdm.sku_style_override.reason_code IS
    '归并依据：S1 平台前缀 / S2 数字款号 / S3 工厂款-色号 / S4 前缀拼接 / S5 空壳款 / S6 SKU名标准三段(业务 2026-11-19 确认优先) / manual';

COMMIT;
