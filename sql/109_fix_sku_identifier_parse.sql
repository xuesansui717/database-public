-- 识别码解析修正 + 历史数据回填（迁移 109，2026-11-12；接续 107）
--
-- 问题（2026-11-12 实测）：
--   1) 107 引入的规则固定"左切三段"（款号-色号-尺码）。但**款号本身可能含连字符**
--      （领星 model 就是 `20-YT001`、`MJT-YSS586`、`CD-YD169`），于是：
--        `20-YT001-20-XXL` → 款号=20 / 色号=NULL / 尺码=`20-XXL`（色号丢失、尺码错位）
--      受影响 SKU 476 条；
--   2) 花色层 `mdm.product_colorway.color_code` 用的是另一条更严的正则
--      （要求款号形如 `BB+3位数字+季节+2位年`），导致 7,751 个花色色号为 NULL，
--      而 SKU 层填充率 96.9% —— 同源数据两个口径。
--
-- 修正规则（两段式，仍然只认识别码 `sku_identifier`）：
--   A) 左切：第 2 段是 1~2 位数字 → 款号=第1段, 色号=第2段(补零), 尺码=其余全部
--      （`HZ0171S27-05-104-110` → HZ0171S27 / 05 / 104-110，保留多段尺码）
--   B) 右切（A 不成立时）：倒数第 2 段是 1~2 位数字 → 色号=倒数第2段,
--      尺码=最后一段, 款号=之前的所有段拼回
--      （`20-YT001-20-XXL` → 20-YT001 / 20 / XXL）
--   C) 都不成立（如 `HZS163-Grey-3T` 的色名、`-9001` 畸形码）→ 色号保持 NULL，不猜。
--
-- 本迁移把解析下沉为 `mdm.parse_sku_identifier()`，代码与回填共用同一实现，
-- 避免 SQL / Python 两套规则漂移（Python 侧 `parse_identifier()` 同步改为同规则）。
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

    -- C) 解析不了：色号留空，但尺码仍尽量给出（左切口径）
    style_code := v_parts[1];
    size_code := array_to_string(v_parts[3:v_len], '-');
    RETURN NEXT;
END;
$$;

COMMENT ON FUNCTION mdm.parse_sku_identifier(text) IS
    '解析产品识别码为 款号/色号/尺码：优先左切三段，款号含连字符时改为右切；色号必须是1~2位数字并补零；解析不了时色号留空不猜';

-- 1) 回填 SKU 层色号/尺码（只在解析结果与现值不同且新值有色号时更新）
WITH parsed AS (
    SELECT s.product_sku_id,
           p.style_code,
           p.color_code,
           p.size_code
      FROM mdm.product_sku AS s
      CROSS JOIN LATERAL mdm.parse_sku_identifier(s.sku_identifier) AS p
     WHERE btrim(COALESCE(s.sku_identifier, '')) <> ''
)
UPDATE mdm.product_sku AS s
   SET color_code = p.color_code,
       size_code = p.size_code,
       updated_at = now()
  FROM parsed AS p
 WHERE s.product_sku_id = p.product_sku_id
   AND p.color_code IS NOT NULL
   AND (s.color_code IS DISTINCT FROM p.color_code
        OR s.size_code IS DISTINCT FROM p.size_code);

-- 2) 回填花色层色号：编码形如 `<款号>-<1~2位数字>` 时直接取末段补零
UPDATE mdm.product_colorway
   SET color_code = lpad(split_part(btrim(colorway_code), '-',
                                    array_length(string_to_array(btrim(colorway_code), '-'), 1)),
                          2, '0'),
       updated_at = now()
 WHERE color_code IS NULL
   AND btrim(colorway_code) ~ '^[^-]+-[0-9]{1,2}$';

-- 3) 断言：解析函数在已知样例上的行为必须符合预期
DO $$
DECLARE
    r record;
BEGIN
    -- 左切
    SELECT * INTO r FROM mdm.parse_sku_identifier('HZ0171S27-05-16Y');
    IF r.style_code <> 'HZ0171S27' OR r.color_code <> '05' OR r.size_code <> '16Y' THEN
        RAISE EXCEPTION '左切解析错误: %', r;
    END IF;
    -- 多段尺码保留
    SELECT * INTO r FROM mdm.parse_sku_identifier('HZ0171S27-05-104-110');
    IF r.color_code <> '05' OR r.size_code <> '104-110' THEN
        RAISE EXCEPTION '多段尺码解析错误: %', r;
    END IF;
    -- 右切（款号含连字符）
    SELECT * INTO r FROM mdm.parse_sku_identifier('20-YT001-20-XXL');
    IF r.style_code <> '20-YT001' OR r.color_code <> '20' OR r.size_code <> 'XXL' THEN
        RAISE EXCEPTION '右切解析错误: %', r;
    END IF;
    -- 单数字色号补零 + 右切
    SELECT * INTO r FROM mdm.parse_sku_identifier('MJT-YSS586-8-10Y');
    IF r.style_code <> 'MJT-YSS586' OR r.color_code <> '08' OR r.size_code <> '10Y' THEN
        RAISE EXCEPTION '右切补零错误: %', r;
    END IF;
    -- 解析不了：色号必须为空，不得瞎猜
    SELECT * INTO r FROM mdm.parse_sku_identifier('HZS163-Grey-3T');
    IF r.color_code IS NOT NULL THEN
        RAISE EXCEPTION '色名不该被当成色号: %', r;
    END IF;

    -- 回填后：仍含连字符的尺码里，不应再出现"色号-尺码"这种错位形态
    IF EXISTS (
        SELECT 1 FROM mdm.product_sku
         WHERE size_code ~ '^[0-9]{1,2}-(XXS|XS|S|M|L|XL|XXL|XXXL|[2-9]XL)$'
    ) THEN
        RAISE EXCEPTION '仍存在尺码错位(色号-尺码)，回填不完整';
    END IF;
END;
$$;

COMMIT;
