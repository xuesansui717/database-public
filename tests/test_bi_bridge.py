from __future__ import annotations

import time
import unittest
from unittest.mock import AsyncMock, MagicMock, call, patch

from aiohttp.test_utils import TestClient, TestServer

from bi_bridge.app import _allowed, _safe_next, create_app
from bi_bridge.config import Settings
from bi_bridge.database import update_user_access
from bi_bridge.feishu import FeishuUser
from bi_bridge.metabase import create_backend_session, provision_analyst
from bi_bridge.security import create_jwt, sign_payload, verify_payload
from psycopg.types.json import Jsonb


def settings(**overrides: object) -> Settings:
    values = {
        "app_id": "app",
        "app_secret": "secret",
        "redirect_uri": "https://bi.example.com/feishu/oauth/callback",
        "session_secret": "session-secret",
        "metabase_url": "https://bi.example.com",
        "metabase_sso_mode": "login-page",
        "metabase_jwt_secret": "",
        "default_dashboard": "/dashboard/1",
        "allowed_open_ids": frozenset(),
        "allowed_email_domains": frozenset(),
        "admin_open_ids": frozenset(),
        "embedding_secret": "",
        "host": "127.0.0.1",
        "port": 8010,
    }
    values.update(overrides)
    return Settings(**values)


class SecurityTests(unittest.TestCase):
    def test_signed_state_roundtrip(self) -> None:
        token = sign_payload({"next": "/dashboard/1"}, "secret", expires_in=60)
        self.assertEqual(
            verify_payload(token, "secret")["next"], "/dashboard/1"
        )

    def test_tampered_state_is_rejected(self) -> None:
        token = sign_payload({"next": "/"}, "secret", expires_in=60)
        with self.assertRaises(ValueError):
            verify_payload(token + "x", "secret")

    def test_jwt_has_three_segments(self) -> None:
        token = create_jwt({"email": "user@example.com"}, "secret")
        self.assertEqual(len(token.split(".")), 3)


class AccessTests(unittest.TestCase):
    def test_open_redirect_is_rejected(self) -> None:
        self.assertEqual(_safe_next("//evil.example", "/"), "/")
        self.assertEqual(_safe_next("https://evil.example", "/"), "/")
        self.assertEqual(_safe_next("/dashboard/1", "/"), "/dashboard/1")

    def test_empty_allowlist_allows_app_visible_users(self) -> None:
        user = FeishuUser("ou_1", "", "测试", "", "")
        self.assertTrue(_allowed(settings(), user))

    def test_domain_allowlist(self) -> None:
        user = FeishuUser("ou_1", "", "测试", "user@example.com", "")
        configured = settings(
            allowed_email_domains=frozenset({"example.com"})
        )
        self.assertTrue(_allowed(configured, user))


class _Response:
    status = 200
    reason = "OK"

    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def json(self) -> dict[str, object]:
        return self.payload


class _Session:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload

    def post(self, *args: object, **kwargs: object) -> _Response:
        return _Response(self.payload)


class OAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_v2_top_level_access_token(self) -> None:
        from bi_bridge.feishu import exchange_code

        token = await exchange_code(
            _Session({"code": 0, "access_token": "user-token"}),
            app_id="app",
            app_secret="secret",
            code="code",
            redirect_uri="https://bi.example.com/callback",
        )
        self.assertEqual(token, "user-token")

    async def test_legacy_nested_access_token(self) -> None:
        from bi_bridge.feishu import exchange_code

        token = await exchange_code(
            _Session({"code": 0, "data": {"access_token": "legacy-token"}}),
            app_id="app",
            app_secret="secret",
            code="code",
            redirect_uri="https://bi.example.com/callback",
        )
        self.assertEqual(token, "legacy-token")


