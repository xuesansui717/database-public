-- 150_sellersprite_own_reviews_daily.sql
--
-- 卖家精灵自家父 ASIN 评论补齐：日期口径、跟踪清单、每日采集状态（事项 174，2026-12-16）。
--
-- 前置：148_sellersprite_own_parent_review.sql 已执行。
-- 边界不变：只到父 ASIN 维度；不并入 dwd.fact_product_review / 领星商品评价；
--           只保留白名单字段，不保存评论人姓名等个人标识。
--
-- 日期口径（已用生产 2444 条现有样本核验，见 reports/卖家精灵评论每日状态-2026-12-16.md）：
--   * payload->>'date' 是毫秒时间戳，但绝大多数是“日期型”样本，编码成 Asia/Shanghai 零点
--     （UTC 16:00:00，2425/2444 条）；另有少量按 America/Los_Angeles 零点（07:00/08:00 UTC）或
--     UTC 零点编码；这些不是真实发表时刻。
--   * 另有 04:00/05:00 UTC 整点（实测 5/2 条）属未知零点日期型样本：按 date_only 保留
--     UTC 日期，不按站点时区提前一天；其余非零点按真实时间戳换站点当地日期。
--   * 旧 review_date 取 UTC 日期，会把 16:00 UTC 那批整体提前一天（与前台样本
--     B0HMV8VSKL 3★ 前台 11-24、库内 11-23 一致）。
--   * local_date = 日期型按推断编码时区的日期（16:00 UTC 即 Asia/Shanghai 次日），
--     真时间戳按站点当地日期（US=America/Los_Angeles、UK=Europe/London，自动处理夏令时）。
--   * review_date 保留为 UTC 日期兼容旧查询和指纹；指纹计算仍使用 review_date，保证
--     148 回填的 2444 行不因改口径产生重复。
--
-- 清单位：mdm.sellersprite_own_review_target（可由工作台/其他程序/CLI 维护）。
-- 状态表：dws.sellersprite_own_parent_review_daily（marketplace+parent_asin+local_date）。
--   coverage_status 枚举 complete/in_progress/partial/failed/unknown；只有 complete 才允许
--   填充 new_review_count/low_star_count/star_counts，其他状态必须为 NULL（CHECK 强约束）。
--
-- 执行：管理员账号（yzyw）在 company_data 执行；不调用卖家精灵接口。
-- 回滚（按依赖倒序，仅在需要撤销本次迁移时人工执行；先删视图/重建 148 视图，再删列）：
--   DROP VIEW IF EXISTS ads_cn."父ASIN评论每日状态";
--   DROP VIEW IF EXISTS ads.sellersprite_own_parent_review_daily;
--   DROP TABLE IF EXISTS dws.sellersprite_own_parent_review_daily;
--   DROP TABLE IF EXISTS mdm.sellersprite_own_review_target;
--   DELETE FROM meta.sync_job WHERE job_code='sellersprite_own_parent_reviews_daily';
--   ALTER TABLE stg.sellersprite_own_parent_review
--       DROP CONSTRAINT IF EXISTS chk_sellersprite_own_review_date_precision;
--   DROP INDEX IF EXISTS stg.idx_sellersprite_own_parent_review_local_date;
--   DROP INDEX IF EXISTS stg.idx_sellersprite_own_parent_review_parent_local_date;
--   -- 必须在 DROP COLUMN 之前把中文视图重建回迁移 148 的 13 列定义（否则依赖列会阻止删列）：
--   DROP VIEW IF EXISTS ads_cn."父ASIN近期评论";
--   CREATE VIEW ads_cn."父ASIN近期评论" AS
--   SELECT
--       parent_asin AS "父ASIN",
--       review_date AS "评价日期",
--       star AS "星级",
--       title AS "评价标题",
--       content AS "评价内容",
--       CASE
--           WHEN jsonb_typeof(variant_labels) = 'array' THEN (
--               SELECT string_agg(v, '；')
--               FROM jsonb_array_elements_text(variant_labels) AS t(v)
--           )
--           ELSE NULL
--       END AS "变体",
--       verified AS "VP评价",
--       vine AS "Vine评价",
--       likes AS "点赞数",
--       CASE jsonb_typeof(media -> 'images')
--           WHEN 'array' THEN jsonb_array_length(media -> 'images')
--           WHEN 'number' THEN (media ->> 'images')::integer
--           ELSE 0
--       END AS "图片数",
--       CASE jsonb_typeof(media -> 'videos')
--           WHEN 'array' THEN jsonb_array_length(media -> 'videos')
--           WHEN 'number' THEN (media ->> 'videos')::integer
--           ELSE 0
--       END AS "视频数",
--       first_seen_at AS "首次同步时间",
--       last_seen_at AS "最近同步时间"
--   FROM stg.sellersprite_own_parent_review;
--   DROP FUNCTION IF EXISTS stg.decode_sellersprite_own_review_date(text, text);
--   DROP FUNCTION IF EXISTS dws.valid_sellersprite_star_counts(jsonb, integer, integer);
--   ALTER TABLE stg.sellersprite_own_parent_review
--       DROP COLUMN IF EXISTS published_at,
--       DROP COLUMN IF EXISTS raw_date,
--       DROP COLUMN IF EXISTS source_tz,
--       DROP COLUMN IF EXISTS local_date,
--       DROP COLUMN IF EXISTS date_precision,
--       DROP COLUMN IF EXISTS is_backfill;
--
-- 注意：回滚中 `ALTER TABLE ... DROP COLUMN` 会丢失新增日期口径列；执行前先备份。

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. 明细表：原始时间戳 / 原始日期 / 来源时区 / 当地日期 / 精度 / 历史补录标记
-- ---------------------------------------------------------------------------

