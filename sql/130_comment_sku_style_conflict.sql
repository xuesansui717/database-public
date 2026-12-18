-- 130_comment_sku_style_conflict.sql
-- 128/129 新建的视图漏了字段注释（体检发现 16 个字段无注释）。补齐。

BEGIN;

COMMENT ON COLUMN ads.sku_style_conflict.product_sku_id IS '公司 SKU 内部 ID';
COMMENT ON COLUMN ads.sku_style_conflict.business_sku IS '公司 SKU（= 领星 sku，带 20-/90-/DH- 历史前缀）';
COMMENT ON COLUMN ads.sku_style_conflict.sku_identifier IS '领星识别码（工厂码-色号-尺码），编码解析的权威来源';
COMMENT ON COLUMN ads.sku_style_conflict.identifier_style IS '识别码解析出的第 1 段：大部分是工厂码（GZ27），少数是款号';
COMMENT ON COLUMN ads.sku_style_conflict.ident_stripped IS '识别码首段去掉 20-/90-/DH-/CD-/MJT-/YZ- 前缀后的值，用于与库内款号比较';
COMMENT ON COLUMN ads.sku_style_conflict.stored_style_code IS 'mdm.product_style.style_code（库内款号原值，可能仍是 SPU 码/工厂码）';
COMMENT ON COLUMN ads.sku_style_conflict.canonical_style_code IS '库内款号权威值 = COALESCE(model, style_code)';
COMMENT ON COLUMN ads.sku_style_conflict.override_style_code IS '款号归位覆盖表里登记的正确款号（NULL 表示无覆盖）';
COMMENT ON COLUMN ads.sku_style_conflict.colorway_code IS '所属花色编码（规范为 款号-两位色号）';
COMMENT ON COLUMN ads.sku_style_conflict.color_code IS '色号（作用域是工厂码，不是款号）';
COMMENT ON COLUMN ads.sku_style_conflict.size_code IS '尺码码（已归一 8Y→08Y）';
COMMENT ON COLUMN ads.sku_style_conflict.identifier_color IS '识别码解析出的色号';
COMMENT ON COLUMN ads.sku_style_conflict.identifier_size IS '识别码解析出的尺码';
COMMENT ON COLUMN ads.sku_style_conflict.issue_type IS '分类：factory_code 工厂码(正常) / prefix_only 仅前缀差异(非问题) / real_conflict 真不一致(需业务确认) / identifier_unparsable 识别码解析不出 / identifier_missing 识别码为空';
COMMENT ON COLUMN ads.sku_style_conflict.is_active_90d IS '近 90 天是否有销量（在售）';
COMMENT ON COLUMN ads.sku_style_conflict.units_90d IS '近 90 天销量（件），用于排优先级';

COMMIT;
