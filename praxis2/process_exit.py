"""Record managed POSIX command exits even while the harness is offline."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import NamedTemporaryFile
from uuid import uuid4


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
    if startup is not None:
        process.wait()
        raise OSError(startup["errno"], startup["message"])
    return process, {"exit_receipt": str(receipt), "exit_token": token}


def read_code(record):
    if "exit_receipt" not in record:
        return None
    try:
        data = json.loads(Path(record["exit_receipt"]).read_bytes())
    except (OSError, ValueError):
        return None
    token = record.get("exit_token")
    if (isinstance(token, str) and isinstance(data, dict) and data.get("token") == token
            and data.get("pid") == record["pid"] and type(data.get("code")) is int):
        return data["code"]
    return None


def supervise(startup_fd, receipt, token, argv):
    # The worker inherits the process group, but exec restores default handlers.
    # Keep this supervisor alive long enough to observe an interrupted worker.
    def wait_for_worker(_signum, _frame):
        pass

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, wait_for_worker)
    with os.fdopen(int(startup_fd), "w", encoding="utf-8") as startup:
        try:
            worker = subprocess.Popen(argv)
        except (OSError, ValueError) as error:
            json.dump({"errno": getattr(error, "errno", None), "message": str(error)}, startup)
            return
        json.dump(None, startup)
    code = worker.wait()
    target = NamedTemporaryFile(mode="w", encoding="utf-8", dir=Path(receipt).parent,
                                prefix=".process-exit-", delete=False)
    try:
        with target:
            json.dump({"token": token, "pid": os.getpid(), "code": code}, target)
            target.flush()
            os.fsync(target.fileno())
        os.replace(target.name, receipt)
    finally:
        Path(target.name).unlink(missing_ok=True)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(supervise(*sys.argv[1:4], sys.argv[4:]))
