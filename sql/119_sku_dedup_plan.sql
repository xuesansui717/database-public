-- 119_sku_dedup_plan.sql
--
-- 背景（2026-11-18 重复数据核查）
--   事实层（dwd 31 张 / dws 6 张 / 业务 4 张）经业务键逐一验证**零重复**；
--   真正的重复只在 `mdm` 维度层：
--     * 80 组识别码重复（`90-` / `DH-` / 无前缀三胞胎）
--     * 104 组同花色同尺码（ASIN 相同，同一商品建了两条）
--     * 16 组同花色同尺码但 **ASIN 不同** —— 那是两个商品被并进同一花色，
--       属花色映射问题，**不合并**（实测 `AN-T101-*` ASIN B09Q8… vs
--       `YZ-YT101-*` ASIN B0CL66…）
--
--   判定依据（可核查，不拍脑袋）：对每组按证据打分，证据一边倒才自动处理。
--   实测 184 个待废弃 SKU 携带 近90天销量 0 / Listing 0 / 库存 0 —— 纯空壳。
--
-- 本迁移只建**方案表**，不改任何业务数据：
--   实际打标记由 `scripts/plan_sku_dedup.py --execute` 完成，方式是在
--   `mdm.product_sku.attributes` 上写 `duplicate_of` / `dedup_at`，
--   **不动 `enabled`、不删行**，可一行 SQL 回滚。
--
-- 为什么不物理删：
--   1. 这些 SKU 仍有 `sku_identifier`/建档审计价值；
--   2. 领星侧仍然存在同名 SKU，物理删会在下一个同步周期被重新插入，
--      造成"删了又回来"的抖动；
--   3. 保留 `duplicate_of` 指针，将来能回答"这条为什么不在报表里"。

BEGIN;

CREATE TABLE IF NOT EXISTS mdm.sku_dedup_plan (
    dup_kind        text NOT NULL,
    dup_key         text NOT NULL,
    confidence      text NOT NULL,
    keep_sku        text NOT NULL,
    drop_sku        text NOT NULL,
    keep_evidence   text,
    drop_evidence   text,
    drop_units_90d  numeric,
    drop_listings   integer,
    drop_stock      numeric,
    planned_at      timestamp with time zone NOT NULL DEFAULT now(),
    executed_at     timestamp with time zone,
    PRIMARY KEY (dup_kind, dup_key, drop_sku),
    CONSTRAINT sku_dedup_plan_not_self CHECK (keep_sku <> drop_sku),
    CONSTRAINT sku_dedup_plan_confidence CHECK (
        confidence IN ('high', 'medium', 'manual', 'colorway_conflict')
    )
);

COMMENT ON TABLE mdm.sku_dedup_plan IS
    'SKU 重复建档去重方案：一行一对（保留SKU + 废弃SKU）。colorway_conflict 表示 ASIN 不同、属花色映射问题，不合并。executed_at 为空表示仅评估未执行';
COMMENT ON COLUMN mdm.sku_dedup_plan.confidence IS
    'high=分差≥100 证据一边倒；medium=30~99 建议执行；manual=<30 需人工；colorway_conflict=不同商品不合并';
COMMENT ON COLUMN mdm.sku_dedup_plan.drop_units_90d IS
    '废弃方在决策时点的近 90 天销量，用于事后核对影响面（实测应为 0）';

CREATE INDEX IF NOT EXISTS idx_sku_dedup_plan_drop
    ON mdm.sku_dedup_plan (drop_sku);
CREATE INDEX IF NOT EXISTS idx_sku_dedup_plan_keep
    ON mdm.sku_dedup_plan (keep_sku);

-- 只授同步账号与全库只读（mdm 层不对 BI/AI 开放）
GRANT SELECT, INSERT, UPDATE ON mdm.sku_dedup_plan TO rw_sync;
GRANT SELECT ON mdm.sku_dedup_plan TO ro_all;

COMMIT;
