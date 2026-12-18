"""ro_colleague 同事只读角色的守卫测试（2026-12-16）。

迁移 149 给同事开独立只读账号。把边界写成测试，防止以后顺手扩权：

* 只能读 `ads` / `ads_cn` / `业务`；
* 不得读 `serving`（含客户原话）、`dwd`/`dws`/`stg`/`ods`/`meta`（引擎内部）；
* `ads.return_analysis_detail`（含客户原话）必须显式 REVOKE；
* 必须带 `default_transaction_read_only=on` 与超时护栏；
* 连接上限 5；不得建 DEFAULT PRIVILEGES（新对象默认不给个人账号）；
* `check_connection.SERVICE_PROFILES` 提供 `colleague` profile 且默认用户是 ro_colleague。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for path in (ROOT, SCRIPTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from check_connection import SERVICE_PROFILES  # noqa: E402

MIGRATION = ROOT / "sql" / "149_create_colleague_readonly_role.sql"
INTERNAL_SCHEMAS = ("dwd", "dws", "stg", "ods", "meta", "serving")


class ColleagueRoleMigrationTest(unittest.TestCase):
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
        self.assertIn("revoke all on ads.return_analysis_detail from ro_colleague", self.statements)

    def test_readonly_and_timeout_guardrails(self) -> None:
        self.assertIn("set default_transaction_read_only = on", self.statements)
        self.assertIn("statement_timeout", self.statements)
        self.assertIn("idle_in_transaction_session_timeout", self.statements)
        self.assertIn("connection limit 5", self.statements)

    def test_does_not_open_future_objects_by_default(self) -> None:
        self.assertNotIn("alter default privileges", self.statements)

    def test_does_not_touch_existing_roles(self) -> None:
        for role in ("ro_metabase", "ro_codex", "ro_ai", "ro_all"):
            self.assertNotIn(f"alter role {role}", self.statements)

    def test_contains_self_checking_assertions(self) -> None:
        self.assertIn("raise exception", self.statements)
        self.assertIn("rolcanlogin", self.statements)
        self.assertIn("has_table_privilege('ro_colleague', 'ads.return_analysis_detail'", self.statements)

    def test_has_colleague_connection_profile(self) -> None:
        self.assertIn("colleague", SERVICE_PROFILES)
        user_env, default_user, password_env = SERVICE_PROFILES["colleague"]
        self.assertEqual(default_user, "ro_colleague")
        self.assertEqual(password_env, "PWD_RO_COLLEAGUE")
        self.assertTrue(user_env)


if __name__ == "__main__":
    unittest.main()
