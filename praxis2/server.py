"""Loopback HTTP UI and diagnostics API."""

import json
import logging
import socket
from contextlib import suppress
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import isfinite
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from .metrics import Activity
from .settings import public_settings, save_settings, test_connection
from .builtin_tools import ToolError, write_atomic

LOG = logging.getLogger(__name__)
MAX_WAIT_SECONDS = 45
WEB = Path(__file__).parent / "web"
STATIC = {"/logo.svg": ("logo.svg", "image/svg+xml"),
          "/settings.js": ("settings.js", "text/javascript; charset=utf-8"), "/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/render.js": ("render.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}
for asset in ("marked.js", "purify.js", "highlight.js", "mermaid.js", "highlight-light.css", "highlight-dark.css"):
    kind = "text/css" if asset.endswith(".css") else "text/javascript"
    path = "vendor/" + asset
    STATIC["/" + path] = (path, kind + "; charset=utf-8")


def bounded_wait_seconds(seconds):
    if not isfinite(seconds) or seconds < 0:
        raise ValueError("Wait seconds must be finite and nonnegative.")
    return min(seconds, MAX_WAIT_SECONDS)


def stats_bound(value, name):
    if value is None:
        return None
    try:
        when = datetime.fromisoformat(value)
        if when.utcoffset() is not None:
            return when.timestamp() * 1000
    except ValueError:
        pass
    raise ValueError(f"{name} needs an ISO 8601 timestamp with a time zone.")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    engine: Any
    review_path: Path
    review: dict | None
    login_status: str
    instance_id: str
    inspect_root: bool
    track_root_tasks: bool

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            # Winsock's SO_REUSEADDR permits a second listener on an occupied port.
            self.allow_reuse_address = False
            self.socket.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_EXCLUSIVEADDRUSE,  # type: ignore[attr-defined]
                1,
            )
        super().server_bind()

    def __init__(self, address, engine=None, *, inspect_root=False, track_root_tasks=True):
        super().__init__(address, Handler)
        self.inspect_root = inspect_root
        self.track_root_tasks = track_root_tasks
        self.instance_id = uuid4().hex
        self.login_status = ""
        if engine is not None:
            self.attach_engine(engine)

    def attach_engine(self, engine):
        self.engine = engine
        self.review_path = engine.internal / "review.json"
        try:
            self.review = json.loads(self.review_path.read_bytes()) if self.review_path.is_file() else None
        except (OSError, ValueError) as exc:
            LOG.warning("Could not read %s: %s", self.review_path, exc)
            self.review = None

    def update_review(self, body):
        if set(body) == {"dismiss"}:
            if not self.review or self.review["id"] != body["dismiss"]:
                raise ToolError("That review request has already changed.")
            review = None
        else:
            limits = {"title": 120, "url": 1_000, "prompt": 2_000}
            if set(body) != set(limits) or any(
                    not isinstance(body[key], str) or not 0 < len(body[key].strip()) <= limit
                    for key, limit in limits.items()):
                raise ToolError("Provide a title, local preview URL and a specific review question.")
            url = urlsplit(body["url"].strip())
            if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"}
                    or url.username is not None):
                raise ToolError("Use a local HTTP preview URL.")
            review = {key: body[key].strip() for key in limits}
            review["id"] = uuid4().hex
        write_atomic(self.review_path, json.dumps(review, ensure_ascii=False).encode())
        self.review = review
        self.engine.revision += 1
        self.engine.changed.notify_all()
        return {"review": review}

