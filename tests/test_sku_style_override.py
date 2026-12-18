"""款号覆盖（迁移 114/115）回归测试。

背景：领星部分 SPU 的 model 填的是平台前缀(90/20/DH/MJT/YZ/CD)、工厂码(GZ52-46)
或数字 id(3634)，导致多个真实款被并进同一个假款号。修复不能直接改库（同步会覆盖），
也不能改 style_code（撞主键），因此在数据平台内部加覆盖层：

* 覆盖表按 **SKU** 记录正确款号——同一个假款号 `90` 要拆到 12 个真款号，
  按来源款号做映射无法表达一对多，所以键必须是 business_sku。
* apply 函数必须在 product_sku upsert 之后、同一事务内执行，否则本班下游
  拿到的仍是错误款号。
* 关闭 enabled 等价于回滚：下一班同步按来源值恢复。
* 自动归并只收"现款号可证明是假款号"的形态（S1~S5），差一字符这类真冲突必须人工。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from seed_sku_style_override import build_candidates, split_style  # noqa: E402


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConnection:
    """按 SQL 内容分派 styles / skus 两组结果。"""

    def __init__(self, styles: list[str], skus: list[tuple[str, str]]):
        self.styles = styles
        self.skus = skus

    def execute(self, sql: str, params=None):
        if "FROM mdm.product_style" in sql and "product_sku" not in sql:
            return _FakeCursor([(s,) for s in self.styles])
        return _FakeCursor(self.skus)


class SplitStyleTest(unittest.TestCase):
    def test_strips_platform_prefix(self) -> None:
        self.assertEqual(split_style("90-YP157-Black-L"), "YP157")
        self.assertEqual(split_style("20-AR0040S27-01-8Y"), "AR0040S27")
        self.assertEqual(split_style("DH-YD569-11-M"), "YD569")

    def test_keeps_normal_style(self) -> None:
        self.assertEqual(split_style("EQ007-Blue-120"), "EQ007")
        self.assertEqual(split_style("MJT-YSW409-02-3T"), "YSW409")

    def test_handles_underscore_only_sku(self) -> None:
        # 下划线不参与分段，首段就是完整串
        self.assertEqual(split_style("KY001-05_7Y"), "KY001")


class CandidateRuleTest(unittest.TestCase):
    def _one(self, style: str, business_sku: str, extra_skus=(), styles=()) -> str | None:
        skus = [(business_sku, style)] + list(extra_skus)
        conn = _FakeConnection(list(styles), skus)
        rows = build_candidates(conn)
        return rows[0][3] if rows else None

    def test_s1_platform_prefix(self) -> None:
        self.assertEqual(
            self._one("90", "90-YP157-01-M", styles=["YP157", "90"]),
            "S1_platform_prefix",
        )

    def test_s2_numeric_style(self) -> None:
        self.assertEqual(
            self._one("3634", "XMS2036-01-M", styles=["XMS2036", "3634"]),
            "S2_numeric_style",
        )

    def test_s3_factory_style_color(self) -> None:
        self.assertEqual(
            self._one("GZ52-46", "AL5001-01-M", styles=["AL5001", "GZ52-46"]),
            "S3_factory_style_color",
        )

    def test_s4_pseudo_prefixed(self) -> None:
        self.assertEqual(
            self._one("20-YT001", "20-YT001-04-M", styles=["YT001", "20-YT001"]),
            "S4_pseudo_prefixed",
        )

    def test_s5_shell_style(self) -> None:
        # 现款号 GZ160 名下没有任何以自己命名的 SKU → 空壳，可安全归并
        rows = build_candidates(
            _FakeConnection(
                ["EQ041", "GZ160"],
                [
                    ("EQ041-01-M", "GZ160"),   # 挂错在空壳款上
                    ("EQ041-02-L", "EQ041"),   # 目标款自己的 SKU
                ],
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "EQ041")
        self.assertEqual(rows[0][3], "S5_shell_style")

    def test_off_by_one_style_is_not_auto_merged(self) -> None:
        # YPT632 / YPT634 两边都有自己命名的 SKU：真冲突，必须人工
        rows = build_candidates(
            _FakeConnection(
                ["YPT632", "YPT634"],
                [
                    ("YPT632-01-M", "YPT632"),
                    ("YPT634-02-L", "YPT632"),
                    ("YPT634-01-M", "YPT634"),
                ],
            )
        )
        self.assertEqual(rows, [])

    def test_target_must_exist(self) -> None:
        # 目标款号没建档时不猜
        self.assertIsNone(self._one("90", "90-ZZZ999-01-M", styles=["90"]))

    def test_target_must_not_be_pseudo(self) -> None:
        # 目标本身是数字/前缀形态时同样不收
        self.assertIsNone(
            self._one("20-YT001", "20-3634-04-M", styles=["20-YT001", "3634"])
        )


class MigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sql114 = (ROOT / "sql" / "114_sku_style_override.sql").read_text(encoding="utf-8")
        self.sql115 = (ROOT / "sql" / "115_sku_style_override_shell_rule.sql").read_text(encoding="utf-8")

    def test_table_keyed_by_business_sku(self) -> None:
        self.assertIn("business_sku text PRIMARY KEY", self.sql114)
        self.assertIn("REFERENCES mdm.product_style (style_code)", self.sql114)

    def test_refuses_self_mapping(self) -> None:
        self.assertIn("canonical_style_code <> source_style_code", self.sql114)

    def test_apply_is_idempotent(self) -> None:
        self.assertIn("IS DISTINCT FROM st.product_style_id", self.sql114)
        self.assertIn("GET DIAGNOSTICS v_moved = ROW_COUNT", self.sql114)

    def test_grants(self) -> None:
        self.assertIn("GRANT EXECUTE ON FUNCTION mdm.apply_sku_style_overrides() TO rw_sync", self.sql114)
        # mdm 对 BI/AI 不开放
        self.assertNotIn("ro_metabase", self.sql114)
        self.assertNotIn("ro_ai", self.sql114)

    def test_shell_rule_added_and_documented(self) -> None:
        self.assertIn("S5_shell_style", self.sql115)
        # 反例必须写进迁移注释，避免以后有人放宽成"任意不一致都归并"
        self.assertIn("YPT632", self.sql115)


class SyncHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.src = (SCRIPTS / "sync_lingxing_catalog.py").read_text(encoding="utf-8")

    def test_hook_guarded_by_migration_presence(self) -> None:
        self.assertIn("to_regclass('mdm.sku_style_override') IS NOT NULL", self.src)
        self.assertIn("SELECT * FROM mdm.apply_sku_style_overrides()", self.src)

    def test_hook_runs_after_sku_upsert(self) -> None:
        upsert_at = self.src.index("INSERT INTO mdm.product_sku (")
        hook_at = self.src.index("apply_sku_style_overrides")
        mapping_at = self.src.index("INSERT INTO dws.catalog_mapping_daily")
        self.assertLess(upsert_at, hook_at, "覆盖应用必须晚于 SKU upsert")
        self.assertLess(hook_at, mapping_at, "覆盖应用必须早于映射统计")


class SeedScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.src = (SCRIPTS / "seed_sku_style_override.py").read_text(encoding="utf-8")

    def test_defaults_to_dry_run(self) -> None:
        self.assertIn('"--execute"', self.src)
        self.assertIn("if not args.execute:", self.src)


if __name__ == "__main__":
    unittest.main()
