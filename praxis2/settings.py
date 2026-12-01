"""A saved workbench connection, separate from workspace trajectories."""

import json
from pathlib import Path
from urllib.parse import urlsplit

from .chatgpt_auth import PLAN_SCOPE, ChatGPTAuth, ChatGPTAuthError
from .model import Model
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
    visible = ("kind", "model", "effort", "base_url", "protocol")
    try:
        scopes = ChatGPTAuth().read().get("scopes", ())
    except (OSError, ValueError, ChatGPTAuthError):
        scopes = ()

    return {**{key: config[key] for key in visible if key in config},
            "has_token": bool(config.get("token")), "chatgpt_signed_in": PLAN_SCOPE in (scopes or ())}


class CompatibleResponses(ResponsesModel):
    def __init__(self, base_url, model, effort, token):
        super().__init__(None, effort=effort)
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


def save_settings(body):
    kind = body.get("kind")
    if kind not in ("auto", "deepseek", "volcengine", "custom"):
        raise ToolError("Choose a supported connection.")
    config = {"kind": kind}
    if kind != "auto":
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
        if address.hostname == "api.deepseek.com" and protocol == "responses":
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
    path = settings_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_atomic(path, json.dumps(config).encode("utf-8"))
    return public_settings()
