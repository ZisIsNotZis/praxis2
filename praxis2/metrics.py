"""Reconstruct time and usage from the append-only trajectory."""

from array import array
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from heapq import merge
from operator import attrgetter
from typing import Any

from .billing import TOKEN_PARTS, token_cost
from .trajectory import TURN_BOUNDARIES


def milliseconds(value):
    return round(datetime.fromisoformat(value).timestamp() * 1000)


ROUTE_TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "cache_hit_tokens")


@dataclass(frozen=True, slots=True)
class FailedRouteAttempt:
    route: str
    reason: str | None
    duration: int | None
    tokens: tuple[int | None, ...]

    @classmethod
    def from_usage(cls, usage):
        records = usage.get("route_attempts")
        if not records:
            return ()
        attempts = []
        for attempt in records:
            route = attempt.get("entry") or attempt.get("route")
            if not isinstance(route, str) or not route:
                continue
            reason = attempt.get("transport_reason") or attempt.get("code")
            status = attempt.get("status")
            if not reason and type(status) is int and 400 <= status <= 599:
                reason = f"HTTP {status}"
            reason = reason or attempt.get("error_type")
            duration = attempt.get("duration_ms")
            tokens = attempt.get("usage") or {}
            attempts.append(cls(route, reason if isinstance(reason, str) and reason else None,
                                duration if isinstance(duration, int) else None,
                                tuple(tokens.get(key) for key in ROUTE_TOKEN_FIELDS)))
        return tuple(attempts)


class RouteFailures:
    def __init__(self):
        self.totals = defaultdict(Counter)
        self.reasons = defaultdict(Counter)
        self.reason_durations = defaultdict(Counter)

    def extend(self, attempts):
        for attempt in attempts:
            totals = self.totals[attempt.route]
            totals["attempts"] += 1
            if attempt.reason is not None:
                self.reasons[attempt.route][attempt.reason] += 1
            if attempt.duration is not None:
                totals["duration_ms"] += attempt.duration
                if attempt.reason is not None:
                    self.reason_durations[attempt.route][attempt.reason] += attempt.duration
            if not any(isinstance(value, int) for value in attempt.tokens[:2]):
                totals["unmeasured_attempts"] += 1
            for key, value in zip(ROUTE_TOKEN_FIELDS, attempt.tokens):
                if isinstance(value, int):
                    totals[key] += value

    def view(self):
        failures: dict[str, dict[str, Any]] = {
            route: dict(totals) for route, totals in self.totals.items()}
        for route, reasons in self.reasons.items():
            failures[route]["reasons"] = dict(reasons)
        for route, durations in self.reason_durations.items():
            failures[route]["reason_duration_ms"] = dict(durations)
        return failures


class RequestStats:
    """Lifetime diagnostics for one Agent, accumulated as requests are committed."""

    TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "cache_hit_tokens", "cache_miss_tokens", "reasoning_tokens")
    FAILED_FIELDS = (*TOKEN_FIELDS, "duration_ms")
    FIELDS = (*FAILED_FIELDS, "returned_reasoning_chars", "replayed_reasoning_chars")
    LEGACY_AMOUNTS = ("cost_usd", "cache_savings_usd")
    BANDS = ("off_peak", "peak")

    def __init__(self):
        self.latest = None
        self.counts: Counter[str] = Counter()
        self.sums: Counter[Any] = Counter()
        self.failed_model_usage: Counter[str] = Counter()
        self.failed_routes = RouteFailures()

    def record(self, usage, *, failed=False, attempts=()):
        self.latest = usage
        self.counts["requests"] += 1
        if failed:
            for key in self.FAILED_FIELDS:
                if isinstance(usage.get(key), int):
                    self.failed_model_usage[key] += usage[key]
        self.failed_routes.extend(attempts)
        replay_items = usage.get("native_replay_items")
        if type(replay_items) is int and replay_items >= 0:
            self.counts["native_replay_measured_requests"] += 1
            self.counts["native_replay_requests_with_items"] += replay_items > 0
        rejected = usage.get("native_replay_rejected_usage")
        if rejected is not None or usage.get("native_replay_retried") or usage.get("native_replay_fallback"):
            self.counts["native_replay_retries"] += 1
            if usage.get("native_replay_retry_usage_unavailable"):
                self.counts["native_replay_retries_without_fallback_usage"] += 1
            for key in self.FIELDS:
                if rejected is not None and rejected.get(key) is not None:
                    self.sums["native_replay_rejected_usage", key] += rejected[key]
        for key in self.FIELDS:
            if usage.get(key) is not None:
                self.sums[key] += usage[key]
        if isinstance(usage.get("prompt_tokens"), int) and isinstance(usage.get("cache_hit_tokens"), int):
            self.counts["cache_hit_rate_requests"] += 1
            self.sums["measured_prompt"] += usage["prompt_tokens"]
            self.sums["measured_hit"] += usage["cache_hit_tokens"]
        if usage.get("tool_calls") and isinstance(usage.get("assistant_text_chars"), int):
            self.counts["tool_turns_with_note_data"] += 1
            self.counts["tool_turns_without_public_text"] += usage["assistant_text_chars"] == 0
        if isinstance(usage.get("compacted"), bool):
            self.counts["turns_with_compaction_data"] += 1
            self.counts["compacted_turns"] += usage["compacted"]
        for key in self.LEGACY_AMOUNTS:
            if usage.get(key):
                self.counts[f"{key}_requests"] += 1
                for band in self.BANDS:
                    self.sums[key, band] += usage[key][band]

    def view(self):
        result: dict[str, Any] = {key: self.sums.get(key) for key in self.FIELDS}
        result.update(self.counts)
        result.update(requests=self.counts["requests"], latest=self.latest,
                      failed_model_usage=dict(self.failed_model_usage))
        if failed_routes := self.failed_routes.view():
            result["failed_routes"] = failed_routes
        if self.counts["native_replay_retries"]:
            result["native_replay_rejected_usage"] = {
                key: self.sums["native_replay_rejected_usage", key] for key in self.FIELDS
                if ("native_replay_rejected_usage", key) in self.sums
            }
        if self.sums["measured_prompt"]:
            result["cache_hit_rate"] = round(self.sums["measured_hit"] / self.sums["measured_prompt"], 4)
        else:
            result.pop("cache_hit_rate_requests", None)
        for key in self.LEGACY_AMOUNTS:
            if self.counts[f"{key}_requests"]:
                result[key] = {band: round(self.sums[key, band], 9) for band in self.BANDS}
        return result


