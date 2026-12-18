-- 140_sellersprite_market_intelligence.sql
--
-- 卖家精灵只补公司数据库没有的外部市场事实：Amazon 末级类目结构、
-- 类目月度趋势、外部竞品榜、直接竞品、重点竞品趋势与低星评论。
-- 自家销量/销售额/广告/关键词继续以领星与 Amazon 报表为准，不在本模型重复采集。

BEGIN;

INSERT INTO meta.source_system (source_code, source_name)
VALUES ('sellersprite', '卖家精灵')
ON CONFLICT (source_code) DO UPDATE
SET source_name = EXCLUDED.source_name,
    enabled = true,
    updated_at = now();

INSERT INTO meta.source_account (
    source_system_id, account_code, account_name, enabled, settings
)
SELECT source_system_id, 'primary', '卖家精灵 MCP', true,
       '{"monthly_call_budget":4000,"rate_limit_per_minute":40}'::jsonb
FROM meta.source_system
WHERE source_code = 'sellersprite'
ON CONFLICT (source_system_id, account_code) DO UPDATE
SET account_name = EXCLUDED.account_name,
    enabled = true,
    settings = EXCLUDED.settings,
    updated_at = now();

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name,
    endpoint, source_key_fields, enabled, settings
)
SELECT ss.source_system_id, v.resource_code, v.resource_name,
       'https://mcp.sellersprite.com/mcp', v.source_key_fields, true,
       '{"transport":"streamable-http","external_market_only":true}'::jsonb
FROM meta.source_system AS ss
CROSS JOIN (VALUES
    ('category_node', 'Amazon末级类目', ARRAY['marketplace','node_id_path']::text[]),
    ('market_monthly', 'Amazon类目月度市场指标', ARRAY['report_month','marketplace','node_id_path','metric_code']::text[]),
    ('competitor_monthly', 'Amazon外部竞品月榜', ARRAY['report_month','marketplace','node_id_path','ranking_type','asin']::text[]),
    ('competitor_review', 'Amazon外部竞品低星评论', ARRAY['marketplace','asin','review_fingerprint']::text[])
) AS v(resource_code, resource_name, source_key_fields)
WHERE ss.source_code = 'sellersprite'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name=EXCLUDED.resource_name,
    endpoint=EXCLUDED.endpoint,
    source_key_fields=EXCLUDED.source_key_fields,
    enabled=true,
    settings=EXCLUDED.settings,
    updated_at=now();

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, enabled, settings
)
VALUES
    (
        'sellersprite', 'sellersprite_market_monthly',
        '卖家精灵类目与外部竞品月报',
        'https://mcp.sellersprite.com/mcp',
        'stg.sellersprite_market_monthly',
        '每月第3日05:00 Asia/Shanghai', true,
        '{"monthly_budget":4000,"protected_reserve":200,"scope":"external_market_only"}'::jsonb
    ),
    (
        'sellersprite', 'sellersprite_category_discovery',
        '卖家精灵Amazon末级类目识别',
        'https://mcp.sellersprite.com/mcp',
        'meta.sellersprite_parent_category_map',
        '人工首次执行，后续仅新父ASIN增量', true,
        '{"scope":"category_mapping_only","stores_own_estimates":false}'::jsonb
    )
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    enabled = true,
    settings = EXCLUDED.settings,
    updated_at = now();

CREATE TABLE meta.sellersprite_call_log (
    call_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sync_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    report_month date,
    tool_name text NOT NULL,
    request_fingerprint text NOT NULL,
    request_summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL DEFAULT 'reserved'
        CHECK (status IN ('reserved', 'success', 'error')),
    response_code text,
    rows_returned integer NOT NULL DEFAULT 0,
    elapsed_ms integer,
    error_message text,
    called_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);

CREATE INDEX idx_sellersprite_call_log_month
    ON meta.sellersprite_call_log (called_at DESC, tool_name);
CREATE INDEX idx_sellersprite_call_log_run
    ON meta.sellersprite_call_log (sync_run_id, call_id);

COMMENT ON TABLE meta.sellersprite_call_log IS
    '卖家精灵 MCP 调用台账；reserved 即计入月额度，防并发超出每月4000次';
COMMENT ON COLUMN meta.sellersprite_call_log.request_summary IS
    '不含 secret-key 的请求摘要；凭证永不落库';

CREATE TABLE meta.sellersprite_category_node (
    marketplace text NOT NULL,
    node_id_path text NOT NULL,
    node_id text,
    node_label_path text,
    node_label_path_locale text,
    enabled boolean NOT NULL DEFAULT true,
    priority integer NOT NULL DEFAULT 100,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (marketplace, node_id_path)
);

