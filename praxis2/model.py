"""Chat Completions transport, reasoning replay and measured usage."""

import json
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from http.client import IncompleteRead
from pathlib import Path
from ssl import SSLError
from typing import Any, ClassVar, TypeVar
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from .billing import FLASH, token_cost
from .deepseek_tariff import next_off_peak

DIRECT_HTTP = build_opener(ProxyHandler({}))
CONNECTION_ERRORS = (TimeoutError, ConnectionError, IncompleteRead, SSLError, URLError)
DEFAULT_REASONING_EFFORT = "medium"
RESPONSES_REPLAY = "_responses_replay"
ACCOUNT_BALANCE_CODES = {"insufficient_quota", "credit_balance_exhausted", "organization_usage_limit_exceeded"}
RETRYABLE_HTTP_STATUSES = {408, 429, 500, 502, 503, 504}
RATE_LIMIT_DURATION = re.compile(r"(?:(?:[0-9]{1,9}(?:\.[0-9]{1,9})?)(?:ms|s|m|h|d))+")
RATE_LIMIT_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}
VOLCENGINE_CODING_URL = "https://ark.cn-beijing.volces.com/api/coding/v3"
VOLCENGINE_ACCOUNT_LIMITS = {
    "AccountQuotaExceeded", "AccountRateLimitExceeded", "ModelAccountConcurrentRequestsLimitExceeded",
    "ModelAccountTpdRateLimitExceeded", "QuotaExceeded", "SetLimitExceeded",
}
CODING_PLAN_EXHAUSTED = re.compile(
    r"You have exceeded the (5-hour|weekly|monthly) usage quota\. It will reset at "
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{4})"
)


T = TypeVar("T")


def setting(name: str, default: T, cast: Callable[[str], Any] = str) -> T:
    return cast(os.environ.get("PRAXIS2_" + name, str(default)))


class ModelError(Exception):
    def __init__(self, message, *, retryable=False, overflow=False, output_limited=False, empty_reply=False,
                 protocol_error=False, usage=None, reply=None, status=None, code=None, account_limited=False,
                 retry_after=None, quota_windows=None):
        super().__init__(message)
        self.retryable = retryable
        self.overflow = overflow
        self.output_limited = output_limited
        self.empty_reply = empty_reply
        self.protocol_error = protocol_error
        self.usage = usage
        self.reply = reply
        self.status = status
        self.code = code
        self.account_limited = account_limited
        telemetry = usage if isinstance(usage, dict) else {}
        self.retry_after = telemetry.get("retry_after") if retry_after is None else retry_after
        self.quota_windows = quota_windows or telemetry.get("quota_windows") or []


class ModelTransportError(ModelError):
    def __init__(self, message, *, cause=None, transport_reason=None, **kwargs):
        super().__init__(message, retryable=True, **kwargs)
        cause = cause.reason if isinstance(cause, URLError) else cause
        self.transport_reason = transport_reason or (type(cause).__name__ if isinstance(cause, BaseException) else None)


class RoutesWaiting(ModelTransportError):
    def __init__(self, retry_at, attempts=(), *, draining=False, available_at=None, state=None, detail=None,
                 entry=None):
        message = ("The service is draining. This turn will resume when scheduling returns." if draining else
                   "All eligible provider entries are waiting. Work resumes automatically.")
        super().__init__(message)
        self.retry_at = retry_at
        self.available_at = available_at
        self.draining = draining
        self.state = state
        self.detail = detail
        self.entry = entry
        self.usage = {"route_attempts": attempts} if attempts else None


class CredentialsUnavailable(ModelError):
    rejected_message = "HTTP 401: DeepSeek rejected the configured API key."
    legacy_messages: ClassVar[frozenset[str]] = frozenset({
        "Set PRAXIS2_MODEL_API_KEY for this endpoint.",
        "No DeepSeek key found in Pi auth.json.",
        "The DeepSeek key in Pi auth.json is empty.",
    })


class InsufficientBalance(ModelError):
    legacy_prefix = "HTTP 402: Insufficient Balance"

    def __init__(self, message, **kwargs):
        super().__init__(message, account_limited=True, **kwargs)


