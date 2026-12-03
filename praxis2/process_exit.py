"""Record managed POSIX command exits even while the harness is offline."""

import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from uuid import uuid4

STOP_TREE = getattr(signal, "SIGUSR1", signal.SIGTERM)
PR_SET_CHILD_SUBREAPER = 36
MAX_HARD_TIMEOUT_S = 2**31 - 1
COMMAND_POOL = "praxis2-commands"
C_GROUP_ROOT = Path("/sys/fs/cgroup")


class UnconfirmedStartup(OSError):
    """The supervisor may have started the command before losing its receipt."""


def launch(argv, *, cwd, stdin, output, stream, env, scratch, hard_timeout_s=0):
    receipt = output.with_suffix(".exit.json")
    token = uuid4().hex
    reader, writer = os.pipe()
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).resolve()), str(writer), str(receipt), token,
             str(hard_timeout_s), str(scratch), *argv],
            cwd=cwd, stdin=stdin, stdout=stream, stderr=subprocess.STDOUT, env=env,
            start_new_session=True, pass_fds=(writer,),
        )
    except BaseException:
        os.close(reader)
        raise
    finally:
        os.close(writer)
    with os.fdopen(reader, "rb") as response:
        try:
            startup = json.load(response)
        except (OSError, ValueError) as error:
            raise UnconfirmedStartup(f"Startup could not be confirmed. Temporary files retained at {scratch}.") from error
    if "errno" in startup:
        process.wait()
        raise OSError(startup["errno"], startup["message"])
    return process, {"exit_receipt": str(receipt), "exit_token": token,
                     "reaps_descendants": startup["reaps_descendants"]}


def read_result(record):
    if "exit_receipt" not in record:
        return None, None, None, False
    try:
        data = json.loads(Path(record["exit_receipt"]).read_bytes())
    except (OSError, ValueError):
        return None, None, None, False
    token = record.get("exit_token")
    if (isinstance(token, str) and isinstance(data, dict) and data.get("token") == token
            and data.get("pid") == record["pid"] and type(data.get("code")) is int):
        reaped = data.get("descendants_reaped")
        limit = data.get("task_limit_reached")
        return (data["code"], reaped if type(reaped) is bool else None,
                limit if type(limit) is int and limit >= 2 else None,
                data.get("timed_out") is True)
    return None, None, None, False


def cgroup_membership(pid="self"):
    for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
        if line.startswith("0::/"):
            return C_GROUP_ROOT / line[4:]
    raise ValueError("No cgroup v2 membership.")


def task_capacity():
    if not sys.platform.startswith("linux") or not any(
        os.environ.get(name, "0") != "0"
        for name in ("PRAXIS2_PROCESS_TASK_LIMIT", "PRAXIS2_PROCESS_TASK_POOL_LIMIT")
    ):
        return []
    with suppress(OSError, ValueError):
        original = cgroup_membership()
        if original != C_GROUP_ROOT:
            service = original.parent
            return [
                (label, *usage)
                for label, group in (("service", service), ("shared command pool", service / COMMAND_POOL))
                if (usage := cgroup_task_usage(group)) is not None
            ]
    return []


def command_task_usage(record):
    token = record.get("exit_token")
    if not sys.platform.startswith("linux") or not isinstance(token, str):
        return None
    with suppress(OSError, ValueError):
        group = cgroup_membership(record["pid"])
        # A disappeared command can leave a record whose PID now belongs to another group.
        if group.name == f"praxis2-process-{token}":
            return cgroup_task_usage(group)
    return None


def cgroup_task_usage(group):
    try:
        current = int((group / "pids.current").read_text())
        maximum = (group / "pids.max").read_text().strip()
    except (OSError, ValueError):
        return None
    rejected = None
    with suppress(OSError, ValueError):
        events = dict(line.split() for line in (group / "pids.events.local").read_text().splitlines())
        rejected = int(events["max"]) if "max" in events else None
    return current, "unlimited" if maximum == "max" else maximum, rejected


@contextmanager
def bounded_tasks(token):
    limit = int(os.environ.get("PRAXIS2_PROCESS_TASK_LIMIT", "0"))
    pool_limit = int(os.environ.get("PRAXIS2_PROCESS_TASK_POOL_LIMIT", "0"))
    if not limit and not pool_limit:
        yield None, limit
        return
    if not sys.platform.startswith("linux") or any(ceiling != 0 and ceiling < 2 for ceiling in (limit, pool_limit)):
        raise ValueError("Managed command task limits require Linux and at least two tasks (including the supervisor).")

    try:
        original = cgroup_membership()
        if original == C_GROUP_ROOT:
            raise ValueError("The service supervisor must run inside its delegated cgroup.")
        (original.parent / "cgroup.subtree_control").write_text("+pids")
        parent = original.parent
        if pool_limit:
            # Leave space in the service for scheduling, monitoring and HTTP requests
            # even when several individually bounded commands are busy together.
            parent = original.parent / COMMAND_POOL
            parent.mkdir(exist_ok=True)
            (parent / "pids.max").write_text(str(pool_limit))
            (parent / "cgroup.subtree_control").write_text("+pids")
        group = parent / f"praxis2-process-{token}"
        group.mkdir()
    except (OSError, ValueError) as error:
        raise ValueError("Process task limits need a cgroup v2 service with delegated pids and a supervisor subgroup.") from error

    moved = False
    try:
        pid = str(os.getpid())
        if limit:
            (group / "pids.max").write_text(str(limit))
        (group / "cgroup.procs").write_text(pid)
        moved = True
        yield group, limit
    finally:
        try:
            if moved:
                (original / "cgroup.procs").write_text(str(os.getpid()))
            group.rmdir()
        except OSError:
            print("Praxis2 could not remove the command's cgroup.", file=sys.stderr)


