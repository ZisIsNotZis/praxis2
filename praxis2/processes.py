"""Run and observe commands independently of model turns."""

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from codecs import getincrementaldecoder
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, cast

import psutil

from . import process_exit
from .model import setting
from .builtin_tools import ToolError, process_text, write_atomic

UTF8Decoder = getincrementaldecoder("utf-8")
LOG = logging.getLogger(__name__)

EMPTY_PROCESS_STATUS = ("No managed processes. There is no command to wait for. "
                        "To start the next command, pass argv.")
WAIT_NOTICE_S = 180
BACKGROUND_NOTICE_S = 3600
WSL_HOST = os.name == "posix" and "microsoft" in os.uname().release.casefold()


def windows_wsl_argv(argv):
    """Keep inline scripts literal through the Windows WSL launcher."""
    if os.name != "nt" or len(argv) < 3 or argv[1] not in {"-c", "-lc", "-cl"}:
        return argv
    if Path(argv[0]).name.casefold() not in {"bash", "bash.exe"}:
        return argv
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    bash = shutil.which(argv[0])
    wsl = system / "wsl.exe"
    if bash and Path(bash).resolve() == (system / "bash.exe").resolve() and wsl.is_file():
        return [str(wsl), "--exec", "bash", *argv[1:]]
    return argv


def incomplete_utf8_bytes(data):
    decoder = UTF8Decoder(errors="replace")
    decoder.decode(data[-3:])
    return len(decoder.getstate()[0])


def managed_temp(directory):
    return directory / ".tmp" / "praxis2"


def create_command_scratch(directory):
    base = managed_temp(directory).resolve()
    if not base.is_relative_to(directory / ".tmp"):
        raise ToolError("The managed temporary directory must stay inside your repository's .tmp directory.")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with suppress(FileExistsError), (base / ".gitignore").open("x", encoding="utf-8") as ignore:
        ignore.write("*\n")
    return Path(tempfile.mkdtemp(dir=base, prefix="run-"))


def child_environment(scratch):
    env = {key: value for key, value in os.environ.items()
           if not any(word in key.upper() for word in ("API_KEY", "PASSWORD", "SECRET", "TOKEN"))}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    temp_names = ("TMPDIR", "TEMP", "TMP")
    env.update(dict.fromkeys(temp_names, str(scratch)))
    if WSL_HOST:
        entries = [entry for entry in env.get("WSLENV", "").split(":")
                   if entry and entry.partition("/")[0].upper() not in temp_names]
        env["WSLENV"] = ":".join([*entries, *(f"{name}/pw" for name in temp_names)])
    return env


def process_identity(pid, created):
    try:
        process = psutil.Process(pid)
        if abs(process.create_time() - created) < .01 and process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
            return process
    except psutil.Error:
        pass
    return None


@contextmanager
def recovered_poll(record):
    if os.name != "nt":
        yield None
        return
    import _winapi

    # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    rights = 0x1000 | _winapi.SYNCHRONIZE
    handle = None
    try:
        try:
            handle = _winapi.OpenProcess(rights, False, record["pid"])
        except OSError:
            pass
        if handle is None or process_identity(record["pid"], record["created"]) is None:
            yield None
        else:
            def poll():
                if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0:
                    return _winapi.GetExitCodeProcess(handle)
                return None

            yield poll
    finally:
        if handle is not None:
            _winapi.CloseHandle(handle)


