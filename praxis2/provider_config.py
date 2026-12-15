"""Build model routes from provider entries without contacting providers.

One entry is one row in the Settings list. Its position decides priority; its
credential decides which account shares quota, cooldown and spending limits.
"""

import hashlib
import json
import re
from math import isfinite
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .chatgpt_auth import ChatGPTAuth
from .model import (
    DEFAULT_REASONING_EFFORT,
    DIRECT_HTTP,
    VOLCENGINE_CODING_URL,
    CredentialsUnavailable,
    Model,
    setting,
)
from .responses import ResponsesModel
from .routing import Route

ENTRY_TYPES = ("chatgpt", "volcengine", "deepseek", "custom")
DEEPSEEK_URL = "https://api.deepseek.com"
DEEPSEEK_MODEL = "deepseek-flash"
VOLCENGINE_MODEL = "deepseek-v4.1-flash-economy"
VOLCENGINE_ENTRY = re.compile(r"volcengine([0-9]*)")
FINGERPRINT_LENGTH = 8


def pi_auth_path():
    default = Path.home() / ".pi" / "agent" / "auth.json"
    return Path(setting("PI_AUTH_FILE", str(default))).expanduser()


def pi_entries(path):
    try:
        entries = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Could not read {path}: {exc}") from exc
    if not isinstance(entries, dict):
        raise TypeError("Pi auth.json must contain an object.")
    return entries


def entry_key(entries, name):
    record = entries.get(name)
    key = record.get("key") if isinstance(record, dict) else None
    return key if isinstance(key, str) and key.strip() else None


def coding_plan_key(path, entry):
    try:
        key = entry_key(pi_entries(path), entry)
    except (OSError, ValueError):
        raise CredentialsUnavailable("Cannot read the selected Coding Plan account from Pi auth.json.") from None
    if key is None:
        raise CredentialsUnavailable("The selected Coding Plan account has no usable API key.")
    return key


def discover_coding_plan_entries(path):
    try:
        entries = pi_entries(path)
    except (OSError, ValueError):
        return ()
    accounts = []
    for name in entries:
        match = VOLCENGINE_ENTRY.fullmatch(name)
        if match and entry_key(entries, name):
            suffix = match[1].lstrip("0")
            accounts.append((bool(match[1]), len(suffix), suffix, name))
    return tuple(account[-1] for account in sorted(accounts))


