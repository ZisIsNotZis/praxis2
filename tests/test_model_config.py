# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false
import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler

from praxis2.metrics import Activity

from praxis2.model import (
    VOLCENGINE_CODING_URL,
    CredentialsUnavailable,
    Model,
    ModelError,
    ModelTransportError,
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

    def test_explicit_window_rejects_large_request_before_transport(self):
        with patch.dict("os.environ", {"PRAXIS2_MAX_OUTPUT_TOKENS": "1000"}):
            model = Model(base_url="http://localhost:8080/v1", model="fixture", window=4096)
        with patch("praxis2.model.urlopen") as transport:
            with self.assertRaises(ModelError) as blocked:
                model.complete([{"role": "user", "content": "x" * 5000}], [])
        self.assertTrue(blocked.exception.overflow)
        self.assertEqual(blocked.exception.code, "context_blocked")
        transport.assert_not_called()

    def test_attachment_overflow_explains_why_counting_is_conservative(self):
        with patch.dict("os.environ", {"PRAXIS2_MAX_OUTPUT_TOKENS": "1000"}):
            model = Model(base_url="http://localhost:8080/v1", model="fixture", window=4096,
                          llama_cpp_tokenizer=True)
        content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 4000}}]
        with patch("praxis2.model.urlopen") as transport:
            with self.assertRaisesRegex(ModelError, "estimate includes encoded attachments") as blocked:
                model.complete([{"role": "user", "content": content}], [])
        self.assertEqual(blocked.exception.code, "context_blocked")
        transport.assert_not_called()

    def test_llama_cpp_preflight_uses_rendered_prompt_and_fails_closed(self):
        url = "http://localhost:8080/v1"
        with patch.dict("os.environ", {"PRAXIS2_MAX_OUTPUT_TOKENS": "10",
                                       "PRAXIS2_LLAMA_CPP_TOKENIZER_URL": url}):
            model = Model(base_url=url, model="fixture", window=1000, allow_unauthenticated=True)
            messages = [{"role": "user", "content": "x" * 1500}]
            reply = {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}
            for tokens in ([1] * 990, [1] * 991, None):
                with self.subTest(count=None if tokens is None else len(tokens)):
                    responses = [{"prompt": "rendered"}, {"tokens": tokens}, reply]
                    with patch("praxis2.model.urlopen",
                               side_effect=[BytesIO(json.dumps(body).encode()) for body in responses]) as transport:
                        if tokens is not None and len(tokens) == 990:
                            message, _ = model.complete(messages, [])
                            self.assertEqual(message["content"], "ok")
                        else:
                            with self.assertRaises(ModelError) as blocked:
                                model.complete(messages, [])
                            self.assertTrue(blocked.exception.overflow)
                    requests = [call.args[0] for call in transport.call_args_list]
                    self.assertEqual(requests[0].full_url, "http://localhost:8080/apply-template")
                    self.assertEqual(json.loads(requests[0].data)["messages"], messages)
                    self.assertEqual(requests[1].full_url, "http://localhost:8080/tokenize")
                    self.assertEqual(json.loads(requests[1].data)["content"], "rendered")
                    self.assertEqual(len(requests), 3 if tokens is not None and len(tokens) == 990 else 2)

    def test_llama_cpp_preflight_retries_unavailable_counter_without_inference(self):
        url = "http://localhost:8080/v1"
        with patch.dict("os.environ", {"PRAXIS2_MAX_OUTPUT_TOKENS": "10",
                                       "PRAXIS2_LLAMA_CPP_TOKENIZER_URL": url}):
            model = Model(base_url=url, model="fixture", window=1000, allow_unauthenticated=True)
        messages = [{"role": "user", "content": "x" * 1500}]
        with patch.dict("os.environ", {"PRAXIS2_LLAMA_CPP_TOKENIZER_URL": url}):
            for status in (502, 404):
                with self.subTest(status=status):
                    error = HTTPError(url, status, "Counter unavailable", {}, BytesIO(b""))
                    with patch("praxis2.model.urlopen", side_effect=error) as transport:
                        expected = ModelTransportError if status == 502 else ModelError
                        with self.assertRaises(expected) as blocked:
                            model.complete(messages, [])
                    self.assertEqual(blocked.exception.overflow, status == 404)
                    transport.assert_called_once()
                    self.assertTrue(transport.call_args.args[0].full_url.endswith("/apply-template"))

    def test_llama_cpp_text_preflight_cannot_admit_oversized_image_request(self):
        url = "http://localhost:8080/v1"
        with patch.dict("os.environ", {"PRAXIS2_MAX_OUTPUT_TOKENS": "10",
                                       "PRAXIS2_LLAMA_CPP_TOKENIZER_URL": url}):
            model = Model(base_url=url, model="fixture", window=1000, allow_unauthenticated=True)
            content = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 1500}}]
            with patch("praxis2.model.urlopen") as transport:
                with self.assertRaises(ModelError) as blocked:
                    model.complete([{"role": "user", "content": content}], [])
        self.assertTrue(blocked.exception.overflow)
        transport.assert_not_called()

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
        usage = caught.exception.usage
        self.assertEqual(usage["model"], model.model)
        self.assertIsInstance(usage["started_at_ms"], int)
        self.assertNotIn("prompt_tokens", usage)
        self.assertNotIn("billing_nano", usage)

    def test_http_failure_without_token_counts_appears_in_model_statistics(self):
        model = Model(base_url="https://models.fixture/v1", credential_supplier=lambda: "fixture-key")
        error = HTTPError(model.url, 503, "Unavailable", {"Retry-After": "120"}, BytesIO(b""))
        with patch("praxis2.model.urlopen", side_effect=error), self.assertRaises(ModelTransportError) as caught:
            model.complete([{"role": "user", "content": "Check."}], [])
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.retry_after, 120)

        activity = Activity()
        activity.record("/", {"role": "_meta", "kind": "error", "usage": caught.exception.usage,
                              "time": "2026-12-11T06:00:00+00:00"})
        stats = Activity.usage_in_range([activity], None, None)
        sample, = stats["model_usage"]
        self.assertEqual(sample["model"], model.model)
        self.assertEqual(sample["requests"], 1)
        self.assertEqual(sample["failed_requests"], 1)
        self.assertEqual(sample["priced"], 0)
        self.assertNotIn("prompt_tokens", sample)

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
