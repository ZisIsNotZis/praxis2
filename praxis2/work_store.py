"""Durable assignment state and pending receipts at a workspace's work anchor."""

import json
import sqlite3
from contextlib import closing


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class WorkStore:
    filename = "work.sqlite3"

    def __init__(self, directory, *, import_legacy=True):
        self.path = directory / self.filename
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            if not self.ready(self.db):
                old = self.read_legacy(directory) if import_legacy else {}
                with self.db:
                    self.db.execute("BEGIN")
                    self.db.execute("CREATE TABLE states(path TEXT PRIMARY KEY, body TEXT NOT NULL)")
                    self.db.execute("CREATE TABLE outbox(id TEXT PRIMARY KEY, body TEXT NOT NULL)")
                    self.db.execute("CREATE TABLE sequence(value INTEGER NOT NULL)")
                    self.db.execute("INSERT INTO sequence VALUES (?)", (old.get("sequence", 0),))
                    self.db.executemany("INSERT INTO states VALUES (?, ?)",
                                        ((key, encode(state)) for key, state in old.get("states", {}).items()))
                    self.db.executemany("INSERT INTO outbox VALUES (?, ?)",
                                        ((event["id"], encode(event)) for event in old.get("outbox", ())))
                    self.db.execute("PRAGMA user_version=1")
        except BaseException:
            self.close()
            raise

    @staticmethod
    def ready(db):
        version, = db.execute("PRAGMA user_version").fetchone()
        if version not in (0, 1):
            raise ValueError(f"Unsupported work store version {version}.")
        return version == 1

    @staticmethod
    def read_legacy(directory):
        path = directory / "work.json"
        try:
            return json.loads(path.read_bytes()) if path.is_file() else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def read(db):
        sequence, = db.execute("SELECT value FROM sequence").fetchone()
        states = {}
        for path, body in db.execute("SELECT path, body FROM states"):
            try:
                states[path] = json.loads(body)
            except ValueError:
                continue
        outbox = []
        for (body,) in db.execute("SELECT body FROM outbox ORDER BY rowid"):
            try:
                outbox.append(json.loads(body))
            except ValueError:
                continue
        return {"sequence": sequence, "states": states, "outbox": outbox}

    def load(self):
        data = self.read(self.db)
        self.state_keys = set(data["states"])
        self.event_ids = {event["id"] for event in data["outbox"]}
        return data

    @classmethod
    def read_existing(cls, directory):
        path = directory / cls.filename
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                if cls.ready(db):
                    return cls.read(db)
        return cls.read_legacy(directory)

    def save(self, sequence, states, deleted, outbox):
        ids = {event["id"] for event in outbox}
        with self.db:
            self.db.executemany("INSERT INTO states VALUES (?, ?) ON CONFLICT(path) DO UPDATE SET body=excluded.body",
                                ((path, encode(state)) for path, state in states.items()))
            self.db.executemany("DELETE FROM states WHERE path=?", ((path,) for path in deleted))
            self.db.executemany("INSERT INTO outbox VALUES (?, ?)",
                                ((event["id"], encode(event)) for event in outbox if event["id"] not in self.event_ids))
            self.db.executemany("DELETE FROM outbox WHERE id=?", ((key,) for key in self.event_ids - ids))
            self.db.execute("UPDATE sequence SET value=?", (sequence,))
        self.state_keys.difference_update(deleted)
        self.state_keys.update(states)
        self.event_ids = ids

    def close(self):
        self.db.close()
