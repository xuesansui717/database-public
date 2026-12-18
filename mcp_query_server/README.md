# mcp_query_server — 公司数据仓库只读查询 MCP 服务器

让任何 AI 会话（Orca bot、Claude Code、Codex 等）挂载本 MCP 服务器后，
**自助只读查询公司数据仓库**（阿里云 RDS PostgreSQL，库 `company_data`），
不再需要人工贴 `docs/runbooks/codex-数据库只读访问提示词.md`、手工建隧道。

事项 #102，2026-12-11。与 `bi_bridge/` 并列，不进生产部署；
ECS `203.0.113.20` 只作 SSH 隧道端点，不在服务器上安装/修改任何东西。

## 暴露的工具（4 个）

| 工具 | 作用 | 关键约束 |
|---|---|---|
| `catalog` | 列出可读业务入口（默认 `ads_cn` 中文视图 + `业务` 中文表；`include_ads=true` 加英文 `ads`），每个带一句话业务说明 | 说明来自本目录 `descriptions.py` 人工表 > 数据库注释 > 兜底 |
| `describe` | 看某张表的列名、类型、注释与最多 5 行示例 | 支持 `ads_cn."销售日报"` / 裸表名（按 ads_cn>业务>ads 解析） |
| `query` | 执行只读 SELECT / WITH / EXPLAIN | 单条语句；60 秒超时；超 500 行自动截断并说明；单格超 8000 字符也会截断并标注 |
| `freshness` | 读 `业务."数据更新状态"`，各模块最近成功时间与数据截至日期 | 查『最近数据』前先调这个 |

查询纪律已写进各工具 description（AI 会自动看到）：明细必带 LIMIT、中文表名要
双引号、金额保留原币不跨币种相加、`业务."商品销售库存总览"` 的国内库存不能
跨店铺/子ASIN 汇总、先看 freshness 再查数。

## 安装依赖

依赖很少，直接装进项目 venv（已在当前环境装好，其他机器按此执行）：

```bash
cd /home/user/code/数据库
.venv/bin/pip install "mcp>=2,<3" "psycopg[binary]>=3.2,<4" "python-dotenv>=1.0,<2" pytest
```

注意：`mcp` 2.x 与 1.x 的导入路径不同（v2 为 `from mcp.server import MCPServer`）。
本项目仓库根 `requirements.txt` 未加 mcp（避免影响生产同步机的部署体积），
本目录依赖单独按上面命令安装。

## .env 配置（只写变量名，值在项目根 `.env`，已 gitignore）

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `PWD_RO_CODEX` | ✅ | — | ro_codex 密码；**只从环境变量读，不得进代码/日志/git** |
| `RDS_HOST` | ✅ | — | RDS 内网地址（隧道转发目标） |
| `RDS_PORT` | | 5432 | |
| `RDS_DATABASE` | | company_data | |
| `RDS_CODEX_USER` | | ro_codex | 默认即只读代理账号 |
| `SSH_HOST` | | 203.0.113.20 | 隧道端点 ECS |
| `SSH_USER` | | root | 需本机到该主机的免密 SSH |
| `SSH_PORT` | | 22 | |
| `MCP_TUNNEL_PORT` | | 15499 | 本地隧道端口（与 runbook 一致） |
| `MCP_ROW_CAP` | | 500 | 单次查询行上限 |
| `MCP_STATEMENT_TIMEOUT_MS` | | 60000 | 单条 SQL 超时 |

`.env` 本工具只读使用，不修改、不回显内容；`config.py` 在启动时校验必填项，
缺失即退出并提示，不打印任何值。

## 挂载方式

### Orca bot

```bash
orca bot tools add \
  "/home/user/code/数据库/.venv/bin/python /home/user/code/数据库/mcp_query_server/server.py" \
  --name company-data --bot <bot名>
```

（命令是一个整体字符串；`--bot` 省略时作用于当前 bot。挂载后 `orca bot tools`
里应能看到 `company-data` 的 4 个工具。）

### Claude Code

```bash
claude mcp add company-data \
  -- /home/user/code/数据库/.venv/bin/python /home/user/code/数据库/mcp_query_server/server.py
```

（`--` 之后是启动命令；项目级用 `claude mcp add --scope project`。）

### Codex

在 `~/.codex/config.toml` 增加（把 `<仓库绝对路径>` 换成实际路径）：

```toml
[mcp_servers.company-data]
command = "<仓库绝对路径>/.venv/bin/python"
args = ["<仓库绝对路径>/mcp_query_server/server.py"]

[mcp_servers.company-data.env]
PWD_RO_CODEX = "<ro_codex 密码>"
```

`PWD_RO_CODEX` 是敏感信息，放在这里等于明文落盘，`config.toml` 建议
`chmod 600 ~/.codex/config.toml`（不要把该文件提交到任何仓库）。
验证：启动 Codex 后让它调一次 `catalog` 列一下可读入口，能返回 `ads_cn`/`业务`
对象即挂载成功。

不想配置也可以继续用 runbook 提示词方案
（`docs/runbooks/codex-数据库只读访问提示词.md`），两者不冲突。

## 安全边界

* **账号**：默认 `ro_codex`。数据库层已有护栏（迁移 102）：只读事务、60 秒
  statement_timeout、只能读 `ads` / `ads_cn` / `业务`（不可读 `serving`、
  `dwd/dws/stg/ods/meta`，也不可读含客户原话的 `ads.return_analysis_detail`）。