CREATE TABLE meta.sellersprite_parent_category_map (
    marketplace text NOT NULL,
    parent_asin text NOT NULL,
    representative_asin text NOT NULL,
    node_id_path text NOT NULL,
    node_id text,
    node_label_path text,
    node_label_path_locale text,
    sales_units_90d bigint NOT NULL DEFAULT 0,
    enabled boolean NOT NULL DEFAULT true,
    discovered_at timestamptz NOT NULL DEFAULT now(),
    last_checked_at timestamptz NOT NULL DEFAULT now(),
    sync_run_id bigint REFERENCES meta.sync_run(sync_run_id),
    attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (marketplace, parent_asin),
    FOREIGN KEY (marketplace, node_id_path)
        REFERENCES meta.sellersprite_category_node(marketplace, node_id_path)
);

COMMENT ON TABLE meta.sellersprite_category_node IS
    '卖家精灵月报启用的Amazon末级类目节点注册表；priority越小越优先';
COMMENT ON TABLE meta.sellersprite_parent_category_map IS
    '自家父ASIN到Amazon末级类目的识别结果；只用代表子ASIN发现nodeIdPath，不保存卖家精灵估算自家销量';

CREATE TABLE stg.sellersprite_market_monthly (
    report_month date NOT NULL,
    marketplace text NOT NULL,
    node_id_path text NOT NULL,
    metric_code text NOT NULL,
    payload jsonb NOT NULL,
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    ingested_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (report_month, marketplace, node_id_path, metric_code)
);

CREATE INDEX idx_sellersprite_market_monthly_node
    ON stg.sellersprite_market_monthly (marketplace, node_id_path, report_month DESC);
COMMENT ON TABLE stg.sellersprite_market_monthly IS
    '卖家精灵外部类目市场月报；粒度为月份×站点×末级类目×指标工具';

CREATE TABLE stg.sellersprite_competitor_monthly (
    report_month date NOT NULL,
    marketplace text NOT NULL,
    node_id_path text NOT NULL,
    ranking_type text NOT NULL,
    ranking_position integer NOT NULL,
    asin text NOT NULL,
    parent_asin text,
    title text,
    brand text,
    seller_name text,
    price numeric(20,6),
    currency_code text,
    estimated_units bigint,
    estimated_revenue numeric(20,6),
    units_growth numeric(20,8),
    revenue_growth numeric(20,8),
    bsr_rank integer,
    rating numeric(4,2),
    ratings_count bigint,
    reviews_increment bigint,
    available_date date,
    fulfillment text,
    lqs numeric(10,2),
    payload jsonb NOT NULL,
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    ingested_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (
        report_month, marketplace, node_id_path,
        ranking_type, asin
    )
);

CREATE INDEX idx_sellersprite_competitor_monthly_asin
    ON stg.sellersprite_competitor_monthly (asin, report_month DESC);
CREATE INDEX idx_sellersprite_competitor_monthly_rank
    ON stg.sellersprite_competitor_monthly
       (report_month DESC, marketplace, node_id_path, ranking_type, ranking_position);
COMMENT ON TABLE stg.sellersprite_competitor_monthly IS
    '卖家精灵外部竞品榜；销量和销售额均为第三方估算，只能用于市场比较';

CREATE TABLE stg.sellersprite_direct_competitor_monthly (
    report_month date NOT NULL,
    marketplace text NOT NULL,
    own_parent_asin text NOT NULL,
    seed_asin text NOT NULL,
    competitor_asin text NOT NULL,
    ranking_position integer NOT NULL,
    payload jsonb NOT NULL,
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    ingested_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (report_month, marketplace, own_parent_asin, competitor_asin)
);

CREATE INDEX idx_sellersprite_direct_competitor_asin
    ON stg.sellersprite_direct_competitor_monthly
       (competitor_asin, report_month DESC);
COMMENT ON TABLE stg.sellersprite_direct_competitor_monthly IS
    '自家主力父ASIN的直接外部竞品关系；每月快照，不把自家ASIN写作竞品';

CREATE TABLE stg.sellersprite_competitor_profile_monthly (
    report_month date NOT NULL,
    marketplace text NOT NULL,
    asin text NOT NULL,
    keepa_payload jsonb,
    sales_trend_payload jsonb,
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    ingested_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (report_month, marketplace, asin)
);

