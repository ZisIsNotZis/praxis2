"""Durable assignments, reminders and lifecycle commands owned by the harness."""

import json
import logging
import os
import re
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISDIR
from uuid import uuid4

from .builtin_tools import ToolError, command, write_atomic
from .work_store import WorkStore

LOG = logging.getLogger(__name__)
COMMANDS = {"/compact", "/idle", "/decommission"}
RELEASE = "This item is now yours to remember. The harness no longer tracks it for you."
DIRECTORY_CHECK_S = 30


def display_time(value, *, short=False):
    when = datetime.fromisoformat(value) if isinstance(value, str) else datetime.fromtimestamp(value)
    if short:
        return when.astimezone().strftime("%m-%d %H:%M")
    return when.astimezone().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def task_text(task, *, include_time=True):
    prefix = f"task update {display_time(task['time'])}: " if include_time and task.get("time") else ""
    reason = f"\nReason: {task['reason']}" if task.get("reason") else ""
    scope = "Full goal: " if task.get("goal") else ""
    updates = "".join(f"\n{display_time(u['time'])} {u['source']}: {u['content']}"
                      for u in task.get("updates", ()))
    return prefix + scope + task["task"] + reason + updates


def timer_started_at(memory):
    return memory.get("updated_at", memory["due"] - memory["period"])


@dataclass
class WorkState:
    tasks: list = field(default_factory=list)
    memories: dict = field(default_factory=dict)
    commands: list = field(default_factory=list)
    stop: dict | None = None
    retired: bool = False
    directory_missing: bool = False
    brief_only: bool = False
    delegations: list = field(default_factory=list)
    pending_ops: list = field(default_factory=list)

    def __post_init__(self):
        # The first release allowed multiple goal markers in a directory.
        # Preserve their assignments while protecting just the original goal.
        goal = self.goal
        for task in self.tasks:
            if task is not goal:
                task.pop("goal", None)

    @property
    def goal(self):
        return next((task for task in self.tasks if task.get("goal")), None)


