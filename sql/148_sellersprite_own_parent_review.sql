-- 148_sellersprite_own_parent_review.sql
--
-- 卖家精灵补充自家父 ASIN 近期评论（owner 2026-12-15 拍板）。
-- 领星 Review 采集自 2026-10-20 停摆，本链路用卖家精灵 review 工具补近期
-- 文本评论缺口，但边界必须明确：
--   * 只到父 ASIN（Amazon 产品家族聚合），不做子 ASIN / MSKU / 店铺 / 运营归因；
--   * 不可并入领星自家评论事实表 dwd.fact_product_review，必须分开展示；
--   * 接口没有 asin / reviewId，只能用 SHA-256(父ASIN+日期+星级+标题+正文) 去重；
--   * 评论人姓名及个人标识不落库；
--   * 与月报共用 meta.sellersprite_call_log 的 4000 次/月额度（自动最多 3800）。
--
-- 执行：管理员账号（yzyw）在 company_data 执行；本迁移只新增对象和登记任务，
--       不调用卖家精灵接口、不改动既有事实表。
-- 回滚：DROP VIEW ads_cn."父ASIN近期评论";
--       DELETE FROM meta.sync_job WHERE job_code='sellersprite_own_parent_reviews';
--       DELETE FROM meta.source_resource WHERE resource_code='own_parent_review';
--       DROP TABLE stg.sellersprite_own_parent_review;

BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name,
    endpoint, source_key_fields, enabled, settings
)
SELECT ss.source_system_id, 'own_parent_review', '卖家精灵自家父ASIN近期评论',
       'https://mcp.sellersprite.com/mcp',
       ARRAY['marketplace','parent_asin','review_fingerprint']::text[], true,
       '{"transport":"streamable-http","own_parent_reviews_only":true,"parent_asin_only":true}'::jsonb