class MetabaseProvisionTests(unittest.TestCase):
    @patch("bi_bridge.metabase.save_metabase_mapping")
    @patch("bi_bridge.metabase.get_user")
    @patch("bi_bridge.metabase._api")
    def test_retry_recovers_partial_provision_without_resetting_password(
        self,
        api: unittest.mock.Mock,
        get_user: unittest.mock.Mock,
        save_mapping: unittest.mock.Mock,
    ) -> None:
        get_user.return_value = {
            "open_id": "ou_1",
            "name": "测试用户",
            "email": "user@example.com",
            "metabase_user_id": 4,
        }

        def response(
            method: str,
            path: str,
            data: dict[str, object] | None = None,
        ) -> object:
            if (method, path) == ("GET", "/api/user/4"):
                return {"id": 4, "is_active": True, "is_superuser": True}
            if (method, path) == ("GET", "/api/permissions/group"):
                return [{"id": 7, "name": "BI分析员"}]
            if (method, path) == ("GET", "/api/permissions/membership"):
                return {"4": [{"group_id": 7, "user_id": 4}]}
            return None

        api.side_effect = response
        provision_analyst("ou_1")

        self.assertNotIn(call("PUT", "/api/user/4/reactivate"), api.mock_calls)
        self.assertIn(
            call("PUT", "/api/user/4", {"is_superuser": False}),
            api.mock_calls,
        )
        self.assertFalse(
            any(
                item.args[:2] == ("PUT", "/api/user/4/password")
                for item in api.mock_calls
            )
        )
        save_mapping.assert_called_once_with(
            "ou_1",
            metabase_user_id=4,
            metabase_email="user@example.com",
        )

    @patch("bi_bridge.metabase.save_metabase_mapping")
    @patch("bi_bridge.metabase.get_user")
    @patch("bi_bridge.metabase._api")
    def test_existing_inactive_user_is_reactivated_and_added_to_group(
        self,
        api: unittest.mock.Mock,
        get_user: unittest.mock.Mock,
        _save_mapping: unittest.mock.Mock,
    ) -> None:
        get_user.return_value = {
            "open_id": "ou_1",
            "name": "测试用户",
            "email": "user@example.com",
            "metabase_user_id": 4,
        }

        def response(
            method: str,
            path: str,
            data: dict[str, object] | None = None,
        ) -> object:
            if (method, path) == ("GET", "/api/user/4"):
                return {"id": 4, "is_active": False, "is_superuser": False}
            if (method, path) == ("GET", "/api/permissions/group"):
                return [{"id": 7, "name": "BI分析员"}]
            if (method, path) == ("GET", "/api/permissions/membership"):
                return {"4": []}
            return None

        api.side_effect = response
        provision_analyst("ou_1")

        self.assertIn(call("PUT", "/api/user/4/reactivate"), api.mock_calls)
        self.assertIn(
            call(
                "POST",
                "/api/permissions/membership",
                {"group_id": 7, "user_id": 4},
            ),
            api.mock_calls,
        )

    @patch(
        "bi_bridge.metabase.secrets.token_urlsafe",
        return_value="server-only-password",
    )
    @patch(
        "bi_bridge.metabase._password_session",
        return_value="metabase-session",
    )
    @patch("bi_bridge.metabase._get_metabase_user")
    @patch("bi_bridge.metabase.provision_analyst")
    @patch("bi_bridge.metabase.get_user")
    @patch("bi_bridge.metabase._api")
    def test_backend_session_uses_server_only_random_password(
        self,
        api: unittest.mock.Mock,
        get_user: unittest.mock.Mock,
        provision: unittest.mock.Mock,
        get_metabase_user: unittest.mock.Mock,
        password_session: unittest.mock.Mock,
        _token: unittest.mock.Mock,
    ) -> None:
        get_user.return_value = {
            "open_id": "ou_1",
            "metabase_user_id": 4,
        }
        get_metabase_user.return_value = {
            "id": 4,
            "email": "user@example.com",
        }

        session_id = create_backend_session("ou_1")

        self.assertEqual(session_id, "metabase-session")
        provision.assert_called_once_with("ou_1")
        api.assert_called_once_with(
            "PUT",
            "/api/user/4/password",
            {"password": "server-only-password"},
        )
        password_session.assert_called_once_with(
            "user@example.com",
            "server-only-password",
        )


class DatabaseAccessTests(unittest.TestCase):
    @patch("bi_bridge.database.connection")
    def test_access_audit_wraps_before_and_after_as_jsonb(
        self,
        connect: MagicMock,
    ) -> None:
        database = MagicMock()
        connect.return_value.__enter__.return_value = database
        database.execute.return_value.fetchone.return_value = (
            {"status": "pending", "roles": []},
        )

        update_user_access(
            actor_open_id="ou_admin",
            target_open_id="ou_user",
            status="active",
            roles=("analyst",),
        )

        audit_params = database.execute.call_args_list[-1].args[1]
        self.assertIsInstance(audit_params[2], Jsonb)
        self.assertIsInstance(audit_params[3], Jsonb)


