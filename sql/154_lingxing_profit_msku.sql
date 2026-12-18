-- 154_lingxing_profit_msku.sql
-- 事项 222：领星 MSKU 利润统计（累计毛利润）瘦身事实、累计只读视图与质量规则。
-- 约束：只保存接口 records 的精简字段，不保存完整原始响应；金额按领星
-- currencyCode=CNY 换算口径保存；当前只读同步，不回写业务系统。

BEGIN;

INSERT INTO meta.source_resource (
    source_system_id, resource_code, resource_name, endpoint,
    source_key_fields, settings
)
SELECT
    source_system_id,
    'profit_msku_daily',
    '领星MSKU利润统计日报',
    '/bd/profit/statistics/open/msku/list',
    ARRAY['data_date', 'sid', 'msku', 'asin']::text[],
    '{
      "mode": "daily_by_data_date",
      "currency_code": "CNY",
      "page_size": 10000,
      "token_bucket_capacity": 10,
      "earliest_data_date": "2024-09-01",
      "backfill_start": "2024-09-01",
      "no_raw_payload": true,
      "grain": "data_date + sid + msku + asin"
    }'::jsonb
FROM meta.source_system
WHERE source_code = 'lingxing'
ON CONFLICT (source_system_id, resource_code) DO UPDATE
SET resource_name = EXCLUDED.resource_name,
    endpoint = EXCLUDED.endpoint,
    source_key_fields = EXCLUDED.source_key_fields,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, settings
)
VALUES (
    'lingxing',
    'lingxing_profit_daily',
    '领星MSKU利润统计日报',
    '/bd/profit/statistics/open/msku/list',
    'dwd.fact_profit_msku_daily',
    'nightly pipeline 07:00/14:30 Asia/Shanghai before feishu business inventory',
    '{
      "mode": "daily_by_data_date",
      "default_lookback_days": 7,
      "default_end_rule": "Asia/Shanghai T-1",
      "currency_code": "CNY",
      "page_size": 10000,
      "earliest_data_date": "2024-09-01",
      "backfill_start": "2024-09-01",
      "backfill_end": "2026-12-16",
      "no_raw_payload": true,
      "resume_checkpoint": "meta.sync_run(status=success, details.data_date)",
      "grain": "data_date + sid + msku + asin"
    }'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    settings = EXCLUDED.settings,
    enabled = true,
    updated_at = now();

CREATE TABLE IF NOT EXISTS dwd.fact_profit_msku_daily (
    data_date date NOT NULL,
    sid bigint NOT NULL,
    msku text NOT NULL,
    asin text NOT NULL DEFAULT '',
    local_sku text,
    store_id bigint REFERENCES mdm.store(store_id),
    channel_listing_id bigint REFERENCES mdm.channel_listing(channel_listing_id),
    product_sku_id bigint REFERENCES mdm.product_sku(product_sku_id),
    source_account_id bigint REFERENCES meta.source_account(source_account_id),
    currency_code text NOT NULL,
    total_sales_quantity numeric(20, 6),
    total_sales_amount numeric(20, 6),
    total_cost numeric(20, 6),
    cg_price numeric(20, 6),
    total_ads_cost numeric(20, 6),
    total_sales_refunds numeric(20, 6),
    refunds_quantity numeric(20, 6),
    total_storage_fee numeric(20, 6),
    gross_profit numeric(20, 6),
    gross_profit_with_tax numeric(20, 6),
    gross_rate numeric(20, 8),
    sync_run_id bigint NOT NULL REFERENCES meta.sync_run(sync_run_id),
    ingested_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (data_date, sid, msku, asin)
);

CREATE INDEX IF NOT EXISTS idx_profit_msku_daily_sid_msku
    ON dwd.fact_profit_msku_daily (sid, msku, data_date);

CREATE INDEX IF NOT EXISTS idx_profit_msku_daily_store_msku_date
    ON dwd.fact_profit_msku_daily (store_id, msku, data_date);

CREATE INDEX IF NOT EXISTS idx_profit_msku_daily_sync_run
    ON dwd.fact_profit_msku_daily (sync_run_id);