ALTER TABLE stg.sellersprite_own_parent_review
    ADD COLUMN IF NOT EXISTS published_at timestamptz,
    ADD COLUMN IF NOT EXISTS raw_date text,
    ADD COLUMN IF NOT EXISTS source_tz text,
    ADD COLUMN IF NOT EXISTS local_date date,
    ADD COLUMN IF NOT EXISTS date_precision text,
    ADD COLUMN IF NOT EXISTS is_backfill boolean NOT NULL DEFAULT false;

-- 迁移前已存在的行都来自 148 的一次性 90 天历史回填，统一标记为历史补录。
UPDATE stg.sellersprite_own_parent_review
SET is_backfill = true
WHERE published_at IS NULL
  AND is_backfill = false;

-- 从现有 payload 重算日期口径，不调用任何外部接口。
-- 规则与 scripts/sync_sellersprite_own_reviews.py::decode_own_review_date 保持一致；
-- 统一封装成函数，避免 ISO/负数/小数毫秒字符串在各分支漂移。
CREATE OR REPLACE FUNCTION stg.decode_sellersprite_own_review_date(
    raw_value text,
    marketplace text
)
RETURNS TABLE (
    published_at timestamptz,
    source_tz text,
    local_date date,
    date_precision text
)
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    text_value text;
    raw_ms bigint;
    base_ms bigint;
    sec bigint;
    rem bigint;
    pub timestamptz;
    site_tz_name text := CASE WHEN marketplace = 'UK' THEN 'Europe/London'
                              ELSE 'America/Los_Angeles' END;
    utc_ts timestamp;
    site_ts timestamp;
    sh_ts timestamp;
    dt_text text;
    parsed_dt timestamptz;
    parsed_date date;
BEGIN
    IF raw_value IS NULL OR raw_value = '' OR raw_value = '0' THEN
        RETURN;
    END IF;
    text_value := btrim(raw_value);
    IF text_value = '' THEN
        RETURN;
    END IF;
    IF text_value ~ '^-?[0-9]+(\.0+)?$' THEN
        raw_ms := split_part(text_value, '.', 1)::bigint;
        IF raw_ms > 10000000000 THEN
            base_ms := raw_ms;
        ELSE
            base_ms := raw_ms * 1000;
        END IF;
        sec := floor(base_ms::numeric / 1000)::bigint;
        rem := base_ms - sec * 1000;
        pub := to_timestamp(sec::double precision) + (rem * interval '1 millisecond');
        utc_ts := pub AT TIME ZONE 'UTC';
        site_ts := pub AT TIME ZONE site_tz_name;
        sh_ts := pub AT TIME ZONE 'Asia/Shanghai';
        published_at := pub;
        IF utc_ts::time = time '16:00:00' AND sh_ts::time = time '00:00:00' THEN
            source_tz := 'Asia/Shanghai';
            local_date := sh_ts::date;
            date_precision := 'date_only';
        ELSIF site_ts::time = time '00:00:00' THEN
            source_tz := site_tz_name;
            local_date := site_ts::date;
            date_precision := 'date_only';
        ELSIF utc_ts::time = time '00:00:00' THEN
            source_tz := 'UTC';
            local_date := utc_ts::date;
            date_precision := 'date_only';
        ELSIF utc_ts::time IN (time '04:00:00', time '05:00:00') THEN
            source_tz := 'UTC';
            local_date := utc_ts::date;
            date_precision := 'date_only';
        ELSE
            source_tz := 'UTC';
            local_date := site_ts::date;
            date_precision := 'timestamp';
        END IF;
        RETURN NEXT;
        RETURN;
    END IF;
    IF text_value ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN
        BEGIN
            parsed_date := text_value::date;
        EXCEPTION WHEN others THEN
            RETURN;
        END;
        published_at := parsed_date::timestamp AT TIME ZONE 'UTC';
        source_tz := 'UTC';
        local_date := parsed_date;
        date_precision := 'date_only';
        RETURN NEXT;
        RETURN;
    END IF;
    IF text_value ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{1,6})?)?(Z|[+-][0-9]{2}:?[0-9]{2})?$' THEN
        dt_text := text_value;
        IF right(dt_text, 1) = 'Z' THEN
            dt_text := left(dt_text, length(dt_text) - 1) || '+00:00';
        END IF;
        IF dt_text ~ '[+-][0-9]{4}$' THEN
            dt_text := left(dt_text, length(dt_text) - 2) || ':' || right(dt_text, 2);
        END IF;
        BEGIN
            IF dt_text ~ '(Z|[+-][0-9]{2}:[0-9]{2})$' THEN
                parsed_dt := dt_text::timestamptz;
            ELSE
                parsed_dt := dt_text::timestamp AT TIME ZONE 'UTC';
            END IF;
        EXCEPTION WHEN others THEN
            RETURN;
        END;
        published_at := parsed_dt;
        source_tz := 'UTC';
        local_date := (parsed_dt AT TIME ZONE site_tz_name)::date;
        date_precision := 'timestamp';
        RETURN NEXT;
        RETURN;
    END IF;
    RETURN;
