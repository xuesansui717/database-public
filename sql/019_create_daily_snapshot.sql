-- 019_create_daily_snapshot.sql
-- 创建每日快照表：记录 Listing 的销量、库存、排名等指标的历史变化
-- 目的：形成时间序列数据，支持趋势分析

BEGIN;

-- ============================================================================
-- 1. 创建每日快照表
-- ============================================================================

CREATE TABLE IF NOT EXISTS dws.listing_daily_snapshot (
    -- 主键：日期 + Listing
    snapshot_date DATE NOT NULL,
    channel_listing_id BIGINT NOT NULL,

    -- 关联信息（冗余存储，方便查询）
    store_id BIGINT NOT NULL,
    store_name TEXT,
    msku TEXT NOT NULL,
    asin TEXT,
    sku TEXT,

    -- 销量指标
    sales_7d_qty INTEGER,
    sales_7d_amount NUMERIC(12,2),
    sales_14d_qty INTEGER,
    sales_14d_amount NUMERIC(12,2),
    sales_30d_qty INTEGER,
    sales_30d_amount NUMERIC(12,2),

    -- 库存指标
    fba_available_qty INTEGER,
    fba_reserved_qty INTEGER,
    fba_unsellable_qty INTEGER,
    fba_inbound_qty INTEGER,

    -- 价格指标
    current_price NUMERIC(12,2),
    listing_price NUMERIC(12,2),
    landed_price NUMERIC(12,2),
    currency_code TEXT,

    -- 排名和评价
    best_seller_rank INTEGER,
    review_count INTEGER,
    rating_score NUMERIC(3,1),

    -- 状态
    listing_status TEXT,
    fulfillment_type TEXT,

    -- 元数据
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),

    PRIMARY KEY (snapshot_date, channel_listing_id)
);

-- 添加索引
CREATE INDEX IF NOT EXISTS idx_snapshot_date ON dws.listing_daily_snapshot(snapshot_date);
CREATE INDEX IF NOT EXISTS idx_snapshot_sku ON dws.listing_daily_snapshot(sku);
CREATE INDEX IF NOT EXISTS idx_snapshot_msku ON dws.listing_daily_snapshot(msku);
CREATE INDEX IF NOT EXISTS idx_snapshot_store ON dws.listing_daily_snapshot(store_id);

COMMENT ON TABLE dws.listing_daily_snapshot IS '每日 Listing 快照：记录销量、库存、排名、价格等指标的历史变化';
COMMENT ON COLUMN dws.listing_daily_snapshot.snapshot_date IS '快照日期';
COMMENT ON COLUMN dws.listing_daily_snapshot.sales_30d_qty IS '30天销量（快照时点）';
COMMENT ON COLUMN dws.listing_daily_snapshot.fba_available_qty IS '可售库存（快照时点）';

-- ============================================================================
-- 2. 创建趋势分析视图
-- ============================================================================

-- 2.1 销量趋势视图
CREATE OR REPLACE VIEW ads_cn."销量趋势" AS
SELECT
    snapshot_date AS "日期",
    store_name AS "店铺",
    sku AS "SKU",
    msku AS "MSKU",
    sales_7d_qty AS "7天销量",
    sales_30d_qty AS "30天销量",
    sales_30d_amount AS "30天销售额",
    fba_available_qty AS "可售库存",
    current_price AS "当前售价",
    best_seller_rank AS "类目排名"
FROM dws.listing_daily_snapshot
ORDER BY snapshot_date DESC, sales_30d_amount DESC NULLS LAST;

COMMENT ON VIEW ads_cn."销量趋势" IS '每日销量、库存、排名趋势数据';

-- 2.2 库存变化视图（对比昨天）
CREATE OR REPLACE VIEW ads_cn."库存变化" AS
WITH latest AS (
    SELECT DISTINCT ON (channel_listing_id)
        channel_listing_id,
        snapshot_date,
        store_name,
        sku,
        msku,
        fba_available_qty,
        sales_30d_qty
    FROM dws.listing_daily_snapshot
    ORDER BY channel_listing_id, snapshot_date DESC
),
previous AS (
    SELECT DISTINCT ON (channel_listing_id)
        channel_listing_id,
        fba_available_qty as prev_qty
    FROM dws.listing_daily_snapshot
    WHERE snapshot_date < (SELECT MAX(snapshot_date) FROM dws.listing_daily_snapshot)
    ORDER BY channel_listing_id, snapshot_date DESC
)
SELECT
    l.snapshot_date AS "日期",
    l.store_name AS "店铺",
    l.sku AS "SKU",
    l.msku AS "MSKU",
    l.fba_available_qty AS "当前库存",
    p.prev_qty AS "前次库存",
    (l.fba_available_qty - COALESCE(p.prev_qty, 0)) AS "库存变化",
    l.sales_30d_qty AS "30天销量",
    CASE
        WHEN l.sales_30d_qty > 0
        THEN ROUND(l.fba_available_qty::NUMERIC / l.sales_30d_qty * 30, 1)
        ELSE NULL
    END AS "可售天数"
FROM latest l
LEFT JOIN previous p ON p.channel_listing_id = l.channel_listing_id
WHERE l.fba_available_qty IS NOT NULL
ORDER BY "可售天数" NULLS LAST;

COMMENT ON VIEW ads_cn."库存变化" IS '库存变化对比，含可售天数预警';

-- 2.3 断货预警视图
CREATE OR REPLACE VIEW ads_cn."断货预警" AS
SELECT DISTINCT ON (channel_listing_id)
    snapshot_date AS "日期",
    store_name AS "店铺",
    sku AS "SKU",
    msku AS "MSKU",
    fba_available_qty AS "可售库存",
    sales_30d_qty AS "30天销量",
    ROUND(fba_available_qty::NUMERIC / NULLIF(sales_30d_qty, 0) * 30, 1) AS "可售天数",
    CASE
        WHEN fba_available_qty = 0 THEN '已断货'
        WHEN fba_available_qty::NUMERIC / NULLIF(sales_30d_qty, 0) * 30 < 7 THEN '紧急'
        WHEN fba_available_qty::NUMERIC / NULLIF(sales_30d_qty, 0) * 30 < 15 THEN '警告'
        WHEN fba_available_qty::NUMERIC / NULLIF(sales_30d_qty, 0) * 30 < 30 THEN '关注'
        ELSE '正常'
    END AS "预警级别"
FROM dws.listing_daily_snapshot
WHERE sales_30d_qty > 0
ORDER BY channel_listing_id, snapshot_date DESC;

COMMENT ON VIEW ads_cn."断货预警" IS '基于销售速度的断货预警';

COMMIT;
