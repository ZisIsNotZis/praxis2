"""One serial loop and one append-only trajectory for each path."""

from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from itertools import chain
import json
import logging
import os
from pathlib import Path
import posixpath
import random
import re
from reprlib import Repr
from textwrap import shorten
import threading
import time
from copy import deepcopy
from urllib.error import HTTPError

from .metrics import Activity, TimeIndex, UsageIndex, milliseconds
from .model import (RESPONSES_REPLAY, ConcurrencyLimit, CredentialsUnavailable, InsufficientBalance,
                    Model, ModelError, ModelTransportError, context_parts, setting)
from .processes import Processes
from .routed_model import REASONING_ROUTE, RoutedModel, RoutesWaiting
from .tools import (REASONED_TOOLS, REASON_LIMIT, SPECS, Assignment, ToolError, ToolResult, WorkspaceTools,
                    check_tool_arguments, checkpoint_text, default_process_action, inline_image_error,
                    limit_text, write_atomic)
from .trajectory import TURN_BOUNDARIES, Trajectory, TrajectoryReadUnavailable
from .work import COMMANDS, DIRECTORY_CHECK_S, RELEASE, Work, display_time, task_text, timer_started_at


LOG = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent
PACKAGED_RESOURCES = Path(__file__).resolve().parent / "resources"
if PACKAGED_RESOURCES.is_dir():
    ROOT = PACKAGED_RESOURCES
MODEL_FIELDS = {"role", "content", "tool_calls", "tool_call_id", "reasoning_content"}
METHODS = {spec["function"]["name"]: spec["function"]["parameters"] for spec in SPECS}
LEGACY_TOOL_NAMES = {"message": "message_parent"}
INSPECTION_METHODS = {"tree", "read", "grep", "history", "skill", "git"}
INSPECTION_SPECS = [tool for tool in SPECS if tool["function"]["name"] in INSPECTION_METHODS]
READ_ONLY_METHODS = INSPECTION_METHODS | {"git_status", "git_diff", "git_show", "git_blame"}
BALANCE_RESERVE_POLL_S = 30
BALANCE_RETRY_S = 60
CREDENTIALS_RECHECK_S = 3
CONCURRENCY_RECOVERY_S = 120
REFERENCE_MIN_CHARS = 256
PRIVATE_NOTE_INLINE_CHARS = 32_000
SKILL_HINT_CHARS = 240
REPLY_RETRY_EVENTS = frozenset({"empty_reply", "output_limit"})
RECOVERY_VALUE = Repr()
RECOVERY_VALUE.maxstring = 160
RECOVERY_VALUE.maxlist = 4


def is_confirmation_event(entry):
    return (entry["role"] == "user" and entry.get("kind") not in REPLY_RETRY_EVENTS
            and not entry.get("background_process")
            and not (entry.get("kind") == "memory" and entry.get("priority") is None))


def tool_changes_workspace(name, args):
    name = LEGACY_TOOL_NAMES.get(name, name)
    if not isinstance(args, dict) or name not in METHODS:
        return False
    if name == "process":
        return default_process_action(args.get("action"), args.get("argv")) not in ("status", "resources")
    if name == "tasks":
        return args.get("tasks") != []
    if name == "schedule_projects":
        return args.get("projects") is not None
    return name not in READ_ONLY_METHODS


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def row(role, content, **meta):
    return {"role": role, "content": content, "time": timestamp(), **meta}


def directory_key(root, directory):
    relative = directory.relative_to(root).as_posix()
    return "/" if relative == "." else "/" + relative


def acquire_lock(path):
    stream = path.open("a+b")
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        raise RuntimeError(f"Praxis2 lock is already held: {path}") from None
    return stream


def readable_args(call):
    function = call.get("function") or {}
    return f"{function.get('name', '?')}({function.get('arguments', '{}')})"


def recovery_call(name, args):
    parameters = ", ".join(f"{key}={RECOVERY_VALUE.repr(value)}"
                           for key, value in args.items() if key != "reason")
    return limit_text(f"{name}({parameters})", 0, 500, hint="Check the affected paths and operations.")


def unique_tool_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ToolError(f"Duplicate JSON field {json.dumps(key, ensure_ascii=False)}. Supply it once.")
        fields[key] = value
    return fields


def recover_process_options(args, directory):
    """Normalize provider spawn options without changing the command or directory."""
    if default_process_action(args.get("action"), args.get("argv")) != "spawn":
        return args
    if "timeout_spec" in args:
        if "soft_timeout_s" in args:
            raise ToolError("Supply the reminder interval once, using soft_timeout_s.")
        seconds = args["timeout_spec"]
        if type(seconds) is not int or seconds < 0:
            raise ToolError("Use soft_timeout_s with nonnegative integer seconds. The process keeps running.")
        # This provider spelling is observed on the wire, never part of the tool schema.
        args = {**args, "soft_timeout_s": seconds}
        del args["timeout_spec"]
    name = args.get("name")
    if not isinstance(name, str):
        return args
    # A provider can quote the name and its JSON fields as a single string,
    # sometimes duplicating the delimiter before the first key.
    match = re.match(r'^([\w.-]+)"\s*,\s*(?:"\s*,\s*"\s*,\s*)?(?=")', name)
    if match is None:
        return args
    try:
        options = json.loads("{" + name[match.end():], object_pairs_hook=unique_tool_fields)
    except (json.JSONDecodeError, ToolError):
        return args
    if options.keys() - {"path", "reason", "wait_for_event", "output_chars"} or options.keys() & args.keys():
        return args
    if options.get("path", args.get("path")) not in (None, ".", str(directory)):
        return args
    if "path" in options:
        options["path"] = "."
    return {**args, "name": match[1], **options}


@dataclass
class Agent:
    path: str
    directory: Path
    parent: str | None
    rows: Trajectory = field(init=False)
    pending: list = field(default_factory=list)
    due: float | None = None
    grace_due: float | None = None
    grace_started_ms: int | None = None
    queued_started_ms: int | None = None
    storage_retry_at: float = 0.0
    active: bool = False
    turn_started_ms: int | None = None
    paused: bool = False
    requires_tool_review: bool = False
    summary: str | None = None
    summary_version: int | None = None
    summary_time: str | None = None
    binding_index: int | None = None
    last_assistant: dict | None = None
    inspect_assignment: bool = False
    assignment_index: int = -1
    parent_rung: bool = False
    parent_rung_at_compact: bool = False
    usage: dict | None = None
    last_request: list | None = None
    input_through: int = 0
    last_turn_row: int | None = None
    capacity_wait: tuple[int, float | None] | None = None
    capacity_resumed: int | None = None
    last_model_route: str | None = None
    last_delivery_row: int | None = None
    own_delivery_row: int | None = None
    project_completion_commit: str | None = None
    work_outcome: str | None = None
    orphan_wake: tuple[int, float, int] | None = None
    last_agent_message_row: int | None = None
    faults: int = 0
    transport_faults: int = 0
    transport_retry_at: float = 0.0
    short_retry: bool = False
    forced: str | None = None
    stop_confirmation: str | None = None
    confirmation_row: int | None = None
    superseded_confirmations: set[int] = field(default_factory=set)
    work_receipts: set = field(default_factory=set)
    task_rows: dict[int, int] = field(default_factory=dict)
    supervisor_task_ids: set[int] = field(default_factory=set)
    memory_release_version: int = 0
    context_bands: set = field(default_factory=set)
    skills: dict = field(default_factory=dict)
    skill_descriptions: str = ""
    loaded_skills: set = field(default_factory=set)
    instruction_sources: list = field(default_factory=list)
    process_logs: set = field(default_factory=set)
    last_running_log_read: tuple | None = None
    feedback: list = field(default_factory=list)
    known_visible: set = field(default_factory=set)
    memory_updates: list = field(default_factory=list)
    update_boundaries: set = field(default_factory=set)
    activity: Activity = field(default_factory=Activity)
    usage_index: UsageIndex = field(default_factory=UsageIndex)
    work_index: TimeIndex = field(default_factory=TimeIndex)
    active_index: TimeIndex = field(default_factory=TimeIndex)

    def __post_init__(self):
        self.rows = Trajectory(self.log_file)

    def replay_trajectory(self):
        for index, entry in enumerate(self.rows.replay()):
            self.index_row(index, entry)
            if entry.get("usage") and entry.get("kind") != "unavailable_reply":
                self.usage = entry["usage"]
        return self

    @property
    def log_file(self):
        return self.directory / ".praxis2" / "trajectory.jsonl"

    @property
    def wake_at(self):
        deadline = self.grace_due if self.grace_due is not None else self.due
        return None if deadline is None else max(deadline, self.storage_retry_at, self.transport_retry_at)

    def is_parent_ring(self, entry):
        return (self.parent is not None and entry["role"] == "tool" and entry.get("name") == "ring"
                and entry["content"] == f"Wake scheduled for {self.parent}.")

    def index_row(self, index, entry):
        self.activity.record(self.path, entry)
        kind = entry.get("kind")
        if kind == "context_binding":
            self.binding_index = index
        if snapshot := entry.get("snapshot"):
            self.known_visible = {member["path"] for member in snapshot.get("agents", [])}
        if kind == "visibility":
            self.known_visible = set(entry["visible_paths"])
        if "work_id" in entry:
            self.work_receipts.add(entry["work_id"])
        if kind in {"input", "task_assignment"} and type(task_id := entry.get("task_id")) is int:
            self.task_rows[task_id] = index
            self.work_outcome = "open"
            self.orphan_wake = None
            if kind == "input" and entry.get("source") == "supervisor":
                self.supervisor_task_ids.add(task_id)
        elif kind in {"task_delivery", "task_withdrawn"}:
            if kind == "task_delivery":
                self.last_delivery_row = index
            for task_id in entry.get("task_ids", ()):
                self.task_rows[task_id] = index
        if kind == "agent_message":
            self.last_agent_message_row = index
        if kind == "work_resume":
            self.orphan_wake = (index, entry["retry_at"], entry["attempt"])
        if kind == "work_withdrawn":
            self.work_outcome = "withdrawn"
        elif kind == "work_release" and self.work_outcome != "delivered":
            self.work_outcome = "closed"
        if (delivery := entry.get("delivery")) and entry["role"] == "compact":
            self.last_delivery_row = index
            self.own_delivery_row = index
            if isinstance(delivery, dict) and (commit := delivery.get("completion_commit")):
                self.project_completion_commit = commit
            if not isinstance(delivery, dict) or not delivery.get("partial"):
                self.work_outcome = "delivered"
        if entry.get("model_capacity_wait") or entry.get("route_wait"):
            deadline = entry.get("capacity_available_at")
            if self.capacity_wait is None or self.capacity_wait[1] != deadline:
                self.capacity_wait = (index, deadline)
        elif kind == "usage" and self.capacity_wait is not None:
            self.capacity_wait = None
            self.capacity_resumed = index
        if kind == "usage" and (route := (entry.get("usage") or {}).get("route")):
            self.last_model_route = route
        if kind in TURN_BOUNDARIES:
            self.last_turn_row = index
            if kind != "tools_started":
                through = entry.get("input_through", (entry.get("usage") or {}).get("input_through"))
                if type(through) is int:
                    self.input_through = through
                    self.update_boundaries.add(through)
                    if kind == "usage" and self.confirmation_row is not None and self.confirmation_row < through:
                        self.confirmation_row = None
        if entry.get("priority") == "high":
            self.update_boundaries.add(index + 1)
        if kind == "memory" and not entry.get("covered_by_compact"):
            self.memory_updates.append((index, entry.get("source")))
        if kind == "work_confirm":
            self.confirmation_row = index
        elif kind == "work_confirmation_invalid":
            if (self.confirmation_row is not None
                    and self.confirmation_row >= entry.get("confirmation_input_through", index)):
                self.superseded_confirmations.add(self.confirmation_row)
            self.confirmation_row = None
        if kind in {"input", "task_assignment"} or (kind == "ring" and entry.get("source") == self.parent):
            self.inspect_assignment = entry.get("inspect", False)
            self.assignment_index = index
            self.parent_rung = False
        if entry["role"] == "compact":
            self.summary, self.summary_version = entry["content"], index + 1
            self.summary_time = entry["time"]
            self.memory_updates.clear()
            self.update_boundaries.clear()
            self.confirmation_row = None
            self.superseded_confirmations.clear()
            if entry.get("released_memories"):
                self.memory_release_version = index + 1
            self.parent_rung_at_compact = self.parent_rung
            self.context_bands.clear()
            self.loaded_skills.clear()
        elif kind in {"context_focused", "context_economic", "context_degrade", "context_soft", "context_hard", "context_target"}:
            self.context_bands.add(kind)
        if self.is_parent_ring(entry) or (self.parent is not None and kind == "dispatch"
                and entry.get("source") == "supervisor"
                and f"Wake scheduled for {self.parent}." in entry["content"].splitlines()):
            self.parent_rung = True
        if entry["role"] == "assistant" and isinstance(entry.get("content"), str) and entry["content"].strip():
            self.last_assistant = entry
        skill = entry.get("loaded_skill")
        if (entry["role"] == "tool" and entry.get("name") == "skill"
                and isinstance(content := entry.get("content"), str)):
            if content.rsplit("\n", 1)[-1].startswith("[truncated by character budget."):
                skill = None
            elif not skill:
                # Older successful receipts stored the name only in their first line.
                match = re.match(r"Loaded skill: ([a-zA-Z0-9_][a-zA-Z0-9_-]*) \(", content)
                skill = match[1] if match else None
        if skill:
            self.loaded_skills.add(skill)
        if log := entry.get("log_path"):
            self.process_logs.add(Path(log))
        if feedback := entry.get("feedback"):
            self.feedback.append((index, {**feedback, "time": entry["time"]}))

    def superseded_updates(self, start):
        if len(self.memory_updates) < 2:
            return set()
        # A later update cannot suppress a version already sent to the model.
        boundaries = sorted(self.update_boundaries)
        latest = {}
        skipped = set()
        for index, source in self.memory_updates:
            if index >= start:
                key = (source, bisect_right(boundaries, index))
                if key in latest:
                    skipped.add(latest[key])
                latest[key] = index
        return skipped

    def resume(self):
        self.paused = False
        self.requires_tool_review = False
        self.faults = 0
        self.short_retry = False

    def is_process_log(self, path):
        internal = self.log_file.parent
        if not path.is_relative_to(internal) or path.suffix != ".txt" or not path.is_file():
            return False
        parts = path.relative_to(internal).parts
        return parts[0] == "process" or (len(parts) >= 4 and parts[0] == "sessions" and parts[2] == "process")

    def is_readable_record(self, path):
        if path in self.process_logs:
            return True
        inbox = self.log_file.parent / "inbox"
        return self.is_process_log(path) or (path.is_relative_to(inbox)
                and len(path.relative_to(inbox).parts) == 2 and path.is_file())