END;
$$;

COMMENT ON FUNCTION stg.decode_sellersprite_own_review_date(text, text) IS
    '还原卖家精灵评论date字段：毫秒/秒数值（含空白/负数/.0）与ISO日期/时间字符串，输出UTC时刻/来源时区/站点当地日期/精度；与Python decode_own_review_date同规则';

UPDATE stg.sellersprite_own_parent_review AS r
SET
    published_at = d.published_at,
    raw_date = CASE WHEN d.date_precision IS NOT NULL
                    THEN btrim(src.payload->>'date') END,
    source_tz = d.source_tz,
    local_date = d.local_date,
    date_precision = d.date_precision
FROM stg.sellersprite_own_parent_review AS src
LEFT JOIN LATERAL stg.decode_sellersprite_own_review_date(
    src.payload->>'date', src.marketplace
) AS d ON true
WHERE r.marketplace = src.marketplace
  AND r.parent_asin = src.parent_asin
  AND r.review_fingerprint = src.review_fingerprint;

ALTER TABLE stg.sellersprite_own_parent_review
    DROP CONSTRAINT IF EXISTS chk_sellersprite_own_review_date_precision;
ALTER TABLE stg.sellersprite_own_parent_review
    ADD CONSTRAINT chk_sellersprite_own_review_date_precision
    CHECK (date_precision IS NULL OR date_precision IN ('date_only', 'timestamp'));

CREATE INDEX IF NOT EXISTS idx_sellersprite_own_parent_review_parent_local_date
    ON stg.sellersprite_own_parent_review
       (marketplace, parent_asin, local_date DESC);
CREATE INDEX IF NOT EXISTS idx_sellersprite_own_parent_review_local_date
    ON stg.sellersprite_own_parent_review (local_date DESC, parent_asin);

COMMENT ON TABLE stg.sellersprite_own_parent_review IS
    '卖家精灵自家父ASIN近期评论（Amazon产品家族聚合，只到父ASIN维度）；不保存评论人姓名/个人标识，不可并入领星dwd.fact_product_review';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.marketplace IS
    'Amazon站点代码：US（美国站）/UK（英国站）；不能跨站点合并父ASIN';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.review_date IS
    '兼容旧口径：由接口毫秒时间戳直接换算的 UTC 日期（仅用于历史兼容与指纹计算；展示/按日统计请用 local_date）';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.published_at IS
    '接口原始毫秒时间戳对应的 UTC 时刻（真实发表时刻；日期型样本为合成零点，见 date_precision/source_tz）';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.raw_date IS
    '接口 payload->>date 的原始值文本（通常为毫秒时间戳），保留用于核验与重算';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.source_tz IS
    '原始时间戳编码/解释所用时区：Asia/Shanghai（16:00 UTC 日期型主样本）、America/Los_Angeles、Europe/London、UTC；真时间戳与04:00/05:00 UTC未知零点样本为 UTC';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.local_date IS
    '站点展示/统计用当地日期：日期型样本按推断编码时区的日期还原前台日期；真时间戳按站点时区（US=America/Los_Angeles、UK=Europe/London，含夏令时）换算';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.date_precision IS
    '日期精度：date_only（接口给的是日期，编码为某时区零点或04:00/05:00 UTC未知零点，无真实时刻）/ timestamp（真实时间戳，按站点当地日期换算）';
