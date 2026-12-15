"""Start Praxis2 or control the running local workspace from the terminal."""

import argparse
import json
import logging
import os
import sys
import webbrowser
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.client import IncompleteRead
from pathlib import Path
from time import sleep
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from . import running
from .migrate import adopt
from .model import DIRECT_HTTP, setting
from .provider_config import provider_routes
from .routed_model import RoutedModel
from .routing import Router
from .runtime import Harness
from .server import MAX_WAIT_SECONDS, Server, bounded_wait_seconds
from .builtin_tools import ToolError, write_atomic


def positive_cny(value):
    try:
        amount = Decimal(value)
    except InvalidOperation:
        amount = None
    if amount is None or not amount.is_finite() or amount <= 0:
        raise argparse.ArgumentTypeError("Enter a positive amount in CNY.")
    return amount


class InstanceUnavailable(SystemExit):
    """The local connection failed before a complete reply arrived."""


class HTTPResponseError(SystemExit):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message or f"Praxis2 returned HTTP {status}.")


def local_port(args, start=None):
    if args.port:
        return args.port
    found = running.find(start or Path.cwd())
    if found is None:
        raise SystemExit("No running Praxis2 instance was found. Start one with `praxis2 serve` or pass --port.")
    return found["port"]


def local_root(args):
    if args.root is not None:
        return args.root.resolve()
    found = running.find(Path.cwd())
    if found is None:
        raise SystemExit("No running Praxis2 instance was found. Start one with `praxis2 serve` or pass --root.")
    return Path(found["root"])


def bind_server(requested, *, inspect_root, track_root_tasks):
    ports = range(8787, 65536) if requested == 0 else (requested,)
    last = None
    for port in ports:
        try:
            return Server(("127.0.0.1", port), inspect_root=inspect_root, track_root_tasks=track_root_tasks)
        except OSError as exc:
            last = exc
    raise SystemExit(f"Cannot listen on 127.0.0.1:{requested} ({last}).")


