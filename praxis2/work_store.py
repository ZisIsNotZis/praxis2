"""Per-Agent snapshot of current assignment state and pending receipts."""

import json
from contextlib import closing
from copy import deepcopy

from .builtin_tools import write_atomic


class WorkStore:
    filename = "work-state.json"

    def __init__(self, directory, *, import_legacy=True):
        self.path = directory / self.filename
        self.import_legacy = import_legacy
        self.data = {"sequence": 0, "states": {}, "outbox": []}

    @property
    def state_keys(self):
        return self.data["states"].keys()

    @property
    def event_ids(self):
        return {event["id"] for event in self.data["outbox"]}

    def load(self):
        try:
            data = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            if self.import_legacy:
                legacy = self.read_legacy(self.path.parent)
                if legacy is not None:
                    self.write(legacy)
        else:
            # A damaged current snapshot is an error, not a reason to resurrect old work.
            self.data = {key: data[key] for key in ("sequence", "states", "outbox")}
        return deepcopy(self.data)

    @staticmethod
    def read_legacy(directory):
        database = directory / "work.sqlite3"
        if database.is_file():
            # Only for the first load of an existing workspace. No SQLite writer.
            import sqlite3

            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                version, = db.execute("PRAGMA user_version").fetchone()
                if version != 1:
                    raise ValueError(f"Unsupported work store version {version} in {database}.")
                sequence, = db.execute("SELECT value FROM sequence").fetchone()
                states = {path: json.loads(body) for path, body in db.execute("SELECT path, body FROM states")}
                if states.keys() - {"/"}:
                    raise ValueError(f"Tree-wide work store at {database}; run praxis2.migrate_work first.")
                outbox = [json.loads(body) for body, in db.execute("SELECT body FROM outbox ORDER BY rowid")]
            return {"sequence": sequence, "states": states, "outbox": outbox}
        try:
            legacy = json.loads((directory / "work.json").read_bytes())
        except FileNotFoundError:
            return None
        return {"sequence": legacy.get("sequence", 0), "states": legacy.get("states", {}),
                "outbox": legacy.get("outbox", [])}

    def write(self, data):
        snapshot = deepcopy(data)
        write_atomic(self.path, json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode(),
                     create_parents=False)
        self.data = snapshot

    def save(self, sequence, states, deleted, outbox):
        current = {key: value for key, value in self.data["states"].items() if key not in deleted}
        current.update(states)
        self.write({"sequence": sequence, "states": current, "outbox": outbox})