class ConcurrencyLimit(ModelError):
    def __init__(self, message, limit, **kwargs):
        super().__init__(message, retryable=True, account_limited=True, **kwargs)
        self.limit = limit


def rate_limit_telemetry(headers, *, now=None):
    """Parse HTTP backoff and documented API rate counters, separate from plan usage."""
    if headers is None:
        return {}
    now = time.time() if now is None else now
    result = {}
    retry = headers.get("Retry-After")
    if isinstance(retry, str):
        retry = retry.strip()
        if re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9})?", retry):
            result["retry_after"] = float(retry)
        else:
            try:
                date = parsedate_to_datetime(retry)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=UTC)
                result["retry_after"] = max(0, date.timestamp() - now)
            except (TypeError, ValueError, OverflowError, OSError):
                pass
    windows = []
    for name in ("requests", "tokens", "project-tokens"):
        limit = headers.get(f"x-ratelimit-limit-{name}")
        remaining = headers.get(f"x-ratelimit-remaining-{name}")
        if not all(isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value)
                   for value in (limit, remaining)):
            continue
        limit, remaining = int(limit), int(remaining)
        if not 0 <= remaining <= limit or limit == 0:
            continue
        window = {"name": name, "scope": "request_rate", "used_percent": (limit - remaining) * 100 / limit,
                  "limit": limit, "remaining": remaining, "observed_at": now}
        reset = headers.get(f"x-ratelimit-reset-{name}")
        if isinstance(reset, str) and RATE_LIMIT_DURATION.fullmatch(reset):
            window["reset_at"] = now + sum(
                float(quantity) * RATE_LIMIT_UNIT_SECONDS[unit]
                for quantity, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)", reset)
            )
        windows.append(window)
    if windows:
        result["quota_windows"] = windows
    return result


def api_error(payload):
    """Read standard API errors and direct-admission details without retaining response bodies."""
    if not isinstance(payload, dict):
        return None, None, payload
    error = payload.get("error")
    if not isinstance(error, dict):
        return None, None, payload.get("detail") or (error if isinstance(error, str) else None)
    code = error.get("code")
    return code if isinstance(code, str) else None, error.get("param"), error.get("message") or payload.get("detail")


def coding_plan_quota(detail, telemetry):
    """Recognize the documented exhausted-window message from the Coding Plan endpoint."""
    match = CODING_PLAN_EXHAUSTED.search(detail) if isinstance(detail, str) else None
    if match is None:
        return False
    try:
        reset_at = datetime.strptime(match[2], "%Y-%m-%d %H:%M:%S %z").timestamp()
    except (ValueError, OverflowError, OSError):
        return False
    now = time.time()
    if reset_at <= now:
        return False
    window = {"name": match[1], "scope": "subscription", "used_percent": 100,
              "observed_at": now, "reset_at": reset_at}
    telemetry["quota_windows"] = [*telemetry.get("quota_windows", []), window]
    telemetry["retry_after"] = max(telemetry.get("retry_after", 0), reset_at - now)
    return True


def error_diagnostics(key, *parts):
    detail = " · ".join(str(part) for part in parts if part)
    return (detail.replace(key, "[redacted]") if key else detail)[:420]


def usage_record(response, model, duration, mode, messages, *, official=False):
    raw = response.get("usage")
    if not isinstance(raw, dict):
        raw = {}
    prompt_details = raw.get("prompt_tokens_details")
    completion_details = raw.get("completion_tokens_details")
    hits = raw.get("prompt_cache_hit_tokens")
    if hits is None and isinstance(prompt_details, dict):
        hits = prompt_details.get("cached_tokens")
    prompt = raw.get("prompt_tokens")
    output = raw.get("completion_tokens")
    misses = raw.get("prompt_cache_miss_tokens")
    if misses is None and isinstance(prompt, int) and isinstance(hits, int):
        misses = max(0, prompt - hits)
    stats = {
        "model": response.get("model", model),
        "reasoning_replay": mode,
        "duration_ms": round(duration * 1000),
        "message_count": len(messages),
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "cache_hit_tokens": hits,
        "cache_miss_tokens": misses,
        "reasoning_tokens": completion_details.get("reasoning_tokens") if isinstance(completion_details, dict) else None,
        "replayed_reasoning_chars": sum(len(m.get("reasoning_content") or "") for m in messages),
    }
    if official and (model in FLASH or model == "deepseek-v4-pro"):
        stats["pricing_model"] = "flash" if model in FLASH else "pro"
        if type(response.get("created")) is int:
            stats["provider_created_ms"] = response["created"] * 1000
    return stats


