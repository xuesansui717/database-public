-- ODS 血缘指针解耦：去掉 DWD/DWS/MDM 对 ods.source_api_raw 的外键（2026-11-12）
--
-- 为什么做（实测，2026-11-12）：
--   * ODS 38 GB 是库容量的唯一大头，但 082 的保留策略几乎清不动：过期 sales_daily
--     142.7 万行只删掉 9,675 条、local_inventory 79 万行删 0 条；
--   * 根因是 50 个指向 `ods.source_api_raw` 的外键全是 `NO ACTION`，而 DWD/DWS 的
--     永久事实把 ODS 钉住了（抽样：fba_order_item 100%、local_inventory 100%、
--     fba_return 99.9%、fba_inventory 98.9%、sales_daily 86.4%、ad_product_daily 80.7%）；
--   * 扣掉仍被 STG 当前态引用的行后，解耦当天即可清约 313 万行 / 3.1 GB，
--     此后每月约 5.4 GB 增量随保留期滚动清理。
--
-- 做法（方案 A：**只删约束，保留列与索引**）：
--   * 23 个 DWD/DWS/MDM 外键删除；`raw_id` 列、084 建的全部索引保持不动；
--   * STG 的 27 个外键**保留**——STG 是暂存层，写入时校验完整性有价值；
--   * `meta.ods_raw_still_referenced()` 同步收窄为只看 STG（否则清理仍会被拦）。
--
-- 语义变化（必须知道）：
--   * DWD/DWS 的事实行不删除、不改值，`raw_id` 变成**允许悬空**的审计指针：
--     ODS 行被保留期清理后，该值指向已归档/已删除的行。查询请用 LEFT JOIN，
--     不要用 INNER JOIN（会静默丢行）。
--   * `fact_inventory_balance_change.previous_raw_id / current_raw_id` 同样允许悬空
--     —— 与 082 设计说明「该列本就允许悬挂」保持一致（此前实际挂了外键）。
--   * `mdm.channel_listing_owner_assignment.raw_id` 允许悬空；它是"谁在哪次观察里
--     被看到"的审计指针，owner 关系本身仍在表里，不受影响。
--
-- 已知的可重放性损失（一次性回填类任务，已完成，不再重跑）：
--   `sync_lingxing_people.py --backfill-owner-history` 会全量扫 `resource_code='listing'`
--   的历史 raw 推导负责人观察序列。ODS 中超过 60 天的 listing raw 被清理后，
--   该回填无法再推导**清理窗口之前**的历史（关系已落 `mdm.channel_listing_owner_assignment`，
--   数据本身不丢，只是不能重算）。日常增量路径用 `LEFT JOIN`，不受影响。
--   如果将来确实需要重算更早历史，只能从领星重新拉 listing 快照。
BEGIN;

-- 1) 删除 DWD/DWS/MDM 侧 23 个外键（列与索引保留）
ALTER TABLE dwd.dim_lingxing_supplier                 DROP CONSTRAINT IF EXISTS dim_lingxing_supplier_raw_id_fkey;
ALTER TABLE dwd.fact_ad_campaign_daily                DROP CONSTRAINT IF EXISTS fact_ad_campaign_daily_raw_id_fkey;
ALTER TABLE dwd.fact_ad_product_daily                 DROP CONSTRAINT IF EXISTS fact_ad_product_daily_raw_id_fkey;
ALTER TABLE dwd.fact_customer_experience_snapshot     DROP CONSTRAINT IF EXISTS fact_customer_experience_snapshot_raw_id_fkey;
ALTER TABLE dwd.fact_fba_inventory_current            DROP CONSTRAINT IF EXISTS fact_fba_inventory_current_raw_id_fkey;
ALTER TABLE dwd.fact_fba_shipment                     DROP CONSTRAINT IF EXISTS fact_fba_shipment_raw_id_fkey;
ALTER TABLE dwd.fact_inbound_order                    DROP CONSTRAINT IF EXISTS fact_inbound_order_raw_id_fkey;
ALTER TABLE dwd.fact_inventory_balance_change         DROP CONSTRAINT IF EXISTS fact_inventory_balance_change_current_raw_id_fkey;
ALTER TABLE dwd.fact_inventory_balance_change         DROP CONSTRAINT IF EXISTS fact_inventory_balance_change_previous_raw_id_fkey;
ALTER TABLE dwd.fact_lingxing_inbound_shipment        DROP CONSTRAINT IF EXISTS fact_lingxing_inbound_shipment_raw_id_fkey;
ALTER TABLE dwd.fact_local_inventory_current          DROP CONSTRAINT IF EXISTS fact_local_inventory_current_raw_id_fkey;
ALTER TABLE dwd.fact_logistics_shipment               DROP CONSTRAINT IF EXISTS fact_logistics_shipment_raw_id_fkey;
ALTER TABLE dwd.fact_logistics_tracking_event         DROP CONSTRAINT IF EXISTS fact_logistics_tracking_event_raw_id_fkey;
ALTER TABLE dwd.fact_product_review                   DROP CONSTRAINT IF EXISTS fact_product_review_raw_id_fkey;
ALTER TABLE dwd.fact_purchase_order                   DROP CONSTRAINT IF EXISTS fact_purchase_order_raw_id_fkey;
ALTER TABLE dwd.fact_purchase_plan                    DROP CONSTRAINT IF EXISTS fact_purchase_plan_raw_id_fkey;
ALTER TABLE dwd.fact_purchase_qc                      DROP CONSTRAINT IF EXISTS fact_purchase_qc_raw_id_fkey;
ALTER TABLE dwd.fact_purchase_receipt                 DROP CONSTRAINT IF EXISTS fact_purchase_receipt_raw_id_fkey;
ALTER TABLE dwd.fact_purchase_return_order            DROP CONSTRAINT IF EXISTS fact_purchase_return_order_raw_id_fkey;
ALTER TABLE dwd.fact_return_event                     DROP CONSTRAINT IF EXISTS fact_return_event_raw_id_fkey;
ALTER TABLE dwd.fact_sales_order_item                 DROP CONSTRAINT IF EXISTS fact_sales_order_item_raw_id_fkey;
ALTER TABLE dws.msku_sales_daily                      DROP CONSTRAINT IF EXISTS msku_sales_daily_raw_id_fkey;
ALTER TABLE mdm.channel_listing_owner_assignment      DROP CONSTRAINT IF EXISTS channel_listing_owner_assignment_raw_id_fkey;