class Harness:
    def __init__(self, root, model=None, *, entry_skill=None, entry_skill_root=False, hold=False,
                 reserve_cny=None, paid_hour_cny=None, projects=(), resume_project_scope=False, quota_status=None):
        if entry_skill_root and not entry_skill:
            raise ValueError("entry_skill_root requires an entry_skill name.")
        self.root = Path(root).resolve(strict=True)
        self.internal = self.root / ".praxis2"
        self.project_scope_state = self.internal / "project-scope.json" if resume_project_scope else None
        self.require_project_completion_marker = bool(setting("REQUIRE_PROJECT_COMPLETION_MARKER", 0, int))
        self.locks = {}
        self.model = model or Model()
        self.quota_status = quota_status
        self.provider = getattr(self.model, "provider", None) or (
            "chatgpt" if getattr(self.model, "chatgpt", False) else "deepseek"
        )
        if reserve_cny is not None and not getattr(self.model, "official", False):
            raise ToolError("A balance reserve requires the official DeepSeek endpoint.")
        self.reserve_cny = reserve_cny
        self.paid_hour_nano = int(paid_hour_cny * 1_000_000_000) if paid_hour_cny is not None else None
        if self.paid_hour_nano is not None:
            if not isinstance(self.model, RoutedModel) or self.paid_hour_nano <= 0:
                raise ToolError("A paid hourly threshold needs automatic routing and a positive CNY amount.")
            self.model.paid_retry_at = self.paid_spending_retry
        self.balance = {}
        self.balance_due = 0
        self.balance_lock = threading.Lock()
        self.balance_hold = "checking" if reserve_cny is not None else None
        self.balance_retry_at = None
        self.balance_probe = None
        self.credentials_hold = None
        self.prompt = (ROOT / "AGENTS.md").read_text(encoding="utf-8-sig").strip()
        self.entry_skill = None
        self.entry_skill_info = None
        self.resources = {}
        self.skill_metadata = {}
        self.high_delay = setting("WAKE_HIGH_DELAY_S", 1, float)
        self.low_delay = setting("WAKE_NORMAL_DELAY_S", 600, float)
        self.retry_delay = setting("MODEL_RETRY_DELAY_S", 60, float)
        self.soft = setting("COMPACT_FOCUSED_RATIO", .38, float)
        self.focused_tokens = setting("COMPACT_FOCUSED_TOKENS", 64_000, int)
        self.economic = setting("COMPACT_ECONOMIC_RATIO", .50, float)
        self.economic_tokens = setting("COMPACT_ECONOMIC_TOKENS", 192_000, int)
        self.hard = setting("COMPACT_DEGRADE_RATIO", .80, float)
        self.extreme = setting("COMPACT_EXTREME_RATIO", .95, float)
        self.up_depth = setting("MEMORY_UP_DEPTH", 1, int)
        self.down_depth = setting("MEMORY_DOWN_DEPTH", 1, int)
        self.index_idle_memory = bool(setting("MEMORY_INDEX_IDLE", 0, int))
        self.max_result_chars = setting("TURN_MAX_RESULT_CHARS", 36_000, int)
        if not (0 <= self.high_delay <= self.low_delay and 0 < self.soft < self.economic < self.hard < self.extreme < 1):
            raise ValueError("Invalid wake delays or compact thresholds.")
        if self.max_result_chars < 1 or min(self.up_depth, self.down_depth) < 0:
            raise ValueError("Tool result budget must be positive and memory depths cannot be negative.")
        self.changed = threading.Condition(threading.RLock())
        self.stop_event = threading.Event()
        self.hold = hold
        self.draining = False
        self.draining_to = None
        self.turn_limit = setting("MAX_CONCURRENT_TURNS", 32, int)
        self.provider_turn_limit = self.turn_limit
        self.concurrency_probe_at = None
        self.concurrency_resume_at = 0
        self.workers = ThreadPoolExecutor(max_workers=self.turn_limit, thread_name_prefix="praxis2-turn")
        self.scheduler = threading.Thread(target=self.run_scheduler, daemon=True, name="praxis2-scheduler")
        self.agents = {}
        self.agents_by_directory = {}
        self.children_by_parent = {}
        self._image_checks = {}
        self.processes = Processes(self)
        self.revision = 0
        try:
            with self.changed:
                self.take_directory_lock(self.root)
                self.scheduling_projects = self._project_scope(self.restore_project_scope(projects))
                self.work = Work(self)
                self.load_agents(entry_skill=entry_skill, entry_skill_root=entry_skill_root)
                self.work.recover_deliveries()
                self.processes.restore()
                self.processes.migrate_retained()
                self.work.check_assignment_directories()
                for agent in self.agents.values():
                    if self.work.retired(agent.path) or self.work.assignment_directory_unavailable(agent.path):
                        continue
                    self.bind_context(agent)
                    self.restore_wake(agent)
                self.work.deliver()
                self.work.start()
                self.scheduler.start()
                if reserve_cny is not None and not hold:
                    threading.Thread(target=self.watch_balance, daemon=True, name="praxis2-balance").start()
        except BaseException:
            self.close()
            raise

    def take_directory_lock(self, directory):
        internal = directory / ".praxis2"
        if next(internal.glob("sessions/*/trajectory.jsonl"), None) is not None:
            raise RuntimeError(f"Found separate legacy trajectories in {internal / 'sessions'}. "
                               "Adopt the current memory offline before opening this directory.")
        internal.mkdir(parents=True, exist_ok=True)
        try:
            with (internal / ".gitignore").open("x", encoding="utf-8") as ignore:
                ignore.write("# Local Praxis2 state\n*\n")
        except FileExistsError:
            pass
        try:
            self.locks[directory] = acquire_lock(internal / "harness.lock")
        except RuntimeError:
            raise RuntimeError(f"Praxis2 already has this directory open: {directory}") from None

    @property
    def non_probe_hold_reason(self):
        if self.hold:
            return "manual"
        return "credentials_unavailable" if self.credentials_hold else self.balance_hold

    def paid_spending_retry(self):
        with self.changed:
            retry_ms = self.agents["/"].usage_index.spending_retry_ms(
                time.time_ns() // 1_000_000, 3_600_000, self.paid_hour_nano)
        return retry_ms / 1000 if retry_ms is not None else None

    @property
    def hold_reason(self):
        reason = self.non_probe_hold_reason
        if reason or self.balance_retry_at is None:
            return reason
        return "chatgpt_usage_limit" if getattr(self.model, "chatgpt", False) else "balance_insufficient"

    def interrupt_pending_grace(self):
        if self.hold_reason is not None:
            return
        when = timestamp()
        end = milliseconds(when)
        for agent in self.agents.values():
            if (start := agent.grace_started_ms) is None:
                continue
            agent.grace_started_ms = None
            agent.queued_started_ms = end
            if start < end:
                try:
                    self.record_metadata(agent, "grace_interrupted", when, run_started_ms=start)
                except FileNotFoundError:
                    pass  # An externally moved directory no longer has a writable trajectory.
                except OSError:
                    LOG.exception("Could not save the interrupted grace interval for %s", agent.directory)

    def account_balance(self, path="/"):
        chatgpt_usage_url = "https://chatgpt.com/settings/usage"
        if isinstance(self.model, RoutedModel):
            status = self.model.status(path)
            if any(getattr(route.model, "chatgpt", False) for route in self.model.router.routes.values()):
                status["usage_url"] = chatgpt_usage_url
            for route in status["routes"]:
                model = self.model.router.routes[route["label"]].model
                if getattr(model, "official", False):
                    route["balance"] = self.deepseek_balance(model)
                    break
            return {"supported": True, "provider": "auto", **status}
        if getattr(self.model, "chatgpt", False):
            routes = self.quota_status(path)["routes"] if self.quota_status else ()
            weekly = next((window for route in routes for window in route["windows"]
                           if window["name"] == "weekly"), None)
            remaining = weekly["remaining_percent"] if weekly and (weekly["fresh"] or weekly["exhausted"]) else None
            return {"supported": True, "provider": "chatgpt",
                    "usage_limited": self.balance_retry_at is not None,
                    "remaining_percent": remaining, "usage_url": chatgpt_usage_url,
                    **({"weekly": weekly} if weekly is not None else {})}
        if not getattr(self.model, "official", False):
            return {"supported": False}
        return {"supported": True, **self.deepseek_balance(self.model)}

    def deepseek_balance(self, model):
        with self.balance_lock:
            if time.monotonic() >= self.balance_due:
                try:
                    self.balance = {**model.account_balance(), "checked_at": time.time(), "stale": False}
                except CredentialsUnavailable:
                    self.balance = {**self.balance, "stale": True, "error": "credentials_unavailable"}
                except HTTPError as exc:
                    error = "credentials_rejected" if exc.code in (401, 403) else "query_failed"
                    self.balance = {**self.balance, "stale": True, "error": error}
                except (OSError, ValueError, KeyError, TypeError, ModelError):
                    self.balance = {**self.balance, "stale": True, "error": "query_failed"}
                self.balance_due = time.monotonic() + (BALANCE_RESERVE_POLL_S if self.reserve_cny is not None else 60)
            return self.balance.copy()

    def select_route(self, agent, label):
        if not isinstance(self.model, RoutedModel):
            raise ToolError("Start Praxis2 in automatic provider mode to select a route.")
        status = self.model.choose(agent.path, label)
        project = self.model.project(agent.path)
        for peer in self.agents.values():
            if self.model.project(peer.path) == project and peer.transport_faults:
                peer.transport_retry_at = 0.0
        self.revision += 1
        self.changed.notify_all()
        return status

    def watch_balance(self):
        while not self.stop_event.is_set():
            balance = self.account_balance()
            reason = "balance_unavailable"
            if not balance.get("stale") and balance.get("available") is False:
                reason = "balance_insufficient"
            elif not balance.get("stale") and balance.get("available") is True:
                try:
                    cny = next((Decimal(str(item["total_balance"])) for item in balance["balances"]
                                if item["currency"] == "CNY"), None)
                    if cny is not None and cny.is_finite():
                        reason = "balance_reserve" if cny <= self.reserve_cny else None
                except (InvalidOperation, KeyError, TypeError):
                    pass
            with self.changed:
                if self.balance_hold != reason:
                    if reason is not None:
                        self.interrupt_pending_grace()
                    self.balance_hold = reason
                    self.revision += 1
                    self.changed.notify_all()
            self.stop_event.wait(max(0, self.balance_due - time.monotonic()))

    def close(self):
        with self.changed:
            self.stop_event.set()
            self.changed.notify_all()
        if self.scheduler.is_alive():
            self.scheduler.join(timeout=.2)
        self.workers.shutdown(wait=False)
        if self.processes.thread is not None:
            self.processes.thread.join(timeout=.5)
        if (work := getattr(self, "work", None)) and work.thread and work.thread is not threading.current_thread():
            work.thread.join(timeout=.2)
        with self.changed:
            self.release_locks_when_stopped()

    def release_locks_when_stopped(self):
        if self.stop_event.is_set() and not any(agent.active for agent in self.agents.values()):
            if self.locks and (work := getattr(self, "work", None)):
                work.store.close()
            for stream in self.locks.values():
                stream.close()
            self.locks.clear()

    def _wait_for_turn_boundary(self, root, seconds, *, projects=None):
        """Called with changed held through the caller's boundary operation."""
        if not isinstance(root, str) or Path(root).resolve() != self.root:
            raise ToolError("The expected workspace root does not match this instance.")
        if type(seconds) is not int or not 0 <= seconds <= 300:
            raise ToolError("Drain time must be between 0 and 300 seconds.")
        if self.draining or self.draining_to is not None:
            raise ToolError("Praxis2 is already waiting for current turns to finish.")

        def ready():
            return not any(
                agent.active and (projects is None or not self.project_selected(agent.path, projects))
                for agent in self.agents.values()
            )

        if seconds and not ready():
            self.draining = projects is None
            self.draining_to = projects
            self.changed.notify_all()
            try:
                if not self.changed.wait_for(ready, timeout=seconds):
                    raise ToolError("Timed out waiting for current turns. Work has resumed.")
            finally:
                self.draining = False
                self.draining_to = None
                self.changed.notify_all()
        if not ready():
            raise ToolError("An Agent is still running. Wait for the current turn to finish.")

    def stop_when_idle(self, root, seconds=0):
        with self.changed:
            self._wait_for_turn_boundary(root, seconds)
            self.stop_event.set()
            self.changed.notify_all()

    def _project_scope(self, projects):
        selected = set()
        for path in projects:
            if not isinstance(path, str) or not path:
                raise ToolError("Project paths must be nonempty strings.")
            if path == ".":
                selected.add("/")
                continue
            directory = (self.root / path).resolve()
            if directory == self.root or not directory.is_relative_to(self.root) or not directory.is_dir():
                raise ToolError(f"Select a project directory inside the workspace: {path}")
            selected.add(directory_key(self.root, directory))
        return frozenset(selected)

    def restore_project_scope(self, fallback):
        if self.project_scope_state is None:
            return fallback
        try:
            projects = json.loads(self.project_scope_state.read_bytes())
        except FileNotFoundError:
            return fallback
        except (OSError, ValueError) as exc:
            raise ToolError(f"Cannot read saved project scope: {exc}") from None
        if not isinstance(projects, list) or not projects:
            raise ToolError("Saved project scope must list at least one project.")
        return projects

    def set_scheduling_projects(self, root, projects, seconds=0):
        if not isinstance(projects, list) or not projects:
            raise ToolError("Provide at least one project path to schedule.")
        with self.changed:
            selected = self._project_scope(projects)
            self._wait_for_turn_boundary(root, seconds, projects=selected)
            paths = sorted(path.lstrip("/") or "." for path in selected)
            if self.project_scope_state is not None:
                try:
                    write_atomic(self.project_scope_state, (json.dumps(paths, ensure_ascii=False) + "\n").encode("utf-8"))
                except OSError as exc:
                    raise ToolError(f"Cannot save project scope: {exc}") from None
            if self.scheduling_projects != selected:
                self.scheduling_projects = selected
                for agent in self.agents.values():
                    self.update_trajectory_cache(agent)
                self.revision += 1
                self.changed.notify_all()
            return paths

    def schedule_projects(self, agent, projects, reason):
        if agent.path != "/" or self.project_scope_state is None:
            raise ToolError("Only the workspace root can manage a persistent project schedule.")
        with self.changed:
            registered = {member.path[1:]: member for member in self.agents.values()
                          if member.path != "/" and member.path.count("/") == 1
                          and not self.work.retired(member.path)}
            if projects is not None:
                if (not isinstance(projects, list)
                        or any(not isinstance(path, str) or path not in registered for path in projects)):
                    raise ToolError("Choose registered top-level projects from schedule_projects().")
                if not reason:
                    raise ToolError("Give the reason for changing project scope.")
                selected = self.set_scheduling_projects(str(self.root), [".", *projects], seconds=30)
                result = {"scheduled": selected, "reason": reason}
                without_assignments = []
                for name in selected:
                    if name == ".":
                        continue
                    state = self.work.states.get("/" + name)
                    if state is None or not state.tasks:
                        without_assignments.append(name)
                if without_assignments:
                    result["no_open_assignments"] = without_assignments
                    result["next_step"] = "For unfinished projects in no_open_assignments, assign the remaining outcome. Scheduling only changes where existing work may run."
                return result

            states = self.agent_states()
            cutoff = time.time_ns() // 1_000_000 - 1_800_000
            result = []
            for name, member in sorted(registered.items()):
                recent = member.usage_index.split(cutoff)[1]
                result.append({"path": name, "scheduled": self.in_scheduling_scope(member.path),
                               "status": states[member.path]["status"],
                               "latest_delivery": member.own_delivery_row,
                               "known_cny": round(recent["cost_nano"] / 1_000_000_000, 6),
                               "priced": recent["priced"], "receipts": recent["requests"]})
        summary = {"window_minutes": 30, "projects": result}
        if isinstance(self.model, RoutedModel):
            try:
                status = self.model.status(agent.path)
            except (OSError, ValueError):
                summary["routing"] = {"state": "unavailable"}
            else:
                summary["routing"] = {
                    "next_route": status["next_route"],
                    "routes": [
                        {"label": route["label"], "eligible": route["eligible"],
                         "available_at": route["available_at"],
                         "windows": [{key: window.get(key) for key in ("name", "remaining_percent", "fresh")}
                                     for window in route["windows"]]}
                        for route in status["routes"]
                    ],
                }
        return summary

    def instruction_resources(self, directory):
        hierarchy = [directory, *(p for p in directory.parents if p.is_relative_to(self.root))]
        return [*(p / ".agents" for p in hierarchy), Path.home() / ".agents", ROOT]

    def reload_instructions(self, root, seconds=0):
        with self.changed:
            self._wait_for_turn_boundary(root, seconds)
            # Read every source before publishing changes to any agent.
            instructions = {}
            for resource in self.resources:
                path = resource / "AGENTS.md"
                try:
                    instructions[resource] = path.read_text(encoding="utf-8-sig").strip()
                except FileNotFoundError:
                    if resource == ROOT:
                        raise ToolError(f"Harness instructions are missing: {path}") from None
                    instructions[resource] = ""
                except (OSError, UnicodeError) as exc:
                    raise ToolError(f"Cannot reload instructions from {path}: {exc}") from None
            count = sum(instructions[resource] != stored[1] for resource, stored in self.resources.items())
            if count:
                self.prompt = instructions[ROOT]
                self.resources = {resource: (skills, instructions[resource])
                                  for resource, (skills, _) in self.resources.items()}
                for agent in self.agents.values():
                    agent.instruction_sources = [(resource / "AGENTS.md", instructions[resource])
                                                 for resource in self.instruction_resources(agent.directory)
                                                 if instructions[resource]]
                self.revision += 1
                self.changed.notify_all()
            return count

    def prepare_agent(self, path, directory, parent, *, entry_skill=None, entry_skill_root=False):
        agent = Agent(path, directory, parent)
        self.update_trajectory_cache(agent)
        resources = self.instruction_resources(directory)
        for resource in resources:
            if resource not in self.resources:
                instruction = resource / "AGENTS.md"
                self.resources[resource] = (
                    {source.parent.name: source for source in sorted((resource / "skills").glob("*/SKILL.md"))
                     if re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", source.parent.name)},
                    self.prompt if resource == ROOT else
                    (instruction.read_text(encoding="utf-8-sig").strip() if instruction.is_file() else ""),
                )
            skills, instructions = self.resources[resource]
            for name, source in skills.items():
                agent.skills.setdefault(name, source)
            if instructions:
                agent.instruction_sources.append((resource / "AGENTS.md", instructions))
        local_skills = WorkspaceTools.local_skill(directory)
        for name, source in local_skills.items():
            agent.skills.setdefault(name, source)
        if entry_skill:
            self.bind_entry_skill(agent, entry_skill, entry_skill_root, local_skills, resources)
        descriptions = []
        for name, path in sorted(agent.skills.items()):
            if path not in self.skill_metadata:
                self.skill_metadata[path] = WorkspaceTools.skill_metadata(path)
            description = self.skill_metadata[path].get("description")
            detail = " ".join(description.split()) if isinstance(description, str) else ""
            if len(detail) > SKILL_HINT_CHARS:
                room = SKILL_HINT_CHARS - 1
                detail = (shorten(detail, width=room, placeholder="") or detail[:room]) + "…"
            descriptions.append(f"- {name}: {detail}" if detail else f"- {name}")
        agent.skill_descriptions = "\n".join(descriptions)
        return agent

    @staticmethod
    def directory_topology(root):
        pending = [(root, None)]
        legacy = {}
        for directory, parent in pending:
            yield directory, parent
            internal = directory / ".praxis2"
            local = internal / "children.json"
            if local.exists():
                names = json.loads(local.read_bytes())
                if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
                    raise ToolError(f"Invalid Agent child list: {local}")
            else:
                registry = internal / "agents.json"
                if registry.exists():
                    known = json.loads(registry.read_bytes())
                    if not isinstance(known, dict) or known.get("/", False) is not None:
                        raise ToolError(f"Invalid Agent registry: {registry}")
                    for child, previous_parent in known.items():
                        if previous_parent is not None:
                            if not isinstance(previous_parent, str) or not child.startswith("/") or not previous_parent.startswith("/"):
                                raise ToolError(f"Invalid Agent registry: {registry}")
                            owner = directory / previous_parent.lstrip("/")
                            location = directory / child.lstrip("/")
                            if location != owner and location.is_relative_to(owner):
                                legacy.setdefault(owner, set()).add(location.relative_to(owner).as_posix())
                names = sorted(legacy.get(directory, ()))
            for name in dict.fromkeys(names):
                child = (directory / name).resolve()
                if not child.is_dir():
                    continue
                if (child == directory or not child.is_relative_to(directory)
                        or child.relative_to(directory).as_posix() != name
                        or any(part.casefold() in {".git", ".praxis2"} for part in child.relative_to(directory).parts)):
                    raise ToolError(f"Invalid Agent child path {name!r} in {internal}.")
                pending.append((child, directory))

    def bind_entry_skill(self, agent, name, require_root, local_skills, resources):
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", name):
            raise ToolError("Use a skill name, not a path.")
        source = (local_skills if require_root else agent.skills).get(name)
        if source is None:
            detail = f" (expected {agent.directory / 'SKILL.md'} to declare name: {name})" if require_root else ""
            raise ToolError(f"Skill not found: {name}{detail}")

        try:
            raw = source.read_bytes()
        except OSError as exc:
            raise ToolError(f"Cannot read entry skill source {source}: {exc.strerror}") from exc
        try:
            skill = raw.decode("utf-8" if require_root else "utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ToolError(f"Entry skill source is not UTF-8: {source}") from exc
        if not require_root:
            # Preserve the historical named-mode text and its status fingerprint.
            skill = skill.replace("\r\n", "\n").replace("\r", "\n")
        info = {"name": name, "path": str(source), "sha256": sha256(skill.encode("utf-8")).hexdigest()}
        candidates = dict.fromkeys([*(self.resources[resource][0].get(name) for resource in resources),
                                    local_skills.get(name)])
        shadowed = []
        for candidate in candidates:
            if candidate is not None and candidate != source:
                try:
                    other = candidate.read_bytes()
                except OSError:
                    continue
                if other != raw:
                    shadowed.append({"path": str(candidate), "sha256": sha256(other).hexdigest()})
        if shadowed:
            info["shadowed"] = shadowed
        agent.skills[name] = source
        self.entry_skill_info = info
        self.entry_skill = f"Skill selected by the user: {name}\n\n{skill}"

    def load_agents(self, *, entry_skill=None, entry_skill_root=False):
        for directory, parent_directory in self.directory_topology(self.root):
            path = directory_key(self.root, directory)
            parent = directory_key(self.root, parent_directory) if parent_directory else None
            if path in self.agents:
                raise ToolError(f"Duplicate Agent directory: {directory}")
            if (self.work.open_directory_assignment(path) is not None
                    and self.work.directory_is_missing(directory / ".praxis2") is True):
                # The durable assignment survives, but its former trajectory cannot be reconstructed here.
                continue
            if path != "/" and not self.work.retired(path):
                self.take_directory_lock(directory)
            self.agents[path] = self.prepare_agent(path, directory, parent,
                                                   entry_skill=entry_skill if path == "/" else None,
                                                   entry_skill_root=entry_skill_root)
        # Each trajectory is locked and independent until recovery builds the shared indexes.
        # Overlap disk reads while retaining parent-first memory restoration.
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="praxis2-replay") as readers:
            for agent in readers.map(Agent.replay_trajectory, self.agents.values()):
                self.work.load_memory(agent)
        self.restore_activity()
        self.save_agents()

    def save_agents(self):
        children_by_parent = {}
        for agent in self.agents.values():
            children_by_parent.setdefault(agent.parent, []).append(agent)
        agents = {path: agent for path, agent in self.agents.items() if agent.directory.is_dir()}
        registry = {path: agent.parent for path, agent in agents.items()}
        mounts = [record for agent in agents.values() if (record := self.work.mount_record(agent)) is not None]
        children = {path: [] for path in agents}
        for agent in agents.values():
            if agent.parent is not None:
                parent = agents[agent.parent]
                children[parent.path].append(agent.directory.relative_to(parent.directory).as_posix())
        for agent in reversed(agents.values()):
            path = agent.log_file.parent / "children.json"
            data = json.dumps(sorted(children[agent.path]), ensure_ascii=False).encode()
            if not path.exists() or path.read_bytes() != data:
                write_atomic(path, data)
        for path, data in mounts:
            write_atomic(path, data)
        write_atomic(self.internal / "agents.json", json.dumps(registry, ensure_ascii=False, indent=2).encode())
        self.children_by_parent = children_by_parent
        self.agents_by_directory = {agent.directory: agent for agent in self.agents.values()}

    def lookup(self, path):
        with self.changed:
            try:
                agent = self.agents[path]
            except (KeyError, TypeError):
                raise ToolError(f"No Agent at {path}.") from None
            if not agent.directory.is_dir():
                raise ToolError(f"No Agent directory at {path}.")
            return agent

    def present_agent_paths(self, below=None):
        with self.changed:
            if below is None:
                agents = tuple(self.agents.values())
            else:
                agents = list(self.children_by_parent.get(below.path, ()))
                for child in agents:
                    agents.extend(self.children_by_parent.get(child.path, ()))
        return frozenset(agent.path for agent in agents if self.work.directory_is_missing(agent.directory) is not True)

    def workspace_agent(self, path):
        """Resolve a public workspace-relative or absolute directory to an Agent."""
        if path == "/" and (not Path(path).is_absolute() or self.root != Path(path)):
            raise ToolError('Use "." for the workspace root, or pass a path from /api/status.')
        return self.lookup(self.resolve_agent_path(self.agents["/"], path))

    def release_retired_lock(self, agent):
        if agent.directory in {self.root, self.work.anchor}:
            return
        if stream := self.locks.pop(agent.directory, None):
            stream.close()

    def relative_agent_path(self, receiver, path):
        directory = self.root / path.lstrip("/")
        return Path(os.path.relpath(directory, receiver.directory)).as_posix()

    def resolve_agent_path(self, agent, path, *, default_parent=False, require_existing=True):
        if path is None or path == "":
            parent = self.owner_parent(agent) if default_parent else None
            if parent is None:
                raise ToolError("Specify an Agent path." if not default_parent else "This Agent has no parent here.")
            return parent
        if not isinstance(path, str) or not path.strip():
            raise ToolError("Provide a relative or absolute Agent directory.")
        supplied = Path(path)
        if supplied.anchor and not supplied.is_absolute():
            raise ToolError("Use a full absolute path or a path relative to your directory.")
        location = (agent.directory / supplied).resolve()
        if not location.is_relative_to(self.root) or (require_existing and not location.is_dir()):
            raise ToolError(f"No Agent directory in this workspace at {path}.")
        relative = location.relative_to(self.root)
        if any(part.casefold() in {".git", ".praxis2"} for part in relative.parts):
            raise ToolError("An Agent directory cannot be inside internal records.")
        return directory_key(self.root, location)

    def check_path(self, agent, path, *, records=False, read_only=False):
        if self.work.retired(agent.path):
            raise ToolError("This Agent is decommissioned.")
        scope = self.root if read_only else agent.directory
        if not path.is_relative_to(scope):
            raise ToolError("Path is outside the Harness workspace." if read_only else "Path is outside the Agent's directory.")
        parts = path.relative_to(scope).parts
        readable_record = records and agent.is_readable_record(path)
        if not readable_record and any(piece.casefold() in {".praxis2", ".git"} for piece in parts):
            if records and read_only and path.suffix == ".txt" and ".praxis2" in parts:
                record_parts = parts[parts.index(".praxis2") + 1:]
                if (record_parts[:1] == ("process",) or
                        (len(record_parts) >= 4 and record_parts[0] == "sessions"
                         and record_parts[2] == "process")):
                    raise ToolError("This process log is outside your readable records. "
                                    "Check your own history for the assignment delivery. "
                                    "For missing evidence, ask the owning Agent to save the "
                                    "decisive lines in a workspace evidence file.")
            raise ToolError("Use history or a Git tool to inspect internal records.")
        if read_only:
            return
        with self.changed:
            directory = scope
            for part in parts:
                directory /= part
                other = self.agents_by_directory.get(directory)
                if other is not None and not self.work.retired(other.path) and self.owner_parent(other) == agent.path:
                    label = self.relative_agent_path(agent, other.path)
                    raise ToolError(f"{label} owns this path. Assign changes to that Agent with tasks. "
                                    "For file inspection, use read, grep, or tree directly.")

    def owner_parent(self, agent):
        parent = agent.parent
        while parent is not None and self.work.retired(parent):
            parent = self.agents[parent].parent
        return parent

    def ancestors(self, agent):
        parents = []
        while (parent := self.owner_parent(agent)) is not None:
            agent = self.agents[parent]
            parents.append(agent)
        return parents

    def memory_ancestors(self, agent):
        state = self.work.states.get(agent.path)
        if state and state.brief_only:
            return []
        parents = self.visible_ancestors(agent, self.up_depth)
        for index, parent in enumerate(parents):
            state = self.work.states.get(parent.path)
            if state and state.brief_only:
                return parents[:index + 1]
        return parents

    def visible_agents(self, agent):
        return [*self.memory_ancestors(agent), agent,
                *self.visible_descendants(agent, self.down_depth)]

    def visible_descendants(self, agent, depth):
        queue = [(agent, depth)]
        for parent, depth in queue:
            if depth:
                for child in self.children_by_parent.get(parent.path, ()):
                    if not child.directory.is_dir():
                        continue
                    yield child
                    queue.append((child, depth - int(not self.work.retired(child.path))))

    def visible_ancestors(self, agent, depth):
        parents = []
        while depth and agent.parent is not None:
            agent = self.agents[agent.parent]
            parents.append(agent)
            depth -= int(not self.work.retired(agent.path))
        return parents

    def live_state(self, wall, present=None):
        present = self.agents if present is None else present
        now = time.monotonic()
        held = self.hold_reason is not None
        running, busy = {}, {}
        for path, member in self.agents.items():
            if path not in present:
                continue
            state = self.work.states.get(path)
            wake = member.wake_at
            scheduled = wake is not None and not member.paused
            starting = (scheduled and not held and self.in_scheduling_scope(path)
                        and not self.turn_draining(path) and member.queued_started_ms is None
                        and (member.grace_due is not None or wake <= now))
            executing = member.turn_started_ms is not None or (member.active and self.balance_probe is not member)
            if starting or executing:
                running[path] = busy[path] = member.turn_started_ms or member.grace_started_ms or wall
            if scheduled:
                busy[path] = min(busy.get(path, wall), member.queued_started_ms or wall)
            elif state and self.work.active(path):
                busy.setdefault(path, wall)
            if path in busy and (retry := member.activity.retry_started_ms) is not None:
                busy[path] = min(busy[path], retry)
            if state:
                starts = [timer_started_at(memory) for memory in state.memories.values() if memory["due"] is not None]
                if state.tasks:
                    starts.append(state.tasks[0]["time"])
                if starts:
                    busy[path] = min(busy.get(path, wall), round(min(starts) * 1000))
        for process in self.processes.running.values():
            path = process["agent"]
            if path in present:
                busy[path] = min(busy.get(path, wall), milliseconds(process.get("owned_since", process["started_at"])))
        for member in reversed(self.agents.values()):
            if (parent := self.owner_parent(member)) is not None and member.path in busy:
                busy[parent] = min(busy.get(parent, wall), busy[member.path])
        return running, busy

    def agent_states(self, present=None):
        """Describe execution separately from lifetime activity accounting."""
        present = self.agents if present is None else present
        dependencies = {}
        for record in self.processes.running.values():
            if not record.get("background"):
                dependencies.setdefault(record["agent"], []).append(
                    {"kind": "process", "name": record.get("name"), "pid": record.get("pid")})
        states = {}
        for agent in reversed(self.agents.values()):
            path = agent.path
            if path not in present:
                continue
            waiting = dependencies.get(path, [])
            work = self.work.states.get(path)
            open_work = self.work.active(path)
            timer = work and any(memory["due"] is not None for memory in work.memories.values())
            work_delivered = agent.work_outcome == "delivered" or (
                agent.work_outcome is None and agent.last_assistant is not None)
            goal_required = (self.project_requires_goal(agent)
                             and (work_delivered or agent.work_outcome == "closed"))
            completed = work_delivered and not goal_required
            if self.work.retired(path):
                status, reason = ("done" if completed else "pause"), "retired"
            elif agent.active or agent.turn_started_ms is not None:
                status, reason = "run", "executing"
            elif self.work.assignment_directory_unavailable(path):
                status, reason = "pause", "missing_records"
            elif agent.paused:
                status, reason = "pause", "review" if agent.requires_tool_review else "paused"
            elif not (open_work or agent.wake_at is not None or timer or waiting):
                if completed:
                    status, reason = "done", "delivered"
                else:
                    status, reason = "pause", "goal_required" if goal_required else agent.work_outcome or "unassigned"
            elif self.hold or self.turn_draining(path) or not self.in_scheduling_scope(path):
                status, reason = "pause", "scope" if not self.in_scheduling_scope(path) else "held"
            elif agent.wake_at is not None:
                status, reason = "run", self.hold_reason or ("retry" if agent.transport_retry_at else "scheduled")
            elif waiting:
                status, reason = "wait", "dependency"
            elif timer:
                status, reason = "run", "timer"
            else:
                status, reason = "run", "unscheduled"
            states[path] = {"status": status, "status_reason": reason,
                            "waiting_for": waiting if status == "wait" else []}
            if status in {"run", "wait"} and (parent := self.owner_parent(agent)) is not None:
                # An orphan with no planned wake cannot justify suspending its parent.
                if reason != "unscheduled":
                    dependencies.setdefault(parent, []).append({"kind": "agent", "path": path})
        return states

    def status(self, agent):
        return self.agent_states()[agent.path]["status"]

    @staticmethod
    def assignment_preview(task, head, tail=0):
        body = task_text(task, include_time=False)
        if len(body) <= head + tail:
            return task
        preview = body[:head].rstrip() + f"… · Full assignment: history(task_id={task['id']})"
        if tail:
            preview += "\n… " + body[-tail:].lstrip()
        return {"id": task["id"], "time": task.get("time"), "preview": preview}

    def snapshot(self, agent, *, preserve_peer_summaries=False):
        visible = self.visible_agents(agent)
        work = self.work.view(agent)
        for child in work["subagents"]:
            assignments = [task for task in child["tasks"] if task["issuer"] == agent.path]
            if len(assignments) > 1:
                assignments[0] = self.assignment_preview(assignments[0], 240)
            if assignments:
                assignments[-1] = self.assignment_preview(assignments[-1], 320, 480)
            assignments[1:-1] = [{"id": task["id"]} for task in assignments[1:-1]]
            child["tasks"] = assignments
        work = deepcopy(work)
        remaining_note_chars = PRIVATE_NOTE_INLINE_CHARS
        for note in sorted(work["memories"], key=lambda note: note.get("updated_at") or 0, reverse=True):
            if note["period"]:
                continue
            size = len(note["content"])
            if size > remaining_note_chars:
                note["indexed"] = True
            else:
                remaining_note_chars -= size
        queued = {entry["task_id"] for entry in agent.pending if "task_id" in entry}
        work["tasks"] = [task for task in work["tasks"] if task["id"] not in queued]
        for task in work["tasks"]:
            if task["issuer"] is not None:
                task["issuer_label"] = self.relative_agent_path(agent, task["issuer"])
            else:
                source = task.get("source")
                supervisor = source == "supervisor" or (source is None and task["id"] in agent.supervisor_task_ids)
                task["issuer_label"] = "automated supervisor" if supervisor else "user"
        indexed = set()
        if self.index_idle_memory and not preserve_peer_summaries:
            pending_sources = {entry.get("source") for entry in agent.pending}
            candidates = {member.path for member in self.visible_descendants(agent, self.down_depth)
                          if member.summary_version and member.summary and member.path not in pending_sources
                          and not self.work.retired(member.path)}
            if candidates:
                _, busy = self.live_state(time.time_ns() // 1_000_000)
                indexed = candidates.difference(busy)
        members = []
        for member in [agent, *(member for member in visible if member is not agent)]:
            memory = {"path": member.path, "parent": member.parent,
                      "label": self.relative_agent_path(agent, member.path), "summary": member.summary,
                      "summary_version": member.summary_version, "summary_time": member.summary_time}
            if self.work.retired(member.path):
                memory["status"] = "decommissioned"
            if member.path in indexed:
                memory["summary"] = None
                memory["summary_indexed"] = True
            members.append(memory)
        return {"agents": members,
                "processes": [self.process_view(record) for record in self.work.processes(agent)],
                "work": work, "timeline": True, "show_assignment_ids": True}

    @staticmethod
    def process_view(record):
        return {key: record.get(key) for key in (
            "agent", "name", "pid", "argv", "cwd", "started_at", "output", "reason", "retained", "background")}

    @staticmethod
    def context_text(path, snapshot, own_summary=None, own_time=None):
        if snapshot.get("timeline"):
            return Harness.context_timeline(path, snapshot, own_summary, own_time)
        parts = ["Your Harness state", "Working memory:"]
        if own_summary is not None:
            parts.insert(1, "You are taking over from a previous turn's saved memory. Check its decisions, "
                            "actions, and plans against the actual goal and evidence. Keep what still holds "
                            "and correct the rest.")
        if any(member["path"] != path and member["summary"] for member in snapshot["agents"]):
            parts.insert(-1, "Peer checkpoints are their authors' judgments. Check consequential claims against "
                             "evidence and use them to catch errors early. Raise corrections through message "
                             "to your parent or tasks to a child, where available.")
        for member in snapshot["agents"]:
            where = member["path"]
            memory = own_summary if where == path and own_summary is not None else member["summary"]
            label = posixpath.relpath(where, path)
            source = "your saved memory" if where == path else f"from Agent {label}"
            parent_key = member.get("parent") if where == path else None
            parent_label = posixpath.relpath(parent_key, path) if parent_key else None
            parent = f" (parent {parent_label})" if parent_label else ""
            title = "You (.)" if where == path else label
            own_status = member.get("status") if where == path else None
            status = f" [{own_status}]" if own_status else ""
            if member.get("summary_indexed"):
                memory = Harness.checkpoint_reference(label, member["summary_version"])
            parts.append(f"- {title}{status}{parent} — {source}:\n{memory or '(no summary yet)'}")
        if "processes" in snapshot:
            parts.append("Running managed processes:")
        parts.extend(f"- {p.get('name') or p['pid']} started={display_time(p['started_at'])} cwd={p['cwd']} "
                     f"argv={json.dumps(p['argv'], ensure_ascii=False)}"
                     + (" (retained deliverable)" if p.get("retained") else "")
                     + (f" reason={p['reason']}" if p.get("reason") else "") for p in snapshot.get("processes", ()))
        if "processes" in snapshot and not snapshot["processes"]:
            parts.append("- none")
        work = snapshot.get("work", {})
        if tasks := work.get("tasks"):
            lines = ["Active assignments held by the harness:", *(task_text(task) for task in tasks)]
            if snapshot.get("tasks_first"):
                parts[1:1] = lines
            else:
                parts.extend(lines)
        if memories := work.get("memories"):
            parts.append("Notes and reminders held by the harness:")
            for memory in memories:
                timer = f" (every {memory['period']}s; {memory['remaining'] or 'unlimited'} left)" if memory["period"] else ""
                parts.append(f"- {memory['name']}{timer}: {memory['content']}")
        children = list(work.get("subagents", ()))
        for member in snapshot["agents"]:
            assigned = [task for task in (member.get("related_work") or {}).get("tasks", ())
                        if task.get("issuer") == path]
            if assigned:
                children.append({"path": member["path"], "tasks": assigned})
        if children:
            parts.append("Active child assignments held by the harness:")
            for child in children:
                if isinstance(child, str):
                    parts.append(f"- {posixpath.relpath(child, path)}")
                    continue
                if not child["tasks"]:
                    parts.append(f"- {posixpath.relpath(child['path'], path)}")
                    continue
                label = posixpath.relpath(child["path"], path)
                assignments = child["tasks"]
                first, *updates = assignments
                for task in (first, updates[-1]) if updates else (first,):
                    reason = "\n  Reason: " + task["reason"] if task["reason"] else ""
                    parts.append(f"- {label} #{task['id']}: {task['task']}{reason}")
                if len(updates) > 1:
                    parts.append("  Other active updates: " + ", ".join(f"#{item['id']}" for item in updates[:-1])
                                 + ". Read in full with history(task_id=...).")
        return "\n".join(parts)

    @staticmethod
    def checkpoint_reference(label, version):
        return f"Saved checkpoint. Read with history(agent_path={json.dumps(label)}, checkpoint_version={version})."

    @staticmethod
    def context_timeline(path, snapshot, own_summary, own_time):
        items = []

        def add(when, agent, kind, content):
            stamp = datetime.fromisoformat(when).timestamp() if isinstance(when, str) else (when or 0)
            label = display_time(stamp, short=True) if stamp else "—"
            items.append((stamp if stamp else float("inf"), f"{label} | {agent} | {kind} | {content}"))

        work = snapshot["work"]
        for task in work["tasks"]:
            kind = f"task update #{task['id']}" if snapshot.get("show_assignment_ids") else "task update"
            add(task.get("time"), task["issuer_label"], kind, task_text(task, include_time=False))
        for child in work["subagents"]:
            label = posixpath.relpath(child["path"], path)
            first, *updates = child["tasks"] or (None,)
            if first is None:
                add(None, label, "active child", "working")
                continue
            for task in (first, updates[-1]) if updates else (first,):
                body = task["preview"] if "preview" in task else task_text(task, include_time=False)
                add(task.get("time"), label, f"assigned #{task['id']}", body)
            if len(updates) > 1:
                identifiers = ", ".join(f"#{task['id']}" for task in updates[:-1])
                add(updates[-1].get("time"), label, "earlier assignments", identifiers + " · history(task_id=...)")
        for member in snapshot["agents"]:
            where = member["path"]
            summary = own_summary if where == path and own_summary is not None else member["summary"]
            stamp = (own_time if where == path else None) or member.get("summary_time")
            label = posixpath.relpath(where, path)
            if member.get("summary_indexed"):
                summary = Harness.checkpoint_reference(label, member["summary_version"])
            add(stamp, label, "working memory", summary or "(no saved memory)")
        for process in snapshot.get("processes", ()):
            command = json.dumps(process["argv"], ensure_ascii=False)
            reason = f" · {process['reason']}" if process.get("reason") else ""
            add(process["started_at"], ".", "running process",
                f"{process.get('name') or process['pid']} · cwd {process['cwd']} · {command}{reason}")
        for memory in work["memories"]:
            timer = f" (every {memory['period']}s; {memory['remaining'] or 'unlimited'} left)" if memory["period"] else ""
            content = memory["content"]
            if memory.get("indexed"):
                name = json.dumps(memory["name"], ensure_ascii=False)
                content = f"Read the active note with history(note_name={name})."
            add(memory.get("updated_at"), ".", "private note", f"{memory['name']}{timer}: {content}")
        return "\n".join(["Working context, oldest first. Saved memories are judgments. "
                          "Check consequential claims against the goal and evidence.",
                          *(text for _, text in sorted(items))])

    def bind_context(self, agent):
        previous = agent.rows[agent.binding_index] if agent.binding_index is not None else None
        visible = {member.path for member in self.visible_agents(agent)}
        if previous is not None and previous["path"] == agent.path and visible == agent.known_visible:
            return
        # A newly visible or reattached peer's checkpoint is part of that handoff.
        # Later checkpoints can index it after the agent has had a chance to use it.
        snapshot = self.snapshot(agent, preserve_peer_summaries=True)
        if previous is not None and previous["path"] == agent.path:
            added = visible - agent.known_visible
            gone = agent.known_visible - visible
            text = ["Agents no longer visible: " + ", ".join(self.relative_agent_path(agent, key) for key in sorted(gone))] if gone else []
            if added:
                text.append(self.context_text(agent.path, {"agents": [m for m in snapshot["agents"] if m["path"] in added]}))
            agent.known_visible = visible
            self.receive(agent, "\n".join(text), "low" if self.work.active(agent.path) else None, "harness",
                         kind="visibility", visible_paths=sorted(visible))
            return
        initial = (previous is None and agent.parent is not None and agent.last_turn_row is None
                   and agent.summary_version is None)
        self.append(agent, [row("user", self.context_text(agent.path, snapshot), kind="context_binding",
                                source="harness", path=agent.path, snapshot=snapshot, initial=initial)])

    def restore_activity(self):
        children = {}
        for agent in self.agents.values():
            if (parent := self.owner_parent(agent)) is not None:
                children.setdefault(parent, []).append(agent)
        # Loading visits parents first. Each child contributes its already combined history once.
        for agent in reversed(self.agents.values()):
            members = children.get(agent.path, ())
            activity = agent.activity
            agent.usage_index.extend(chain(activity.samples, *(member.usage_index.samples for member in members)))
            for span in sorted(activity.runs):
                agent.work_index.add(*span)
            spans = chain(activity.runs, activity.waits, *(member.active_index.spans for member in members))
            for span in sorted(spans):
                agent.active_index.add(*span)

    def index_activity(self, agent, start=(0, 0, 0)):
        samples = agent.activity.samples[start[0]:]
        runs = agent.activity.runs[start[1]:]
        waits = agent.activity.waits[start[2]:]
        if not (samples or runs or waits):
            return
        for span in runs:
            agent.work_index.add(*span)
        for member in (agent, *self.ancestors(agent)):
            member.usage_index.extend(samples)
            for span in (*runs, *waits):
                member.active_index.add(*span)

    def append(self, agent, entries):
        if not entries:
            return
        row_count = len(agent.rows)
        agent.rows.append(entries)
        start = len(agent.activity.samples), len(agent.activity.runs), len(agent.activity.waits)
        for offset, entry in enumerate(entries):
            agent.index_row(row_count + offset, entry)
        self.index_activity(agent, start)
        self.revision += 1

    def receive(self, agent, content, priority, source, **meta):
        with self.changed:
            event = row("user", content, source=source, priority=priority, **meta)
            events = [event]
            kind = meta.get("kind")
            invalidates_confirmation = (agent.stop_confirmation and kind != "work_confirm"
                                        and is_confirmation_event(event))
            if invalidates_confirmation:
                events.append(row("user", "New information invalidated the pending wait or delivery confirmation. "
                                  "Handle this as an ordinary turn; the canceled confirmation no longer asks "
                                  "for a checkpoint reply.", source="harness", kind="work_confirmation_invalid",
                                  confirmation_input_through=agent.input_through))
                priority = "high"
                event["priority"] = priority
            if agent.turn_started_ms is not None:
                agent.pending.extend(events)
                self.revision += 1
            else:
                self.append(agent, events)
            if invalidates_confirmation:
                agent.stop_confirmation = None
            if priority == "high":
                self.schedule(agent, self.high_delay, debounce=True)
            elif priority == "low":
                self.schedule(agent, self.low_delay)
            self.changed.notify_all()
            return "queued" if agent.turn_started_ms is not None else "recorded"

    def schedule(self, agent, delay, *, debounce=False):
        deadline = time.monotonic() + delay
        if debounce:
            if agent.grace_due is None:
                start = time.time_ns() // 1_000_000
                if self.hold_reason is None:
                    agent.grace_started_ms = start
                else:
                    agent.queued_started_ms = start
            agent.grace_due = deadline
        else:
            agent.due = deadline if agent.due is None else min(agent.due, deadline)
        self.changed.notify_all()

    def restore_wake(self, agent):
        boundary = agent.last_turn_row
        entry = agent.rows[boundary] if boundary is not None else {}
        kind = entry.get("kind")
        usage = entry.get("usage") or {}
        after = agent.rows[boundary + 1:] if boundary is not None else agent.rows
        interrupted = kind == "tools_started"
        requires_tool_review = interrupted or entry.get("requires_tool_review", False)
        credential_error = (kind == "error" and not requires_tool_review
                            and (entry.get("credentials_unavailable") is True
                                 or entry.get("content") in CredentialsUnavailable.legacy_messages))
        balance_error = (kind == "error" and not requires_tool_review and (
            entry.get("balance_insufficient") is True
            or entry["content"].startswith(InsufficientBalance.legacy_prefix)))
        provider_error = credential_error or balance_error
        # Older Responses adapters paused on terminal events without any diagnosis.
        # Those requests ended before a tool batch could start.
        legacy_stream_failure = (
            kind == "error" and not requires_tool_review
            and entry.get("content") == "Responses stream error"
        )
        recorded_provider = entry.get("provider_hold")
        if recorded_provider is None and provider_error:
            detail = entry["content"]
            if detail.startswith("ChatGPT "):
                recorded_provider = "chatgpt"
            elif "DeepSeek" in detail or detail.startswith(InsufficientBalance.legacy_prefix):
                recorded_provider = "deepseek"
        restore_provider_hold = provider_error and recorded_provider in (None, self.provider)
        operator_input = any(event.get("kind") in {"input", "recovery"} for event in after)
        explicit_input = operator_input or (kind == "error" and not requires_tool_review and
                                             agent.assignment_index > boundary)
        if not explicit_input and (interrupted or (kind == "error" and entry.get("paused", True)
                                                  and not (provider_error or legacy_stream_failure))):
            agent.paused = True
            agent.requires_tool_review = requires_tool_review
            if interrupted and not any(event.get("kind") == "interrupted_tools" for event in after):
                notice = "Praxis2 stopped after starting tools. Check their effects before continuing."
                if planned := entry.get("content"):
                    notice += "\nThis batch requested the following operations. Their completion is unknown:\n" + planned
                self.receive(agent, notice, None, "harness", kind="interrupted_tools")
                self.report_pause(agent)
            return
        if restore_provider_hold:
            self.interrupt_pending_grace()
            if credential_error:
                self.credentials_hold = object()
            if balance_error:
                self.balance_retry_at = time.monotonic() + BALANCE_RETRY_S
        if usage.get("follow"):
            self.schedule(agent, 0)
        if kind == "error" and not requires_tool_review:
            agent.transport_faults = entry.get("transport_faults", 0)
            if agent.transport_faults:
                retry_at = entry.get("transport_retry_epoch")
                delay = max(0, retry_at - time.time()) if retry_at else self.transport_retry_delay(agent)
                agent.transport_retry_at = time.monotonic() + delay
        if kind == "error" and not explicit_input:
            agent.faults = entry.get("faults", 0)
            agent.short_retry = entry.get("short_retry", False)
            agent.forced = entry.get("retry_checkpoint")
            if provider_error and not (entry.get("credentials_unavailable") or entry.get("balance_insufficient")):
                agent.faults = max(0, agent.faults - 1)
            self.schedule(agent, 0 if provider_error or agent.transport_faults else self.retry_delay)
        start = entry.get("input_through", usage.get("input_through", len(agent.rows) - len(after)))
        pending = after if interrupted else agent.rows[start:]
        if agent.orphan_wake is not None:
            index, retry_at, _ = agent.orphan_wake
            if index >= start and self.work.active(agent.path):
                self.schedule(agent, max(0, retry_at - time.time()))
        confirmation = next((event for event in reversed(pending) if is_confirmation_event(event)), None)
        if (confirmation is None and kind == "error" and not requires_tool_review
                and agent.confirmation_row is not None):
            # The rejected request may already have included this prompt. Only a completed reply consumes it.
            confirmation = agent.rows[agent.confirmation_row]
        if confirmation and confirmation.get("kind") == "work_confirm":
            agent.stop_confirmation = confirmation.get("confirmation") or (
                "wait" if "Active dependencies:" in confirmation["content"] else "deliver")
        if not agent.forced and any(event.get("kind") == "context_extreme" for event in pending):
            agent.forced = "compact" if usage.get("follow") else "pressure"
        now = datetime.now(timezone.utc)
        high = [event for event in pending if event.get("priority") == "high"]
        if high:
            latest = max(datetime.fromisoformat(event["time"]) for event in high)
            interrupted = next((event for event in reversed(pending)
                                if event.get("kind") == "grace_interrupted"), None)
            start = milliseconds(interrupted["time"] if interrupted else high[0]["time"])
            self.schedule(agent, max(0, self.high_delay - (now - latest).total_seconds()), debounce=True)
            agent.grace_started_ms = None
            agent.queued_started_ms = start
        elif self.work.active(agent.path):
            for event in pending:
                if event.get("priority") == "low":
                    elapsed = (now - datetime.fromisoformat(event["time"])).total_seconds()
                    self.schedule(agent, max(0, self.low_delay - elapsed))

    def transport_retry_delay(self, agent):
        base = self.retry_delay * 2 ** min(max(agent.transport_faults - 1, 0), 8)
        return min(900, base * random.uniform(0.85, 1.15))

    def report_pause(self, agent, detail=None):
        if agent.parent is None:
            return
        detail = ("Tool effects may be incomplete. Check them before resuming through operator input."
                  if agent.requires_tool_review else
                  detail or "The model request failed. A fresh assignment from you can resume it if there is a useful next step.")
        parent = self.agents[agent.parent]
        label = self.relative_agent_path(parent, agent.path)
        self.receive(parent, f"Agent {label} is paused. {detail}",
                     "high", agent.path, kind="agent_paused")

    def user_input(self, path, content, source="operator", *, inspect=False, track_task=False, note=False,
                   supersedes=None):
        if not isinstance(content, str) or not content.strip() or len(content) > 96_000:
            raise ToolError("Enter a nonempty message of at most 96,000 characters.")
        with self.changed:
            agent = self.lookup(path)
            if self.work.retired(path) or (path in self.work.states and path != "/" and not self.work.active(path)):
                raise ToolError("Append an assignment from the parent to engage this Agent.")
            if supersedes is not None:
                state = self.work.states.get(path)
                if (path != "/" or inspect or note or not track_task or agent.active or agent.requires_tool_review
                        or (state and (state.stop or state.commands))):
                    raise ToolError("Superseding work requires a tracked root input at a turn boundary.")
                self.work.user_task(agent, content, source, supersedes=supersedes)
                agent.resume()
                return "recorded"
            if note:
                state = self.work.states.get(path)
                if source != "supervisor" or inspect or not state or not state.tasks or state.stop or agent.paused:
                    raise ToolError("Supervisor notes require an active, unpaused assignment.")
                return self.receive(agent, content, "high", source, kind="supervisor_note")
            self.work.resume_stop(agent)
            agent.resume()
            if track_task and not inspect:
                self.work.user_task(agent, content, source)
                return "queued" if agent.turn_started_ms is not None else "recorded"
            return self.receive(agent, content, "high", source, kind="input", inspect=inspect)

    def operator_compact(self, path, summary):
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 32_000:
            raise ToolError("Enter a nonempty working summary of at most 32,000 characters.")
        with self.changed:
            agent = self.lookup(path)
            if self.work.retired(path) or (path in self.work.states and path != "/" and not self.work.active(path)):
                raise ToolError("Append an assignment from the parent to engage this Agent.")
            if agent.active:
                raise ToolError("Wait for the active turn to end before applying a recovery summary.")
            self.compact(agent, summary.strip(), self.snapshot(agent), source="supervisor")
            self.work.resume_stop(agent)
            agent.resume()
            return self.receive(agent, "The operator supplied a recovery summary. Continue from it.", "high",
                                "harness", kind="recovery")

    def operator_dispatch(self, path, summary, targets):
        """Publish a supervisor checkpoint and ring its work paths without inference."""
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 32_000:
            raise ToolError("Provide a nonempty working summary of at most 32,000 characters.")
        if not isinstance(targets, list) or not targets or any(
            not isinstance(target, dict) or not isinstance(target.get("path"), str)
            or set(target) - {"path", "note"} for target in targets
        ):
            raise ToolError("Provide at least one target with a path and optional note.")
        with self.changed:
            owner = self.lookup(path)
            if owner.active:
                raise ToolError("Wait for the active turn to end before dispatching for this path.")
            self.compact(owner, summary.strip(), self.snapshot(owner), source="supervisor")
            receipts = []
            for target in targets:
                try:
                    result = self.ring(owner, **target)
                    receipts.append({"path": target["path"], "status": "scheduled", "receipt": result})
                except (ToolError, OSError) as exc:
                    receipts.append({"path": target["path"], "status": "error", "receipt": str(exc)})
            self.append(owner, [row("user", "\n".join(r["receipt"] for r in receipts),
                                    source="supervisor", kind="dispatch")])
            return receipts

    def flush(self, agent):
        self.append(agent, agent.pending)
        agent.pending.clear()

    def set_active(self, agent, active):
        agent.active = active
        self.update_trajectory_cache(agent)
        self.revision += 1

    def update_trajectory_cache(self, agent):
        # Keep project entry points and delegates with current work warm. A project
        # may contain many historical delegates whose trajectories remain readable.
        needed = agent.parent == "/" or agent.active or agent.wake_at is not None or self.work.active(agent.path)
        agent.rows.cache_recent(agent.path == "/" or (needed and self.in_scheduling_scope(agent.path)))

    def process_update(self, record, action, *, at=None):
        owner = self.agents[record["agent"]]
        if not owner.log_file.parent.is_dir():
            return
        kind = "process_started" if action == "started" else "process_ended"
        when = at or (record.get("owned_since", record["started_at"]) if action == "started" else timestamp())
        self.record_metadata(owner, kind, when, pid=record["pid"])

    def record_wait(self, agent, start, end, work_id):
        if agent.turn_started_ms is not None:
            # The durable receipt follows the current turn; the displayed time should not fall back meanwhile.
            for member in (agent, *self.ancestors(agent)):
                member.active_index.add(start, milliseconds(end))
        self.record_metadata(agent, "wait_time", end, wait_started_ms=start, work_id=work_id)

    def record_metadata(self, agent, kind, when, **fields):
        entry = row("_meta", "", kind=kind, time=when, **fields)
        if agent.turn_started_ms is not None:
            agent.pending.append(entry)
            self.revision += 1
        else:
            self.append(agent, [entry])

    def observers(self, agent):
        for target in self.visible_ancestors(agent, self.down_depth):
            if not self.work.retired(target.path) and target.directory.is_dir():
                yield target
        for target in self.visible_descendants(agent, self.up_depth):
            if not self.work.retired(target.path):
                yield target

    def publish(self, agent, describe, *, kind, exclude=(), **meta):
        for target in self.observers(agent):
            if target.path in exclude:
                continue
            if (kind == "memory" and target.directory.is_relative_to(agent.directory)
                    and agent not in self.memory_ancestors(target)):
                continue
            label = self.relative_agent_path(target, agent.path)
            self.receive(target, describe(label), None, agent.path, kind=kind, source_relative=label, **meta)

    def compact(self, agent, summary, snapshot, *, source=None, reason="", delivered_to=(),
                released_memories=(), delivery=None, wait_started_ms=None):
        previous = agent.summary
        version = len(agent.rows) + 1
        meta = {"reason": reason} if reason else {}
        if released_memories:
            meta["released_memories"] = released_memories
        if delivery:
            meta["delivery"] = delivery
        if wait_started_ms is not None:
            meta["wait_started_ms"] = wait_started_ms
        self.append(agent, [row("compact", summary, snapshot=snapshot, version=version, source=source or agent.path,
                                **meta)])
        if agent.pending:
            peer_versions = {member["path"]: member.get("summary_version") or 0
                             for member in snapshot.get("agents", ()) if not member.get("summary_indexed")}
            for event in agent.pending:
                if event.get("kind") == "memory" and (observed := event.get("version")) is not None:
                    if observed <= peer_versions.get(event.get("source"), 0):
                        event["covered_by_compact"] = version
        if summary == previous:
            return version
        self.publish(agent, lambda label: f"Working memory from Agent {label} (v{version}):\n{summary}",
                     kind="memory", exclude=delivered_to, version=version)
        return version

    def attach_subtrees(self, directories, parent):
        attached, locked, prior_work = {}, [], {}
        try:
            for directory in directories:
                for location, previous_parent in self.directory_topology(directory):
                    path = directory_key(self.root, location)
                    if path in self.agents:
                        raise ToolError(f"Agent directory already attached: {location}")
                    try:
                        self.take_directory_lock(location)
                    except RuntimeError as exc:
                        raise ToolError(str(exc)) from None
                    locked.append(location)
                    parent_path = parent.path if previous_parent is None else attached[previous_parent].path
                    agent = self.prepare_agent(path, location, parent_path)
                    agent.replay_trajectory()
                    if (state := self.work.open_directory_assignment(path)) is not None:
                        pending = self.work.pending_assignments()
                        if self.work.assignment_receipts_missing(agent, state, pending):
                            label = self.relative_agent_path(parent, path)
                            raise ToolError(f"Restore the work records for {label} before resuming its saved assignments.")
                    attached[location] = agent
                    self.agents[path] = agent
                    state = self.work.states.get(path)
                    prior_work[path] = (state.memories if state else None, self.work.reminders.get(path))
                    self.work.load_memory(agent)
            self.save_agents()
        except BaseException:
            for agent in attached.values():
                path = agent.path
                self.agents.pop(path, None)
                memories, reminders = prior_work[path]
                if memories is None:
                    self.work.states.pop(path, None)
                else:
                    self.work.states[path].memories = memories
                if reminders is None:
                    self.work.reminders.pop(path, None)
                else:
                    self.work.reminders[path] = reminders
            for location in locked:
                self.locks.pop(location).close()
            raise
        for agent in attached.values():
            self.index_activity(agent)
        return list(attached.values())

    def child_location(self, agent, path):
        if (not isinstance(path, str) or not path.startswith("/") or "\\" in path
                or any(part.casefold() in {"", ".", "..", ".git", ".praxis2"} for part in path[1:].split("/"))):
            raise ToolError("Provide the directory of a direct child Agent.")
        label = self.relative_agent_path(agent, path)
        try:
            location = (self.root / path[1:]).resolve(strict=True)
        except FileNotFoundError as exc:
            raise ToolError(f"Child directory {label} does not exist. Create it inside your directory "
                            "or select an existing directory before retrying tasks.") from exc
        except OSError as exc:
            raise ToolError(f"Cannot resolve child directory {label}: {exc}") from exc
        if not location.is_dir() or not location.is_relative_to(agent.directory) or location == agent.directory:
            raise ToolError("The child must be inside your directory.")
        if directory_key(self.root, location) != path:
            raise ToolError("Use the child's canonical path.")
        target = self.agents.get(path)
        if target is not None and self.owner_parent(target) != agent.path:
            raise ToolError(f"{label} is assigned to another Agent.")
        if target is None:
            self.check_path(agent, location)
            if any(other.directory.is_relative_to(location) and not self.work.retired(other.path)
                   for other in self.agents.values()):
                raise ToolError(f"{label} contains an existing owner.")
        return location

    @staticmethod
    def check_reason(reason):
        if not isinstance(reason, str) or len(reason) > REASON_LIMIT:
            raise ToolError(f"Reason must be text of at most {REASON_LIMIT:,} characters.")
        return reason.strip()

    def dispatch_tasks(self, agent, tasks, compact=None, reason="", wait_for_event=False, *,
                       structured=False, reuse_memory=False):
        if type(wait_for_event) is not bool:
            raise ToolError("wait_for_event must be boolean.")
        if type(reuse_memory) is not bool:
            raise ToolError("reuse_memory must be boolean.")
        compact = checkpoint_text(compact)
        if reuse_memory and (not structured or compact is not None or tasks == []):
            raise ToolError("Use reuse_memory with a dispatch and omit the checkpoint.")
        if structured and tasks == []:
            if compact is not None:
                raise ToolError("Omit the checkpoint to check child status. To save memory alone, use compact.")
            present = self.present_agent_paths(below=agent)
            with self.changed:
                children = [child for child in self.work.children(agent) if child.path in present]
                if wait_for_event:
                    children = [child for child in children if self.work.active(child.path)]
                    if not children:
                        raise ToolError("No direct child has open work. Check status without wait_for_event, "
                                        "or continue your assignment.")
                    if all(self.work.child_is_paused(child) for child in children):
                        raise ToolError("All direct children with open work are paused. Inspect their status and "
                                        "resume, reassign, or withdraw work before waiting for a result.")
                if not children:
                    return "No direct child Agents."
                states = self.agent_states(present)
                lines = ["Direct child status:", "run = executing or automatically continuing; "
                         "wait = awaiting a named dependency; pause = suspended; done = delivered. "
                         "Deliveries arrive separately with the child's evidence."]
                for child in children:
                    details = states[child.path]
                    status = details["status"]
                    suffix = []
                    for dep in details["waiting_for"]:
                        if dep["kind"] == "agent":
                            suffix.append(self.relative_agent_path(child, dep["path"]))
                        else:
                            handle = f"pid {dep['pid']}"
                            suffix.append(f"{dep['name']} ({handle})" if dep["name"] else handle)
                    if suffix:
                        suffix = ["waiting for " + ", ".join(suffix)]
                    elif details["status_reason"] in {"scope", "held", "unscheduled", "missing_records"}:
                        suffix.append(details["status_reason"])
                    if child.paused:
                        suffix.append("paused for operator review" if child.requires_tool_review else
                                      "paused; parent can resume with a fresh assignment")
                    if child_work := self.work.states.get(child.path):
                        for task in child_work.tasks:
                            if task["issuer"] == agent.path and task.get("goal"):
                                suffix.append(f"goal #{task['id']}")
                        latest = next((task["id"] for task in reversed(child_work.tasks)
                                       if task["issuer"] == agent.path and not task.get("goal")), None)
                        if latest is not None:
                            suffix.append(f"assignment #{latest}")
                    detail = f" ({'; '.join(suffix)})" if suffix else ""
                    lines.append(f"{self.relative_agent_path(agent, child.path)}: {status}{detail}")
                return "\n".join(lines)
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 64:
            raise ToolError("Provide 1–64 task entries.")
        with self.changed:
            prepared = []
            locations = {}
            brief_paths = set()
            goal_paths = set()
            state = self.work.states.get(agent.path)
            if state and (state.stop or state.retired):
                raise ToolError("This Agent is stopping or decommissioned.")
            if reuse_memory and not agent.summary:
                raise ToolError("Save your own working memory first so the child can inherit it.")
            for index, item in enumerate(tasks, 1):
                if not isinstance(item, dict):
                    raise ToolError(f"Task entry {index} must be an object with a path.")
                if unknown := item.keys() - Assignment.__annotations__.keys():
                    fields = ", ".join(sorted(map(str, unknown)))
                    raise ToolError(f"Task entry {index} has unknown fields: {fields}. "
                                    "Identify the child by path. Assignment IDs are returned in receipts.")
                path, task = item.get("path"), item.get("task")
                operation = item.get("state", "run")
                if operation not in ("run", "compact", "decommission", "withdraw"):
                    raise ToolError('Task state must be "run", "compact", "decommission", or "withdraw".')
                if operation == "withdraw" and not structured:
                    raise ToolError('Use a structured task entry with state="withdraw".')
                if operation == "run" and (not isinstance(task, str) or not task.strip()):
                    raise ToolError(f'Task entry {index} needs nonempty task text for state="run".')
                if operation == "run" and len(task) > 16_000:
                    raise ToolError(f"Task entry {index} exceeds 16,000 characters. Give the outcome and essential constraints.")
                if operation != "run" and task not in (None, ""):
                    raise ToolError(f'state="{operation}" does not take task text.')
                path = self.resolve_agent_path(agent, path, require_existing=False)
                location = self.child_location(agent, path)
                target = self.agents.get(path)
                open_assignment = self.work.open_directory_assignment(path)
                if (operation == "run" and open_assignment is not None
                        and (open_assignment.directory_missing
                             or self.work.directory_is_missing(location / ".praxis2") is True)):
                    label = self.relative_agent_path(agent, path)
                    raise ToolError(f"Restore the work records for {label} before resuming its saved assignments.")
                brief_only = item.get("brief_only", False)
                if type(brief_only) is not bool:
                    raise ToolError("brief_only must be boolean.")
                if brief_only or path in brief_paths:
                    if (not structured or operation != "run" or target is not None or path in self.work.states
                            or (location / ".praxis2").exists() or path in locations):
                        raise ToolError("Use brief_only on a single assignment to a fresh reviewer directory.")
                    brief_paths.add(path)
                if (operation != "run" or (not structured and task in COMMANDS)) and (
                        target is None or self.work.retired(path)):
                    raise ToolError(f"{self.relative_agent_path(agent, path)} has no commissioned Agent.")
                if not structured and task == "/compact" and not self.work.active(path) and not target.active and target.wake_at is None:
                    raise ToolError(f"{self.relative_agent_path(agent, path)} is idle. Append a task to engage it.")
                if operation == "decommission" and (
                        path in self.live_state(time.time_ns() // 1_000_000)[1] or target.wake_at is not None):
                    raise ToolError(f'Cannot decommission "{self.relative_agent_path(agent, path)}" while it is running or waiting.')
                if (operation == "run" and (structured or task not in COMMANDS)
                        and compact is None and not reuse_memory and not brief_only):
                    current = self.work.states.get(path)
                    updating = (structured and current is not None and not current.retired and not current.stop
                                and any(assignment["issuer"] == agent.path for assignment in current.tasks))
                    if not updating:
                        label = self.relative_agent_path(agent, path)
                        raise ToolError(f'Save your own working memory to start an assignment for "{label}". '
                                        "Use own_memory in the tasks tool or compact in the dispatch API, "
                                        "or set reuse_memory=true if your saved checkpoint still applies.")
                goal = item.get("goal", False)
                if type(goal) is not bool or (goal and (not structured or operation != "run" or brief_only)):
                    raise ToolError('Use goal=true on a project outcome with state="run".')
                if goal:
                    label = self.relative_agent_path(agent, path)
                    existing = self.work.states.get(path)
                    if existing is not None and existing.goal is not None:
                        raise ToolError(f'{label} already has full goal #{existing.goal["id"]}. '
                                        "Omit goal on a slice or update to the existing goal.")
                    if path in goal_paths:
                        raise ToolError(f"Provide one full goal for {label} in this batch.")
                    goal_paths.add(path)
                locations[path] = location
                prepared.append((path, task or None, self.check_reason(item.get("reason", reason)), operation, goal))
            if any(op == "withdraw" for _, _, _, op, _ in prepared):
                if any(op != "withdraw" for _, _, _, op, _ in prepared):
                    raise ToolError("Send withdrawals in a separate batch from other task changes.")
                if compact is not None or reuse_memory or wait_for_event:
                    raise ToolError("Omit the checkpoint, reuse_memory and wait_for_event when withdrawing assignments.")
                if len(locations) != len(prepared):
                    raise ToolError("Provide each child once in a withdrawal batch.")
                return self.work.withdraw(agent, [(self.agents[path], why) for path, _, why, _, _ in prepared])
            if reuse_memory and not any(op == "run" for _, _, _, op, _ in prepared):
                raise ToolError("Use reuse_memory only when dispatching at least one assignment.")
            if structured and any(op == "decommission" and sum(p == path for p, *_ in prepared) > 1
                                  for path, _, _, op, _ in prepared):
                raise ToolError("A decommission entry cannot be combined with other entries for the same Agent.")
            if any(a != b and a.is_relative_to(b) for a in locations.values() for b in locations.values()):
                raise ToolError("Dispatch direct children in one batch. Their paths cannot overlap.")
            recommissioned = []
            try:
                for path, location in locations.items():
                    if self.work.retired(path) and location not in self.locks:
                        try:
                            self.take_directory_lock(location)
                        except RuntimeError as exc:
                            raise ToolError(str(exc)) from None
                        recommissioned.append(self.agents[path])
                new_paths = locations.keys() - self.agents.keys()
                new_directories = [location for path, location in locations.items() if path in new_paths]
                if new_directories:
                    for member in self.attach_subtrees(new_directories, agent):
                        # A new child can bind once the current batch has saved the parent checkpoint.
                        if not (structured and member.path in locations and not member.rows):
                            self.bind_context(member)
                        if member.path not in locations:
                            self.restore_wake(member)
                reparented = False
                for path in locations:
                    member = self.agents[path]
                    if self.work.retired(path) and member.parent != agent.path:
                        member.parent = agent.path
                        reparented = True
                if reparented:
                    self.save_agents()
                targets = [(self.agents[path], task, why, op, goal) if structured else (self.agents[path], task, why)
                           for path, task, why, op, goal in prepared]
                checkpoint = (compact.strip() if compact is not None and
                              (not structured or any(op == "run" for _, _, _, op, _ in prepared)) else None)
                accepted = self.work.append_batch(agent, targets, structured=structured,
                                                  checkpoint=checkpoint, reason=reason, brief_paths=brief_paths)
            except BaseException:
                for member in recommissioned:
                    if self.work.retired(member.path):
                        self.release_retired_lock(member)
                raise
            for path in locations:
                if not self.work.retired(path):
                    self.bind_context(self.agents[path])
            if structured:
                self.bind_context(agent)
                results = []
                for (path, _, version), (_, _, _, operation, goal) in zip(accepted, prepared, strict=True):
                    label = self.relative_agent_path(agent, path)
                    if operation != "decommission" and self.agents[path].requires_tool_review:
                        kind = "Checkpoint request" if operation == "compact" else "Assignment"
                        results.append(f"{kind} #{version} recorded for {label}. It is paused pending operator "
                                       "review of interrupted tools. Operator input can resume it after review")
                    elif operation == "compact":
                        results.append(f"Checkpoint scheduled for {label} (#{version})")
                    elif operation == "decommission":
                        results.append(f"Decommissioned idle Agent {label}")
                    else:
                        context = " (full goal)" if goal else ""
                        if path in new_paths and not goal:
                            context = " (brief only)" if path in brief_paths else " (upstream memory allowed)"
                        results.append(f"{label} #{version} assignment pending delivery{context}")
                result = "Accepted: " + ", ".join(results) + "."
                if wait_for_event and not self.work.dependencies(agent).get("subagents"):
                    result += " No direct child can currently wake you. Continue your assignment."
                return result
            receipt = ", ".join(f"{self.relative_agent_path(agent, path)} #{version} "
                                f"{task if task in COMMANDS else 'assignment pending delivery'}"
                                for path, task, version in accepted)
            return f"Accepted: {receipt}. Assigned work continues until delivery."

    def ring(self, agent, path, note=None):
        if not path.startswith("/") or "\\" in path or path.startswith("//"):
            raise ToolError("Use an absolute logical path, for example / or /engine.")
        if note is not None and (not isinstance(note, str) or len(note) > 400 or "\n" in note or "\r" in note):
            raise ToolError("Keep the optional note to one short line.")
        if any(part in {".", "..", ".git", ".praxis2"} for part in path.split("/")):
            raise ToolError("Use a canonical Agent path.")
        with self.changed:
            directory = (self.root / path.lstrip("/")).resolve(strict=True)
            if not directory.is_relative_to(self.root) or not directory.is_dir():
                raise ToolError("Target must be an existing directory in the workspace.")
            canonical = directory_key(self.root, directory)
            target = self.agents.get(canonical)
            if target is None:
                self.check_path(agent, directory)
                if any(a.directory.is_relative_to(directory) for a in self.agents.values()):
                    raise ToolError("Creating this Agent would change an existing parent relationship.")
                if not agent.summary:
                    raise ToolError("Compact your working memory with the assignment before ringing a new Agent.")
                try:
                    attached = self.attach_subtrees([directory], agent)
                except RuntimeError as exc:
                    raise ToolError(str(exc)) from None
                target = attached[0]
                self.processes.restore()
                for member in attached:
                    if member is not target:
                        self.bind_context(member)
                    self.restore_wake(member)
            if target.parent != agent.path and agent.parent != target.path:
                raise ToolError("Ring a direct parent or a direct child.")
            if target.paused:
                if target.requires_tool_review:
                    raise ToolError(f"{target.path} is paused after interrupted execution. Check effects and resume from the operator UI.")
                if target.parent != agent.path:
                    raise ToolError(f"{target.path} is paused. A fresh assignment from its parent or an operator can resume it.")
                target.resume()
            self.bind_context(target)
            content = f"Ring from Agent {agent.path}."
            if note and note.strip():
                content += f" Note: {note.strip()}"
            self.receive(target, content, "high", agent.path, kind="ring")
            return f"Wake scheduled for {target.path}."

    @staticmethod
    def display_text(entry):
        value = entry.get("content") or ""
        if not isinstance(value, str):
            value = "\n".join(part.get("text", "[image]") for part in value)
        calls = entry.get("tool_calls") or []
        if calls:
            value += "\n" + "\n".join(readable_args(call) for call in calls)
        return value

    def display_entry(self, agent, entry):
        source = entry.get("source")
        if not isinstance(source, str) or not source.startswith("/"):
            return entry
        label = self.relative_agent_path(agent, source)
        content = entry["content"]
        if entry.get("kind") == "ring" and isinstance(content, str):
            prefix = f"Ring from Agent {source}."
            if content.startswith(prefix):
                content = f"Wake from Agent {label}." + content[len(prefix):]
        return {**entry, "source_relative": label, "content": content}

    def trajectory_entry(self, agent, entry):
        if RESPONSES_REPLAY in entry:
            entry = {key: value for key, value in entry.items() if key != RESPONSES_REPLAY}
        entry = self.display_entry(agent, entry)
        if "source_relative" in entry:
            entry = {**entry, "source": entry["source_relative"]}
        content = entry.get("content")
        if entry["role"] == "tool" and isinstance(content, str):
            if match := re.fullmatch(r"error: (/\S*) owns this path\. Use (?:subagents|tasks) or message to coordinate\.", content):
                label = self.relative_agent_path(agent, match[1])
                return {**entry, "content": f"error: {label} owns this path. Assign changes to that Agent with tasks."}
            if entry.get("name") == "ring" and (match := re.fullmatch(r"Wake scheduled for (/.*)\.", content)):
                label = self.relative_agent_path(agent, match[1])
                return {**entry, "content": f"Wake scheduled for {label}."}
        return entry

    def compact_turn_text(self, agent, rows):
        assistant = rows[0] if rows else {}
        results = {entry.get("tool_call_id"): entry["content"] for entry in rows[1:] if entry["role"] == "tool"}
        parts = [assistant["content"]] if assistant.get("content") else []
        rings = []
        for call in assistant.get("tool_calls", []):
            name = call["function"]["name"]
            result = results.get(call["id"], "Outcome unknown: interrupted tool record.")
            if name == "ring" and result.startswith("Wake scheduled for "):
                path = result.removeprefix("Wake scheduled for ").removesuffix(".")
                rings.append(self.relative_agent_path(agent, path) if path.startswith("/") else path)
            elif name in {"tasks", "subagents"}:
                parts.append(f"{name} → {result}")
            else:
                parts.append(f"{readable_args(call)} → {result}")
        if not self.work.states or rings or any(call.get("function", {}).get("name") == "ring"
                                                for call in assistant.get("tool_calls", [])):
            parts.insert(0, "Rings actually sent in this compacted turn: " + (", ".join(rings) if rings else "none"))
        return "\n".join(parts)

    def system_prompt(self, agent):
        sections = [f"Your working directory is {agent.directory}.",
                    "Workspace instructions are listed from highest to lowest priority."]
        for path, instructions in agent.instruction_sources:
            fence = "`" * max(4, 1 + max((len(run) for run in re.findall(r"`+", instructions)), default=0))
            sections.append(f"AGENTS.md — {path}\n{fence}\n{instructions}\n{fence}")
        if agent.path == "/" and self.entry_skill:
            sections.append("Use the skill explicitly selected by the user in the first user message.")
        return "\n\n".join(sections)

    def requires_project_completion(self, agent):
        return (self.require_project_completion_marker and self.project_scope_state is not None
                and agent.path.count("/") == 1 and agent.parent == "/")

    def project_requires_goal(self, agent):
        return self.requires_project_completion(agent) and agent.project_completion_commit is None

    def tool_specs(self, agent, *, inspect=False):
        specs = INSPECTION_SPECS if inspect else SPECS
        result = []
        for tool in specs:
            function = tool["function"]
            if function["name"] in {"search", "fetch"} and not getattr(self.model, "official", False):
                continue
            if function["name"] == "message_parent" and agent.parent is None:
                continue
            if function["name"] == "schedule_projects" and (agent.path != "/" or self.project_scope_state is None):
                continue
            if function["name"] == "compact":
                parameters = function["parameters"]
                if self.requires_project_completion(agent):
                    description = (function["description"] + "\nFor the full portfolio goal, set completion_commit "
                                   "to the full Git commit ID of the published result containing COMPLETION.md.")
                    tool = {**tool, "function": {**function, "description": description}}
                else:
                    properties = {key: value for key, value in parameters["properties"].items()
                                  if key != "completion_commit"}
                    tool = {**tool, "function": {**function, "parameters": {**parameters, "properties": properties}}}
            if function["name"] == "skill":
                tool = {**tool, "function": {**function, "description": function["description"] +
                                            "\nAvailable skills:\n" + (agent.skill_descriptions or "(none)")}}
            result.append(tool)
        return result

    @staticmethod
    def responses_reasoning(entry, records, index):
        if entry.get("reasoning_provider") == "responses":
            return True
        # Old Responses rows identify their source in the usage receipt after the tool batch.
        while index < len(records):
            receipt = records[index]
            if receipt.get("kind") == "usage":
                return str((receipt.get("usage") or {}).get("model", "")).startswith("gpt-")
            if receipt["role"] == "assistant" or (receipt["role"] == "user" and receipt.get("kind") != "tool_image"):
                return False
            index += 1
        return False

    def project_attachment_parts(self, parts):
        projected = []
        for part in parts:
            if part["type"] == "image_url" and (url := part["image_url"]["url"]).startswith("data:"):
                # Keep only digests and verdicts. The URI itself can be several MB.
                fingerprint = sha256(url.encode("utf-8")).digest()
                if fingerprint not in self._image_checks:
                    if len(self._image_checks) >= 2048:
                        self._image_checks.clear()
                    self._image_checks[fingerprint] = inline_image_error(url)
                if error := self._image_checks[fingerprint]:
                    part = {"type": "text", "text": f"Saved image omitted: {error}"}
            projected.append(part)
        return projected

    def messages(self, agent, *, projected_user_rows=None, categories=None, native_replay=False):
        result = [{"role": "system", "content": self.system_prompt(agent)}]
        entry_skill = self.entry_skill if agent.path == "/" else None
        records = agent.rows
        start = agent.summary_version - 1 if agent.summary_version else 0
        binding = records[agent.binding_index] if agent.binding_index is not None and agent.binding_index >= start else None
        index = start
        if records and records[index]["role"] == "compact":
            marker = records[index]
            index += 1
            block = []
            while index < len(records) and records[index].get("compact_version") == marker["version"]:
                block.append(records[index])
                index += 1
            body = self.context_text(agent.path, (binding or marker)["snapshot"], marker["content"], marker["time"])
            tools = [entry for entry in block if entry["role"] != "user"]
            receipt = self.compact_turn_text(agent, tools)
            if agent.parent is not None and agent.path not in self.work.states:
                rung = agent.parent_rung_at_compact or any(agent.is_parent_ring(entry) for entry in tools)
                status = "at least one confirmed" if rung else "none"
                parent = self.relative_agent_path(agent, agent.parent)
                body += f"\n\nParent ring ({parent}) for this assignment as of this checkpoint: {status}."
            body += "\n\nFrom the compacted turn:\n" + receipt
            if entry_skill:
                body = entry_skill + "\n\n" + body
            images = [part for entry in block if entry["role"] == "user"
                      for part in entry["content"] if part["type"] == "image_url"]
            if categories is not None:
                categories[len(result)] = "compact"
            content = self.project_attachment_parts([{"type": "text", "text": body}, *images]) if images else body
            result.append({"role": "user", "content": content})
        elif binding:
            body = self.context_text(agent.path, binding["snapshot"])
            if entry_skill:
                body = entry_skill + "\n\n" + body
            if categories is not None:
                categories[len(result)] = "event"
            result.append({"role": "user", "content": body})
        elif entry_skill:
            result.append({"role": "user", "content": entry_skill})
        skipped_updates = agent.superseded_updates(index)
        skipped_updates.update(agent.superseded_confirmations)
        initial_tasks = set()
        initial_memory = {}
        initial_through = 0
        if agent.summary_version is None and binding and binding.get("initial"):
            snapshot = binding["snapshot"]
            initial_tasks = {task["id"] for task in snapshot["work"]["tasks"]}
            initial_memory = {member["path"]: member["summary_version"] or 0
                              for member in snapshot["agents"] if not member.get("summary_indexed")}
            initial_through = agent.binding_index
        prior_reads = {}
        process_calls = {}
        remaining = enumerate(records.range(index, len(records)), start=index + 1)
        upcoming = next(remaining, None)
        while upcoming is not None:
            index, entry = upcoming
            upcoming = next(remaining, None)
            kind = entry.get("kind")
            if (index - 1 in skipped_updates or entry.get("covered_by_compact") or entry["role"] in {"_meta", "tool"}
                    or kind in {"initial_context", "context_binding", "agent_status", "process_status",
                                "batch_stats", "related_memory", "related_process", "work_release"}):
                continue
            if ((kind == "task_assignment" and entry.get("task_id") in initial_tasks) or
                    (kind == "memory" and index <= initial_through and (version := entry.get("version")) is not None
                     and version <= initial_memory.get(entry.get("source"), -1))):
                continue
            if kind in {"ring", "task_delivery"}:
                entry = self.display_entry(agent, entry)
            message = {key: value for key, value in entry.items() if key in MODEL_FIELDS}
            if isinstance(self.model, RoutedModel) and native_replay and REASONING_ROUTE in entry:
                message[REASONING_ROUTE] = entry[REASONING_ROUTE]
            if native_replay and RESPONSES_REPLAY in entry:
                message[RESPONSES_REPLAY] = entry[RESPONSES_REPLAY]
            if self.model.mode != "keep" or (
                getattr(self.model, "deepseek", False) and message.get("reasoning_content")
                and self.responses_reasoning(entry, records, index)
            ):
                message.pop("reasoning_content", None)
            if kind == "input" and "task_time" in entry:
                message["content"] = f"task update {display_time(entry['task_time'])}: {message['content']}"
            if entry["role"] == "user" and kind == "input" and entry.get("source") == "supervisor":
                message["content"] = "Automated supervisor message:\n" + message["content"]
            if kind == "supervisor_note":
                message["content"] = "Automated supervisor observation:\n" + message["content"]
            if kind == "task_delivery":
                message["content"] = self.project_task_delivery(entry)
            if kind == "tool_image":
                message["content"] = self.project_attachment_parts(entry["content"])
            if kind == "process" and (release_start := entry.get("process_release_start")) is not None:
                if launch := process_calls.get(entry.get("call_id")):
                    message["content"] = self.project_process_exit(
                        entry["content"], release_start, launch, pid=entry.get("pid"))
            if categories is not None and entry["role"] == "user" and kind not in {None, "input"}:
                categories[len(result)] = "event"
            result.append(message)
            if projected_user_rows is not None and index > agent.input_through and entry["role"] == "user":
                projected_user_rows.append(index)
            if entry["role"] == "assistant" and entry.get("tool_calls"):
                tools = {}
                while upcoming is not None and upcoming[1]["role"] == "tool":
                    _, record = upcoming
                    tools[record["tool_call_id"]] = {key: value for key, value in record.items() if key in MODEL_FIELDS}
                    upcoming = next(remaining, None)
                for call in entry["tool_calls"]:
                    receipt = tools.get(call["id"], {"role": "tool", "tool_call_id": call["id"],
                                                   "content": "Interrupted. Actual effects unknown; inspect state before retrying."})
                    if call["function"]["name"] == "read":
                        receipt = self.project_read_receipt(call, receipt, prior_reads)
                    elif call["function"]["name"] == "process":
                        process_calls[call["id"]] = call
                    result.append(receipt)
        return result

    @staticmethod
    def project_process_exit(content, release_start, launch, *, pid=None):
        if not isinstance(content, str) or not content.endswith("\n" + RELEASE):
            return content
        output, release = content[:release_start], content[release_start:]
        marker = "\nStarted with: "
        if not release.startswith(marker):
            return content
        params, _, rest = release[len(marker):].partition("\n")
        if len(params) < REFERENCE_MIN_CHARS:
            return content
        try:
            original = json.loads(launch["function"]["arguments"])
            started = json.loads(params)
        except (KeyError, TypeError, ValueError):
            return content
        if (not isinstance(original, dict) or not isinstance(started, dict)
                or original.get("action", "spawn") != "spawn"):
            return content
        expected_name = original.get("name")
        if expected_name is None and isinstance(pid, int):
            expected_name = str(pid)
        if expected_name is None or started.get("name") != expected_name:
            return content
        shared = []
        for key in ("argv", "stdin"):
            value = started.get(key)
            if (value is not None and value == original.get(key)
                    and len(json.dumps(value, ensure_ascii=False)) >= REFERENCE_MIN_CHARS):
                shared.append(key)
                del started[key]
        if not shared:
            return content
        return (output + marker + json.dumps(started, ensure_ascii=False)
                + f"\nOriginal process call {launch['id']} above contains {', '.join(shared)}.\n" + rest)

    @staticmethod
    def project_task_delivery(entry):
        content = entry["content"]
        label = entry.get("source_relative")
        if not label or not (task_ids := entry.get("task_ids")):
            return content
        marker = f"\n\n{label}'s final working memory:\n"
        offset = entry.get("memory_offset")
        if offset is None:
            # Older receipts embedded both the original assignments and the final memory.
            offset = content.find(marker)
            if offset < 0:
                return content
            offset += len(marker)
        tasks = ", ".join(f"#{task_id}" for task_id in task_ids)
        status = entry.get("task_status", "delivered")
        memory = "working memory" if entry.get("partial_delivery") else "final working memory"
        return (f"Agent {label} {status} assignments {tasks}. Original assignments: history(task_id=...).\n\n"
                f"{label}'s {memory}:\n{content[offset:]}")

    @staticmethod
    def project_read_receipt(call, receipt, prior_reads):
        content = receipt["content"]
        if not isinstance(content, str):
            return receipt
        try:
            args = json.loads(call["function"]["arguments"])
            args.pop("reason", None)
            key = json.dumps(args, sort_keys=True, ensure_ascii=False)
        except (ValueError, TypeError, AttributeError, KeyError):
            return receipt
        previous = prior_reads.pop(key, None)
        if len(content) < REFERENCE_MIN_CHARS or content.startswith("error:"):
            return receipt
        if previous and previous["content"] == content:
            prior_reads[key] = previous
            return {**receipt, "content": f"Same read result as tool call {previous['tool_call_id']} above."}
        prior_reads[key] = receipt
        return receipt

    def parse_calls(self, assistant, directory):
        parsed = []
        seen = set()
        for call in assistant.get("tool_calls", []):
            try:
                call_id = call["id"]
                function = call["function"]
                name = function["name"]
                if not isinstance(call_id, str) or not call_id or call_id in seen:
                    raise ValueError("invalid or repeated tool-call ID")
                if not isinstance(name, str):
                    raise ValueError("invalid tool name")
                seen.add(call_id)
                try:
                    raw = function["arguments"]
                    try:
                        args = json.loads(raw, object_pairs_hook=unique_tool_fields)
                    except json.JSONDecodeError as exc:
                        if (not exc.msg.startswith("Invalid control character")
                                or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", exc.doc)):
                            raise
                        args = json.loads(raw, strict=False, object_pairs_hook=unique_tool_fields)
                        call = {**call, "function": {**function, "arguments": json.dumps(args, ensure_ascii=False)}}
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be an object")
                    if name == "process":
                        recovered = recover_process_options(args, directory)
                        if recovered is not args:
                            args = recovered
                            call = {**call, "function": {**function, "arguments": json.dumps(args, ensure_ascii=False)}}
                except json.JSONDecodeError as exc:
                    args = f"Invalid JSON in {name} arguments at line {exc.lineno}, column {exc.colno}: {exc.msg}."
                    if "escape" in exc.msg.lower():
                        args += " JSON strings need two backslashes for a literal backslash."
                        if name == "edit":
                            args += " Use literal=true when replacing copied text without a regex."
                except ToolError as exc:
                    args = f"{name} arguments: {exc}"
                except (ValueError, KeyError, TypeError):
                    args = f"{name} arguments must be a JSON object."
            except (ValueError, KeyError, TypeError) as exc:
                raise ModelError(f"Invalid tool call: {exc}") from None
            parsed.append((call, call_id, name, args))
        return parsed

    def invoke(self, agent, workspace, call_id, name, args):
        name = LEGACY_TOOL_NAMES.get(name, name)
        if isinstance(args, str):
            raise ToolError(args)
        if name not in METHODS:
            raise ToolError(f"Unknown tool: {name}")
        args = dict(args)
        reason = self.check_reason(args.pop("reason", ""))
        if name == "compact":
            args.setdefault("compact", args.pop("summary", None))
        if name == "grep":
            if "glob" in args:
                if "globs" in args:
                    raise ToolError("Supply the search paths once, using globs.")
                glob = args.pop("glob")
                args["globs"] = [glob] if isinstance(glob, str) else glob
        if (name == "process" and "chars" in args and type(args.get("output_chars")) is int
                and default_process_action(args.get("action"), args.get("argv")) == "spawn"):
            # Some provider transcripts send an extra chars field alongside the documented
            # output limit. It does not select the command or change the stored log.
            args.pop("chars")
        if name == "write" and "content" in args:
            if "text" in args:
                raise ToolError("Supply whole-file text once, using text.")
            args["text"] = args.pop("content")
        if name == "message_parent" and set(args) != {"content"}:
            raise ToolError("Provide nonempty message content of at most 8,000 characters.")
        if name == "tasks":
            if "tasks" not in args:
                raise ToolError("Supply tasks as a list, empty for direct child status. "
                                "To save memory alone, use compact.")
            if "compact" in args:
                if "own_memory" in args:
                    raise ToolError("Supply your checkpoint once, using own_memory.")
                args["own_memory"] = args.pop("compact")
        if name == "feedback":
            args.setdefault("name", None)
            args.setdefault("content", None)
        handler = getattr(workspace, name)
        check_tool_arguments(name, args, METHODS[name], handler)
        if name == "skill":
            skill_name = args.get("name")
            if isinstance(skill_name, str) and (skill_name in agent.loaded_skills
                                                or (agent.parent is None and self.entry_skill_info
                                                    and skill_name == self.entry_skill_info["name"])):
                return f'Skill "{skill_name}" is already loaded in the current context.'
            response = handler(**args)
            return ToolResult(response, loaded_skill=args["name"])
        if name == "process":
            args["call_id"] = call_id
        if name in REASONED_TOOLS:
            args["reason"] = reason
        return handler(**args)

    @staticmethod
    def repeated_output_limits(records):
        failures = 0
        for entry in reversed(records[-80:]):
            kind = entry.get("kind")
            if kind == "input" or (kind == "usage" and (entry.get("usage") or {}).get("tool_calls") == 0):
                return False
            if kind == "output_limit":
                failures += 1
                if failures >= 2:
                    return True
        return False

    def discard_superseded_turn(self, agent, assistant, usage, started):
        state = self.work.states.get(agent.path)
        invalid = any(entry.get("kind") == "work_confirmation_invalid" for entry in agent.pending)
        if not invalid and not (state and state.stop):
            return False
        usage.update(follow=False, work_ms=round((time.monotonic() - started) * 1000))
        note = "The confirmation reply was superseded by new input" if invalid else "Tool execution superseded by stop"
        self.append(agent, [row("_meta", note, kind="usage", usage=usage,
                                model_reply=assistant, run_started_ms=agent.turn_started_ms)])
        agent.usage = usage
        return True

    def discard_unavailable_turn(self, agent, assistant=None, usage=None):
        if not self.work.assignment_directory_unavailable(agent.path) and agent.log_file.parent.is_dir():
            return False
        with self.changed:
            if (root := self.agents["/"]) is not agent and root.log_file.parent.is_dir() and (assistant or usage):
                self.append(root, [row("_meta", "Agent storage became unavailable during a model turn.",
                                       kind="unavailable_reply", source=agent.path, model_reply=assistant, usage=usage)])
            if (self.work.open_directory_assignment(agent.path) is not None
                    and self.work.directory_is_missing(agent.directory)
                    and self.work.record_assignment_directory(agent.path, True)):
                self.work.save((agent.path,))
            self.work.deliver()
        return True

    def perform_turn(self, agent, messages, input_through, *, inspect=False, categories=None,
                     projected_user_rows=None, forced=None, cutoff=0):
        started = time.monotonic()
        started_at = time.time_ns() // 1_000_000
        tools = [] if forced else self.tool_specs(agent, inspect=inspect)
        short_retry = agent.short_retry or self.repeated_output_limits(agent.rows)
        try:
            route_options = ({"project": agent.path, "can_attempt": lambda: not self.turn_draining(agent.path) and not self.stop_event.is_set()}
                             if isinstance(self.model, RoutedModel) else {})
            assistant, usage = self.model.complete(messages, tools, short_retry=short_retry, **route_options)
        except ModelError as exc:
            if exc.usage is not None:
                if (not isinstance(exc, (CredentialsUnavailable, InsufficientBalance)) and
                        not exc.usage.get("native_replay_retry_usage_unavailable")):
                    self.accept_balance_probe(agent)
                exc.usage["context_parts"] = context_parts(messages, tools, categories)
            if forced and exc.output_limited:
                exc.retryable = True
            raise
        else:
            self.accept_balance_probe(agent)
        native_replay = usage.pop(RESPONSES_REPLAY, None)
        if self.discard_unavailable_turn(agent, assistant, usage):
            return False
        usage["input_through"] = input_through
        if projected_user_rows is not None:
            usage["projected_user_rows"] = projected_user_rows
        usage["started_at_ms"] = started_at
        usage["context_parts"] = context_parts(messages, tools, categories)
        if forced:
            return self.save_forced_turn(agent, assistant, usage, started, forced)
        with self.changed:
            if self.discard_superseded_turn(agent, assistant, usage, started):
                return False
        try:
            calls = self.parse_calls(assistant, agent.directory)
            if inspect and any(name not in INSPECTION_METHODS for _, _, name, _ in calls):
                raise ModelError("The model requested a tool outside this read-only inspection.")
        except ModelError as exc:
            with self.changed:
                if self.discard_superseded_turn(agent, assistant, usage, started):
                    return False
            exc.usage = usage
            exc.reply = assistant
            raise
        usage["assistant_text_chars"] = len(assistant["content"].strip())
        usage["tool_calls"] = len(calls)
        usage["compacted"] = False
        if self.stop_event.is_set():
            return False
        starting_version = agent.summary_version
        changes = [recovery_call(name, args) for _, _, name, args in calls if tool_changes_workspace(name, args)]
        with self.changed:
            if self.discard_superseded_turn(agent, assistant, usage, started):
                return False
            if not calls and (not usage["assistant_text_chars"] or
                              (agent.stop_confirmation and not usage.get("terminal_public_text", True))):
                raise ModelError("The model returned neither a reply nor tools.", empty_reply=True, usage=usage,
                                 reply=assistant)
            if calls:
                agent.stop_confirmation = None
            if changes:
                planned = limit_text("\n".join(changes), 0, 2400, hint="More tool calls were requested in this batch.")
                self.append(agent, [row("_meta", planned, kind="tools_started")])
        retained = []
        result = []
        workspace = WorkspaceTools(self, agent, task_cutoff=cutoff, single_call=len(calls) == 1)
        ratio = (usage.get("prompt_tokens") or 0) / usage.get("context_window", self.model.window)
        result_budget = min(self.max_result_chars, 7000) if ratio >= self.hard else self.max_result_chars
        remaining = result_budget
        loaded_in_batch = set()
        images = []
        wait_for_event = False
        child_wait = False
        checkpoint_wait = False
        tool_failed = False
        spawned = 0
        running_log_read = None
        wait_on_log = False
        for call, call_id, name, args in calls:
            if self.discard_unavailable_turn(agent, assistant, usage):
                return False
            billing = None
            feedback = None
            try:
                with self.changed:
                    if (state := self.work.states.get(agent.path)) and state.stop:
                        raise ToolError("The current work is stopping.")
                response = self.invoke(agent, workspace, call_id, name, args)
            except (OSError, ToolError, TypeError, ValueError, KeyError, re.error) as exc:
                response = f"error: {exc}"
                tool_failed = True
            else:
                if name == "compact":
                    checkpoint_wait |= response is True or args.get("wait_for_event") is True
                    continue
                child_wait |= name == "tasks" and args.get("wait_for_event") is True
                wait_for_event |= ((name == "process" and args.get("wait_for_event") is True) or
                                   (name == "start_process" and args.get("wait_for_exit") is True))
                if name == "process" and args.get("action", "spawn") == "spawn":
                    spawned += 1
            retained.append(call)
            tool_meta = {}
            if isinstance(response, ToolResult):
                billing = response.billing_nano
                feedback = response.feedback
                if (skill := response.loaded_skill) is not None:
                    if skill in loaded_in_batch:
                        response.text = f'Skill "{skill}" is already loaded in the current context.'
                    elif len(response.text) <= remaining:
                        tool_meta["loaded_skill"] = skill
                        loaded_in_batch.add(skill)
                    else:
                        if len(response.text) <= result_budget:
                            hint = "Retry skill by itself."
                        elif len(response.text) <= self.max_result_chars:
                            hint = "Save a checkpoint with compact, then retry skill."
                        else:
                            hint = "The skill exceeds the tool result budget even on its own."
                        response.text = f'error: Skill "{skill}" was not loaded. {hint}'
                        tool_failed = True
                if len(calls) == 1 and response.running_log is not None:
                    selection = {key: value for key, value in args.items() if key not in {"file", "reason"}}
                    running_log_read = (response.running_log, selection, response.text)
                    if not projected_user_rows and running_log_read == agent.last_running_log_read:
                        wait_on_log = response.running_log_has_deadline
                        if wait_on_log:
                            response.text += "\nThe log read is unchanged. Waiting for the next event."
                        else:
                            response.text += ("\nThe log read is unchanged. Continue the interaction or use "
                                              "process(action=\"status\", name=..., wait_for_event=true) "
                                              "if the command can finish on its own.")
                text = response.text
                if response.image:
                    if ratio >= self.extreme:
                        text += (" [The read-only context is too full to attach this image.]" if inspect else
                                 " [Image deferred until after the context checkpoint. Read this file again afterward.]")
                    elif images:
                        text += " [One image per tool batch. Read this file on its own to see it.]"
                    else:
                        images.append({"type": "image_url", "image_url": {"url": response.image}})
                response = text
            if remaining <= 0:
                rendered = limit_text(str(response), 0, 220, hint="Read a narrower range to see details.")
            else:
                rendered = limit_text(str(response), 0, max(200, remaining))
            remaining -= len(rendered)
            if billing is not None:
                tool_meta["billing_nano"] = billing
            if feedback is not None:
                tool_meta["feedback"] = feedback
            result.append(row("tool", rendered, tool_call_id=call_id, name=name, **tool_meta))
        if images:
            result.append(row("user", [{"type": "text", "text": "Image from the preceding read call:"}, *images],
                              kind="tool_image"))
        agent.last_running_log_read = None if wait_on_log else running_log_read
        usage["work_ms"] = round((time.monotonic() - started) * 1000)
        with self.changed:
            if self.discard_unavailable_turn(agent, assistant, usage):
                return False
            if not calls and self.discard_superseded_turn(agent, assistant, usage, started):
                return False
            if child_wait:
                wait_for_event |= bool(self.work.dependencies(agent).get("subagents"))
            checkpoint_wait_unavailable = False
            if checkpoint_wait and not (tool_failed or wait_for_event or wait_on_log):
                state = self.work.states.get(agent.path)
                wait_for_event = (not state or not state.tasks or agent.wake_at is not None
                                  or self.work.can_wait(agent))
                checkpoint_wait_unavailable = not wait_for_event
            follow = bool(calls) and (tool_failed or not (wait_for_event or wait_on_log))
            usage["follow"] = follow
            usage["compacted"] = agent.summary_version != starting_version
            assistant.pop("tool_calls", None)
            if retained:
                assistant["tool_calls"] = retained
            if retained or assistant["content"] or assistant.get("reasoning_content") or not usage["compacted"]:
                result.insert(0, {**row("assistant", assistant["content"]), **assistant})
                if native_replay is not None and not usage["compacted"]:
                    result[0][RESPONSES_REPLAY] = native_replay
            if usage["compacted"]:
                for entry in result:
                    entry["compact_version"] = agent.summary_version
            result.append(row("_meta", "", kind="usage", usage=usage, run_started_ms=agent.turn_started_ms))
            if checkpoint_wait_unavailable:
                detail = "Continue from the checkpoint, or schedule a reminder to check a concrete dependency."
                dependencies = self.work.dependencies(agent)
                if dependencies.get("paused_subagents"):
                    detail += " Paused children cannot wake you on their own. Inspect, resume, reassign, or withdraw their work."
                if dependencies.get("processes"):
                    detail += (" A preview or a command without a pending deadline may stay open. "
                               "Keep working with the preview, or wait explicitly for a finite command with process status.")
                result.append(row("user", "Checkpoint saved. This assignment has no event to wait for. " + detail,
                                  kind="checkpoint_wait_unavailable", source="harness", priority=None))
            self.append(agent, result)
            agent.usage = usage
            if follow and spawned == len(calls) and agent.grace_due is None:
                # Give quick exits the usual event collection window before requesting another model turn.
                self.schedule(agent, self.high_delay, debounce=True)
            follow = self.after_turn(agent, assistant, calls, inspect, cutoff, follow)
            current_tokens = usage.get("prompt_tokens")
            focused = ratio >= self.soft or 0 < self.focused_tokens <= (current_tokens or 0)
            economic = ratio >= self.economic or 0 < self.economic_tokens <= (current_tokens or 0)
            if ratio >= self.extreme and not inspect and agent.summary_version == starting_version and not usage["compacted"]:
                agent.forced = "compact" if follow else "pressure"
                self.receive(agent, "[EXTREME] The context is nearly full.",
                             "high", "harness", kind="context_extreme")
                follow = True
            elif (focused or economic) and not usage["compacted"] and calls:
                band = "degrade" if ratio >= self.hard else "economic" if economic else "focused"
                next_step = {
                    "focused": "Consider saving memory at a natural checkpoint.",
                    "economic": "Cached input can still be billed each round. Save memory when you finish a phase "
                                "or before you open a new line of work.",
                    "degrade": "Finish the check already in progress, then use compact before starting new work. "
                               "Save the decisions, evidence, and next action you need to resume.",
                }[band]
                if inspect:
                    next_step = "Finish your read-only answer from the evidence you have."
                elif economic and (state := self.work.states.get(agent.path)):
                    note_chars = sum(len(note["content"]) for note in state.memories.values() if not note["period"])
                    if note_chars >= PRIVATE_NOTE_INLINE_CHARS:
                        next_step += (f" Your private notes hold {note_chars:,} characters."
                                      " Large collections are indexed in the next checkpoint."
                                      " Review which notes still matter and keep active reminders.")
                warning = f"[{band.upper()}] Last input was {current_tokens:,} tokens ({ratio:.0%} of the window). {next_step}"
                kind = f"context_{band}"
                if kind not in agent.context_bands:
                    agent.context_bands.add(kind)
                    self.receive(agent, warning, None, "harness", kind=kind)
        return follow

    def save_forced_turn(self, agent, assistant, usage, started, forced):
        text = (assistant.get("content") or "").strip()
        if not text or assistant.get("tool_calls") or not usage.get("terminal_public_text", True):
            raise ModelError("The required checkpoint did not return a complete tool-free reply.",
                             retryable=True, empty_reply=True, usage=usage, reply=assistant)
        with self.changed:
            state = self.work.states.get(agent.path)
            request = state.commands[0] if forced == "work_compact" else None
            follow = forced == "compact" or (forced == "work_compact" and
                     (not request.get("requested") or (bool(state.tasks) and not self.work.can_wait(agent))))
            usage.update(compacted=True, follow=follow, tool_calls=0,
                         work_ms=round((time.monotonic() - started) * 1000), checkpoint=forced)
            reasoning = {key: assistant[key] for key in ("reasoning_content", "reasoning_provider", REASONING_ROUTE)
                         if key in assistant}
            self.append(agent, [row("assistant", assistant.get("content") or "", **reasoning),
                               row("_meta", "", kind="usage", usage=usage, run_started_ms=agent.turn_started_ms)])
            snapshot = self.snapshot(agent)
            if forced == "stop":
                # The stop closes old work. Queued assignments arrive only after the stop completes.
                snapshot["work"]["tasks"] = []
                self.work.finish_stop(agent, text, snapshot)
            else:
                requester = request["issuer"] if request and request.get("requested") else None
                version = self.compact(agent, text, snapshot, delivered_to=(requester,))
                if requester in self.agents:
                    target = self.agents[requester]
                    label = self.relative_agent_path(target, agent.path)
                    self.receive(target, f"Working memory from Agent {label}:\n{text}", "high", agent.path,
                                 kind="memory", version=version)
                if forced == "work_compact":
                    state.commands.pop(0)
                    self.work.save((agent.path,))
            agent.usage = usage
        return follow

    def after_turn(self, agent, assistant, calls, inspect, cutoff, follow):
        state = self.work.states.get(agent.path)
        if not state or not state.tasks or state.stop or inspect:
            return follow
        if (calls or state.commands or any(task["id"] > cutoff for task in state.tasks)
                or any(entry.get("priority") == "high" for entry in agent.pending)):
            agent.stop_confirmation = None
            return follow
        dependencies = self.work.dependencies(agent)
        goal = state.goal
        confirmation = "wait" if dependencies else "goal" if goal else "deliver"
        if dependencies.keys() == {"paused_subagents"}:
            confirmation = "blocked"
        if agent.stop_confirmation != confirmation:
            changed = agent.stop_confirmation is not None
            agent.stop_confirmation = confirmation
            if dependencies:
                prompt = ("You are proposing to wait. Active dependencies: "
                          + json.dumps(dependencies, ensure_ascii=False) + ".")
                if "paused_subagents" in dependencies:
                    prompt += ("\nPaused children cannot wake you on their own. Inspect their status and "
                               "decide whether to resume, reassign, or withdraw their work.")
                if confirmation == "blocked":
                    prompt += " There is no runnable dependency to wait for."
                if "processes" in dependencies:
                    prompt += ("\nYou can deliver once you have no active dependencies. "
                               "For a service you only need to keep available, "
                               'use process(action="background", name=...).')
                    if self.owner_parent(agent) is not None:
                        prompt += (' Use process(action="handoff", name=...) if your parent should manage it.')
                    prompt += " Keep waiting for processes whose results you still need."
                prompt += ("\nLook at your active assignments above. What can you investigate, verify, or prepare "
                           "now? Could you resequence independent work so less time is spent waiting? ")
                if "subagents" in dependencies:
                    prompt += ("If your next decision needs a child result and your saved working memory is current, "
                               "call tasks(tasks=[], wait_for_event=true) to yield until new input. ")
                prompt += ("If there is useful work, call a tool. Otherwise put your updated working memory in the "
                           "reply itself and use no tools, including compact or memory. Your assignments and other "
                           "active Harness-held items stay open.")
            elif confirmation == "goal":
                assignment_ids = ", ".join(f"#{task['id']}" for task in state.tasks)
                prompt = (f"Your full goal (#{goal['id']}) stays open. Check the actual outcome before closing it. "
                          f"To deliver the verified whole result, use only compact with all open IDs ({assignment_ids}) "
                          "and give the entry point, evidence, and consequential limits. "
                          "To deliver slices, select their IDs and continue the goal. "
                          "If useful work remains, take the next concrete step.")
            else:
                assignment_ids = ", ".join(f"#{task['id']}" for task in state.tasks)
                first, *updates = state.tasks
                grounding = []
                for task in (first, updates[-1]) if updates else (first,):
                    excerpt = self.assignment_preview(task, 320, 160)
                    body = excerpt["preview"] if "preview" in excerpt else task_text(task, include_time=False)
                    grounding.append(f"- #{task['id']}: {body}")
                if len(updates) > 1:
                    earlier = ", ".join(f"#{task['id']}" for task in updates[:-1])
                    grounding.append(f"- Other open assignments: {earlier}. Read with history(task_id=...).")
                prompt = (f"There are no active dependencies. A second reply without tools closes every open "
                          f"assignment ({assignment_ids}) and marks them done.\nYour own open assignments:\n"
                          + "\n".join(grounding) + "\n"
                          "A child's report is evidence for your work. Before you close your own assignment, "
                          "check what a person can now do or see because of the work and what remains open. "
                          "Deliver this way only when every listed assignment is resolved. ")
                if self.project_requires_goal(agent):
                    prompt += "These are slice assignments. The project needs a recorded full goal to finish. "
                if len(state.tasks) > 1:
                    prompt += ('If only some assignments are ready, call compact with completed_task_ids '
                               'for those IDs and include their acceptance evidence. ')
                prompt += (
                          "If you finished a slice and the larger outcome remains open, share the verified slice "
                          "with its owner and take the next independent step. Use a timer if a concrete external "
                          "condition needs rechecking.\n"
                          "If ready to deliver, use no tools. Write the checkpoint as your own working memory "
                          "for a future return to this directory. This is also the handoff to whoever assigned "
                          "the work. Give the verdict, the evidence link and any consequential limits or lessons. "
                          "Your assignments and all Harness-held notes will be "
                          "released on delivery. Carry forward any information from them you would need again.")
            if changed:
                prompt = "The active dependencies changed. The previous confirmation is invalid.\n" + prompt
            self.receive(agent, prompt, "high", "harness", kind="work_confirm", confirmation=confirmation)
            return True
        agent.stop_confirmation = None
        text = assistant["content"].strip()
        snapshot = self.snapshot(agent)
        if dependencies or confirmation == "goal":
            self.compact(agent, text, snapshot)
            return False
        snapshot["work"]["tasks"] = []
        self.work.finish(agent, "delivered", cutoff, text, snapshot)
        return False

    def run_scheduler(self):
        while not self.stop_event.is_set():
            credentials_hold = self.credentials_hold
            if credentials_hold is not None and not self.hold:
                try:
                    self.model.key()
                except CredentialsUnavailable:
                    with self.changed:
                        self.changed.wait_for(self.stop_event.is_set, timeout=CREDENTIALS_RECHECK_S)
                    continue
                with self.changed:
                    # A request already in flight may have rejected credentials during this check.
                    if self.credentials_hold is credentials_hold:
                        self.credentials_hold = None
                        self.revision += 1
                        self.changed.notify_all()
            with self.changed:
                if self.stop_event.is_set():
                    return
                if self.credentials_hold and not self.hold:
                    continue
                if self.non_probe_hold_reason or self.draining or self.balance_probe is not None:
                    self.changed.wait()
                    continue
                now = time.monotonic()
                if self.concurrency_resume_at > now:
                    self.changed.wait(self.concurrency_resume_at - now)
                    continue
                if self.concurrency_probe_at is not None and now >= self.concurrency_probe_at:
                    self.provider_turn_limit += 1
                    self.concurrency_probe_at = (now + CONCURRENCY_RECOVERY_S
                                                 if self.provider_turn_limit < self.turn_limit else None)
                free = self.provider_turn_limit - sum(agent.active for agent in self.agents.values())
                if free <= 0:
                    self.changed.wait(None if self.concurrency_probe_at is None else self.concurrency_probe_at - now)
                    continue
                if self.balance_retry_at is not None:
                    if self.balance_retry_at > now:
                        self.changed.wait(min(3600, self.balance_retry_at - now))
                        continue
                    free = 1
                started, next_due = self.schedule_ready_turns(now, free)
                if not started:
                    recovery_due = self.schedule_unsourced_work()
                    if recovery_due is not None:
                        next_due = min(next_due, recovery_due) if next_due is not None else recovery_due
                    self.changed.wait(None if next_due is None else max(0, next_due - time.monotonic()))

    def schedule_unsourced_work(self):
        """Restore a wake only for open assignments with no live event source."""
        candidates = [agent for agent in self.agents.values()
                      if (not agent.active and not agent.paused and agent.wake_at is None
                          and self.in_scheduling_scope(agent.path) and not self.turn_draining(agent.path)
                          and (state := self.work.states.get(agent.path)) is not None and state.tasks
                          and not (state.stop or state.commands or state.directory_missing))]
        if not candidates:
            return None
        states = self.agent_states()
        pending = {target.path for event in self.work.outbox
                   if event["priority"] in {"high", "low"} and (target := self.agents.get(event["path"])) is not None
                   and event["id"] not in target.work_receipts}
        ancestors = set()
        due = None
        now = time.monotonic()
        for agent in reversed(candidates):
            if agent.path in ancestors or states[agent.path]["status_reason"] != "unscheduled":
                continue
            ancestors.update(parent.path for parent in self.ancestors(agent))
            if agent.path in pending:
                continue
            if agent.storage_retry_at > now:
                due = min(due, agent.storage_retry_at) if due is not None else agent.storage_retry_at
                continue
            previous = agent.orphan_wake[2] if agent.orphan_wake is not None else 0
            # Give the first recovery a turn immediately. Repeated non-progress
            # backs off independently of provider retry and survives a restart.
            delay = min(1800, 60 * 2 ** min(previous - 1, 5)) if previous else 0
            try:
                self.receive(agent, "Your assignment is still open and nothing is scheduled to wake it. "
                             "Reassess the next step. Continue independently, resolve the dependency, "
                             "or set a concrete reminder that changes what you can do.",
                             None, "harness", kind="work_resume", retry_at=time.time() + delay, attempt=previous + 1)
            except OSError:
                LOG.debug("Could not record a recovery wake for %s; will retry.", agent.path, exc_info=True)
                agent.storage_retry_at = wake = now + DIRECTORY_CHECK_S
            else:
                self.schedule(agent, delay)
                wake = agent.wake_at
            due = min(due, wake) if due is not None else wake
        return due

    @staticmethod
    def project_selected(path, projects):
        return not projects or any(path == project or path.startswith(project + "/") for project in projects)

    def in_scheduling_scope(self, path):
        return self.project_selected(path, self.scheduling_projects)

    def turn_draining(self, path):
        projects = self.draining_to
        return self.draining or (
            projects is not None and not self.project_selected(path, projects)
        )

    def scheduled_wakes(self):
        for agent in self.agents.values():
            if not self.in_scheduling_scope(agent.path):
                continue
            due = agent.wake_at
            state = self.work.states.get(agent.path)
            stopping = state and state.stop and agent.forced != "stop"
            if (due is not None and not (agent.active or agent.paused or stopping or self.work.retired(agent.path))
                    and not self.work.assignment_directory_unavailable(agent.path)):
                yield agent, due

    def schedule_ready_turns(self, now, free):
        ready = []
        next_due = None
        for agent, due in self.scheduled_wakes():
            if self.draining_to is not None and not self.project_selected(agent.path, self.draining_to):
                continue
            if due <= now:
                ready.append((due, agent.path, agent))
            elif next_due is None or due < next_due:
                next_due = due
        started = 0
        for _, _, agent in sorted(ready):
            self.set_active(agent, True)
            if self.balance_retry_at is not None:
                self.balance_probe = agent
            self.workers.submit(self.execute_scheduled_turn, agent)
            started += 1
            if started == free:
                break
        return started, next_due

    def accept_balance_probe(self, agent):
        if self.balance_probe is agent:
            with self.changed:
                self.balance_probe = None
                self.balance_retry_at = None
                self.revision += 1
                self.changed.notify_all()

    def defer_storage_turn(self, agent):
        with self.changed:
            agent.storage_retry_at = time.monotonic() + DIRECTORY_CHECK_S
            if agent.queued_started_ms is None:
                agent.queued_started_ms = agent.turn_started_ms or agent.grace_started_ms or time.time_ns() // 1_000_000
            agent.turn_started_ms = None
            agent.grace_started_ms = None
            if self.balance_probe is agent:
                self.balance_probe = None

    def execute_scheduled_turn(self, agent):
        try:
            if self.stop_event.is_set():
                return
            if self.balance_probe is agent and hasattr(self.model, "account_balance"):
                balance = self.account_balance()
                if not balance.get("stale") and balance.get("available") is False:
                    return
            # A slow workspace should occupy only its worker slot, never the scheduler lock.
            try:
                storage_ready = agent.log_file.parent.is_dir()
            except OSError:
                storage_ready = False
            if not storage_ready:
                self.defer_storage_turn(agent)
                return
            self.run_turn(agent)
        except TrajectoryReadUnavailable:
            LOG.warning("Trajectory read for %s could not allocate filesystem memory. Retrying.", agent.path)
            self.defer_storage_turn(agent)
        except Exception:
            LOG.exception("Could not prepare a turn for %s", agent.directory)
            with self.changed:
                agent.paused = True
                agent.due = agent.grace_due = None
                agent.turn_started_ms = None
                agent.queued_started_ms = agent.grace_started_ms = None
                self.report_pause(agent, "The turn could not be prepared. Check the workspace and trajectory "
                                  "before resuming, or withdraw superseded assignments.")
        finally:
            with self.changed:
                if self.balance_probe is agent:
                    self.balance_probe = None
                    self.balance_retry_at = time.monotonic() + BALANCE_RETRY_S
                self.set_active(agent, False)
                self.release_locks_when_stopped()
                self.changed.notify_all()

    def run_turn(self, agent):
        with self.changed:
            if self.stop_event.is_set():
                return
            if agent.storage_retry_at:
                agent.grace_started_ms = None
            agent.storage_retry_at = 0.0
            deadline = agent.wake_at
            now = time.monotonic()
            if (deadline is None or deadline > now or self.non_probe_hold_reason or self.turn_draining(agent.path)
                    or self.concurrency_resume_at > now
                    or (self.balance_retry_at is not None and self.balance_probe is not agent)):
                if self.balance_probe is agent:
                    self.balance_probe = None
                return
            if (queued := agent.queued_started_ms) is not None:
                when = timestamp()
                if queued < milliseconds(when):
                    self.record_metadata(agent, "scheduled_wait", when, wait_started_ms=queued)
                agent.queued_started_ms = None
            agent.turn_started_ms = agent.grace_started_ms or time.time_ns() // 1_000_000
            # Local events can arrive after the last model outcome during a route wait.
            previous = agent.rows[agent.last_turn_row] if agent.last_turn_row is not None else {}
            waiting_for_route = previous.get("model_capacity_wait") or previous.get("route_wait")
            waiting = (self.model.recheck_wait(agent.path)
                       if isinstance(self.model, RoutedModel) and waiting_for_route else None)
            if waiting is None:
                self.bind_context(agent)
            self.flush(agent)
            projected_user_rows = []
            categories = {}
            forced = agent.forced
            cutoff = self.work.sequence
            if waiting is None:
                native_replay = getattr(self.model, "replay", None) == "native"
                messages = self.messages(agent, projected_user_rows=projected_user_rows, categories=categories,
                                         native_replay=native_replay)
                if forced:
                    instruction = ("Save your final working memory now. The assignment was stopped; report actual "
                                   "progress and open work." if forced == "stop" else
                                   "Save what you need to remember when you resume. "
                                   "Keep your decisions, evidence, constraints, and unresolved work.")
                    categories[len(messages)] = "event"
                    messages.append({"role": "user", "content": instruction +
                                     " Put the checkpoint directly in your response as plain text. Tools are unavailable."})
                agent.last_request = [
                    {key: value for key, value in message.items() if key not in {RESPONSES_REPLAY, REASONING_ROUTE}}
                    if RESPONSES_REPLAY in message or REASONING_ROUTE in message else message
                    for message in messages
                ] if native_replay else messages
            # Consume the wake and any forced checkpoint only after the request is ready.
            agent.due = None
            agent.grace_due = None
            agent.grace_started_ms = None
            agent.forced = None
            input_through = len(agent.rows)
            agent.input_through = input_through  # A subsequent event can arrive before this request's receipt.
            inspect = agent.inspect_assignment
        try:
            if waiting is not None:
                raise waiting
            follow = self.perform_turn(agent, messages, input_through,
                                       inspect=inspect, categories=categories,
                                       projected_user_rows=projected_user_rows, forced=forced, cutoff=cutoff)
        except ModelError as exc:
            with self.changed:
                run_started_ms = agent.turn_started_ms
                agent.turn_started_ms = None
                deferred = {}
                if isinstance(exc, CredentialsUnavailable):
                    self.interrupt_pending_grace()
                    self.credentials_hold = object()
                    deferred = {"credentials_unavailable": True, "balance_insufficient": False}
                elif isinstance(exc, InsufficientBalance):
                    self.interrupt_pending_grace()
                    self.balance_retry_at = time.monotonic() + BALANCE_RETRY_S
                    deferred = {"credentials_unavailable": False, "balance_insufficient": True}
                elif isinstance(exc, ConcurrencyLimit):
                    now = time.monotonic()
                    self.provider_turn_limit = min(self.provider_turn_limit, exc.limit)
                    if self.provider_turn_limit < self.turn_limit:
                        self.concurrency_probe_at = now + CONCURRENCY_RECOVERY_S
                    self.concurrency_resume_at = now + min(self.retry_delay, 5)
                    deferred = {"provider_concurrency_limit": exc.limit}
                if self.discard_unavailable_turn(agent, exc.reply, exc.usage):
                    return
                self.flush(agent)
                if deferred:
                    if isinstance(exc, (CredentialsUnavailable, InsufficientBalance)):
                        deferred["provider_hold"] = self.provider
                    agent.forced = forced
                    self.schedule(agent, 0)
                    self.append(agent, [row("_meta", str(exc), kind="error", paused=False,
                                            faults=agent.faults, short_retry=agent.short_retry,
                                            retry_checkpoint=forced, input_through=input_through,
                                            run_started_ms=run_started_ms, usage=exc.usage, **deferred)])
                    return
                if exc.usage:
                    agent.usage = exc.usage
                fresh_assignment = agent.assignment_index >= input_through
                transport = isinstance(exc, ModelTransportError)
                route_wait = isinstance(exc, RoutesWaiting) and not exc.usage
                previous = (agent.rows[agent.last_turn_row]
                            if route_wait and agent.last_turn_row is not None else {})
                repeated_wait = (previous.get("route_wait") and previous.get("content") == str(exc)
                                 and previous.get("retry_checkpoint") == forced
                                 and previous.get("capacity_available_at") == exc.available_at)
                transport_receipt = {}
                if transport:
                    if not repeated_wait:
                        agent.transport_faults += 1
                    delay = (max(0.1, exc.retry_at - time.time()) if isinstance(exc, RoutesWaiting)
                             else self.transport_retry_delay(agent))
                    agent.transport_retry_at = time.monotonic() + delay
                    transport_receipt = {"transport_faults": agent.transport_faults,
                                         "transport_retry_epoch": time.time() + delay}
                else:
                    agent.transport_faults = 0
                    agent.transport_retry_at = 0.0
                    agent.faults += 1
                retryable = transport or (exc.retryable and agent.faults <= 4 and not exc.overflow)
                if forced and not retryable:
                    agent.paused = True
                    agent.short_retry = False
                    if forced == "stop":
                        self.work.states[agent.path].stop["phase"] = "blocked"
                        self.work.save((agent.path,))
                elif fresh_assignment and not forced and not transport:
                    agent.resume()
                elif not forced and (exc.output_limited or exc.empty_reply) and agent.faults == 1:
                    agent.short_retry = True
                    if agent.stop_confirmation == "goal":
                        next_step = ("Continue the goal, or use compact with all open assignment IDs "
                                     "and a short verified final handoff.")
                    elif agent.stop_confirmation:
                        next_step = ("Your pending confirmation still applies. If ready to wait or deliver, "
                                     "write a shorter working checkpoint in your reply without tools. "
                                     "If useful work remains, take one concrete step.")
                    else:
                        next_step = ("Finish your read-only answer from the evidence you have."
                                     if inspect else "Take one small next step.")
                    spent = exc.usage or {}
                    reasoning = spent.get("reasoning_tokens")
                    completion = spent.get("completion_tokens")
                    reasoning_dominated = (exc.output_limited and type(reasoning) is int and type(completion) is int
                                           and 0 < reasoning <= completion and reasoning > completion - reasoning)
                    reasoning_only = reasoning_dominated and reasoning == completion
                    if exc.output_limited and not reasoning_only and not inspect and not agent.stop_confirmation:
                        reply_calls = (exc.reply or {}).get("tool_calls")
                        if not isinstance(reply_calls, list):
                            reply_calls = []
                        tool_names = {
                            name for call in reply_calls
                            if isinstance(call, dict) and isinstance(function := call.get("function"), dict)
                            and isinstance(name := function.get("name"), str)
                        }
                        if "tasks" in tool_names:
                            next_step = ("Send the highest-impact task update first. State the change in a short "
                                         "paragraph and cite the earlier assignment or evidence. Omit unchanged "
                                         "compact for open work. Send other updates in separate calls.")
                        elif tool_names & {"write", "edit"} or (not tool_names and not reasoning_dominated):
                            next_step += (" For a file change, write one small line range with overwrite=true "
                                          "and explicit start and end bounds, or edit one match. To add at the "
                                          "end, put only the new text in append. Preserve the rest of the file.")
                    failure = "was empty" if exc.empty_reply else "exhausted its output budget"
                    detail = (" The provider counted the whole budget as reasoning." if reasoning_only else
                              f" Reasoning used {reasoning:,} of {completion:,} output tokens." if reasoning_dominated
                              else "")
                    self.receive(agent, f"The previous answer {failure}.{detail} {next_step} No previous tools ran.",
                                 "high", "harness", kind="empty_reply" if exc.empty_reply else "output_limit")
                elif retryable:
                    agent.forced = forced
                    if exc.protocol_error or (forced and (exc.output_limited or exc.empty_reply)):
                        agent.short_retry = True
                    delay = 0 if transport else self.retry_delay
                    if exc.protocol_error and agent.faults == 1:
                        delay = 0
                    due = time.monotonic() + delay
                    agent.due = min(agent.due, due) if agent.due is not None else due
                    if str(exc).startswith("Invalid tool"):
                        self.receive(agent, str(exc), "high", "harness", kind="validation")
                else:
                    agent.paused = True
                    agent.short_retry = False
                rejected = {"model_reply": exc.reply} if exc.reply else {}
                if forced and retryable:
                    rejected["retry_checkpoint"] = forced
                if repeated_wait:
                    # The previous durable receipt can resume scheduling after a restart.
                    # The live timer carries the later check without another trajectory row.
                    return
                if isinstance(exc, RoutesWaiting) and not exc.draining:
                    transport_receipt.update(model_capacity_wait=True, capacity_available_at=exc.available_at)
                if route_wait:
                    transport_receipt["route_wait"] = True
                self.append(agent, [row("_meta", str(exc), kind="error", usage=exc.usage,
                                        paused=agent.paused, faults=agent.faults, short_retry=agent.short_retry,
                                        input_through=input_through, run_started_ms=run_started_ms,
                                        **rejected, **transport_receipt)])
                if agent.paused:
                    self.report_pause(agent)
            return
        except Exception as exc:
            with self.changed:
                run_started_ms = agent.turn_started_ms
                agent.turn_started_ms = None
                if self.discard_unavailable_turn(agent):
                    return
                LOG.exception("Agent %s failed", agent.path)
                self.flush(agent)
                self.append(agent, [row("_meta", f"{type(exc).__name__}: {exc}", kind="error", paused=True,
                                        requires_tool_review=True, input_through=input_through,
                                        run_started_ms=run_started_ms)])
                agent.paused = True
                agent.requires_tool_review = True
                agent.short_retry = False
                self.report_pause(agent)
            return
        with self.changed:
            agent.turn_started_ms = None
            if self.discard_unavailable_turn(agent):
                return
            self.flush(agent)
            agent.faults = 0
            agent.transport_faults = 0
            agent.transport_retry_at = 0.0
            agent.short_retry = False
            if follow:
                agent.due = time.monotonic()

    def wait_for_changes(self, cursor, timeout, *, path=None):
        """Observe durable project milestones without waking on ordinary tool activity."""
        with self.changed:
            branch = self.workspace_agent(path).path if path is not None else None

            def snapshot():
                projects = {}
                for name, agent in sorted(self.agents.items()):
                    if branch is None:
                        if name.count("/") != 1 or (name != "/" and not self.in_scheduling_scope(name)):
                            continue
                    elif name != branch:
                        continue
                    state = self.work.states.get(name)
                    project = {
                        "tasks": [task["id"] for task in state.tasks] if state else [],
                        "paused": agent.paused,
                        "retired": self.work.retired(name),
                        "waiting_since_row": agent.capacity_wait[0] if agent.capacity_wait is not None else None,
                        "available_at": agent.capacity_wait[1] if agent.capacity_wait is not None else None,
                        "resumed_at_row": agent.capacity_resumed,
                        "delivery_row": agent.last_delivery_row,
                        "own_delivery_row": agent.own_delivery_row,
                        "agent_message_row": agent.last_agent_message_row,
                        "route": agent.last_model_route,
                    }
                    if state is not None and (goal := state.goal) is not None:
                        project["goal_task_id"] = goal["id"]
                    projects[name.lstrip("/") or "."] = project
                observed = projects
                if branch is None:
                    # Observe project deliveries and messages sent to the workspace root.
                    # The snapshot can still include discussions internal to other projects.
                    observed = {name: {**project, "delivery_row": project["own_delivery_row"],
                                       "agent_message_row": project["agent_message_row"] if name == "." else None}
                                for name, project in projects.items()}
                current = sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest()
                return current, projects

            self.changed.wait_for(lambda: self.stop_event.is_set() or snapshot()[0] != cursor, timeout=timeout)
            current, projects = snapshot()
            return {"cursor": current, "changed": current != cursor, "stopping": self.stop_event.is_set(),
                    "projects": projects if current != cursor else {}}

    def wait_for_idle(self, timeout, *, summary=False, path=None):
        with self.changed:
            branch = self.workspace_agent(path).path if path is not None else None

        def in_scope(owner):
            if branch is None:
                return self.in_scheduling_scope(owner)
            return branch == "/" or owner == branch or owner.startswith(branch + "/")

        def idle():
            return not any(in_scope(record["agent"]) for record in self.processes.running.values()) and all(
                not agent.active and (agent.wake_at is None or agent.paused)
                and not self.work.active(agent.path)
                and not any(note["due"] is not None for note in self.work.view(agent, details=False)["memories"])
                for agent in self.agents.values()
                if in_scope(agent.path) and not self.work.retired(agent.path)
            )

        with self.changed:
            self.changed.wait_for(lambda: idle() or self.stop_event.is_set(), timeout=timeout)
            if summary or branch is not None:
                held = self.hold_reason is not None or self.stop_event.is_set()
                due = None if held else min((due for agent, due in self.scheduled_wakes()
                                             if in_scope(agent.path)), default=None)
                return {"workspace": str(self.root), "idle": idle(),
                        **({"path": branch.lstrip("/") or "."} if branch is not None else {}),
                        "active_turns": sum(agent.active for agent in self.agents.values()
                                            if in_scope(agent.path)),
                        "managed_processes": sum(1 for record in self.processes.running.values()
                                                 if in_scope(record["agent"])),
                        "scheduling_held": held,
                        "next_agent_wake_in_s": None if due is None else max(0, round(due - time.monotonic()))}
        present = self.present_agent_paths()
        with self.changed:
            return {**self.overview(present=present), "idle": idle()}

    def overview(self, *, previews=True, present=None, note_text=True):
        with self.changed:
            present = self.present_agent_paths() if present is None else present
            now = time.monotonic()
            wall = time.time_ns() // 1_000_000
            processes = [
                {**self.process_view(record), "soft_timeout_s": record.get("deadline"),
                 "hard_timeout_s": record.get("hard_timeout_s", 0)}
                for record in self.processes.running.values() if record["agent"] in present
            ]
            running, busy = self.live_state(wall, present)
            execution = self.agent_states(present)
            children = {}
            if previews:
                for member in self.agents.values():
                    if member.path in present and not self.work.retired(member.path):
                        children.setdefault(self.owner_parent(member), []).append(member)
            states = []
            for agent in self.agents.values():
                if agent.path not in present:
                    continue
                cutoff = agent.activity.compact_ms
                before, after = agent.usage_index.split(cutoff)
                work, work_after = agent.work_index.split(wall, cutoff, running.get(agent.path))
                nonidle, nonidle_after = agent.active_index.split(wall, cutoff, busy.get(agent.path))
                timing = {"run_ms": work, "non_idle_ms": nonidle,
                          "run_since_compact_ms": work_after, "non_idle_since_compact_ms": nonidle_after,
                          "run_live": running.get(agent.path, wall) < wall,
                          "non_idle_live": busy.get(agent.path, wall) < wall}
                parent = self.owner_parent(agent)
                state = {"path": agent.path, "parent": parent, "directory": str(agent.directory),
                               "label": posixpath.relpath(agent.path, parent) if parent else str(agent.directory),
                               **execution[agent.path],
                               "work": deepcopy(self.work.view(agent, children.get(agent.path, ()),
                                                               details=previews, note_text=note_text)),
                               "pending": len(agent.pending), "paused": agent.paused,
                               "before_compact": before, "since_compact": after,
                               "timing": timing,
                               "wake_in_s": None if agent.wake_at is None else max(0, round(agent.wake_at - now)),
                               "model_retry_at": (wall / 1000 + agent.transport_retry_at - now
                                                  if agent.transport_retry_at > now else None),
                               "capacity_available_at": agent.capacity_wait[1] if agent.capacity_wait else None,
                               "latest": agent.rows.last_time,
                               "usage": agent.usage, "rows": len(agent.rows)}
                if previews:
                    reply = agent.last_assistant
                    state.update(summary=agent.summary, summary_time=agent.summary_time,
                                 last_assistant={"time": reply["time"], "content": reply["content"][:1600]} if reply else None,
                                 visible_paths=[*(member.path for member in self.ancestors(agent)),
                                                agent.path, *(member.path for member in children.get(agent.path, ()))])
                states.append(state)
            return {"workspace": str(self.root), "model": self.model.model,
                    "provider": self.provider, "reasoning_effort": getattr(self.model, "effort", None),
                    "reasoning_replay": getattr(self.model, "replay", self.model.mode),
                    "context_window": self.model.window,
                    "entry_skill": self.entry_skill_info.copy() if self.entry_skill_info else None,
                    "revision": self.revision, "agents": states, "scheduling_held": self.hold_reason is not None,
                    "scheduling_projects": [path.lstrip("/") or "." for path in sorted(self.scheduling_projects)],
                    "scheduling_hold_reason": self.hold_reason,
                    "processes": processes}

    def workspace_overview(self, overview):
        """Translate internal history keys at the HTTP boundary."""
        root = self.agents["/"]

        def path(key):
            if key is None:
                return None
            if key.startswith("/"):
                # Internal registry keys are already normalized, workspace-relative paths.
                return key[1:] or "."
            return self.relative_agent_path(root, key)

        for agent in overview["agents"]:
            agent["path"] = path(agent["path"])
            agent["parent"] = path(agent["parent"])
            if "visible_paths" in agent:
                agent["visible_paths"] = [path(key) for key in agent["visible_paths"]]
            for dependency in agent["waiting_for"]:
                if dependency["kind"] == "agent":
                    dependency["path"] = path(dependency["path"])
            for task in agent["work"].get("tasks", ()):
                task["issuer"] = path(task["issuer"])
            for child in agent["work"].get("subagents", ()):
                child["path"] = path(child["path"])
                for task in child["tasks"]:
                    task["issuer"] = path(task["issuer"])
        for process in overview["processes"]:
            process["agent"] = path(process["agent"])
            process["status"] = "run"
        return overview