COMMENT ON TABLE stg.sellersprite_competitor_profile_monthly IS
    '重点外部竞品月度深挖：Keepa价格/BSR/卖家历史与卖家精灵销量趋势JSON';

CREATE TABLE stg.sellersprite_competitor_review (
    marketplace text NOT NULL,
    asin text NOT NULL,
    review_fingerprint text NOT NULL,
    review_date date,
    star integer,
    title text,
    content text,
    verified boolean,
    vine boolean,
    likes integer,
    variant_labels jsonb NOT NULL DEFAULT '[]'::jsonb,
    media jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    payload jsonb NOT NULL,
    PRIMARY KEY (marketplace, asin, review_fingerprint),
    CHECK (star IS NULL OR star BETWEEN 1 AND 5)
);

COMMENT ON TABLE stg.sellersprite_competitor_review IS
    '外部竞品低星评论；不保存评论人姓名，原文只经serving开放给AI，不进入Metabase/Codex业务视图';

CREATE OR REPLACE VIEW ads.sellersprite_category_monthly AS
SELECT
    m.report_month,
    m.marketplace,
    m.node_id_path,
    n.node_label_path,
    n.node_label_path_locale,
    m.metric_code,
    m.payload,
    m.ingested_at
FROM stg.sellersprite_market_monthly AS m
LEFT JOIN meta.sellersprite_category_node AS n
  ON n.marketplace = m.marketplace
 AND n.node_id_path = m.node_id_path;

COMMENT ON VIEW ads.sellersprite_category_monthly IS
    '卖家精灵外部类目月报；每行一个月份×站点×末级类目×市场指标，payload为第三方市场统计';

CREATE OR REPLACE VIEW ads.sellersprite_competitor_monthly AS
SELECT
    c.report_month,
    c.marketplace,
    c.node_id_path,
    n.node_label_path,
    c.ranking_type,
    c.ranking_position,
    c.asin,
    c.parent_asin,
    c.title,
    c.brand,
    c.seller_name,
    c.price,
    c.currency_code,
    c.estimated_units,
    c.estimated_revenue,
    c.units_growth,
    c.revenue_growth,
    c.bsr_rank,
    c.rating,
    c.ratings_count,
    c.reviews_increment,
    c.available_date,
    c.fulfillment,
    c.lqs,
    c.ingested_at
FROM stg.sellersprite_competitor_monthly AS c
LEFT JOIN meta.sellersprite_category_node AS n
  ON n.marketplace = c.marketplace
 AND n.node_id_path = c.node_id_path;

COMMENT ON VIEW ads.sellersprite_competitor_monthly IS
    '外部竞品月度榜单；销量/销售额均为卖家精灵估算，不得与公司领星实绩混为同一事实';

CREATE OR REPLACE VIEW ads_cn."类目市场月报" AS
SELECT
    report_month AS "月份",
    marketplace AS "站点",
    node_id_path AS "类目节点路径",
    node_label_path AS "类目路径",
    node_label_path_locale AS "中文类目路径",
    metric_code AS "指标类型",
    payload AS "市场指标",
    ingested_at AS "采集时间"
FROM ads.sellersprite_category_monthly;

CREATE OR REPLACE VIEW ads_cn."外部竞品月报" AS
SELECT
    report_month AS "月份",
    marketplace AS "站点",
    node_id_path AS "类目节点路径",
    node_label_path AS "类目路径",
    ranking_type AS "榜单类型",
    ranking_position AS "榜单排名",
    asin AS "竞品ASIN",
    parent_asin AS "父ASIN",
    title AS "标题",
    brand AS "品牌",
    seller_name AS "卖家",
    price AS "价格",
    currency_code AS "币种",
    estimated_units AS "市场估算月销量",
    estimated_revenue AS "市场估算月销售额",
    units_growth AS "月销量增长率",
    revenue_growth AS "月销售额增长率",
    bsr_rank AS "BSR排名",
    rating AS "评分",
    ratings_count AS "评分数",
    reviews_increment AS "月新增评分数",
    available_date AS "上架日期",
    fulfillment AS "配送方式",
    lqs AS "Listing质量分",
    ingested_at AS "采集时间"
FROM ads.sellersprite_competitor_monthly;

CREATE OR REPLACE VIEW serving.ai_sellersprite_competitor_review AS
SELECT
    marketplace,
    asin,
    review_date,
    star,
    title,
    content,
    verified,
    vine,
    likes,
    variant_labels,
    media,
    first_seen_at,
    last_seen_at
FROM stg.sellersprite_competitor_review;

