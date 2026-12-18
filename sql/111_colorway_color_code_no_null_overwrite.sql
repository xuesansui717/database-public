-- 花色色号：支持两段式 SPU 编码 + 防止被 NULL 覆盖（迁移 111，2026-11-12）
--
-- 两件事一起修：
--
-- 1) **两段式编码**：109 的 `mdm.parse_sku_identifier()` 只处理 ≥3 段
--    （识别码 `款号-色号-尺码`），但**花色/SPU 编码是两段**（`HZ0171S27-05`、
--    `20-YP159-Baby Blue`），于是商品同步的 SPU 分支永远取不到色号。
--    补一条：2 段且第 2 段是 1~2 位数字 → 色号=第2段、尺码留空。
--
-- 2) **NULL 覆盖**：SPU 分支原本 `ON CONFLICT DO UPDATE SET color_code = EXCLUDED.color_code`，
--    对色名/畸形编码算出的 NULL 会抹掉已回填的色号（实测一次同步 7,322 → 6,689）。
--    代码侧已改为 `COALESCE(EXCLUDED.color_code, 现有值)`；本迁移把被抹掉的补回来，
--    并加断言防止再退化。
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
    IF v_len IS NULL OR v_len < 2 THEN
        RETURN;
    END IF;

    -- 两段式（花色/SPU 编码）：款号-色号，没有尺码
    IF v_len = 2 THEN
        IF v_parts[2] ~ '^[0-9]{1,2}$' THEN
            style_code := v_parts[1];
            color_code := lpad(v_parts[2], 2, '0');
            RETURN NEXT;
        END IF;
        RETURN;
    END IF;

    -- A) 左切：第 2 段是 1~2 位数字
    IF v_parts[2] ~ '^[0-9]{1,2}$' THEN
        style_code := v_parts[1];
        color_code := lpad(v_parts[2], 2, '0');
        size_code := array_to_string(v_parts[3:v_len], '-');
        RETURN NEXT;
        RETURN;
    END IF;

    -- B) 右切：款号含连字符，倒数第 2 段才是色号
    IF v_len >= 4 AND v_parts[v_len - 1] ~ '^[0-9]{1,2}$' THEN
        style_code := array_to_string(v_parts[1:v_len - 2], '-');
        color_code := lpad(v_parts[v_len - 1], 2, '0');
        size_code := v_parts[v_len];
        RETURN NEXT;
        RETURN;
    END IF;

    -- C) 解析不了：色号留空，尺码仍尽量给出（左切口径）
    style_code := v_parts[1];
    size_code := array_to_string(v_parts[3:v_len], '-');
    RETURN NEXT;
END;
$$;

COMMENT ON FUNCTION mdm.parse_sku_identifier(text) IS
    '解析编码为 款号/色号/尺码：2段=花色(款号-色号)；3段以上优先左切，款号含连字符时右切；色号必须1~2位数字并补零；解析不了时色号留空不猜';

-- 回填被 NULL 覆盖掉的花色色号
UPDATE mdm.product_colorway
   SET color_code = lpad(split_part(btrim(colorway_code), '-',
                                    array_length(string_to_array(btrim(colorway_code), '-'), 1)),
                          2, '0'),
       updated_at = now()
 WHERE color_code IS NULL
   AND btrim(colorway_code) ~ '^[^-]+-[0-9]{1,2}$';

DO $$
DECLARE
    v_missing integer;
    r record;
BEGIN
    -- 可解析的花色必须都有色号
    SELECT count(*) INTO v_missing
      FROM mdm.product_colorway
     WHERE color_code IS NULL
       AND btrim(colorway_code) ~ '^[^-]+-[0-9]{1,2}$';
    IF v_missing <> 0 THEN
        RAISE EXCEPTION '仍有 % 个可解析花色缺少 color_code', v_missing;
    END IF;

    -- 两段式 SPU 编码：取色号
    SELECT * INTO r FROM mdm.parse_sku_identifier('HZ0171S27-05');
    IF r.color_code IS DISTINCT FROM '05' OR r.size_code IS NOT NULL THEN
        RAISE EXCEPTION '两段式解析错误: %', r;
    END IF;

    -- 单数字补零
    SELECT * INTO r FROM mdm.parse_sku_identifier('HZ0171S27-4');
    IF r.color_code IS DISTINCT FROM '04' THEN
        RAISE EXCEPTION '两段式补零错误: %', r;
    END IF;

    -- 色名不是色号
    SELECT * INTO r FROM mdm.parse_sku_identifier('20-YP159-Baby Blue');
    IF r.color_code IS NOT NULL THEN
        RAISE EXCEPTION '色名不应被当成色号: %', r;
    END IF;

    -- 三段/四段仍按原规则
    SELECT * INTO r FROM mdm.parse_sku_identifier('HZ0171S27-05-16Y');
    IF r.style_code <> 'HZ0171S27' OR r.color_code <> '05' OR r.size_code <> '16Y' THEN
        RAISE EXCEPTION '三段解析错误: %', r;
    END IF;
    SELECT * INTO r FROM mdm.parse_sku_identifier('20-YT001-20-XXL');
    IF r.style_code <> '20-YT001' OR r.color_code <> '20' OR r.size_code <> 'XXL' THEN
        RAISE EXCEPTION '右切解析错误: %', r;
    END IF;
END;
$$;

COMMIT;
