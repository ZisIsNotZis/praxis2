"""Adopt selected legacy trajectories while their hosts are offline."""

from contextlib import ExitStack
import json
from pathlib import Path
import re

from .runtime import acquire_lock, directory_key
from .tools import write_atomic


def plan(root, legacy):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", legacy):
        raise ValueError("Use the existing legacy storage name.")
    internal = root / ".praxis2"
    selected = internal / "sessions" / legacy
    registry_path = selected / "agents.json"
    registry = json.loads(registry_path.read_bytes())
    if not isinstance(registry, dict) or "/" not in registry or registry["/"] is not None:
        raise ValueError(f"Invalid Agent registry: {registry_path}")
    locks, copies, archives = set(), [], []
    for path, parent in sorted(registry.items()):
        directory = (root / path.lstrip("/")).resolve(strict=True)
        if (not directory.is_dir() or not directory.is_relative_to(root)
                or directory_key(root, directory) != path):
            raise ValueError(f"Invalid managed directory: {path}")
        if path != "/" and (not isinstance(parent, str) or parent not in registry
                            or not path.startswith(parent.rstrip("/") + "/") or path == parent):
            raise ValueError(f"Invalid parent for {path}: {parent}")
        storage = directory / ".praxis2"
        branches = storage / "sessions"
        locks.add(storage / "harness.lock")
        locks.update(branch / "harness.lock" for branch in branches.iterdir() if branch.is_dir())
        branch = branches / legacy
        source = branch / "trajectory.jsonl"
        if not source.exists():
            source = branch / "archived-trajectory.jsonl"
        copies.append((source, storage / "trajectory.jsonl"))
        for old in branches.glob("*/trajectory.jsonl"):
            archive = old.with_name("archived-trajectory.jsonl")
            if archive.exists():
                raise ValueError(f"Archive already exists: {archive}")
            archives.append((old, archive))
    copies.append((registry_path, internal / "agents.json"))
    process_path = selected / "processes.json"
    if process_path.exists():
        if not isinstance(json.loads(process_path.read_bytes()), list):
            raise ValueError(f"Invalid process registry: {process_path}")
        copies.append((process_path, internal / "processes.json"))
    return sorted(locks), copies, sorted(archives)


def verify_copy(source, target):
    data = source.read_bytes()
    if target.name == "trajectory.jsonl":
        if not data.endswith(b"\n"):
            raise ValueError(f"Missing complete final record: {source}")
        for line in data.splitlines():
            entry = json.loads(line)
            if not isinstance(entry, dict) or "role" not in entry:
                raise ValueError(f"Invalid trajectory record: {source}")
    if target.exists() and target.read_bytes() != data:
        raise ValueError(f"Directory already has different memory or state: {target}")
    return data


def adopt(root, legacy, *, apply=False):
    root = Path(root).resolve(strict=True)
    locks, copies, archives = plan(root, legacy)
    with ExitStack() as held:
        if apply:
            for lock in locks:
                held.enter_context(acquire_lock(lock))
            if plan(root, legacy) != (locks, copies, archives):
                raise RuntimeError("Legacy state changed while obtaining locks. Retry when the old instance is offline.")
        payloads = [(target, verify_copy(source, target)) for source, target in copies]
        if apply:
            for target, data in payloads:
                if not target.exists():
                    write_atomic(target, data, compare=True)
            for source, archive in archives:
                source.rename(archive)
    return {"applied": apply, "directory": str(root), "canonical_files": len(copies), "archived": len(archives)}