class Handler(BaseHTTPRequestHandler):
    server: Any
    def log_message(self, format, *args):
        LOG.debug("%s %s", self.address_string(), format % args)

    def send_bytes(self, status, data, kind, *, etag=None):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        if etag is not None:
            self.send_header("ETag", etag)
        self.end_headers()
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(data)

    def send_json(self, value, status=200, *, etag=None):
        self.send_bytes(status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8",
                        etag=etag)

    def allowed(self):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        allowed = {f"localhost:{port}", f"127.0.0.1:{port}"}
        origin = self.headers.get("Origin")
        if host not in allowed or (origin and origin not in {"http://" + item for item in allowed}):
            self.send_json({"error": "Praxis2 serves this page on the local loopback address."}, 403)
            return False
        return True

    def do_GET(self):
        if not self.allowed():
            return
        url = urlsplit(self.path)
        engine = self.server.engine
        if url.path in STATIC:
            filename, mime = STATIC[url.path]
            self.send_bytes(200, (WEB / filename).read_bytes(), mime)
            return
        params = {key: values[-1] for key, values in
                  parse_qs(url.query, keep_blank_values=url.path == "/api/stats").items()}
        try:
            if url.path in {"/api/balance", "/api/routes"}:
                requested = params.get("path")
                with engine.changed:
                    agent = engine.workspace_agent(requested) if requested is not None else None
                    path = agent.path if agent is not None else "/"
                self.send_json(engine.account_balance(path))
                return
            if url.path == "/api/settings":
                self.send_json({**public_settings(), "login_status": self.server.login_status,
                                "login_entry": getattr(self.server, "login_entry", None)})
                return
            if url.path == "/api/feedback":
                offset = int(params.get("offset", "0"))
                limit = int(params.get("limit", "100"))
                if offset < 0:
                    raise ValueError("offset must be nonnegative.")
                if not 1 <= limit <= 400:
                    raise ValueError("limit must be between 1 and 400.")
                with engine.changed:
                    latest = [(agent.directory.relative_to(engine.root).as_posix(), index, feedback)
                              for agent in engine.agents.values() for index, feedback in agent.feedback]
                    latest.sort(key=lambda item: item[2]["time"], reverse=True)
                items = [{"path": path, "index": index, **feedback}
                         for path, index, feedback in latest[offset:offset + limit]]
                self.send_json({"total": len(latest), "offset": offset, "feedback": items})
                return
            if url.path == "/api/status":
                previews = params.get("view") != "sidebar"
                note_text = previews or params.get("notes") != "metadata"
                storage_unavailable = not engine.work.storage_available()
                present = engine.present_agent_paths()
                with engine.changed:
                    # Directory changes can happen outside Praxis2's revision counter.
                    tag = (f'W/"{self.server.instance_id}-{engine.revision}-{int(previews)}-{int(note_text)}'
                           f'-{hash(present)}-{int(storage_unavailable)}"')
                    status = (None if self.headers.get("If-None-Match") == tag
                              else engine.workspace_overview(engine.overview(
                                  previews=previews, present=present, note_text=note_text)))
                    if status is not None:
                        status["workspace_storage_unavailable"] = storage_unavailable
                        status["review"] = self.server.review
                if status is None:
                    self.send_response(304)
                    self.send_header("ETag", tag)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                else:
                    self.send_json(status, etag=tag)
                return
            if url.path == "/api/watch":
                if "root" in params and params["root"] != str(engine.root):
                    raise ToolError("The expected workspace root does not match this instance.")
                timeout = bounded_wait_seconds(float(params.get("seconds", 30)))
                observed = engine.wait_for_changes(params.get("cursor"), timeout, path=params.get("path"))
                self.send_json({"workspace": str(engine.root), **observed})
                return
            if url.path == "/api/wait":
                timeout = bounded_wait_seconds(float(params.get("seconds", 30)))
                if params.get("view") == "summary" or "path" in params:
                    self.send_json(engine.wait_for_idle(timeout, summary=True, path=params.get("path")))
                else:
                    self.send_json(engine.workspace_overview(engine.wait_for_idle(timeout)))
                return
            if url.path == "/api/trajectory":
                with engine.changed:
                    agent = engine.workspace_agent(params.get("path", "."))
                    records = agent.rows
                    human = params.get("view") == "conversation"
                    total = len(agent.conversation_rows) if human else len(records)
                    end = max(0, min(total, int(params.get("before", total))))
                    start = max(0, end - max(1, min(400, int(params.get("limit", 100)))))
                    if "after" in params:
                        start = max(start, min(end, int(params["after"])))
                    indices = agent.conversation_rows[start:end] if human else None
                # The selected range contains only rows already committed to the append-only file.
                if human:
                    rows = [engine.conversation_entry(records[index]) for index in indices]
                else:
                    rows = [engine.trajectory_entry(agent, entry) for entry in records.range(start, end)]
                self.send_json({"start": start, "end": end, "total": total, "rows": rows})
                return
            if url.path == "/api/stats":
                self.send_json(self.statistics(engine, params))
                return
            if url.path not in {"/api/chatml", "/api/preview", "/api/memory", "/api/instructions"}:
                self.send_json({"error": "Not found."}, 404)
                return
            with engine.changed:
                agent = engine.workspace_agent(params.get("path", "."))
                if url.path == "/api/chatml":
                    value = {"messages": agent.last_request or engine.messages(agent),
                             "phase": "last request" if agent.last_request is not None else "next projection"}
                elif url.path == "/api/preview":
                    value = {"summary": agent.summary, "reply": (agent.last_assistant or {}).get("content")}
                elif url.path == "/api/memory":
                    value = engine.work.note(agent, params.get("name", ""))
                else:  # /api/instructions
                    value = {"system": engine.system_prompt(agent),
                             "tools": engine.tool_specs(agent, inspect=agent.inspect_assignment)}
            self.send_json(value)
        except (ValueError, ToolError) as exc:
            self.send_json({"error": str(exc)}, 400)

    @staticmethod
    def statistics(engine, params):
        scope = params.get("scope")
        if scope not in {None, "workspace", "scheduled", "subtree"}:
            raise ValueError("Use scope=workspace, scope=scheduled or scope=subtree.")
        if scope in {"workspace", "scheduled"} and "path" in params:
            raise ValueError("Choose either a statistics scope or a directory path.")
        since, until = params.get("since"), params.get("until")
        start, end = stats_bound(since, "since"), stats_bound(until, "until")
        if start is not None and end is not None and start >= end:
            raise ValueError("until must be later than since.")
        with engine.changed:
            if scope is None:
                agent = engine.workspace_agent(params.get("path", "."))
                if start is None and end is None:
                    return agent.activity.diagnostics()
                agents = [agent]
            elif scope == "subtree":
                branch = engine.workspace_agent(params.get("path", ".")).path
                agents = [agent for agent in engine.agents.values()
                          if branch == "/" or engine.project_selected(agent.path, (branch,))]
            else:
                agents = [agent for agent in engine.agents.values()
                          if scope == "workspace" or engine.in_scheduling_scope(agent.path)]
            activities = (agent.activity for agent in agents)
            if start is not None or end is not None:
                return {"scope": scope or "directory", "since": since, "until": until,
                        "paths": sorted(agent.path.lstrip("/") or "." for agent in agents),
                        **Activity.usage_in_range(activities, start, end)}
            value = Activity.workspace_view(activities, scope=scope or "directory")
            if scope in {"scheduled", "subtree"}:
                value["paths"] = sorted(agent.path.lstrip("/") or "." for agent in agents)
            return value

    def login_chatgpt(self, entry_id=None):
        from .chatgpt_auth import ChatGPTAuthError, login
        from .provider_config import chatgpt_auth_path

        try:
            login(path=chatgpt_auth_path(entry_id) if entry_id else None)
        except (ChatGPTAuthError, OSError, ValueError):
            self.server.login_status = "failed"
        else:
            self.server.login_status = "connected"
            try:
                self.server.engine.provider_credentials_changed()
            except (OSError, ValueError):
                LOG.warning("Could not recheck provider routing after sign-in.", exc_info=True)

    def do_POST(self):
        if not self.allowed():
            return
        if self.path not in {"/api/chatgpt-login", "/api/test-connection", "/api/settings", "/api/input", "/api/recover", "/api/dispatch", "/api/stop", "/api/reload-instructions",
                             "/api/review", "/api/routes", "/api/set-projects"}:
            self.send_json({"error": "Not found."}, 404)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json({"error": "Expected application/json."}, 415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 512_000:
                raise ToolError("Input body is empty or too large.")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ToolError("Expected a JSON object.")
            engine = self.server.engine
            if self.path == "/api/chatgpt-login":
                entry_id = body.get("entry")
                if entry_id is not None and not isinstance(entry_id, str):
                    raise ToolError("Provide a ChatGPT entry to sign in.")
                with engine.changed:
                    if self.server.login_status != "pending":
                        self.server.login_status = "pending"
                        self.server.login_entry = entry_id
                        Thread(target=self.login_chatgpt, args=(entry_id,), daemon=True).start()
                self.send_json({"status": self.server.login_status, "entry": self.server.login_entry})
                return
            if self.path == "/api/test-connection":
                self.send_json(test_connection(body))
                return
            if self.path == "/api/settings":
                with engine.changed:
                    result = save_settings(body)
                    engine.reload_provider_entries()
                self.send_json(result)
                return
            path = body.get("path", ".")
            if self.path != "/api/stop" and not engine.work.storage_available():
                self.send_json({"error": "Workspace storage is temporarily unavailable. Input was not recorded."}, 503)
                return
            with engine.changed:
                if engine.stop_event.is_set():
                    raise ToolError("Praxis2 is stopping.")
                if self.path == "/api/stop":
                    engine.stop_when_idle(body.get("root"), body.get("drain_seconds", 0))
                    result = {"status": "stopping", "workspace": str(engine.root)}
                elif self.path == "/api/reload-instructions":
                    count = engine.reload_instructions(body.get("root"), body.get("drain_seconds", 0))
                    result = {"status": "reloaded", "workspace": str(engine.root), "changed_sources": count}
                elif self.path == "/api/set-projects":
                    projects = engine.set_scheduling_projects(body.get("root"), body.get("projects"),
                                                              body.get("drain_seconds", 0))
                    result = {"status": "updated", "workspace": str(engine.root), "scheduling_projects": projects}
                elif self.path == "/api/review":
                    result = self.server.update_review(body)
                else:
                    agent = engine.workspace_agent(path)
                    result = {"path": agent.directory.relative_to(engine.root).as_posix()}
                    if self.path == "/api/routes":
                        label = body.get("route")
                        if "route" not in body or (label is not None and not isinstance(label, str)):
                            raise ToolError("Provide a route label or null for automatic routing.")
                        result = engine.select_route(agent, label)
                    elif self.path == "/api/dispatch":
                        result["targets"] = engine.dispatch_tasks(agent, body.get("tasks"), compact=body.get("compact"),
                                                                  structured=True,
                                                                  reuse_memory=body.get("reuse_memory", False))
                    elif self.path == "/api/recover":
                        result["status"] = engine.operator_compact(agent.path, body.get("summary"))
                    else:
                        source = "supervisor" if body.get("source") == "supervisor" else "operator"
                        root_input = agent.parent is None
                        inspect = body.get("inspect") is True or (root_input and self.server.inspect_root)
                        result["status"] = engine.user_input(agent.path, body.get("content"), source=source,
                                                             inspect=inspect,
                                                             track_task=not root_input or self.server.track_root_tasks,
                                                             conversation=root_input,
                                                             note=body.get("note") is True,
                                                             supersedes=body.get("supersedes"))
            try:
                self.send_json(result)
            finally:
                if self.path == "/api/stop":
                    self.server.shutdown()
        except (ValueError, ToolError) as exc:
            self.send_json({"error": str(exc)}, 400)


