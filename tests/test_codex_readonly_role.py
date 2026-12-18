"""ro_codex 只读角色的守卫测试（2026-11-12）。

迁移 102 给编码代理开只读账号。这类账号最容易在"以后顺手加个授权"时失控，
所以把边界写成测试：

* 只能读 `ads` / `ads_cn` / `业务`；
* 不得读 `serving`（含客户原话）、`dwd`/`dws`/`stg`/`ods`/`meta`（引擎内部）；
* `ads.return_analysis_detail`（含客户原话）必须显式 REVOKE；
* 必须带 `default_transaction_read_only=on` 与超时护栏；
* 不得建 DEFAULT PRIVILEGES（新对象默认不给代理）。
"""
from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from set_role_password import ALPHABET, generate_password, mask, upsert_env  # noqa: E402

MIGRATION = ROOT / "sql" / "102_create_codex_readonly_role.sql"
INTERNAL_SCHEMAS = ("dwd", "dws", "stg", "ods", "meta", "serving")


class CodexRoleMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = MIGRATION.read_text(encoding="utf-8")
        self.statements = "\n".join(
            line for line in self.text.splitlines() if not line.strip().startswith("--")
        ).lower()

    def test_grants_only_business_schemas(self) -> None:
        granted = set(re.findall(r"grant\s+usage\s+on\s+schema\s+([^;]+);", self.statements))
        self.assertEqual(len(granted), 1)
        schemas = granted.pop()
        for name in ('ads', 'ads_cn', '"业务"'):
            self.assertIn(name, schemas)
        for internal in INTERNAL_SCHEMAS:
            self.assertNotIn(internal, schemas)

    def test_never_grants_internal_schemas(self) -> None:
        for internal in INTERNAL_SCHEMAS:
            self.assertNotIn(f"grant select on all tables in schema {internal}", self.statements)

    def test_revokes_customer_comment_view(self) -> None:
        self.assertIn("revoke all on ads.return_analysis_detail from ro_codex", self.statements)

    def test_readonly_and_timeout_guardrails(self) -> None:
        self.assertIn("set default_transaction_read_only = on", self.statements)
        self.assertIn("statement_timeout", self.statements)
        self.assertIn("idle_in_transaction_session_timeout", self.statements)
        self.assertIn("connection limit 5", self.statements)

    def test_does_not_open_future_objects_by_default(self) -> None:
        self.assertNotIn("alter default privileges", self.statements)

    def test_contains_self_checking_assertions(self) -> None:
        self.assertIn("raise exception", self.statements)
        self.assertIn("has_table_privilege('ro_codex', 'ads.return_analysis_detail'", self.statements)


class SetRolePasswordTest(unittest.TestCase):
    def test_generated_password_length_and_alphabet(self) -> None:
        password = generate_password(24)
        self.assertEqual(len(password), 24)
        self.assertTrue(all(ch in ALPHABET for ch in password))
        # 刻意排除会在 .env / SQL / shell 里出问题的字符
        for risky in "\"'\\$ `":
            self.assertNotIn(risky, ALPHABET)

    def test_too_short_password_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            generate_password(8)

    def test_mask_hides_body(self) -> None:
        masked = mask("ABCDEFGHIJK2345")
        self.assertTrue(masked.startswith("ABCD"))
        self.assertNotIn("EFGHIJ", masked)

    def test_upsert_env_replaces_instead_of_duplicating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("A=1\nPWD_RO_CODEX=old\nB=2\n", encoding="utf-8")
            upsert_env(env, "PWD_RO_CODEX", "new")
            upsert_env(env, "PWD_RO_CODEX", "newer")
            text = env.read_text(encoding="utf-8")
            self.assertEqual(text.count("PWD_RO_CODEX="), 1)
            self.assertIn("PWD_RO_CODEX=newer", text)
            self.assertIn("A=1", text)
            self.assertIn("B=2", text)


if __name__ == "__main__":
    unittest.main()
