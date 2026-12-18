-- 107_product_identifier_canonical.sql
--
-- 背景（2026-11-13 业务方确认）
--   领星【产品管理】里 **识别码（sku_identifier）才是标准编码**：
--       识别码 HZ0171S27-05-16Y
--              ├─ HZ0171S27   款号（= 领星 型号 model）
--              ├─ 05          颜色（必须是 01 这种两位数字）
--              └─ 16Y         尺码
--   `sku` 只是 Listing 配对键（`Listing.local_sku = 产品管理.sku`），历史上带
--   各种前缀（`20-YSS506-06-S`、`DH-YSS516-20-16W`、`90-HS0013S27-01-10Y`），
--   **不能用来解析款号/颜色/尺码**。
--
--   旧实现按 `sku` 解析并套 "2字母+3位数字+季节+年份" 的固定正则，导致
--   `HZ0171S27-05-16Y` 这类 4 位流水号整体漏判：46,224 个 MDM SKU 里
--   color_code 只有 4,091 个、size_code 只有 4,079 个（约 8.9%）。
--
-- 本迁移只动**我们自己的库**，不写回领星：
--   1) `mdm.product_sku` 增加 `sku_identifier`，作为编码解析的权威来源；
--   2) 用识别码回填 color_code / size_code（历史数据一次性修好，之后由同步
--      代码按同一规则产生，不再需要回填）；
--   3) 关闭因"按 SKU 判定"造成的误判异常（识别码其实完全合规）。
--
-- 不做的事（有明确原因）
--   * 不把 `sku_identifier` 设成唯一键：实测 261 组识别码对应多个 SKU
--     （如 `HS0013S27-01-10Y` 同时挂着无前缀、`90-`、`DH-` 三个 SKU）。
--   * 不重建 `product_colorway`：花色码沿用领星 SPU，Parent ASIN 关系不能动。
--   * 不按《尺码对照表》批量开异常：mdm.size_code 只有 43 行，而识别码里出现
--     4,751 种尺码写法（`104-110`、`18M`、`2T`…），开出来全是噪音；
--     尺码字典校验另行治理。

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. 新增 sku_identifier 列（编码解析权威来源）
-- ---------------------------------------------------------------------------
ALTER TABLE mdm.product_sku
    ADD COLUMN IF NOT EXISTS sku_identifier text;

COMMENT ON COLUMN mdm.product_sku.sku_identifier IS
    '产品管理识别码(款号-颜色-尺码),编码解析的权威来源;business_sku 仅作 Listing 配对键';

COMMENT ON COLUMN mdm.product_sku.color_code IS
    '颜色码(取自识别码第2段,统一两位数字;单数字历史值补零)';

CREATE INDEX IF NOT EXISTS idx_product_sku_identifier
    ON mdm.product_sku (sku_identifier);

-- ---------------------------------------------------------------------------
-- 2. 回填识别码（每个 business_sku 取最近修改/最近观察到的一条）
-- ---------------------------------------------------------------------------
WITH src AS (
    SELECT DISTINCT ON (trim(p.sku))
           trim(p.sku) AS business_sku,
           btrim(p.sku_identifier) AS identifier
    FROM stg.lingxing_product AS p
    WHERE NULLIF(trim(p.sku), '') IS NOT NULL
      AND NULLIF(btrim(p.sku_identifier), '') IS NOT NULL
    ORDER BY trim(p.sku),
             p.source_updated_at DESC NULLS LAST,
             p.last_seen_at DESC NULLS LAST,
             p.product_id DESC
)
UPDATE mdm.product_sku AS m
SET sku_identifier = src.identifier,
    updated_at = now()
FROM src
WHERE m.business_sku = src.business_sku
  AND m.sku_identifier IS DISTINCT FROM src.identifier;

