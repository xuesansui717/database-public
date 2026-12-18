-- 拆出花色码解析函数，并把识别码解析还原为严格三段（迁移 112，2026-11-12）
--
-- 原因：111 让 `mdm.parse_sku_identifier()` 同时接受两段（花色码 `款号-色号`），
-- 但识别码的语义是 **≥3 段**（款号-色号-尺码），两段说明数据不完整，应当拒绝
-- （另一工作流的 `tests/test_product_identifier.py` 也明确要求 `AB-01` 返回空）。
-- 因此拆成两个函数，各管各的：
--   * `mdm.parse_sku_identifier()`  —— 识别码，≥3 段（109 的规则，含右切兜底）；
--   * `mdm.parse_colorway_code()`   —— 花色/SPU 编码，两段 `款号-色号`，色名不算色号。
BEGIN;

CREATE OR REPLACE FUNCTION mdm.parse_sku_identifier(p_identifier text)
RETURNS TABLE (style_code text, color_code text, size_code text)
LANGUAGE plpgsql
IMMUTABLE
PARALLEL SAFE
AS $$
DECLARE
    v_parts text[];
    v_len integer;
BEGIN
    IF p_identifier IS NULL OR btrim(p_identifier) = '' THEN
        RETURN;
    END IF;
    v_parts := string_to_array(btrim(p_identifier), '-');
    v_len := array_length(v_parts, 1);
    IF v_len IS NULL OR v_len < 3 THEN
        RETURN;
    END IF;

    IF v_parts[2] ~ '^[0-9]{1,2}$' THEN
        style_code := v_parts[1];
        color_code := lpad(v_parts[2], 2, '0');
        size_code := array_to_string(v_parts[3:v_len], '-');
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_len >= 4 AND v_parts[v_len - 1] ~ '^[0-9]{1,2}$' THEN
        style_code := array_to_string(v_parts[1:v_len - 2], '-');
        color_code := lpad(v_parts[v_len - 1], 2, '0');
        size_code := v_parts[v_len];
        RETURN NEXT;
        RETURN;
    END IF;

    style_code := v_parts[1];
    size_code := array_to_string(v_parts[3:v_len], '-');
    RETURN NEXT;
END;
$$;

COMMENT ON FUNCTION mdm.parse_sku_identifier(text) IS
    '解析识别码为 款号/色号/尺码（必须≥3段）：优先左切，款号含连字符时右切；色号1~2位数字并补零；解析不了时色号留空';

CREATE OR REPLACE FUNCTION mdm.parse_colorway_code(p_code text)
RETURNS TABLE (style_code text, color_code text)
LANGUAGE plpgsql
IMMUTABLE
PARALLEL SAFE
AS $$
DECLARE
    v_parts text[];
    v_len integer;
    v_color text;
BEGIN
    IF p_code IS NULL OR btrim(p_code) = '' THEN
        RETURN;
    END IF;
    v_parts := string_to_array(btrim(p_code), '-');
    v_len := array_length(v_parts, 1);
    IF v_len IS NULL OR v_len < 2 THEN
        RETURN;
    END IF;
    v_color := v_parts[v_len];
    style_code := array_to_string(v_parts[1:v_len - 1], '-');
    IF style_code = '' THEN
        RETURN;
    END IF;
    IF v_color ~ '^[0-9]{1,2}$' THEN
        color_code := lpad(v_color, 2, '0');
    END IF;
    RETURN NEXT;
END;
$$;

COMMENT ON FUNCTION mdm.parse_colorway_code(text) IS
    '解析花色/SPU 编码（款号-色号）：末段为1~2位数字时取色号，色名（如 Baby Blue）则色号留空';

DO $$
DECLARE
    r record;
BEGIN
    -- 识别码：两段必须拒绝
    IF EXISTS (SELECT 1 FROM mdm.parse_sku_identifier('AB-01')) THEN
        RAISE EXCEPTION '识别码解析不得接受两段输入';
    END IF;
    -- 花色码：两段可有色号
    SELECT * INTO r FROM mdm.parse_colorway_code('HZ0171S27-05');
    IF r.style_code <> 'HZ0171S27' OR r.color_code <> '05' THEN
        RAISE EXCEPTION '花色码解析错误: %', r;
    END IF;
    -- 花色码：色名 → 色号为空，但款号要正确
    SELECT * INTO r FROM mdm.parse_colorway_code('20-YP159-Baby Blue');
    IF r.color_code IS NOT NULL OR r.style_code <> '20-YP159' THEN
        RAISE EXCEPTION '花色码色名解析错误: %', r;
    END IF;
    -- 花色码：单数字补零
    SELECT * INTO r FROM mdm.parse_colorway_code('HZ0171S27-4');
    IF r.color_code <> '04' THEN
        RAISE EXCEPTION '花色码补零错误: %', r;
    END IF;
END;
$$;

COMMIT;
