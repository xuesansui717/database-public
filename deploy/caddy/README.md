# Caddy 站点片段说明

本目录**不再保存** `bi.example.com.caddy` 副本。

`bi.example.com` 是共享站点：数据平台只占用 `/feishu/*`（飞书 BI 网关
`127.0.0.1:8010`）和默认 `127.0.0.1:3000`（Metabase），图片侵权项目的图片服务还占用
`/image-gen/*`（反代 `127.0.0.1:8180`）。本仓原先的副本只有 `/feishu/*` 和默认路由，
缺少 `/image-gen/*`，与线上完整版不一致，2026-12-17 去重时移除。

## 权威来源

完整站点片段的权威文件在图片侵权项目：

- 本地：`/home/user/Desktop/跃志有纬/运营/图片侵权版本/server/nano-banana-service/deploy/bi.example.com.caddy`
- 生产：`/etc/caddy/sites/bi.example.com.caddy`

该文件同时保留 `/image-gen/*`、`/feishu/*` 与默认 `127.0.0.1:3000` 三条路由。
同机 Agent 项目的 Caddyfile 必须保留 `import /etc/caddy/sites/*.caddy`，否则覆盖后
会丢掉整个站点片段（见 `docs/runbooks/Metabase部署运行手册.md`）。

2026-12-17 的本地审计未连生产，只依据两份本地副本与图片服务文档（`.env.example`
明确使用 `https://bi.example.com/image-gen`、README 标明生产监听 `127.0.0.1:8180`）
判断图片侵权项目的副本是完整版；若线上 `/etc/caddy/sites/bi.example.com.caddy` 还有
两项副本之外的额外路由，以生产为准回填源项目仓库。修改路由只改源项目仓库并同步生产。