def fingerprint(value):
    """Return a stable account fingerprint that never reveals the credential."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]


def account_key(entry):
    """Identify the account behind one entry.

    Two entries with the same credential are one account and share quota,
    cooldown, balance and the daily ledger.
    """
    kind = entry["type"]
    if kind == "chatgpt":
        return f"chatgpt:{entry['id']}"
    if kind == "volcengine":
        source = entry.get("pi_entry") or entry.get("token") or entry.get("base_url", "")
        return f"volcengine:{fingerprint(source)}"
    if kind == "deepseek":
        return f"deepseek:{fingerprint(entry.get('token') or entry.get('base_url', ''))}"
    return f"custom:{fingerprint(entry.get('token') or entry.get('base_url', ''))}"


def limits(entry):
    return {"reserve": entry.get("reserve_percent", 0),
            "reserve_cny": entry.get("reserve_cny", 0),
            "daily_cny": entry.get("daily_cny", 0),
            "daily_calls": entry.get("daily_calls", 0),
            "daily_tokens": entry.get("daily_tokens", 0)}


DEFAULT_CHATGPT_ID = "main"


def chatgpt_auth_path(entry_id):
    """Map an entry to its sign-in file; the first entry keeps the default path."""
    if not entry_id or entry_id == DEFAULT_CHATGPT_ID:
        return ChatGPTAuth().path
    return ChatGPTAuth().path.with_name(f"chatgpt-{entry_id}.json")


def chatgpt_route(effort, *, priority=0, label="ChatGPT", reserve=15, entry_id=None, account=None,
                  model=None):
    auth = ChatGPTAuth(chatgpt_auth_path(entry_id)) if entry_id else ChatGPTAuth()
    reply = ResponsesModel(auth, effort=effort, model=model or None)
    reply.provider = "chatgpt"
    return Route(label, reply, priority=priority, account=account or f"chatgpt:{entry_id or 'default'}",
                 reserve=reserve, quota_window_names=("weekly",))


def coding_plan_route(path, entry, effort, *, priority=0, label=None, reserve=0, account=None,
                      timeout=None, limits_=None):
    model = Model(
        base_url=VOLCENGINE_CODING_URL, model=VOLCENGINE_MODEL,
        effort=effort if effort is not None else setting("VOLCENGINE_REASONING_EFFORT", DEFAULT_REASONING_EFFORT),
        deepseek_compatible=False, reasoning_replay="strip",
        credential_supplier=lambda: coding_plan_key(path, entry),
        timeout=timeout,
        window=setting("CONTEXT_WINDOW_TOKENS", 1_000_000, int),
    )
    model.provider = "volcengine"
    fields = dict(limits_ or {})
    fields["reserve"] = fields.get("reserve", reserve)
    return Route(label or f"Volcengine ({entry})", model, priority=priority,
                 account=account or f"volcengine:{entry}",
                 quota_window_names=("5-hour", "weekly", "monthly"), **fields)


class CompatibleResponses(ResponsesModel):
    chatgpt = False
    provider = "compatible"
    protocol = "responses"
    public_api = True

    def __init__(self, base_url, model, effort, token):
        super().__init__(None, effort=effort or "")
        self.endpoint = base_url.rstrip("/") + "/responses"
        self.model = model
        self.replay = "strip"
        self.opener = DIRECT_HTTP if base_url.startswith("http://") else None
        self.token = token

    def session(self):
        return self.token, None


def compatible_model(url, model_id, effort, **options):
    model = Model(base_url=url, model=model_id, effort=effort, deepseek_compatible=False, **options)
    model.provider = "compatible"
    return model


def route_for_entry(entry, priority, *, effort=None, pi_auth_entries=(), policy=None):
    """Turn one validated entry into a route at its list position."""
    kind = entry["type"]
    policy = policy or {}
    entry_effort = entry.get("effort") or effort or None
    shared = limits(entry)
    if policy.get("reserve_cny") and not entry.get("reserve_cny"):
        shared["reserve_cny"] = policy["reserve_cny"]
    metered = kind in {"chatgpt", "volcengine"}
    if metered and policy.get("reserve_percent") and not entry.get("reserve_percent"):
        shared["reserve"] = policy["reserve_percent"]
    account = account_key(entry)
    label = entry["label"]
    if kind == "chatgpt":
        shared["reserve"] = entry.get("reserve_percent", policy.get("reserve_percent") or 15)
        return chatgpt_route(entry_effort, priority=priority, label=label, reserve=shared.pop("reserve"),
                             entry_id=entry["id"], account=account, model=entry.get("model") or None)
    if kind == "volcengine":
        pi_entry = entry.get("pi_entry")
        if pi_entry and (not pi_auth_entries or pi_entry in pi_auth_entries):
            route = coding_plan_route(pi_auth_path(), pi_entry, entry_effort, priority=priority, label=label,
                                      account=account, limits_=shared,
                                      timeout=_volcengine_timeout())
            return route
        model = Model(
            base_url=entry.get("base_url") or VOLCENGINE_CODING_URL,
            model=entry.get("model") or VOLCENGINE_MODEL,
            effort=entry_effort, deepseek_compatible=False, reasoning_replay="strip",
            credential_supplier=lambda: entry.get("token", ""), timeout=_volcengine_timeout(),
            window=setting("CONTEXT_WINDOW_TOKENS", 1_000_000, int),
        )
        model.provider = "volcengine"
        return Route(label, model, priority=priority, account=account,
                     quota_window_names=("5-hour", "weekly", "monthly"), **shared)
    if kind == "deepseek":
        token = entry.get("token", "")
        model = Model(base_url=entry.get("base_url") or DEEPSEEK_URL,
                      model=entry.get("model") or DEEPSEEK_MODEL, effort=entry_effort,
                      credential_supplier=(lambda: token) if token else None, reasoning_replay="keep",
                      off_peak_only=bool(entry.get("off_peak_only", True)))
        model.provider = "deepseek"
        return Route(label, model, priority=priority, account=account,
                     off_peak_only=model.off_peak_only, **shared)
    token = entry.get("token", "")
    url = (entry.get("base_url") or "").rstrip("/")
    off_peak = bool(entry.get("off_peak_only", False))
    if entry.get("protocol") == "responses":
        model: Any = CompatibleResponses(url, entry.get("model", ""), entry_effort, token)
    else:
        loopback = (urlsplit(url).hostname or "") in {"localhost", "127.0.0.1", "::1"}
        model = compatible_model(url, entry.get("model", ""), entry_effort,
                                 credential_supplier=(lambda: token) if token else None,
                                 allow_unauthenticated=loopback or not token,
                                 opener=DIRECT_HTTP if url.startswith("http://") else None,
                                 llama_cpp_tokenizer=entry.get("llama_cpp_tokenizer", False),
                                 off_peak_only=off_peak)
    return Route(label, model, priority=priority, account=account,
                 off_peak_only=getattr(model, "off_peak_only", False),
                 balance_group=entry.get("balance_group") or "", **shared)


def _volcengine_timeout():
    timeout = setting("VOLCENGINE_MODEL_TIMEOUT_S", "")
    timeout = float(timeout) if timeout else None
    if timeout is not None and (not isfinite(timeout) or timeout <= 0):
        raise ValueError("PRAXIS2_VOLCENGINE_MODEL_TIMEOUT_S must be positive and finite.")
    return timeout


def entry_routes(entries, *, effort=None, pi_auth_entries=(), policy=None):
    """Build enabled routes in list order."""
    return tuple(route_for_entry(entry, priority, effort=effort, pi_auth_entries=pi_auth_entries, policy=policy)
                 for priority, entry in enumerate(entry for entry in entries if entry.get("enabled", True)))


def provider_routes(provider, *, pi_auth_entries=(), effort=None, policy=None):
    """Build the single-route debugging override selected on the command line."""
    if provider == "chatgpt":
        return (chatgpt_route(effort, reserve=0),)
    if provider == "deepseek":
        model = Model(effort=effort, off_peak_only=True)
        return (Route("DeepSeek", model, off_peak_only=model.off_peak_only),)
    if provider == "compatible":
        url, model_id = setting("MODEL_BASE_URL", ""), setting("MODEL_ID", "")
        if not url or not model_id:
            raise ValueError("Compatible mode requires PRAXIS2_MODEL_BASE_URL and PRAXIS2_MODEL_ID.")
        model = compatible_model(url, model_id, effort, off_peak_only=True)
        return (Route("Compatible", model, off_peak_only=model.off_peak_only),)
    if provider == "volcengine":
        if len(pi_auth_entries) != 1:
            raise ValueError("Volcengine mode requires one Pi auth entry.")
        return (coding_plan_route(pi_auth_path(), pi_auth_entries[0], effort),)
    raise ValueError("Unknown model provider.")