CREATE INDEX IF NOT EXISTS idx_profit_msku_daily_product_sku
    ON dwd.fact_profit_msku_daily (product_sku_id)
    WHERE product_sku_id IS NOT NULL;

COMMENT ON TABLE dwd.fact_profit_msku_daily IS
    '领星MSKU利润统计日报（瘦身事实，不含完整原始响应）；粒度=data_date+sid+msku+asin；'
    'gross_profit 来自领星利润统计接口 grossProfit（currencyCode=CNY 换算金额），'
    '是平台统计毛利润，不等同财务对账后的净利润；零销量/负毛利润行必须保留。';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.data_date IS
    '领星利润统计业务日期（dataDate）；一次请求只取一个完整自然日，默认累计至 Asia/Shanghai 前一日';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.sid IS
    '领星店铺ID；通过 mdm.entity_xref(source_entity_type=store) 关联 mdm.store，禁止用 MSKU 反推店铺';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.msku IS
    '店铺 MSKU（领星利润统计 msku）；与店铺 sid 共同定位 Listing';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.asin IS
    '子ASIN；源缺失时为空字符串；与 sid+msku 共同构成幂等业务键';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.local_sku IS
    '领星本地SKU（localSku，公司SKU口径）；用于按店铺+SKU匹配业务表回退，空值不猜测';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.store_id IS
    '公司内部店铺ID（mdm.store），由 sid 经 mdm.entity_xref 解析；仅作追溯/索引，可为空';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.channel_listing_id IS
    '公司内部 Listing ID（mdm.channel_listing），由 store_id+msku（优先同 asin）解析，可为空';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.product_sku_id IS
    '公司内部 SKU ID（mdm.product_sku），由 local_sku=mdm.product_sku.business_sku 解析，可为空';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.source_account_id IS
    '领星来源账号 ID（meta.source_account）；本表仅同步 primary 账号';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.currency_code IS
    '金额币种代码；同步固定请求 currencyCode=CNY，视图只汇总 CNY，不跨币种直接相加';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.total_sales_quantity IS
    '领星统计口径总销量（totalSalesQuantity）；保留零销量行';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.total_sales_amount IS
    '领星统计口径总销售额（totalSalesAmount，请求币种 CNY）；负值/零值原样保存';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.total_cost IS
    '领星统计口径总成本（totalCost，请求币种 CNY）';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.cg_price IS
    '领星统计口径采购单价/成本价（cgPrice，请求币种 CNY）';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.total_ads_cost IS
    '领星统计口径总广告花费（totalAdsCost，请求币种 CNY）';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.total_sales_refunds IS
    '领星统计口径销售退款额（totalSalesRefunds，请求币种 CNY）';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.refunds_quantity IS
    '领星统计口径退款数量（refundsQuantity）';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.total_storage_fee IS
    '领星统计口径总仓储费（totalStorageFee，请求币种 CNY）';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.gross_profit IS
    '领星统计毛利润（grossProfit，请求币种 CNY）；平台统计口径，非财务对账净利润；负值原样保存';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.gross_profit_with_tax IS
    '领星统计含税毛利润（grossProfitWithTax，请求币种 CNY）；非财务对账净利润';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.gross_rate IS
    '领星统计毛利率（grossRate）；按源接口数值保存，不在此层乘100';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.sync_run_id IS
    '写入该行版本的同步运行 ID（meta.sync_run）；重跑覆盖为最新成功/采样运行';
COMMENT ON COLUMN dwd.fact_profit_msku_daily.ingested_at IS
    '本行最近一次写入/覆盖到 DWD 的时间（Asia/Shanghai 排障时需转换时区）';

