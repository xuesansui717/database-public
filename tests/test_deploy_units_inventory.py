from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SYSTEMD = ROOT / "deploy/systemd"

EXTERNAL_UNIT_FILES = {
    "logistics-agl-login.service",
    "logistics-agl-login.timer",
    "logistics-hengyuan-login.service",
    "logistics-hengyuan-login.timer",
    "logistics-sync-afternoon.service",
    "logistics-sync-afternoon.timer",
    "logistics-sync-midday.service",
    "logistics-sync-midday.timer",
    "logistics-sync.service",
    "logistics-sync.timer",
    "logistics-ups-tail-prefetch.service",
    "logistics-ups-tail-prefetch.timer",
    "size-sheet-daily.service",
    "size-sheet-daily.timer",
    "size-sheet-notify.service",
    "size-sheet-notify.timer",
}


class DeployUnitsInventoryTest(unittest.TestCase):
    def test_foreign_unit_copies_removed(self) -> None:
        for name in sorted(EXTERNAL_UNIT_FILES):
            self.assertFalse((SYSTEMD / name).exists(), name)

    def test_active_units_documents_source_authority_and_production_counts(self) -> None:
        if not (SYSTEMD / "ACTIVE_UNITS.md").exists():
            return
        text = (SYSTEMD / "ACTIVE_UNITS.md").read_text(encoding="utf-8")
        self.assertIn("49 个 `.service` / `.timer`", text)
        self.assertIn("65 个单元 / 26 个 timer", text)
        self.assertIn("/home/user/code/物流发货/deploy/systemd", text)
        self.assertIn("/home/user/code/定时脚本/deploy/systemd", text)
        self.assertIn("本目录**不再保存副本**", text)
        self.assertIn("物流发货仓库", text)
        self.assertIn("定时脚本仓库", text)

    def test_docs_do_not_reference_removed_local_copies(self) -> None:
        import re

        # `logistics-database.*` 是物流仓库早已归档的下线单元，历史说明允许保留；
        # 其余指向本仓 deploy/systemd/ 下 logistics-*/size-sheet-* 的路径都是已删副本的断链。
        removed_copy = re.compile(
            r"deploy/systemd/(?:logistics-(?!database\.)[A-Za-z0-9_.-]+|size-sheet-[A-Za-z0-9_.-]+)"
        )
        paths = [
            ROOT / "AGENTS.md",
            ROOT / "README.md",
            SYSTEMD / "ACTIVE_UNITS.md",
            ROOT / "deploy/caddy/README.md",
            *sorted((ROOT / "docs").rglob("*.md")),
        ]
        for path in paths:
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertIsNone(removed_copy.search(text))

    def test_caddy_duplicate_not_kept_locally(self) -> None:
        self.assertFalse((ROOT / "deploy/caddy/bi.example.com.caddy").exists())
        readme = (ROOT / "deploy/caddy/README.md").read_text(encoding="utf-8")
        self.assertIn("/image-gen/*", readme)
        self.assertIn("nano-banana-service/deploy/bi.example.com.caddy", readme)
        self.assertIn("/feishu/*", readme)


if __name__ == "__main__":
    unittest.main()