COMMENT ON COLUMN stg.sellersprite_own_parent_review.is_backfill IS
    '是否历史/迟到补录：迁移 148 的 90 天回填及补录模式写入为 true；每日同步中首次发现于原发表日之后（local_date 早于目标日）的迟到评论为 true；已有行保留首次标记';

-- ---------------------------------------------------------------------------
-- 2. 跟踪清单：可维护的自有父 ASIN 清单（工作台/其他程序/CLI 均可写入）
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS mdm.sellersprite_own_review_target (
    marketplace text NOT NULL,
    parent_asin text NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    effective_from date NOT NULL DEFAULT current_date,
    source text NOT NULL DEFAULT 'manual',
    note text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    updated_by text,
    last_attempt_at timestamptz,
    PRIMARY KEY (marketplace, parent_asin),
    CHECK (marketplace IN ('US', 'UK')),
    CHECK (btrim(parent_asin) <> '')
);

ALTER TABLE mdm.sellersprite_own_review_target
    ADD COLUMN IF NOT EXISTS last_attempt_at timestamptz;

CREATE INDEX IF NOT EXISTS idx_sellersprite_own_review_target_enabled
    ON mdm.sellersprite_own_review_target (enabled, marketplace, parent_asin);

COMMENT ON TABLE mdm.sellersprite_own_review_target IS
    '卖家精灵自家父ASIN评论每日采集跟踪清单；每日任务只按本清单逐父体逐日生成状态，清单为空必须显式失败而不是静默跳过';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.marketplace IS
    'Amazon站点代码：US/UK；与父ASIN共同组成唯一键';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.parent_asin IS
    '跟踪的自家父ASIN（Amazon产品家族）；必须匹配 Amazon 父体ASIN格式';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.enabled IS
    '是否启用；false 表示暂停每日抓取（历史状态保留，不再生成新状态行）';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.effective_from IS
    '生效起始日期（按站点当地自然日解释，如 US=America/Los_Angeles）；早于该日期的每日窗口不因本清单项生成新状态；CLI 默认写站点当地昨天';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.source IS
    '清单来源：manual/CLI、workbench、candidate（候选导入）等，仅用于审计';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.note IS
    '人工备注（如跟踪原因、优先级、暂停原因）';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.created_at IS
    '首次写入清单时间';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.updated_at IS
    '最近更新时间';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.updated_by IS
    '最近更新人/程序标识（可选）';
COMMENT ON COLUMN mdm.sellersprite_own_review_target.last_attempt_at IS
    '最近一次实际发起抓取尝试的时间（无论成功/失败/partial 都刷新）；每日任务按从未尝试优先+最旧尝试优先轮转，避免长期失败父体霸占额度';

-- ---------------------------------------------------------------------------
-- 3. 每日采集状态：marketplace + parent_asin + local_date
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION dws.valid_sellersprite_star_counts(
    sc jsonb,
    total integer,
    low integer
)
RETURNS boolean
LANGUAGE sql
IMMUTABLE
AS $func$
    SELECT CASE
        WHEN sc IS NULL OR jsonb_typeof(sc) <> 'object' THEN false
        ELSE COALESCE((
            SELECT count(*) = 5
               AND array_agg(e.key ORDER BY e.key) = ARRAY['1', '2', '3', '4', '5']
               AND bool_and(e.value ~ '^[0-9]+$')
               AND sum(CASE WHEN e.value ~ '^[0-9]+$'
                            THEN e.value::numeric ELSE 0 END) = total
               AND sum(CASE WHEN e.value ~ '^[0-9]+$' AND e.key IN ('1', '2', '3')
                            THEN e.value::numeric ELSE 0 END) = low
            FROM jsonb_each_text(sc) AS e(key, value)
        ), false)
    END
$func$;

COMMENT ON FUNCTION dws.valid_sellersprite_star_counts(jsonb, integer, integer) IS
    '校验 complete 行的 star_counts：必须恰好含1..5五个非负整数键，总和=new_review_count且1..3星之和=low_star_count';

