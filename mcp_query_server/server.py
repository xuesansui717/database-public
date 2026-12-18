"""公司数据仓库只读查询 MCP 服务器（mcp_query_server，stdio）。

让任何 AI 会话挂载后自助只读查询公司数据仓库（阿里云 RDS PostgreSQL
company_data，业务入口 ads_cn / 业务 / ads）。SSH 隧道自动管理（见 tunnel.py），
应用层 + 数据库层双重只读防护（见 sql_guard.py 与 ro_codex 角色）。

挂载方式见 README.md。

四个工具：
* catalog    列出可读业务入口（ads_cn 中文视图 + 业务 4 张表，ads 可选）
* describe   看某张表的列、类型与示例行（LIMIT 5）
* query      执行单条只读 SELECT / WITH / EXPLAIN（60 秒超时、行数自动截断）
* freshness  读 业务."数据更新状态"，各模块最近成功时间与数据截至日期

查询纪律（也写进了各工具 description）：
1. 先 freshness 看数据截至日期，不要假设数据实时；
2. 明细查询必带 LIMIT；先 count(*) 看规模再取样；
3. 中文表名/列名必须加双引号：ads_cn."销售日报"；
4. 金额保留原币种，跨币种不得直接相加；
5. 业务."商品销售库存总览" 粒度是店铺+公司SKU+子ASIN，
   国内库存是公司共享库存，跨店铺/跨子ASIN 不得相加；
6. 只读：任何写操作 / DDL 都会被拒绝；权限不足如实报告，不会自行提权。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

# 让本目录模块可导入（stdio 启动时脚本目录已在 sys.path，这里兜底）
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server import MCPServer

from config import Settings
from sql_guard import SqlRejected
from tunnel import TunnelError
from warehouse import QueryError, HOLDER

INSTRUCTIONS = """\
公司数据仓库（PostgreSQL company_data）只读查询工具。

使用顺序建议：
1. 先 freshness 看各模块数据截至日期；
2. 用 catalog 找业务入口（ads_cn 中文视图 / 业务 中文表；catalog(include_ads=true) 还有英文 ads）；
3. 用 describe 看列与示例行；
4. 用 query 执行只读 SELECT。

查询纪律：
- 明细查询必带 LIMIT；先 count(*) 看规模，再取样；
- 中文表名/列名必须加双引号：ads_cn."销售日报"；
- 金额保留原币种，跨币种不得直接相加（先按 币种/currency_code 分组）；
- 业务."商品销售库存总览" 的国内库存是公司共享库存，跨店铺/跨子ASIN 不得相加；
- 只能读 ads / ads_cn / 业务；serving、dwd、dws、stg、ods、meta 无权限，
  权限不足时本工具会如实报告，不会自行提权；
- 任何写操作（INSERT/UPDATE/DELETE/DDL）都会被拒绝。
"""

mcp = MCPServer("company-data", instructions=INSTRUCTIONS)


def _error_payload(kind: str, message: str, hint: str | None = None) -> str:
    payload: dict[str, object] = {"status": "error", "error_type": kind, "message": message}
    if hint:
        payload["hint"] = hint
    return json.dumps(payload, ensure_ascii=False)


def _warehouse():
    return HOLDER.get()


@mcp.tool()
def catalog(include_ads: bool = False) -> str:
    """列出当前账号可读的业务入口（数据表/视图清单，每个带一句话业务说明）。

    默认返回 ads_cn（中文业务视图）+ 业务（中文物理表）；include_ads=true 时
    加上 ads（英文数据产品视图）。先用这里找表，再用 describe 看列。
    """
    try:
        result = _warehouse().catalog(include_ads=include_ads)
    except (QueryError, TunnelError, SqlRejected) as error:
        return _error_payload(_error_kind(error), _error_message(error), _error_hint(error))
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def describe(name: str) -> str:
    """看一张表/视图的列名、类型、注释和最多 5 行示例数据。

    name 支持三种写法：ads_cn."销售日报"（推荐，中文表名要带双引号）、
    ads.sales_daily、或裸表名 销售日报（自动在 ads_cn/业务/ads 里找）。
    """
    try:
        result = _warehouse().describe(name)
    except (QueryError, TunnelError, SqlRejected) as error:
        return _error_payload(_error_kind(error), _error_message(error), _error_hint(error))
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def query(sql: str, max_rows: int | None = None) -> str:
    """执行一条只读查询（SELECT / WITH / EXPLAIN），返回列名与数据行。

    硬性规则：
    - 只接受单条 SELECT / WITH / EXPLAIN；INSERT/UPDATE/DELETE/DDL/SET 等一律拒绝；
    - statement_timeout 60 秒；超过行上限（默认 500 行）自动截断并在返回里说明；
    - 明细查询必带 LIMIT：select * from ads_cn."销售日报" where 日期 >= '2026-12-01' limit 100；
    - 中文表名/列名必须加双引号：ads_cn."销售日报"、业务."数据更新状态"；
    - 金额保留原币种（币种/currency_code 列），跨币种不得直接相加；
    - 业务."商品销售库存总览" 粒度是店铺+公司SKU+子ASIN，国内库存是公司共享库存，
      跨店铺/跨子ASIN 汇总时不能相加；
    - 只能读 ads / ads_cn / 业务；meta/ods/stg/mdm/dwd/dws/serving 无权限。
    查『最近数据』前建议先调 freshness。
    """
    try:
        result = _warehouse().query(sql, max_rows=max_rows)
    except (QueryError, TunnelError, SqlRejected) as error:
        return _error_payload(_error_kind(error), _error_message(error), _error_hint(error))
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def freshness() -> str:
    """看各数据模块的最近成功时间与数据截至日期（业务."数据更新状态"）。

    查『最近数据』『今天/昨天』之前先调这个，不要假设数据是实时的；
    销量/库存/广告等模块的数据截至日期都在这里。
    """
    try:
        result = _warehouse().freshness()
    except (QueryError, TunnelError, SqlRejected) as error:
        return _error_payload(_error_kind(error), _error_message(error), _error_hint(error))
    return json.dumps(result, ensure_ascii=False)


def _error_kind(error: Exception) -> str:
    if isinstance(error, SqlRejected):
        return "sql_rejected"
    if isinstance(error, TunnelError):
        return "tunnel_unavailable"
    if isinstance(error, QueryError):
        return "query_error"
    return "error"


def _error_message(error: Exception) -> str:
    return str(error)


def _error_hint(error: Exception) -> str | None:
    hint = getattr(error, "hint", None)
    return hint if isinstance(hint, str) else None


def main() -> None:
    import atexit
    import signal

    # 提前验证配置（密码缺失时立即失败并给出指引，不回显任何值）
    Settings.from_env()
    warehouse = _warehouse()  # 构建 Warehouse 单例（隧道首次调用时惰性建立）

    # stdio 客户端退出时通常用 SIGTERM 终止本进程；atexit 不会在信号下运行，
    # 必须显式处理，否则自己起的隧道会泄漏（只清理自己起的，见 tunnel.py）。
    def _cleanup(*_args: object) -> None:
        warehouse.tunnel.stop()

    def _on_signal(signum: int, _frame: object) -> None:
        _cleanup()
        # 清理后立即退出；tunnel.stop 幂等，atexit 再跑一遍也无害
        sys.exit(128 + signum)

    atexit.register(_cleanup)
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass  # 非主线程等场景下注册失败不致命

    mcp.run()  # stdio，阻塞到客户端断开


if __name__ == "__main__":
    main()
