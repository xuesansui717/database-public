#!/usr/bin/env python3
"""按自然月串行回溯领星 Amazon 广告数据。

每个窗口单独调用统一入口，因此拥有独立 sync_run、质量检查和事务边界。
任一月份失败即停止；已完成月份保留，重跑依靠幂等键覆盖。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

from sync_lingxing_catalog import SHANGHAI


ROOT = Path(__file__).resolve().parents[1]
DATA_PLATFORM = ROOT / "scripts" / "data_platform.py"


@dataclass(frozen=True)
class MonthWindow:
    start_date: date
    end_date: date


def _first_of_next_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def monthly_windows(start_date: date, end_date: date) -> tuple[MonthWindow, ...]:
    """将 [start_date, end_date) 拆为自然月边界，保留首尾非整月。"""
    if end_date <= start_date:
        raise ValueError("end_date must be after start_date")
    result: list[MonthWindow] = []
    cursor = start_date
    while cursor < end_date:
        boundary = min(_first_of_next_month(cursor), end_date)
        result.append(MonthWindow(cursor, boundary))
        cursor = boundary
    return tuple(result)


def default_window() -> tuple[date, date]:
    end_date = datetime.now(SHANGHAI).date()
    return end_date - timedelta(days=365), end_date


Runner = Callable[..., subprocess.CompletedProcess]


def run_backfill(
    start_date: date,
    end_date: date,
    *,
    runner: Runner = subprocess.run,
) -> tuple[MonthWindow, ...]:
    windows = monthly_windows(start_date, end_date)
    print(
        f"广告分月回溯开始: [{start_date}, {end_date}), "
        f"windows={len(windows)}",
        flush=True,
    )
    for index, window in enumerate(windows, start=1):
        command = (
            sys.executable,
            str(DATA_PLATFORM),
            "sync-advertising",
            "--start-date",
            window.start_date.isoformat(),
            "--end-date",
            window.end_date.isoformat(),
        )
        print(
            f"[{index}/{len(windows)}] 开始: "
            f"[{window.start_date}, {window.end_date})",
            flush=True,
        )
        completed = runner(command, cwd=ROOT, check=False)
        if completed.returncode != 0:
            raise RuntimeError(
                f"广告回溯月份失败: "
                f"[{window.start_date}, {window.end_date}), "
                f"exit_code={completed.returncode}"
            )
        print(
            f"[{index}/{len(windows)}] 完成: "
            f"[{window.start_date}, {window.end_date})",
            flush=True,
        )
    print("广告分月回溯全部完成", flush=True)
    return windows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date")
    parser.add_argument("--end-date", help="右边界，不含")
    args = parser.parse_args()
    if bool(args.start_date) != bool(args.end_date):
        parser.error("--start-date and --end-date must be provided together")
    start_date, end_date = (
        (date.fromisoformat(args.start_date), date.fromisoformat(args.end_date))
        if args.start_date
        else default_window()
    )
    run_backfill(start_date, end_date)


if __name__ == "__main__":
    main()