def client(port, route, params=None, body=None, *, timeout=10):
    url = f"http://127.0.0.1:{port}/api/{route}"
    if params:
        url += "?" + urlencode(params)
    headers = {"Content-Type": "application/json"} if body is not None else {}
    request = Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
    try:
        with DIRECT_HTTP.open(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        raise HTTPResponseError(exc.code, exc.read().decode("utf-8", errors="replace")) from None
    except TimeoutError:
        raise InstanceUnavailable(f"Praxis2 timed out on port {port} waiting for {route}.") from None
    except (URLError, ConnectionError, IncompleteRead) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        raise InstanceUnavailable(f"Praxis2 is not reachable on port {port}: {reason}") from None


def watch_project(port, *, path=None, cursor=None, follow_root=None, initial=False):
    params = {} if path is None else {"path": path}
    root = str(follow_root.resolve()) if follow_root is not None else None
    if root is not None:
        params["root"] = root
    delay = 1
    disconnected = False
    while True:
        if cursor is None:
            request = {**params, "seconds": 0}
            timeout = 10
        else:
            request = {**params, "cursor": cursor, "seconds": MAX_WAIT_SECONDS}
            timeout = MAX_WAIT_SECONDS + 5
        try:
            reply = client(port, "watch", request, timeout=timeout)
        except (InstanceUnavailable, HTTPResponseError) as exc:
            if root is None or (isinstance(exc, HTTPResponseError) and exc.status not in (502, 503, 504)):
                raise
            if not disconnected:
                print(f"{datetime.now(UTC).isoformat()} Praxis2 watch unavailable on port {port}; retrying.",
                      file=sys.stderr, flush=True)
                disconnected = True
        else:
            if root is not None and reply.get("workspace") != root:
                raise SystemExit("The watch response did not identify the expected workspace.")
            if disconnected and not reply["stopping"]:
                print(f"{datetime.now(UTC).isoformat()} Praxis2 watch reconnected on port {port}.",
                      file=sys.stderr, flush=True)
                disconnected = False
            if cursor is None and (root is None or not reply["stopping"]):
                if initial:
                    return reply
                cursor = reply["cursor"]
                delay = 1
                continue
            if cursor is not None and (reply["changed"] or (reply["stopping"] and root is None)):
                return reply
            if not reply["stopping"]:
                delay = 1
                continue
        sleep(delay)
        delay = min(delay * 2, 10)


def observe_portfolio(port, root, state_file):
    """Stream portfolio milestones and save the cursor between observer restarts."""
    state_file = state_file.resolve()
    lock_path = state_file.with_name(state_file.name + ".lock")
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise SystemExit(f"Could not open the saved watch lock: {exc}") from None
    with os.fdopen(lock_fd, "r+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit(f"Could not claim the saved watch at {state_file}: {exc}") from None
        stream_portfolio(port, root, state_file)


def stream_portfolio(port, root, state_file):
    root = root.resolve()
    try:
        snapshot = json.loads(state_file.read_bytes())
    except FileNotFoundError:
        snapshot = watch_project(port, follow_root=root, initial=True)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Could not read the saved watch: {exc}") from None
    if not isinstance(snapshot, dict) or snapshot.get("workspace") != str(root):
        raise SystemExit("The saved watch does not belong to the expected workspace.")
    if not isinstance(snapshot.get("cursor"), str) or not isinstance(snapshot.get("projects"), dict):
        raise SystemExit("The saved watch is missing its cursor or projects.")

    def save(event):
        write_atomic(state_file, json.dumps(event, ensure_ascii=False).encode())

    save(snapshot)
    print(json.dumps({"cursor": snapshot["cursor"], "watching": sorted(set(snapshot["projects"]) - {"."})},
                     ensure_ascii=False), flush=True)
    while True:
        event = watch_project(port, cursor=snapshot["cursor"], follow_root=root)
        previous, current = snapshot["projects"], event["projects"]
        changes: dict[str, dict[str, Any]] = {
            name: {"scheduled": False} for name in sorted(previous.keys() - current.keys())}
        for name, state in current.items():
            before = previous.get(name)
            delta: dict[str, Any] = {"scheduled": True, "snapshot": True} if before is None else {}
            before = before or {}
            fields = ("resumed_at_row", "own_delivery_row", "route", "waiting_since_row", "available_at",
                      "paused", "retired", "goal_task_id", "context_blocked", "capacity_checkpoint_row")
            if name == ".":
                fields += ("agent_message_row",)
            delta.update({key: state.get(key) for key in fields if state.get(key) != before.get(key)})
            if before.get("tasks") and not state["tasks"]:
                delta["tasks"] = []
            if delta:
                changes[name] = delta
        if changes:
            print(json.dumps({"cursor": event["cursor"], "changes": changes}, ensure_ascii=False), flush=True)
        save(event)
        snapshot = event


def release_version():
    from importlib.metadata import PackageNotFoundError, version

    try:
        return f"Praxis2 {version('praxis2')}"
    except PackageNotFoundError:
        return "Praxis2 (source checkout)"


def main():
    bundled_tools = Path(sys.executable).parent / "tools"
    if (bundled_tools / "rg.exe").is_file():
        os.environ["PATH"] = str(bundled_tools) + os.pathsep + os.environ.get("PATH", "")
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="praxis2")
    parser.add_argument("--port", type=int, default=setting("PORT", 0, int),
                        help="Local HTTP port. 0 scans from 8787 for the first free port; a nonzero port must be free.")
    parser.add_argument("--version", action="version", version=release_version())
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--provider", choices=("chatgpt", "volcengine", "compatible", "deepseek"),
                       default=None,
                       help="Debug override: use one provider instead of the Settings entries.")
    serve.add_argument("--reasoning-effort", help="Send this effort if the selected protocol supports it.")
    serve.add_argument("--pi-auth-entry", action="append", help="Select a Coding Plan account by its Pi auth.json entry name.")
    serve.add_argument("--root", type=Path, default=Path.cwd())
    browser = serve.add_mutually_exclusive_group()
    browser.add_argument("--open", action="store_true", help="Open the printed workbench URL in your browser.")
    browser.add_argument("--noopen", action="store_false", dest="open", help="Print the URL only (default).")
    serve.set_defaults(open=False)
    serve.add_argument("--project", action="append", default=[],
                       help="Schedule only this workspace project and its children. Repeat to select multiple projects.")
    serve.add_argument("--resume-project-scope", action="store_true",
                       help="Restore the last scope saved by set-projects. Use --project as the starting scope.")
    serve.add_argument("--entry-skill", help="Load a named skill at startup for the root Agent's user-facing entry.")
    serve.add_argument("--entry-skill-root", action="store_true",
                       help="Require the named entry in <root>/SKILL.md and inject its exact UTF-8 text.")
    input_mode = serve.add_mutually_exclusive_group()
    input_mode.add_argument("--inspect", action="store_true", help="Treat root inputs as read-only turns.")
    input_mode.add_argument("--turns", action="store_true", help="Accept root turns with tools and without new assignments.")
    serve.add_argument("--hold", action="store_true", help="Serve the workspace without starting model requests.")
    serve.add_argument("--reserve-cny", type=positive_cny,
                       help="Default balance floor for entries that do not set their own.")
    serve.add_argument("--reserve-percent", type=int, choices=range(101), metavar="0-100",
                       help="Default quota reserve for entries that do not set their own.")
    serve.add_argument("--paid-hour-cny", type=positive_cny,
                       help="Defer new metered requests when known workspace cost reaches this CNY amount in one hour.")
    serve.add_argument("--paid-project", action="append", default=[], metavar="PATH",
                       help="Allow metered requests only in this project. Repeat to allow more projects.")
    serve.add_argument("--verbose", action="store_true")
    sign_in = sub.add_parser("chatgpt-login", help="Sign in to use your ChatGPT plan in Praxis2.")
    sign_in.add_argument("--client-id", help="Reuse an issued Praxis OAuth client ID.")
    sign_in.add_argument("--host-id", help="Reuse the opaque OAuth host ID for this installation.")
    migrate = sub.add_parser("adopt-history", help="Preview offline adoption of explicitly chosen legacy memory.")
    migrate.add_argument("--root", type=Path, default=Path.cwd())
    migrate.add_argument("--from-session", required=True, dest="legacy")
    migrate.add_argument("--apply", action="store_true", help="Write canonical histories. The old instance must be offline.")
    for name in ("send", "recover"):
        item = sub.add_parser(name)
        item.add_argument("text", nargs="?")
        item.add_argument("--file", type=Path)
        item.add_argument("--path", default=".", help="Workspace-relative or absolute Agent directory.")
        if name == "send":
            item.add_argument("--supervisor", action="store_true", help="Keep maintenance input in the trajectory view.")
            mode = item.add_mutually_exclusive_group()
            mode.add_argument("--note", action="store_true",
                              help="Send a supervisor observation for an active assignment without adding a task.")
            mode.add_argument("--inspect", action="store_true",
                              help="Use read-only tools for this input and its follow-ups.")
            mode.add_argument("--supersede", type=int, action="append", metavar="TASK_ID",
                              help="Replace these recorded root assignments with this input. Repeat for each ID.")
    sub.add_parser("status")
    routes = sub.add_parser("routes", help="Inspect account availability or pin a project's route.")
    routes.add_argument("--path", default=".")
    selection = routes.add_mutually_exclusive_group()
    selection.add_argument("--pin", help="Use this configured route for the project.")
    selection.add_argument("--auto", action="store_true", help="Resume automatic routing for the project.")
    stop = sub.add_parser("stop", help="Close the matching local instance at an idle turn boundary.")
    stop.add_argument("--root", type=Path)
    stop.add_argument("--drain-seconds", type=int, choices=range(301), metavar="0–300", default=0,
                      help="Wait this long for current turns without starting new ones.")
    reload_instructions = sub.add_parser("reload-instructions", help="Reload instruction files on a live instance.")
    reload_instructions.add_argument("--root", type=Path)
    reload_instructions.add_argument("--drain-seconds", type=int, choices=range(301), metavar="0–300", default=0,
                                     help="Wait this long for current turns before reloading.")
    projects = sub.add_parser("set-projects", help="Replace a running instance's scheduling scope without restarting.")
    projects.add_argument("--root", type=Path)
    projects.add_argument("--project", action="append", required=True, help="Repeat for every project in the new scope.")
    projects.add_argument("--drain-seconds", type=int, choices=range(301), metavar="0–300", default=0,
                          help="Wait this long for current turns before changing the scope.")
    watch = sub.add_parser("watch", help="Wait for the next significant project change.")
    watch.add_argument("--path", help="Observe one Agent directory instead of top-level projects.")
    watch.add_argument("--cursor", help="Resume from a cursor returned by a prior watch.")
    watch.add_argument("--follow-restarts", type=Path, metavar="ROOT",
                       help="Keep waiting across restarts of this workspace.")
    watch.add_argument("--state-file", type=Path, metavar="FILE",
                       help="Continuously print portfolio changes as JSON lines and keep the saved cursor.")
    wait = sub.add_parser("wait", help="Wait until all scheduled Agent work and managed processes are idle.")
    wait.add_argument("--seconds", type=float, metavar="SECONDS", default=30,
                      help=f"Return after at most {MAX_WAIT_SECONDS} seconds, even if work is still active.")
    wait_view = wait.add_mutually_exclusive_group()
    wait_view.add_argument("--summary", action="store_true", help="Return idle state and counts (default).")
    wait_view.add_argument("--details", action="store_true", help="Return the full workspace overview.")
    wait.add_argument("--path", help="Wait for one Agent directory and its descendants, returning a summary.")
    for name in ("tail", "chatml", "stats"):
        item = sub.add_parser(name)
        selection = item.add_mutually_exclusive_group() if name == "stats" else item
        selection.add_argument("--path", default=".", help="Workspace-relative or absolute Agent directory.")
        if name == "stats":
            selection.add_argument("--workspace", action="store_true", help="Summarize all directories.")
            selection.add_argument("--scheduled", action="store_true", help="Summarize directories in the current scheduling scope.")
            selection.add_argument("--subtree", metavar="PATH", help="Summarize an Agent directory and its descendants.")
            item.add_argument("--since", metavar="TIME", help="Report billing from this ISO 8601 time, inclusive.")
            item.add_argument("--until", metavar="TIME", help="Report billing before this ISO 8601 time.")
        if name == "tail":
            item.add_argument("--limit", type=int, default=30)
            item.add_argument("--json", action="store_true")
    args = parser.parse_args(sys.argv[1:] or ["serve"])
    if args.command == "chatgpt-login":
        from .chatgpt_auth import ChatGPTAuthError, login

        try:
            login(client_id=args.client_id, host_id=args.host_id)
        except (ChatGPTAuthError, OSError) as exc:
            raise SystemExit(str(exc)) from None
        print("ChatGPT plan connected. Start Praxis2 with serve --provider chatgpt.")
        return
    if args.command == "adopt-history":
        try:
            reply = adopt(args.root, args.legacy, apply=args.apply)
        except (OSError, ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from None
        print(json.dumps(reply, ensure_ascii=False))
        return
    if args.command == "serve":
        if args.entry_skill_root and not args.entry_skill:
            parser.error("--entry-skill-root requires --entry-skill NAME")
        try:
            from .settings import build_routes, load_settings

            provider = args.provider or setting("MODEL_PROVIDER", "") or None
            if provider:
                routes = provider_routes(provider, pi_auth_entries=args.pi_auth_entry or (),
                                         effort=args.reasoning_effort)
                model = routes[0].model
                quota_status = None
            else:
                policy = {key: value for key, value in
                          (("reserve_cny", args.reserve_cny), ("reserve_percent", args.reserve_percent))
                          if value is not None}
                routes = build_routes(load_settings(), effort=args.reasoning_effort,
                                      pi_auth_entries=args.pi_auth_entry or (), policy=policy)
                if not routes:
                    print("No provider entry is enabled. Open Settings to add one.", flush=True)
                root = args.root.resolve()
                default_state = root / ".praxis2" / "routing.json"
                routing_file = Path(setting("ROUTING_STATE", str(default_state))).expanduser()
                workspace_id = sha256(os.fsencode(root)).hexdigest()
                model = RoutedModel(Router(routing_file, routes), workspace_id)
                quota_status = model.status
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                            format="%(asctime)s %(levelname)s %(name)s %(message)s")
        logger = logging.getLogger(__name__)
        if setting("REQUIRE_PROJECT_COMPLETION_MARKER", 0, int) and not args.resume_project_scope:
            parser.error("The project completion marker check requires --resume-project-scope.")
        logger.info("Checking workspace ownership and descendant instances: %s", args.root)
        blocked = running.conflicts(args.root.resolve())
        if blocked:
            root = args.root.resolve()
            ancestor = next((item for item in blocked
                             if running.relation(root, item) in {"same", "covered"}), None)
            if ancestor is not None:
                print(f"Praxis2 is already running: http://127.0.0.1:{ancestor['port']}/", flush=True)
                if args.open:
                    webbrowser.open(f"http://127.0.0.1:{ancestor['port']}/")
                return
            for item in blocked:
                if running.relation(root, item) == "covers":
                    print(f"Taking over {item['root']} (pid {item['pid']}).", flush=True)
                    try:
                        running.stop(item)
                    except RuntimeError as exc:
                        raise SystemExit(str(exc)) from None
            blocked = running.conflicts(root)
            if blocked:
                other = blocked[0]
                raise SystemExit(f"Praxis2 already has a Harness for {other['root']} "
                                 f"(pid {other['pid']}, port {other['port']}).")
        server = bind_server(args.port, inspect_root=args.inspect, track_root_tasks=not args.turns)
        engine = None
        with server:
            try:
                try:
                    logger.info("Replaying workspace state before serving requests: %s", args.root)
                    engine = Harness(args.root, model=model, entry_skill=args.entry_skill,
                                     entry_skill_root=args.entry_skill_root, hold=args.hold,
                                     paid_hour_cny=args.paid_hour_cny,
                                     paid_projects=args.paid_project,
                                     projects=args.project,
                                     resume_project_scope=args.resume_project_scope,
                                     quota_status=quota_status, port=server.server_port, _scope_checked=True)
                except ToolError as exc:
                    raise SystemExit(str(exc)) from None
                server.attach_engine(engine)
                entry: dict[str, Any] = engine.entry_skill_info or {}
                if shadowed := entry.get("shadowed"):
                    paths = ", ".join(repr(item["path"]) for item in shadowed)
                    print(f"Entry skill source conflict for {entry['name']}: using {entry['path']!r}; "
                          f"shadowed (different bytes): {paths}", flush=True)
                print(f"Praxis2: http://127.0.0.1:{server.server_port}/ · {engine.root}", flush=True)
                if args.open:
                    webbrowser.open(f"http://127.0.0.1:{server.server_port}/")
                with suppress(KeyboardInterrupt):
                    server.serve_forever()
            finally:
                if engine is not None:
                    engine.close()
        return
    if args.command in {"send", "recover"}:
        if args.file and args.text is not None:
            parser.error("Provide either text or --file.")
        text = args.file.read_text(encoding="utf-8-sig") if args.file else args.text or sys.stdin.read()
        is_send = args.command == "send"
        body = {"path": args.path, "content" if is_send else "summary": text}
        if is_send and (args.supervisor or args.note):
            body["source"] = "supervisor"
        if is_send and args.note:
            body["note"] = True
        if is_send and args.inspect:
            body["inspect"] = True
        if is_send and args.supersede:
            body["supersedes"] = args.supersede
        start = Path(args.path).expanduser()
        reply = client(local_port(args, start if start.is_absolute() else Path.cwd() / start),
                       "input" if is_send else "recover", body=body)
    elif args.command == "routes":
        if args.pin is not None or args.auto:
            reply = client(local_port(args), "routes", body={"path": args.path, "route": args.pin})
        else:
            reply = client(local_port(args), "routes", params={"path": args.path})
    elif args.command in {"stop", "reload-instructions", "set-projects"}:
        root = local_root(args)
        body = {"root": str(root), "drain_seconds": args.drain_seconds}
        if args.command == "set-projects":
            body["projects"] = args.project
        reply = client(local_port(args, root), args.command, body=body, timeout=args.drain_seconds + 10)
    elif args.command == "watch":
        if args.state_file is not None:
            if args.follow_restarts is None or args.path is not None or args.cursor is not None:
                parser.error("--state-file requires --follow-restarts and observes the whole portfolio.")
            observe_portfolio(local_port(args, args.follow_restarts), args.follow_restarts, args.state_file)
            return
        reply = watch_project(local_port(args, args.follow_restarts), path=args.path, cursor=args.cursor,
                              follow_root=args.follow_restarts)
    elif args.command == "wait":
        try:
            seconds = bounded_wait_seconds(args.seconds)
        except ValueError as exc:
            parser.error(str(exc))
        params: dict[str, Any] = {"seconds": seconds}
        if args.path is not None:
            params["path"] = args.path
        if args.details and args.path is not None:
            parser.error("wait --details cannot be combined with --path")
        if not args.details:
            params["view"] = "summary"
        reply = client(local_port(args), "wait", params, timeout=seconds + 5)
    elif args.command == "tail":
        reply = client(local_port(args), "trajectory", {"path": args.path, "limit": args.limit})
        if not args.json:
            for entry in reply["rows"]:
                content = Harness.display_text(entry)
                if entry.get("kind") == "usage":
                    usage = entry["usage"]
                    content = f"{usage['prompt_tokens']} in / {usage['completion_tokens']} out · {usage['cache_hit_tokens']} cached"
                print(f"{entry['time']} {entry['role']} {entry.get('source_relative', entry.get('source', ''))} {content}")
            return
    elif args.command == "stats":
        params = {"path": args.path}
        if args.workspace or args.scheduled:
            params = {"scope": "workspace" if args.workspace else "scheduled"}
        elif args.subtree is not None:
            params = {"scope": "subtree", "path": args.subtree}
        for bound in ("since", "until"):
            if (value := getattr(args, bound)) is not None:
                params[bound] = value
        reply = client(local_port(args), "stats", params)
    else:
        reply = client(local_port(args), args.command, {"path": args.path} if hasattr(args, "path") else None)
    print(json.dumps(reply, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
        sys.stdout.flush()
    except BrokenPipeError:
        # Avoid a second error when Python flushes stdout during shutdown.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        raise SystemExit(1) from None
