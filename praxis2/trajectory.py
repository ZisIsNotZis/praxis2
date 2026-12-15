"""Append-only JSONL with a hot suffix and byte offsets for older rows."""

import errno
import json
import time
from array import array
from bisect import bisect_left
from collections import deque
from datetime import UTC, datetime
from os import SEEK_END

TURN_BOUNDARIES = frozenset({"usage", "error", "tools_started"})


class TrajectoryReadUnavailable(OSError):
    """A cold trajectory read could not get filesystem memory."""


class Trajectory:
    PAGE_SIZE = 400
    HOT_ROWS = 4_000
    HOT_BYTES = 16 * 1024 * 1024

    def __init__(self, path):
        self.path = path
        self.offsets = array("Q")
        self.latest_through_page = array("d")
        self.last_time = None
        self.hot = (0, [])
        self.hot_sizes = deque()
        self.hot_bytes = 0
        self.compact_index = 0
        self.cache_enabled = True

    def cache_recent(self, enabled):
        self.cache_enabled = enabled
        if not enabled:
            self.hot = (len(self), [])
            self.hot_sizes.clear()
            self.hot_bytes = 0

    def __len__(self):
        return len(self.offsets)

    def __iter__(self):
        return self.range(0, len(self))

    def newest_first(self):
        end = len(self)
        while end:
            start = (end - 1) // self.PAGE_SIZE * self.PAGE_SIZE
            yield from zip(range(end - 1, start - 1, -1), reversed(self[start:end]))
            end = start

    def earliest_since(self, since):
        return min(len(self), bisect_left(self.latest_through_page, since) * self.PAGE_SIZE)

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, end, step = key.indices(len(self))
            if step == 1:
                return list(self.range(start, end))
            return [self[index] for index in range(start, end, step)]
        if key < 0:
            key += len(self)
        if not 0 <= key < len(self):
            raise IndexError(key)
        start, hot = self.hot
        if key >= start:
            return hot[key - start]
        return next(self.range(key, key + 1))

    def range(self, start, end):
        hot_start, hot = self.hot
        if start < min(end, hot_start):
            try:
                with self.path.open("rb") as stream:
                    stream.seek(self.offsets[start])
                    for index in range(start, min(end, hot_start)):
                        if not (line := stream.readline()):
                            raise ValueError(f"Trajectory ended before indexed row {index}.")
                        yield json.loads(line)
            except OSError as error:
                if error.errno != errno.ENOMEM:
                    raise
                raise TrajectoryReadUnavailable(*error.args) from error
        yield from hot[max(0, start - hot_start):max(0, end - hot_start)]

    def remember(self, offset, entry, size, *, cache=True):
        # Event times can arrive out of order. A running maximum lets history skip only impossible pages.
        index = len(self.offsets)
        last_time = entry["time"]
        when = datetime.fromisoformat(last_time).timestamp()
        self.last_time = last_time
        latest = max(self.latest_through_page[-1], when) if self.latest_through_page else when
        if index % self.PAGE_SIZE:
            self.latest_through_page[-1] = latest
        else:
            self.latest_through_page.append(latest)
        if entry["role"] == "compact":
            self.compact_index = index
        start, hot = self.hot
        if not self.cache_enabled or not cache:
            self.hot = (index + 1, hot)
            self.offsets.append(offset)
            return
        hot.append(entry)
        self.hot_sizes.append(size)
        self.hot_bytes += size
        self.offsets.append(offset)
        keep_from = min(self.compact_index, index + 1 - self.PAGE_SIZE)
        trim = keep_from - start if keep_from - start >= self.PAGE_SIZE else 0
        trim = max(trim, len(hot) - self.HOT_ROWS, 0)
        for _ in range(trim):
            self.hot_bytes -= self.hot_sizes.popleft()
        while self.hot_bytes > self.HOT_BYTES:
            self.hot_bytes -= self.hot_sizes.popleft()
            trim += 1
        if trim:
            self.hot = (start + trim, hot[trim:])

    def replay(self):
        if not self.path.exists():
            return
        with self.path.open("r+b", buffering=1024 * 1024) as stream:
            # An earlier row cannot fit in the final byte-bounded suffix. Replay it
            # into the recovery and history indexes without growing a temporary cache.
            cache_from = stream.seek(0, SEEK_END) - self.HOT_BYTES
            stream.seek(0)
            offset = 0
            while True:
                for attempt in range(4):
                    try:
                        chunk = stream.readline()
                        break
                    except OSError as error:
                        if error.errno != errno.ENOMEM or attempt == 3:
                            raise
                        time.sleep(0.25 * (attempt + 1))
                        stream.seek(offset)
                if not chunk:
                    break
                start = offset
                offset += len(chunk)
                try:
                    entry = json.loads(chunk)
                    if not isinstance(entry, dict) or "role" not in entry:
                        raise ValueError("invalid record")
                except (ValueError, UnicodeError):
                    if stream.read(1):
                        raise ValueError(f"Invalid interior trajectory record in {self.path} at byte {start}.") from None
                    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S-%f")
                    self.path.with_name(f"interrupted-tail-{stamp}.txt").write_bytes(chunk)
                    stream.truncate(start)
                    return
                self.remember(start, entry, len(chunk), cache=start >= cache_from)
                yield entry
                if not chunk.endswith(b"\n"):
                    stream.write(b"\n")
                    return

    def append(self, entries):
        lines = [(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                 for entry in entries]
        with self.path.open("ab") as stream:
            offset = stream.tell()
            stream.write(b"".join(lines))
        for line, entry in zip(lines, entries):
            self.remember(offset, entry, len(line))
            offset += len(line)
