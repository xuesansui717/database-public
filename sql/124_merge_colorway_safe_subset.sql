-- 124_merge_colorway_safe_subset.sql
--
-- 122 的合并条件只看 `(款号, 色号)`，实测会误合并 137 组：
--   色号的作用域是**工厂码**，同一款由多个工厂生产时各自从 01 编号，
--   于是「同款同色号」可能对应**不同颜色**：
--     EQ5001-08 → EQ5001-BlueMermaid(工厂码 GZD04) / EQ5001-Purple(工厂码 EQ5001)
--   合并这两条会把两个颜色并成一个花色，必须避免。
--
-- 修正：分组键改为 `(款号, 工厂码, 色号)`，三者相同才视为同一颜色的不同写法。
--   实测 681 组中：544 组工厂码相同（可合并） / 137 组工厂码不同（不动）。
--
-- 另外 122 逐组循环在 681 组上偏慢（预演约数分钟），本次收紧为单次集合操作：
--   先把「组内 SKU 最多的花色」算出来，再批量改挂、批量删除，避免 681 次往返。

BEGIN;

CREATE OR REPLACE FUNCTION mdm.merge_colorways_by_style_color()
RETURNS TABLE (groups_merged integer, sku_moved integer, colorway_deleted integer, renamed integer)
LANGUAGE plpgsql
AS $$
DECLARE
    v_groups integer;
    v_moved integer := 0;
    v_deleted integer := 0;
    v_renamed integer := 0;
    v_rows integer;
BEGIN
    -- 分组键：(款号, 工厂码, 色号)。工厂码来自识别码第 1 段（mdm.parse_sku_identifier）。
    CREATE TEMP TABLE _cw_group ON COMMIT DROP AS
    WITH sku AS (
        SELECT s.product_sku_id,
               s.product_colorway_id,
               st.canonical_style_code AS style_code,
               s.color_code,
               x.style_code AS factory_code
        FROM mdm.product_sku AS s
        JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
        CROSS JOIN LATERAL mdm.parse_sku_identifier(s.sku_identifier) AS x
        WHERE s.color_code IS NOT NULL
          AND s.product_colorway_id IS NOT NULL
          AND x.style_code IS NOT NULL
    ),
    -- 只在「该款该色全库仅一个工厂码」时规范化编码为 `款号-色号`；
    -- 多工厂码的组目标编码会互相撞车，留给业务定义命名规则
    single_factory AS (
        SELECT style_code, color_code
        FROM sku
        GROUP BY 1, 2
        HAVING count(DISTINCT factory_code) = 1
    ),
    grp AS (
        SELECT sk.style_code, sk.factory_code, sk.color_code,
               array_agg(DISTINCT sk.product_colorway_id) AS cw_ids,
               count(DISTINCT sk.product_colorway_id) AS cw_n
        FROM sku AS sk
        JOIN single_factory AS sf
          ON sf.style_code = sk.style_code AND sf.color_code = sk.color_code
        GROUP BY 1, 2, 3
        HAVING count(DISTINCT sk.product_colorway_id) > 1
    )
    SELECT g.style_code, g.factory_code, g.color_code, g.cw_ids,
           -- 目标：优先取编码正好是 `款号-色号` 的那个花色，否则取 SKU 最多的
           COALESCE(
               (SELECT c.product_colorway_id FROM mdm.product_colorway AS c
                WHERE c.product_colorway_id = ANY (g.cw_ids)
                  AND c.colorway_code = g.style_code || '-' || g.color_code),
               (SELECT s2.product_colorway_id
                FROM sku s2
                WHERE s2.style_code = g.style_code
                  AND s2.factory_code = g.factory_code
                  AND s2.color_code = g.color_code
                GROUP BY s2.product_colorway_id
                ORDER BY count(*) DESC, s2.product_colorway_id
                LIMIT 1)
           ) AS target_id
    FROM grp AS g;

    SELECT count(*) INTO v_groups FROM _cw_group WHERE target_id IS NOT NULL;

    -- 目标编码若不是 `款号-色号` 且该编码未被占用，则改名
    UPDATE mdm.product_colorway AS c
    SET colorway_code = g.style_code || '-' || g.color_code,
        updated_at = now()
    FROM _cw_group AS g
    WHERE c.product_colorway_id = g.target_id
      AND c.colorway_code <> g.style_code || '-' || g.color_code
      AND NOT EXISTS (
          SELECT 1 FROM mdm.product_colorway AS x
          WHERE x.colorway_code = g.style_code || '-' || g.color_code
            AND x.colorway_code <> c.colorway_code
      );
    GET DIAGNOSTICS v_renamed = ROW_COUNT;

    -- 同组其余花色：SKU 改挂到目标
    WITH moved AS (
        UPDATE mdm.product_sku AS s
        SET product_colorway_id = g.target_id, updated_at = now()
        FROM _cw_group AS g
        WHERE s.product_colorway_id = ANY (g.cw_ids)
          AND s.product_colorway_id <> g.target_id
        RETURNING s.product_colorway_id AS old_cw
    )
    SELECT count(*) INTO v_moved FROM moved;

    -- SPU → colorway 的映射改指目标（否则下一轮同步按 xref 重建被删花色）
    UPDATE mdm.entity_xref AS x
    SET entity_id = g.target_id, updated_at = now()
    FROM _cw_group AS g
    WHERE x.entity_type = 'product_colorway'
      AND x.entity_id = ANY (g.cw_ids)
      AND x.entity_id <> g.target_id;

    -- 业务表优先读 legacy_colorway_code，一并改写
    UPDATE mdm.product_sku AS s
    SET attributes = s.attributes || jsonb_build_object(
            'legacy_colorway_code', g.style_code || '-' || g.color_code),
        updated_at = now()
    FROM _cw_group AS g
    WHERE s.product_colorway_id = g.target_id
      AND s.attributes ->> 'legacy_colorway_code' = ANY (
          SELECT c.colorway_code FROM mdm.product_colorway AS c
          WHERE c.product_colorway_id = ANY (g.cw_ids)
            AND c.product_colorway_id <> g.target_id
      );

    -- 删除被并花色（此时已无 SKU 引用）
    WITH del AS (
        DELETE FROM mdm.product_colorway AS c
        USING _cw_group AS g
        WHERE c.product_colorway_id = ANY (g.cw_ids)
          AND c.product_colorway_id <> g.target_id
        RETURNING c.product_colorway_id
    )
    SELECT count(*) INTO v_deleted FROM del;

    RETURN QUERY SELECT v_groups, v_moved, v_deleted, v_renamed;
END;
$$;

COMMENT ON FUNCTION mdm.merge_colorways_by_style_color() IS
    '按 (款号,工厂码,色号) 合并多写法花色：SKU 改挂主花色 + entity_xref 改指 + 删被并行。工厂码是色号的作用域，缺它会把不同颜色误并';

COMMIT;
