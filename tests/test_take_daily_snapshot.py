"""Listing 每日快照保留期回归测试（2026-11-09）。

背景：`dws.listing_daily_snapshot` 每天约 13.1 万行 / 44MB，此前没有保留期，
一年约 15GB。下游只用到最近 90 天（publish_business_data 取 max_date-89、
业务."商品运营日报" 是 90 天窗口），因此保留 100 天后自动清理更早日期。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import take_daily_snapshot as snapshot  # noqa: E402


class SnapshotRetentionTest(unittest.TestCase):
    def test_default_retention_matches_downstream_window(self) -> None:
        self.assertEqual(snapshot.SNAPSHOT_RETENTION_DAYS_DEFAULT, 100)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(snapshot.SNAPSHOT_RETENTION_DAYS_ENV, None)
            self.assertEqual(snapshot.snapshot_retention_days(), 100)

    def test_env_override_is_clamped(self) -> None:
        for raw, expected in (("90", 90), ("0", 1), ("-5", 1), ("4000", 3650), ("abc", 100)):
            with patch.dict(
                os.environ, {snapshot.SNAPSHOT_RETENTION_DAYS_ENV: raw}
            ):
                self.assertEqual(snapshot.snapshot_retention_days(), expected, raw)


if __name__ == "__main__":
    unittest.main()