class BackendLoginTests(unittest.IsolatedAsyncioTestCase):
    @patch("bi_bridge.app.metabase_session_user_id", return_value=None)
    @patch(
        "bi_bridge.app.create_backend_session",
        return_value="personal-session",
    )
    @patch("bi_bridge.app.user_has_role", return_value=True)
    @patch("bi_bridge.app._session")
    async def test_analyst_receives_personal_metabase_session_cookie(
        self,
        portal_session: unittest.mock.Mock,
        _has_role: unittest.mock.Mock,
        create_session: unittest.mock.Mock,
        _existing_session: unittest.mock.Mock,
    ) -> None:
        portal_session.return_value = {
            "user": {
                "open_id": "ou_1",
                "status": "active",
                "is_admin": False,
                "metabase_user_id": 4,
            }
        }
        client = TestClient(TestServer(create_app(settings())))
        await client.start_server()
        try:
            response = await client.get("/backend", allow_redirects=False)
        finally:
            await client.close()

        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers["Location"], "https://bi.example.com")
        self.assertEqual(
            response.cookies["metabase.SESSION"].value,
            "personal-session",
        )
        self.assertTrue(response.cookies["metabase.SESSION"]["httponly"])
        self.assertTrue(response.cookies["metabase.SESSION"]["secure"])
        create_session.assert_called_once_with("ou_1")

    @patch("bi_bridge.app.metabase_session_user_id", return_value=None)
    @patch(
        "bi_bridge.app.create_backend_session",
        return_value="admin-personal-session",
    )
    @patch("bi_bridge.app.user_has_role", return_value=True)
    @patch("bi_bridge.app._session")
    async def test_portal_admin_with_analyst_role_receives_personal_session(
        self,
        portal_session: unittest.mock.Mock,
        _has_role: unittest.mock.Mock,
        create_session: unittest.mock.Mock,
        _existing_session: unittest.mock.Mock,
    ) -> None:
        portal_session.return_value = {
            "user": {
                "open_id": "ou_admin",
                "status": "active",
                "is_admin": True,
                "metabase_user_id": None,
            }
        }
        client = TestClient(TestServer(create_app(settings())))
        await client.start_server()
        try:
            response = await client.get("/backend", allow_redirects=False)
        finally:
            await client.close()

        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers["Location"], "https://bi.example.com")
        self.assertEqual(
            response.cookies["metabase.SESSION"].value,
            "admin-personal-session",
        )
        create_session.assert_called_once_with("ou_admin")

    @patch("bi_bridge.app.create_backend_session")
    @patch("bi_bridge.app.user_has_role", return_value=False)
    @patch("bi_bridge.app._session")
    async def test_portal_admin_without_analyst_role_keeps_password_entry(
        self,
        portal_session: unittest.mock.Mock,
        _has_role: unittest.mock.Mock,
        create_session: unittest.mock.Mock,
    ) -> None:
        portal_session.return_value = {
            "user": {
                "open_id": "ou_admin",
                "status": "active",
                "is_admin": True,
                "metabase_user_id": None,
            }
        }
        client = TestClient(TestServer(create_app(settings())))
        await client.start_server()
        try:
            response = await client.get("/backend", allow_redirects=False)
        finally:
            await client.close()

        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers["Location"], "https://bi.example.com")
        self.assertNotIn("metabase.SESSION", response.cookies)
        create_session.assert_not_called()


class DashboardViewerTests(unittest.IsolatedAsyncioTestCase):
    @patch("bi_bridge.app.user_has_role", return_value=False)
    @patch("bi_bridge.app.list_user_dashboards")
    @patch("bi_bridge.app._session")
    async def test_portal_uses_dashboard_module_accent(
        self,
        portal_session: unittest.mock.Mock,
        dashboards: unittest.mock.Mock,
        _has_role: unittest.mock.Mock,
    ) -> None:
        portal_session.return_value = {
            "user": {
                "open_id": "ou_1",
                "name": "测试用户",
                "status": "active",
                "is_admin": False,
            }
        }
        dashboards.return_value = [
            {
                "dashboard_code": "catalog-listing",
                "title": "商品与 Listing",
                "description": "",
            }
        ]
        client = TestClient(TestServer(create_app(settings())))
        await client.start_server()
        try:
            response = await client.get("/portal")
            body = await response.text()
        finally:
            await client.close()

        self.assertEqual(response.status, 200)
        self.assertIn('style="--accent:#0F9F8F"', body)
        self.assertIn("商品层级、Listing映射与异常覆盖分析", body)

    @patch("bi_bridge.app.get_allowed_dashboard")
    @patch("bi_bridge.app._session")
    async def test_dashboard_viewer_has_workspace_controls(
        self,
        portal_session: unittest.mock.Mock,
        allowed_dashboard: unittest.mock.Mock,
    ) -> None:
        portal_session.return_value = {
            "user": {
                "open_id": "ou_1",
                "status": "active",
                "is_admin": False,
            }
        }
        allowed_dashboard.return_value = {
            "dashboard_code": "sales-analysis",
            "title": "销量分析",
            "description": "按日期和店铺筛选销量",
            "metabase_dashboard_id": 5,
            "locked_params": {},
        }
        client = TestClient(
            TestServer(create_app(settings(embedding_secret="embed-secret")))
        )
        await client.start_server()
        try:
            response = await client.get("/dashboard/sales-analysis")
            body = await response.text()
        finally:
            await client.close()

        self.assertEqual(response.status, 200)
        self.assertIn('id="fullscreen-button"', body)
        self.assertIn("reloadDashboard()", body)
        self.assertIn("选择筛选条件后点击“应用”", body)
        self.assertIn("background=false", body)
        self.assertIn("--dashboard-accent:#6C5CE7", body)


if __name__ == "__main__":
    unittest.main()
