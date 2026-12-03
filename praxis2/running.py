"""Find live Harness instances without locking the workspace."""

from __future__ import annotations

import http.client
import json
import os
import signal
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

import psutil

from .builtin_tools import write_atomic

IGNORED_DIRECTORIES = {".git"}


def path(root):
    return Path(root) / ".praxis2" / "running"


def _read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid, port = data.get("pid"), data.get("port")
    if type(pid) is not int or pid <= 0 or type(port) is not int or not 0 < port < 65536:
        return None
    if not isinstance(data.get("started_at"), str):
        return None
    created = data.get("created")
    if created is not None and (type(created) not in (int, float) or created <= 0):
        return None
    return data


def _create_time(pid):
    try:
        return psutil.Process(pid).create_time()
    except (psutil.Error, OSError):
        return None


def _alive(pid, created=None):
    if created is not None:
        actual = _create_time(pid)
        if actual is not None and abs(actual - created) > .01:
            return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read(root):
    """Return a live instance record, or None when the marker is absent or stale."""
    record = _read(path(root))
    if record is None or not _alive(record["pid"], record.get("created")):
        return None
    return {**record, "root": str(Path(root).resolve())}


def find(start):
    """Find the nearest live Harness at or above start."""
    location = Path(start)
    if location.is_file():
        location = location.parent
    location = location.resolve()
    for directory in (location, *location.parents):
        record = read(directory)
        if record is not None:
            return record
    return None


def conflicts(root):
    """Return live instances at root, above it, or anywhere below it."""
    root = Path(root).resolve(strict=True)
    for directory in (root, *root.parents):
        record = read(directory)
        if record is not None:
            return [record]
    found = []
    root_name = os.fspath(root)
    pending = [root_name]
    while pending:
        directory = pending.pop()
        children = []
        has_marker_directory = False
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.casefold() == ".praxis2":
                        has_marker_directory = True
                    elif entry.name not in IGNORED_DIRECTORIES and entry.is_dir(follow_symlinks=False):
                        children.append(entry.path)
        except OSError:
            continue
        if has_marker_directory and directory != root_name and (record := read(directory)):
            found.append(record)
        else:
            pending.extend(reversed(children))
    return found


def claim(root, port):
    """Write this process's marker after the workspace started successfully."""
    root = Path(root).resolve(strict=True)
    record = {
        "pid": os.getpid(),
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "port": int(port),
    }
    if (created := _create_time(os.getpid())) is not None:
        record["created"] = created
    marker = path(root)
    marker.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(marker, json.dumps(record, ensure_ascii=False).encode())
    return record


def release(root):
    """Remove only this process's marker."""
    marker = path(root)
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and data.get("pid") == os.getpid():
        with suppress(FileNotFoundError):
            marker.unlink()


def relation(root, record):
    """Classify a live record relative to a prospective start root."""
    root, other = Path(root).resolve(), Path(record["root"])
    if root == other:
        return "same"
    if root.is_relative_to(other):
        return "covered"
    if other.is_relative_to(root):
        return "covers"
    return "disjoint"


def stop(record, timeout=15):
    """Ask a covered Harness to stop, then escalate if it does not exit."""
    pid, port = record["pid"], record["port"]
    if pid == os.getpid():
        return
    with suppress(OSError):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            connection.request("POST", "/api/stop", body=b"{}",
                               headers={"Content-Type": "application/json"})
            connection.getresponse().read()
        finally:
            connection.close()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.2)
    if not _alive(pid):
        return
    with suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.2)
    if _alive(pid):
        raise RuntimeError(f"Harness pid {pid} did not stop.")
