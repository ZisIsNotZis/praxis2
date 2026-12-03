# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false
import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler

from praxis2.model import (
    VOLCENGINE_CODING_URL,
    CredentialsUnavailable,
    Model,
    ModelError,
)


class ModelConfigurationTest(TestCase):
    def request(self, model, **options):
        response = MagicMock()
        response.__enter__.return_value.read1.side_effect = [
            b'{"choices":[{"finish_reason":"stop","message":{"content":"ok"}}]}', b"",
        ]
        message = {"role": "assistant", "content": "earlier", "reasoning_content": "private"}
        with patch("praxis2.model.urlopen", return_value=response) as transport:
            model.complete([message], [], **options)
        self.assertEqual(message["reasoning_content"], "private")
        request = transport.call_args.args[0]
        return request, json.loads(request.data)

    def test_explicit_generic_endpoint_uses_standard_history_and_lazy_key(self):
        with patch.dict("os.environ", {"PRAXIS2_MODEL_API_KEY": "ambient-fixture"}):
            supplier = MagicMock(side_effect=["first-fixture", "second-fixture", None])
            model = Model(base_url="https://models.fixture/v1/", model="deepseek-like-id", effort="custom-high",
                          reasoning_replay="keep", credential_supplier=supplier)
            supplier.assert_not_called()
            request, body = self.request(model)
            self.assertEqual(request.full_url, "https://models.fixture/v1/chat/completions")
            self.assertEqual(request.get_header("Authorization"), "Bearer first-fixture")
            self.assertEqual(body["model"], "deepseek-like-id")
            self.assertEqual(body["reasoning_effort"], "custom-high")
            self.assertNotIn("thinking", body)
            self.assertNotIn("reasoning_content", body["messages"][0])
            self.assertEqual(self.request(model)[0].get_header("Authorization"), "Bearer second-fixture")
            with self.assertRaises(CredentialsUnavailable):
                model.key()

    def test_deepseek_history_modes_preserve_explicit_and_environment_behavior(self):
        for mode, reasoning in (("keep", "private"), ("strip", ""), ("off", None)):
            with self.subTest(mode=mode):
                model = Model(base_url="https://compatible.fixture", model="custom-id",
                              effort="high", reasoning_replay=mode, deepseek_compatible=True,
                              credential_supplier=lambda: "fixture-key")
                _, body = self.request(model)
                self.assertEqual(body["messages"][0].get("reasoning_content"), reasoning)
                self.assertEqual(body["thinking"]["type"], "disabled" if mode == "off" else "enabled")
        with patch.dict("os.environ", {"PRAXIS2_MODEL_BASE_URL": "https://compatible.fixture",
                                       "PRAXIS2_MODEL_ID": "deepseek-legacy",
                                       "PRAXIS2_REASONING_REPLAY": "strip",
                                       "PRAXIS2_MODEL_API_KEY": "fixture-key"}, clear=True):
            _, body = self.request(Model())
        self.assertEqual(body["messages"][0]["reasoning_content"], "")

    def test_credential_is_neither_forwarded_on_redirect_nor_reported_in_http_error(self):
        key = "secret-fixture-key"
        model = Model(base_url="https://models.fixture/v1", credential_supplier=lambda: key)
        request, _ = self.request(model)
        redirected = HTTPRedirectHandler().redirect_request(
            request, None, 302, "Found", {}, "https://other.fixture"
        )
        self.assertIsNone(redirected.get_header("Authorization"))

        detail = json.dumps({"error": {"message": f"{key} then Bearer {key}"}}).encode()
        error = HTTPError(model.url, 429, "Rate limit", {}, BytesIO(detail))
        with patch("praxis2.model.urlopen", side_effect=error), self.assertRaises(ModelError) as caught:
            model.complete([{"role": "user", "content": "Check."}], [])
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(str(caught.exception), "HTTP 429: [redacted] then Bearer [redacted]")

    def test_output_limit_drops_private_reasoning_in_strip_mode(self):
        model = Model(base_url="https://models.fixture/v1", reasoning_replay="strip",
                      credential_supplier=lambda: "fixture-key")
        response = MagicMock()
        response.__enter__.return_value.read1.side_effect = [
            b'{"choices":[{"finish_reason":"length","message":{"content":"partial","reasoning_content":"private"}}]}',
            b"",
        ]
        with patch("praxis2.model.urlopen", return_value=response), self.assertRaises(ModelError) as error:
            model.complete([{"role": "user", "content": "Check."}], [])
        self.assertTrue(error.exception.output_limited)
        self.assertIsNotNone(error.exception)
        usage = getattr(error.exception, "usage", None) or {}
        self.assertEqual(usage["returned_reasoning_chars"], 7)
        self.assertEqual(error.exception.reply, {"content": "partial"})

    def test_coding_plan_retry_explicitly_disables_thinking(self):
        model = Model(base_url=VOLCENGINE_CODING_URL, effort="high", reasoning_replay="strip",
                      credential_supplier=lambda: "fixture-key")
        self.assertEqual(self.request(model)[1]["reasoning_effort"], "high")
        _, retry = self.request(model, short_retry=True)
        self.assertEqual(retry["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", retry)
