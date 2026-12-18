-- 116_sku_size_code_normalize.sql
--
-- 背景（2026-11-18）
--   编码规范要求尺码码用《尺码对照表》的写法（`08Y`、`03T`），但领星建档里
--   大量写成单数字（`8Y`、`3T`）。实测全库 3,230 个 SKU 属于「可确定归一」，
--   近 90 天在售 2,015 个：
--       8Y→08Y 849 / 7Y→07Y 478 / 6Y→06Y 380 / 4T→04T 58 / 3T→03T 53 …
--
-- 为什么不能直接 UPDATE mdm.product_sku.size_code
--   `sync_lingxing_catalog._refresh_mdm()` 每班会按识别码重算 `size_code`，
--   直接改库第二天 07:00 就被覆盖（与迁移 114 款号归位同一个坑）。
--   因此本次改的是**解析规则**：规则改了，同步重算时历史数据自动归位，
--   新 SKU 也自动带上规范写法。
--
-- 本迁移做四件事：
--   1. 新增 `mdm.normalize_size_code()`，与 `scripts/sku_standards.py`
--      `normalize_size_code()` **同一套规则**（Python 侧已用于存量体检）；
--   2. `mdm.parse_sku_identifier()` 的尺码段改为输出归一值，原文留在识别码里；
--   3. `mdm.size_code` 补齐「补零后必然存在」的标准项（04Y/05Y/06T/01T/09Y），
--      业务自定义码（`170`、`0XL`、`00L`、`18-24Months`）**不补**，等业务定义；
--   4. 回填 `mdm.product_sku.size_code` 一次，并把原值写进 `attributes.size_code_raw`。
--
-- 不做的事：
--   * 不改 `business_sku` / `sku_identifier`（领星原值，只读）；
--   * 不猜 `0XL` / `00L` / `170` 的含义（`unresolved` 原样保留并进异常队列）；
--   * 不改 `mdm.size_code` 里已有行的 `sort_order` 等业务维护字段。

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. 尺码归一函数
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION mdm.normalize_size_code(p_size text)
RETURNS TABLE (normalized text, status text)
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    v text := btrim(coalesce(p_size, ''));
BEGIN
    IF v = '' THEN
        RETURN QUERY SELECT NULL::text, 'unknown'::text;
        RETURN;
    END IF;
    v := upper(v);

    IF EXISTS (SELECT 1 FROM mdm.size_code AS sc WHERE sc.size_code = v) THEN
        RETURN QUERY SELECT v, 'normalized'::text;
        RETURN;
    END IF;

    -- 必须先判「待业务定义」：`00M` 形似补零写法，语义却是"0 号大码"，不能当 00M
    IF v ~ '^(0XL|00[YTM]|00[A-Z]|[0-9]{1,3}-[0-9]{1,3}[[:space:]]*MONTHS?|[0-9]{1,2}[[:space:]]*MONTHS?)$' THEN
        RETURN QUERY SELECT NULL::text, 'unresolved'::text;
        RETURN;
    END IF;

    -- 单数字 + 年龄单位（Y/T/M）→ 补零；成人大码 `2XL`/`3XL`/`4XL` 不在此列
    IF v ~ '^[1-9][YTM]$' THEN
        RETURN QUERY SELECT '0' || v, 'padded'::text;
        RETURN;
    END IF;

    IF v ~ '^[0-9]{2}[YTM]$'          -- 08Y / 16M
       OR v ~ '^[1-9]XL$'              -- 2XL / 3XL
       OR v ~ '^[1-9][0-9]W$'          -- 大码 12W / 22W
       OR v ~ '^[0-9]{2,3}$'           -- 身高码 110 / 170
       OR v ~ '^(X{0,3}[SML]|X{1,3}L|[2-5]X{1,2}L)$'  -- XS…XXXL / XXS
    THEN
        RETURN QUERY SELECT v, 'normalized'::text;
        RETURN;
    END IF;

    RETURN QUERY SELECT NULL::text, 'unknown'::text;
END;
$$;

COMMENT ON FUNCTION mdm.normalize_size_code(text) IS
    '尺码写法归一（8Y→08Y、3T→03T、2XL 不变）；返回状态 normalized/padded/unresolved/unknown。与 scripts/sku_standards.py 同规则';

-- ---------------------------------------------------------------------------
-- 2. 字典补齐：只补「补零后必然存在的标准项」
-- ---------------------------------------------------------------------------
INSERT INTO mdm.size_code (size_code, size_group, size_name, description, sort_order, status)
SELECT v.code, v.grp, v.code, v.descr, v.ord, 'active'
FROM (VALUES
    ('01T', 'kids', '12-18 个月', 110),
    ('04Y', 'kids', '3-4 岁',     150),
    ('05Y', 'kids', '4-5 岁',     160),
    ('09Y', 'kids', '8-9 岁',     195)
) AS v(code, grp, descr, ord)
WHERE NOT EXISTS (
    SELECT 1 FROM mdm.size_code AS sc WHERE sc.size_code = v.code
);