INSERT INTO meta.data_quality_rule (
    rule_code, rule_name, checked_table, scope_job_code, query_key,
    comparison_operator, threshold_value, failure_severity, owner_role, details
) VALUES
(
    'profit_fact_count',
    '利润统计日报事实非空',
    'dwd.fact_profit_msku_daily',
    'lingxing_profit_daily',
    'profit_fact_count',
    'gte',
    1,
    'fail',
    'data_platform',
    '{"description":"本次成功同步的利润统计事实至少1行；空响应视为异常"}'::jsonb
),
(
    'profit_currency_cny_rate',
    '利润统计币种CNY占比',
    'dwd.fact_profit_msku_daily',
    'lingxing_profit_daily',
    'profit_currency_cny_rate',
    'gte',
    100,
    'fail',
    'data_platform',
    '{"description":"同步请求 currencyCode=CNY，事实表币种 CNY 占比必须为100%"}'::jsonb
),
(
    'profit_gross_profit_not_null_rate',
    '利润统计毛利润非空率',
    'dwd.fact_profit_msku_daily',
    'lingxing_profit_daily',
    'profit_gross_profit_not_null_rate',
    'gte',
    80,
    'warn',
    'data_platform',
    '{"description":"成功同步批次 gross_profit 非空率低于80%时告警但不失败；上游成本缺失可能产生合法空值，避免误报阻塞；非数字文本另有同步日志/计数告警"}'::jsonb
)
ON CONFLICT (rule_code) DO UPDATE
SET rule_name = EXCLUDED.rule_name,
    checked_table = EXCLUDED.checked_table,
    scope_job_code = EXCLUDED.scope_job_code,
    query_key = EXCLUDED.query_key,
    comparison_operator = EXCLUDED.comparison_operator,
    threshold_value = EXCLUDED.threshold_value,
    failure_severity = EXCLUDED.failure_severity,
    owner_role = EXCLUDED.owner_role,
    details = EXCLUDED.details,
    enabled = true,
    updated_at = now();

CREATE OR REPLACE VIEW ads.msku_profit_cumulative AS
WITH store_map AS (
    -- 每个来源记录取最新一条当前映射，避免历史/重复映射把累计金额放大。
    SELECT DISTINCT ON (source_account_id, source_record_id)
        source_account_id,
        source_record_id,
        entity_id
    FROM mdm.entity_xref
    WHERE source_entity_type = 'store'
      AND is_current
    ORDER BY source_account_id, source_record_id, entity_xref_id DESC
),
agg AS (
    SELECT
        p.sid,
        COALESCE(sm.entity_id, p.store_id) AS store_id,
        p.msku,
        max(p.source_account_id) AS source_account_id,
        CASE
            WHEN count(DISTINCT NULLIF(btrim(COALESCE(p.local_sku, '')), '')) = 1
                THEN max(NULLIF(btrim(COALESCE(p.local_sku, '')), ''))
            ELSE NULL
        END AS local_sku,
        count(DISTINCT NULLIF(btrim(COALESCE(p.asin, '')), '')) AS asin_count,
        count(*) AS fact_row_count,
        min(p.data_date) AS first_data_date,
        max(p.data_date) AS last_data_date,
        p.currency_code,
        sum(p.total_sales_quantity)::numeric(20, 6) AS total_sales_quantity,
        sum(p.total_sales_amount)::numeric(20, 6) AS total_sales_amount_cny,
        sum(p.total_cost)::numeric(20, 6) AS total_cost_cny,
        sum(p.total_ads_cost)::numeric(20, 6) AS total_ads_cost_cny,
        sum(p.total_sales_refunds)::numeric(20, 6) AS total_sales_refunds_cny,
        sum(p.refunds_quantity)::numeric(20, 6) AS refunds_quantity,
        sum(p.total_storage_fee)::numeric(20, 6) AS total_storage_fee_cny,
        sum(p.gross_profit)::numeric(20, 6) AS gross_profit_cny,
        sum(p.gross_profit_with_tax)::numeric(20, 6) AS gross_profit_with_tax_cny,
        CASE
            WHEN sum(p.total_sales_amount) IS NULL
              OR sum(p.total_sales_amount) = 0
                THEN NULL
            ELSE (sum(p.gross_profit) / NULLIF(sum(p.total_sales_amount), 0))::numeric(20, 8)
        END AS weighted_gross_rate,
        max(p.ingested_at) AS last_synced_at
    FROM dwd.fact_profit_msku_daily AS p
    LEFT JOIN store_map AS sm
      ON sm.source_account_id = p.source_account_id
     AND sm.source_record_id = p.sid::text
    WHERE p.currency_code = 'CNY'
      AND p.data_date >= DATE '2024-09-01'
      AND p.data_date <= ((now() AT TIME ZONE 'Asia/Shanghai')::date - 1)
    GROUP BY
        p.sid,
        COALESCE(sm.entity_id, p.store_id),
        p.msku,
        p.currency_code
)
SELECT
    agg.store_id,
    s.store_name,
    agg.sid,
    agg.msku,
    COALESCE(ps.business_sku, agg.local_sku) AS sku,
    agg.local_sku,
    agg.asin_count,
    agg.fact_row_count,
    agg.first_data_date,
    agg.last_data_date,
    agg.currency_code,
    agg.total_sales_quantity,
    agg.total_sales_amount_cny,
    agg.total_cost_cny,
    agg.total_ads_cost_cny,
    agg.total_sales_refunds_cny,
    agg.refunds_quantity,
    agg.total_storage_fee_cny,
    agg.gross_profit_cny,
    agg.gross_profit_with_tax_cny,
    agg.weighted_gross_rate,
    agg.last_synced_at