* **应用层双保险**（`sql_guard.py`）：只接受单条 `SELECT` / `WITH` / `EXPLAIN`
  （关键字扫描会剥离字符串、注释、引号标识符、dollar 引号，不误伤字面量；
  行注释同时认 `\n` 与 `\r` 两种结束符）；INSERT/UPDATE/DELETE/DDL/SET 等一律
  拒绝并返回清晰原因。`query` 还通过 psycopg pipeline 强制走**扩展查询协议**，
  多语句在数据库侧会直接报 `cannot insert multiple commands into a prepared
  statement`，与应用层校验互为冗余。数据库层权限拒绝会被翻译成明确提示：
  **本工具不会也不能自行提权**，需要内部层数据时向用户说明，由用户走授权流程
  （`docs/runbooks/只读账号开通与轮换.md`）。
* **结果截断**：行数上限默认 500（`MCP_ROW_CAP`）、总字符上限 200,000、
  单格上限 8,000 字符。触发任一时返回 `truncated=true` 并在 `notice` 里说明；
  单元格被截断时值本身也会带 `…[单元格已截断：原长 N 字符]` 标注。
* **隧道**（`tunnel.py`）：启动/每次调用前探测本地端口（默认 15499），已通则
  复用；不通才按 runbook 建
  `ssh -f -N -o ExitOnForwardFailure=yes -L <port>:<RDS内网host>:5432 root@203.0.113.20`。
  **只清理自己起的隧道**：记录新建进程 PID，退出/收信号时先核对命令行仍是自己
  的转发参数再 kill；端口是别人的隧道或服务时绝不清理。服务器异常断开（SIGKILL）
  会在本机留下隧道，下次启动会复用该端口；手工清理：
  `pkill -f "15499:pgm-7xv84114nbg2ybtr"`。
* **密码**：只从 `PWD_RO_CODEX` 环境变量读；任何返回文本/错误信息都会兜底做
  密码打码（`_scrub`）；代码、日志、git 里都不出现。
* **连接生命周期**：每次工具调用一条短连接，会话级再设
  `default_transaction_read_only=on` + `statement_timeout` + 空闲事务 60 秒。

## 测试

```bash
# 单元测试（不连真库、不建隧道）
.venv/bin/python -m pytest mcp_query_server/tests -q

# 真实冒烟（走 MCP 协议 → 校验 → 隧道 → ro_codex 查询全链路；
# 含 INSERT/UPDATE/DELETE/CREATE/多语句拒绝、dwd 权限拒绝、裸表名解析、
# catalog(include_ads) 覆盖检查；结束自动清理自己起的隧道）
.venv/bin/python mcp_query_server/smoke_test.py
```

2026-12-11 实测：单测 85 项全过（含 `\r` 注释绕过、隧道失败回滚、行/字符/单元格
截断回归）；冒烟 4 工具 + 5 类拒绝 + 权限边界全过，退出后无隧道残留。

## 已知边界 / 注意

* **平台支持**：仅 macOS / Linux。隧道管理与进程清理依赖 `ssh`、`ps`、POSIX 信号；
  Windows 路径未验证（代码里的 `taskkill` 分支只是兜底，不代表受支持）。
* **隧道复用任意监听者**：`ensure()` 只探测「本地端口能否连接」，不校验监听进程
  是否为本工具的 ssh 转发。若端口被其他服务、半死隧道或转发到错误目标占用，
  会一直复用而不会重建；需手工结束占用进程，或用 `MCP_TUNNEL_PORT` 换端口。
* **schema 边界最终由数据库角色兜底**：`query` 不做 schema/关系名白名单校验，
  只校验语句形态；`ro_codex` 的授权（`ads` / `ads_cn` / `业务`）是唯一且最终的
  边界。改 `RDS_CODEX_USER` 会改变工具可见范围，必须同时核对数据库授权。
* **函数副作用黑名单不完整**：`set_config`、`pg_sleep`、`lo_*`、`nextval` 等
  未逐一列入关键字表；数据写入由只读事务 + `ro_codex` 授权兜住，应用层不保证
  覆盖所有函数级副作用。
* **角色定位**：本工具默认使用 `ro_codex`（编码代理角色，读 `ads` / `ads_cn` /
  `业务`，不含客户原话）。面向最终用户的 bot 是否应挂载这把工具，属于业务层
  决策；当前实现不暴露 `serving` 与 `ads.return_analysis_detail`。
* `catalog` 的说明允许人工维护：新增视图在 `descriptions.py` 加一行即可，
  未登记的回退数据库注释；当前登记覆盖 ro_codex 可见的全部 82 个对象
  （ads 41 / ads_cn 37 / 业务 4，2026-12-11 与库内一致）。
* 只读账号轮换（`set_role_password.py`）后只需更新 `.env` 的 `PWD_RO_CODEX`，
  重启挂载的会话即生效。
* 本目录不进 `requirements.txt`、不部署、不建 systemd 单元；生产数据侧
  零改动。

## 目录结构

```
mcp_query_server/
├── server.py           # MCP 服务器入口（stdio，4 个工具）
├── config.py           # 环境配置（.env 只读加载）
├── sql_guard.py        # 只读 SQL 校验、行截断、JSON 安全化
├── tunnel.py           # SSH 隧道自动管理（只清理自己起的）
├── warehouse.py        # catalog/describe/query/freshness 实现（psycopg）
├── descriptions.py     # 业务入口人工说明表（82 个对象）
├── smoke_test.py       # 真实冒烟（MCP 客户端全链路）
├── conftest.py
├── requirements-dev.txt# 本目录依赖清单
└── tests/              # 单元测试
```