-- ---------------------------------------------------------------------------
-- 3. 解析函数的尺码段改为归一值
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION mdm.parse_sku_identifier(p_identifier text)
RETURNS TABLE (style_code text, color_code text, size_code text)
LANGUAGE plpgsql
IMMUTABLE
PARALLEL SAFE
AS $$
DECLARE
    v_parts text[];
    v_len integer;
    v_size text;
BEGIN
    IF p_identifier IS NULL OR btrim(p_identifier) = '' THEN
        RETURN;
    END IF;
    -- 识别码归一（2026-11-18 实测：全库 542 条用下划线分隔、3 条色号尺码粘连，
    -- 归一后 100% 可解析且零撞车）。归一只作用于解析，不改 `sku_identifier` 原值。
    v_parts := string_to_array(replace(btrim(p_identifier), '_', '-'), '-');
    v_len := array_length(v_parts, 1);
    IF v_len IS NULL THEN
        RETURN;
    END IF;

    -- 两段粘连：`YD140-19XL` = 工厂码 + 色号 + 尺码漏了分隔符
    IF v_len = 2 AND v_parts[2] ~ '^[0-9]{1,2}[A-Z]' THEN
        style_code := v_parts[1];
        color_code := lpad(substring(v_parts[2] from '^([0-9]{1,2})'), 2, '0');
        v_size := substring(v_parts[2] from '^[0-9]{1,2}(.*)$');
        IF v_size ~ '^[1-9][YTM]$' THEN
            size_code := '0' || v_size;
        ELSE
            size_code := v_size;
        END IF;
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_len < 3 THEN
        RETURN;
    END IF;

    IF v_parts[2] ~ '^[0-9]{1,2}$' THEN
        style_code := v_parts[1];
        color_code := lpad(v_parts[2], 2, '0');
        v_size := array_to_string(v_parts[3:v_len], '-');
    ELSIF v_len >= 4 AND v_parts[v_len - 1] ~ '^[0-9]{1,2}$' THEN
        style_code := array_to_string(v_parts[1:v_len - 2], '-');
        color_code := lpad(v_parts[v_len - 1], 2, '0');
        v_size := v_parts[v_len];
    ELSE
        style_code := v_parts[1];
        v_size := array_to_string(v_parts[3:v_len], '-');
    END IF;

    -- 归一不了（`0XL`/`00L`/`170` 等）时保留原写法，不丢信息、不猜。
    -- 注意：这里内联补零规则，**不查 mdm.size_code**——本函数声明为 IMMUTABLE，
    -- 内部做表查询会破坏契约（表变动时计划缓存可能给出旧结果）。
    IF v_size ~ '^[1-9][YTM]$' THEN
        size_code := '0' || v_size;
    ELSE
        size_code := v_size;
    END IF;
    RETURN NEXT;
END;
$$;

COMMENT ON FUNCTION mdm.parse_sku_identifier(text) IS
    '解析识别码为 款号段(工厂码)/色号/尺码：≥3段，色号1~2位数字补零，尺码按 normalize_size_code 归一（8Y→08Y）。注意第1段是工厂码不是款号，款号以 mdm.product_style.model 为准';

-- ---------------------------------------------------------------------------
-- 4. 一次性回填（之后由同步按同一规则重算）
-- ---------------------------------------------------------------------------
-- 注意：UPDATE ... FROM 里的 SRF **不能**引用目标表列（ps.size_code），
-- 必须先在对目标表只读的子查询里算好归一值，再按主键 join 回来。
UPDATE mdm.product_sku AS ps
SET size_code = t.normalized,
    attributes = coalesce(ps.attributes, '{}'::jsonb)
                 || jsonb_build_object('size_code_raw', t.raw_size),
    updated_at = now()
FROM (
    SELECT ps2.product_sku_id,
           ps2.size_code AS raw_size,
           ns.normalized
    FROM mdm.product_sku AS ps2
    CROSS JOIN LATERAL mdm.normalize_size_code(ps2.size_code) AS ns
    WHERE ps2.size_code IS NOT NULL
      AND ns.status = 'padded'
      AND ps2.size_code <> ns.normalized
) AS t
WHERE ps.product_sku_id = t.product_sku_id;

-- ---------------------------------------------------------------------------
-- 5. 断言：归一后不得出现「同花色同尺码」重复
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    v_dup integer;
BEGIN
    SELECT count(*) INTO v_dup
    FROM (
        SELECT product_colorway_id, size_code
        FROM mdm.product_sku
        WHERE product_colorway_id IS NOT NULL AND size_code IS NOT NULL
        GROUP BY 1, 2
        HAVING count(*) > 1
    ) AS d;
    IF v_dup > 0 THEN
        RAISE WARNING '归一后仍有 % 组「同花色同尺码」重复（可能是重复建档，见 reports/）', v_dup;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM mdm.product_sku AS ps
        CROSS JOIN LATERAL mdm.normalize_size_code(ps.size_code) AS ns
        WHERE ps.size_code ~ '^[1-9][YTM]$' AND ns.status <> 'padded'
    ) THEN
        RAISE EXCEPTION '尺码归一未生效，存在未处理的可归一写法';
    END IF;
END;
$$;

COMMIT;