@lru_cache(maxsize=128)
def model_identity(route, model, effort):
    # Share labels across samples so diagnostics do not keep a copy per request.
    return route, model, effort


@dataclass(slots=True)
class Sample:
    time: int
    prompt: int | None
    hit: int | None
    charges: dict | None
    model_key: tuple[str | None, str | None, str | None] | None = None
    output: int | None = None
    reasoning: int | None = None
    compacted: bool | None = None
    failed: bool = False
    thinking_enabled: bool | None = None
    tool_calls: int | None = None
    failed_attempts: tuple[FailedRouteAttempt, ...] = ()

    @classmethod
    def from_usage(cls, usage, start, end, *, failed, attempts):
        identity = (usage.get(key) for key in ("route", "model", "reasoning_effort"))
        model_key = model_identity(*(value if type(value) is str else None for value in identity))
        return cls(start, usage.get("prompt_tokens"), usage.get("cache_hit_tokens"), token_cost(usage, start, end),
                   model_key, usage.get("completion_tokens"), usage.get("reasoning_tokens"),
                   usage.get("compacted"), failed, usage.get("thinking_enabled"), usage.get("tool_calls"), attempts)

    def totals(self):
        measured = isinstance(self.prompt, int) and isinstance(self.hit, int)
        charges = self.charges or {}
        return (self.prompt if measured else 0, self.hit if measured else 0,
                1, int(self.charges is not None), *(charges.get(key, 0) for key in CHARGES))


