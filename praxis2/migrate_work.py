"""Move a legacy tree-wide work journal into per-Agent stores.

Run with ``--dry-run`` first. The legacy database is kept as
``work.sqlite3.pre-local`` after a successful ``--apply``.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .work_store import WorkStore


def legacy_rows(path):
    try:
        with closing(sqlite3.connect(path)) as db:
            db.row_factory = sqlite3.Row
            states = {row["path"]: json.loads(row["body"]) for row in db.execute("SELECT path, body FROM states")}
            outbox = [json.loads(row["body"]) for row in db.execute("SELECT body FROM outbox ORDER BY rowid")]
            sequence, = db.execute("SELECT value FROM sequence").fetchone()
    except (sqlite3.Error, ValueError, TypeError) as exc:
        raise SystemExit(f"Could not read {path}: {exc}") from exc
    return states, outbox, sequence


def relative(target, key, root):
    directory = root if key == "/" else root / key.lstrip("/")
    return Path(os.path.relpath(directory, target)).as_posix()


def mapped_state(state, target, root):
    def key(value):
        return relative(target, value, root)
    return {
        **state,
        "tasks": [{**item, "issuer": key(item["issuer"]) if item["issuer"] is not None else None}
                  for item in state.get("tasks", [])],
        "commands": [{**item, "issuer": key(item["issuer"])} for item in state.get("commands", [])],
        "stop": ({**state["stop"], "root": key(state["stop"]["root"]), "issuer": key(state["stop"]["issuer"])}
                 if state.get("stop") else None),
    }


def ownership(states):
    """Add parent-side references for tasks owned by another Agent."""
    refs = {}
    for path, state in states.items():
        for task in state.get("tasks", []):
            issuer = task.get("issuer")
            if issuer is not None and issuer != path:
                refs.setdefault(issuer, []).append({
                    "path": path, "id": task.get("id"), "task": task.get("task"),
                    "issuer": issuer, "reason": task.get("reason"), "time": task.get("time"),
                    "goal": task.get("goal"), "directory_missing": False,
                })
    for path, items in refs.items():
        states.setdefault(path, {}).setdefault("delegations", []).extend(items)
    return states


def migrate(root, apply=False):
    root = Path(root).resolve()
    legacy = root / ".praxis2" / "work.sqlite3"
    if not legacy.is_file():
        raise SystemExit(f"No legacy work database at {legacy}.")
    states, outbox, sequence = legacy_rows(legacy)
    states = ownership(states)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = root / ".praxis2" / f"work-backup-{stamp}"
    report = {"root": str(root), "states": 0, "empty": 0, "orphans": 0, "outbox": len(outbox),
              "sequence": sequence, "backup": str(backup)}
    if apply:
        sentinel = root / ".praxis2" / "work.sqlite3.pre-local"
        if sentinel.exists():
            raise SystemExit(f"{sentinel} already exists; refusing a second migration")
        backup.mkdir(parents=True, exist_ok=True)
        for name in ("work.sqlite3", "work.sqlite3-wal", "work.sqlite3-shm", "work.json", "agents.json"):
            source = root / ".praxis2" / name
            if source.is_file():
                shutil.copy2(source, backup / name)
        for suffix in ("", "-wal", "-shm"):
            source = root / ".praxis2" / f"work.sqlite3{suffix}"
            if source.exists():
                source.rename(root / ".praxis2" / f"work.sqlite3.pre-local{suffix}")
    orphans = []
    orphan_states = 0
    for path, state in states.items():
        if not any(state.get(key) for key in ("tasks", "commands", "stop", "delegations", "directory_missing")):
            report["empty"] += 1
            continue
        target = root if path == "/" else root / path.lstrip("/")
        if not target.is_dir():
            orphans.append({"path": path, "state": state})
            orphan_states += 1
            continue
        report["states"] += 1
        if not apply:
            continue
        internal = target / ".praxis2"
        internal.mkdir(exist_ok=True)
        store = WorkStore(internal, import_legacy=False)
        store.load()
        ids = [int(task["id"]) for task in state.get("tasks", [])
               if str(task.get("id", "")).isdigit()]
        store.save(max([sequence, *ids]),
                   {"/": mapped_state(state, target, root)}, set(), [])
    for event in outbox:
        target = root if event["path"] == "/" else root / event["path"].lstrip("/")
        if not target.is_dir():
            orphans.append({"outbox": event})
            continue
        if apply:
            internal = target / ".praxis2"
            internal.mkdir(exist_ok=True)
            store = WorkStore(internal, import_legacy=False)
            data = store.load()
            source = event.get("source") or event.get("issuer") or "/"
            if source not in {"harness", "user", "system"}:
                source = relative(target, source, root)
            receipt = {**event, "path": ".", "source": source}
            store.save(max(sequence, data["sequence"]), {}, set(), [*data["outbox"], receipt])
    report["orphans"] = orphan_states
    if orphans and apply:
        (root / ".praxis2" / "orphans.json").write_text(
            json.dumps(orphans, ensure_ascii=False, indent=2), encoding="utf-8")
    if apply:
        for marker in root.rglob(".praxis2/work-root.json"):
            marker.unlink()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m praxis2.migrate_work")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--apply", action="store_true", help="write stores and rename the legacy database")
    args = parser.parse_args(argv)
    print(json.dumps(migrate(args.root, args.apply), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
