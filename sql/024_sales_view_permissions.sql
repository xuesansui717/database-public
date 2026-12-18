-- 024_sales_view_permissions.sql
-- 补齐新建销量数据产品的角色权限，并修正后续 ADS 默认权限。

BEGIN;

GRANT USAGE ON SCHEMA ads, ads_cn TO rw_sync, rw_app, ro_metabase, ro_ai;
GRANT SELECT ON ads.sales_daily TO rw_sync, rw_app, ro_metabase, ro_ai;
GRANT SELECT ON ads_cn."销售日报" TO rw_sync, rw_app, ro_metabase, ro_ai;

ALTER DEFAULT PRIVILEGES IN SCHEMA ads
    GRANT SELECT ON TABLES TO rw_sync, rw_app, ro_metabase, ro_ai;
ALTER DEFAULT PRIVILEGES IN SCHEMA ads_cn
    GRANT SELECT ON TABLES TO rw_sync, rw_app, ro_metabase, ro_ai;

COMMIT;
