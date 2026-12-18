"""真实冒烟测试（mcp_query_server）。

通过 MCP 客户端（stdio）启动 server.py 子进程，完整走一遍协议：
list_tools → freshness → catalog → describe → query（含写语句拒绝与
内部层权限拒绝）。需要：项目 .env 有 PWD_RO_CODEX；本机有到 ECS 的免密 SSH。

运行（项目根目录）：

    .venv/bin/python mcp_query_server/smoke_test.py

只做只读操作；测试结束时会清理自己起的隧道（如有）。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
PYTHON = HERE.parent / ".venv" / "bin" / "python"
if not PYTHON.exists():
    PYTHON = Path(sys.executable)


def _show(title: str, payload: str, *, max_rows: int = 3) -> None:
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        print(f"== {title} ==\n{payload[:500]}")
        return
    if data.get("status") == "error":
        print(f"== {title} == [error:{data.get('error_type')}] {data.get('message')}")
        return
    slim = {k: v for k, v in data.items() if k != "rows"}
    rows = data.get("rows")
    if isinstance(rows, list):
        slim["rows"] = rows[:max_rows]
        if len(rows) > max_rows:
            slim["rows_truncated_in_output"] = len(rows)
    if isinstance(slim.get("entries"), list):
        slim["entries"] = slim["entries"][:3] + [
            f"... 共 {len(data['entries'])} 项"
        ]
    print(f"== {title} ==")
    print(json.dumps(slim, ensure_ascii=False, indent=2)[:1600])


async def main() -> int:
    params = StdioServerParameters(
        command=str(PYTHON),
        args=[str(HERE / "server.py")],
        cwd=str(HERE.parent),
    )
    failures: list[str] = []
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = sorted(tool.name for tool in tools.tools)
            print("tools:", names)
            if names != ["catalog", "describe", "freshness", "query"]:
                failures.append(f"tools 不符：{names}")

            # 1) freshness —— 全链路第一验（含隧道建立）
            result = await session.call_tool("freshness", {})
            _show("freshness（业务.数据更新状态）", result.content[0].text)
            payload = json.loads(result.content[0].text)
            if payload.get("status") != "ok":
                failures.append(f"freshness 失败：{payload.get('message')}")

            # 2) catalog（默认不含 ads）
            result = await session.call_tool("catalog", {})
            payload = json.loads(result.content[0].text)
            print(
                f"== catalog == status={payload.get('status')} "
                f"total={payload.get('total')} schemas={payload.get('schemas')}"
            )
            if payload.get("total", 0) < 40:
                failures.append(f"catalog 条目过少：{payload.get('total')}")

            # 3) describe（中文视图，裸表名解析）
            result = await session.call_tool("describe", {"name": 'ads_cn."销售日报"'})
            _show('describe ads_cn."销售日报"', result.content[0].text)
            payload = json.loads(result.content[0].text)
            if payload.get("status") != "ok":
                failures.append(f"describe 失败：{payload.get('message')}")

            # 4) query：任务书要求的冒烟查询
            result = await session.call_tool(
                "query", {"sql": 'select * from 业务."数据更新状态" limit 10'}
            )
            _show('query 业务."数据更新状态" limit 10', result.content[0].text)
            payload = json.loads(result.content[0].text)
            if payload.get("status") != "ok":
                failures.append(f"query 失败：{payload.get('message')}")

            # 5) query：写语句必须拒绝
            result = await session.call_tool(
                "query", {"sql": "insert into ads.sales_daily values (1)"}
            )
            payload = json.loads(result.content[0].text)
            print(
                f"== query INSERT == status={payload.get('status')} "
                f"type={payload.get('error_type')}"
            )
            if payload.get("error_type") != "sql_rejected":
                failures.append(f"INSERT 未被应用层拒绝：{payload}")

            # 6) query：DDL 必须拒绝
            result = await session.call_tool(
                "query", {"sql": "create table evil_t (i int)"}
            )
            payload = json.loads(result.content[0].text)
            if payload.get("error_type") != "sql_rejected":
                failures.append(f"CREATE 未被应用层拒绝：{payload}")
            print("== query CREATE == rejected as", payload.get("error_type"))

            # 6b) query：UPDATE 必须拒绝
            result = await session.call_tool(
                "query", {"sql": "update ads.sales_daily set 币种 = 'USD'"}
            )
            payload = json.loads(result.content[0].text)
            print("== query UPDATE == rejected as", payload.get("error_type"))
            if payload.get("error_type") != "sql_rejected":
                failures.append(f"UPDATE 未被应用层拒绝：{payload}")

            # 6c) query：DELETE 必须拒绝
            result = await session.call_tool(
                "query", {"sql": "delete from 业务.\"数据更新状态\""}
            )
            payload = json.loads(result.content[0].text)
            print("== query DELETE == rejected as", payload.get("error_type"))
            if payload.get("error_type") != "sql_rejected":
                failures.append(f"DELETE 未被应用层拒绝：{payload}")

            # 6d) query：多语句必须拒绝
            result = await session.call_tool(
                "query", {"sql": "select 1; select 2"}
            )
            payload = json.loads(result.content[0].text)
            if payload.get("error_type") != "sql_rejected":
                failures.append(f"多语句未被拒绝：{payload}")
            print("== query 多语句 == rejected as", payload.get("error_type"))

            # 7) query：内部层权限拒绝（数据库层防线）
            result = await session.call_tool(
                "query", {"sql": "select count(*) from dwd.fact_sales_order_item"}
            )
            payload = json.loads(result.content[0].text)
            _show("query dwd（应 permission denied）", result.content[0].text)
            if payload.get("status") == "ok":
                failures.append("dwd 查询意外成功：权限边界失效！")

            # 8) describe 裸表名解析（应命中 ads_cn.销售日报）
            result = await session.call_tool("describe", {"name": "销售日报"})
            payload = json.loads(result.content[0].text)
            print(
                "== describe 裸表名『销售日报』 ==",
                payload.get("table"),
                payload.get("status"),
            )
            if payload.get("status") != "ok":
                failures.append(f"裸表名 describe 失败：{payload.get('message')}")

            # 9) catalog 含 ads：应能看到全部三个 schema
            result = await session.call_tool("catalog", {"include_ads": True})
            payload = json.loads(result.content[0].text)
            print(
                f"== catalog include_ads == total={payload.get('total')} "
                f"schemas={payload.get('schemas')}"
            )
            if set(payload.get("schemas") or []) != {"ads", "ads_cn", "业务"}:
                failures.append(f"catalog include_ads 覆盖不符：{payload.get('schemas')}")

    print()
    if failures:
        print("SMOKE FAILED:")
        for item in failures:
            print(" -", item)
        return 1
    print("SMOKE OK: 全链路（MCP 协议 → 校验 → 隧道 → ro_codex 只读查询）通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