CREATE TABLE IF NOT EXISTS dws.sellersprite_own_parent_review_daily (
    marketplace text NOT NULL,
    parent_asin text NOT NULL,
    local_date date NOT NULL,
    business_tz text NOT NULL,
    new_review_count integer,
    low_star_count integer,
    star_counts jsonb,
    coverage_status text NOT NULL,
    reason text,
    covered_until date,
    last_success_at timestamptz,
    source text NOT NULL DEFAULT 'sellersprite_mcp:review',
    batch_id text,
    pages_done integer NOT NULL DEFAULT 0,
    source_total integer,
    expected_start_date date NOT NULL,
    expected_end_date date NOT NULL,
    observed_oldest_date date,
    observed_newest_date date,
    fetched_rows integer NOT NULL DEFAULT 0,
    detail_rows integer,
    natural_end boolean NOT NULL DEFAULT false,
    crossed_date_cutoff boolean NOT NULL DEFAULT false,
    reconciled boolean NOT NULL DEFAULT false,
    previous_coverage_status text,
    previous_reason text,
    previous_new_review_count integer,
    previous_low_star_count integer,
    previous_star_counts jsonb,
    revision integer NOT NULL DEFAULT 1,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (marketplace, parent_asin, local_date),
    CHECK (marketplace IN ('US', 'UK')),
    CHECK (btrim(parent_asin) <> ''),
    CHECK (coverage_status IN ('complete', 'in_progress', 'partial', 'failed', 'unknown')),
    CHECK (
        (coverage_status = 'complete'
         AND new_review_count IS NOT NULL
         AND low_star_count IS NOT NULL
         AND star_counts IS NOT NULL)
        OR
        (coverage_status <> 'complete'
         AND new_review_count IS NULL
         AND low_star_count IS NULL
         AND star_counts IS NULL)
    ),
    CHECK (new_review_count IS NULL OR new_review_count >= 0),
    CHECK (low_star_count IS NULL OR low_star_count >= 0),
    CHECK (pages_done >= 0),
    CHECK (source_total IS NULL OR source_total >= 0),
    CHECK (star_counts IS NULL OR jsonb_typeof(star_counts) = 'object')
);

CREATE INDEX IF NOT EXISTS idx_sellersprite_own_parent_review_daily_date
    ON dws.sellersprite_own_parent_review_daily
       (marketplace, local_date DESC, coverage_status);
CREATE INDEX IF NOT EXISTS idx_sellersprite_own_parent_review_daily_parent
    ON dws.sellersprite_own_parent_review_daily
       (marketplace, parent_asin, local_date DESC);

ALTER TABLE dws.sellersprite_own_parent_review_daily
    DROP CONSTRAINT IF EXISTS chk_sellersprite_own_daily_star_counts_shape;
ALTER TABLE dws.sellersprite_own_parent_review_daily
    ADD CONSTRAINT chk_sellersprite_own_daily_star_counts_shape
    CHECK (
        coverage_status <> 'complete'
        OR dws.valid_sellersprite_star_counts(
            star_counts, new_review_count, low_star_count
        )
    );

COMMENT ON TABLE dws.sellersprite_own_parent_review_daily IS
    '卖家精灵自家父ASIN评论每日采集状态（按站点+父ASIN+当地日期）；完整只证明本次翻页覆盖到该当地日且对账一致，不证明 Amazon 没有更多评论（上游本身文本评论少于评分总数）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.marketplace IS
    'Amazon站点代码：US/UK';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.parent_asin IS
    '自家父ASIN（Amazon产品家族）；状态粒度为站点+父ASIN+当地日期';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.local_date IS
    '评论当地日期（站点展示日期口径，见 stg.local_date）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.business_tz IS
    '业务时区：US=America/Los_Angeles、UK=Europe/London；“当地日已结束”按该时区判断';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.new_review_count IS
    '该当地日期的文本评论数（去重指纹计数）；仅 coverage_status=complete 时有值，可为真实 0；其他状态必须 NULL';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.low_star_count IS
    '该当地日期 1~3 星低星评论数（仅文字评论）；仅 complete 时有值，其他状态 NULL';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.star_counts IS
    '1~5 星各档数量 JSON，形如 {"1":0,"2":1,"3":0,"4":2,"5":3}；仅 complete 时有值、恰好含1..5五个非负整数键且总和=new_review_count、1..3星之和=low_star_count（CHECK 校验），其他状态 NULL';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.coverage_status IS
    '覆盖状态枚举：complete=完整（当地日已结束+翻页自然停止或越过该日+明细对账一致）、in_progress=当地日尚未结束、partial=部分覆盖/被页数或额度截断、failed=读取失败、unknown=未抓取或清单缺失';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.reason IS
    '状态原因说明（如“当地日尚未结束”“翻页未覆盖该日期”“读取失败: ...”“接口total与已抓取条数不一致”）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.covered_until IS
    '本批次该父ASIN已证明完整覆盖到的最新当地日期（失败/未抓取时保留上次值）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.last_success_at IS
    '该当地日期最近一次达到 complete 并成功写入的时间；非 complete 时保留历史成功时间';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.source IS
    '状态来源标识（默认 sellersprite_mcp:review）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.batch_id IS
    '写入批次标识（同步运行ID+站点+父ASIN），用于追溯每轮抓取';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.pages_done IS
    '本批次该父ASIN实际完成请求的页数';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.source_total IS
    '接口返回的 total（文本评论总数）；可能缺失；仅作完整性与对账证据';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.expected_start_date IS
    '本轮应查窗口起始当地日期（含）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.expected_end_date IS
    '本轮应查窗口截止当地日期（含，通常为昨日）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.observed_oldest_date IS
    '本轮实际返回评论中的最旧当地日期（范围证据）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.observed_newest_date IS
    '本轮实际返回评论中的最新当地日期（范围证据）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.fetched_rows IS
    '本轮接口实际返回的原始条目数（含窗口外条目）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.detail_rows IS
    '写入/对账后 stg 明细表中该当地日期的行数';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.natural_end IS
    '本轮是否自然翻到末页/接口total（hasNextPage=false 或 page>=pages 或返回条数达到total）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.crossed_date_cutoff IS
    '本轮是否已翻到早于应查窗口起点的评论（按原始UTC时刻单调水位判断，避免UK日期混排提前停止）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.reconciled IS
    '明细对账是否一致：本次抓取的不同指纹数 = 库内该日期明细行数（complete 必须 true）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.previous_coverage_status IS
    '上一次状态变更前的 coverage_status，用于恢复/更正留痕';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.previous_reason IS
    '上一次状态变更前的原因，用于恢复/更正留痕';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.previous_new_review_count IS
    '上一次计数/状态变更前的文本评论数（恢复或迟到评论修正时留痕）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.previous_low_star_count IS
    '上一次计数/状态变更前的低星数（1~3星）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.previous_star_counts IS
    '上一次计数/状态变更前的1~5星分布JSON；仅在状态或计数变化时记录';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.revision IS
    '该主键行状态/计数变更版本号，首次写入为 1，每次状态或计数变化 +1';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.first_seen_at IS
    '该站点+父ASIN+当地日期状态首次生成时间（重跑/恢复不清空）';
