-- 014_fix_sku_style_colorway_size_extraction.sql
-- 修复：从 SKU 中正确提取款号、花色、尺码
-- 原因：product_sku 表中的 款号/花色/尺码 关联不完整

BEGIN;

-- ============================================================================
-- Part 1: 扩展 size_code 表，补充常见尺码
-- ============================================================================

-- 补充数字尺码（童装常用）
INSERT INTO mdm.size_code (size_code, size_group, size_name, created_at, updated_at)
VALUES
    ('80', 'kids', '80', NOW(), NOW()),
    ('90', 'kids', '90', NOW(), NOW()),
    ('100', 'kids', '100', NOW(), NOW()),
    ('110', 'kids', '110', NOW(), NOW()),
    ('120', 'kids', '120', NOW(), NOW()),
    ('130', 'kids', '130', NOW(), NOW()),
    ('140', 'kids', '140', NOW(), NOW()),
    ('150', 'kids', '150', NOW(), NOW()),
    ('160', 'kids', '160', NOW(), NOW())
ON CONFLICT (size_code) DO NOTHING;

-- 补充其他常见尺码
INSERT INTO mdm.size_code (size_code, size_group, size_name, created_at, updated_at)
VALUES
    ('2XL', 'adult', '2XL', NOW(), NOW()),
    ('3XL', 'adult', '3XL', NOW(), NOW()),
    ('4XL', 'adult', '4XL', NOW(), NOW())
ON CONFLICT (size_code) DO NOTHING;

-- ============================================================================
-- Part 2: 从 business_sku 中提取并更新尺码
-- ============================================================================

-- 创建临时函数：从 SKU 中提取尺码
CREATE OR REPLACE FUNCTION extract_size_from_sku(sku TEXT)
RETURNS TEXT AS $$
DECLARE
    parts TEXT[];
    last_part TEXT;
BEGIN
    IF sku IS NULL OR sku = '' THEN
        RETURN NULL;
    END IF;

    -- 按 '-' 拆分
    parts := string_to_array(sku, '-');

    -- 获取最后一部分
    last_part := parts[array_length(parts, 1)];

    -- 检查是否是有效尺码
    -- 字母尺码: S, M, L, XL, XXL, XXXL, 2XL, 3XL, 4XL, XS
    IF last_part ~ '^(XS|S|M|L|XL|XXL|XXXL|2XL|3XL|4XL)$' THEN
        RETURN last_part;
    END IF;

    -- 数字尺码: 80, 90, 100, 110, 120, 130, 140, 150, 160
    IF last_part ~ '^(80|90|100|110|120|130|140|150|160)$' THEN
        RETURN last_part;
    END IF;

    -- 童装尺码: 02T, 03T, ..., 18M, 12Y, 14Y, ...
    IF last_part ~ '^[0-9]{2}[TMWY]$' THEN
        RETURN last_part;
    END IF;

    -- Women 尺码: 12W, 14W, ...
    IF last_part ~ '^[0-9]{2}W$' THEN
        RETURN last_part;
    END IF;

    RETURN NULL;
END;
$$ LANGUAGE plpgsql IMMUTABLE;

-- 更新 product_sku 表的 size_code
UPDATE mdm.product_sku
SET
    size_code = extract_size_from_sku(business_sku),
    updated_at = NOW()
WHERE size_code IS NULL
  AND business_sku IS NOT NULL;

-- ============================================================================
-- Part 3: 从 business_sku 中提取款号和花色
-- ============================================================================

-- 创建函数：提取款号（去掉颜色和尺码部分）
CREATE OR REPLACE FUNCTION extract_style_code_from_sku(sku TEXT)
RETURNS TEXT AS $$
DECLARE
    parts TEXT[];
    size_part TEXT;
    style_parts TEXT[];
    i INT;
BEGIN
    IF sku IS NULL OR sku = '' THEN
        RETURN NULL;
    END IF;

    parts := string_to_array(sku, '-');

    -- 最后一部分是尺码
    size_part := parts[array_length(parts, 1)];

    -- 检查倒数第二部分之前的所有部分
    -- 规则：
    --   3段: 款号-颜色-尺码 → 款号 = parts[1]
    --   4段: 前缀-款号-颜色-尺码 → 款号 = parts[1] + '-' + parts[2]

    IF array_length(parts, 1) = 3 THEN
        -- 款号-颜色-尺码
        RETURN parts[1];
    ELSIF array_length(parts, 1) = 4 THEN
        -- 前缀-款号-颜色-尺码
        RETURN parts[1] || '-' || parts[2];
    ELSIF array_length(parts, 1) = 5 THEN
        -- 可能是 前缀-前缀-款号-颜色-尺码
        RETURN parts[1] || '-' || parts[2] || '-' || parts[3];
    ELSE
        -- 默认：除去最后两部分（颜色-尺码）
        style_parts := '{}';
        FOR i IN 1..(array_length(parts, 1) - 2) LOOP
            style_parts := array_append(style_parts, parts[i]);
        END LOOP;
        RETURN array_to_string(style_parts, '-');
    END IF;