def task_limit_reached(group):
    if group is None:
        return False
    try:
        return any(line.startswith("max ") and int(line.split()[1]) > 0
                   for line in (group / "pids.events").read_text().splitlines())
    except OSError:
        return False


def adopt_descendants():
    children = Path("/proc/thread-self/children")
    if not sys.platform.startswith("linux") or not children.is_file():
        return None
    import ctypes

    # Linux reparents orphaned descendants to this supervisor, including children
    # that started another session. A new Harness process is never their owner.
    if ctypes.CDLL(None).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0:
        return children
    return None


def reap_descendants(children):
    terminate_until = monotonic() + .25
    kill_until = terminate_until + 1
    terminated = set()
    while True:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return True
        now = monotonic()
        # Only signal our own children. Until we reap them their PIDs cannot be reused.
        remaining = {int(pid) for pid in children.read_text().split()}
        killing = now >= terminate_until
        for pid in remaining if killing else remaining - terminated:
            try:
                os.kill(pid, signal.SIGKILL if killing else signal.SIGTERM)
            except ProcessLookupError:
                pass
        terminated = remaining
        if now >= kill_until:
            print("Praxis2 could not reap all command descendants before the exit deadline.", file=sys.stderr)
            return False
        sleep(.02)


def wait_for_worker(worker):
    while True:
        # Leave the worker waitable until stop requests can no longer signal its PID.
        status = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOWAIT)
        if status is None or status.si_pid is None:
            raise ChildProcessError("No waitable child process.")
        pid = status.si_pid
        if pid == worker.pid:
            signal.signal(STOP_TREE, signal.SIG_IGN)
            return worker.wait()
        os.waitpid(pid, 0)


def supervise(startup_fd, receipt, token, hard_timeout_s, scratch, argv):
    # The worker inherits the process group, but exec restores default handlers.
    # Keep this supervisor alive long enough to observe an interrupted worker.
    def ignore_group_signal(_signum, _frame):
        pass

    def stop_worker(_signum, _frame):
        # Popen.kill() can poll and reap the worker, consuming the exit event we need.
        try:
            os.kill(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    timed_out = False

    def expire(_signum, _frame):
        nonlocal timed_out
        # A worker that already exited retains its actual result.
        try:
            exited = os.waitid(os.P_PID, worker.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        except ChildProcessError:
            return
        if exited is None:
            timed_out = True
            stop_worker(None, None)

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, ignore_group_signal)
    with ExitStack() as scope:
        with os.fdopen(int(startup_fd), "w", encoding="utf-8") as startup:
            try:
                group, limit = scope.enter_context(bounded_tasks(token))
                children = adopt_descendants()
                if hard_timeout_s and children is None:
                    raise ValueError("A hard timeout requires Linux process-tree supervision.")
                scratch_path = Path(scratch)
                scratch_stat = scratch_path.stat(follow_symlinks=False)
                worker = subprocess.Popen(argv)
            except (OSError, ValueError) as error:
                json.dump({"errno": getattr(error, "errno", None), "message": str(error)}, startup)
                return
            if children is not None:
                signal.signal(STOP_TREE, stop_worker)
            json.dump({"reaps_descendants": children is not None}, startup)
        if hard_timeout_s:
            signal.signal(signal.SIGALRM, expire)
            signal.setitimer(signal.ITIMER_REAL, hard_timeout_s)
        try:
            code = wait_for_worker(worker) if children is not None else worker.wait()
        finally:
            if hard_timeout_s:
                signal.setitimer(signal.ITIMER_REAL, 0)
        result = {"token": token, "pid": os.getpid(), "code": code}
        if timed_out:
            result["timed_out"] = True
        if children is not None:
            try:
                reaped = reap_descendants(children)
            except OSError as error:
                print(f"Praxis2 could not finish cleaning up command descendants: {error}", file=sys.stderr)
                reaped = False
            # A signal exit is where the caller needs confirmation before attempting cleanup.
            # Retain failures even on ordinary exits, including when the log preview is empty.
            if code < 0 or not reaped:
                result["descendants_reaped"] = reaped
            if reaped:
                try:
                    current = scratch_path.stat(follow_symlinks=False)
                    if not os.path.samestat(scratch_stat, current) or scratch_path.resolve() != scratch_path:
                        raise OSError("the original temporary directory was replaced")
                    shutil.rmtree(scratch_path)
                except FileNotFoundError:
                    pass
                except OSError as error:
                    print(f"Praxis2 retained the command's temporary directory: {error}", file=sys.stderr)
        if task_limit_reached(group):
            result["task_limit_reached"] = limit
    target = NamedTemporaryFile(  # noqa: SIM115
        mode="w", encoding="utf-8", dir=Path(receipt).parent, prefix=".process-exit-", delete=False)
    try:
        with target:
            json.dump(result, target)
            target.flush()
            os.fsync(target.fileno())
        os.replace(target.name, receipt)
    finally:
        Path(target.name).unlink(missing_ok=True)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(supervise(  # type: ignore[call-arg]
        sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5], sys.argv[6:]))