COMMENT ON COLUMN dws.sellersprite_own_parent_review_daily.updated_at IS
    '该状态行最近更新时间';

-- 登记每日任务（不自动安装 timer；模板见 deploy/systemd/company-sellersprite-own-reviews-daily.*）。
INSERT INTO meta.sync_job (
    source_code, job_code, job_name, endpoint, target_table,
    schedule_expression, enabled, settings
)
VALUES (
    'sellersprite', 'sellersprite_own_parent_reviews_daily',
    '卖家精灵自家父ASIN评论每日状态同步',
    'https://mcp.sellersprite.com/mcp',
    'dws.sellersprite_own_parent_review_daily',
    '每天16:05 Asia/Shanghai（模板，待安装）', true,
    '{"scope":"own_parent_reviews_only","parent_asin_only":true,"mode":"daily","tracking_table":"mdm.sellersprite_own_review_target","recheck_days":7,"default_max_requests":120,"monthly_report_reserve":0,"monthly_budget":4000,"protected_reserve":200,"monthly_report_stopped_by_owner":true,"do_not_merge_with_lingxing_reviews":true}'::jsonb
)
ON CONFLICT (job_code) DO UPDATE
SET job_name = EXCLUDED.job_name,
    endpoint = EXCLUDED.endpoint,
    target_table = EXCLUDED.target_table,
    schedule_expression = EXCLUDED.schedule_expression,
    enabled = true,
    settings = EXCLUDED.settings,
    updated_at = now();

-- ---------------------------------------------------------------------------
-- 4. 视图：保留 148 的 13 列顺序，末尾追加站点/日期口径列
-- ---------------------------------------------------------------------------

CREATE OR REPLACE VIEW ads_cn."父ASIN近期评论" AS
SELECT
    parent_asin AS "父ASIN",
    COALESCE(local_date, review_date) AS "评价日期",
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
    last_seen_at AS "最近同步时间",
    marketplace AS "站点",
    COALESCE(local_date, review_date) AS "当地日期",
    review_date AS "UTC日期",
    published_at AS "原始时间戳",
    raw_date AS "原始日期值",
    date_precision AS "日期精度",
    source_tz AS "来源时区",
    is_backfill AS "是否历史补录"
FROM stg.sellersprite_own_parent_review;

COMMENT ON VIEW ads_cn."父ASIN近期评论" IS
    '卖家精灵补充的自有父ASIN近期评论（只到父ASIN维度，Amazon产品家族聚合）；不能归因到子ASIN/MSKU/店铺，不可并入领星商品评价事实，需与领星Review分开展示；评价日期/当地日期使用还原后的当地日期口径';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."父ASIN" IS
    '自家父ASIN；同一条评论可能覆盖多个变体，无法对应单个子ASIN';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."评价日期" IS
    '评价当地日期（与“当地日期”同值；日期型样本还原前台展示日期，真时间戳按站点时区换算）；不再使用旧 UTC 日期';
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
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."站点" IS
    'Amazon站点代码：US（美国站）/UK（英国站）；跨站点不可直接合并父ASIN';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."当地日期" IS
    '站点展示/统计用当地日期；US/UK 站点各自当地日期，日期型样本按推断编码时区还原前台日期';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."UTC日期" IS
    '兼容字段：旧 review_date（由原始毫秒时间戳直接换算的 UTC 日期），仅用于对账旧数据';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."原始时间戳" IS
    '接口原始毫秒时间戳对应的 UTC timestamptz；日期型样本为合成零点，不代表真实发表时刻';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."原始日期值" IS
    '接口 payload->>date 的原始值文本（通常为毫秒时间戳），用于核验与重算';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."日期精度" IS
    'date_only=来源仅提供日期（编码为零点，或 04:00/05:00 UTC 未知零点样本）/ timestamp=来源为真实时间戳';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."来源时区" IS
    '解释原始时间戳所用时区（Asia/Shanghai 主样本、站点时区或 UTC）';
