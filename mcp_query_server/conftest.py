"""mcp_query_server 单元测试入口。

把本目录加进 sys.path，使测试可以 `from sql_guard import ...`。
运行方式（项目根目录）：

    .venv/bin/python -m pytest mcp_query_server/tests -q

全部为纯单元测试：不连数据库、不建隧道、不读 .env 之外的任何真实配置值。
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
