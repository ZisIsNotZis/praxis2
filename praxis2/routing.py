"""Persistent project selection and account availability for configured model routes."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import json
from math import isfinite
import os
from pathlib import Path
import random
import tempfile
import time
from uuid import uuid4

from .deepseek_tariff import next_off_peak


@dataclass(frozen=True)
class Route:
    label: str
    model: object
    priority: int = 0
    account: str | None = None
    reserve: float = 0
    automatic: bool = True
    require_quota: bool = False
    quota_window_names: tuple[str, ...] = ()
    tier: int = 0
    off_peak_only: bool = False

    @property
    def account_key(self):
        return self.account if self.account is not None else self.label


@dataclass(frozen=True)
class QuotaWindow:
    remaining_percent: float | None
    reset_at: float | None = None
    observed_at: float | None = None
    name: str | None = None


@dataclass(frozen=True)
class Selection:
    route: Route | None
    retry_at: float | None = None
    probe: str | None = None
    available_at: float | None = None


class Router:
    """Share state between local processes using stable, non-secret labels.

    A smaller priority sorts first. Manual selection bypasses the automatic
    reserve and still honors actual exhaustion and account cooldowns.
    """

    def __init__(self, path, routes, *, clock=time.time, jitter=random.uniform,
                 quota_max_age=300, quota_recheck=30, backoff_start=5, backoff_cap=300):
        self.path = Path(path)
        self.routes = {}
        self._reserves = {}
        self._strict_accounts = set()
        self._quota_window_names = {}
        for route in routes:
            if not route.label or route.label in self.routes or not route.account_key:
                raise ValueError("Route labels must be unique, and account labels must be nonempty.")
            if not isfinite(route.reserve) or not 0 <= route.reserve <= 100:
                raise ValueError("Route reserve must be a percentage from 0 to 100.")
            self.routes[route.label] = route
            account = route.account_key
            self._quota_window_names.setdefault(account, set()).update(route.quota_window_names)
            if route.automatic:
                self._reserves[account] = max(route.reserve, self._reserves.get(account, 0))
                if route.require_quota:
                    self._strict_accounts.add(account)
        self._ordered = sorted((route for route in self.routes.values() if route.automatic),
                               key=lambda route: (route.tier, route.priority))
        if not all(isfinite(value) and value > 0 for value in
                   (quota_max_age, quota_recheck, backoff_start, backoff_cap)) or backoff_cap < backoff_start:
            raise ValueError("Routing timing values must be positive and the backoff cap must cover its start.")
        self._clock = clock
        self._jitter = jitter
        self._quota_max_age = quota_max_age
        self._quota_recheck = quota_recheck
        self._backoff_start = backoff_start
        self._backoff_cap = backoff_cap

    @contextmanager
    def _locked_state(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+b") as lock:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                with self.path.open(encoding="utf-8") as source:
                    state = json.load(source)
            except FileNotFoundError:
                state = {"version": 1, "projects": {}, "accounts": {}}
            if (not isinstance(state, dict) or state.get("version") != 1
                    or not isinstance(state.get("projects"), dict) or not isinstance(state.get("accounts"), dict)
                    or not isinstance(state.setdefault("manual", {}), dict)):
                raise ValueError("Unsupported routing state.")
            yield state

    def _write(self, state):
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump(state, target, separators=(",", ":"), allow_nan=False)
                target.flush()
                os.fsync(target.fileno())
            os.replace(name, self.path)
            if os.name != "nt":
                directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            Path(name).unlink(missing_ok=True)

    def _quota_hold_until(self, window, reserve):
        remaining = window["remaining_percent"]
        if remaining is None or remaining > reserve:
            return None
        # Without a reset signal, rely on this observation only while fresh.
        reset = window["reset_at"]
        return reset if reset is not None else window["observed_at"] + self._quota_max_age

    def _readiness(self, route, account, now, manual, held_until=None):
        blocked_until = max(now, account.get("retry_at", now), held_until if held_until is not None else now)
        recheck_at = now
        if account.get("probe_until", 0) > now:
            recheck_at = min(account["probe_until"], now + 30)
        strict = not manual and route.account_key in self._strict_accounts
        reserve = 0 if manual else self._reserves.get(route.account_key, 0)
        windows = account.get("windows", [])
        known_names = {window.get("name") for window in windows}
        if strict and (not windows or self._quota_window_names[route.account_key] - known_names):
            recheck_at = max(recheck_at, now + self._quota_recheck)
        for window in windows:
            reset_at = window["reset_at"]
            if reset_at is not None and reset_at <= now:
                if strict:
                    recheck_at = max(recheck_at, now + self._quota_recheck)
                continue
            remaining = window["remaining_percent"]
            until = self._quota_hold_until(window, reserve)
            if until is not None:
                blocked_until = max(blocked_until, until)
                if strict and until <= now:
                    recheck_at = max(recheck_at, now + self._quota_recheck)
            elif strict and (remaining is None or now - window["observed_at"] >= self._quota_max_age):
                recheck_at = max(recheck_at, now + self._quota_recheck)
        deadline = max(blocked_until, recheck_at)
        if route.off_peak_only:
            blocked_until = next_off_peak(blocked_until)
            deadline = next_off_peak(deadline)
        return deadline, blocked_until if blocked_until > now else None

    def _candidates(self, active, manual):
        if manual is not None:
            return [self.routes[manual]]
        if active in self.routes and self.routes[active].automatic:
            return sorted(self._ordered, key=lambda route: (route.tier, route.label != active))
        return self._ordered

    def select(self, project, *, manual=None, exclude=(), probe_seconds=None, preview=False, holds=None):
        """Return the sticky eligible route, or the earliest probe deadline.

        Exclusions apply to this call only. The caller owns the single timer and
        may call again sooner when an observation or configuration changes.
        """
        project = str(project)
        excluded = set(exclude)
        holds = holds or {}
        with self._locked_state() as state:
            now = self._clock()
            if manual is None:
                pinned = state["manual"].get(project)
                if pinned in self.routes:
                    manual = pinned
            wait = available_at = None
            for route in self._candidates(state["projects"].get(project), manual):
                account = state["accounts"].get(route.account_key, {})
                deadline, known = self._readiness(route, account, now, manual is not None, holds.get(route.label))
                if route.label in excluded and deadline <= now:
                    continue
                if deadline <= now:
                    if preview:
                        return Selection(route)
                    dirty = False
                    probe = None
                    if probe_seconds is not None and account.get("retry_at"):
                        probe = uuid4().hex
                        account.update(probe=probe, probe_until=now + probe_seconds)
                        dirty = True
                    if manual is None and state["projects"].get(project) != route.label:
                        state["projects"][project] = route.label
                        dirty = True
                    if dirty:
                        self._write(state)
                    return Selection(route, probe=probe)
                wait = deadline if wait is None else min(wait, deadline)
                if known is not None:
                    available_at = known if available_at is None else min(available_at, known)
            return Selection(None, wait, available_at=available_at)

    def release_probe(self, label, probe):
        if probe is None:
            return
        with self._locked_state() as state:
            account = state["accounts"].get(self.routes[label].account_key, {})
            if account.get("probe") == probe:
                account.pop("probe", None)
                account.pop("probe_until", None)
                self._write(state)

    def set_manual(self, project, label):
        """Pin a project to a configured route, or resume automatic selection."""
        if label is not None and label not in self.routes:
            raise ValueError("Unknown route label.")
        project = str(project)
        with self._locked_state() as state:
            manual = state["manual"]
            if manual.get(project) == label:
                return
            if label is None:
                manual.pop(project)
            else:
                manual[project] = label
            self._write(state)

    def status(self, project, *, holds=None):
        """Describe configured routes and last observed account state."""
        project = str(project)
        holds = holds or {}
        with self._locked_state() as state:
            now = self._clock()
            pinned = state["manual"].get(project)
            manual = pinned if pinned in self.routes else None
            active = manual if manual is not None else state["projects"].get(project)
            routes = []
            for route in self.routes.values():
                account = state["accounts"].get(route.account_key, {})
                windows = [
                    {**window, "fresh": (window["reset_at"] is None or window["reset_at"] > now)
                                      and now - window["observed_at"] < self._quota_max_age,
                     "exhausted": window["remaining_percent"] == 0
                                  and window["reset_at"] is not None and window["reset_at"] > now}
                    for window in account.get("windows", [])
                ]
                current = [window["remaining_percent"] for window in windows
                           if window["exhausted"] or (window["fresh"] and window["remaining_percent"] is not None)]
                hold = holds.get(route.label)
                deadline, available_at = self._readiness(route, account, now, manual == route.label, hold)
                off_peak_at = next_off_peak(now) if route.off_peak_only else now
                cooldown = account.get("retry_at", now)
                expected = self._quota_window_names.get(route.account_key, ())
                reserve = self._reserves.get(route.account_key, route.reserve)
                reserve_held = manual is None and route.automatic and reserve > 0 and any(
                    (until := self._quota_hold_until(window, reserve)) is not None and until > now
                    for window in windows
                )
                routes.append({
                    "label": route.label,
                    "account": route.account_key,
                    "model": getattr(route.model, "model", None),
                    "reasoning_effort": getattr(route.model, "effort", None),
                    "priority": route.priority,
                    "tier": route.tier,
                    "automatic": route.automatic,
                    "reserve": reserve,
                    "reserve_held": reserve_held,
                    "require_quota": route.account_key in self._strict_accounts,
                    "active": route.label == active,
                    "eligible": deadline <= now and (manual == route.label or manual is None and route.automatic),
                    "remaining_percent": min(current, default=None),
                    "windows": windows,
                    "expected_windows": sorted(expected),
                    "checked_at": account.get("observed_at"),
                    "cooldown_until": cooldown if cooldown > now else None,
                    "cooldown_reason": account.get("cooldown_reason") if cooldown > now else None,
                    **({"spending_hold_until": hold} if hold is not None and hold > now else {}),
                    "off_peak_at": off_peak_at if off_peak_at > now else None,
                    "retry_at": deadline if deadline > now else None,
                    "available_at": available_at,
                })
            eligible = {route["label"] for route in routes if route["eligible"]}
            next_route = next((route.label for route in self._candidates(active, manual)
                               if route.label in eligible), None)
            return {"manual": manual, "active": active if active in self.routes else None,
                    "next_route": next_route, "routes": routes}

    def observe(self, label, windows, *, partial=False):
        """Record an account snapshot or update the named windows in a partial response."""
        account_key = self.routes[label].account_key
        now = self._clock()
        records = []
        for window in windows:
            record = asdict(window)
            if record["observed_at"] is None:
                record["observed_at"] = now
            for field in ("remaining_percent", "reset_at", "observed_at"):
                value = record[field]
                if value is not None and not isfinite(value):
                    raise ValueError("Quota values must be finite.")
            remaining = record["remaining_percent"]
            if remaining is not None and not 0 <= remaining <= 100:
                raise ValueError("Quota remaining must be a percentage from 0 to 100.")
            records.append(record)
        observed_at = min((record["observed_at"] for record in records), default=now)
        with self._locked_state() as state:
            account = state["accounts"].setdefault(account_key, {})
            previous_at = account.get("observed_at", float("-inf"))
            names = {record["name"] for record in records}
            if partial and names and None not in names:
                by_name = {old["name"]: old for old in account.get("windows", ()) if old.get("name") is not None}
                for record in records:
                    previous = by_name.get(record["name"])
                    if previous is None or record["observed_at"] >= previous["observed_at"]:
                        by_name[record["name"]] = record
                records = list(by_name.values())
                observed_at = max(previous_at, *(record["observed_at"] for record in records))
            elif observed_at < previous_at:
                return
            if records != account.get("windows") or observed_at != account.get("observed_at"):
                account["windows"] = records
                account["observed_at"] = observed_at
                self._write(state)

    def cooldown(self, label, retry_at=None, *, quota=False, reason=None):
        """Hold the shared account, extending fallback delays between failures."""
        if retry_at is not None and not isfinite(retry_at):
            raise ValueError("Retry deadline must be finite.")
        account_key = self.routes[label].account_key
        with self._locked_state() as state:
            account = state["accounts"].setdefault(account_key, {})
            now = self._clock()
            delay_key = "quota_backoff_delay" if quota else "backoff_delay"
            start, cap = (3600, 14400) if quota else (self._backoff_start, self._backoff_cap)
            previous_delay = account.get(delay_key, 0)
            delay = min(cap, max(start, 2 * previous_delay))
            fallback = delay if quota else self._jitter(delay / 2, delay)
            next_retry = retry_at if retry_at is not None and retry_at > now else now + fallback
            if next_retry >= account.get("retry_at", now):
                account["retry_at"] = next_retry
                if reason:
                    account["cooldown_reason"] = reason
                else:
                    account.pop("cooldown_reason", None)
            if not quota or retry_at is None or retry_at <= now:
                account[delay_key] = delay
            self._write(state)
            return account["retry_at"]

    def success(self, label):
        """Reset automatic backoff without clearing another request's active hold."""
        account_key = self.routes[label].account_key
        with self._locked_state() as state:
            account = state["accounts"].get(account_key)
            now = self._clock()
            if account and 0 < account.get("retry_at", 0) <= now:
                account.pop("retry_at", None)
                account.pop("cooldown_reason", None)
                account.pop("backoff_delay", None)
                account.pop("quota_backoff_delay", None)
                self._write(state)