COMMENT ON COLUMN ads_cn."父ASIN近期评论"."是否历史补录" IS
    'true=迁移/回填或迟到补录写入；false=每日同步在目标日期当日发现';

CREATE OR REPLACE VIEW ads.sellersprite_own_parent_review_daily AS
SELECT
    marketplace,
    parent_asin,
    local_date,
    business_tz,
    new_review_count,
    low_star_count,
    star_counts,
    coverage_status,
    reason,
    covered_until,
    last_success_at,
    source,
    batch_id,
    pages_done,
    source_total,
    expected_start_date,
    expected_end_date,
    observed_oldest_date,
    observed_newest_date,
    fetched_rows,
    detail_rows,
    natural_end,
    crossed_date_cutoff,
    reconciled,
    previous_coverage_status,
    previous_reason,
    previous_new_review_count,
    previous_low_star_count,
    previous_star_counts,
    revision,
    first_seen_at,
    updated_at
FROM dws.sellersprite_own_parent_review_daily;

COMMENT ON VIEW ads.sellersprite_own_parent_review_daily IS
    'SellerSprite own parent-ASIN review daily coverage status (per marketplace+parent+local_date); complete means paging covered that day and reconciled to stg details, not that Amazon has no more reviews';

CREATE OR REPLACE VIEW ads_cn."父ASIN评论每日状态" AS
SELECT
    marketplace AS "站点",
    parent_asin AS "父ASIN",
    local_date AS "当地日期",
    business_tz AS "业务时区",
    new_review_count AS "新增评论数",
    low_star_count AS "低星数(1-3星)",
    (star_counts ->> '1')::integer AS "一星数",
    (star_counts ->> '2')::integer AS "二星数",
    (star_counts ->> '3')::integer AS "三星数",
    (star_counts ->> '4')::integer AS "四星数",
    (star_counts ->> '5')::integer AS "五星数",
    CASE coverage_status
        WHEN 'complete' THEN '完整'
        WHEN 'in_progress' THEN '进行中'
        WHEN 'partial' THEN '部分覆盖'
        WHEN 'failed' THEN '失败'
        ELSE '未知'
    END AS "覆盖状态",
    coverage_status AS "状态枚举",
    reason AS "原因",
    covered_until AS "已覆盖至",
    last_success_at AS "最近成功时间",
    source AS "来源",
    batch_id AS "批次ID",
    pages_done AS "已翻页数",
    source_total AS "接口总数",
    expected_start_date AS "应查起始日",
    expected_end_date AS "应查截止日",
    observed_oldest_date AS "实查最旧日期",
    observed_newest_date AS "实查最新日期",
    fetched_rows AS "本次抓取条数",
    detail_rows AS "库内明细条数",
    natural_end AS "是否自然翻完",
    crossed_date_cutoff AS "是否越过应查起点",
    reconciled AS "是否对账一致",
    previous_coverage_status AS "修正前状态",
    previous_reason AS "修正前原因",
    previous_new_review_count AS "修正前新增评论数",
    previous_low_star_count AS "修正前低星数",
    (previous_star_counts ->> '1')::integer AS "修正前一星数",
    (previous_star_counts ->> '2')::integer AS "修正前二星数",
    (previous_star_counts ->> '3')::integer AS "修正前三星数",
    (previous_star_counts ->> '4')::integer AS "修正前四星数",
    (previous_star_counts ->> '5')::integer AS "修正前五星数",
    revision AS "版本号",
    first_seen_at AS "首次生成时间",
    updated_at AS "最近更新时间"
FROM dws.sellersprite_own_parent_review_daily;

