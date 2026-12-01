"""Start Praxis2 or control the running local workspace from the terminal."""

import argparse
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.client import IncompleteRead
import json
import logging
import os
from pathlib import Path
import sys
import webbrowser
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from .model import DIRECT_HTTP, setting
from .provider_config import PROVIDERS, provider_routes
from .routed_model import RoutedModel
from .routing import Router
from .migrate import adopt
from .runtime import Harness
from .server import MAX_WAIT_SECONDS, Server, bounded_wait_seconds
from .tools import ToolError, write_atomic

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
    while True:
        if cursor is None:
            request = {**params, "seconds": 0}
            timeout = 10
        else:
            request = {**params, "cursor": cursor, "seconds": MAX_WAIT_SECONDS}
            timeout = MAX_WAIT_SECONDS + 5
        try:
            reply = client(port, "watch", request, timeout=timeout)
        except InstanceUnavailable:
            if root is None:
                raise
        except HTTPResponseError as exc:
            if root is None or exc.status not in (502, 503, 504):
                raise
        else:
            if root is not None and reply.get("workspace") != root:
                raise SystemExit("The watch response did not identify the expected workspace.")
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
        changes = {name: {"scheduled": False} for name in sorted(previous.keys() - current.keys())}
        for name, state in current.items():
            before = previous.get(name)
            delta = {"scheduled": True} if before is None else {}
            before = before or {}
            fields = ("resumed_at_row", "own_delivery_row", "route", "waiting_since_row", "available_at",
                      "paused", "retired", "goal_task_id")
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
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="praxis2")
    parser.add_argument("--port", type=int, default=setting("PORT", 8787, int),
                        help="Local HTTP port. Use 0 with serve to let the OS choose a free port for isolation.")
    parser.add_argument("--version", action="version", version=release_version())
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--provider", choices=PROVIDERS,
                       default=None,
                       help="Select a model service for this run.")
    serve.add_argument("--reasoning-effort", help="Send this effort if the selected protocol supports it.")
    serve.add_argument("--pi-auth-entry", action="append", help="Select a Coding Plan account by its Pi auth.json entry name.")
    serve.add_argument("--root", type=Path, default=Path.cwd())
    serve.add_argument("--open", action="store_true", help="Open the workbench in your browser.")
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
    serve.add_argument("--reserve-cny", type=positive_cny, help="Hold DeepSeek requests at or below this account balance.")
    serve.add_argument("--paid-hour-cny", type=positive_cny,
                       help="Defer new metered requests when known workspace cost reaches this CNY amount in one hour.")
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
    stop.add_argument("--root", type=Path, required=True)
    stop.add_argument("--drain-seconds", type=int, choices=range(301), metavar="0–300", default=0,
                      help="Wait this long for current turns without starting new ones.")
    reload_instructions = sub.add_parser("reload-instructions", help="Reload instruction files on a live instance.")
    reload_instructions.add_argument("--root", type=Path, required=True)
    reload_instructions.add_argument("--drain-seconds", type=int, choices=range(301), metavar="0–300", default=0,
                                     help="Wait this long for current turns before reloading.")
    projects = sub.add_parser("set-projects", help="Replace a running instance's scheduling scope without restarting.")
    projects.add_argument("--root", type=Path, required=True)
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
    args = parser.parse_args(sys.argv[1:] or ["serve", "--open"])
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
            from .settings import build_route, load_settings

            saved_route = None
            saved_settings = {}
            if args.provider is None and not setting("MODEL_PROVIDER", ""):
                saved_settings = load_settings()
                saved_route = build_route(saved_settings)
            args.provider = args.provider or setting("MODEL_PROVIDER", "auto")
            if saved_route is not None and not args.pi_auth_entry and not args.reasoning_effort:
                routes = (saved_route,)
                args.provider = "saved"
            else:
                routes = provider_routes(args.provider, pi_auth_entries=args.pi_auth_entry or (),
                                         effort=args.reasoning_effort, policy=saved_settings)
            model = routes[0].model
            quota_status = None
            if args.provider in {"auto", "chatgpt"}:
                root = args.root.resolve()
                default_state = Path.home() / ".local" / "state" / "praxis2" / "routing.json"
                if args.port == 0 and args.hold:
                    default_state = root / ".praxis2" / "routing-preview.json"
                routing_file = Path(setting("ROUTING_STATE", str(default_state))).expanduser()
                workspace_id = sha256(os.fsencode(root)).hexdigest()
                quota_file = setting("QUOTA_FILE", str(routing_file.with_name("quota.json")))
                routing = RoutedModel(Router(routing_file, routes), workspace_id,
                                      Path(quota_file).expanduser() if quota_file else None)
                if args.provider == "auto":
                    model = routing
                else:
                    quota_status = routing.status
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                            format="%(asctime)s %(levelname)s %(name)s %(message)s")
        if args.open and args.port:
            try:
                existing = client(args.port, "status", timeout=1)
            except (InstanceUnavailable, HTTPResponseError, ValueError):
                pass
            else:
                if (isinstance(existing, dict) and isinstance(existing.get("workspace"), str)
                        and Path(existing["workspace"]).resolve() == args.root.resolve()):
                    webbrowser.open(f"http://127.0.0.1:{args.port}/")
                    return
        try:
            server = Server(("127.0.0.1", args.port), inspect_root=args.inspect, track_root_tasks=not args.turns)
        except OSError as exc:
            raise SystemExit(f"Cannot listen on 127.0.0.1:{args.port} ({exc}). Choose a free --port or use --port 0.") from None
        with server:
            try:
                engine = Harness(args.root, model=model, entry_skill=args.entry_skill,
                                 entry_skill_root=args.entry_skill_root, hold=args.hold,
                                 reserve_cny=args.reserve_cny, paid_hour_cny=args.paid_hour_cny, projects=args.project,
                                 resume_project_scope=args.resume_project_scope, quota_status=quota_status)
            except ToolError as exc:
                raise SystemExit(str(exc)) from None
            try:
                server.attach_engine(engine)
                entry = engine.entry_skill_info or {}
                if shadowed := entry.get("shadowed"):
                    paths = ", ".join(repr(item["path"]) for item in shadowed)
                    print(f"Entry skill source conflict for {entry['name']}: using {entry['path']!r}; "
                          f"shadowed (different bytes): {paths}", flush=True)
                print(f"Praxis2: http://127.0.0.1:{server.server_port}/ · {engine.root}", flush=True)
                try:
                    if args.open:
                        webbrowser.open(f"http://127.0.0.1:{server.server_port}/")
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
            finally:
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
        reply = client(args.port, "input" if is_send else "recover",
                       body=body)
    elif args.command == "routes":
        if args.pin is not None or args.auto:
            reply = client(args.port, "routes", body={"path": args.path, "route": args.pin})
        else:
            reply = client(args.port, "routes", params={"path": args.path})
    elif args.command in {"stop", "reload-instructions", "set-projects"}:
        body = {"root": str(args.root.resolve()), "drain_seconds": args.drain_seconds}
        if args.command == "set-projects":
            body["projects"] = args.project
        reply = client(args.port, args.command, body=body, timeout=args.drain_seconds + 10)
    elif args.command == "watch":
        if args.state_file is not None:
            if args.follow_restarts is None or args.path is not None or args.cursor is not None:
                parser.error("--state-file requires --follow-restarts and observes the whole portfolio.")
            observe_portfolio(args.port, args.follow_restarts, args.state_file)
            return
        reply = watch_project(args.port, path=args.path, cursor=args.cursor, follow_root=args.follow_restarts)
    elif args.command == "wait":
        try:
            seconds = bounded_wait_seconds(args.seconds)
        except ValueError as exc:
            parser.error(str(exc))
        params = {"seconds": seconds}
        if args.path is not None:
            params["path"] = args.path
        if args.details and args.path is not None:
            parser.error("wait --details cannot be combined with --path")
        if not args.details:
            params["view"] = "summary"
        reply = client(args.port, "wait", params, timeout=seconds + 5)
    elif args.command == "tail":
        reply = client(args.port, "trajectory", {"path": args.path, "limit": args.limit})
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
        reply = client(args.port, "stats", params)
    else:
        reply = client(args.port, args.command, {"path": args.path} if hasattr(args, "path") else None)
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
