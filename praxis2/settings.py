"""A saved workbench connection, separate from workspace trajectories."""

import json
from pathlib import Path
from urllib.parse import urlsplit

from .chatgpt_auth import PLAN_SCOPE, ChatGPTAuth, ChatGPTAuthError
from .model import Model, ModelError, RoutesWaiting
from .provider_config import discover_coding_plan_entries, pi_auth_path
from .responses import ResponsesModel
from .routing import Route
from .tools import ToolError, write_atomic

PRESETS = {
    "deepseek": ("https://api.deepseek.com", "deepseek-flash"),
    "volcengine": ("https://ark.cn-beijing.volces.com/api/coding/v3", "deepseek-v4.1-flash-economy"),
}


def settings_path():
    return ChatGPTAuth().path.with_name("workbench.json")


def load_settings():
    try:
        return json.loads(settings_path().read_bytes())
    except FileNotFoundError:
        return {"kind": "auto"}


def public_settings():
    config = load_settings()
    visible = ("kind", "model", "effort", "base_url", "protocol", "reserve", "allow_paid")
    try:
        scopes = ChatGPTAuth().read().get("scopes", ())
    except (OSError, ValueError, ChatGPTAuthError):
        scopes = ()

    signed_in = PLAN_SCOPE in (scopes or ())
    setup_needed = not settings_path().is_file() and not signed_in and not discover_coding_plan_entries(pi_auth_path())
    return {**{key: config[key] for key in visible if key in config},
            "setup_needed": setup_needed,
            "has_token": bool(config.get("token")), "chatgpt_signed_in": signed_in}


class CompatibleResponses(ResponsesModel):
    chatgpt = False
    provider = "compatible"
    public_api = True

    def __init__(self, base_url, model, effort, token):
        super().__init__(None, effort=effort or "")
        self.endpoint = base_url.rstrip("/") + "/responses"
        self.model = model
        self.replay = "strip"
        self.opener = None
        self.token = token

    def session(self):
        return self.token, None


def build_route(config):
    kind = config["kind"]
    if kind == "auto":
        return None
    url = config["base_url"]
    token = config["token"]
    effort = config.get("effort") or None
    if config["protocol"] == "responses":
        model = CompatibleResponses(url, config["model"], effort, token)
    else:
        model = Model(base_url=url, model=config["model"], effort=effort,
                      credential_supplier=lambda: token, allow_unauthenticated=True,
                      reasoning_replay="keep", off_peak_only=True)
    label = {"deepseek": "DeepSeek", "volcengine": "Volcengine", "custom": "Custom"}[kind]
    return Route(label, model, automatic=False, off_peak_only=getattr(model, "off_peak_only", False))


def validate_settings(body):
    kind = body.get("kind")
    if kind not in ("auto", "deepseek", "volcengine", "custom"):
        raise ToolError("Choose a supported connection.")
    config = {"kind": kind}
    if kind == "auto":
        if "reserve" in body:
            try:
                reserve = int(body["reserve"])
            except (TypeError, ValueError):
                raise ToolError("Enter a whole percentage from 0 to 100.") from None
            if not 0 <= reserve <= 100:
                raise ToolError("Enter a whole percentage from 0 to 100.")
            config["reserve"] = reserve
        if "allow_paid" in body:
            if type(body["allow_paid"]) is not bool:
                raise ToolError("Select whether paid fallback is allowed.")
            config["allow_paid"] = body["allow_paid"]
    else:
        url, model = PRESETS.get(kind, ("", ""))
        for field in ("base_url", "model", "effort", "token", "protocol"):
            if field in body and not isinstance(body[field], str):
                raise ToolError("Connection fields must be text.")
        if kind == "custom":
            url = body.get("base_url", "").strip().rstrip("/")
        model = body.get("model", "").strip() or model
        address = urlsplit(url)
        loopback = address.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not address.hostname or address.username is not None or address.password is not None
                or address.query or address.fragment
                or (address.scheme != "https" and not (loopback and address.scheme == "http"))):
            raise ToolError("Use an HTTPS base URL or a local HTTP endpoint.")
        _ = address.port
        protocol = body.get("protocol", "chat") if kind == "custom" else "chat"
        if protocol not in {"chat", "responses"} or not model:
            raise ToolError("A model and supported protocol are required.")
        if address.hostname == "api.deepseek.com" and kind != "deepseek":
            raise ToolError("Use the DeepSeek preset for the official endpoint.")
        prior = load_settings()
        token = body.get("token", "").strip()
        if not token and prior.get("kind") == kind and prior.get("base_url") == url:
            token = prior.get("token", "")
        if not token and not loopback:
            raise ToolError("An API key is required for this connection.")
        config.update(base_url=url, model=model, protocol=protocol, token=token,
                      effort=body.get("effort", "").strip())
        build_route(config)
    return config


def test_connection(body):
    route = build_route(validate_settings(body))
    if route is None:
        raise ToolError("Choose a specific connection to send a test request.")
    route.model.timeout = min(20, route.model.timeout)
    tools = [{"type": "function", "function": {"name": "connection_check",
              "description": "Confirm tool support without changing files.",
              "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}]
    try:
        reply, _ = route.model.complete([{"role": "user", "content": "Call the connection_check tool."}], tools)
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