@dataclass
class Activity:
    runs: list = field(default_factory=list)
    waits: list = field(default_factory=list)
    process_starts: dict = field(default_factory=dict)
    samples: list = field(default_factory=list)
    compact_ms: int | None = None
    retry_started_ms: int | None = None
    requests: RequestStats = field(default_factory=RequestStats)
    totals: tuple = field(default_factory=lambda: EMPTY_TOTALS)

    def record(self, path, entry):
        kind = entry.get("kind")
        usage = entry.get("usage")
        run_start = entry.get("run_started_ms")
        if kind == "usage" and usage:
            self.requests.counts["completed_model_turns"] += 1
        elif kind == "error" and usage:
            self.requests.counts["failed_model_turns_with_usage"] += 1
        elif kind == "error" and entry.get("route_wait"):
            self.requests.counts["route_wait_receipts"] += 1
        if entry["role"] == "compact":
            self.compact_ms = milliseconds(entry["time"])
        if usage:
            attempts = FailedRouteAttempt.from_usage(usage)
            self.requests.record(usage, failed=kind == "error", attempts=attempts)
            end = milliseconds(entry["time"])
            work = usage.get("work_ms", usage.get("duration_ms"))
            start = usage.get("started_at_ms")
            if start is None:
                start = end - (work if isinstance(work, int) else 0)
                if usage.get("compacted") and self.compact_ms is not None:
                    start = min(start, self.compact_ms - 1)
            self.add_sample(Sample.from_usage(usage, start, end, failed=kind == "error", attempts=attempts))
            # Failed attempts contribute to spending without borrowing the final route's identity.
            for attempt in usage.get("route_attempts") or ():
                if not (attempt_usage := attempt.get("usage")):
                    continue
                attempt_start = attempt.get("started_at_ms")
                duration = attempt.get("duration_ms")
                if type(attempt_start) is int and type(duration) is int:
                    attempt_end = attempt_start + duration
                else:
                    attempt_start, attempt_end = start, end
                if (charges := token_cost(attempt_usage, attempt_start, attempt_end)) is not None:
                    self.add_sample(Sample(attempt_start, attempt_usage.get("prompt_tokens"),
                                           attempt_usage.get("cache_hit_tokens"), charges))
            if run_start is None and isinstance(work, int) and work > 0:
                run_start = end - work
        elif "billing_nano" in entry:
            self.add_sample(Sample(milliseconds(entry["time"]), None, None, entry["billing_nano"]))
        if run_start is not None:
            self.runs.append((run_start, milliseconds(entry["time"])))
        if kind in TURN_BOUNDARIES:
            # A durable turn boundary closes the preceding retry wait, including interrupted tool turns.
            if self.retry_started_ms is not None:
                self.waits.append((self.retry_started_ms, milliseconds(entry["time"])))
                self.retry_started_ms = None
            if kind == "error" and entry.get("paused") is False:
                self.retry_started_ms = milliseconds(entry["time"])
        if "wait_started_ms" in entry:
            self.waits.append((entry["wait_started_ms"], milliseconds(entry["time"])))

        pid = entry.get("pid")
        if pid is None:
            return
        legacy_start = (kind == "process_status" and entry.get("source") == path and
                        f"pid={pid} owned by {path}: started." in entry["content"])
        if kind == "process_started" or legacy_start:
            self.process_starts[pid] = milliseconds(entry["time"])
        ended = kind == "process_ended" or (kind == "process" and
                    entry["content"].startswith((f"Process {pid} exited", f"Process {pid} disappeared")))
        if ended and pid in self.process_starts:
            self.waits.append((self.process_starts.pop(pid), milliseconds(entry["time"])))

    def add_sample(self, sample):
        self.samples.append(sample)
        self.totals = add_totals(self.totals, sample.totals())

    def diagnostics(self):
        return {**self.requests.view(), "billing": UsageIndex.view(self.totals)}

    @staticmethod
    def usage_in_range(activities, start, end):
        """Keep model telemetry and the billing interval on the same request time basis."""
        totals = EMPTY_TOTALS
        groups = defaultdict(Counter)
        failures = RouteFailures()
        for activity in activities:
            for sample in activity.samples:
                if (start is not None and sample.time < start) or (end is not None and sample.time >= end):
                    continue
                totals = add_totals(totals, sample.totals())
                if sample.failed_attempts:
                    failures.extend(sample.failed_attempts)
                if sample.model_key is None:
                    continue
                group = groups[sample.model_key]
                group["requests"] += 1
                group["failed_requests"] += sample.failed
                group["priced"] += sample.charges is not None
                if sample.charges is not None:
                    group["cost_nano"] += sum(sample.charges.values())
                single_tool = type(sample.tool_calls) is int and sample.tool_calls == 1
                for key, value in (
                    ("prompt_tokens", sample.prompt), ("cache_hit_tokens", sample.hit),
                    ("completion_tokens", sample.output), ("reasoning_tokens", sample.reasoning),
                    ("compacted_turns", int(sample.compacted) if type(sample.compacted) is bool else None),
                    ("compacted_completion_tokens", sample.output if sample.compacted is True else None),
                    ("single_tool_turns", int(single_tool) if type(sample.tool_calls) is int else None),
                    ("single_tool_completion_tokens", sample.output if single_tool else None),
                    ("thinking_disabled_requests", int(not sample.thinking_enabled)
                     if type(sample.thinking_enabled) is bool else None),
                ):
                    if type(value) is int:
                        group[key] += value
                        group[key + "_samples"] += 1
        model_usage = [{"route": route, "model": model, "reasoning_effort": effort, **group}
                       for (route, model, effort), group in sorted(
                           groups.items(), key=lambda item: tuple(value or "" for value in item[0]))]
        return {"billing": UsageIndex.view(totals), "model_usage": model_usage, "failed_routes": failures.view()}

    @staticmethod
    def workspace_view(activities, *, scope="workspace"):
        """Summarize committed activity without reopening any trajectories."""
        counts, sums, failed_model_usage = Counter(), Counter(), Counter()
        totals, directories = EMPTY_TOTALS, 0
        for activity in activities:
            counts.update(activity.requests.counts)
            sums.update(activity.requests.sums)
            failed_model_usage.update(activity.requests.failed_model_usage)
            totals = add_totals(totals, activity.totals)
            directories += 1
        count_fields = (
            "requests", "completed_model_turns", "failed_model_turns_with_usage", "route_wait_receipts",
            "turns_with_compaction_data", "compacted_turns",
        )
        return {
            "scope": scope,
            "directories": directories,
            **{key: counts[key] for key in count_fields},
            **{key: sums.get(key) for key in RequestStats.TOKEN_FIELDS},
            "failed_model_usage": dict(failed_model_usage),
            "cache_hit_rate": round(sums["measured_hit"] / sums["measured_prompt"], 4)
            if sums["measured_prompt"] else None,
            "billing": UsageIndex.view(totals),
        }


