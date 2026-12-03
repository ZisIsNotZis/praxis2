# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false, reportOperatorIssue=false, reportGeneralTypeIssues=false
import json
import unittest
from email.message import Message
from email.utils import formatdate
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from praxis2.model import (
    VOLCENGINE_CODING_URL,
    ConcurrencyLimit,
    InsufficientBalance,
    Model,
    ModelError,
    rate_limit_telemetry,
)
from praxis2.responses import ResponsesModel


def response_headers(**values):
    fields = Message()
    for name, value in values.items():
        fields[name.replace("_", "-")] = value
    return fields


class ProviderTelemetryTests(unittest.TestCase):
    def test_parse_rate_windows_and_retry_after(self):
        headers = response_headers(
            retry_after=formatdate(1100, usegmt=True),
            x_ratelimit_limit_requests="20", x_ratelimit_remaining_requests="5", x_ratelimit_reset_requests="2m500ms",
            x_ratelimit_limit_tokens="100", x_ratelimit_remaining_tokens="120",
            x_ratelimit_limit_project_tokens="50", x_ratelimit_remaining_project_tokens="0",
            x_ratelimit_reset_project_tokens="anything",
            x_codex_primary_used_percent="42",
        )
        telemetry = rate_limit_telemetry(headers, now=1000)
        self.assertEqual(telemetry["retry_after"], 100)
        self.assertEqual(telemetry["quota_windows"], [
            {"name": "requests", "scope": "request_rate", "used_percent": 75, "limit": 20,
             "remaining": 5, "observed_at": 1000, "reset_at": 1120.5},
            {"name": "project-tokens", "scope": "request_rate", "used_percent": 100,
             "limit": 50, "remaining": 0, "observed_at": 1000},
        ])
        self.assertEqual(rate_limit_telemetry(response_headers(retry_after="2.5")), {"retry_after": 2.5})
        self.assertEqual(rate_limit_telemetry(response_headers(retry_after="-1")), {})

    def test_completions_preserves_headers_on_success_with_credentialless_local_route(self):
        model = Model(base_url="http://127.0.0.1:8181/v1", model="local",
                      credential_supplier=lambda: "", allow_unauthenticated=True)
        response = BytesIO(json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": "OK"}}]
        }).encode())
        response.headers = response_headers(x_ratelimit_limit_tokens="100", x_ratelimit_remaining_tokens="50")
        with patch("praxis2.model.urlopen", return_value=response) as request:
            reply, usage = model.complete([], [])
        self.assertEqual(reply["content"], "OK")
        self.assertFalse(request.call_args.args[0].has_header("Authorization"))
        self.assertEqual(usage["quota_windows"][0]["used_percent"], 50)

    def test_completions_distinguishes_balance_concurrency_and_request_errors(self):
        model = Model(base_url="https://api.deepseek.com", model="deepseek-flash",
                      credential_supplier=lambda: "local-test-key")
        cases = [
            (429, {"message": "account concurrency limit of 8"}, ConcurrencyLimit, True, True),
            (402, {"message": "Balance empty"}, InsufficientBalance, True, False),
            (422, {"code": "rate_limit_exceeded", "message": "Bad request"}, ModelError, False, False),
            (503, {"code": "server_is_overloaded", "message": "Model busy"}, ModelError, False, True),
        ]
        for status, payload, exception, limited, retryable in cases:
            with self.subTest(status=status):
                fault = HTTPError(model.url, status, "", response_headers(retry_after="12"),
                                  BytesIO(json.dumps({"error": payload}).encode()))
                with patch("praxis2.model.urlopen", side_effect=fault), self.assertRaises(exception) as caught:
                    model.complete([], [])
                self.assertEqual(caught.exception.account_limited, limited)
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.retryable, retryable)
                self.assertEqual(caught.exception.retry_after, 12)

    def test_responses_quota_errors_preserve_rate_observations_and_redact_credentials(self):
        token = "oauth-test-token"
        model = ResponsesModel(SimpleNamespace(session=lambda: (token, None),
                                                headers=lambda: {"Authorization": f"Bearer {token}"}))
        fields = response_headers(retry_after="5", x_request_id=f"request-{token}",
                                  x_ratelimit_limit_requests="10", x_ratelimit_remaining_requests="1")
        cases = [(429, "subscription_sharing_usage_limit_exceeded", True, False),
                 (429, "slow_down", False, True),
                 (422, "rate_limit_exceeded", False, False)]
        for status, code, limited, retryable in cases:
            with self.subTest(code=code):
                fault = HTTPError("https://api.openai.com/v1/responses", status, "", fields, BytesIO(json.dumps(
                    {"error": {"code": code, "param": token, "message": f"Details about {token}"}}
                ).encode()))
                with patch("praxis2.responses.urlopen", side_effect=fault), self.assertRaises(ModelError) as caught:
                    model.complete([], [])
                error = caught.exception
                self.assertEqual(error.code, code)
                self.assertEqual(error.status, status)
                self.assertEqual(error.account_limited, limited)
                self.assertEqual(error.retryable, retryable)
                self.assertEqual(error.retry_after, 5)
                self.assertEqual(error.quota_windows[0]["scope"], "request_rate")
                self.assertNotIn(token, str(error))

    def test_volcengine_subscription_fault_records_only_verified_exhausted_window(self):
        model = Model(base_url=VOLCENGINE_CODING_URL, model="test", credential_supplier=lambda: "local-test-key")
        message = "You have exceeded the weekly usage quota. It will reset at 2026-11-25 08:00:00 +0800 CST."
        now = 1795564740
        for status, code, detail, limited, has_window in (
            (429, "QuotaExceeded", message, True, True),
            (429, "AccountQuotaExceeded", message, True, True),
            (429, "ServerOverloaded", message, False, False),
            (422, "QuotaExceeded", message, True, True),
            (422, "QuotaExceeded", "Invalid request.", False, False),
            (422, "InvalidParameter", message, False, False),
        ):
            with self.subTest(status=status, code=code, detail=detail):
                payload = {"error": {"code": code, "message": detail}}
                fault = HTTPError(model.url, status, "", Message(), BytesIO(json.dumps(payload).encode()))
                with patch("praxis2.model.time.time", return_value=now), \
                        patch("praxis2.model.urlopen", side_effect=fault), self.assertRaises(ModelError) as caught:
                    model.complete([], [])
                error = caught.exception
                self.assertEqual(error.account_limited, limited)
                self.assertEqual(error.retryable, status == 429)
                if has_window:
                    self.assertEqual(error.quota_windows, [{
                        "name": "weekly", "scope": "subscription", "used_percent": 100,
                        "observed_at": now, "reset_at": 1795564800,
                    }])
                    self.assertEqual(error.retry_after, 60)
                else:
                    self.assertEqual(error.quota_windows, [])
