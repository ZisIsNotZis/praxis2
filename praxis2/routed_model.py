"""Project-level model routing at the request boundary.

Provider failures cool the account before the next attempt. When no entry is
ready, the caller waits and checks every gate again at the next deadline.
"""

import logging
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path

from .billing import token_cost
from .chatgpt_auth import ChatGPTAuth
from .model import (
    RESPONSES_REPLAY,
    RETRYABLE_HTTP_STATUSES,
    CredentialsUnavailable,
    InsufficientBalance,
    ModelError,
    ModelTransportError,
    RoutesWaiting,
    error_diagnostics,
)
from .provider_config import pi_auth_path
from .routing import BALANCE_RECHECK_S, RETRY_COOLDOWN_S, QuotaWindow
from .builtin_tools import setting

REASONING_ROUTE = "_reasoning_route"
LOG = logging.getLogger(__name__)
AUTH_STATUSES = frozenset({401, 403})


def failure_state(exc):
    """Map one provider failure to the status word shown next to the entry."""
    if isinstance(exc, ModelTransportError):
        return "cooling"
    if isinstance(exc, CredentialsUnavailable) or exc.status in AUTH_STATUSES:
        return "auth_failed"
    if isinstance(exc, InsufficientBalance):
        return "balance_low"
    if exc.status == 404 or exc.code in {"model_not_found", "invalid_model"}:
        return "model_missing"
    return "cooling"