class Processes:
    def __init__(self, engine):
        self.engine = engine
        self.running = {}
        self.unattached = {}
        self.watches = {}
        self.thread = None

    def save(self, owner):
        path = owner.log_file.parent / "processes.json"
        if not path.parent.is_dir():
            return
        records = [*self.unattached.get(owner.path, ()),
                   *({**record, "agent": "/"} for record in self.running.values()
                     if record.get("journal", record["agent"]) == owner.path)]
        data = json.dumps(records, ensure_ascii=False, indent=2).encode()
        if not path.exists() or path.read_bytes() != data:
            write_atomic(path, data)

    def restore(self):
        agents = self.engine.agents
        by_directory = {agent.directory: agent for agent in agents.values()}
        journals, own_records, legacy_records = set(), [], []
        for storage_owner in agents.values():
            path = storage_owner.log_file.parent / "processes.json"
            if not path.exists():
                continue
            journals.add(storage_owner.path)
            unattached = []
            try:
                records = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(records, list):
                continue
            for record in records:
                # Older journals also stored descendants, relative to the old root.
                directory = (Path(record["owner_directory"]).resolve() if "owner_directory" in record else
                             (storage_owner.directory / record["agent"].lstrip("/")).resolve())
                owner = by_directory.get(directory)
                if owner is None:
                    unattached.append(record)
                else:
                    records = own_records if owner is storage_owner else legacy_records
                    record = {**record, "agent": owner.path}
                    if "owner_directory" in record:
                        record["journal"] = storage_owner.path
                    records.append((record, owner))
            self.unattached[storage_owner.path] = unattached
        seen = {(record["pid"], record["created"]) for record in self.running.values()}
        owners = set()
        for record, owner in (*own_records, *legacy_records):
            identity = (record["pid"], record["created"])
            if identity in seen:
                continue
            seen.add(identity)
            if process_identity(record["pid"], record["created"]):
                self.running[record["pid"]] = record
                owners.add(record.get("journal", owner.path))
                self.monitor(record, None)
            else:
                code, reaped, task_limit, timed_out = process_exit.read_result(record)
                status = (f"exited with code {code}" if code is not None else
                          "disappeared while Praxis2 was offline. Exit status unknown")
                self.queue_exit(owner, record, status, self.read_pending_output(record),
                                reaped=reaped, task_limit=task_limit, timed_out=timed_out)
                self.engine.process_update(record, "exited")
        # Older records move down the tree. Save their destinations before the source.
        for path in sorted(journals | owners, key=lambda name: (-len(PurePosixPath(name).parts), name)):
            self.save(agents[path])

    def migrate_retained(self):
        for record in tuple(self.running.values()):
            if not record.get("retained"):
                continue
            owner = self.engine.agents[record["agent"]]
            if self.engine.owner_parent(owner) is not None:
                release = self.handoff(owner, record, None)
                self.engine.receive(owner, release, None, "process", kind="process", pid=record["pid"])
            else:
                record.pop("retained")
                self.save(owner)

    def start(self, agent, call_id, tools, argv, cwd=".", report_interval_s=None, soft_timeout_s=None, read_only=False,
              stdin=None, reason="", name=None, output_chars=None, capture_output=True, *,
              wait_for_event=False, hard_timeout_s=0):
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            raise ToolError("Provide a nonempty argv array of strings.")
        if read_only:
            raise ToolError("A read-only process sandbox is unavailable in this deployment.")
        if stdin is not None and not isinstance(stdin, str):
            raise ToolError("stdin must be UTF-8 text of at most 128,000 bytes.")
        input_bytes = stdin.encode("utf-8") if stdin is not None else None
        if input_bytes is not None and len(input_bytes) > 128_000:
            raise ToolError("stdin must be UTF-8 text of at most 128,000 bytes.")
        workdir = tools.resolve(cwd, existing=True)
        if not workdir.is_dir():
            raise ToolError("cwd must be a directory.")
        program = Path(argv[0])
        launch_argv = argv
        if not program.is_absolute() and ("/" in argv[0] or "\\" in argv[0]):
            launch_argv = [str(tools.resolve(str(workdir / program), existing=True)), *argv[1:]]
        launch_argv = windows_wsl_argv(launch_argv)
        interval = setting("PROCESS_REPORT_INTERVAL_S", 300, int) if report_interval_s is None else report_interval_s
        default_deadline = WAIT_NOTICE_S if wait_for_event else BACKGROUND_NOTICE_S
        deadline = setting("PROCESS_SOFT_TIMEOUT_S", default_deadline, int) if soft_timeout_s is None else soft_timeout_s
        if interval < 0 or deadline < 0:
            raise ToolError("Process interval and timeout must be nonnegative.")
        if (type(hard_timeout_s) is not int
                or not 0 <= hard_timeout_s <= process_exit.MAX_HARD_TIMEOUT_S):
            raise ToolError("Process hard_timeout_s must be an integer from 0 through 2147483647.")
        if hard_timeout_s and os.name == "nt":
            raise ToolError("A hard timeout requires Linux process-tree supervision. On Windows, set a deadline "
                            "in the command and omit hard_timeout_s. soft_timeout_s only sends a reminder.")
        if output_chars is not None and (type(output_chars) is not int or output_chars < 0):
            raise ToolError("Process output_chars must be a nonnegative integer.")
        if type(capture_output) is not bool:
            raise ToolError("Process capture_output must be boolean.")
        executable = re.sub(r"[^\w.-]+", "_", Path(argv[0]).name).strip(".") or "process"
        date = datetime.now(UTC)
        logs = agent.log_file.parent / "process" / executable
        logs.mkdir(parents=True, exist_ok=True)
        label = re.sub(r"[^\w.-]+", "-", name or "process")[:48].strip(".-") or "process"
        output = logs / f"run-{label}.txt"
        windows = os.name == "nt"
        with ExitStack() as launch_scope, ExitStack() as log_stack:
            scratch = create_command_scratch(agent.directory)
            launch_scope.callback(shutil.rmtree, scratch, ignore_errors=True)
            source = (tempfile.TemporaryFile(dir=scratch)  # noqa: SIM115
                      if input_bytes is not None else nullcontext(subprocess.DEVNULL))
            input_stream: Any = log_stack.enter_context(source)
            try:
                stream = log_stack.enter_context(open(output, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)))
            except FileExistsError:
                stream = log_stack.enter_context(tempfile.NamedTemporaryFile(
                    dir=logs, prefix=f"run-{label}-", suffix=".txt", delete=False))
                output = Path(stream.name)
            if input_bytes is not None:
                input_stream.write(input_bytes)
                input_stream.seek(0)
            environment: dict[str, str] = {}
            try:
                environment = child_environment(scratch)
                receipt = {}
                stdout = stream if capture_output else subprocess.DEVNULL
                if windows:
                    process = subprocess.Popen(
                        launch_argv, cwd=workdir, stdin=input_stream, stdout=stdout,
                        stderr=subprocess.STDOUT, env=environment, shell=False,
                        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                        | getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                else:
                    process, receipt = process_exit.launch(launch_argv, cwd=workdir, stdin=input_stream,
                                                           output=output, stream=stdout, env=environment,
                                                           scratch=scratch, hard_timeout_s=hard_timeout_s)
            except (OSError, ValueError) as exc:
                if isinstance(exc, process_exit.UnconfirmedStartup):
                    launch_scope.pop_all()
                else:
                    with suppress(OSError):
                        stream.close()
                        output.unlink()
                hint = "Check the installed executable path."
                if (isinstance(exc, FileNotFoundError) and launch_argv[0] == "python"
                        and shutil.which("python3", path=os.pathsep.join(os.get_exec_path(environment)))):
                    hint = "Use 'python3' if the script supports the installed Python 3 interpreter."
                raise ToolError(f"Cannot start {argv[0]!r} from {str(workdir)!r}. {hint} {exc}") from None
            launch_scope.pop_all()
        try:
            created = psutil.Process(process.pid).create_time()
        except psutil.NoSuchProcess:
            created = date.timestamp()
        record = {"agent": agent.path, "pid": process.pid, "created": created, "started_at": date.isoformat(),
                  "argv": argv, "cwd": str(workdir), "output": str(output), "call_id": call_id,
                  "interval": interval, "deadline": deadline, "cursor": 0, "warned": False, "reason": reason}
        record.update(receipt, spawn_path=cwd, stdin=stdin, temporary=str(scratch))
        if soft_timeout_s is None and "PRAXIS2_PROCESS_SOFT_TIMEOUT_S" not in os.environ:
            record["uses_default_deadline"] = True
        if hard_timeout_s:
            record["hard_timeout_s"] = hard_timeout_s
        if name is not None:
            record.update(name=name, spawn_name=name)
        if output_chars is not None:
            record["output_chars"] = output_chars
        if not capture_output:
            record["capture_output"] = False
        with self.engine.changed:
            self.running[process.pid] = record
            try:
                self.save(agent)
            except OSError:
                self.running.pop(process.pid, None)
                try:
                    if record.get("reaps_descendants"):
                        process.send_signal(cast(int, process_exit.STOP_TREE))
                    else:
                        process.kill()
                except OSError:
                    pass
                raise
            self.engine.process_update(record, "started")
            self.monitor(record, process)
        reminder = (f"\nIf it is still running after {deadline}s, you get a reminder and the process continues."
                    if deadline and (wait_for_event or soft_timeout_s is not None) else "")
        cutoff = f"\nThe supervisor stops the command after {hard_timeout_s}s." if hard_timeout_s else ""
        capture_notice = "Output capture is off. " if not capture_output else ""
        return (f"Started process {name if name is not None else process.pid}. {capture_notice}"
                f"Output: {self.log_label(agent, output)} (project-relative)\n"
                "The exit notification includes the result." + reminder + cutoff)

    @staticmethod
    def log_label(agent, output):
        try:
            return Path(os.path.relpath(output, agent.directory)).as_posix()
        except ValueError:
            return str(output)

    def named(self, agent, name):
        return next((p for p in self.running.values()
                     if p["agent"] == agent.path and str(p.get("name", p["pid"])) == name), None)

    @staticmethod
    def release(record):
        from .work import RELEASE
        options = {"name": record.get("spawn_name", record.get("name", str(record["pid"]))),
                   "argv": record.get("argv"), "path": record.get("spawn_path", record.get("cwd")),
                   "report_interval_s": record.get("spawn_interval", record.get("interval")),
                   "soft_timeout_s": record.get("spawn_deadline", record.get("deadline"))}
        if record.get("stdin") is not None:
            options["stdin"] = record["stdin"]
        if "hard_timeout_s" in record:
            options["hard_timeout_s"] = record["hard_timeout_s"]
        if "output_chars" in record:
            options["output_chars"] = record["output_chars"]
        if "capture_output" in record:
            options["capture_output"] = record["capture_output"]
        return ("\nStarted with: " + json.dumps(options, ensure_ascii=False)
                + (f"\nReason: {record['reason']}" if record.get("reason") else "") + "\n" + RELEASE)

    def describe(self, agent, record):
        view = self.engine.process_view(record)
        view.pop("agent")
        view.pop("retained")
        view["name"] = str(record.get("name", record["pid"]))
        view["output"] = self.log_label(agent, record["output"])
        view["report_interval_s"] = record.get("interval")
        if "spawn_deadline" in record:
            view["soft_timeout_s"] = record["deadline"]
        if "hard_timeout_s" in record:
            view["hard_timeout_s"] = record["hard_timeout_s"]
        if "output_chars" in record:
            view["output_chars"] = record["output_chars"]
        if "capture_output" in record:
            view["capture_output"] = record["capture_output"]
        return json.dumps(view, ensure_ascii=False)

    def invoke(self, agent, call_id, tools, *, name, argv=None, path=None, action="spawn", reason="",
               wait_for_event=False, **options):
        if action == "resources":
            if name is not None or argv is not None or path or wait_for_event or options:
                raise ToolError("Process resources accepts only reason.")
            memory = psutil.virtual_memory()
            cpu = psutil.cpu_percent(interval=.1)
            temporary = managed_temp(agent.directory)
            while temporary != agent.directory and not temporary.is_dir():
                temporary = temporary.parent
            volumes = [("workspace", agent.directory), ("temp directory", temporary)]
            default_temp = Path("/tmp")
            if os.name != "nt" and default_temp != temporary and default_temp.is_dir():
                volumes.append(("/tmp", default_temp))
            space = []
            for label, directory in volumes:
                available = "unavailable"
                with suppress(OSError):
                    available = f"{shutil.disk_usage(directory).free / 2**30:.2f} GiB"
                space.append(f"{label} {available}")
            capacity = []
            for label, current, maximum, rejected in process_exit.task_capacity():
                count = f", local rejected forks in current counter {rejected}" if rejected is not None else ""
                capacity.append(f"{label} {current} / {maximum}{count}")
            limits = f" Linux processes and threads: {'; '.join(capacity)}." if capacity else ""
            return (f"Host resources: {memory.available / 2**30:.1f} / {memory.total / 2**30:.1f} GiB RAM available. "
                    f"CPU {cpu:.0f}% over 100 ms. Disk free: {', '.join(space)}.{limits}")
        if name is not None or action not in {"status", "spawn"}:
            if not isinstance(name, str) or not name.strip() or len(name) > 160 or "\n" in name or "\r" in name:
                raise ToolError("Provide a short process name.")
            name = name.strip()
        if action == "spawn" and name and re.search(r'"\s*,\s*"[a-z_][a-z_0-9]*"\s*:', name):
            raise ToolError("Use a short process name and provide spawn options as separate fields.")
        with self.engine.changed:
            owner = agent
            if action == "reclaim" or (action == "status" and path):
                if argv is not None or options or wait_for_event:
                    raise ToolError("For a paused child, provide path and optionally name for status, or path and name to reclaim.")
                owner = self.paused_process_owner(agent, path)
            record = self.named(owner, name) if name is not None else None
            if action == "status":
                if argv is not None or options:
                    raise ToolError("Process status accepts only name, path, reason and wait_for_event.")
                records = self.engine.work.processes(owner) if name is None else [record] if record else []
                if not records:
                    if wait_for_event:
                        if any(not pending.get("background_process")
                               and (exited := pending.get("process_exit_name")) is not None
                               and (name is None or exited == name) for pending in agent.pending):
                            return "The process exited during this turn. Its exit result will follow."
                        raise ToolError("No matching managed process to wait for. Look for its exit event. "
                                        "If the result is your next step, set wait_for_event=true on the spawn itself.")
                    return (f'No managed process named "{name}".' if name is not None else
                            EMPTY_PROCESS_STATUS)
                waitable = [item for item in records if not item.get("background")]
                if wait_for_event and not waitable:
                    raise ToolError("The selected processes are kept in the background. Use a separate finite check.")
                if (wait_for_event and all(item.get("warned") for item in waitable)
                        and agent.wake_at is None and not self.engine.work.can_wait(agent)):
                    raise ToolError("The process already sent its soft timeout reminder and has no hard deadline. "
                                    "Check its output, choose whether it should continue, or schedule a reminder "
                                    "before waiting again.")
                if wait_for_event:
                    for item in waitable:
                        self.shorten_default_wait(item)
                status = "Managed processes:\n" + "\n".join(self.describe(agent, item) for item in records)
                if record is not None and (capacity := process_exit.command_task_usage(record)) is not None:
                    current, maximum, rejected = capacity
                    status += f"\nLinux command processes and threads: {current} / {maximum}"
                    if rejected is not None:
                        status += f", local rejected forks in current counter {rejected}"
                    status += "."
                if (record is not None and not wait_for_event and not record.get("background")
                        and record.get("hard_timeout_s")):
                    status += "\nIf the next step needs this result, set wait_for_event=true on this status call."
                return status
            if action == "spawn":
                if record is not None:
                    raise ToolError(f'A running process named "{name}" already exists here.\n'
                                    f'Existing record: {self.describe(agent, record)}')
                return self.start(agent, call_id, tools, argv, cwd=path or ".", name=name, reason=reason,
                                  wait_for_event=wait_for_event, **options)
            if action not in {"report", "kill", "interrupt", "handoff", "reclaim", "background"}:
                raise ToolError("Unknown process action.")
            if argv is not None or (path and action not in {"handoff", "reclaim"}) or (options and action != "report"):
                raise ToolError(f"process action={action} does not accept spawn options.")
            if record is None or not process_identity(record["pid"], record["created"]):
                label = "this Agent" if owner is agent else self.engine.relative_agent_path(agent, owner.path)
                raise ToolError(f'No running process named "{name}" owned by {label}.')
            if action == "reclaim":
                label = self.engine.relative_agent_path(agent, owner.path)
                claimed = self.transfer(owner, record, agent)
                return f'Reclaimed "{name}" from {label} as "{claimed}".'
            if action == "background":
                return self.keep_in_background(record)
            if action == "report":
                if record.get("background"):
                    raise ToolError("Background processes do not send periodic updates. Use status or read the log.")
                interval = options.get("report_interval_s")
                if options.keys() != {"report_interval_s"} or type(interval) is not int or interval < 0:
                    raise ToolError("Process report requires only a name and a nonnegative report_interval_s.")
                return self.set_report_interval(agent, record, interval)
            if action == "kill":
                return self.kill(agent, record["pid"], expected_created=record["created"])
            if action == "interrupt":
                if os.name == "nt":
                    raise ToolError("This Windows process cannot receive a console interrupt. It is still running.")
                os.killpg(record["pid"], signal.SIGINT)
                return f'Interrupt requested for "{name}". Its exit will be reported separately.'
            return self.handoff(agent, record, path)

    def keep_in_background(self, record):
        if not record.get("background"):
            record["background"] = True
            try:
                self.save(self.engine.agents[record.get("journal", record["agent"])])
            except OSError:
                record.pop("background")
                raise
            self.engine.revision += 1
            self.engine.changed.notify_all()
        name = record.get("name") or record["pid"]
        return f'Keeping "{name}" managed in the background without waiting for its exit.'

    def shorten_default_wait(self, record):
        if ("spawn_deadline" in record or not record.get("uses_default_deadline")
                or not self.has_timeout_notice(record)):
            return
        deadline = int(max(0, time.time() - record["created"])) + WAIT_NOTICE_S
        if deadline >= record["deadline"]:
            return
        previous = record["deadline"]
        record["spawn_deadline"] = previous
        record["deadline"] = deadline
        try:
            self.save(self.engine.agents[record.get("journal", record["agent"])])
        except OSError:
            record["deadline"] = previous
            del record["spawn_deadline"]
            raise

    def set_report_interval(self, agent, record, interval):
        previous = record["interval"]
        if interval != previous:
            had_spawn_interval = "spawn_interval" in record
            record.setdefault("spawn_interval", previous)
            record["interval"] = interval
            try:
                self.save(self.engine.agents[record.get("journal", agent.path)])
            except OSError:
                record["interval"] = previous
                if not had_spawn_interval:
                    record.pop("spawn_interval")
                raise
        schedule = f"every {interval}s" if interval else "off"
        name = record.get("name", record["pid"])
        return f'Periodic updates for "{name}": {schedule}.'

    def paused_process_owner(self, agent, path):
        engine = self.engine
        child = engine.lookup(engine.resolve_agent_path(agent, path))
        if (engine.owner_parent(child) != agent.path or not engine.work.child_is_paused(child)
                or child.active or child.turn_started_ms is not None):
            raise ToolError("Specify a direct child that is paused and outside a running turn.")
        return child

    def handoff(self, agent, record, path):
        engine = self.engine
        target = engine.lookup(engine.resolve_agent_path(agent, path, default_parent=True))
        if engine.work.retired(target.path) or target.paused:
            raise ToolError("The recipient must be an available Agent.")
        if (engine.owner_parent(agent) != target.path
                and (engine.owner_parent(target) != agent.path or not engine.work.active(target.path))):
            raise ToolError("Hand off to your direct parent or an engaged direct child.")
        old_name = str(record.get("name", record["pid"]))
        release = self.release(record)
        name = self.transfer(agent, record, target)
        return f'Handed "{old_name}" to {engine.relative_agent_path(agent, target.path)} as "{name}".' + release

    def transfer(self, agent, record, target):
        engine = self.engine
        before = record.copy()
        old_name = str(record.get("name", record["pid"]))
        label = engine.relative_agent_path(target, agent.path)
        base = f"{label}/{old_name}"
        name = base
        suffix = 2
        while self.named(target, name) is not None:
            name = f"{base}-{suffix}"
            suffix += 1
        transferred = datetime.now(UTC).isoformat(timespec="milliseconds")
        record.update(agent=target.path, name=name, owner_directory=str(target.directory), owned_since=transferred,
                      journal=record.get("journal", agent.path))
        record.pop("retained", None)
        try:
            self.save(engine.agents[record["journal"]])
        except OSError:
            record.clear()
            record.update(before)
            raise
        engine.process_update(before, "exited", at=transferred)
        engine.process_update(record, "started")
        engine.receive(target, f'Process "{name}" transferred from {label}. Output: {self.log_label(target, record["output"])}',
                       "high", "process", kind="process", pid=record["pid"], log_path=record["output"])
        return name

    def kill(self, agent, pid, *, expected_created=None):
        with self.engine.changed:
            record = self.running.get(pid)
            if record is None or record["agent"] != agent.path:
                raise ToolError(f"No running process {pid} owned by this Agent.")
            if expected_created is not None and record["created"] != expected_created:
                raise ToolError(f"Process {pid} no longer has the expected identity.")
            process = process_identity(pid, record["created"])
            if not process:
                raise ToolError(f"Process {pid} has already exited.")
            if record.get("reaps_descendants"):
                try:
                    process.send_signal(process_exit.STOP_TREE)
                except psutil.NoSuchProcess:
                    return f"Process {pid} has exited."
                except psutil.Error as exc:
                    raise ToolError(f"Cannot stop process {pid}: {exc}") from exc
                return f"Stop requested for process {pid}. Its exit will be reported separately."
            try:
                descendants = process.children(recursive=True)
            except psutil.NoSuchProcess:
                return f"Process {pid} has exited."
            except psutil.Error as exc:
                raise ToolError(f"Cannot inspect descendants of process {pid}: {exc}") from exc
        errors = []
        for item in [*reversed(descendants), process]:
            try:
                item.kill()
            except psutil.NoSuchProcess:
                pass
            except psutil.Error as exc:
                errors.append(f"{item.pid}: {exc}")
        if errors:
            raise ToolError("Could not stop all processes: " + ", ".join(errors))
        return f"Stopped process {pid} and its observed descendants."

    def monitor(self, record, process):
        stack = ExitStack()
        poll = stack.enter_context(recovered_poll(record)) if process is None else process.poll
        self.watches[record["pid"]] = (record, poll, stack, time.time())
        if self.thread is None:
            self.thread = threading.Thread(target=self.observe, daemon=True, name="praxis2-processes")
            self.thread.start()

    def output_since(self, record, *, final=True):
        limit = record.get("output_chars")
        path = Path(record["output"])
        if limit == 0 or not path.is_file():
            return ""
        chars = max(1, setting("PROCESS_MAX_CHARS", 8000, int) or 8000)
        if limit is not None:
            chars = min(chars, limit)
        lines = max(0, setting("PROCESS_MAX_LINES", 80, int))
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            start = min(record.get("cursor", 0), size)
            if not final and size > start:
                edge = max(start, size - 3)
                stream.seek(edge)
                size -= incomplete_utf8_bytes(stream.read(size - edge))
            stream.seek(start)
            span = size - start
            block = chars * 4
            first_block = stream.read(min(span, block))
            if span > block:
                # An artificial byte boundary must not send an otherwise valid UTF-8 line to the native decoder.
                head = process_text(first_block[:len(first_block) - incomplete_utf8_bytes(first_block)])
                tail_start = size - block
                lookbehind = min(3, tail_start - start)
                stream.seek(tail_start - lookbehind)
                last_block = stream.read(block + lookbehind)
                tail = process_text(last_block[lookbehind - incomplete_utf8_bytes(last_block[:lookbehind]):])
            else:
                head = tail = process_text(first_block)
        record["cursor"] = size
        head = head.strip()
        if span <= block and len(head) <= chars and (not lines or len(head.splitlines()) <= lines):
            return head
        tail = tail.strip()
        first_chars = max(1, chars // 3)
        first, last = head[:first_chars], tail[-(chars - first_chars):] if chars > first_chars else ""
        if lines:
            first_lines = max(1, lines // 3)
            last_lines = lines - first_lines
            first = "\n".join(first.splitlines()[:first_lines])
            last = "\n".join(last.splitlines()[-last_lines:]) if last_lines else ""
        return "\n".join(part for part in (first.rstrip(), f"[output truncated; full output: {path}]", last.lstrip())
                         if part)

    def read_pending_output(self, record, *, final=True):
        try:
            return self.output_since(record, final=final)
        except OSError as exc:
            return f"Unable to read process output: {exc}"

    def queue_exit(self, owner, record, status, output, *, reaped=None, task_limit=None, timed_out=False):
        work = self.engine.work
        pid = record["pid"]
        event_id = f"process-exit:{pid}:{record['created']}"
        if event_id in owner.work_receipts or any(event["id"] == event_id for event in work.outbox):
            return False
        name = str(record.get("name", pid))
        content = f"Process {name} {status}. Output: {self.log_label(owner, record['output'])}"
        if reaped is True:
            content += "\nThe supervisor confirmed the command's descendants exited."
        elif reaped is False:
            content += "\nThe supervisor could not confirm all command descendants exited."
        if timed_out:
            content += f"\nThe command reached its hard timeout of {record['hard_timeout_s']} seconds."
        if task_limit is not None:
            content += f"\nThe command reached its limit of {task_limit} tasks (processes and threads)."
        if (temporary := record.get("temporary")) and os.path.lexists(temporary):
            content += f"\nTemporary files remain at {self.log_label(owner, temporary)}."
        if output:
            content += f"\n{output}"
        background = record.get("background", False)
        work.emit(owner.path, content + self.release(record), "process", "process", event_id=event_id,
                  priority=None if background else "high", background_process=background,
                  call_id=record["call_id"], pid=pid, log_path=record["output"], process_exit_name=name,
                  process_release_start=len(content))
        work.save(())
        return True

    def observe(self):
        retrying = set()
        try:
            while not self.engine.stop_event.wait(.25):
                with self.engine.changed:
                    watches = tuple(self.watches.values())
                for record, poll, stack, last in watches:
                    pid = record["pid"]
                    try:
                        result = self.observe_once(record, poll, last)
                    except OSError:
                        if pid not in retrying:
                            LOG.exception("Could not record an update for process %s. Will retry.", pid)
                            retrying.add(pid)
                        continue
                    retrying.discard(pid)
                    if result is None:
                        with self.engine.changed:
                            self.watches.pop(pid, None)
                        stack.close()
                    elif result != last:
                        with self.engine.changed:
                            self.watches[pid] = (record, poll, stack, result)
        finally:
            with self.engine.changed:
                for _, _, stack, _ in self.watches.values():
                    stack.close()
                self.watches.clear()

    @staticmethod
    def has_timeout_notice(record):
        return bool(record.get("deadline") and not record.get("warned")
                    and not (record.get("retained") or record.get("background")))

    def has_wait_deadline(self, record):
        return not (record.get("background") or record.get("retained")) and (
            bool(record.get("hard_timeout_s")) or self.has_timeout_notice(record))

    def notice_due(self, record, now, last):
        if record.get("background"):
            return None
        if self.has_timeout_notice(record) and now >= record["created"] + record["deadline"]:
            return "timeout"
        if record["interval"] and now >= last + record["interval"]:
            return "progress"
        return None

    def observe_once(self, record, poll, last):
        pid = record["pid"]
        code = poll() if poll is not None else None
        ended = code is not None if poll is not None else process_identity(pid, record["created"]) is None
        now = time.time()
        if not ended and self.notice_due(record, now, last) is None:
            return last
        reaped = task_limit = None
        timed_out = False
        if ended and "exit_receipt" in record:
            code, reaped, task_limit, timed_out = process_exit.read_result(record)
        with self.engine.changed:
            if self.engine.stop_event.is_set() or self.running.get(pid) is not record:
                return None
            # Advance the real cursor only if the output still belongs to a deliverable notice.
            preview = record.copy()
        if code == 0 and preview.get("output_chars") is None:
            preview["output_chars"] = max(0, setting("PROCESS_SUCCESS_MAX_CHARS", 2000, int))
        output = self.read_pending_output(preview, final=ended)
        with self.engine.changed:
            if self.engine.stop_event.is_set() or self.running.get(pid) is not record:
                return None
            notice = "exit" if ended else self.notice_due(record, now, last)
            if notice is None:
                return last
            owner = self.engine.agents[record["agent"]]
            journal = self.engine.agents[record.get("journal", owner.path)]
            if ended:
                status = f"exited with code {code}" if code is not None else "exited; code unknown after recovery"
                if self.queue_exit(owner, record, status, output, reaped=reaped, task_limit=task_limit, timed_out=timed_out):
                    self.engine.process_update(record, "exited")
                self.running.pop(pid, None)
                try:
                    self.save(journal)
                except OSError:
                    self.running[pid] = record
                    raise
                self.engine.work.deliver()
                return None
            before = record.copy()
            if "cursor" in preview:
                record["cursor"] = preview["cursor"]
            if notice == "progress" and not output:
                return now
            if notice == "timeout":
                record["warned"] = True
                status = f"is still running after {record['deadline']} seconds"
            else:
                status = "is still running"
            try:
                self.save(journal)
            except OSError:
                record.clear()
                record.update(before)
                raise
            name = record.get("name", pid)
            self.engine.receive(owner, f"Process {name} {status}. Output: {self.log_label(owner, record['output'])}"
                                + (f"\n{output}" if output else ""),
                                "high" if notice == "timeout" else "low", "process",
                                call_id=record["call_id"], kind="process", pid=pid, log_path=record["output"])
        return now
