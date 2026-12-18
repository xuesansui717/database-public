-- 122_merge_colorway_by_style_color.sql
--
-- 背景（2026-11-18 花色编码规范，第二批）
--   业务确认：花色编码必须是 `款号-色号`；识别码的色号可信。
--   实测全库按 (已归位款号, 识别码色号) 分组，**681 组对应多个花色**，
--   涉及 1,567 个花色、5,777 个 SKU：
--
--     YSS003-01 → YSS003-01(6 SKU) + 20-YSS003-01(4 SKU)   ← 同一颜色的两种写法
--
--   其中 504 组的目标编码 `款号-色号` 已存在（直接合并），
--   177 组不存在（先把组内 SKU 最多的花色改名为目标编码，再合并）。
--
-- 本迁移提供 `mdm.merge_colorways_by_style_color()`：
--   1. 每组选主花色：目标编码已存在则用它，否则把 SKU 最多的花色改名为 `款号-色号`；
--   2. 其余花色的 SKU 改挂到主花色；
--   3. `mdm.entity_xref` 里指向被并花色的 SPU 映射改指主花色
--      （SKU 的花色靠 SPU→colorway 的 xref 推导，不改 xref 下一班同步会重建回来）；
--   4. 同步改写 `product_sku.attributes.legacy_colorway_code`；
--   5. 删除被并的花色行。
--
-- 安全前提（已实测）：
--   * `mdm.product_colorway` 只有 `mdm.product_sku.product_colorway_id` 一个外键；
--   * Parent ASIN 存在 `mdm.channel_listing.parent_asin`，不依赖 colorway_code；
--   * 合并后同一花色下可能出现「同尺码多 SKU」，那是不同 ASIN 的同色不同批次，
--     属业务真实状态，不视为重复（与 119 的 colorway_conflict 判定一致）。
--
-- 默认不执行数据变更；由 `scripts/merge_colorway_by_style_color.py --execute` 调用。

BEGIN;

CREATE OR REPLACE FUNCTION mdm.merge_colorways_by_style_color()
RETURNS TABLE (groups_merged integer, sku_moved integer, colorway_deleted integer, renamed integer)
LANGUAGE plpgsql
AS $$
DECLARE
    rec record;
    v_target_id bigint;
    v_target_code text;
    v_moved integer := 0;
    v_deleted integer := 0;
    v_renamed integer := 0;
    v_groups integer := 0;
    v_rows integer;
    v_skus integer;
    v_code text;
BEGIN
    FOR rec IN
        SELECT st.canonical_style_code AS style_code, s.color_code,
               string_agg(DISTINCT cw.colorway_code, ',' ORDER BY cw.colorway_code) AS codes
        FROM mdm.product_sku AS s
        JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
        JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = s.product_colorway_id
        WHERE s.color_code IS NOT NULL
        GROUP BY 1, 2
        HAVING count(DISTINCT cw.colorway_code) > 1
        ORDER BY 1, 2
    LOOP
        v_target_code := rec.style_code || '-' || rec.color_code;

        -- 目标：编码已存在的那个花色
        SELECT c.product_colorway_id INTO v_target_id
        FROM mdm.product_colorway AS c WHERE c.colorway_code = v_target_code;

        IF v_target_id IS NULL THEN
            -- 目标编码不存在：把本组 SKU 最多的花色改名成目标编码
            SELECT s.product_colorway_id, count(*) AS n
            INTO v_target_id, v_skus
            FROM mdm.product_sku AS s
            JOIN mdm.product_style AS st ON st.product_style_id = s.product_style_id
            JOIN mdm.product_colorway AS cw ON cw.product_colorway_id = s.product_colorway_id
            WHERE st.canonical_style_code = rec.style_code
              AND s.color_code = rec.color_code
            GROUP BY s.product_colorway_id
            ORDER BY n DESC, s.product_colorway_id
            LIMIT 1;

            IF v_target_id IS NULL THEN
                CONTINUE;
            END IF;
            UPDATE mdm.product_colorway
            SET colorway_code = v_target_code, updated_at = now()
            WHERE product_colorway_id = v_target_id;
            v_renamed := v_renamed + 1;
        END IF;

        -- 同组其余花色：搬 SKU → 改 xref → 删行
        FOR v_code IN
            SELECT cw2.colorway_code
            FROM mdm.product_colorway AS cw2
            WHERE cw2.colorway_code = ANY (string_to_array(rec.codes, ','))
              AND cw2.colorway_code <> v_target_code
        LOOP
            SELECT count(*) INTO v_skus
            FROM mdm.product_sku AS s
            JOIN mdm.product_colorway AS cw3 ON cw3.product_colorway_id = s.product_colorway_id
            WHERE cw3.colorway_code = v_code;

            UPDATE mdm.product_sku AS s
            SET product_colorway_id = v_target_id, updated_at = now()
            FROM mdm.product_colorway AS cw4
            WHERE cw4.product_colorway_id = s.product_colorway_id
              AND cw4.colorway_code = v_code;
            GET DIAGNOSTICS v_rows = ROW_COUNT;
            v_moved := v_moved + v_rows;

            -- SPU → colorway 的映射改指主花色，否则下轮同步会按 xref 重建被删花色
            UPDATE mdm.entity_xref AS x
            SET entity_id = v_target_id, updated_at = now()
            FROM mdm.product_colorway AS cw5
            WHERE cw5.colorway_code = v_code
              AND x.entity_type = 'product_colorway'
              AND x.entity_id = cw5.product_colorway_id;

            -- 业务表优先读 legacy_colorway_code，一并改写
            UPDATE mdm.product_sku AS s
            SET attributes = s.attributes || jsonb_build_object('legacy_colorway_code', v_target_code),
                updated_at = now()
            WHERE s.product_colorway_id = v_target_id
              AND s.attributes ->> 'legacy_colorway_code' = v_code;

            DELETE FROM mdm.product_colorway AS cw6 WHERE cw6.colorway_code = v_code;
            v_deleted := v_deleted + 1;
        END LOOP;

        v_groups := v_groups + 1;
    END LOOP;

    RETURN QUERY SELECT v_groups, v_moved, v_deleted, v_renamed;
END;
$$;

COMMENT ON FUNCTION mdm.merge_colorways_by_style_color() IS
    '按 (款号,识别码色号) 合并多写法花色：SKU 改挂主花色 + entity_xref 改指 + 删被并行。合并后编码统一为 款号-色号';

COMMIT;