class RoutedModel:
    provider = "entries"
    model = "entries"
    mode = "keep"
    replay = "native"
    official = False

    def __init__(self, router, workspace=""):
        self.router = router
        self.workspace = workspace
        self.paid_retry_at: Callable[[], float | None] | None = None
        self.paid_projects: frozenset[str] = frozenset()
        self._balance_lock = threading.Lock()
        self._balances_at = 0.0
        self._credential_mtimes = self._credential_snapshot()

    @property
    def window(self):
        windows = {route.model.window for route in self.router.routes.values() if hasattr(route.model, "window")}
        return next(iter(windows)) if len(windows) == 1 else 128_000

    def spending_holds(self):
        if self.paid_retry_at is None or (retry_at := self.paid_retry_at()) is None:
            return {}
        return {route.label: retry_at for route in self.router.routes.values()
                if getattr(route.model, "official", False)}

    def disabled_paid_routes(self, path):
        if not self.paid_projects or any(path == project or path.startswith(project + "/")
                                         for project in self.paid_projects):
            return frozenset()
        return frozenset(route.label for route in self.router.routes.values() if getattr(route.model, "official", False))

    def _credential_files(self):
        paths = {pi_auth_path()}
        for route in self.router.routes.values():
            auth = getattr(route.model, "auth", None)
            path = getattr(auth, "path", None) if auth is not None else None
            if path is not None:
                paths.add(Path(path))
        home = Path.home()
        for extra in (setting("MODEL_AUTH_FILE", ""), setting("AUTH_FILE", "")):
            if extra:
                paths.add(Path(extra).expanduser())
        paths.update({home / ".agents" / "auth.json", home / ".pi" / "agent" / "auth.json"})
        paths.update(ChatGPTAuth().path.parent.glob("chatgpt*.json"))
        return paths

    def _credential_snapshot(self):
        snapshot = {}
        for path in self._credential_files():
            try:
                snapshot[str(path)] = path.stat().st_mtime_ns
            except OSError:
                snapshot[str(path)] = None
        return snapshot

    def refresh_credentials(self):
        """Forget a cooldown as soon as the credential behind it is edited."""
        current = self._credential_snapshot()
        if current == self._credential_mtimes:
            return
        self._credential_mtimes = current
        for label in self.router.routes:
            self.router.clear_account(label)
        LOG.info("Provider credentials changed; cleared account cooldowns.")

    def refresh_balances(self, *, force=False):
        """Query balance in the background at most once per five minutes."""
        now = time.monotonic()
        with self._balance_lock:
            if not force and now - self._balances_at < BALANCE_RECHECK_S:
                return
            self._balances_at = now
        threading.Thread(target=self._read_balances, daemon=True, name="praxis2-balance").start()

    def _read_balances(self):
        seen = set()
        for route in self.router.routes.values():
            model = route.model
            if route.account_key in seen or not callable(getattr(model, "account_balance", None)):
                continue
            if not getattr(model, "official", False):
                continue
            seen.add(route.account_key)
            try:
                reading = model.account_balance()
                balances = reading.get("balances") if isinstance(reading, dict) else None
                cny = next((Decimal(str(item["total_balance"])) for item in balances or ()
                            if isinstance(item, dict) and item.get("currency") == "CNY"), None)
                if cny is not None and cny.is_finite():
                    self.router.observe_balance(route.label, cny)
                elif reading.get("available") is False:
                    self.router.observe_balance(route.label, Decimal(0))
                else:
                    self.router.observe_balance(route.label, error="balance_unavailable")
            except CredentialsUnavailable:
                self.router.observe_balance(route.label, error="auth_failed")
            except (OSError, ValueError, KeyError, TypeError, InvalidOperation, ModelError):
                self.router.observe_balance(route.label, error="query_failed")

    @staticmethod
    def project(path):
        return "/" + path.strip("/").partition("/")[0]

    def status(self, path="/"):
        self.refresh_credentials()
        self.refresh_balances()
        return self.router.status(self.workspace + self.project(path), holds=self.spending_holds(),
                                  disabled=self.disabled_paid_routes(path))

    def choose(self, path, label):
        if label in self.disabled_paid_routes(path):
            raise ValueError("Metered requests are outside this project's configured scope.")
        self.router.set_manual(self.workspace + self.project(path), label)
        return self.status(path)

    def observe(self, label, information, *, partial=True):
        windows = [
            QuotaWindow(100 - window["used_percent"], window.get("reset_at"), window.get("observed_at"),
                        window["name"])
            for window in information
            if isinstance(window, dict) and window.get("scope") == "subscription"
            and window.get("name") in ("5-hour", "weekly", "monthly")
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
    def waiting(selection, attempts, *, detail=None, entry=None):
        # Known holds can sleep longer. An earlier route-specific deadline still
        # wins, including one for a different route with an unknown quota.
        recheck_at = time.time() + (900 if selection.available_at is not None else RETRY_COOLDOWN_S)
        if selection.state == "unconfigured":
            detail = detail or "No provider entry is enabled. Open Settings to add one."
        return RoutesWaiting(min(selection.retry_at or recheck_at, recheck_at), attempts,
                             available_at=selection.available_at,
                             state=selection.state or "cooling", detail=detail, entry=entry)

    def recheck_wait(self, project):
        """Refresh a pending route wait without preparing input or claiming a probe."""
        try:
            self.refresh_credentials()
            selection = self.router.select(self.workspace + self.project(project), preview=True,
                                           holds=self.spending_holds(), disabled=self.disabled_paid_routes(project))
        except (OSError, ValueError):
            # The normal request path reports routing-state failures.
            return None
        return self.waiting(selection, []) if selection.route is None else None

    def _record_usage(self, route, usage, begin):
        try:
            cost = token_cost(usage, begin * 1000, time.time() * 1000)
        except (TypeError, ValueError):
            cost = None
        self.router.observe_usage(route.label,
                                  calls=1,
                                  tokens=usage.get("completion_tokens") or 0,
                                  nano=sum(cost.values()) if isinstance(cost, dict) else 0)

    def complete(self, messages, tools, *, short_retry=False, project="/", can_attempt=None):
        self.refresh_credentials()
        attempts = []
        excluded = set()
        last_detail, last_entry = None, None
        overflow = None
        while True:
            if can_attempt is not None and not can_attempt():
                raise RoutesWaiting(time.time(), attempts, draining=True)
            selection = self.router.select(self.workspace + self.project(project), exclude=excluded,
                                           probe_seconds=900, holds=self.spending_holds(),
                                           disabled=self.disabled_paid_routes(project))
            route = selection.route
            if route is None:
                if overflow is not None and last_detail is None:
                    overflow.usage = {**(overflow.usage or {}), "route_attempts": attempts}
                    raise overflow
                raise self.waiting(selection, attempts, detail=last_detail, entry=last_entry)
            excluded.add(route.label)
            begin_wall = time.time()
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
                    failed = {"entry": route.label, "started_at_ms": int(begin_wall * 1000),
                              "duration_ms": round((time.monotonic() - begin) * 1000),
                              "error_type": type(exc).__name__, "status": exc.status, "code": exc.code,
                              "usage": exc.usage}
                    if isinstance(exc, ModelTransportError):
                        failed["transport_reason"] = exc.transport_reason
                    attempts.append(failed)
                    if exc.usage and getattr(route.model, "official", False):
                        self._record_usage(route, exc.usage, begin_wall)
                    if exc.code == "cyber_policy":
                        # This is a decision about the request, so preserve it without routing again.
                        exc.retryable = False
                        exc.usage = {**(exc.usage or {}), "route_attempts": attempts}
                        raise
                    if exc.overflow:
                        # Capacity is a property of this request, not an unhealthy account.
                        overflow = exc
                        continue
                    if exc.output_limited or exc.empty_reply:
                        # The endpoint answered. Let the harness adapt the next turn.
                        self.router.success(route.label)
                        if exc.usage and not getattr(route.model, "official", False):
                            self._record_usage(route, exc.usage, begin_wall)
                        exc.usage = {**(exc.usage or {}), "route": route.label,
                                     "context_window": route.model.window, "route_attempts": attempts}
                        raise
                    state = failure_state(exc)
                    key = None
                    if callable(getattr(route.model, "key", None)):
                        with suppress(CredentialsUnavailable):
                            key = route.model.key()
                    detail = error_diagnostics(key, exc.status and f"HTTP {exc.status}", exc.code, exc)
                    backoff = (state == "cooling" and not exc.account_limited
                               and (exc.retryable or exc.status in RETRYABLE_HTTP_STATUSES))
                    retry_after = exc.retry_after
                    retry_at = None
                    if isinstance(retry_after, (int, float)) and isfinite(retry_after) and retry_after > 0:
                        retry_at = time.time() + (retry_after if backoff else max(retry_after, RETRY_COOLDOWN_S))
                    self.router.cooldown(route.label, retry_at, backoff=backoff,
                                         reason=exc.code or type(exc).__name__, state=state, detail=detail,
                                         transport=isinstance(exc, ModelTransportError) and not exc.account_limited)
                    last_detail, last_entry = detail, route.label
                    continue
                self.observe(route.label, usage.get("quota_windows") or [])
                self.router.success(route.label)
                if reply.get("reasoning_content"):
                    reply[REASONING_ROUTE] = route.label
                self._record_usage(route, usage, begin_wall)
                usage.update(route=route.label, context_window=route.model.window, route_attempts=attempts)
                if selection.probe is not None:
                    usage["route_probe_succeeded"] = True
                return reply, usage
            finally:
                self.router.release_probe(route.label, selection.probe)