COMMENT ON VIEW ads_cn."父ASIN评论每日状态" IS
    '卖家精灵自家父ASIN评论每日采集状态（按站点+父ASIN+当地日期）；只有覆盖状态=完整才填计数（可为真实0），其他状态计数为空并写明原因；完整只证明翻页覆盖到该日且明细对账一致，不代表Amazon没有更多评论（上游限制）';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."站点" IS
    'Amazon站点代码：US/UK';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."父ASIN" IS
    '自家父ASIN（产品家族聚合粒度）';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."当地日期" IS
    '评论当地日期（站点展示日期口径）';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."业务时区" IS
    '判断“当地日是否结束”的业务时区（US=America/Los_Angeles、UK=Europe/London）';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."新增评论数" IS
    '该当地日期文本评论数；仅覆盖状态=完整时有值，可为真实0；其他状态为空';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."低星数(1-3星)" IS
    '该当地日期1~3星低星评论数；仅完整时有值';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."一星数" IS
    '该当地日期1星评论数；仅完整时有值';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."二星数" IS
    '该当地日期2星评论数；仅完整时有值';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."三星数" IS
    '该当地日期3星评论数；仅完整时有值';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."四星数" IS
    '该当地日期4星评论数；仅完整时有值';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."五星数" IS
    '该当地日期5星评论数；仅完整时有值';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."覆盖状态" IS
    '中文覆盖状态：完整/进行中/部分覆盖/失败/未知';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."状态枚举" IS
    '英文枚举：complete/in_progress/partial/failed/unknown';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."原因" IS
    '状态原因（非完整时必有说明；完整时为空）';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."已覆盖至" IS
    '该父体本批次已证明完整覆盖到的最新当地日期';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."最近成功时间" IS
    '该日期最近一次成功达到完整状态的时间';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."来源" IS
    '状态来源';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."批次ID" IS
    '同步批次标识';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."已翻页数" IS
    '本批次实际请求页数';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."接口总数" IS
    '接口返回的评论 total（文本评论总数，可能为空）';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."应查起始日" IS
    '本轮应查窗口起始当地日期';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."应查截止日" IS
    '本轮应查窗口截止当地日期';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."实查最旧日期" IS
    '本轮实际返回评论的最旧当地日期';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."实查最新日期" IS
    '本轮实际返回评论的最新当地日期';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."本次抓取条数" IS
    '本轮接口实际返回条目数';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."库内明细条数" IS
    '对账时库内该日期明细行数';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."是否自然翻完" IS
    '是否翻到末页或接口total';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."是否越过应查起点" IS
    '是否已翻到早于应查窗口起点的评论（证明窗口内已覆盖）';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."是否对账一致" IS
    '本次抓取不同指纹数是否等于库内该日期明细行数';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."修正前状态" IS
    '上一次状态变更前的英文状态（恢复/更正留痕）';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."修正前原因" IS
    '上一次状态变更前的原因';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."修正前新增评论数" IS
    '上一次状态/计数变更前的文本评论数';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."修正前低星数" IS
    '上一次状态/计数变更前的低星数（1~3星）';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."修正前一星数" IS
    '上一次状态/计数变更前的1星数；无旧值时为NULL';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."修正前二星数" IS
    '上一次状态/计数变更前的2星数；无旧值时为NULL';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."修正前三星数" IS
    '上一次状态/计数变更前的3星数；无旧值时为NULL';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."修正前四星数" IS
    '上一次状态/计数变更前的4星数；无旧值时为NULL';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."修正前五星数" IS
    '上一次状态/计数变更前的5星数；无旧值时为NULL';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."版本号" IS
    '状态/计数变更版本号，首次为1';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."首次生成时间" IS
    '该日期状态首次生成时间';
COMMENT ON COLUMN ads_cn."父ASIN评论每日状态"."最近更新时间" IS
    '该日期状态最近更新时间';

-- ---------------------------------------------------------------------------
-- 5. 授权
-- ---------------------------------------------------------------------------

GRANT SELECT, INSERT, UPDATE, DELETE ON stg.sellersprite_own_parent_review TO rw_sync;
GRANT SELECT, INSERT, UPDATE, DELETE ON mdm.sellersprite_own_review_target TO rw_sync;
GRANT SELECT, INSERT, UPDATE, DELETE ON dws.sellersprite_own_parent_review_daily TO rw_sync;
GRANT SELECT ON mdm.sellersprite_own_review_target TO rw_app, ro_codex, ro_all;
GRANT SELECT ON ads.sellersprite_own_parent_review_daily TO ro_metabase, ro_codex, ro_all;
GRANT SELECT ON ads_cn."父ASIN近期评论" TO ro_metabase, ro_codex, ro_all;
GRANT SELECT ON ads_cn."父ASIN评论每日状态" TO ro_metabase, ro_codex, ro_all;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ro_colleague') THEN
        GRANT SELECT ON ads.sellersprite_own_parent_review_daily TO ro_colleague;
        GRANT SELECT ON ads_cn."父ASIN近期评论" TO ro_colleague;
        GRANT SELECT ON ads_cn."父ASIN评论每日状态" TO ro_colleague;
    END IF;
END
$$;

COMMIT;
