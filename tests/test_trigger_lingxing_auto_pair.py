from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import trigger_lingxing_auto_pair as pair  # noqa: E402

SUCCESS_BODY = json.dumps(
    {
        "code": 1,
        "msg": "成功",
        "data": {"launched": True},
        "request_id": "abc",
        "req_time_sequence": "2",
    },
    ensure_ascii=False,
)


class PayloadAndHeadersTest(unittest.TestCase):
    def test_payload_matches_web_button(self) -> None:
        self.assertEqual(
            pair.PAYLOAD,
            {"matchType": [1], "ruleType": "2", "req_time_sequence": "2"},
        )

    def test_headers_include_token_and_request_id(self) -> None:
        headers = pair.build_headers("secret-token", "req-1", pair.account_headers({}))
        self.assertEqual(headers["auth-token"], "secret-token")
        self.assertEqual(headers["X-AK-Request-Id"], "req-1")
        self.assertEqual(headers["Content-Type"], "application/json;charset=UTF-8")
        self.assertEqual(headers["Origin"], "https://erp.lingxing.com")
        self.assertEqual(headers["Referer"], "https://erp.lingxing.com")
        self.assertEqual(headers["AK-Client-Type"], "web")
        self.assertEqual(headers["AK-Origin"], "https://erp.lingxing.com")
        self.assertEqual(headers["X-AK-ENV-KEY"], "SAAS-36")
        self.assertEqual(headers["X-AK-Company-Id"], "901497133595935232")
        self.assertEqual(headers["X-AK-Uid"], "11230928")
        self.assertEqual(headers["X-AK-Zid"], "10656437")
        self.assertEqual(headers["X-AK-Version"], "3.9.7.2.0.043")
        self.assertIn("Chrome/158.0.0.0", headers["User-Agent"])

    def test_account_headers_can_be_overridden(self) -> None:
        account = pair.account_headers(
            {
                pair.COMPANY_ID_ENV: "111",
                pair.UID_ENV: "222",
                pair.ZID_ENV: "333",
                pair.AK_VERSION_ENV: "9.9.9",
            }
        )
        self.assertEqual(
            account,
            {
                "X-AK-Company-Id": "111",
                "X-AK-Uid": "222",
                "X-AK-Zid": "333",
                "X-AK-Version": "9.9.9",
            },
        )

    def test_describe_headers_never_prints_token(self) -> None:
        headers = pair.build_headers("top-secret-value", "req-1", pair.account_headers({}))
        description = pair.describe_headers(headers)
        self.assertNotIn("top-secret-value", description)
        self.assertIn("auth-token=<redacted>", description)


class TokenTest(unittest.TestCase):
    def test_missing_token_is_config_error(self) -> None:
        with self.assertRaises(pair.ConfigError) as ctx:
            pair.load_token({})
        self.assertIn("LINGXING_AUTH_TOKEN", str(ctx.exception))

    def test_blank_token_is_config_error(self) -> None:
        with self.assertRaises(pair.ConfigError):
            pair.load_token({pair.TOKEN_ENV: "   "})

    def test_token_with_inner_whitespace_is_config_error(self) -> None:
        with self.assertRaises(pair.ConfigError) as ctx:
            pair.load_token({pair.TOKEN_ENV: "abc def"})
        self.assertIn("空白", str(ctx.exception))

    def test_token_trailing_newline_is_stripped(self) -> None:
        self.assertEqual(
            pair.load_token({pair.TOKEN_ENV: "  token-value\n"}),
            "token-value",
        )


class EvaluateResponseTest(unittest.TestCase):
    def test_reference_success_response(self) -> None:
        outcome = pair.evaluate_response(200, SUCCESS_BODY)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.exit_code, 0)
        self.assertIs(outcome.launched, True)

    def test_code_as_string_one_is_accepted(self) -> None:
        body = json.dumps({"code": "1", "msg": "成功", "data": {"launched": True}})
        self.assertTrue(pair.evaluate_response(200, body).ok)

    def test_msg_without_success_fails(self) -> None:
        body = json.dumps({"code": 1, "msg": "处理中", "data": {"launched": True}})
        outcome = pair.evaluate_response(200, body)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.exit_code, 1)

    def test_launched_false_fails(self) -> None:
        body = json.dumps({"code": 1, "msg": "成功", "data": {"launched": False}})
        outcome = pair.evaluate_response(200, body)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.exit_code, 1)
        self.assertIs(outcome.launched, False)

    def test_missing_data_fails(self) -> None:
        body = json.dumps({"code": 1, "msg": "成功"})
        outcome = pair.evaluate_response(200, body)
        self.assertFalse(outcome.ok)
        self.assertIsNone(outcome.launched)

    def test_business_failure_is_not_retryable(self) -> None:
        body = json.dumps({"code": 200, "msg": "规则不存在"})
        outcome = pair.evaluate_response(200, body)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.exit_code, 1)
        self.assertFalse(outcome.retryable)

    def test_busy_business_failure_is_retryable(self) -> None:
        body = json.dumps({"code": 400, "msg": "请求太频繁:请一分钟 后重试"})
        self.assertTrue(pair.evaluate_response(200, body).retryable)
        body = json.dumps({"code": 500, "msg": "请求连接异常"})
        self.assertTrue(pair.evaluate_response(200, body).retryable)

    def test_http_401_is_auth_failure(self) -> None:
        outcome = pair.evaluate_response(401, "")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.exit_code, 3)

    def test_http_401_with_json_body_is_auth_failure(self) -> None:
        body = json.dumps({"code": 20001, "msg": "请重新登录"})
        outcome = pair.evaluate_response(401, body)
        self.assertEqual(outcome.exit_code, 3)

    def test_auth_business_code_is_auth_failure(self) -> None:
        body = json.dumps({"code": 1001, "msg": "登录态失效"})
        outcome = pair.evaluate_response(200, body)
        self.assertEqual(outcome.exit_code, 3)
        self.assertFalse(outcome.retryable)

    def test_non_json_200_is_auth_failure(self) -> None:
        outcome = pair.evaluate_response(200, "<html>login</html>")
        self.assertEqual(outcome.exit_code, 3)

    def test_non_json_500_is_retryable(self) -> None:
        outcome = pair.evaluate_response(502, "<html>bad gateway</html>")
        self.assertEqual(outcome.exit_code, 1)
        self.assertTrue(outcome.retryable)

    def test_http_500_is_retryable(self) -> None:
        body = json.dumps({"code": 1, "msg": "成功", "data": {"launched": True}})
        outcome = pair.evaluate_response(500, body)
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.retryable)

    def test_http_400_is_not_retryable(self) -> None:
        body = json.dumps({"code": 1, "msg": "成功", "data": {"launched": True}})
        outcome = pair.evaluate_response(400, body)
        self.assertFalse(outcome.ok)
        self.assertFalse(outcome.retryable)

    def test_missing_code_fails(self) -> None:
        outcome = pair.evaluate_response(200, json.dumps({"msg": "成功"}))
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.exit_code, 1)