FROM agg
LEFT JOIN mdm.store AS s ON s.store_id = agg.store_id
LEFT JOIN LATERAL (
    -- 同一 business_sku 若存在重复建档，优先非重复标记的第一条，保证一 MSKU 一行。
    SELECT ps.business_sku
    FROM mdm.product_sku AS ps
    WHERE ps.business_sku = agg.local_sku
    ORDER BY (ps.attributes->>'duplicate_of' IS NULL) DESC, ps.product_sku_id
    LIMIT 1
) AS ps ON TRUE;

COMMENT ON VIEW ads.msku_profit_cumulative IS
    '领星MSKU累计毛利润只读视图：累计区间固定 2024-09-01 至 Asia/Shanghai 前一日（不含当日进行中数据），'
    '仅过滤 currency_code=CNY；按 店铺+sid+MSKU 汇总每日 fact_profit_msku_daily；'
    'gross_profit_cny 是领星利润统计 grossProfit（CNY 换算），不是财务对账净利润；'
    '零销量/负毛利润照常保留并求和；无店铺/MSKU未出现在利润统计时视图无行，展示层留空而非写0。';
COMMENT ON COLUMN ads.msku_profit_cumulative.store_id IS '公司内部店铺ID（由 sid 经 mdm.entity_xref 解析，可为空）';
COMMENT ON COLUMN ads.msku_profit_cumulative.store_name IS '店铺名称（mdm.store.store_name）';
COMMENT ON COLUMN ads.msku_profit_cumulative.sid IS '领星店铺ID；导出匹配优先使用 店铺名称+sid 对应关系与 MSKU';
COMMENT ON COLUMN ads.msku_profit_cumulative.msku IS '店铺MSKU';
COMMENT ON COLUMN ads.msku_profit_cumulative.sku IS '公司SKU（优先 mdm.product_sku.business_sku，否则本店MSKU唯一 local_sku）';
COMMENT ON COLUMN ads.msku_profit_cumulative.local_sku IS '领星 localSku；同一店铺+MSKU存在多个非空 local_sku 时为空，不猜测';
COMMENT ON COLUMN ads.msku_profit_cumulative.asin_count IS '累计区间内出现过的非空 ASIN 数';
COMMENT ON COLUMN ads.msku_profit_cumulative.fact_row_count IS '累计区间内参与汇总的日事实行数';
COMMENT ON COLUMN ads.msku_profit_cumulative.first_data_date IS '累计区间内最早事实业务日期';
COMMENT ON COLUMN ads.msku_profit_cumulative.last_data_date IS '累计区间内最新事实业务日期';
COMMENT ON COLUMN ads.msku_profit_cumulative.currency_code IS '领星利润统计币种；视图固定仅 CNY';
COMMENT ON COLUMN ads.msku_profit_cumulative.total_sales_quantity IS '领星统计口径累计总销量（含零销量日行）';
COMMENT ON COLUMN ads.msku_profit_cumulative.total_sales_amount_cny IS '领星统计口径累计总销售额（CNY 换算）';
COMMENT ON COLUMN ads.msku_profit_cumulative.total_cost_cny IS '领星统计口径累计总成本（CNY 换算）';
COMMENT ON COLUMN ads.msku_profit_cumulative.total_ads_cost_cny IS '领星统计口径累计总广告花费（CNY 换算）';
COMMENT ON COLUMN ads.msku_profit_cumulative.total_sales_refunds_cny IS '领星统计口径累计销售退款额（CNY 换算）';
COMMENT ON COLUMN ads.msku_profit_cumulative.refunds_quantity IS '领星统计口径累计退款数量';
COMMENT ON COLUMN ads.msku_profit_cumulative.total_storage_fee_cny IS '领星统计口径累计总仓储费（CNY 换算）';
COMMENT ON COLUMN ads.msku_profit_cumulative.gross_profit_cny IS '领星统计口径累计毛利润 grossProfit（CNY 换算）；可为负，不是财务对账净利润';
COMMENT ON COLUMN ads.msku_profit_cumulative.gross_profit_with_tax_cny IS '领星统计口径累计含税毛利润 grossProfitWithTax（CNY 换算）；不是财务对账净利润';
COMMENT ON COLUMN ads.msku_profit_cumulative.weighted_gross_rate IS '累计毛利率=累计grossProfit/累计销售额；累计销售额为0或空时为NULL';
COMMENT ON COLUMN ads.msku_profit_cumulative.last_synced_at IS '参与汇总的日事实行最近写入时间';

