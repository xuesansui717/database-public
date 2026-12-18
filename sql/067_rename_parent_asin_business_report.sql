-- 将父 ASIN 业务日报改为业务方确认的中文表名，保留原表数据、主键、索引和权限。
BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_class AS c
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE n.nspname = '业务'
          AND c.relname = '商品运营日报'
          AND c.relkind IN ('r', 'p')
    ) AND NOT EXISTS (
        SELECT 1
        FROM pg_class AS c
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE n.nspname = '业务'
          AND c.relname = '业务报告（父ASIN）'
          AND c.relkind IN ('r', 'p')
    ) THEN
        ALTER TABLE "业务"."商品运营日报"
            RENAME TO "业务报告（父ASIN）";
    END IF;
END
$$;

COMMENT ON TABLE "业务"."业务报告（父ASIN）" IS
    '美国站点亚马逊销售与流量业务报告，粒度为日期+店铺+站点+父ASIN；百分比字段按0到1保存，销售额为USD';

COMMIT;
