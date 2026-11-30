"""Project-level model routing at the request boundary."""

import json
import logging
import threading
import time
from sys import float_info

from .model import (RESPONSES_REPLAY, RETRYABLE_HTTP_STATUSES, CredentialsUnavailable, InsufficientBalance,
                    ModelError, ModelTransportError, RoutesWaiting)
from .responses import TRANSIENT_RESPONSES_SERVICE_CODES
from .routing import QuotaWindow

REASONING_ROUTE = "_reasoning_route"
LOG = logging.getLogger(__name__)
ROUTE_WAIT_RECHECK_S = 60
KNOWN_ROUTE_WAIT_RECHECK_S = 900


class RoutedModel:
    provider = "auto"
    model = "auto"
    mode = "keep"
    replay = "native"
    window = 128_000
    official = False

    def __init__(self, router, workspace="", quota_file=None):
        self.router = router
        self.workspace = workspace
        self.quota_file = quota_file
        self.quota_revision = None
        self.quota_lock = threading.Lock()
        self.paid_retry_at = None

    def spending_holds(self):
        if self.paid_retry_at is None or (retry_at := self.paid_retry_at()) is None:
            return {}
        return {route.label: retry_at for route in self.router.routes.values()
                if getattr(route.model, "official", False)}

    def refresh_quota(self):
        """Read optional subscription observations from an authorized local collector."""
        if self.quota_file is None:
            return
        with self.quota_lock:
            try:
                stat = self.quota_file.stat()
                revision = stat.st_ino, stat.st_mtime_ns, stat.st_size
            except FileNotFoundError:
                return
            except OSError:
                LOG.warning("Unable to check the subscription quota feed.")
                return
            if revision == self.quota_revision:
                return
            self.quota_revision = revision
            try:
                if stat.st_size > 256_000:
                    raise ValueError("Quota feed too large")
                payload = json.loads(self.quota_file.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Expected account mapping")
                now = time.time()
                for label, entries in payload.items():
                    if label not in self.router.routes or not isinstance(entries, list):
                        continue
                    windows = [entry for entry in entries if isinstance(entry, dict)
                               and entry.get("scope") == "subscription"]
                    names = [entry.get("name") for entry in windows if entry.get("name") is not None]
                    if any(not isinstance(entry, dict) for entry in entries) or any(
                        type(entry.get("observed_at")) not in (int, float)
                        or not 0 < entry["observed_at"] <= now + 30
                        or type(entry.get("used_percent")) not in (int, float)
                        or not 0 <= entry["used_percent"] <= 100
                        or (entry.get("reset_at") is not None and (
                            type(entry["reset_at"]) not in (int, float)
                            or not abs(entry["reset_at"]) <= float_info.max
                        ))
                        for entry in windows
                    ) or (names and (
                        len(names) != len(windows)
                        or any(name not in ("5-hour", "weekly", "monthly") for name in names)
                        or len(set(names)) != len(names)
                    )):
                        LOG.warning("Ignoring an invalid account snapshot in the subscription quota feed.")
                        continue
                    # Quota errors can update one window between collector reads.
                    # Merge named readings independently of that account-wide timestamp.
                    self.observe(label, windows)
            except OSError:
                # A transient read or state-write failure must not hide this
                # revision until the collector replaces the file again.
                self.quota_revision = None
                LOG.warning("Unable to read or apply the subscription quota feed.")
            except (ValueError, TypeError):
                LOG.warning("Unable to read the subscription quota feed.")

    @staticmethod
    def project(path):
        return "/" + path.strip("/").partition("/")[0]

    def status(self, path="/"):
        self.refresh_quota()
        return self.router.status(self.workspace + self.project(path), holds=self.spending_holds())

    def choose(self, path, label):
        self.router.set_manual(self.workspace + self.project(path), label)
        return self.status(path)

    def observe(self, label, information, *, partial=True):
        windows = [
            QuotaWindow(100 - window["used_percent"], window.get("reset_at"), window.get("observed_at"),
                        window.get("name") if window.get("name") in ("5-hour", "weekly", "monthly") else None)
            for window in information
            if isinstance(window, dict) and window.get("scope") == "subscription"
            and type(window.get("used_percent")) in (int, float)
            and 0 <= window["used_percent"] <= 100
        ]
        if windows:
            self.router.observe(label, windows, partial=partial)

    @staticmethod
    def input_for(route, messages):
        native = getattr(route.model, "replay", None) == "native"
        keep_reasoning = getattr(route.model, "deepseek", False) and route.model.mode == "keep"
        projected = []
        for message in messages:
            scope = message.get(REASONING_ROUTE)
            projected.append({
                key: value for key, value in message.items()
                if key != REASONING_ROUTE
                and (key != RESPONSES_REPLAY or native)
                and (key != "reasoning_content" or (keep_reasoning and scope == route.label))
            })
        return projected

    @staticmethod
    def waiting(selection, attempts):
        # Known holds can sleep longer. An earlier route-specific deadline still
        # wins, including one for a different route with an unknown quota.
        recheck_s = KNOWN_ROUTE_WAIT_RECHECK_S if selection.available_at is not None else ROUTE_WAIT_RECHECK_S
        recheck_at = time.time() + recheck_s
        return RoutesWaiting(min(selection.retry_at or recheck_at, recheck_at), attempts,
                             available_at=selection.available_at)

    def recheck_wait(self, project):
        """Refresh a pending route wait without preparing input or claiming a probe."""
        try:
            self.refresh_quota()
            selection = self.router.select(self.workspace + self.project(project), preview=True,
                                           holds=self.spending_holds())
        except (OSError, ValueError):
            # The normal request path reports routing-state failures.
            return None
        return self.waiting(selection, []) if selection.route is None else None

    def complete(self, messages, tools, *, short_retry=False, project="/", can_attempt=None):
        self.refresh_quota()
        attempts = []
        excluded = set()
        while True:
            if can_attempt is not None and not can_attempt():
                raise RoutesWaiting(time.time(), attempts, draining=True)
            selection = self.router.select(self.workspace + self.project(project), exclude=excluded, probe_seconds=900,
                                           holds=self.spending_holds())
            route = selection.route
            if route is None:
                raise self.waiting(selection, attempts)
            excluded.add(route.label)
            begin = time.monotonic()
            try:
                try:
                    reply, usage = route.model.complete(self.input_for(route, messages), tools,
                                                        short_retry=short_retry)
                except RoutesWaiting:
                    # The tariff window may have closed while preparing the request.
                    continue
                except ModelError as exc:
                    self.observe(route.label, getattr(exc, "quota_windows", None) or [])
                    failed = {"route": route.label, "duration_ms": round((time.monotonic() - begin) * 1000),
                              "error_type": type(exc).__name__, "status": exc.status, "code": exc.code,
                              "usage": exc.usage}
                    if isinstance(exc, ModelTransportError):
                        failed["transport_reason"] = exc.transport_reason
                    attempts.append(failed)
                    retry_after = getattr(exc, "retry_after", None)
                    if (not exc.overflow and (exc.account_limited or isinstance(
                            exc, (CredentialsUnavailable, InsufficientBalance, ModelTransportError))
                            or (exc.retryable and (exc.status in RETRYABLE_HTTP_STATUSES
                                                   or exc.code in TRANSIENT_RESPONSES_SERVICE_CODES)))):
                        self.router.cooldown(
                            route.label, time.time() + retry_after if retry_after is not None else None,
                            quota=isinstance(exc, InsufficientBalance), reason=exc.code,
                        )
                        continue
                    exc.usage = {**(exc.usage or {}), "route": route.label, "route_attempts": attempts}
                    raise
                self.observe(route.label, usage.get("quota_windows") or [])
                self.router.success(route.label)
                if reply.get("reasoning_content"):
                    reply[REASONING_ROUTE] = route.label
                usage.update(route=route.label, context_window=route.model.window, route_attempts=attempts)
                return reply, usage
            finally:
                self.router.release_probe(route.label, selection.probe)
