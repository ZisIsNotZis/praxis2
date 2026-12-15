"""Find live Harness instances without locking the workspace."""

from __future__ import annotations

import http.client
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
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
    try:
        if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
            return False
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, OSError):
        pass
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
    return descendant_conflicts(root)


def scan_children(directory):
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
        return False, []
    return has_marker_directory, children


def descendant_conflicts(root):
    def scan_branch(start):
        found = []
        pending = [start]
        while pending:
            directory = pending.pop()
            has_marker_directory, children = scan_children(directory)
            if has_marker_directory and (record := read(directory)):
                found.append(record)
            else:
                pending.extend(reversed(children))
        return found

    _, branches = scan_children(root)
    if len(branches) < 2:
        return scan_branch(branches[0]) if branches else []
    # Independent branches can overlap slow mounted-filesystem reads.
    # Keep the original branch order and stop below any live owner.
    with ThreadPoolExecutor(max_workers=min(4, len(branches)), thread_name_prefix="praxis2-ownership") as readers:
        return [record for branch in readers.map(scan_branch, branches) for record in branch]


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
    """Drain a covered Harness before allowing a new owner to start."""
    pid, port = record["pid"], record["port"]
    created = record.get("created")
    if pid == os.getpid() or not _alive(pid, created):
        return
    address = record["root"]
    body = json.dumps({"root": address, "drain_seconds": timeout}).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout + 5)
    try:
        connection.request("POST", "/api/stop", body=body, headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        payload = response.read()
        if response.status != 200 or json.loads(payload).get("status") != "stopping":
            raise RuntimeError(f"Stop was not accepted (HTTP {response.status}).")
    except (OSError, ValueError, AttributeError, http.client.HTTPException, RuntimeError) as exc:
        if _alive(pid, created):
            raise RuntimeError(f"Could not drain Harness at {address} (pid {pid}): {exc}") from exc
        return
    finally:
        connection.close()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _alive(pid, created):
        time.sleep(.2)
    if _alive(pid, created):
        raise RuntimeError(f"Harness at {address} (pid {pid}) is still stopping.")
