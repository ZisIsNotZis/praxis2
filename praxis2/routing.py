"""Ordered provider entries and the account state they share.

One Harness owns one Router. The route list is ordered: the first eligible
entry gets the request. Account state (quota windows, cooldown, balance and
today's usage) is shared by every entry that uses the same credential, so a
second entry can never spend the first one's limits twice.
"""

import hashlib
import json
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from itertools import groupby
from math import isfinite
from pathlib import Path
from uuid import uuid4

from .deepseek_tariff import BEIJING, next_off_peak

RETRY_COOLDOWN_S = 300
RETRY_BACKOFF_START_S = 15
RECHECK_S = 300
KNOWN_RECHECK_S = 900
BALANCE_RECHECK_S = 300

STATE_LABELS = frozenset({
    "ready", "active", "waiting_off_peak", "cooling", "probing", "quota_exhausted", "quota_low",
    "balance_low", "auth_failed", "model_missing", "daily_cap", "disabled", "unconfigured",
})


@dataclass(frozen=True)
class Route:
    label: str
    model: object
    priority: int = 0
    account: str | None = None
    reserve: float = 0
    quota_window_names: tuple[str, ...] = ()
    off_peak_only: bool = False
    reserve_cny: float = 0
    daily_cny: float = 0
    daily_calls: int = 0
    daily_tokens: int = 0
    balance_group: str = ""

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
    state: str | None = None


def day_key(timestamp):
    return datetime.fromtimestamp(timestamp, BEIJING).date().isoformat()


