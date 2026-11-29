"""Record managed POSIX command exits even while the harness is offline."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from uuid import uuid4


STOP_TREE = getattr(signal, "SIGUSR1", None)
PR_SET_CHILD_SUBREAPER = 36


def launch(argv, *, cwd, stdin, output, stream, env):
    receipt = output.with_suffix(".exit.json")
    token = uuid4().hex
    reader, writer = os.pipe()
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).resolve()), str(writer), str(receipt), token, *argv],
            cwd=cwd, stdin=stdin, stdout=stream, stderr=subprocess.STDOUT, env=env,
            start_new_session=True, pass_fds=(writer,),
        )
    except BaseException:
        os.close(reader)
        raise
    finally:
        os.close(writer)
    with os.fdopen(reader, "rb") as response:
        startup = json.load(response)
    if "errno" in startup:
        process.wait()
        raise OSError(startup["errno"], startup["message"])
    return process, {"exit_receipt": str(receipt), "exit_token": token,
                     "reaps_descendants": startup["reaps_descendants"]}


def read_result(record):
    if "exit_receipt" not in record:
        return None, None, None
    try:
        data = json.loads(Path(record["exit_receipt"]).read_bytes())
    except (OSError, ValueError):
        return None, None, None
    token = record.get("exit_token")
    if (isinstance(token, str) and isinstance(data, dict) and data.get("token") == token
            and data.get("pid") == record["pid"] and type(data.get("code")) is int):
        reaped = data.get("descendants_reaped")
        limit = data.get("task_limit_reached")
        return (data["code"], reaped if type(reaped) is bool else None,
                limit if type(limit) is int and limit >= 2 else None)
    return None, None, None


@contextmanager
def bounded_tasks(token):
    setting = os.environ.get("PRAXIS2_PROCESS_TASK_LIMIT", "0")
    limit = int(setting)
    if limit == 0:
        yield None, limit
        return
    if limit < 2 or not sys.platform.startswith("linux"):
        raise ValueError("PRAXIS2_PROCESS_TASK_LIMIT requires Linux and at least two tasks (including the supervisor).")

    try:
        membership = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                          if line.startswith("0::/"))
        original = Path("/sys/fs/cgroup") / membership.lstrip("/")
        if original == Path("/sys/fs/cgroup"):
            raise ValueError("The service supervisor must run inside its delegated cgroup.")
        group = original.parent / f"praxis2-process-{token}"
        (original.parent / "cgroup.subtree_control").write_text("+pids")
        group.mkdir()
    except (OSError, StopIteration) as error:
        raise ValueError("Process task limits need a cgroup v2 service with delegated pids and a supervisor subgroup.") from error

    moved = False
    try:
        pid = str(os.getpid())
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
        pid = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOWAIT).si_pid
        if pid == worker.pid:
            signal.signal(STOP_TREE, signal.SIG_IGN)
            return worker.wait()
        os.waitpid(pid, 0)


def supervise(startup_fd, receipt, token, argv):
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

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, ignore_group_signal)
    with ExitStack() as scope:
        with os.fdopen(int(startup_fd), "w", encoding="utf-8") as startup:
            try:
                group, limit = scope.enter_context(bounded_tasks(token))
                children = adopt_descendants()
                worker = subprocess.Popen(argv)
            except (OSError, ValueError) as error:
                json.dump({"errno": getattr(error, "errno", None), "message": str(error)}, startup)
                return
            if children is not None:
                signal.signal(STOP_TREE, stop_worker)
            json.dump({"reaps_descendants": children is not None}, startup)
        code = wait_for_worker(worker) if children is not None else worker.wait()
        result = {"token": token, "pid": os.getpid(), "code": code}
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
        if task_limit_reached(group):
            result["task_limit_reached"] = limit
    target = NamedTemporaryFile(mode="w", encoding="utf-8", dir=Path(receipt).parent,
                                prefix=".process-exit-", delete=False)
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
    sys.exit(supervise(*sys.argv[1:4], sys.argv[4:]))
