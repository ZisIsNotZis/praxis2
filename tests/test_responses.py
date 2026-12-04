# ruff: noqa: SIM117
# pyright: reportOptionalSubscript=false, reportIncompatibleMethodOverride=false,  reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false, reportOperatorIssue=false, reportGeneralTypeIssues=false
import json
import time
import unittest
from contextlib import closing
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from praxis2.model import (
    RESPONSES_REPLAY,
    CredentialsUnavailable,
    InsufficientBalance,
    ModelError,
    ModelTransportError,
    RoutesWaiting,
)
from praxis2.responses import InvalidReplay, ResponsesModel
from praxis2.routed_model import RoutedModel
from praxis2.routing import Route, Router
from praxis2.runtime import Harness


def stream(*events):
    chunks = [b": heartbeat\r\n\r\n"]
    for event in events:
        frame = b"data: " + json.dumps(event).encode() + b"\r\n\r\n"
        chunks.extend([frame[:3], frame[3:]])
    response = BytesIO()
    response.read1 = lambda size: chunks.pop(0) if chunks else b""
    response.headers = {"x-request-id": "req_test"}
    return response


class ResponsesTests(unittest.TestCase):
    def setUp(self):
        self.token = "test-access-token"
        with patch.dict("os.environ", {}, clear=True):
            self.model = ResponsesModel(SimpleNamespace(session=lambda: (self.token, None)))

    def test_chatml_tool_turn_and_followup(self):
        messages = [
            {"role": "system", "content": "Use the local tools."},
            {"role": "user", "content": [
                {"type": "text", "text": "Read the files."},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            ]},
            {"role": "assistant", "content": "Starting.", "reasoning_content": "Legacy private reasoning"},
        ]
        tools = [{"type": "function", "function": {"name": "read", "description": "Read a file",
                  "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]
        calls = [
            {"type": "function_call", "id": "fc_1", "call_id": "call_1",
             "name": "read", "arguments": '{"path":"README.md"}', "status": "completed"},
            {"type": "function_call", "id": "fc_2", "call_id": "call_2",
             "name": "read", "arguments": '{"path":"AGENTS.md"}', "status": "completed"},
        ]
        text = {"type": "message", "content": [{"type": "output_text", "text": "Read both files."}]}
        summary = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Reading two files."}]}
        first = stream({"type": "response.created"}, {"type": "response.completed", "response": {
            "output": [summary, *calls], "usage": {"input_tokens": 16, "output_tokens": 23,
                                                   "input_tokens_details": {"cached_tokens": 7},
                                                   "output_tokens_details": {"reasoning_tokens": 13}},
        }})
        second = stream({"type": "response.completed", "response": {"output": [text]}})
        with patch("praxis2.responses.urlopen", side_effect=[first, second]) as request:
            reply, usage = self.model.complete(messages, tools)
            self.assertEqual(reply["reasoning_content"], "Reading two files.")
            self.assertEqual([call["id"] for call in reply["tool_calls"]], ["call_1", "call_2"])
            self.assertEqual(usage["cache_miss_tokens"], 9)
            self.assertEqual(usage["reasoning_tokens"], 13)
            self.assertEqual(usage["replayed_reasoning_chars"], 0)
            followup = messages + [reply, *(
                {"role": "tool", "content": f"File {n}", "tool_call_id": f"call_{n}"} for n in (1, 2)
            )]
            reply, _ = self.model.complete(followup, tools)
            self.assertEqual(reply["content"], "Read both files.")
        sent = request.call_args.args[0]
        body = json.loads(sent.data)
        self.assertEqual(sent.full_url, "https://api.openai.com/v1/responses")
        self.assertEqual(sent.get_header("Authorization"), f"Bearer {self.token}")
        self.assertEqual(body["model"], "gpt-6.2-sol")
        self.assertEqual(body["reasoning"]["effort"], "medium")
        self.assertTrue(body["stream"])
        self.assertFalse(body["store"])
        self.assertNotIn("max_output_tokens", body)
        self.assertEqual(body["input"], [
            {"type": "additional_tools", "role": "developer", "tools": [
                {"type": "function", **tools[0]["function"], "strict": False},
            ]},
            {"role": "developer", "content": messages[0]["content"]},
            {"role": "user", "content": [
                {"type": "input_text", "text": "Read the files."},
                {"type": "input_image", "image_url": "data:image/png;base64,AA==", "detail": "auto"},
            ]},
            {"role": "assistant", "content": "Starting."},
            {"type": "function_call", "call_id": "call_1", "name": "read", "arguments": '{"path":"README.md"}'},
            {"type": "function_call", "call_id": "call_2", "name": "read", "arguments": '{"path":"AGENTS.md"}'},
            {"type": "function_call_output", "call_id": "call_1", "output": "File 1"},
            {"type": "function_call_output", "call_id": "call_2", "output": "File 2"},
        ])

    def test_partial_events_do_not_return_tool_calls(self):
        started = {"type": "response.output_item.done", "item": {
            "type": "function_call", "call_id": "call_1", "name": "read", "arguments": "{}",
        }}
        with patch("praxis2.responses.urlopen", return_value=stream(started)):
            with self.assertRaisesRegex(ModelError, "before a terminal event") as failure:
                self.model.complete([], [])
        self.assertTrue(failure.exception.retryable)
        self.assertEqual(failure.exception.transport_reason, "missing_terminal_event")
        quota = {"type": "response.failed", "response": {
            "error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "Limit hit"},
            "usage": {"input_tokens": 12, "output_tokens": 0},
        }}
        with patch("praxis2.responses.urlopen", return_value=stream(started, quota)):
            with self.assertRaisesRegex(InsufficientBalance, "ChatGPT plan usage limit reached") as failure:
                self.model.complete([], [])
        self.assertEqual(failure.exception.usage["prompt_tokens"], 12)

    def test_nested_stream_error_preserves_subscription_limit(self):
        event = {"type": "error", "sequence_number": 1, "error": {
            "type": "usage_limit_error", "code": "subscription_sharing_usage_limit_exceeded",
            "param": None, "message": "Limit hit",
        }}
        with patch("praxis2.responses.urlopen", return_value=stream(event)):
            with self.assertRaises(InsufficientBalance) as failure:
                self.model.complete([], [])
        self.assertEqual(failure.exception.code, "subscription_sharing_usage_limit_exceeded")

    def test_stream_overload_is_transient(self):
        error = {"code": "server_is_overloaded", "message": "Our servers are currently overloaded."}
        events = [
            {"type": "error", "error": error},
            {"type": "response.failed", "response": {"error": error}},
        ]
        for event in events:
            with self.subTest(event=event), patch("praxis2.responses.urlopen", return_value=stream(event)):
                with self.assertRaises(ModelError) as failure:
                    self.model.complete([], [])
                self.assertTrue(failure.exception.retryable)
                self.assertFalse(failure.exception.account_limited)

    def test_stream_overload_cools_primary_and_continues_on_fallback(self):
        event = {"type": "error", "code": "server_is_overloaded", "message": "Model busy"}
        fallback = SimpleNamespace(complete=lambda *args, **kwargs: ({"content": "Continued."}, {}), window=128_000)
        with TemporaryDirectory() as directory, patch("praxis2.responses.urlopen", return_value=stream(event)):
            router = Router(Path(directory) / "routes.json", [Route("ChatGPT", self.model),
                            Route("Fallback", fallback)])
            routed = RoutedModel(router)
            reply, usage = routed.complete([], [], project="/project")
            self.assertEqual(reply["content"], "Continued.")
            self.assertEqual(usage["route_attempts"][0]["code"], "server_is_overloaded")
            self.assertEqual(router.select("/another-project").route.label, "Fallback")

    def test_content_rejection_stops_only_the_rejected_request(self):
        event = {"type": "error", "code": "cyber_policy", "message": "Request blocked by the provider."}
        fallback = SimpleNamespace(complete=lambda *args, **kwargs: ({"content": "Fallback."}, {}), window=128_000)
        with TemporaryDirectory() as directory, patch("praxis2.responses.urlopen", return_value=stream(event)):
            router = Router(Path(directory) / "routes.json", [Route("ChatGPT", self.model),
                            Route("Fallback", fallback)])
            routed = RoutedModel(router)
            with self.assertRaisesRegex(ModelError, "cyber_policy") as failure:
                routed.complete([], [], project="/project")
            self.assertFalse(failure.exception.retryable)
            self.assertEqual([a["entry"] for a in failure.exception.usage["route_attempts"]], ["ChatGPT"])
            self.assertEqual(router.select("/another-project", preview=True).route.label, "ChatGPT")

    def test_unexplained_terminal_failure_is_transient(self):
        cases = [{"type": "error"}, {"type": "response.failed", "response": {"status": "failed"}}]
        for event in cases:
            with self.subTest(event=event), patch("praxis2.responses.urlopen", return_value=stream(event)):
                with self.assertRaises(ModelTransportError) as failure:
                    self.model.complete([], [])
                self.assertEqual(failure.exception.transport_reason, "unexplained_terminal_failure")

    def test_native_output_replays_in_order_and_starts_over_when_scope_changes(self):
        self.model.auth.session = lambda: (self.token, "registration-a")
        messages = [{"role": "user", "content": "Find the answer."}]
        output = [
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"},
            {"type": "message", "id": "msg_1", "role": "assistant", "phase": "commentary",
             "content": [{"type": "output_text", "text": "Checking.", "annotations": []}]},
            {"type": "function_call", "id": "fc_1", "call_id": "call_1",
             "name": "read", "arguments": "{}", "status": "completed"},
        ]
        def completed():
            return stream({"type": "response.completed", "response": {"output": output}})
        with patch("praxis2.responses.urlopen", side_effect=[completed() for _ in range(5)]) as request:
            reply, usage = self.model.complete(messages, [])
            self.assertFalse(usage["terminal_public_text"])
            reply[RESPONSES_REPLAY] = usage[RESPONSES_REPLAY]
            history = messages + [reply, {"role": "tool", "tool_call_id": "call_1", "content": "Result"}]
            self.token = "rotated-token"
            _, second = self.model.complete(history, [])
            self.assertEqual(second["native_replay_items"], 3)
            self.model.complete([{"role": "developer", "content": "New prefix"}, *history], [])
            other_route = ResponsesModel(self.model.auth, route_scope="different route")
            other_route.complete(history, [])
            self.model.auth.session = lambda: (self.token, "registration-b")
            self.model.complete(history, [])
        body = json.loads(request.call_args_list[1].args[0].data)
        self.assertEqual(body["input"][1:4], output)
        self.assertEqual(body["input"][4], {"type": "function_call_output", "call_id": "call_1", "output": "Result"})
        for call in request.call_args_list[2:]:
            self.assertNotIn("opaque", call.args[0].data.decode())

    def test_rejected_replay_falls_back_once_and_sets_a_durable_boundary(self):
        self.model.replay = "native"
        self.model.auth.session = lambda: (self.token, "registration")
        messages = [{"role": "user", "content": "Continue the task."}]
        def completed(cipher):
            return stream({"type": "response.completed", "response": {"output": [
                {"type": "reasoning", "encrypted_content": cipher},
                {"type": "message", "content": [{"type": "output_text", "text": "Verified."}]},
            ]}})
        rejected = stream({"type": "error", "code": "invalid_encrypted_content", "message": "OLD-OPAQUE"})
        with patch("praxis2.responses.urlopen", side_effect=[
            completed("OLD-OPAQUE"), rejected, completed("NEW-OPAQUE"), completed("LATER")
        ]) as request:
            reply, usage = self.model.complete(messages, [])
            reply[RESPONSES_REPLAY] = usage[RESPONSES_REPLAY]
            messages += [reply, {"role": "user", "content": "Check again."}]
            reply, usage = self.model.complete(messages, [])
            self.assertTrue(usage["native_replay_fallback"])
            reply[RESPONSES_REPLAY] = usage[RESPONSES_REPLAY]
            self.model.complete(messages + [reply], [])
        requests = [call.args[0].data.decode() for call in request.call_args_list]
        self.assertIn("OLD-OPAQUE", requests[1])
        self.assertNotIn("OLD-OPAQUE", requests[2])
        self.assertNotIn("OLD-OPAQUE", requests[3])
        self.assertIn("NEW-OPAQUE", requests[3])

    def test_failed_fallback_preserves_rejected_usage_and_error(self):
        self.model.replay = "native"
        self.model.auth.session = lambda: (self.token, "registration")
        rejected = {"prompt_tokens": 100, "cache_miss_tokens": 20}
        for fallback_usage in (None, {"prompt_tokens": 80, "cache_miss_tokens": 60}):
            fallback = ModelError("Unavailable", retryable=True, usage=fallback_usage)
            with patch.object(self.model, "request", side_effect=[
                InvalidReplay(sent=True, usage=rejected, retry_after=12), fallback,
            ]) as request, self.assertRaises(ModelError) as caught:
                self.model.complete([], [])
            self.assertEqual(request.call_count, 2)
            self.assertIs(caught.exception, fallback)
            self.assertTrue(fallback.usage["native_replay_retried"])
            self.assertEqual(fallback.usage["native_replay_rejected_usage"], rejected)
            self.assertEqual(fallback.retry_after, 12)
            self.assertEqual(fallback.usage.get("prompt_tokens"), 80 if fallback_usage else None)

    def test_harness_replays_after_restart_and_exports_only_chatml(self):
        self.model.replay = "native"
        self.model.auth.session = lambda: (self.token, "registration")
        native = [
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "private-replay-item"},
            {"type": "function_call", "id": "fc_1", "call_id": "call_1",
             "name": "tree", "arguments": "{}", "status": "completed"},
        ]
        first = stream({"type": "response.completed", "response": {"output": native}})
        terminal = {"type": "response.completed", "response": {"output": [
            {"type": "message", "content": [{"type": "output_text", "text": "Checked."}]},
        ]}}
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "PRAXIS2_WAKE_HIGH_DELAY_S": "0", "PRAXIS2_MODEL_RETRY_DELAY_S": "60",
        }):
            with patch("praxis2.responses.urlopen", side_effect=[first, TimeoutError()]):
                with closing(Harness(directory, self.model)) as engine:
                    engine.user_input("/", "Read the tree.")
                    with engine.changed:
                        root = engine.agents["/"]
                        self.assertTrue(engine.changed.wait_for(
                            lambda: not root.active and root.transport_faults > 0, timeout=5))
                        saved = next(row for row in root.rows if RESPONSES_REPLAY in row)
                        self.assertEqual(saved[RESPONSES_REPLAY]["output"], native)
                        self.assertNotIn(RESPONSES_REPLAY, engine.trajectory_entry(root, saved))
                        self.assertNotIn("private-replay-item", str(root.last_request))
            with patch("praxis2.responses.urlopen", return_value=stream(terminal)) as request:
                with closing(Harness(directory, self.model)) as engine:
                    root = engine.agents["/"]
                    with engine.changed:
                        self.assertGreater(root.transport_retry_at, time.monotonic())
                        root.transport_retry_at = time.monotonic()
                        engine.changed.notify_all()
                    self.assertTrue(engine.wait_for_idle(5)["idle"])
                    self.assertEqual(root.last_assistant["content"], "Checked.")
                    self.assertNotIn("private-replay-item", str(root.last_request))
            sent = json.loads(request.call_args.args[0].data)["input"]
            self.assertEqual(sent[-3:-1], native)
            self.assertEqual(sent[-1]["call_id"], "call_1")

    def test_rejected_token_waits_for_replacement(self):
        error = HTTPError("https://api.openai.com/v1/responses", 401, "Unauthorized", Message(),
                          BytesIO(json.dumps({"detail": f"Invalid {self.token}"}).encode()))
        with patch("praxis2.responses.urlopen", side_effect=error):
            with self.assertRaises(CredentialsUnavailable) as failure:
                self.model.complete([], [])
        self.assertNotIn(self.token, str(failure.exception))
        with self.assertRaises(CredentialsUnavailable):
            self.model.key()
        self.token = "replacement-token"
        self.assertEqual(self.model.key(), self.token)

    def test_admission_overload_waits_without_rejecting_the_token(self):
        now = time.time()
        error = HTTPError("https://api.openai.com/v1/responses", 401, "Unauthorized", Message(),
                          BytesIO(json.dumps({
                              "detail": 'authentication failed (status=503): {"error":"Too many concurrent requests"}',
                          }).encode()))
        with TemporaryDirectory() as directory, patch("praxis2.responses.urlopen", side_effect=error):
            router = Router(Path(directory) / "routes.json", [Route("ChatGPT", self.model)], clock=lambda: now)
            routed = RoutedModel(router)
            with self.assertRaises(RoutesWaiting) as failure:
                routed.complete([], [])
            entry = routed.status()["routes"][0]
            self.assertEqual(entry["state"], "cooling")
            self.assertEqual(entry["retry_at"], now + 15)
            self.assertEqual(failure.exception.usage["route_attempts"][0]["status"], 401)
            self.assertEqual(self.model.key(), self.token)