CHARGES = (*TOKEN_PARTS, "search", "fetch")
EMPTY_TOTALS = (0,) * (4 + len(CHARGES))
TOTAL_WIDTH = len(EMPTY_TOTALS)
sample_time = attrgetter("time")


def add_totals(first, second):
    return tuple(old + new for old, new in zip(first, second))


class UsageIndex:
    """Dated subtree usage, with cumulative counters for constant-size range reads."""

    def __init__(self):
        self.samples = []
        self.prefix = array("q", EMPTY_TOTALS)

    def extend(self, samples):
        batch = sorted(samples, key=sample_time)
        if not batch:
            return
        start = bisect_right(self.samples, batch[0].time, key=sample_time)
        if start == len(self.samples):
            self.samples.extend(batch)
        elif len(batch) == 1:
            self.samples.insert(start, batch[0])
        else:
            self.samples[start:] = merge(self.samples[start:], batch, key=sample_time)
        del self.prefix[(start + 1) * TOTAL_WIDTH:]

    def spending_retry_ms(self, now, window, limit):
        """Find the first charge expiry that makes the latest recorded cost eligible."""
        start = bisect_right(self.samples, now - window, key=sample_time)
        end = bisect_right(self.samples, now, key=sample_time)
        spent = 0
        for index in range(end - 1, start - 1, -1):
            sample = self.samples[index]
            if sample.charges:
                spent += sum(sample.charges.values())
                if spent >= limit:
                    return sample.time + window
        return None

    @staticmethod
    def view(totals):
        prompt, hit, requests, priced, *items = totals
        return {"prompt_tokens": prompt, "cache_hit_tokens": hit, "requests": requests, "priced": priced,
                "billing_nano": dict(zip(CHARGES, items)), "cost_nano": sum(items)}

    def split(self, cutoff=None):
        total = self.prefix[-TOTAL_WIDTH:]
        for sample in self.samples[len(self.prefix) // TOTAL_WIDTH - 1:]:
            total = add_totals(total, sample.totals())
            self.prefix.extend(total)
        if cutoff is None:
            return self.view(total), None
        offset = bisect_left(self.samples, cutoff, key=sample_time) * TOTAL_WIDTH
        before = self.prefix[offset:offset + TOTAL_WIDTH]
        after = tuple(value - prior for value, prior in zip(total, before))
        return self.view(before), self.view(after)


class TimeIndex:
    """Union of finished intervals. Open intervals are overlaid at read time."""

    def __init__(self):
        self.spans = []
        self.prefix = [0]

    def add(self, start, end):
        if end <= start:
            return
        spans = self.spans
        first = bisect_left(spans, start, key=lambda span: span[1])
        last = bisect_right(spans, end, key=lambda span: span[0])
        if first < last:
            start = min(start, spans[first][0])
            end = max(end, spans[last - 1][1])
            if last == first + 1 and spans[first] == (start, end):
                return
        spans[first:last] = [(start, end)]
        del self.prefix[first + 1:]

    def before(self, end):
        for start, stop in self.spans[len(self.prefix) - 1:]:
            self.prefix.append(self.prefix[-1] + stop - start)
        index = bisect_right(self.spans, end, key=lambda span: span[1])
        total = self.prefix[index]
        if index < len(self.spans):
            total += max(0, end - self.spans[index][0])
        return total

    def split(self, now, cutoff=None, live_start=None):
        def through(end):
            if live_start is not None and live_start < end:
                return self.before(live_start) + end - live_start
            return self.before(end)

        total = through(now)
        if cutoff is None:
            return total, None
        before = through(min(cutoff, now))
        return before, total - before
