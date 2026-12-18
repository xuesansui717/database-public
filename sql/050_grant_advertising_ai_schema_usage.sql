-- 050_grant_advertising_ai_schema_usage.sql
-- 049 已对广告 ADS 视图授予 SELECT；补充 ro_ai 访问所需的 schema USAGE。
-- USAGE 不会扩大到其他对象，未单独授予 SELECT 的视图仍不可读。

BEGIN;

GRANT USAGE ON SCHEMA ads, ads_cn TO ro_ai;
GRANT SELECT ON ads.advertising_campaign_daily, ads.advertising_msku_daily TO ro_ai;
GRANT SELECT ON ads_cn."广告活动日报", ads_cn."广告商品日报" TO ro_ai;

COMMIT;