def context_parts(messages, tools, categories=None):
    """Measure the projected visible text, before protocol-specific encoding."""
    parts = {"tool_specs": len(json.dumps(tools, ensure_ascii=False))}
    categories = categories or {}
    for index, message in enumerate(messages):
        role = categories.get(index, message["role"])
        if role == "assistant":
            role = "assistant_text"
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content)
        parts[role] = parts.get(role, 0) + len(content)
        if message.get("tool_calls"):
            parts["tool_call"] = parts.get("tool_call", 0) + len(json.dumps(message["tool_calls"], ensure_ascii=False))
    return parts


class Model:
    provider = ""
    protocol = "chat"

    def __init__(self, *, base_url=None, model=None, effort=None, reasoning_replay=None,
                 credential_supplier=None, deepseek_compatible=None, allow_unauthenticated=False,
                 timeout=None, off_peak_only=False, window=None, opener=None, llama_cpp_tokenizer=False):
        legacy_endpoint = base_url is None and model is None
        self.url = (base_url if base_url is not None
                    else setting("MODEL_BASE_URL", "https://api.deepseek.com")).rstrip("/")
        self.model = model if model is not None else setting("MODEL_ID", "deepseek-flash")
        self.official = self.url in {"https://api.deepseek.com", "https://api.deepseek.com/v1"}
        self.off_peak_only = off_peak_only and self.official
        self._credential_supplier = credential_supplier
        self.opener = opener
        self.use_llama_cpp_tokenizer = llama_cpp_tokenizer
        self._allow_unauthenticated = allow_unauthenticated and not self.official
        self._rejected_credential = None
        self._rejected_message = (CredentialsUnavailable.rejected_message if self.official else
                                  "HTTP 401: The endpoint rejected the configured API key.")
        if deepseek_compatible is None:
            deepseek_compatible = legacy_endpoint and self.model.startswith("deepseek")
        self.deepseek = self.official or deepseek_compatible
        self.effort = effort if effort is not None else setting("MODEL_REASONING_EFFORT", DEFAULT_REASONING_EFFORT)
        self.mode = (reasoning_replay if reasoning_replay is not None
                     else setting("REASONING_REPLAY", "strip" if self.deepseek else "keep"))
        if self.mode not in {"strip", "keep", "off"}:
            raise ValueError("Reasoning replay must be strip, keep or off")
        self.timeout = timeout if timeout is not None else setting("MODEL_TIMEOUT_S", 300, float)
        self.max_output = setting("MAX_OUTPUT_TOKENS", 8192, int)
        configured_window = setting("CONTEXT_WINDOW_TOKENS", "")
        self.window = window if window is not None else int(configured_window or (1_000_000 if self.official else 128_000))
        self.explicit_window = window is not None or bool(configured_window)
        if self.window <= 0 or self.max_output <= 0:
            raise ValueError("Context and output token limits must be positive.")

    def account_balance(self):
        """Read the balance exposed by the official account endpoint."""
        if not self.official:
            raise ValueError("Balance is only available for the official DeepSeek endpoint.")
        request = Request("https://api.deepseek.com/user/balance")
        request.add_unredirected_header("Authorization", f"Bearer {self.key()}")
        try:
            with urlopen(request, timeout=8) as response:  # noqa: S310
                payload = json.load(response)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Could not read DeepSeek balance: {exc}") from exc
        if (not isinstance(payload, dict) or type(payload.get("is_available")) is not bool
                or not isinstance(payload.get("balance_infos"), list)):
            raise TypeError("Invalid DeepSeek balance response.")
        balances = []
        for item in payload["balance_infos"]:
            if not isinstance(item, dict):
                raise TypeError("Invalid DeepSeek balance entry.")
            if item["currency"] not in {"CNY", "USD"}:
                continue
            balances.append({key: item[key] for key in ("currency", "total_balance", "granted_balance",
                                                       "topped_up_balance")})
        return {"available": payload["is_available"], "balances": balances}

    def key(self):
        if self._credential_supplier is not None:
            key = self._credential_supplier()
            if not isinstance(key, str):
                raise CredentialsUnavailable("No API key available for this endpoint.")
            key = key.strip()
        else:
            key = setting("MODEL_API_KEY", "")
        if not key:
            if self._allow_unauthenticated:
                return ""
            if self._credential_supplier is not None:
                raise CredentialsUnavailable("No API key available for this endpoint.")
            if not self.official:
                raise CredentialsUnavailable("Set PRAXIS2_MODEL_API_KEY for this endpoint.")
            configured_path = setting("AUTH_FILE", "").strip()
            paths = [Path(configured_path).expanduser()] if configured_path else [
                Path.home() / ".agents" / "auth.json",
                Path(setting("PI_AUTH_FILE", str(Path.home() / ".pi" / "agent" / "auth.json"))).expanduser(),
            ]
            for path in paths:
                try:
                    candidate = json.loads(path.read_text(encoding="utf-8-sig"))["deepseek"]["key"]
                except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                    continue
                if isinstance(candidate, str) and candidate.strip():
                    key = candidate.strip()
                    break
            if not key:
                raise CredentialsUnavailable("No DeepSeek key found in the configured auth.json.")
        if self._rejected_credential is not None and self._rejected_credential == sha256(key.encode()).digest():
            raise CredentialsUnavailable(self._rejected_message)
        return key

    def llama_cpp_prompt_tokens(self, payload):
        def post(path, data):
            request = Request(self.url.removesuffix("/v1") + path, data=data,
                              headers={"Content-Type": "application/json"})
            if key:
                request.add_unredirected_header("Authorization", f"Bearer {key}")
            with open_request(request, timeout=min(self.timeout, 10)) as response:
                return json.load(response)

        key = self.key()
        open_request = self.opener.open if self.opener is not None else urlopen  # noqa: S310
        try:
            prompt = post("/apply-template", payload)["prompt"]
            tokens = post("/tokenize", json.dumps({
                "content": prompt, "add_special": True, "parse_special": True,
            }, ensure_ascii=False).encode())["tokens"]
        except HTTPError as exc:
            telemetry = rate_limit_telemetry(exc.headers)
            exc.close()
            if exc.code in RETRYABLE_HTTP_STATUSES:
                raise ModelTransportError(f"Prompt token counter unavailable (HTTP {exc.code}).",
                                          status=exc.code, cause=exc, **telemetry) from None
            return None
        except CONNECTION_ERRORS as exc:
            raise ModelTransportError("Prompt token counter connection unavailable.", cause=exc) from None
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return len(tokens) if isinstance(tokens, list) and tokens else None

    def complete(self, messages, tools, *, short_retry=False):
        wire = []
        for source in messages:
            message = dict(source)
            if not self.deepseek:
                message.pop("reasoning_content", None)
            elif message["role"] == "assistant":
                if self.mode == "strip":
                    message["reasoning_content"] = ""
                elif self.mode == "off":
                    message.pop("reasoning_content", None)
                else:
                    message.setdefault("reasoning_content", "")
            wire.append(message)
        body = {"model": self.model, "messages": wire, "tools": tools, "max_tokens": self.max_output}
        if not tools:
            body.pop("tools")
        thinking = self.mode != "off" and not short_retry
        if self.deepseek or (short_retry and self.url == VOLCENGINE_CODING_URL):
            body["thinking"] = {"type": "enabled" if thinking else "disabled"}
        if self.effort and thinking:
            body["reasoning_effort"] = self.effort
        payload = json.dumps(body, ensure_ascii=False).encode()
        if self.explicit_window:
            # When no tokenizer is shared, fail conservatively on the text wire size.
            # The server's token count is definitive for requests that pass this check.
            estimate = len(payload) + 32 * (len(wire) + 1)
            count = None
            over_budget = estimate + self.max_output > self.window
            has_attachments = over_budget and any(
                part.get("type") != "text" for message in wire
                if isinstance(parts := message.get("content"), list) for part in parts
            )
            if (over_budget and not has_attachments and not self.official
                    and (self.use_llama_cpp_tokenizer or setting("LLAMA_CPP_TOKENIZER_URL", "") == self.url)
                    and self.url.endswith("/v1")):
                # The text tokenizer cannot count model-side attachment embeddings.
                count = self.llama_cpp_prompt_tokens(payload)
            if count is not None and count + self.max_output > self.window:
                raise ModelError(
                    f"Tokenized prompt {count:,} plus {self.max_output:,} output exceeds "
                    f"the configured {self.window:,}-token window. No model request was sent.",
                    code="context_blocked", overflow=True,
                )
            if count is None and over_budget:
                recovery = (" This estimate includes encoded attachments. "
                            "Use fewer or smaller attachments before retrying." if has_attachments else "")
                raise ModelError(
                    f"Conservative context estimate {estimate:,} plus {self.max_output:,} output exceeds "
                    f"the configured {self.window:,}-token window. No model request was sent.{recovery}",
                    code="context_blocked", overflow=True,
                )
        request = Request(
            self.url + "/chat/completions", data=payload,
            headers={"Content-Type": "application/json"},
        )
        if key := self.key():
            request.add_unredirected_header("Authorization", f"Bearer {key}")
        if self.off_peak_only:
            now = time.time()
            available_at = next_off_peak(now)
            if available_at > now:
                raise RoutesWaiting(available_at, available_at=available_at)
        started = time.monotonic()
        wall_started = time.time_ns() // 1_000_000
        telemetry = {}
        try:
            open_request = self.opener.open if self.opener is not None else urlopen  # noqa: S310
            with open_request(request, timeout=self.timeout) as response:
                telemetry = rate_limit_telemetry(getattr(response, "headers", None))
                response_body = bytearray()
                while True:
                    chunk = response.read1(65536)
                    # Providers can send blank heartbeats that keep the socket timeout from firing.
                    if time.monotonic() - started >= self.timeout:
                        raise TimeoutError(f"No complete model response within {self.timeout:g}s.")
                    if not chunk:
                        break
                    response_body.extend(chunk)
                payload = json.loads(response_body)
        except HTTPError as exc:
            telemetry = rate_limit_telemetry(exc.headers)
            if exc.code == 401 and (self.official or self._credential_supplier is not None):
                exc.close()
                if key:
                    self._rejected_credential = sha256(key.encode()).digest()
                raise CredentialsUnavailable(self._rejected_message, status=401, **telemetry) from None
            if self.official and exc.code == 402:
                exc.close()
                raise InsufficientBalance(InsufficientBalance.legacy_prefix, status=402, **telemetry) from None
            try:
                detail = exc.read(8192).decode("utf-8", errors="replace")
            except CONNECTION_ERRORS:
                detail = "Error response was cut off."
            finally:
                exc.close()
            try:
                code, parameter, detail = api_error(json.loads(detail))
            except ValueError:
                code, parameter = None, None
            coding_plan = self.url == VOLCENGINE_CODING_URL
            quota_exhausted = (coding_plan and exc.code in {422, 429}
                               and code in {"QuotaExceeded", "AccountQuotaExceeded"}
                               and coding_plan_quota(detail, telemetry))
            if coding_plan and exc.code == 400 and code == "InvalidSubscription":
                raise InsufficientBalance("Volcengine Coding Plan is missing or expired.",
                                          status=400, code=code, **telemetry) from None
            safe_code = error_diagnostics(key, code) or None
            detail = error_diagnostics(key, code, parameter, detail)
            request_id = exc.headers.get("x-request-id") if exc.headers is not None else None
            diagnostics = error_diagnostics(key, detail, request_id)
            message = f"HTTP {exc.code}: {diagnostics}" if diagnostics else f"HTTP {exc.code}"
            error_fields = {"status": exc.code, "code": safe_code, **telemetry}
            if self.official and exc.code == 429:
                capacity = re.search(r"concurrency limit of ([1-9][0-9]{0,4})\b", detail, re.IGNORECASE)
                if capacity:
                    raise ConcurrencyLimit(message, int(capacity[1]), **error_fields) from None
            if code in ACCOUNT_BALANCE_CODES and exc.code in {402, 429}:
                raise InsufficientBalance(message, **error_fields) from None
            overflow = code == "context_length_exceeded" or any(
                term in detail.lower() for term in ("maximum context", "context length", "context window")
            )
            depleted = any(window.get("remaining") == 0 for window in telemetry.get("quota_windows", []))
            account_limited = quota_exhausted or (exc.code == 429 and (
                self.official or code == "rate_limit_exceeded" or (code is None and depleted)
                or (coding_plan and code in VOLCENGINE_ACCOUNT_LIMITS)
            ))
            request_usage = {
                "model": self.model,
                "reasoning_effort": body.get("reasoning_effort"),
                "started_at_ms": wall_started,
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
            if exc.code in {502, 503, 504} and not overflow and not account_limited:
                raise ModelTransportError(message, usage=request_usage, **error_fields) from None
            raise ModelError(message, retryable=exc.code in RETRYABLE_HTTP_STATUSES, overflow=overflow,
                             account_limited=account_limited and not overflow,
                             usage=request_usage, **error_fields) from None
        except CONNECTION_ERRORS as exc:
            raise ModelTransportError(f"Model connection: {error_diagnostics(key, exc)}", cause=exc, **telemetry) from None
        except ValueError as exc:
            raise ModelError("The endpoint did not return valid JSON.", retryable=True, **telemetry) from exc
        if not isinstance(payload, dict):
            raise ModelError("The endpoint did not return a Chat Completions object.", retryable=True, **telemetry)
        stats = usage_record(payload, self.model, time.monotonic() - started, self.mode, wire, official=self.official)
        stats.update(telemetry)
        if self.explicit_window:
            stats["context_input_budget"] = max(1, self.window - self.max_output)
        stats["reasoning_effort"] = body.get("reasoning_effort")
        cost = token_cost(stats, wall_started, time.time_ns() // 1_000_000)
        if cost is not None:
            stats["billing_nano"] = cost
        if "thinking" in body:
            stats["thinking_enabled"] = thinking
        try:
            choice = payload["choices"][0]
            raw = choice["message"]
            finish = choice["finish_reason"]
            stats["returned_reasoning_chars"] = len(raw.get("reasoning_content") or "")
            if not self.deepseek and self.mode != "keep" and "reasoning_content" in raw:
                raw = {key: value for key, value in raw.items() if key != "reasoning_content"}
            if finish not in {"stop", "tool_calls"}:
                raise ModelError(f"Model stopped with {finish}; no tools were executed.",
                                 output_limited=finish == "length", usage=stats, reply=raw)
            message = {"role": "assistant", "content": raw.get("content") or ""}
            if (self.deepseek and not raw.get("tool_calls")
                    and message["content"].lstrip().startswith("<｜｜DSML｜｜ calls>")):
                raise ModelError("The endpoint returned tool protocol markup instead of tool calls. No tools ran.",
                                 retryable=True, protocol_error=True, usage=stats, reply=raw)
            if raw.get("tool_calls"):
                message["tool_calls"] = raw["tool_calls"]
            elif finish == "tool_calls":
                raise ModelError("The endpoint ended for tool calls without returning any.", usage=stats, reply=raw)
            if raw.get("reasoning_content") and (self.deepseek or self.mode == "keep"):
                message["reasoning_content"] = raw["reasoning_content"]
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ModelError("The model returned an invalid Chat Completions message.",
                             retryable=True, usage=stats) from None
        return message, stats