FROM meta.source_system AS ss
WHERE ss.source_code = 'sellersprite'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    enabled = true,
    settings = EXCLUDED.settings,
    updated_at = now();

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, enabled, settings
)
VALUES (
    'sellersprite', 'sellersprite_own_parent_reviews',
    '卖家精灵自家父ASIN近期评论补充',
    'https://mcp.sellersprite.com/mcp',
    'stg.sellersprite_own_parent_review',
    '每月第3日06:30 Asia/Shanghai', true,
    '{"scope":"own_parent_reviews_only","parent_asin_only":true,"default_days":90,"default_max_parents":40,"default_max_pages_per_parent":10,"monthly_budget":4000,"protected_reserve":200,"do_not_merge_with_lingxing_reviews":true}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    enabled = true,
    settings = EXCLUDED.settings,
    updated_at = now();

CREATE TABLE IF NOT EXISTS stg.sellersprite_own_parent_review (
    marketplace text NOT NULL,
    parent_asin text NOT NULL,
    review_fingerprint text NOT NULL,
    review_date date,
    star integer,
    title text,
    content text,
    variant_labels jsonb NOT NULL DEFAULT '[]'::jsonb,
    verified boolean,
    vine boolean,
    likes integer,
    media jsonb NOT NULL DEFAULT '{}'::jsonb,
    report_month date,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    payload jsonb NOT NULL,
    PRIMARY KEY (marketplace, parent_asin, review_fingerprint),
    CHECK (star IS NULL OR star BETWEEN 1 AND 5),
    CHECK (btrim(parent_asin) <> '')
);

CREATE INDEX IF NOT EXISTS idx_sellersprite_own_parent_review_parent_date
    ON stg.sellersprite_own_parent_review
       (marketplace, parent_asin, review_date DESC);
CREATE INDEX IF NOT EXISTS idx_sellersprite_own_parent_review_recent
    ON stg.sellersprite_own_parent_review (review_date DESC, parent_asin);

COMMENT ON TABLE stg.sellersprite_own_parent_review IS
    '卖家精灵自家父ASIN近期评论（Amazon产品家族聚合，只到父ASIN维度）；不保存评论人姓名/个人标识，不可并入领星dwd.fact_product_review';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.marketplace IS
    'Amazon站点代码，当前仅 US（美国站）';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.parent_asin IS
    '自家父ASIN（Amazon产品家族）；接口按父ASIN返回全变体评论，无法可靠归因到子ASIN/MSKU/店铺';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.review_fingerprint IS
    'sha256(父ASIN+评价日期+星级+规范化标题+规范化正文)，用于无reviewId时的幂等去重';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.review_date IS
    '评价日期（UTC，由接口毫秒时间戳换算）；本地按回看窗口截断';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.star IS
    '星级 1~5；全星级采集（starList=[1,2,3,4,5]）';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.title IS
    '评价标题；已剔除评论人姓名及个人标识';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.content IS
    '评价正文原文；不含评论人姓名/头像/主页等个人标识';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.variant_labels IS
    '接口返回的变体文字数组（如 Size/Color），部分评论为 null（存空数组）；仅文本描述，不是公司SKU';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.verified IS
    '是否 Amazon 验证购买（VP）评价';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.vine IS
    '是否 Amazon Vine 评价';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.likes IS
    '该评论获得的点赞数';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.media IS
    '评论媒体JSON，形如 {"images":[...],"videos":[...]}';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.report_month IS
    '同步运行所属报告月份（上一个自然月），仅作运行批次标记，不代表评论月份';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.first_seen_at IS
    '该评论指纹首次写入数据平台的时间';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.last_seen_at IS
    '该评论指纹最近一次被卖家精灵接口返回的时间';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.sync_run_id IS
    '最近一次写入/更新该评论的同步运行ID，关联 meta.sync_run';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.payload IS
    '白名单裁剪后的评论JSON（不含 author/authorLabels/image/profileUrl 等个人标识）';

CREATE OR REPLACE VIEW ads_cn."父ASIN近期评论" AS
SELECT
    parent_asin AS "父ASIN",
    review_date AS "评价日期",
    star AS "星级",
    title AS "评价标题",
    content AS "评价内容",
    CASE
        WHEN jsonb_typeof(variant_labels) = 'array' THEN (
            SELECT string_agg(v, '；')
            FROM jsonb_array_elements_text(variant_labels) AS t(v)
        )
        ELSE NULL
    END AS "变体",
    verified AS "VP评价",
    vine AS "Vine评价",
    likes AS "点赞数",
    CASE jsonb_typeof(media -> 'images')
        WHEN 'array' THEN jsonb_array_length(media -> 'images')
        WHEN 'number' THEN (media ->> 'images')::integer
        ELSE 0
    END AS "图片数",
    CASE jsonb_typeof(media -> 'videos')
        WHEN 'array' THEN jsonb_array_length(media -> 'videos')
        WHEN 'number' THEN (media ->> 'videos')::integer
        ELSE 0
    END AS "视频数",
    first_seen_at AS "首次同步时间",
    last_seen_at AS "最近同步时间"
FROM stg.sellersprite_own_parent_review;

COMMENT ON VIEW ads_cn."父ASIN近期评论" IS
    '卖家精灵补充的自有父ASIN近期评论（只到父ASIN维度，Amazon产品家族聚合）；不能归因到子ASIN/MSKU/店铺，不可并入领星商品评价事实，需与领星Review分开展示';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."父ASIN" IS
    '自家父ASIN；同一条评论可能覆盖多个变体，无法对应单个子ASIN';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."评价日期" IS
    '评价日期（UTC）；接口按日期倒序返回，默认本地保留最近90天';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."星级" IS
    '星级 1~5';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."评价标题" IS
    '评价标题（已剔除评论人姓名等个人标识）';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."评价内容" IS
    '评价正文原文（已剔除评论人姓名等个人标识）；不可与领星Review事实混用';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."变体" IS
    '接口返回的变体文字（Size/Color 等）拼接，不是公司SKU';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."VP评价" IS
    '是否 Amazon 验证购买评价';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."Vine评价" IS
    '是否 Amazon Vine 评价';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."点赞数" IS
    '该评论获得的点赞数';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."图片数" IS
    '该评论附带的图片数量';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."视频数" IS
    '该评论附带的视频数量';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."首次同步时间" IS
    '该评论首次进入数据平台的时间';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."最近同步时间" IS
    '该评论最近一次被卖家精灵接口返回的时间';

GRANT SELECT, INSERT, UPDATE, DELETE ON stg.sellersprite_own_parent_review TO rw_sync;
GRANT SELECT ON ads_cn."父ASIN近期评论" TO ro_metabase, ro_codex, ro_all;

COMMIT;