def next_day(timestamp):
    local = datetime.fromtimestamp(timestamp, BEIJING)
    return (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class Router:
    """Keep project selection and account availability in one Harness.

    The configured order decides which entry is tried first. Manual selection
    bypasses the quota reserve but still honors exhaustion, balance floors,
    daily caps and account cooldowns.
    """

    def __init__(self, path, routes, *, clock=time.time, quota_max_age=BALANCE_RECHECK_S,
                 backoff_start=RETRY_BACKOFF_START_S, backoff_cap=RETRY_COOLDOWN_S):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.routes = {}
        self._reserves = {}
        self._quota_window_names = {}
        for route in routes:
            if not route.label or route.label in self.routes or not route.account_key:
                raise ValueError("Route labels must be unique, and account labels must be nonempty.")
            if not isfinite(route.reserve) or not 0 <= route.reserve <= 100:
                raise ValueError("Route reserve must be a percentage from 0 to 100.")
            for value, name in ((route.reserve_cny, "reserve_cny"), (route.daily_cny, "daily_cny")):
                if not isfinite(value) or value < 0:
                    raise ValueError(f"Route {name} must be a non-negative amount.")
            for value, name in ((route.daily_calls, "daily_calls"), (route.daily_tokens, "daily_tokens")):
                if type(value) is not int or value < 0:
                    raise ValueError(f"Route {name} must be a non-negative whole number.")
            self.routes[route.label] = route
            self._quota_window_names.setdefault(route.account_key, set()).update(route.quota_window_names)
            self._reserves[route.label] = route.reserve
        self._ordered = tuple(self.routes.values())
        self._last_balanced = {}
        if not all(isfinite(value) and value > 0 for value in
                   (quota_max_age, backoff_start, backoff_cap)) or backoff_cap < backoff_start:
            raise ValueError("Routing timing values must be positive and the backoff cap must cover its start.")
        self._clock = clock
        self._quota_max_age = quota_max_age
        self._backoff_start = backoff_start
        self._backoff_cap = backoff_cap

    def replace_routes(self, routes):
        """Adopt edited Settings entries without discarding persisted state."""
        fresh = Router(self.path, routes, clock=self._clock, quota_max_age=self._quota_max_age,
                       backoff_start=self._backoff_start, backoff_cap=self._backoff_cap)
        with self._lock:
            self.routes = fresh.routes
            self._reserves = fresh._reserves
            self._quota_window_names = fresh._quota_window_names
            self._ordered = fresh._ordered

    @contextmanager
    def _locked_state(self):
        with self._lock:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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
        from .builtin_tools import write_atomic
        write_atomic(self.path, json.dumps(state, separators=(",", ":"), allow_nan=False).encode())

    @staticmethod
    def _usage_today(account, now):
        bucket = account.get("usage", {}).get(day_key(now), {})
        calls = bucket.get("calls", 0)
        tokens = bucket.get("tokens", 0)
        nano = bucket.get("nano", 0)
        return {"calls": calls, "tokens": tokens, "nano": nano}

    def _daily_block(self, route, account, now):
        used = self._usage_today(account, now)
        capped = ((route.daily_cny and used["nano"] >= route.daily_cny * 1_000_000_000)
                  or (route.daily_calls and used["calls"] >= route.daily_calls)
                  or (route.daily_tokens and used["tokens"] >= route.daily_tokens))
        return next_day(now) if capped else None

    def _balance_block(self, route, account, now):
        if not route.reserve_cny:
            return None
        balance = account.get("balance_cny")
        observed = account.get("balance_at")
        if balance is None or observed is None or now - observed >= self._quota_max_age:
            return None
        return now + 30 if balance <= route.reserve_cny else None

    def _quota_hold_until(self, window, reserve):
        remaining = window["remaining_percent"]
        if remaining is None or remaining > reserve:
            return None
        # Without a reset signal, rely on this observation only while fresh.
        reset = window["reset_at"]
        return reset if reset is not None else window["observed_at"] + self._quota_max_age

    @staticmethod
    def _transport(route, account):
        """Group members may use the same credential on independent hosts."""
        if not route.balance_group:
            return account
        url = getattr(route.model, "url", None) or route.label
        key = hashlib.sha256(url.encode()).hexdigest()
        return account.setdefault("endpoints", {}).setdefault(key, {})

    def _availability(self, route, account):
        endpoint = self._transport(route, account)
        if endpoint is account:
            return account
        view = account.copy()
        if endpoint.get("retry_at", 0) > account.get("retry_at", 0):
            view.update(endpoint)
        view["probe_until"] = max(account.get("probe_until", 0), endpoint.get("probe_until", 0))
        return view

    def _readiness(self, route, account, now, manual, held_until=None):
        """Return the earliest deadline, the next known reset, and the blocking state."""
        blocked_until = max(now, account.get("retry_at", now), held_until if held_until is not None else now)
        state = account.get("last_state") or "cooling"
        recheck_at = now
        if account.get("probe_until", 0) > now:
            recheck_at = min(account["probe_until"], now + 30)
        reserve = 0 if manual else self._reserves.get(route.label, 0)
        for window in account.get("windows", []):
            reset_at = window["reset_at"]
            if reset_at is not None and reset_at <= now:
                continue
            until = self._quota_hold_until(window, reserve)
            if until is not None and until > blocked_until:
                blocked_until = until
                state = "quota_exhausted" if window["remaining_percent"] == 0 else "quota_low"
        balance = self._balance_block(route, account, now)
        if balance is not None and balance > blocked_until:
            blocked_until, state = balance, "balance_low"
        daily = self._daily_block(route, account, now)
        if daily is not None and daily > blocked_until:
            blocked_until, state = daily, "daily_cap"
        if route.off_peak_only:
            blocked_until = next_off_peak(blocked_until)
            if blocked_until > now:
                state = "waiting_off_peak" if blocked_until > max(now, account.get("retry_at", now)) else state
        deadline = max(blocked_until, recheck_at)
        if blocked_until <= now < recheck_at:
            state = "probing"
        return deadline, (blocked_until if blocked_until > now else None), state

    def _candidates(self, manual):
        if manual is not None:
            yield self.routes[manual]
            return
        for group, entries in groupby(self._ordered, key=lambda route: route.balance_group):
            pool = list(entries)
            if group:
                previous = self._last_balanced.get(group)
                for index, route in enumerate(pool):
                    if route.label == previous:
                        pool = pool[index + 1:] + pool[:index + 1]
                        break
            yield from pool

    def select(self, project, *, manual=None, exclude=(), probe_seconds=None, preview=False, holds=None, disabled=()):
        """Return the first eligible route, or the earliest probe deadline.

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
            if not self.routes:
                return Selection(None, now + RETRY_COOLDOWN_S, state="unconfigured")
            candidates = [route for route in self._candidates(manual)
                          if route.label not in disabled]
            if not candidates:
                return Selection(None, now + KNOWN_RECHECK_S, state="disabled")
            wait = available_at = state_name = None
            for route in candidates:
                account = self._availability(route, state["accounts"].get(route.account_key, {}))
                deadline, known, blocker = self._readiness(route, account, now, manual is not None,
                                                           holds.get(route.label))
                if route.label in excluded and deadline <= now:
                    continue
                if deadline <= now:
                    if preview:
                        return Selection(route)
                    dirty = False
                    probe = None
                    if probe_seconds is not None and (account.get("retry_at") or not account.get("usage")):
                        account = state["accounts"].setdefault(route.account_key, {})
                        probe = uuid4().hex
                        self._transport(route, account).update(probe=probe, probe_until=now + probe_seconds)
                        dirty = True
                    if state["projects"].get(project) != route.label:
                        state["projects"][project] = route.label
                        dirty = True
                    if dirty:
                        self._write(state)
                    if manual is None and route.balance_group:
                        self._last_balanced[route.balance_group] = route.label
                    return Selection(route, probe=probe)
                if wait is None or deadline < wait:
                    wait, state_name = deadline, blocker
                if known is not None:
                    available_at = known if available_at is None else min(available_at, known)
            return Selection(None, wait, available_at=available_at, state=state_name)

    def release_probe(self, label, probe):
        if probe is None:
            return
        with self._locked_state() as state:
            route = self.routes[label]
            account = self._transport(route, state["accounts"].get(route.account_key, {}))
            if account.get("probe") == probe:
                account.pop("probe", None)
                account.pop("probe_until", None)
                self._write(state)

    def set_manual(self, project, label):
        """Pin a project to a configured route, or resume list order."""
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

    def status(self, project, *, holds=None, disabled=()):
        """Describe configured entries and last observed account state."""
        project = str(project)
        holds = holds or {}
        with self._locked_state() as state:
            now = self._clock()
            pinned = state["manual"].get(project)
            manual = pinned if pinned in self.routes else None
            active = manual if manual is not None else state["projects"].get(project)
            routes = []
            for route in self._ordered:
                account = self._availability(route, state["accounts"].get(route.account_key, {}))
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
                deadline, available_at, blocker = self._readiness(route, account, now, manual == route.label, hold)
                off_peak_at = next_off_peak(now) if route.off_peak_only else now
                cooldown = account.get("retry_at", now)
                expected = self._quota_window_names.get(route.account_key, ())
                reserve = 0 if manual == route.label else self._reserves.get(route.label, route.reserve)
                reserve_held = manual is None and reserve > 0 and any(
                    (until := self._quota_hold_until(window, reserve)) is not None and until > now
                    for window in windows
                )
                eligible = deadline <= now
                if route.label in disabled:
                    eligible, state_name, available_at = False, "disabled", None
                elif not eligible:
                    state_name = blocker or account.get("last_state") or "cooling"
                else:
                    state_name = "active" if route.label == active else "ready"
                balance = account.get("balance_cny")
                routes.append({
                    "label": route.label,
                    "account": route.account_key,
                    "model": getattr(route.model, "model", None),
                    "reasoning_effort": getattr(route.model, "effort", None),
                    "priority": route.priority,
                    "reserve": reserve,
                    "reserve_cny": route.reserve_cny,
                    "daily_cny": route.daily_cny,
                    "daily_calls": route.daily_calls,
                    "daily_tokens": route.daily_tokens,
                    "reserve_held": reserve_held,
                    "active": route.label == active,
                    "eligible": eligible,
                    "state": state_name,
                    "detail": ("Metered requests are outside this project's configured scope."
                               if route.label in disabled else account.get("last_detail")),
                    "remaining_percent": min(current, default=None),
                    "windows": windows,
                    "expected_windows": sorted(expected),
                    "checked_at": account.get("observed_at"),
                    "balance_cny": balance,
                    "balance_at": account.get("balance_at"),
                    "balance_error": account.get("balance_error"),
                    "usage_today": self._usage_today(account, now),
                    "cooldown_until": cooldown if cooldown > now else None,
                    "cooldown_reason": account.get("cooldown_reason") if cooldown > now else None,
                    **({"spending_hold_until": hold} if hold is not None and hold > now else {}),
                    "off_peak_at": off_peak_at if off_peak_at > now else None,
                    "retry_at": deadline if deadline > now else None,
                    "available_at": available_at,
                })
            eligible = {route["label"] for route in routes if route["eligible"]}
            next_route = next((route.label for route in self._candidates(manual)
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

    def observe_balance(self, label, cny=None, *, error=None):
        """Record a balance reading, keeping the last known amount on failure."""
        account_key = self.routes[label].account_key
        now = self._clock()
        with self._locked_state() as state:
            account = state["accounts"].setdefault(account_key, {})
            if cny is not None:
                account["balance_cny"] = float(cny)
            account["balance_at"] = now
            account["balance_error"] = error
            self._write(state)

    def observe_usage(self, label, *, calls=1, tokens=0, nano=0):
        """Add one request to the account's daily ledger."""
        account_key = self.routes[label].account_key
        now = self._clock()
        day = day_key(now)
        with self._locked_state() as state:
            account = state["accounts"].setdefault(account_key, {})
            usage = account.setdefault("usage", {})
            bucket = usage.setdefault(day, {"calls": 0, "tokens": 0, "nano": 0})
            bucket["calls"] += max(0, int(calls))
            bucket["tokens"] += max(0, int(tokens))
            bucket["nano"] += max(0, int(nano))
            for stale in [key for key in usage if key < day][:-1]:
                usage.pop(stale, None)
            self._write(state)

    def cooldown(self, label, retry_at=None, *, backoff=False, reason=None, state=None, detail=None, transport=False):
        """Cool a shared account, extending backoff after each failed recovery."""
        if retry_at is not None and not isfinite(retry_at):
            raise ValueError("Retry deadline must be finite.")
        account_key = self.routes[label].account_key
        with self._locked_state() as store:
            account = store["accounts"].setdefault(account_key, {})
            if transport:
                account = self._transport(self.routes[label], account)
            now = self._clock()
            current = account.get("retry_at", now)
            if backoff:
                if current <= now:
                    delay = min(self._backoff_cap, max(self._backoff_start, account.get("backoff_delay", 0) * 2))
                    account["backoff_delay"] = delay
                    next_retry = now + delay
                else:
                    # Requests already in flight share this failure interval.
                    next_retry = current
                if retry_at is not None:
                    next_retry = max(next_retry, retry_at)
            else:
                next_retry = retry_at if retry_at is not None and retry_at > now else now + RETRY_COOLDOWN_S
            if next_retry > current:
                account["retry_at"] = next_retry
                account["cooldown_reason"] = reason
                account["last_state"] = state if state in STATE_LABELS else "cooling"
                account["last_detail"] = detail
            self._write(store)
            return account["retry_at"]

    def success(self, label):
        """Clear a finished cooldown without disturbing another request's hold."""
        account_key = self.routes[label].account_key
        with self._locked_state() as state:
            account = state["accounts"].get(account_key)
            now = self._clock()
            if not account:
                return
            changed = False
            for record in (account, self._transport(self.routes[label], account)):
                if 0 < record.get("retry_at", 0) <= now:
                    for key in ("retry_at", "cooldown_reason", "last_state", "last_detail", "backoff_delay"):
                        record.pop(key, None)
                    changed = True
            if changed:
                self._write(state)

    def clear_account(self, label):
        """Forget a cooldown after the credential behind it changed."""
        account_key = self.routes[label].account_key
        with self._locked_state() as state:
            account = state["accounts"].get(account_key)
            if account:
                for key in ("retry_at", "cooldown_reason", "last_state", "last_detail",
                            "backoff_delay", "quota_backoff_delay"):
                    account.pop(key, None)
                self._write(state)