COMMENT ON VIEW serving.ai_sellersprite_competitor_review IS
    'AI竞品评论入口：外部竞品低星评论，不含评论人姓名；用于产品问题归因，不作为公司自家Review事实';

COMMENT ON COLUMN meta.sellersprite_category_node.node_id_path IS
    'Amazon完整类目节点路径，多个节点ID以冒号连接，是卖家精灵类目接口的查询键';
COMMENT ON COLUMN meta.sellersprite_category_node.priority IS
    '月任务优先级，数值越小越优先；同优先级按自家90天销量贡献排序';
COMMENT ON COLUMN meta.sellersprite_parent_category_map.representative_asin IS
    '该自家父ASIN下近90天销量最高的代表子ASIN，只用于识别末级类目';
COMMENT ON COLUMN meta.sellersprite_parent_category_map.sales_units_90d IS
    '类目识别时的自家父ASIN近90天实绩销量，来源ads.sales_daily，不是卖家精灵估算';
COMMENT ON COLUMN stg.sellersprite_market_monthly.metric_code IS
    '卖家精灵MCP工具名，如market_research或market_price_distribution';
COMMENT ON COLUMN stg.sellersprite_market_monthly.payload IS
    '该工具data节点的完整JSON；只包含外部类目市场统计';
COMMENT ON COLUMN stg.sellersprite_competitor_monthly.ranking_type IS
    '榜单类型：top_units/units_growth/revenue_growth/newest/review_growth';
COMMENT ON COLUMN stg.sellersprite_competitor_monthly.ranking_position IS
    '该ASIN在对应类目和榜单中的顺序，从1开始';
COMMENT ON COLUMN stg.sellersprite_competitor_monthly.estimated_units IS
    '卖家精灵估算月销量；第三方市场估算，不得替代公司领星实绩';
COMMENT ON COLUMN stg.sellersprite_competitor_monthly.estimated_revenue IS
    '卖家精灵估算月销售额；第三方市场估算，不得并入公司销售额';
COMMENT ON COLUMN stg.sellersprite_competitor_monthly.units_growth IS
    '卖家精灵返回的月销量增长值/率原始数值，具体展示口径按源接口解释';
COMMENT ON COLUMN stg.sellersprite_competitor_monthly.revenue_growth IS
    '卖家精灵返回的月销售额增长值/率；源响应未提供时为空';
COMMENT ON COLUMN stg.sellersprite_competitor_monthly.payload IS
    '卖家精灵竞品记录完整JSON，用于追溯字段解析';
COMMENT ON COLUMN stg.sellersprite_competitor_profile_monthly.keepa_payload IS
    '近一年价格、BSR、评论数、卖家数和Buy Box等时间序列，不含销量';
COMMENT ON COLUMN stg.sellersprite_competitor_profile_monthly.sales_trend_payload IS
    '卖家精灵外部竞品月度销量趋势JSON，属于第三方估算';
COMMENT ON COLUMN stg.sellersprite_competitor_review.review_fingerprint IS
    'ASIN+日期+星级+标题+正文的SHA-256，用于幂等去重';
COMMENT ON COLUMN stg.sellersprite_competitor_review.content IS
    '外部竞品评论原文；不保存评论人姓名，只经serving向ro_ai开放';
COMMENT ON COLUMN stg.sellersprite_competitor_review.payload IS
    '删除author/reviewer/profileUrl等个人标识后的评论JSON';

-- 同步账号显式授权：不依赖迁移执行角色的 DEFAULT PRIVILEGES。
GRANT SELECT, INSERT, UPDATE, DELETE ON
    meta.sellersprite_call_log,
    meta.sellersprite_category_node,
    meta.sellersprite_parent_category_map,
    stg.sellersprite_market_monthly,
    stg.sellersprite_competitor_monthly,
    stg.sellersprite_direct_competitor_monthly,
    stg.sellersprite_competitor_profile_monthly,
    stg.sellersprite_competitor_review
TO rw_sync;
GRANT USAGE, SELECT ON SEQUENCE meta.sellersprite_call_log_call_id_seq TO rw_sync;

GRANT SELECT ON ads.sellersprite_category_monthly,
    ads.sellersprite_competitor_monthly TO ro_metabase, ro_codex, ro_all;
GRANT SELECT ON ads_cn."类目市场月报", ads_cn."外部竞品月报"
    TO ro_metabase, ro_codex, ro_all;
GRANT SELECT ON serving.ai_sellersprite_competitor_review TO ro_ai, ro_all;

COMMIT;