END;
$$ LANGUAGE plpgsql IMMUTABLE;

-- 创建函数：提取颜色码（款号和尺码之间的部分）
CREATE OR REPLACE FUNCTION extract_color_code_from_sku(sku TEXT)
RETURNS TEXT AS $$
DECLARE
    parts TEXT[];
BEGIN
    IF sku IS NULL OR sku = '' THEN
        RETURN NULL;
    END IF;

    parts := string_to_array(sku, '-');

    -- 颜色总是倒数第二部分
    IF array_length(parts, 1) >= 2 THEN
        RETURN parts[array_length(parts, 1) - 1];
    END IF;

    RETURN NULL;
END;
$$ LANGUAGE plpgsql IMMUTABLE;

-- 更新 product_sku 表的 color_code
UPDATE mdm.product_sku
SET
    color_code = extract_color_code_from_sku(business_sku),
    updated_at = NOW()
WHERE color_code IS NULL
  AND business_sku IS NOT NULL;

-- ============================================================================
-- Part 4: 创建或更新 product_style 和 product_colorway
-- ============================================================================

-- 4.1 从 SKU 中提取并创建新的 product_style（款号）
INSERT INTO mdm.product_style (
    style_code,
    style_name,
    created_at,
    updated_at
)
SELECT DISTINCT
    extract_style_code_from_sku(business_sku) as style_code,
    extract_style_code_from_sku(business_sku) as style_name,
    NOW(),
    NOW()
FROM mdm.product_sku
WHERE business_sku IS NOT NULL
  AND extract_style_code_from_sku(business_sku) IS NOT NULL
ON CONFLICT (style_code) DO NOTHING;

-- 4.2 从 SKU 中提取并创建新的 product_colorway（款号-颜色）
INSERT INTO mdm.product_colorway (
    colorway_code,
    colorway_name,
    product_style_id,
    created_at,
    updated_at
)
SELECT DISTINCT
    extract_style_code_from_sku(ps.business_sku) || '-' || extract_color_code_from_sku(ps.business_sku) as colorway_code,
    extract_style_code_from_sku(ps.business_sku) || '-' || extract_color_code_from_sku(ps.business_sku) as colorway_name,
    pst.product_style_id,
    NOW(),
    NOW()
FROM mdm.product_sku ps
JOIN mdm.product_style pst ON pst.style_code = extract_style_code_from_sku(ps.business_sku)
WHERE ps.business_sku IS NOT NULL
  AND extract_style_code_from_sku(ps.business_sku) IS NOT NULL
  AND extract_color_code_from_sku(ps.business_sku) IS NOT NULL
ON CONFLICT (colorway_code) DO NOTHING;

-- ============================================================================
-- Part 5: 更新 product_sku 的 style_id 和 colorway_id 关联
-- ============================================================================

-- 5.1 关联 product_style_id
UPDATE mdm.product_sku ps
SET
    product_style_id = pst.product_style_id,
    updated_at = NOW()
FROM mdm.product_style pst
WHERE ps.product_style_id IS NULL
  AND pst.style_code = extract_style_code_from_sku(ps.business_sku);

-- 5.2 关联 product_colorway_id
UPDATE mdm.product_sku ps
SET
    product_colorway_id = pc.product_colorway_id,
    updated_at = NOW()
FROM mdm.product_colorway pc
WHERE ps.product_colorway_id IS NULL
  AND pc.colorway_code = (extract_style_code_from_sku(ps.business_sku) || '-' || extract_color_code_from_sku(ps.business_sku));

-- ============================================================================
-- 清理：删除临时函数
-- ============================================================================

-- 注意：保留这些函数，因为未来可能还会用到
-- 如果需要删除，取消注释以下行：
-- DROP FUNCTION IF EXISTS extract_size_from_sku(TEXT);
-- DROP FUNCTION IF EXISTS extract_style_code_from_sku(TEXT);
-- DROP FUNCTION IF EXISTS extract_color_code_from_sku(TEXT);

COMMIT;
