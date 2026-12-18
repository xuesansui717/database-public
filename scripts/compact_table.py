#!/usr/bin/env python3
"""大表重写压缩（VACUUM FULL）：删行后把文件真正缩小。

背景：保留期清理（`purge_storage.py`）只是 `DELETE`，空间留在表内。对增长快的表这没问题，
对**活数据远小于文件、且增长慢**的表（"空壳"）就需要重写。普通小表用
`purge_storage.py --reclaim-table` 即可；本脚本面向**大表**（几十 GB），多一道空间预检。

安全边界：
* 默认 **dry-run**，只测算活数据、空闲空间、是否够重写，不执行；
* 硬门槛：`空闲空间 >= 活数据 × --headroom`（默认 1.25），不满足直接拒绝——
  `VACUUM FULL` 需要写一份重写副本，空间不够会把实例拖到 disk full；
* `VACUUM FULL` 不能在事务块内执行，脚本用 autocommit；
* 会长时间持 `ACCESS EXCLUSIVE` 锁，**必须**在无写入任务的窗口执行
  （建议紧跟一班流水线结束后，或持有夜间锁时执行）；
* 只重写不删除任何行，行数在前后校验，不一致直接报警。

用法::

    python scripts/compact_table.py --table ods.source_api_raw              # dry-run
    python scripts/compact_table.py --table ods.source_api_raw --execute
    python scripts/compact_table.py --table ods.source_api_raw --execute --quota-gb 130

退出码：0 成功/可执行；1 被空间门槛拒绝或执行失败。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from check_connection import database_connection  # noqa: E402

DEFAULT_QUOTA_GB = 100.0
DEFAULT_HEADROOM = 1.25
GB = 1024**3


def _size(value: float | int | None) -> str:
    number = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if number < 1024 or unit == "TB":
            return f"{number:.2f}{unit}"
        number /= 1024
    return f"{number:.2f}TB"


def plan_compaction(connection, table: str, quota_gb: float, headroom: float) -> dict:
    """测算重写所需空间与是否可行（只读）。"""
    exists = connection.execute(
        "SELECT to_regclass(%s) IS NOT NULL", (table,)
    ).fetchone()[0]
    if not exists:
        raise SystemExit(f"表不存在: {table}")
    db_bytes = int(connection.execute(
        "SELECT pg_database_size(current_database())"
    ).fetchone()[0])
    file_bytes, heap_bytes = connection.execute(
        "SELECT pg_total_relation_size(%s::regclass), pg_relation_size(%s::regclass)",
        (table, table),
    ).fetchone()
    stats = connection.execute(f"SELECT * FROM pgstattuple('{table}')").fetchone()
    live_bytes = int(stats[2])          # tuple_len
    free_inside = int(stats[7])         # free_space
    # VACUUM FULL 是"新建一份再换名"：旧 heap/索引在完成前都还在，所以要同时容纳
    # 新 heap（活数据）+ 新索引。只算活数据会严重低估需求（漏的是数 GB 的索引）。
    index_bytes = int(connection.execute(
        "SELECT pg_indexes_size(%s::regclass)", (table,)
    ).fetchone()[0])
    quota_bytes = quota_gb * GB
    free_bytes = quota_bytes - db_bytes
    required = int((live_bytes + index_bytes) * headroom)
    return {
        "table": table,
        "db_bytes": db_bytes,
        "quota_bytes": quota_bytes,
        "free_bytes": free_bytes,
        "file_bytes": int(file_bytes),
        "heap_bytes": int(heap_bytes),
        "live_bytes": live_bytes,
        "free_inside_bytes": free_inside,
        "index_bytes": index_bytes,
        "required_bytes": int(required),
        "feasible": free_bytes >= required,
        "expected_after_bytes": int(live_bytes * 1.35),  # 活数据 + 索引/膨胀余量
    }


def print_plan(plan: dict, headroom: float) -> None:
    print(f"表: {plan['table']}")
    print(f"  当前文件(含索引): {_size(plan['file_bytes'])}"
          f"  heap {_size(plan['heap_bytes'])}")
    print(f"  活数据: {_size(plan['live_bytes'])}  索引: {_size(plan['index_bytes'])}"
          f"  表内空闲: {_size(plan['free_inside_bytes'])}")
    print(f"  库体积: {_size(plan['db_bytes'])} / 配额 {_size(plan['quota_bytes'])}"
          f"  剩余空闲: {_size(plan['free_bytes'])}")
    print(f"  重写需要: {_size(plan['required_bytes'])}"
          f"（(活数据 + 索引) × {headroom:g}，旧副本在完成前仍占空间）")
    print(f"  预计重写后文件: 约 {_size(plan['expected_after_bytes'])}"
          f"，可缩小约 {_size(max(plan['file_bytes'] - plan['expected_after_bytes'], 0))}")
    if plan["feasible"]:
        print("  ✅ 空间足够，可以执行")
    else:
        short = plan["required_bytes"] - plan["free_bytes"]
        print(f"  ❌ 空间不足，还差 {_size(short)}；先扩容存储或收紧保留期")


def compact(connection, plan: dict) -> bool:
    table = plan["table"]
    before_rows = int(connection.execute(
        f"SELECT count(*) FROM {table}"
    ).fetchone()[0])
    started = time.monotonic()
    connection.execute(f"VACUUM (FULL, ANALYZE) {table}")
    elapsed = time.monotonic() - started
    after_rows = int(connection.execute(
        f"SELECT count(*) FROM {table}"
    ).fetchone()[0])
    after_bytes = int(connection.execute(
        "SELECT pg_total_relation_size(%s::regclass)", (table,)
    ).fetchone()[0])
    print(f"  完成: {_size(plan['file_bytes'])} → {_size(after_bytes)}"
          f"，回收 {_size(max(plan['file_bytes'] - after_bytes, 0))}，{elapsed:.0f} 秒")
    if after_rows != before_rows:
        print(f"  ❌ 行数变化: {before_rows:,} → {after_rows:,}（重写不应改变行数）")
        return False
    print(f"  行数未变: {after_rows:,}")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--table", required=True, help="要重写的表，如 ods.source_api_raw")
    parser.add_argument("--execute", action="store_true", help="真正执行 VACUUM FULL")
    parser.add_argument("--quota-gb", type=float, default=DEFAULT_QUOTA_GB,
                        help="RDS 存储配额（GB），用于计算剩余空闲，默认 100")
    parser.add_argument("--headroom", type=float, default=DEFAULT_HEADROOM,
                        help="活数据倍数安全余量，默认 1.25")
    parser.add_argument("--timeout-seconds", type=int, default=7200)
    args = parser.parse_args(argv)

    with database_connection() as connection:
        connection.autocommit = True
        connection.execute(f"SET statement_timeout = {int(args.timeout_seconds) * 1000}")
        plan = plan_compaction(connection, args.table, args.quota_gb, args.headroom)
        print_plan(plan, args.headroom)
        if not args.execute:
            print("\n未执行。确认无误后加 --execute。")
            return 0 if plan["feasible"] else 1
        if not plan["feasible"]:
            print("\n拒绝执行：空间不足。")
            return 1
        print()
        return 0 if compact(connection, plan) else 1


if __name__ == "__main__":
    raise SystemExit(main())