class Work:
    def __init__(self, engine):
        self.engine = engine
        self.stores: dict[str, WorkStore] = {}
        self.states = {}
        self.outbox = []
        sequence = 0
        events = {}
        try:
            for directory, _parent in engine.directory_topology(engine.root):
                if not (directory / ".praxis2").is_dir():
                    continue
                path = self.path_key(directory, engine.root)
                store = WorkStore(directory / ".praxis2")
                self.stores[path] = store
                data = store.load()
                sequence = max(sequence, data["sequence"])
                value = data["states"].get("/")
                if value:
                    state = WorkState(**self.map_state(
                        value, lambda key, directory=directory: self.path_key(self.absolute(key, directory), self.engine.root)))
                    self.states[path] = state
                    for item in state.tasks:
                        sequence = max(sequence, int(item["id"]))
                for event in data["outbox"]:
                    events[event["id"]] = self.map_event(
                        event, lambda key, directory=directory: self.path_key(self.absolute(key, directory), self.engine.root))
        except BaseException:
            self.close()
            raise
        self.outbox = list(events.values())
        self.sequence = sequence
        self.store = self.stores["/"]
        self.synthetic: set[str] = set()
        for state in list(self.states.values()):
            for reference in state.delegations:
                target = reference["path"]
                if target in self.states:
                    continue
                self.states[target] = WorkState(
                    tasks=[{key: reference[key] for key in ("id", "task", "issuer", "reason", "time", "goal", "updated_id")
                            if key in reference}],
                    directory_missing=bool(reference.get("directory_missing")),
                )
                self.synthetic.add(target)
        self.reminders = {}
        self.thread = None
        self.kill_attempts = set()
        self.next_directory_check = 0

    @staticmethod
    def path_key(directory, base):
        relative = Path(os.path.relpath(directory, base)).as_posix()
        if relative == ".":
            return "/"
        return relative if relative == ".." or relative.startswith("../") else "/" + relative

    def absolute(self, path, base):
        if path == "/":
            return self.engine.root
        if path.startswith("/"):
            return (self.engine.root / path.lstrip("/")).resolve()
        return (base / path).resolve()

    def stored_path(self, path, base):
        absolute = self.absolute(path, self.engine.root)
        relative = Path(os.path.relpath(absolute, base)).as_posix()
        return "." if relative == "." else relative

    def _store_for(self, path):
        store = self.stores.get(path)
        if store is not None:
            return store
        agent = self.engine.agents.get(path)
        if agent is None:
            directory = self.absolute(path, self.engine.root)
            if (directory / ".praxis2").is_dir():
                store = WorkStore(directory / ".praxis2")
                store.load()
                self.stores[path] = store
                return store
            return self.stores.get("/")
        store = WorkStore(agent.log_file.parent)
        store.load()
        self.stores[path] = store
        return store

    def reload(self, path):
        """Adopt the local store once a missing Agent directory returns."""
        directory = self.engine.root / path.lstrip("/")
        store = WorkStore(directory / ".praxis2")
        data = store.load()
        self.stores[path] = store
        ids = []
        for task in (data["states"].get("/") or {}).get("tasks", []):
            with suppress(TypeError, ValueError):
                ids.append(int(task["id"]))
        self.sequence = max(self.sequence, data["sequence"], *ids)
        value = data["states"].get("/")
        if value:
            restored = WorkState(**self.map_state(
                value, lambda key: self.path_key(self.absolute(key, directory), self.engine.root)))
            current = self.states.get(path)
            if current is None:
                self.states[path] = restored
            else:
                current.tasks = restored.tasks
                current.memories = restored.memories
                current.commands = restored.commands
                current.stop = restored.stop
                current.retired = restored.retired
                current.brief_only = restored.brief_only
                current.delegations = restored.delegations
                current.pending_ops = restored.pending_ops
        self.synthetic.discard(path)

    @staticmethod
    def map_state(value, key):
        tasks = [{**item, "issuer": key(item["issuer"]) if item["issuer"] is not None else None}
                 for item in value.get("tasks", [])]
        commands = [{**item, "issuer": key(item["issuer"])} for item in value.get("commands", [])]
        delegations = [{**item, "path": key(item["path"]), "issuer": key(item["issuer"])}
                       for item in value.get("delegations", [])]
        stop = value.get("stop")
        if stop:
            stop = {**stop, "root": key(stop["root"]), "issuer": key(stop["issuer"])}
        return {**value, "tasks": tasks, "commands": commands, "delegations": delegations, "stop": stop}

    @staticmethod
    def map_event(event, key):
        source = event["source"]
        if source not in {"harness", "user", "system"}:
            source = key(source)
        return {**event, "path": key(event["path"]), "source": source}

    def save(self, paths=None):
        """Commit affected states and the pending events."""
        names = dict.fromkeys((*self.states, *self.stores) if paths is None else paths)
        state_writes = {}
        for name in names:
            if name in self.synthetic and (name not in self.engine.agents or
                                           not (self.engine.agents[name].log_file.parent).is_dir()):
                continue
            store = self._store_for(name)
            if store is None:
                continue
            state = self.states.get(name)
            if (name != "/" and state and state.directory_missing
                    and self.directory_is_missing(store.path.parent) is True):
                # The issuer's reference records the absence; do not recreate the recipient.
                continue
            if state is None:
                states = {}
                deleted = {"/"} if "/" in store.state_keys else set()
            else:
                data = vars(state).copy()
                if name in self.engine.agents:
                    data.pop("memories")
                if not (state.tasks and state.directory_missing):
                    data.pop("directory_missing")
                if not state.brief_only:
                    data.pop("brief_only")
                if not state.pending_ops:
                    data.pop("pending_ops")
                directory = self.engine.agents[name].directory if name in self.engine.agents else self.engine.root / name.lstrip("/")
                states = {"/": self.map_state(data, lambda key, base=directory: self.stored_path(key, base))}
                deleted = set()
            state_writes[id(store)] = (store, states, deleted)
        event_writes = {}
        for event in self.outbox:
            store = self._store_for(event["path"]) or self.store
            if store is not self.store and self.directory_is_missing(store.path.parent) is not False:
                # Keep accepting events for other Agents while this recipient is unavailable.
                store = self.store
            directory = store.path.parent.parent
            event_writes.setdefault(id(store), (store, []))[1].append(
                self.map_event(event, lambda key, base=directory: self.stored_path(key, base)))
        writes = dict(state_writes)
        for key, (store, events) in event_writes.items():
            if key in writes:
                _, states, deleted = writes[key]
                writes[key] = (store, states, deleted, events)
            else:
                writes[key] = (store, {}, set(), events)
        for store, states, deleted, *rest in writes.values():
            events = rest[0] if rest else []
            store.save(self.sequence, states, deleted, events)
        for store in self.stores.values():
            if id(store) not in writes and store.event_ids:
                if self.directory_is_missing(store.path.parent) is False:
                    store.save(self.sequence, {}, set(), [])
        self.engine.revision += 1
        self.engine.changed.notify_all()

    def close(self):
        self.stores.clear()

    def load_memory(self, agent):
        path = agent.log_file.parent / "memory.json"
        state = self.states.get(agent.path)
        if path.exists():
            try:
                data = json.loads(path.read_bytes())
                memories = data["memories"]
            except (OSError, ValueError, KeyError, TypeError) as exc:
                LOG.warning("Could not read %s: %s", path, exc)
                return
            if agent.memory_release_version > data.get("released_through", 0):
                memories = {}
                self.save_memory(agent, memories=memories, reminders=data["reminders"])
            if state is not None or memories:
                self.states.setdefault(agent.path, WorkState()).memories = memories
            if data["reminders"]:
                self.reminders[agent.path] = data["reminders"]
        elif state and state.memories:
            self.save_memory(agent)

    def save_memory(self, agent, memories=None, reminders=None):
        if memories is None:
            state = self.states.get(agent.path)
            memories = state.memories if state else {}
        if reminders is None:
            reminders = self.reminders.get(agent.path, [])
        data = {"memories": memories, "reminders": reminders, "released_through": agent.memory_release_version}
        write_atomic(agent.log_file.parent / "memory.json",
                     json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())
        self.engine.revision += 1
        self.engine.changed.notify_all()

    def update_memories(self, agent, state, memories, reminders, now):
        ended = [timer_started_at(memory) for name, memory in state.memories.items()
                 if memory["due"] is not None and
                 (name not in memories or memories[name]["due"] is None
                  or timer_started_at(memories[name]) != timer_started_at(memory))]
        event = None
        if ended:
            event = {"id": uuid4().hex, "kind": "wait_time", "wait_started_ms": round(min(ended) * 1000),
                     "ended_at": datetime.fromtimestamp(now, UTC).isoformat(timespec="milliseconds")}
            reminders = [*reminders, event]
        self.save_memory(agent, memories, reminders)
        state.memories = memories
        if reminders:
            self.reminders[agent.path] = reminders
        else:
            self.reminders.pop(agent.path, None)
        if event is not None:
            self.deliver_event(agent, event)

    def set_pending_ops(self, agent, ops):
        state = self.states.setdefault(agent.path, WorkState())
        previous = state.pending_ops
        state.pending_ops = ops
        try:
            self.save((agent.path,))
        except BaseException:
            state.pending_ops = previous
            raise

    def next_id(self):
        self.sequence += 1
        return self.sequence

    def retired(self, path):
        state = self.states.get(path)
        return bool(state and state.retired)

    def active(self, path):
        state = self.states.get(path)
        return bool(state and (state.tasks or state.stop or state.commands))

    def children(self, agent):
        return [child for child in self.engine.visible_descendants(agent, 1) if not self.retired(child.path)]

    def processes(self, agent):
        return [process for process in self.engine.processes.running.values() if process["agent"] == agent.path]

    def child_is_paused(self, child):
        return (child.paused or self.assignment_directory_unavailable(child.path)
                or not self.engine.in_scheduling_scope(child.path))

    def dependencies(self, agent):
        state = self.states.get(agent.path)
        children, paused = [], []
        for child in self.children(agent):
            if self.active(child.path):
                group = paused if self.child_is_paused(child) else children
                group.append(self.engine.relative_agent_path(agent, child.path))
        processes = [str(process.get("name") or process["pid"]) for process in self.processes(agent)
                     if not process.get("background")]
        timers = [name for name, memory in state.memories.items() if memory["due"] is not None] if state else []
        return {kind: values for kind, values in (("subagents", children), ("paused_subagents", paused),
                                                  ("processes", processes), ("timers", timers)) if values}

    def can_wait(self, agent):
        dependencies = self.dependencies(agent)
        return bool(dependencies.keys() - {"paused_subagents", "processes"}) or any(
            self.engine.processes.has_wait_deadline(process) for process in self.processes(agent)
        )

    def note(self, agent, name):
        state = self.states.get(agent.path)
        if not state or name not in state.memories:
            raise ToolError("This note is no longer available.")
        return state.memories[name].copy()

    def view(self, agent, children=None, *, details=True, note_text=True):
        state = self.states.get(agent.path)
        memories = list(state.memories.values()) if state else []
        if not note_text:
            memories = [{"name": note["name"], "characters": len(note["content"]),
                         "due": note["due"], "remaining": note["remaining"],
                         "forever": note.get("forever", note["due"] is not None and note["remaining"] is None)}
                        for note in memories]
        if not details:
            return {"memories": memories}
        if children is None:
            children = self.children(agent)
        return {"tasks": state.tasks if state else [], "memories": memories,
                "subagents": [{"path": child.path, "tasks": self.states[child.path].tasks}
                              for child in children if self.active(child.path)]}

    def assignment_text(self, agent, task_id):
        work = self.view(agent)
        for task in work["tasks"]:
            if task["id"] == task_id:
                return f"Your active assignment #{task_id}\n" + task_text(task)
        for child in work["subagents"]:
            for task in child["tasks"]:
                if task["id"] == task_id and task["issuer"] == agent.path:
                    label = self.engine.relative_agent_path(agent, child["path"])
                    return f"Your active assignment #{task_id} to {label}\n" + task_text(task)
        if (index := agent.task_rows.get(task_id)) is not None:
            entry = agent.rows[index]
            if entry.get("kind") == "input":
                when = entry.get("task_time", entry["time"])
                return f"Your assignment #{task_id}\n" + task_text({"task": entry["content"], "time": when})
            return entry["content"]
        for path, state in self.states.items():
            if state.directory_missing or path not in self.engine.agents:
                for task in state.tasks:
                    if task["id"] == task_id and task["issuer"] == agent.path:
                        return f"Your assignment #{task_id}\n" + task_text(task)
        raise ToolError(f"Assignment #{task_id} is unavailable. Search your trajectory with history for past work.")

    def emit(self, path, content, kind, source="harness", *, priority: str | None = "high",
             event_id: str | None = None, **meta):
        self.outbox.append({"id": event_id or uuid4().hex, "path": path, "content": content, "kind": kind,
                            "source": source, "priority": priority, **meta})

    def deliver(self):
        pending = []
        deferred = set()
        for event in self.outbox:
            agent = self.engine.agents.get(event["path"])
            if agent is not None and event["id"] in agent.work_receipts:
                continue
            pending.append(event)
            if agent is not None and not self.retired(agent.path):
                self.deliver_when_available(agent, event, deferred)
        if len(pending) != len(self.outbox):
            self.outbox = pending
            self.save(())
        for path, events in list(self.reminders.items()):
            agent = self.engine.agents.get(path)
            if agent is None or self.retired(path) or path in deferred:
                continue
            pending = [event for event in events if event["id"] not in agent.work_receipts]
            for event in pending:
                self.deliver_when_available(agent, event, deferred)
            if len(pending) != len(events):
                try:
                    self.save_memory(agent, reminders=pending)
                except OSError:
                    LOG.debug("Could not clear delivered reminders for %s; will retry.", path, exc_info=True)
                    continue
                if pending:
                    self.reminders[path] = pending
                else:
                    del self.reminders[path]

    def deliver_when_available(self, agent, event, deferred):
        if agent.path in deferred:
            return
        try:
            if (not self.assignment_directory_unavailable(agent.path)
                    and self.directory_is_missing(agent.log_file.parent) is False):
                self.deliver_event(agent, event)
                return
        except OSError:
            LOG.debug("Could not write an event for %s; will retry.", agent.path, exc_info=True)
        # Preserve order for this recipient while other directories keep receiving work.
        deferred.add(agent.path)

    def deliver_event(self, agent, event):
        if any(entry.get("work_id") == event["id"] for entry in agent.pending):
            return
        if event["kind"] == "wait_time":
            self.engine.record_wait(agent, event["wait_started_ms"], event["ended_at"], event["id"])
            return
        fields = {key: value for key, value in event.items()
                  if key not in {"id", "path", "content", "source", "priority"}}
        self.engine.receive(agent, event["content"], event.get("priority", "high"), event["source"],
                            work_id=event["id"], **fields)

    def append_batch(self, parent, targets, *, checkpoint=None, reason="", structured=False, brief_paths=()):
        accepted = []
        for item in targets:
            target, task, task_reason, *operation = item
            operation, goal = operation if operation else (None, False)
            state = self.states.setdefault(target.path, WorkState())
            if operation == "compact":
                queued = next((entry for entry in state.commands
                               if entry.get("requested") and entry["issuer"] == parent.path), None)
                if queued is not None:
                    accepted.append((target.path, operation, queued["id"]))
                    continue
            version = self.next_id()
            accepted.append((target.path, task if task is not None else operation, version))
            if operation == "decommission":
                state.retired = True
                self.engine.publish(target, lambda label: f"Agent {label} was decommissioned.",
                                    kind="related_agent", exclude=(parent.path,))
            elif operation == "compact" or (not structured and task in COMMANDS):
                if operation == "compact":
                    state.commands.append({"id": version, "command": "/compact", "issuer": parent.path,
                                           "reason": task_reason, "requested": True})
                    continue
                command = {"id": version, "command": task, "issuer": parent.path, "reason": task_reason}
                label = self.engine.relative_agent_path(target, parent.path)
                self.emit(target.path, f"Lifecycle command #{version} from {label}: {task}",
                          "work_control", parent.path, priority=None, control_id=version, source_relative=label)
                if task == "/compact" or state.commands or state.stop or not self.start_stop(target, command):
                    state.commands.append(command)
                    if (task == "/compact" and state.commands[0] is command and not state.stop
                            and not target.paused and target.forced is None):
                        target.forced = "work_compact"
                        self.engine.schedule(target, 0)
            else:
                if target.path in brief_paths:
                    state.brief_only = True
                if not state.tasks:
                    state.directory_missing = False
                assignment = {"id": version, "task": task, "issuer": parent.path,
                              "reason": task_reason, "time": time.time()}
                if goal:
                    assignment["goal"] = True
                state.tasks.append(assignment)
                if target.path != parent.path:
                    issuer_state = self.states.setdefault(parent.path, WorkState())
                    issuer_state.delegations = [reference for reference in issuer_state.delegations
                                                if not (reference["path"] == target.path and reference["id"] == version)]
                    issuer_state.delegations.append({**assignment, "path": target.path})
                if not state.stop and not any(command["command"] != "/compact" for command in state.commands):
                    state.retired = False
                    if not target.requires_tool_review:
                        target.resume()
                    self.task_input(target, state.tasks[-1])
        if checkpoint:
            self.engine.compact(parent, checkpoint, self.engine.snapshot(parent), reason=reason)
        self.save({parent.path, *(target.path for target, *_ in targets)} if structured else None)
        self.deliver()
        return accepted

    def clarify_assignment(self, parent, target, identifier, clarification, reason):
        state = self.states.get(target.path)
        if (type(identifier) is not int or not state or state.retired or state.stop
                or state.directory_missing or target.parent != parent.path):
            raise ToolError("Choose an open assignment in a direct child with available work records.")
        task = next((item for item in state.tasks
                     if item["id"] == identifier and item["issuer"] == parent.path), None)
        if task is None:
            raise ToolError("Choose an open assignment you issued to this child.")
        if not isinstance(clarification, str) or not clarification.strip():
            raise ToolError("Give the clarification in task text.")
        detail = clarification.strip()
        if reason:
            detail += f"\nReason: {reason}"
        addition = f"\n\nClarification: {detail}"
        owner = self.states[parent.path]
        if task["task"].endswith(addition):
            self.copy_delegation(owner, target, task)
            self.save((target.path, parent.path))
        else:
            text = task["task"] + addition
            if len(text) > 16_000:
                raise ToolError("The clarified assignment would exceed 16,000 characters. Link to supporting material.")
            previous = state.tasks, owner.delegations, self.sequence, len(self.outbox)
            revised = {**task, "task": text, "updated_id": self.next_id()}
            state.tasks = [revised if item is task else item for item in state.tasks]
            self.copy_delegation(owner, target, revised)
            label = self.engine.relative_agent_path(target, parent.path)
            self.emit(target.path, f"Clarification from {label} for assignment #{identifier}:\n{detail}",
                      "task_clarification", parent.path, task_id=identifier, source_relative=label)
            store = self._store_for(target.path)
            try:
                # The child's task and notification commit together. Its issuer holds a recovery copy.
                self.save((target.path, parent.path))
            except BaseException:
                if store is None or store.data["sequence"] < revised["updated_id"]:
                    state.tasks, owner.delegations, self.sequence, outbox_size = previous
                    del self.outbox[outbox_size:]
                raise
        self.deliver()
        return f"Clarified open assignment #{identifier} for {self.engine.relative_agent_path(parent, target.path)}."

    @staticmethod
    def copy_delegation(owner, target, task):
        owner.delegations = [{**task, "path": target.path}
                             if item["path"] == target.path and item["id"] == task["id"] else item
                             for item in owner.delegations]

    def task_input(self, target, task):
        label = self.engine.relative_agent_path(target, task["issuer"])
        self.emit(target.path, f"Task #{task['id']} from {label}:\n{task_text(task)}",
                  "task_assignment", task["issuer"], task_id=task["id"], source_relative=label)

    def withdraw(self, parent, requests):
        _, busy = self.engine.live_state(time.time_ns() // 1_000_000)
        selected = []
        receipts = []
        for target, reason in requests:
            label = self.engine.relative_agent_path(parent, target.path)
            if not reason:
                raise ToolError(f'Give a reason for withdrawing assignments from "{label}".')
            state = self.states.get(target.path)
            if state is None or not state.tasks:
                receipts.append(f"{label} has no open assignments")
                continue
            if any(task["issuer"] != parent.path for task in state.tasks):
                raise ToolError(f'"{label}" also has assignments from another issuer. Leave those open and '
                                "coordinate with their issuer before withdrawing this child.")
            if target.requires_tool_review:
                raise ToolError(f'"{label}" has unresolved tool effects. Review those effects before withdrawal.')
            scheduled = target.wake_at is not None and not target.paused
            if target.active or target.turn_started_ms is not None or scheduled:
                raise ToolError(f'"{label}" has a running or scheduled turn. Wait for it to settle before withdrawal.')
            if state.commands or state.stop or target.forced:
                raise ToolError(f'"{label}" has an open lifecycle command. Resolve it before withdrawal.')
            if (self.processes(target) or any(note["due"] is not None for note in state.memories.values())
                    or any(child.path in busy and child.directory.is_relative_to(target.directory)
                           for child in self.engine.agents.values() if child is not target)):
                raise ToolError(f'"{label}" has dependent work. Resolve its subagents, processes or timers first.')
            task_ids = [task["id"] for task in state.tasks]
            if (target.pending or any(self.interrupts_withdrawal(event, target, task_ids) for event in self.outbox)
                    or any(event["kind"] == "memory_timer" and event["id"] not in target.work_receipts
                           for event in self.reminders.get(target.path, ()))):
                raise ToolError(f'"{label}" has pending input. Let it settle before withdrawal.')
            ids = ", ".join(f"#{task_id}" for task_id in task_ids)
            selected.append((target, reason, label, state.tasks, task_ids, ids))
            receipts.append(f"Withdrew assignments {ids} from {label}")
        if not selected:
            return "; ".join(receipts) + "."

        previous_outbox = self.outbox
        invalidated = {(target.path, task_id) for target, _, _, _, task_ids, _ in selected for task_id in task_ids}
        self.outbox = [event for event in previous_outbox if event["kind"] != "task_assignment"
                       or (event["path"], event.get("task_id")) not in invalidated]
        for target, reason, label, _, task_ids, ids in selected:
            self.states[target.path].tasks = []
            self.emit(parent.path, f"Withdrew assignments {ids} from {label}.\nReason: {reason}",
                      "task_withdrawn", task_ids=task_ids)
            parent_label = self.engine.relative_agent_path(target, parent.path)
            self.emit(target.path, f"{parent_label} withdrew assignments {ids}.\nReason: {reason}",
                      "work_withdrawn", parent.path, priority=None, source_relative=parent_label)
        for target, _, _, _, task_ids, _ in selected:
            parent_state = self.states.get(parent.path)
            if parent_state is not None:
                parent_state.delegations = [reference for reference in parent_state.delegations
                                            if not (reference["path"] == target.path and reference["id"] in task_ids)]
        try:
            self.save({parent.path, *(target.path for target, *_ in selected)})
        except BaseException:
            for target, _, _, tasks, _, _ in selected:
                self.states[target.path].tasks = tasks
            self.outbox = previous_outbox
            raise
        for target, *_ in selected:
            target.stop_confirmation = None
            target.due = target.grace_due = None
            target.queued_started_ms = target.grace_started_ms = None
        self.deliver()
        return "; ".join(receipts) + "."

    @staticmethod
    def interrupts_withdrawal(event, target, task_ids):
        return (event["path"] == target.path and event["id"] not in target.work_receipts
                and event["priority"] in {"high", "low"}
                and not (event["kind"] == "task_assignment" and event.get("task_id") in task_ids))

    def queue_user_input(self, agent, content, source, *, kind="input", **meta):
        outbox_size = len(self.outbox)
        self.emit(agent.path, content, kind, source, **meta)
        try:
            self.save(())
        except BaseException:
            del self.outbox[outbox_size:]
            raise
        self.deliver()

    def user_task(self, agent, content, source, supersedes=None, *, conversation=False):
        state = self.states.setdefault(agent.path, WorkState())
        if supersedes is not None:
            if (not isinstance(supersedes, list) or not supersedes
                    or any(type(identifier) is not int for identifier in supersedes)
                    or len(supersedes) != len(set(supersedes))):
                raise ToolError("Provide distinct open root assignment IDs to supersede.")
            owned = {task["id"] for task in state.tasks if task["issuer"] is None
                     and task["id"] in agent.task_rows}
            if not set(supersedes) <= owned:
                raise ToolError("Supersede only recorded, open root assignments.")
        previous = state.tasks, state.directory_missing, self.sequence, len(self.outbox)
        identifier = self.next_id()
        remaining = state.tasks if supersedes is None else [task for task in state.tasks if task["id"] not in supersedes]
        if not state.tasks:
            state.directory_missing = False
        now = time.time()
        # A human follow-up changes the outcome already in progress. Keep its
        # original wording, provenance and revision boundary across crashes.
        thread = next((t for t in remaining if t.get("conversation")), None)
        if conversation and thread and supersedes is None:
            update = {"revision": identifier, "source": source, "time": now, "content": content}
            revised = {**thread, "updated_id": identifier, "updates": [*thread.get("updates", ()), update]}
            state.tasks = [revised if t is thread else t for t in remaining]
        else:
            task = {"id": identifier, "task": content, "issuer": None, "source": source,
                    "time": now, "reason": ""}
            if conversation and supersedes is None:
                task["conversation"] = True
            state.tasks = [*remaining, task]
        if supersedes is not None:
            ids = ", ".join(f"#{item}" for item in supersedes)
            self.emit(agent.path, f"Assignment #{identifier} superseded open root assignments {ids}.",
                      "work_superseded", source, priority=None, task_ids=supersedes, replacement_id=identifier)
        if conversation and thread and supersedes is None:
            self.emit(agent.path, content, "input", source, input_revision=identifier, task_time=now)
        else:
            self.emit(agent.path, content, "input", source, task_id=identifier, task_time=now)
        try:
            self.save((agent.path,))
        except BaseException:
            state.tasks, state.directory_missing, self.sequence, outbox_size = previous
            del self.outbox[outbox_size:]
            raise
        self.deliver()

    def memory(self, agent, name, content, timer_period_s, timer_count, reason):
        state = self.states.setdefault(agent.path, WorkState())
        memories = state.memories.copy()
        now = time.time()
        removed = None
        if not content:
            removed = memories.pop(name, None)
        else:
            memories[name] = {"name": name, "content": content, "reason": reason, "period": timer_period_s,
                              "updated_at": now,
                              "remaining": timer_count or None,
                              "forever": bool(timer_period_s and not timer_count),
                              "due": now + timer_period_s if timer_period_s else None}
        self.update_memories(agent, state, memories, self.reminders.get(agent.path, ()), now)
        return self.memory_release(removed) if removed else ""

    @staticmethod
    def memory_release(memory):
        args = {"name": memory["name"], "content": memory["content"], "timer_period_s": memory["period"],
                "forever": memory.get("forever", bool(memory["period"] and memory["remaining"] is None))}
        return ("\nCreated with: " + json.dumps(args, ensure_ascii=False)
                + (f"\nReason: {memory['reason']}" if memory.get("reason") else "") + "\n" + RELEASE)

    def resume_stop(self, agent):
        state = self.states.get(agent.path)
        if state and state.stop:
            stop = state.stop
            if stop["phase"] == "blocked":
                stop["phase"] = "drain"
            self.kill_attempts = {attempt for attempt in self.kill_attempts if attempt[0] != stop["id"]}
            self.save((agent.path,))

    def verify_project_completion(self, agent, commit):
        if not isinstance(commit, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            raise ToolError("The full goal stays open. To finish it, provide completion_commit as the full Git commit ID "
                            "containing COMPLETION.md. Share slice evidence without selecting the full goal.")
        options = {"timeout": 3, "env": {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}}
        try:
            root = command(["git", "rev-parse", "--show-toplevel"], agent.directory, **options).rstrip("\n")
            if Path(root).resolve() != agent.directory:
                raise ToolError("The project needs its own Git repository.")
            resolved = command(["git", "rev-parse", "--verify", f"{commit}^{{commit}}"], agent.directory, **options)
            if resolved.strip() != commit:
                raise ToolError("The ID must identify a commit object.")
            marker = command(["git", "ls-tree", commit, "--", "COMPLETION.md"], agent.directory, **options)
            if not marker.startswith(("100644 blob ", "100755 blob ")):
                raise ToolError("The cited project commit needs a regular COMPLETION.md file at its root.")
            published = command(["git", "for-each-ref", "--count=1", "--format=%(refname)",
                                 f"--contains={commit}", "refs/remotes/"], agent.directory, **options)
        except ToolError as exc:
            raise ToolError(f"Could not verify the project completion commit. {exc}") from exc
        if not published.strip():
            raise ToolError("The goal stays open. No local remote-tracking branch contains this commit. "
                            "This check grants no publication permission. If publication is restricted, "
                            "report the dependency once and deliver verified slices separately.")

    def finish_selected(self, agent, task_ids, cutoff, summary, snapshot, reason, *, single_call,
                        completion_commit=None, goal_achieved=False, progress=None):
        if not isinstance(task_ids, list) or not task_ids or any(type(task_id) is not int for task_id in task_ids):
            raise ToolError("Provide distinct active assignment IDs to complete.")
        selected = set(task_ids)
        state = self.states.get(agent.path)
        revisions = {task["id"]: task.get("updated_id", task["id"]) for task in state.tasks} if state else {}
        visible = {task["id"] for task in snapshot["work"]["tasks"]
                   if revisions.get(task["id"], task["id"]) <= cutoff}
        if len(selected) != len(task_ids):
            raise ToolError("List each assignment ID only once.")
        if not state or state.stop:
            raise ToolError("No assignment can be completed in the current state.")
        if unavailable := selected - visible:
            sample = ", ".join(map(str, sorted(unavailable)[:8]))
            if changed := sorted(i for i in unavailable if revisions.get(i, 0) > cutoff):
                raise ToolError(f"Assignment IDs unavailable for completion in this turn: {sample}. "
                                f"New or revised after the turn began: {changed[:8]}. "
                                "Review the incoming work before deciding whether it is complete. "
                                "No delivery or publication check occurred.")
            raise ToolError(f"Assignment IDs unavailable for completion in this turn: {sample}. "
                            "Check tasks or omit completed_task_ids to save a checkpoint without delivering.")
        goal = state.goal
        all_finished = len(selected) == len(state.tasks)
        if goal is not None and goal["id"] in selected:
            if not all_finished:
                remaining = sorted(visible - selected)
                raise ToolError(f"Keep the goal open until every open assignment is ready. "
                                f"Full delivery includes the goal and all slices together. "
                                f"Other visible IDs: {remaining}. For a partial delivery omit the goal.")
            if (not single_call or state.commands or self.dependencies(agent)
                    or any(entry.get("priority") == "high" for entry in agent.pending)):
                raise ToolError("Deliver the full goal on its own after all dependencies and incoming work have settled.")
            if not goal_achieved:
                raise ToolError("The goal stays open. Set goal_achieved=true only after verifying the full outcome; "
                                "to report a blocker, save a checkpoint without selecting the goal.")
            if self.engine.requires_project_completion(agent):
                self.verify_project_completion(agent, completion_commit)
            elif completion_commit is not None:
                raise ToolError("completion_commit is only used for portfolio goals with a required completion marker.")
            snapshot["work"]["tasks"] = []
            self.finish(agent, "delivered", cutoff, summary, snapshot, reason=reason,
                        completion_commit=completion_commit, progress=progress)
            return True
        if completion_commit is not None or goal_achieved:
            raise ToolError("Omit goal_achieved and completion_commit when delivering a slice.")
        if all_finished:
            raise ToolError("Every assignment is selected. Deliver with a text reply and no tool calls.")
        snapshot["work"]["tasks"] = [task for task in snapshot["work"]["tasks"] if task["id"] not in selected]
        self.finish(agent, "delivered", cutoff, summary, snapshot, selected=selected, reason=reason, progress=progress)

    def finish(self, agent, status, cutoff, summary, snapshot, *, commit=True, selected=None, reason="",
               completion_commit=None, progress=None):
        state = self.states[agent.path]
        tasks = [task for task in state.tasks if task.get("updated_id", task["id"]) <= cutoff
                 and (selected is None or task["id"] in selected)]
        issuers = {task["issuer"] for task in tasks if task["issuer"] is not None}
        released = list(state.memories.values()) if len(tasks) == len(state.tasks) else []
        if released:
            snapshot["work"]["memories"] = []
        delivery = {"id": uuid4().hex, "tasks": [task["id"] for task in tasks]} if status == "delivered" else None
        if delivery:
            if agent.path == "/" and selected is None and not issuers:
                delivery["public"] = True
            if completion_commit is not None:
                delivery["completion_commit"] = completion_commit
            elif selected is not None:
                delivery["partial"] = True
            elif self.engine.project_requires_goal(agent):
                delivery.update(partial=True, goal_required=True)
        self.engine.compact(agent, summary, snapshot, reason=reason, delivered_to=issuers, released_memories=released,
                            delivery=delivery, progress=progress, wait_started_ms=(round(tasks[0]["time"] * 1000)
                                                                if tasks and selected is None else None))
        self.settle_delivery(agent, status, tasks, summary, delivery)
        if commit:
            self.save((agent.path, *issuers))
            self.deliver()

    def recover_deliveries(self):
        changed = set()
        for path, state in self.states.items():
            agent = self.engine.agents.get(path)
            if not state.tasks or agent is None or not agent.summary_version:
                continue
            checkpoint = agent.rows[agent.summary_version - 1]
            delivery = checkpoint.get("delivery")
            if not delivery:
                continue
            completed = set(delivery["tasks"])
            if tasks := [task for task in state.tasks if task["id"] in completed]:
                self.settle_delivery(agent, "delivered", tasks, checkpoint["content"], delivery)
                changed.add(path)
                changed.update(task["issuer"] for task in tasks if task["issuer"] is not None)
        if changed:
            self.save(changed)

    def settle_delivery(self, agent, status, tasks, summary, delivery):
        state = self.states[agent.path]
        done = {task["id"] for task in tasks}
        state.tasks = [task for task in state.tasks if task["id"] not in done]
        for task in tasks:
            issuer = task["issuer"]
            if issuer is not None and (issuer_state := self.states.get(issuer)) is not None:
                issuer_state.delegations = [reference for reference in issuer_state.delegations
                                            if not (reference["path"] == agent.path and reference["id"] == task["id"])]
        if not state.tasks and state.memories:
            self.update_memories(agent, state, {}, self.reminders.get(agent.path, ()), time.time())
        if not self.active(agent.path) and not any(event.get("priority") == "low" for event in agent.pending):
            # A later event's wake belongs to the next turn, not to the assignment just settled.
            agent.due = None
        release = "Finished assignments:\n" + "\n".join(task_text(task) for task in tasks) + "\n" + RELEASE
        if delivery:
            self.emit(agent.path, release, "work_release", priority=None, event_id=delivery["id"])
        else:
            self.engine.receive(agent, release, None, "harness", kind="work_release")
        for issuer in dict.fromkeys(task["issuer"] for task in tasks if task["issuer"] is not None):
            sent = [task for task in tasks if task["issuer"] == issuer]
            descriptions = "\n".join(f"- #{task['id']} {task_text(task)}" for task in sent)
            recipient_dir = self.engine.root / issuer.lstrip("/")
            label = Path(os.path.relpath(agent.directory, recipient_dir)).as_posix()
            partial = bool(delivery and delivery.get("partial"))
            headline = f"Agent {label} {status} selected assignments." if partial else f"Agent {label} {status}."
            commit = delivery.get("completion_commit") if delivery else None
            if commit:
                headline += (f" Completion candidate: {commit}. "
                             "Review the published result against the full assignment before archiving.")
            if delivery and delivery.get("goal_required"):
                headline += " Record the full project goal before the project can finish."
            memory = "working memory" if partial else "final working memory"
            prefix = (f"{headline} Your original assignments:\n{descriptions}\n\n"
                      f"{label}'s {memory}:\n")
            self.emit(issuer, prefix + f"{summary}\n\n{RELEASE}",
                      "task_delivery", agent.path, source_relative=label,
                      event_id=f"{delivery['id']}:{sent[0]['id']}" if delivery else None,
                      task_status=status, task_ids=[task["id"] for task in sent], memory_offset=len(prefix),
                      partial_delivery=partial, completion_commit=commit)

    def start_stop(self, agent, command):
        stopping = [agent, *(child for child in self.engine.agents.values()
                             if child is not agent and child.directory.is_relative_to(agent.directory)
                             and not self.retired(child.path))]
        if any(self.states.get(child.path) and self.states[child.path].stop for child in stopping):
            return False
        for child in stopping:
            state = self.states.setdefault(child.path, WorkState())
            state.stop = {**command, "root": agent.path, "phase": "drain"}
            child.stop_confirmation = None
            child.forced = None
        return True

    def ready_stop(self, agent, node):
        return (not self.processes(agent) and all(child.stop is None or child.stop["id"] != node.stop["id"]
                or child.stop["phase"] == "done" for path, child in self.states.items()
                if path != agent.path and path.startswith(agent.path.rstrip("/") + "/")))

    def finish_stop(self, agent, summary, snapshot):
        state = self.states[agent.path]
        stop = state.stop
        state.stop["phase"] = "done"
        self.finish(agent, "stopped", stop["id"], summary, snapshot, commit=False)
        retired = []
        if stop["root"] == agent.path:
            self.kill_attempts = {attempt for attempt in self.kill_attempts if attempt[0] != stop["id"]}
            for path, member in self.states.items():
                if not member.stop or member.stop["id"] != stop["id"]:
                    continue
                member.stop = None
                member.commands = [command for command in member.commands if command["id"] > stop["id"]]
                if stop["command"] == "/decommission":
                    member.retired = True
                    if path in self.engine.agents:
                        retired.append(self.engine.agents[path])
            # Work received during the old stop starts after all old ownership is settled.
            for child in sorted(self.engine.agents.values(), key=lambda a: len(a.directory.parts)):
                if child is not agent and not child.directory.is_relative_to(agent.directory):
                    continue
                member = self.states.get(child.path)
                if member and member.tasks:
                    member.retired = False
                    if not child.requires_tool_review:
                        child.resume()
                    for task in member.tasks:
                        if task["id"] > stop["id"]:
                            self.task_input(child, task)
        self.save()
        self.deliver()
        for member in retired:
            if self.retired(member.path):
                self.engine.flush(member)

    def open_directory_assignment(self, path):
        if path != "/" and path.startswith("/"):
            state = self.states.get(path)
            if state and state.tasks and not state.retired:
                return state

    def assignment_directory_unavailable(self, path):
        state = self.states.get(path)
        return bool(state and state.tasks and state.directory_missing)

    @staticmethod
    def directory_is_missing(directory):
        try:
            return not S_ISDIR(directory.stat().st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            return None

    def storage_available(self):
        return self.directory_is_missing(self.engine.root) is False

    def record_assignment_directory(self, path, missing):
        state = self.open_directory_assignment(path)
        if state is None or missing is None or missing == state.directory_missing:
            return False
        state.directory_missing = missing
        root = self.engine.root
        directory = root / path.lstrip("/")
        owners = {task["issuer"] for task in state.tasks if task["issuer"] is not None}
        for issuer in sorted(owners):
            recipient = root / issuer.lstrip("/")
            label = Path(os.path.relpath(directory, recipient)).as_posix()
            ids = ", ".join(f"#{task['id']}" for task in state.tasks if task["issuer"] == issuer)
            if missing:
                body = (f"Agent {label}'s directory or work records are unavailable. "
                        f"Open assignments {ids} still need resolution. "
                        "Check what was archived or restore the work records before resuming.")
            else:
                body = f"Agent {label}'s directory is available again. Check its open assignments {ids}."
            self.emit(issuer, body, "assignment_directory", path, source_relative=label)
            if (issuer_state := self.states.get(issuer)) is not None:
                for reference in issuer_state.delegations:
                    if reference["path"] == path:
                        reference["directory_missing"] = missing
        return owners

    def pending_assignments(self):
        return {(event["path"], event["task_id"]) for event in self.outbox
                if event["kind"] in {"task_assignment", "input"} and "task_id" in event}

    @staticmethod
    def assignment_receipts_missing(agent, state, pending):
        # A stop can hold new assignments until its prior work is settled.
        if agent is None or state.stop or any(command["command"] != "/compact" for command in state.commands):
            return False
        # A durable outbox event may still legitimately deliver an open assignment.
        return any(task["id"] not in agent.task_rows and (agent.path, task["id"]) not in pending
                   for task in state.tasks)

    def check_assignment_directories(self):
        engine = self.engine
        with engine.changed:
            if engine.stop_event.is_set() or engine.draining:
                return
            self.next_directory_check = time.monotonic() + DIRECTORY_CHECK_S
            pending = self.pending_assignments()
            checks = []
            for path in self.states:
                if (state := self.open_directory_assignment(path)) is not None:
                    task_ids = tuple(task["id"] for task in state.tasks)
                    unavailable = self.assignment_receipts_missing(engine.agents.get(path), state, pending)
                    checks.append((path, state, task_ids, state.directory_missing, unavailable))
        updates = []
        for path, state, task_ids, before, unavailable in checks:
            directory = engine.root / path.lstrip("/")
            missing = self.directory_is_missing(directory)
            if missing is False:
                missing = self.directory_is_missing(directory / ".praxis2")
            if missing is False and unavailable:
                missing = True
            if missing is False and path in self.synthetic:
                self.reload(path)
                state = self.states.get(path, state)
            if missing is not None and missing != before:
                updates.append((path, state, task_ids, before, missing))
        with engine.changed:
            if engine.stop_event.is_set() or engine.draining:
                return
            changed = {}
            outbox_size = len(self.outbox)
            for path, state, task_ids, before, missing in updates:
                if (self.open_directory_assignment(path) is state and state.directory_missing == before
                        and tuple(task["id"] for task in state.tasks) == task_ids):
                    owners = self.record_assignment_directory(path, missing)
                    if owners:
                        changed[path] = before
                        changed.update(dict.fromkeys(owners))
            if changed:
                try:
                    self.save(changed)
                except OSError:
                    for path, before in changed.items():
                        self.states[path].directory_missing = before
                    del self.outbox[outbox_size:]
                    LOG.exception("Could not save assignment directory checks; retrying.")

    def tick(self):
        now = time.time()
        dirty = False
        kill = []
        for path, state in list(self.states.items()):
            if not (state.commands or state.stop or any(
                    memory["due"] is not None and memory["due"] <= now for memory in state.memories.values())):
                continue
            agent = self.engine.agents.get(path)
            if agent is None or self.directory_is_missing(agent.log_file.parent) is not False:
                continue
            if state.retired:
                if state.commands:
                    state.commands.clear()
                    dirty = True
                continue
            if not state.stop and state.commands:
                command = state.commands[0]
                if command["command"] == "/compact":
                    if agent.forced is None and not agent.active and not agent.paused:
                        agent.forced = "work_compact"
                        self.engine.schedule(agent, 0)
                elif self.start_stop(agent, command):
                    state.commands.pop(0)
                    dirty = True
            self.update_timers(agent, state, now)
            if state.stop and state.stop["phase"] == "drain":
                for record in self.processes(agent):
                    identity = (state.stop["id"], record["pid"], record["created"])
                    if identity not in self.kill_attempts:
                        self.kill_attempts.add(identity)
                        kill.append((agent, record["pid"], record["created"]))
                if not agent.active and agent.forced is None and self.ready_stop(agent, state):
                    agent.forced = "stop"
                    agent.paused = False
                    self.engine.schedule(agent, 0)
        if dirty:
            self.save()
        self.deliver()
        return kill

    def update_timers(self, agent, state, now):
        due = [(name, memory) for name, memory in state.memories.items()
               if memory["due"] is not None and (state.stop or memory["due"] <= now)]
        if not due:
            return
        memories = state.memories.copy()
        reminders = self.reminders.get(agent.path, []).copy()
        for name, memory in due:
            if state.stop:
                del memories[name]
                continue
            remaining = memory["remaining"]
            content = f"Memory reminder {name}:\n{memory['content']}"
            if remaining == 1:
                del memories[name]
                content += self.memory_release(memory)
            else:
                memories[name] = {**memory, "due": now + memory["period"],
                                  "remaining": remaining - 1 if remaining is not None else None}
            reminders.append({"id": uuid4().hex, "content": content, "kind": "memory_timer", "source": "harness"})
        self.update_memories(agent, state, memories, reminders, now)

    def next_timer(self):
        due = None
        for path, state in self.states.items():
            if state.retired or not state.memories:
                continue
            deadline = min((memory["due"] for memory in state.memories.values() if memory["due"] is not None),
                           default=None)
            if deadline is not None and (due is None or deadline < due):
                agent = self.engine.agents.get(path)
                if agent is not None and self.directory_is_missing(agent.log_file.parent) is False:
                    due = deadline
        return due

    def run(self):
        while not self.engine.stop_event.is_set():
            if not self.storage_available():
                with self.engine.changed:
                    self.engine.changed.wait_for(self.engine.stop_event.is_set, DIRECTORY_CHECK_S)
                continue
            if time.monotonic() >= self.next_directory_check:
                self.check_assignment_directories()
            with self.engine.changed:
                if self.engine.stop_event.is_set():
                    return
                if self.engine.draining:
                    self.engine.changed.wait()
                    continue
                kills = self.tick()
                if not kills:
                    due = self.next_timer()
                    timeout = max(0, self.next_directory_check - time.monotonic())
                    if due is not None:
                        timeout = min(timeout, max(0, due - time.time()))
                    self.engine.changed.wait(timeout)
            for agent, pid, created in kills:
                try:
                    self.engine.processes.kill(agent, pid, expected_created=created)
                except ToolError as exc:
                    with self.engine.changed:
                        if not self.engine.stop_event.is_set() and pid in self.engine.processes.running:
                            path = self.engine.owner_parent(agent) or agent.path
                            label = self.engine.relative_agent_path(self.engine.agents[path], agent.path)
                            self.emit(path, f"Stopping {label}: {exc}", "agent_paused", agent.path)
                            self.save(())

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self.run, name="work", daemon=True)
            self.thread.start()
