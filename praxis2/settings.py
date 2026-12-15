"""Saved provider entries, separate from workspace trajectories.

The list order is the routing priority. Each entry names one credential; two
entries that resolve to the same account share quota, cooldown, balance and
the daily spending ledger.
"""

import json
import re
from ipaddress import IPv4Address, IPv4Network
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import uuid4

from .chatgpt_auth import PLAN_SCOPE, ChatGPTAuth, ChatGPTAuthError
from .model import DEFAULT_REASONING_EFFORT, CredentialsUnavailable, Model, ModelError, RoutesWaiting, setting
from .provider_config import (
    DEEPSEEK_MODEL,
    DEEPSEEK_URL,
    DEFAULT_CHATGPT_ID,
    ENTRY_TYPES,
    VOLCENGINE_CODING_URL,
    VOLCENGINE_MODEL,
    chatgpt_auth_path,
    coding_plan_key,
    discover_coding_plan_entries,
    entry_routes,
    pi_auth_path,
    route_for_entry,
)
from .builtin_tools import ToolError, write_atomic
from .responses import default_model as default_chatgpt_model

VERSION = 2
MAX_ENTRIES = 32
ID_PATTERN = re.compile(r"[a-z0-9]{4,32}")
KIND_TYPES = {"deepseek": "deepseek", "volcengine": "volcengine", "custom": "custom", "chatgpt": "chatgpt"}
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
LAN_NETWORKS = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
DEFAULT_LABELS = {"chatgpt": "ChatGPT", "volcengine": "Volcengine", "deepseek": "DeepSeek", "custom": "Custom"}
ENTRY_FIELDS = ("id", "type", "label", "enabled", "base_url", "model", "protocol", "effort", "token",
                "pi_entry", "off_peak_only", "reserve_percent", "reserve_cny", "daily_cny",
                "daily_calls", "daily_tokens", "balance_group", "llama_cpp_tokenizer")


def settings_path():
    return ChatGPTAuth().path.with_name("workbench.json")


def _persist(config):
    """Write the entry list once so later edits start from the same identities."""
    try:
        write_atomic(settings_path(), (json.dumps(config, indent=2) + "\n").encode())
    except OSError:
        pass
    return config


def load_settings():
    """Return the saved entries, deriving and saving the defaults on a machine with no file yet."""
    try:
        config = json.loads(settings_path().read_bytes())
    except FileNotFoundError:
        return _persist(migrate({}))
    except (OSError, ValueError) as exc:
        raise ToolError(f"Cannot read {settings_path()}: {exc}") from None
    migrated = migrate(config)
    if config.get("version") != VERSION:
        _persist(migrated)
    return migrated


def discover_deepseek_key():
    """Report whether an official DeepSeek key is reachable from this machine."""
    try:
        Model().key()
    except (CredentialsUnavailable, OSError, ValueError):
        return False
    return True


def new_entry(kind, **fields):
    entry = {"id": uuid4().hex[:8], "type": kind, "label": DEFAULT_LABELS[kind], "enabled": True,
             "base_url": "", "model": "", "protocol": "chat" if kind != "chatgpt" else "responses",
             "effort": "", "token": "", "pi_entry": "", "off_peak_only": kind == "deepseek",
             "reserve_percent": 15 if kind == "chatgpt" else 0, "reserve_cny": 0, "daily_cny": 0,
             "daily_calls": 0, "daily_tokens": 0}
    entry.update(fields)
    return entry


def _with_defaults(entry):
    """Fill the model and the effort an entry will use, so the saved file says what runs."""
    defaults = entry_defaults().get(entry["type"], {})
    entry["model"] = entry.get("model") or defaults.get("model", "")
    entry["effort"] = entry.get("effort") or defaults.get("effort", "")
    return entry


def migrate(config):
    """Upgrade the pre-list shape, or normalize an unknown one."""
    if not isinstance(config, dict):
        raise ToolError("The saved connection settings are not an object.")
    entries = config.get("entries")
    if isinstance(entries, list) and config.get("version") == VERSION:
        return {"version": VERSION, "entries": [entry for entry in entries if isinstance(entry, dict)]}
    kind = config.get("kind")
    if kind == "auto" or kind is None:
        entries = []
        if _signed_in(DEFAULT_CHATGPT_ID):
            entries.append(new_entry("chatgpt", id=DEFAULT_CHATGPT_ID, label="ChatGPT",
                                     model=default_chatgpt_model()))
        for name in discover_coding_plan_entries(pi_auth_path()):
            entries.append(new_entry("volcengine", id=name, label=f"Volcengine ({name})", pi_entry=name))
        if discover_deepseek_key():
            entries.append(new_entry("deepseek", id="deepseek", label="DeepSeek"))
        return {"version": VERSION, "entries": [_with_defaults(entry) for entry in entries]}
    entry = new_entry(KIND_TYPES.get(kind, "custom"),
                      label={"deepseek": "DeepSeek", "volcengine": "Volcengine", "custom": "Custom"}.get(kind, "Custom"),
                      base_url=config.get("base_url") or "", model=config.get("model") or "",
                      protocol=config.get("protocol") or "chat", effort=config.get("effort") or "",
                      token=config.get("token") or "",
                      reserve_percent=config.get("reserve", 0) if kind == "custom" else 0)
    return {"version": VERSION, "entries": [entry]}


