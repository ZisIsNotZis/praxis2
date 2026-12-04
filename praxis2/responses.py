"""ChatGPT-plan inference with the public Responses API."""

import json
import time
from hashlib import sha256
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .chatgpt_auth import ChatGPTAuthError, TokenError, chatgpt_opener
from .model import (
    ACCOUNT_BALANCE_CODES,
    CONNECTION_ERRORS,
    DEFAULT_REASONING_EFFORT,
    RESPONSES_REPLAY,
    RETRYABLE_HTTP_STATUSES,
    CredentialsUnavailable,
    InsufficientBalance,
    ModelError,
    ModelTransportError,
    api_error,
    error_diagnostics,
    rate_limit_telemetry,
    setting,
    usage_record,
)

ENDPOINT = "https://api.openai.com/v1/responses"
TERMINAL_EVENTS = {"response.completed", "response.failed", "response.incomplete", "error"}
TRANSIENT_RESPONSES_SERVICE_CODES = {
    "server_error", "server_is_overloaded", "subscription_sharing_usage_unavailable",
    "subscription_sharing_user_unavailable",
}
REJECTED = "ChatGPT rejected the OAuth session. Run `python -m praxis2 chatgpt-login` to sign in again."


def input_content(content):
    if not isinstance(content, list):
        return content
    parts = []
    for part in content:
        if part["type"] == "text":
            parts.append({"type": "input_text", "text": part["text"]})
        elif part["type"] == "image_url":
            image = part["image_url"]
            parts.append({"type": "input_image", "image_url": image["url"],
                          "detail": image.get("detail", "auto")})
        else:
            raise ModelError(f"Unsupported message content type: {part['type']}.")
    return parts


class InvalidReplay(ModelError):
    def __init__(self, *, sent, **kwargs):
        super().__init__("Responses rejected encrypted replay context.", **kwargs)
        self.sent = sent


def responses_input(messages, tools, *, fingerprint=None, replayed=None, reset=False):
    items = []

    def add(item):
        items.append(item)
        if fingerprint is not None:
            fingerprint.update(json.dumps(item, sort_keys=True, separators=(",", ":")).encode())
            fingerprint.update(b"\n")

    if tools:
        add({"type": "additional_tools", "role": "developer", "tools": [
            {"type": "function", **tool["function"], "strict": False} for tool in tools
        ]})
    replay_from = len(messages)
    if fingerprint is not None and not reset:
        replay_from = max((i for i, message in enumerate(messages)
                           if (message.get(RESPONSES_REPLAY) or {}).get("reset")), default=0)
    for index, message in enumerate(messages):
        role = message["role"]
        content = message.get("content") or ""
        if role == "tool":
            add({"type": "function_call_output", "call_id": message["tool_call_id"],
                 "output": input_content(content)})
            continue
        if fingerprint is not None and index >= replay_from and role == "assistant":
            saved = message.get(RESPONSES_REPLAY) or {}
            if saved.get("prefix") == fingerprint.hexdigest():
                output = saved["output"]
                original = assistant_message(output)
                if original["content"] == content and original.get("tool_calls") == message.get("tool_calls"):
                    for item in output:
                        add(item)
                    if replayed is not None:
                        replayed.extend(output)
                    continue
        if content or role != "assistant":
            add({"role": "developer" if role == "system" else role, "content": input_content(content)})
        for call in message.get("tool_calls") or []:
            function = call["function"]
            add({"type": "function_call", "call_id": call["id"], "name": function["name"],
                 "arguments": function["arguments"]})
    return items