-- 2) 清理守卫收窄为只看 STG：DWD/DWS 的引用不再阻止 ODS 过期行被删
CREATE OR REPLACE FUNCTION meta.ods_raw_still_referenced(p_raw_id bigint)
RETURNS boolean
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
    SELECT EXISTS (SELECT 1 FROM stg.lingxing_store s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_spu s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_product s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_listing s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.logistics_shipment s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_sales_daily s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_sales_traffic_parent s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_shipment s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_account s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_order_item s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_return s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_product_review s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_voice_of_buyer s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_local_inventory_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_fba_inventory_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_account_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_campaign_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_group_current s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_campaign_daily s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_ad_product_daily s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_plan s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_order s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_receipt s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_qc s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_purchase_return s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_inbound_order s WHERE s.raw_id = p_raw_id)
        OR EXISTS (SELECT 1 FROM stg.lingxing_inbound_shipment s WHERE s.raw_id = p_raw_id);
$$;

COMMENT ON FUNCTION meta.ods_raw_still_referenced(bigint) IS
    'ODS 清理守卫：只检查 STG（27 张表）是否仍引用该 raw。DWD/DWS/MDM 的 raw_id 自 099 起允许悬空，不再阻止清理';

-- 3) 给主要血缘列加注释，避免以后有人当外键用
COMMENT ON COLUMN dwd.fact_sales_order_item.raw_id IS
    'ODS 原始响应指针（审计用）；ODS 超过保留期后被清理，此值可能悬空，查询请用 LEFT JOIN';
COMMENT ON COLUMN dwd.fact_return_event.raw_id IS
    'ODS 原始响应指针（审计用）；可能悬空，查询请用 LEFT JOIN';
COMMENT ON COLUMN dwd.fact_ad_product_daily.raw_id IS
    'ODS 原始响应指针（审计用）；可能悬空，查询请用 LEFT JOIN';
COMMENT ON COLUMN dwd.fact_inventory_balance_change.previous_raw_id IS
    '上一次观察的 ODS 指针；允许悬空（082 设计约定）';
COMMENT ON COLUMN dwd.fact_inventory_balance_change.current_raw_id IS
    '本次观察的 ODS 指针；允许悬空（082 设计约定）';
COMMENT ON COLUMN dws.msku_sales_daily.raw_id IS
    'ODS 原始响应指针（审计用）；可能悬空，查询请用 LEFT JOIN';
COMMENT ON COLUMN mdm.channel_listing_owner_assignment.raw_id IS
    '产生该观察的 listing ODS 指针；可能悬空，owner 关系本身以本表为准';

-- 4) 断言：DWD/DWS/MDM 侧不得再有指向 ODS 的外键，STG 侧 27 个必须都在
DO $$
DECLARE
    v_non_stg integer;
    v_stg integer;
BEGIN
    SELECT count(*) INTO v_non_stg
      FROM pg_constraint con
      JOIN pg_class c ON c.oid = con.conrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE con.contype = 'f' AND con.confrelid = 'ods.source_api_raw'::regclass
       AND n.nspname IN ('dwd', 'dws', 'mdm');
    IF v_non_stg <> 0 THEN
        RAISE EXCEPTION '仍有 % 个 DWD/DWS/MDM 外键指向 ODS，解耦未完成', v_non_stg;
    END IF;

    SELECT count(*) INTO v_stg
      FROM pg_constraint con
      JOIN pg_class c ON c.oid = con.conrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE con.contype = 'f' AND con.confrelid = 'ods.source_api_raw'::regclass
       AND n.nspname = 'stg';
    IF v_stg <> 27 THEN
        RAISE EXCEPTION 'STG 侧外键数量异常: 期望 27，实际 %', v_stg;
    END IF;
END;
$$;

COMMIT;