class RunLoopTest(unittest.TestCase):
    def _success_post(self, calls: list[str]):
        def post(headers, *, timeout):
            calls.append(headers["X-AK-Request-Id"])
            self.assertEqual(timeout, pair.TIMEOUT_SECONDS)
            self.assertEqual(headers["auth-token"], "secret")
            return 200, SUCCESS_BODY

        return post

    def test_success_posts_exactly_once(self) -> None:
        calls: list[str] = []
        sleeps: list[float] = []
        code = pair.run(
            token="secret",
            post=self._success_post(calls),
            sleep=sleeps.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(calls[0], calls[0].lower())

    def test_network_error_retries_once_then_succeeds(self) -> None:
        calls: list[str] = []
        sleeps: list[float] = []
        success = self._success_post(calls)

        def post(headers, *, timeout):
            if not calls:
                calls.append(headers["X-AK-Request-Id"])
                raise pair.NetworkError("TimeoutError: timed out")
            return success(headers, timeout=timeout)

        code = pair.run(token="secret", post=post, sleep=sleeps.append)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1])
        self.assertEqual(sleeps, [pair.RETRY_DELAY_SECONDS])

    def test_network_error_twice_fails(self) -> None:
        calls: list[str] = []

        def post(headers, *, timeout):
            calls.append(headers["X-AK-Request-Id"])
            raise pair.NetworkError("URLError: connection reset")

        code = pair.run(token="secret", post=post, sleep=lambda _: None)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), pair.MAX_ATTEMPTS)

    def test_retryable_http_status_retries_once(self) -> None:
        calls: list[str] = []

        def post(headers, *, timeout):
            calls.append(headers["X-AK-Request-Id"])
            if len(calls) == 1:
                return 502, "<html>bad gateway</html>"
            return 200, SUCCESS_BODY

        code = pair.run(token="secret", post=post, sleep=lambda _: None)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)

    def test_non_retryable_failure_stops_immediately(self) -> None:
        calls: list[str] = []

        def post(headers, *, timeout):
            calls.append(headers["X-AK-Request-Id"])
            return 200, json.dumps({"code": 200, "msg": "规则不存在"})

        code = pair.run(token="secret", post=post, sleep=lambda _: None)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)

    def test_auth_failure_returns_exit_3(self) -> None:
        def post(headers, *, timeout):
            return 401, ""

        code = pair.run(token="secret", post=post, sleep=lambda _: None)
        self.assertEqual(code, 3)

    def test_dry_run_never_sends_request(self) -> None:
        def post(headers, *, timeout):  # pragma: no cover - 不应被调用
            raise AssertionError("dry-run 不得发起真实请求")

        code = pair.run(token="", post=post, dry_run=True)
        self.assertEqual(code, 0)


class MainTest(unittest.TestCase):
    def test_missing_token_exits_2(self) -> None:
        with patch.dict(pair.os.environ, {}, clear=True):
            self.assertEqual(pair.main([]), 2)

    def test_dry_run_without_token_exits_0(self) -> None:
        with patch.dict(pair.os.environ, {}, clear=True):
            self.assertEqual(pair.main(["--dry-run"]), 0)

    def test_main_uses_env_token(self) -> None:
        calls: list[str] = []

        def post(headers, *, timeout):
            calls.append(headers["auth-token"])
            return 200, SUCCESS_BODY

        with patch.dict(
            pair.os.environ,
            {pair.TOKEN_ENV: "env-token"},
            clear=True,
        ), patch.object(pair, "_post_once", side_effect=post):
            self.assertEqual(pair.main([]), 0)
        self.assertEqual(calls, ["env-token"])


if __name__ == "__main__":
    unittest.main()
