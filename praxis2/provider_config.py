"""Build the enabled model routes without contacting providers."""

import json
from math import isfinite
from pathlib import Path
import re
from urllib.parse import urlsplit

from .chatgpt_auth import ChatGPTAuth
from .model import DIRECT_HTTP, DEFAULT_REASONING_EFFORT, VOLCENGINE_CODING_URL, CredentialsUnavailable, Model, setting
from .responses import ResponsesModel
from .routing import Route

PROVIDERS = ("auto", "chatgpt", "volcengine", "compatible", "deepseek")
VOLCENGINE_ENTRY = re.compile(r"volcengine([0-9]*)")


def pi_auth_path():
    default = Path.home() / ".pi" / "agent" / "auth.json"
    return Path(setting("PI_AUTH_FILE", str(default))).expanduser()


def pi_entries(path):
    entries = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(entries, dict):
        raise ValueError("Pi auth.json must contain an object.")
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


def enabled(name, default=""):
    value = setting(name, default).strip().lower()
    if value in {"", "0", "no", "false"}:
        return False
    if value in {"1", "yes", "true"}:
        return True
    raise ValueError(f"PRAXIS2_{name} must be true or false.")


def chatgpt_route(effort, *, automatic, reserve=None):
    model = ResponsesModel(ChatGPTAuth(), effort=effort)
    model.provider = "chatgpt"
    if reserve is None:
        reserve = setting("CHATGPT_RESERVE_PERCENT", 15, int) if automatic else 0
    if not 0 <= reserve <= 100:
        raise ValueError("PRAXIS2_CHATGPT_RESERVE_PERCENT must be between 0 and 100.")
    return Route("ChatGPT", model, reserve=reserve, automatic=automatic,
                 quota_window_names=("weekly",),
                 require_quota=automatic and (enabled("AUTO_REQUIRE_QUOTA") or enabled("CHATGPT_REQUIRE_QUOTA")))


def coding_plan_route(path, entry, number, effort, *, automatic):
    timeout = setting("VOLCENGINE_MODEL_TIMEOUT_S", "")
    timeout = float(timeout) if timeout else None
    if timeout is not None and (not isfinite(timeout) or timeout <= 0):
        raise ValueError("PRAXIS2_VOLCENGINE_MODEL_TIMEOUT_S must be positive and finite.")
    model = Model(
        base_url=VOLCENGINE_CODING_URL, model="deepseek-v4.1-flash-economy",
        effort=effort if effort is not None else setting("VOLCENGINE_REASONING_EFFORT", DEFAULT_REASONING_EFFORT),
        deepseek_compatible=False, reasoning_replay="strip",
        credential_supplier=lambda: coding_plan_key(path, entry),
        timeout=timeout,
        window=setting("CONTEXT_WINDOW_TOKENS", 1_000_000, int),
    )
    model.provider = "volcengine"
    return Route(f"Volcengine ({entry})", model, priority=number, account=entry, automatic=automatic, tier=1,
                 quota_window_names=("5-hour", "weekly", "monthly"),
                 require_quota=automatic and enabled("AUTO_REQUIRE_QUOTA"))


def compatible_model(url, model_id, effort, **options):
    model = Model(base_url=url, model=model_id, effort=effort, deepseek_compatible=False, **options)
    model.provider = "compatible"
    return model


def local_route(effort, priority):
    url = setting("LOCAL_BASE_URL", "").strip()
    model_id = setting("LOCAL_MODEL_ID", "").strip()
    try:
        address = urlsplit(url)
        port = address.port
    except ValueError:
        address, port = None, None
    if (not model_id or address is None or address.scheme not in {"http", "https"}
            or address.hostname not in {"localhost", "127.0.0.1", "::1"}
            or address.username is not None or address.password is not None or address.query or address.fragment
            or port == 0):
        raise ValueError("PRAXIS2_AUTO_LOCAL requires a loopback PRAXIS2_LOCAL_BASE_URL and PRAXIS2_LOCAL_MODEL_ID.")
    model = compatible_model(url, model_id, effort, allow_unauthenticated=True, opener=DIRECT_HTTP,
                             credential_supplier=lambda: setting("LOCAL_API_KEY", ""))
    return Route("Local", model, priority=priority, tier=2)


def provider_routes(provider="auto", *, pi_auth_entries=(), effort=None, policy=None):
    if provider not in PROVIDERS:
        raise ValueError("Unknown model provider.")
    if pi_auth_entries and provider not in {"auto", "volcengine"}:
        raise ValueError("Pi auth entries require auto or volcengine provider mode.")
    if len(set(pi_auth_entries)) != len(pi_auth_entries):
        raise ValueError("Select each Coding Plan account only once.")
    if provider == "chatgpt":
        return (chatgpt_route(effort, automatic=False),)
    if provider == "deepseek":
        model = Model(effort=effort, off_peak_only=True)
        return (Route("DeepSeek", model, automatic=False, off_peak_only=model.off_peak_only),)
    if provider == "compatible":
        url, model_id = setting("MODEL_BASE_URL", ""), setting("MODEL_ID", "")
        if not url or not model_id:
            raise ValueError("Compatible mode requires PRAXIS2_MODEL_BASE_URL and PRAXIS2_MODEL_ID.")
        model = compatible_model(url, model_id, effort, off_peak_only=True)
        return (Route("Compatible", model, automatic=False, off_peak_only=model.off_peak_only),)

    path = pi_auth_path()
    if provider == "volcengine":
        if len(pi_auth_entries) != 1:
            raise ValueError("Volcengine mode requires one Pi auth entry.")
        return (coding_plan_route(path, pi_auth_entries[0], 1, effort, automatic=False),)

    policy = policy or {}
    routes = [chatgpt_route(effort, automatic=True, reserve=policy.get("reserve"))]
    entries = pi_auth_entries or discover_coding_plan_entries(path)
    routes.extend(coding_plan_route(path, entry, number, effort, automatic=True)
                  for number, entry in enumerate(entries, start=1))
    if enabled("AUTO_LOCAL"):
        routes.append(local_route(effort, len(routes)))
    if policy.get("allow_paid", enabled("AUTO_DEEPSEEK")):
        model = Model(base_url="https://api.deepseek.com", effort=effort, off_peak_only=True)
        routes.append(Route("DeepSeek", model, priority=len(routes), tier=3, off_peak_only=model.off_peak_only))
    return tuple(routes)