def _signed_in(entry_id):
    try:
        scopes = ChatGPTAuth(chatgpt_auth_path(entry_id) if entry_id else None).read().get("scopes", ())
    except (OSError, ValueError, ChatGPTAuthError):
        return False
    return PLAN_SCOPE in (scopes or ())


def _chatgpt_status(entry_id):
    try:
        record = ChatGPTAuth(chatgpt_auth_path(entry_id)).read()
    except (OSError, ValueError, ChatGPTAuthError):
        return {"signed_in": False}
    email = record.get("email")
    return {"signed_in": PLAN_SCOPE in (record.get("scopes") or ()),
            **({"email": email} if isinstance(email, str) and email else {})}


def _public_entry(entry):
    public = {key: entry.get(key) for key in ENTRY_FIELDS if key != "token"}
    public["has_token"] = bool(entry.get("token"))
    if entry.get("type") == "chatgpt":
        public.update(_chatgpt_status(entry.get("id")))
    return public


def public_settings():
    config = load_settings()
    entries = [_public_entry(entry) for entry in config["entries"]]
    signed_in = any(entry.get("signed_in") for entry in entries if entry.get("type") == "chatgpt")
    return {"version": VERSION, "entries": entries,
            "setup_needed": not entries,
            "chatgpt_signed_in": signed_in,
            "pi_entries": discover_coding_plan_entries(pi_auth_path()),
            "defaults": entry_defaults()}


def entry_defaults():
    """Report what an entry runs when it does not name a model or an effort."""
    return {"chatgpt": {"model": default_chatgpt_model(), "effort": setting("CHATGPT_REASONING_EFFORT",
                                                                           DEFAULT_REASONING_EFFORT)},
            "volcengine": {"model": VOLCENGINE_MODEL, "effort": setting("VOLCENGINE_REASONING_EFFORT",
                                                                       DEFAULT_REASONING_EFFORT)},
            "deepseek": {"model": DEEPSEEK_MODEL, "effort": DEFAULT_REASONING_EFFORT},
            "custom": {"model": "", "effort": DEFAULT_REASONING_EFFORT}}