-- ---------------------------------------------------------------------------
-- 3. 用识别码回填颜色码/尺码码（只补空值，不覆盖已有正确值）
--    解析规则与 scripts/sync_lingxing_catalog.py 的 SQL 表达式保持一致：
--      第1段 = 款号 / 第2段 = 颜色 / 第3段及之后 = 尺码(保留 104-110 这类连字符尺码)
-- ---------------------------------------------------------------------------
WITH src AS (
    SELECT DISTINCT ON (trim(p.sku))
           trim(p.sku) AS business_sku,
           btrim(p.sku_identifier) AS identifier
    FROM stg.lingxing_product AS p
    WHERE NULLIF(trim(p.sku), '') IS NOT NULL
      AND NULLIF(btrim(p.sku_identifier), '') IS NOT NULL
    ORDER BY trim(p.sku),
             p.source_updated_at DESC NULLS LAST,
             p.last_seen_at DESC NULLS LAST,
             p.product_id DESC
), parsed AS (
    SELECT business_sku,
           CASE WHEN identifier ~ '^[^-]+-[^-]+-.+$'
                THEN split_part(identifier, '-', 2)
           END AS raw_color,
           CASE WHEN identifier ~ '^[^-]+-[^-]+-.+$'
                THEN substring(identifier from '^[^-]+-[^-]+-(.+)$')
           END AS raw_size
    FROM src
)
UPDATE mdm.product_sku AS m
SET color_code = CASE
        WHEN m.color_code IS NULL
             AND parsed.raw_color ~ '^[0-9]{1,2}$'
        THEN lpad(parsed.raw_color, 2, '0')
        ELSE m.color_code
    END,
    size_code = COALESCE(m.size_code, parsed.raw_size),
    updated_at = now()
FROM parsed
WHERE m.business_sku = parsed.business_sku
  AND (
      (m.color_code IS NULL AND parsed.raw_color ~ '^[0-9]{1,2}$')
      OR (m.size_code IS NULL AND parsed.raw_size IS NOT NULL)
  );

-- ---------------------------------------------------------------------------
-- 4. 关闭误判异常：识别码完全合规、却因旧"SKU 正则"被标成不合规的
-- ---------------------------------------------------------------------------
UPDATE meta.data_exception AS e
SET status = 'resolved',
    resolved_at = now(),
    updated_at = now()
WHERE e.exception_code = 'sku_format_invalid'
  AND e.status IN ('open', 'assigned')
  AND EXISTS (
      SELECT 1
      FROM stg.lingxing_product AS p
      WHERE p.source_account_id = e.source_account_id
        AND p.product_id::text = e.source_record_id
        AND btrim(p.sku_identifier) ~ '^[^-]+-[^-]+-.+$'
        AND split_part(btrim(p.sku_identifier), '-', 2) ~ '^[0-9]{1,2}$'
  );

-- 尺码字典异常同样按识别码重判：识别码尺码为空才算问题，尺码写法不在字典里不算。
UPDATE meta.data_exception AS e
SET status = 'resolved',
    resolved_at = now(),
    updated_at = now()
WHERE e.exception_code = 'size_code_unknown'
  AND e.status IN ('open', 'assigned')
  AND EXISTS (
      SELECT 1
      FROM stg.lingxing_product AS p
      WHERE p.source_account_id = e.source_account_id
        AND p.product_id::text = e.source_record_id
        AND btrim(p.sku_identifier) ~ '^[^-]+-[^-]+-.+$'
  );

-- ---------------------------------------------------------------------------
-- 5. 断言：回填确实生效，防止"迁移跑过但字段还是空的"
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    total bigint;
    with_identifier bigint;
    with_color bigint;
    with_size bigint;
BEGIN
    SELECT count(*),
           count(*) FILTER (WHERE NULLIF(btrim(sku_identifier), '') IS NOT NULL),
           count(*) FILTER (WHERE color_code IS NOT NULL),
           count(*) FILTER (WHERE size_code IS NOT NULL)
    INTO total, with_identifier, with_color, with_size
    FROM mdm.product_sku;

    IF total > 0 AND with_identifier::numeric / total < 0.95 THEN
        RAISE EXCEPTION
            '识别码回填不足: %/% (%.1f%%)，低于 95%%',
            with_identifier, total, with_identifier::numeric / total * 100;
    END IF;
    IF total > 0 AND with_color::numeric / total < 0.90 THEN
        RAISE EXCEPTION
            '颜色码回填不足: %/% (%.1f%%)，低于 90%%',
            with_color, total, with_color::numeric / total * 100;
    END IF;
    IF total > 0 AND with_size::numeric / total < 0.90 THEN
        RAISE EXCEPTION
            '尺码码回填不足: %/% (%.1f%%)，低于 90%%',
            with_size, total, with_size::numeric / total * 100;
    END IF;

    RAISE NOTICE
        '识别码回填完成: total=%, identifier=%, color=%, size=%',
        total, with_identifier, with_color, with_size;
END $$;

COMMIT;
