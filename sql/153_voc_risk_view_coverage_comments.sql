-- 153_voc_risk_view_coverage_comments.sql
--
-- 更正买家之声视图 COMMENT 中的店铺覆盖表述：原 152 给 ads_cn."买家之声历史"
-- 写的「当前采集仅覆盖一个店铺」已过时，实测最新快照覆盖 3 个店铺
-- （sid 4424 Arolina-US / 4446 Mojituo-US / 4833 HOZIY-US，2026-12-16 共 7,471 行）。
-- 本迁移只更新 COMMENT，不改视图定义、表结构、数据与授权；回滚为重新执行旧 COMMENT。
-- 执行：data_platform.py migrate 153。

BEGIN;

COMMENT ON VIEW ads.voc_risk_history IS
    '买家之声/NCX 每日历史快照（全部 snapshot_date，不取最新一天）；粒度=快照日期+店铺+MSKU(+ASIN/FNSKU)，'
    '字段与风险等级口径同 ads.voc_risk_monitor；比率按 0~1 保存，保留不满意订单数/订单总数避免小样本误导；'
    '目前领星接口仅返回 3 个店铺（Arolina-US、HOZIY-US、Mojituo-US），接口未返回不代表没风险';

COMMENT ON VIEW ads_cn."买家之声历史" IS
    '买家之声/NCX 每日历史快照（中文入口，全部快照日期；看最新一天请用「买家之声风险清单」）；'
    '列与口径同「买家之声风险清单」；目前领星接口仅返回 3 个店铺（Arolina-US、HOZIY-US、Mojituo-US），'
    '接口未返回不代表没风险';

COMMENT ON VIEW ads.voc_risk_monitor IS
    '最新买家之声快照的运营风险清单，保留样本订单数避免小样本率值误导；'
    '目前领星接口仅返回 3 个店铺（Arolina-US、HOZIY-US、Mojituo-US），接口未返回不代表没风险';

COMMENT ON VIEW ads_cn."买家之声风险清单" IS
    '买家之声 VOC 风险监控：NCX 与退货率为 0~1 比率，展示时乘 100；'
    '目前领星接口仅返回 3 个店铺（Arolina-US、HOZIY-US、Mojituo-US），接口未返回不代表没风险';

COMMIT;