def _text(body, field):
    value = body.get(field, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ToolError("Connection fields must be text.")
    return value.strip()


def _amount(body, field, kind=float):
    value = body.get(field, 0)
    try:
        number = kind(value)
    except (TypeError, ValueError):
        raise ToolError("Limits must be non-negative numbers.") from None
    if number < 0 or number != number:
        raise ToolError("Limits must be non-negative numbers.")
    return number


def _url(value, allow_plain):
    address = urlsplit(value)
    loopback = address.hostname in LOOPBACK
    try:
        ip = IPv4Address(address.hostname or "")
        lan = any(ip in network for network in LAN_NETWORKS)
    except ValueError:
        lan = False
    if (not address.hostname or address.username is not None or address.password is not None
            or address.query or address.fragment
            or (address.scheme != "https" and not (allow_plain and (loopback or lan) and address.scheme == "http"))):
        raise ToolError("Use HTTPS or HTTP on a loopback or private IPv4 address.")
    _ = address.port
    return value.rstrip("/"), loopback


def validate_entry(body, prior=None):
    if not isinstance(body, dict):
        raise ToolError("Each provider entry must be an object.")
    kind = body.get("type")
    if kind not in ENTRY_TYPES:
        raise ToolError("Choose a supported provider type.")
    entry_id = body.get("id")
    if not isinstance(entry_id, str) or not ID_PATTERN.fullmatch(entry_id):
        entry_id = uuid4().hex[:8]
    prior = prior if isinstance(prior, dict) and prior.get("type") == kind else {}
    label = _text(body, "label") or DEFAULT_LABELS[kind]
    enabled = body.get("enabled", True)
    if type(enabled) is not bool:
        raise ToolError("Select whether this entry is enabled.")
    entry = new_entry(kind, id=entry_id, label=label, enabled=enabled)
    token = _text(body, "token") or prior.get("token", "")
    entry.update(token=token, effort=_text(body, "effort"), model=_text(body, "model"),
                 pi_entry=_text(body, "pi_entry"),
                 off_peak_only=bool(body.get("off_peak_only", prior.get("off_peak_only", kind == "deepseek"))))
    entry["reserve_percent"] = (int(_amount(body, "reserve_percent", int)) if "reserve_percent" in body
                                else prior.get("reserve_percent", entry["reserve_percent"]))
    if not 0 <= entry["reserve_percent"] <= 100:
        raise ToolError("Reserve must be a percentage from 0 to 100.")
    for field in ("reserve_cny", "daily_cny"):
        entry[field] = _amount(body, field)
    for field in ("daily_calls", "daily_tokens"):
        entry[field] = int(_amount(body, field, int))
    entry["base_url"] = _text(body, "base_url")
    entry["protocol"] = _text(body, "protocol") or ("responses" if kind == "chatgpt" else "chat")

    if kind == "chatgpt":
        entry.update(base_url="", model=entry["model"] or default_chatgpt_model(), protocol="responses")
        if entry["pi_entry"]:
            raise ToolError("A ChatGPT entry uses its own sign-in, not a Pi entry.")
        return entry

    if kind == "volcengine":
        pi_entry = entry["pi_entry"]
        if pi_entry and pi_entry not in discover_coding_plan_entries(pi_auth_path()):
            raise ToolError("The selected Pi entry has no usable key.")
        entry["pi_entry"] = pi_entry
        entry["base_url"], _ = _url(entry["base_url"] or VOLCENGINE_CODING_URL, False)
        entry["model"] = entry["model"] or VOLCENGINE_MODEL
        if entry["protocol"] not in {"chat", "responses"}:
            raise ToolError("Volcengine entries use the chat or responses protocol.")
        if pi_entry:
            try:
                coding_plan_key(pi_auth_path(), pi_entry)
            except Exception as exc:  # credential text is provider-specific
                raise ToolError(str(exc)) from None
            entry["token"] = ""
        elif not entry["token"]:
            raise ToolError("An API key is required for this connection.")
    elif kind == "deepseek":
        entry["base_url"], _ = _url(entry["base_url"] or DEEPSEEK_URL, False)
        if urlsplit(entry["base_url"]).hostname != "api.deepseek.com":
            raise ToolError("Use the official DeepSeek endpoint here, or add a custom entry.")
        entry["model"] = entry["model"] or DEEPSEEK_MODEL
        entry["protocol"] = "chat"
        if not entry["token"] and not discover_deepseek_key():
            raise ToolError("An API key is required for this connection.")
        entry["off_peak_only"] = True if body.get("off_peak_only") is None else entry["off_peak_only"]
    else:
        entry["base_url"], loopback = _url(entry["base_url"], True)
        if not entry["model"] or entry["protocol"] not in {"chat", "responses"}:
            raise ToolError("A model and supported protocol are required.")
        entry["balance_group"] = _text(body, "balance_group")
        tokenizer = body.get("llama_cpp_tokenizer", False)
        if type(tokenizer) is not bool or (tokenizer and (entry["protocol"] != "chat" or not entry["base_url"].endswith("/v1"))):
            raise ToolError("The llama.cpp tokenizer requires a chat endpoint ending in /v1.")
        entry["llama_cpp_tokenizer"] = tokenizer
        if not entry["token"] and not loopback:
            raise ToolError("An API key is required for this connection.")
    return entry


def validate_settings(body):
    if not isinstance(body, dict) or not isinstance(body.get("entries"), list):
        raise ToolError("Settings must list provider entries.")
    if len(body["entries"]) > MAX_ENTRIES:
        raise ToolError(f"Use at most {MAX_ENTRIES} provider entries.")
    prior = {entry.get("id"): entry for entry in load_settings()["entries"] if isinstance(entry, dict)}
    entries, seen = [], set()
    for raw in body["entries"]:
        entry = validate_entry(raw, prior.get(raw.get("id")) if isinstance(raw, dict) else None)
        if entry["id"] in seen:
            raise ToolError("Each provider entry needs its own identity.")
        seen.add(entry["id"])
        entries.append(entry)
    return {"version": VERSION, "entries": entries}


def build_routes(config, *, effort=None, pi_auth_entries=(), policy=None):
    return entry_routes(config["entries"], effort=effort, pi_auth_entries=pi_auth_entries, policy=policy)


def test_connection(body):
    entry = validate_entry(body.get("entry") if "entry" in body else body)
    route = route_for_entry(entry, 0)
    timeout = getattr(route.model, "timeout", 20)
    route.model.timeout = min(20, timeout)  # type: ignore[attr-defined]
    tools = [{"type": "function", "function": {"name": "connection_check",
              "description": "Confirm tool support without changing files.",
              "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}]
    try:
        complete = cast(Any, route.model).complete
        reply, _ = complete([{"role": "user", "content": "Call the connection_check tool."}], tools)
    except RoutesWaiting:
        raise ToolError("The provider is outside its permitted request window.") from None
    except (OSError, ModelError) as exc:
        status = getattr(exc, "status", None)
        detail = f"HTTP {status}. " if isinstance(status, int) else ""
        raise ToolError(f"{detail}Check the key, model, protocol, and server address.") from None
    if not any(call.get("function", {}).get("name") == "connection_check" for call in reply.get("tool_calls", ())):
        raise ToolError("The endpoint replied but the model did not call the test tool.")
    return {"ok": True}


def save_settings(body):
    config = validate_settings(body)
    path = settings_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_atomic(path, json.dumps(config).encode("utf-8"))
    return public_settings()
