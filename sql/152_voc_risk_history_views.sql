-- 152_voc_risk_history_views.sql
--
-- 事项 #207：买家之声每日历史视图（2026-12-16）。
--
-- 背景：036 定义的 ads.voc_risk_monitor / ads_cn."买家之声风险清单" 写死
-- `max(snapshot_date)`，只暴露最新一天；但 dwd.fact_customer_experience_snapshot
-- （及 dws.msku_voc_daily）本来就保留全部 snapshot_date 的每日全量快照。
-- 本迁移只新增“不取 max”的历史出口，字段与口径逐列复用 036 的映射：
--   * 粒度：snapshot_date + 店铺 + MSKU（+ ASIN / FNSKU），保留全部每日快照；
--   * 比率字段仍按 0~1 保存，中文视图乘 100 展示为「_百分比」；
--   * 现有 ads.voc_risk_monitor / ads_cn."买家之声风险清单" 定义保持不变
--     （ads.return_owner_worklist 等下游零影响）。
--
-- 历史保留：dwd.fact_customer_experience_snapshot 不在任何自动清理配置里
-- （meta.ods_resource_retention 只管 ODS 原始层 voice_of_buyer 400 天；
-- meta.stg_resource_retention 只列 7 张 STG 叶子表），因此这里的每日历史
-- 目前长期保留。若将来为 DWD 快照定义保留期，需同步更新本视图说明。
--
-- 索引：事实表已有 idx_customer_experience_snapshot_risk
-- (snapshot_date DESC, pcx_health_text, return_badge) 及 listing/product 维度索引，
-- 按 snapshot_date 范围筛选可直接走索引；本迁移不改现有表结构、不动数据。
--
-- 回滚：
--   DROP VIEW IF EXISTS ads_cn."买家之声历史";
--   DROP VIEW IF EXISTS ads.voc_risk_history;
--
-- 执行：管理员账号在 company_data 执行（data_platform.py migrate 152）。

BEGIN;

CREATE OR REPLACE VIEW ads.voc_risk_history AS
WITH owner AS (
    SELECT
        a.channel_listing_id,
        string_agg(DISTINCT e.full_name, ', ' ORDER BY e.full_name)
            AS current_operator
    FROM mdm.channel_listing_owner_assignment AS a
    JOIN mdm.employee AS e ON e.employee_id = a.employee_id
    WHERE a.role_code = 'operator' AND a.is_current
    GROUP BY a.channel_listing_id
)
SELECT
    v.snapshot_date,
    v.store_id,
    COALESCE(s.store_name, v.source_store_name) AS store_name,
    COALESCE(s.country_name, v.source_country) AS country_name,
    o.current_operator,
    v.channel_listing_id,
    v.product_sku_id,
    v.msku,
    COALESCE(ps.business_sku, v.local_sku) AS sku,
    ps.sku_name,
    pst.style_code,
    cw.colorway_code,
    ps.color_code,
    ps.size_code,
    v.asin,
    v.fnsku,
    v.fulfillment_channel,
    v.ncx_rate,
    v.ncx_count,
    v.order_count,
    v.most_common_return_reason_bucket,
    v.pcx_health_text,
    v.return_badge,
    v.return_rate,
    v.star_rating,
    v.event_date,
    v.last_action_date,
    v.listing_exists,
    CASE
        WHEN v.pcx_health_text = '极差' OR v.return_badge = 'Yes'
            THEN 'critical'
        WHEN v.pcx_health_text = '不合格' OR v.return_badge = 'At_Risk'
            THEN 'high'
        WHEN v.pcx_health_text = '一般' THEN 'medium'
        ELSE 'normal'
    END AS risk_level,
    (v.store_id IS NOT NULL) AS store_mapped,
    (v.channel_listing_id IS NOT NULL) AS listing_mapped,
    (v.product_sku_id IS NOT NULL) AS sku_mapped,
    v.sync_run_id,
    v.updated_at AS synced_at
FROM dws.msku_voc_daily AS v
LEFT JOIN mdm.store AS s ON s.store_id = v.store_id
LEFT JOIN mdm.channel_listing AS cl
  ON cl.channel_listing_id = v.channel_listing_id
LEFT JOIN mdm.product_sku AS ps ON ps.product_sku_id = v.product_sku_id
LEFT JOIN mdm.product_style AS pst
  ON pst.product_style_id = ps.product_style_id
LEFT JOIN mdm.product_colorway AS cw
  ON cw.product_colorway_id = ps.product_colorway_id
LEFT JOIN owner AS o ON o.channel_listing_id = v.channel_listing_id;

COMMENT ON VIEW ads.voc_risk_history IS
    '买家之声/NCX 每日历史快照（全部 snapshot_date，不取最新一天）；粒度=快照日期+店铺+MSKU(+ASIN/FNSKU)，'
    '字段与风险等级口径同 ads.voc_risk_monitor；比率按 0~1 保存，保留不满意订单数/订单总数避免小样本误导';

COMMENT ON COLUMN ads.voc_risk_history.snapshot_date IS
    '快照日期（领星接口无日期过滤，每日全量分页形成当日快照；可按范围筛选回看任意一天）';

CREATE OR REPLACE VIEW ads_cn."买家之声历史" AS
SELECT
    snapshot_date AS "快照日期",
    current_operator AS "当前运营负责人",
    store_name AS "店铺名称",
    country_name AS "国家",
    msku AS "MSKU",
    sku AS "SKU",
    sku_name AS "商品名称",
    style_code AS "款号Model",
    colorway_code AS "SPU花色",
    size_code AS "尺码码",
    asin AS "ASIN",
    fnsku AS "FNSKU",
    pcx_health_text AS "满意度状况",
    ncx_rate * 100 AS "不满意率_百分比",
    ncx_count AS "不满意订单数",
    order_count AS "订单总数",
    most_common_return_reason_bucket AS "主要退货原因",
    return_badge AS "退货标记",
    return_rate * 100 AS "退货率_百分比",
    star_rating AS "星级评分",
    event_date AS "来源更新日期",
    listing_exists AS "Listing仍存在",
    risk_level AS "风险等级",
    listing_mapped AS "已关联Listing",
    sku_mapped AS "已关联SKU"
FROM ads.voc_risk_history;

COMMENT ON VIEW ads_cn."买家之声历史" IS
    '买家之声/NCX 每日历史快照（中文入口，全部快照日期；看最新一天请用「买家之声风险清单」）；'
    '列与口径同「买家之声风险清单」；当前采集仅覆盖一个店铺，接口未返回不代表没风险';

-- 权限：与 036 及现有 ads.voc_risk_monitor / ads_cn."买家之声风险清单" 的 ACL 对齐。
GRANT SELECT ON ads.voc_risk_history TO ro_metabase, ro_ai, rw_sync;
GRANT SELECT ON ads_cn."买家之声历史" TO ro_metabase, ro_ai, rw_sync;

DO $grant_extra_roles$
DECLARE
    v_role text;
BEGIN
    FOREACH v_role IN ARRAY ARRAY['ro_codex', 'ro_colleague', 'ro_all', 'rw_app']
    LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
            EXECUTE format(
                'GRANT SELECT ON ads.voc_risk_history, ads_cn.%I TO %I',
                '买家之声历史', v_role
            );
        END IF;
    END LOOP;
END
$grant_extra_roles$;

COMMIT;