def terminal_event(stream, started, timeout):
    """Read complete SSE frames, including when a frame spans chunks."""
    buffer = b""
    data = []
    while True:
        chunk = stream.read1(65536)
        if time.monotonic() - started >= timeout:
            raise TimeoutError(f"No complete model response within {timeout:g}s.")
        if not chunk:
            raise ModelTransportError("The Responses stream ended before a terminal event.",
                                      transport_reason="missing_terminal_event")
        lines = (buffer + chunk).split(b"\n")
        buffer = lines.pop()
        for line in lines:
            line = line.removesuffix(b"\r")
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line and data:
                try:
                    event = json.loads(b"\n".join(data))
                except ValueError as exc:
                    raise ModelError("Invalid Responses event.", retryable=True, protocol_error=True) from exc
                data.clear()
                if event["type"] in TERMINAL_EVENTS:
                    return event


def assistant_message(output):
    text = []
    summaries = []
    calls = []
    for item in output:
        if item["type"] == "message":
            for part in item["content"]:
                if part["type"] == "output_text":
                    text.append(part["text"])
                elif part["type"] == "refusal":
                    text.append(part["refusal"])
        elif item["type"] == "function_call" and item.get("status", "completed") == "completed":
            calls.append({"id": item["call_id"], "type": "function",
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
        elif item["type"] == "reasoning":
            summaries.extend(part["text"] for part in item.get("summary", []) if part["type"] == "summary_text")
    reply: dict[str, object] = {"role": "assistant", "content": "\n".join(text)}
    if calls:
        reply["tool_calls"] = calls
    if summaries:
        reply["reasoning_content"] = "\n".join(summaries)
        reply["reasoning_provider"] = "responses"
    return reply


def default_model():
    """Return the ChatGPT model id used when an entry does not name one."""
    return setting("CHATGPT_MODEL_ID", "gpt-6.2-sol")


class ResponsesModel:
    provider = ""
    chatgpt = True
    official = False
    endpoint = ENDPOINT
    public_api = False
    mode = "strip"

    def __init__(self, auth, *, effort=None, route_scope=None, model=None):
        self.auth = auth
        self.opener = chatgpt_opener()
        self.model = model or default_model()
        self.effort = setting("CHATGPT_REASONING_EFFORT", DEFAULT_REASONING_EFFORT) if effort is None else effort
        self.window = setting("CONTEXT_WINDOW_TOKENS", 922_000, int)
        self.timeout = setting("MODEL_TIMEOUT_S", 300, float)
        self.route_scope = route_scope
        self.replay = setting("CHATGPT_REPLAY", "native")
        if self.replay not in {"strip", "native"}:
            raise ValueError("PRAXIS2_CHATGPT_REPLAY must be strip or native.")
        self._rejected_credential = None

    def key(self):
        return self.session()[0]

    def session(self):
        try:
            if self.replay == "native":
                token, scope = self.auth.session()
            else:
                token, scope = self.auth.headers()["Authorization"].removeprefix("Bearer "), None
        except TokenError as exc:
            raise CredentialsUnavailable(str(exc), status=exc.status, code="oauth_token_exchange_failed") from None
        except ChatGPTAuthError as exc:
            raise CredentialsUnavailable(str(exc)) from None
        if self._rejected_credential == sha256(token.encode()).digest():
            raise CredentialsUnavailable(REJECTED)
        return token, scope

    def provider_error(self, status, payload, request_id, key, *, usage=None, replayed=False, telemetry=None):
        code, parameter, detail = api_error(payload)
        fields = {"status": status, "code": error_diagnostics(key, code) or None,
                  "usage": usage, **(telemetry or {})}
        if code == "invalid_encrypted_content":
            return InvalidReplay(sent=replayed, **fields)
        diagnostics = error_diagnostics(key, code, parameter, detail, request_id)
        prefix = f"HTTP {status}" if status is not None else "Responses stream error"
        message = f"{prefix}: {diagnostics}" if diagnostics else prefix
        if status is None and not (code or detail):
            return ModelTransportError(message, transport_reason="unexplained_terminal_failure", **fields)
        if (status == 401 and code is None and isinstance(detail, str)
                and detail.startswith("authentication failed (status=503):")):
            return ModelTransportError(message, transport_reason="admission_unavailable", **fields)
        if status == 401 or code == "subscription_sharing_invalid_user":
            self._rejected_credential = sha256(key.encode()).digest()
            return CredentialsUnavailable(f"{REJECTED} {message}", **fields)
        if code == "subscription_sharing_usage_limit_exceeded" and status in {None, 429}:
            return InsufficientBalance(f"ChatGPT plan usage limit reached. {message}", **fields)
        if code in ACCOUNT_BALANCE_CODES and status in {None, 402, 429}:
            return InsufficientBalance(message, **fields)
        retryable = status in RETRYABLE_HTTP_STATUSES or (status is None and (
            code == "rate_limit_exceeded" or code in TRANSIENT_RESPONSES_SERVICE_CODES))
        overflow = code == "context_length_exceeded" or any(
            term in diagnostics.lower() for term in ("maximum context", "context length", "context window")
        )
        depleted = any(window["remaining"] == 0 for window in fields.get("quota_windows", []))
        account_limited = ((code == "rate_limit_exceeded" and status in {None, 429})
                           or (status == 429 and code is None and depleted))
        return ModelError(message, retryable=retryable, overflow=overflow,
                          account_limited=account_limited and not overflow, **fields)

    def complete(self, messages, tools, *, short_retry=False):
        key, scope = self.session()
        started = time.monotonic()
        try:
            return self.request(messages, tools, key, scope, short_retry)
        except InvalidReplay as exc:
            if not exc.sent:
                raise
            rejected_usage = exc.usage
            rejected_rate = {key: value for key, value in (
                ("quota_windows", exc.quota_windows), ("retry_after", exc.retry_after)
            ) if value is not None and value != []}
        def record_retry(usage):
            usage["native_replay_retried"] = True
            if rejected_usage is not None:
                usage["native_replay_rejected_usage"] = rejected_usage
            for name, value in rejected_rate.items():
                usage.setdefault(name, value)
            usage["duration_ms"] = round((time.monotonic() - started) * 1000)

        try:
            reply, usage = self.request(messages, tools, key, scope, short_retry, reset=True)
        except ModelError as exc:
            if exc.usage is None:
                exc.usage = {"native_replay_retry_usage_unavailable": True}
            if exc.retry_after is None:
                exc.retry_after = rejected_rate.get("retry_after")
            if not exc.quota_windows:
                exc.quota_windows = rejected_rate.get("quota_windows", [])
            record_retry(exc.usage)
            raise
        record_retry(usage)
        return reply, usage

    def request(self, messages, tools, key, scope, short_retry, *, reset=False):
        identity = [1, self.endpoint, self.model, scope]
        if self.route_scope is not None:
            identity.append(self.route_scope)
        fingerprint = sha256(json.dumps(identity).encode() + b"\n") if scope else None
        replayed = []
        input_tools = [] if self.public_api else tools
        body = {
            "model": self.model, "input": responses_input(messages, input_tools, fingerprint=fingerprint,
                                                          replayed=replayed, reset=reset),
            "reasoning": {"effort": "low" if short_retry else self.effort, "summary": "auto"},
            "store": False, "stream": True,
        }
        if self.public_api:
            if tools:
                body["tools"] = [{"type": "function", **tool["function"], "strict": False} for tool in tools]
            body["reasoning"].pop("summary")
            if not body["reasoning"]["effort"]:
                body.pop("reasoning")
        if scope:
            body["include"] = ["reasoning.encrypted_content"]
        request = Request(self.endpoint, data=json.dumps(body, ensure_ascii=False).encode(),
                          headers={"Content-Type": "application/json", "Accept": "text/event-stream"})
        if key:
            request.add_unredirected_header("Authorization", f"Bearer {key}")
        started = time.monotonic()
        telemetry = {}
        try:
            open_request = self.opener.open if self.opener is not None else urlopen
            with open_request(request, timeout=self.timeout) as stream:
                request_id = stream.headers.get("x-request-id")
                telemetry = rate_limit_telemetry(stream.headers)
                event = terminal_event(stream, started, self.timeout)
        except HTTPError as exc:
            detail = ""
            with exc:
                try:
                    detail = exc.read(8192).decode("utf-8", errors="replace")
                    payload = json.loads(detail)
                except CONNECTION_ERRORS:
                    payload = "Error response was cut off."
                except ValueError:
                    payload = detail
            request_id = exc.headers.get("x-request-id") if exc.headers is not None else None
            raise self.provider_error(exc.code, payload, request_id, key, replayed=bool(replayed),
                                      telemetry=rate_limit_telemetry(exc.headers)) from None
        except ModelTransportError as exc:
            raise ModelTransportError(str(exc), transport_reason=exc.transport_reason, **telemetry) from None
        except CONNECTION_ERRORS as exc:
            raise ModelTransportError(f"Model connection: {error_diagnostics(key, exc)}", cause=exc, **telemetry) from None
        except (ValueError, TypeError, KeyError) as exc:
            raise ModelError("Invalid Responses event.", retryable=True, protocol_error=True, **telemetry) from exc
        if event["type"] == "error":
            payload = event if "error" in event else {"error": event}
            raise self.provider_error(None, payload, request_id, key, replayed=bool(replayed),
                                      telemetry=telemetry)
        try:
            response = event["response"]
            if event["type"] == "response.failed" and not response.get("usage"):
                raise self.provider_error(None, response, request_id, key, replayed=bool(replayed), telemetry=telemetry)
            raw_usage = response.get("usage") or {}
            usage = usage_record({"model": response.get("model", self.model), "usage": {
                "prompt_tokens": raw_usage.get("input_tokens"),
                "completion_tokens": raw_usage.get("output_tokens"),
                "prompt_tokens_details": raw_usage.get("input_tokens_details"),
                "completion_tokens_details": raw_usage.get("output_tokens_details"),
            }}, self.model, time.monotonic() - started, self.replay, messages)
            usage.update(telemetry)
            usage["reasoning_effort"] = body.get("reasoning", {}).get("effort")
            usage["replayed_reasoning_chars"] = 0
            if fingerprint is not None:
                usage["native_replay_items"] = len(replayed)
            if event["type"] == "response.failed":
                raise self.provider_error(None, response, request_id, key, usage=usage, replayed=bool(replayed),
                                          telemetry=telemetry)
            reply = assistant_message(response["output"])
            usage["terminal_public_text"] = any(
                item["type"] == "message" and item.get("phase") in {None, "final_answer"}
                and any(part["type"] == "output_text" and part["text"].strip() for part in item["content"])
                for item in response["output"]
            )
            reasoning = reply.get("reasoning_content")
            usage["returned_reasoning_chars"] = len(reasoning) if isinstance(reasoning, str) else 0
            usage["thinking_enabled"] = "reasoning" in body or bool(reply.get("reasoning_content"))
            if event["type"] == "response.incomplete":
                reason = (response.get("incomplete_details") or {}).get("reason", "unknown reason")
                raise ModelError(f"Responses output was incomplete ({reason}).",
                                 output_limited=reason == "max_output_tokens", usage=usage, reply=reply)
            if reset:
                usage["native_replay_fallback"] = True
                usage[RESPONSES_REPLAY] = {"reset": True}
            if fingerprint is not None and response["output"] and all(
                item["type"] in {"message", "function_call", "reasoning"} and (
                    item["type"] != "reasoning" or item.get("encrypted_content"))
                for item in response["output"]
            ):
                usage[RESPONSES_REPLAY] = {"prefix": fingerprint.hexdigest(), "output": response["output"]}
                if reset:
                    usage[RESPONSES_REPLAY]["reset"] = True
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ModelError("Invalid Responses output.", retryable=True, protocol_error=True, **telemetry) from exc
        return reply, usage