CREATE OR REPLACE VIEW ads_cn."MSKU累计毛利润" AS
SELECT
    store_name AS "店铺",
    sid AS "店铺ID",
    msku AS "MSKU",
    sku AS "SKU",
    local_sku AS "领星本地SKU",
    asin_count AS "ASIN数",
    fact_row_count AS "统计天数",
    first_data_date AS "最早统计日期",
    last_data_date AS "最新统计日期",
    currency_code AS "币种",
    total_sales_quantity AS "累计销量",
    total_sales_amount_cny AS "累计销售额(CNY)",
    total_cost_cny AS "累计成本(CNY)",
    total_ads_cost_cny AS "累计广告花费(CNY)",
    total_sales_refunds_cny AS "累计退款额(CNY)",
    refunds_quantity AS "累计退款数量",
    total_storage_fee_cny AS "累计仓储费(CNY)",
    gross_profit_cny AS "累计毛利润(CNY)",
    gross_profit_with_tax_cny AS "累计含税毛利润(CNY)",
    weighted_gross_rate AS "加权毛利率",
    last_synced_at AS "最后同步时间"
FROM ads.msku_profit_cumulative;

COMMENT ON VIEW ads_cn."MSKU累计毛利润" IS
    '领星MSKU累计毛利润中文只读视图（2024-09-01 至 Asia/Shanghai 前一日，仅 CNY，按店铺+sid+MSKU）；'
    '「累计毛利润(CNY)」为领星利润统计 grossProfit，不是财务对账净利润；零销量/负值保留；'
    '未匹配/无统计数据的行在飞书库存表中留空，不得写成0。';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."店铺" IS '店铺名称；无店铺映射时为NULL';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."店铺ID" IS '领星店铺ID（sid）';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."MSKU" IS '店铺MSKU';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."SKU" IS '公司SKU（优先mdm.product_sku.business_sku，否则本店MSKU唯一local_sku）';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."领星本地SKU" IS '领星localSku；同店同MSKU存在多个非空值时留空';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."ASIN数" IS '累计区间内出现过的非空ASIN个数';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."统计天数" IS '累计区间内参与汇总的日事实行数';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."最早统计日期" IS '累计事实最早业务日期';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."最新统计日期" IS '累计事实最新业务日期';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."币种" IS '金额币种，固定为CNY（领星currencyCode=CNY换算）';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."累计销量" IS '领星利润统计口径累计总销量';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."累计销售额(CNY)" IS '领星利润统计口径累计销售额（CNY换算）';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."累计成本(CNY)" IS '领星利润统计口径累计成本（CNY换算）';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."累计广告花费(CNY)" IS '领星利润统计口径累计广告花费（CNY换算）';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."累计退款额(CNY)" IS '领星利润统计口径累计销售退款额（CNY换算）';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."累计退款数量" IS '领星利润统计口径累计退款数量';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."累计仓储费(CNY)" IS '领星利润统计口径累计仓储费（CNY换算）';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."累计毛利润(CNY)" IS '领星统计口径累计毛利润grossProfit（CNY换算）；可为负，不是财务对账净利润';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."累计含税毛利润(CNY)" IS '领星统计口径累计含税毛利润grossProfitWithTax（CNY换算）；不是财务对账净利润';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."加权毛利率" IS '累计毛利润/累计销售额；分母为0或空时为NULL';
COMMENT ON COLUMN ads_cn."MSKU累计毛利润"."最后同步时间" IS '参与汇总的日事实最近写入时间';

-- 权限：rw_sync 读写事实；BI 只读视图；不授 ro_ai（RO_AI 边界仅 serving + 业务）。
GRANT SELECT, INSERT, UPDATE, DELETE ON dwd.fact_profit_msku_daily TO rw_sync;
GRANT SELECT ON ads.msku_profit_cumulative TO rw_sync, ro_metabase, ro_codex;
GRANT SELECT ON ads_cn."MSKU累计毛利润" TO rw_sync, ro_metabase, ro_codex;

DO $grant_extra_roles$
DECLARE
    v_role text;
BEGIN
    FOREACH v_role IN ARRAY ARRAY['ro_colleague', 'ro_all', 'rw_app']
    LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
            EXECUTE format(
                'GRANT SELECT ON ads.msku_profit_cumulative, ads_cn.%I TO %I',
                'MSKU累计毛利润', v_role
            );
        END IF;
    END LOOP;
END
$grant_extra_roles$;

-- 显式保证 ro_ai 对利润事实/视图无任何权限（含列级权限），并校验可用角色。
DO $assert_profit_permissions$
DECLARE
    v_role text;
    v_priv text;
    v_obj text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_ai') THEN
        RAISE EXCEPTION 'role ro_ai 不存在，无法校验利润对象权限边界';
    END IF;
    FOREACH v_obj IN ARRAY ARRAY[
        'dwd.fact_profit_msku_daily',
        'ads.msku_profit_cumulative',
        'ads_cn."MSKU累计毛利润"'
    ]
    LOOP
        EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE %s FROM ro_ai', v_obj);
        FOREACH v_priv IN ARRAY ARRAY[
            'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'
        ]
        LOOP
            IF has_table_privilege('ro_ai', v_obj, v_priv) THEN
                RAISE EXCEPTION 'ro_ai 不应拥有 % 权限: %', v_priv, v_obj;
            END IF;
        END LOOP;
        FOREACH v_priv IN ARRAY ARRAY[
            'SELECT', 'INSERT', 'UPDATE', 'REFERENCES'
        ]
        LOOP
            IF has_any_column_privilege('ro_ai', v_obj, v_priv) THEN
                RAISE EXCEPTION 'ro_ai 不应拥有列级 % 权限: %', v_priv, v_obj;
            END IF;
        END LOOP;
    END LOOP;

    -- rw_sync 对事实表可读写、两个视图可读
    IF NOT (
        has_table_privilege('rw_sync', 'dwd.fact_profit_msku_daily', 'SELECT')
        AND has_table_privilege('rw_sync', 'dwd.fact_profit_msku_daily', 'INSERT')
        AND has_table_privilege('rw_sync', 'dwd.fact_profit_msku_daily', 'UPDATE')
        AND has_table_privilege('rw_sync', 'dwd.fact_profit_msku_daily', 'DELETE')
        AND has_table_privilege('rw_sync', 'ads.msku_profit_cumulative', 'SELECT')
        AND has_table_privilege('rw_sync', 'ads_cn."MSKU累计毛利润"', 'SELECT')
    ) THEN
        RAISE EXCEPTION 'rw_sync 缺少利润事实读写或视图读权限';
    END IF;
    FOREACH v_role IN ARRAY ARRAY[
        'ro_metabase', 'ro_codex', 'ro_colleague', 'ro_all', 'rw_app'
    ]
    LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
            IF NOT (
                has_table_privilege(v_role, 'ads.msku_profit_cumulative', 'SELECT')
                AND has_table_privilege(v_role, 'ads_cn."MSKU累计毛利润"', 'SELECT')
            ) THEN
                RAISE EXCEPTION '% 缺少利润视图 SELECT 权限', v_role;
            END IF;
        END IF;
    END LOOP;
END
$assert_profit_permissions$;

COMMIT;
