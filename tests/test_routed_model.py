# pyright: reportOptionalSubscript=false, reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from praxis2.deepseek_tariff import BEIJING
from praxis2.model import (
    RESPONSES_REPLAY,
    CredentialsUnavailable,
    InsufficientBalance,
    ModelError,
    ModelTransportError,
    RoutesWaiting,
)
from praxis2.routed_model import REASONING_ROUTE, RoutedModel, failure_state
from praxis2.routing import RETRY_BACKOFF_START_S, RETRY_COOLDOWN_S, Route, Router


class FakeModel:
    provider = "fake"
    model = "fake-model"
    effort = None
    mode = "keep"
    replay = "strip"
    deepseek = True
    official = False
    window = 64_000

    def __init__(self, *, reply="ok", error=None, usage=None, key="fixture-key"):
        self.reply = reply
        self.error = error
        self.usage = usage or {}
        self.calls = []
        self._key = key

    def key(self):
        return self._key

    def complete(self, messages, tools, *, short_retry=False):
        self.calls.append((messages, short_retry))
        if self.error is not None:
            raise self.error
        return {"role": "assistant", "content": self.reply}, {"route": None, **self.usage}


def route(label, model, *, account=None, **fields):
    return Route(label, model, account=account or label, **fields)


class RoutedModelTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "routing.json"
        self.workspace = str(Path(directory) / "workspace")

    def model(self, *routes, **options):
        router = Router(self.path, routes, **options)
        return RoutedModel(router, self.workspace)

    def status(self, model):
        return model.status("/project")

    def test_answer_failure_returns_to_harness_without_cooling_the_account(self):
        for flag in ("output_limited", "empty_reply"):
            with self.subTest(flag=flag):
                error = ModelError("The endpoint replied without a usable answer.", **{flag: True})
                first, fallback = FakeModel(error=error), FakeModel()
                model = self.model(route("first", first), route("fallback", fallback, priority=1))
                with self.assertRaises(ModelError) as stopped:
                    model.complete([{"role": "user", "content": "Check the result."}], [], project="/project")
                self.assertIs(stopped.exception, error)
                self.assertEqual(error.usage["route"], "first")
                self.assertEqual([attempt["entry"] for attempt in error.usage["route_attempts"]], ["first"])
                self.assertTrue(self.status(model)["routes"][0]["eligible"])
                self.assertEqual(fallback.calls, [])

    def test_the_first_route_serves_and_records_usage(self):
        first, second = FakeModel(), FakeModel()
        model = self.model(route("first", first), route("second", second))
        self.assertEqual(model.window, 64_000)
        reply, usage = model.complete([{"role": "user", "content": "hi"}], [], project="/project")
        self.assertEqual(reply["content"], "ok")
        self.assertEqual(usage["route"], "first")
        self.assertEqual(usage["context_window"], 64_000)
        self.assertEqual(usage["route_attempts"], [])
        self.assertEqual([call[0] for call in second.calls], [])
        self.assertEqual(self.status(model)["routes"][0]["usage_today"]["calls"], 1)

    def test_shared_key_pool_isolates_transport_but_shares_daily_usage(self):
        remote = FakeModel(error=ModelTransportError("counter unavailable"))
        local = FakeModel()
        remote.url, local.url = "http://remote/v1", "http://localhost/v1"
        options = dict(account="shared", balance_group="pool", daily_calls=2)
        routes = [route("remote", remote, **options), route("local", local, **options)]
        model = self.model(*routes)
        _, usage = model.complete([], [])
        self.assertEqual(usage["route"], "local")
        self.assertEqual(usage["route_attempts"][0]["entry"], "remote")
        reopened = self.model(*routes)
        self.assertEqual(reopened.router.select("other").route.label, "local")
        reopened.complete([], [])
        self.assertEqual(len(remote.calls), 1)
        self.assertIsNone(reopened.router.select("other").route)
        self.assertEqual([r["usage_today"]["calls"] for r in self.status(reopened)["routes"]], [2, 2])

    def test_context_overflow_does_not_cool_the_route(self):
        upstream = FakeModel(error=ModelError("request too large", status=400, overflow=True))
        model = self.model(route("only", upstream))
        with self.assertRaises(ModelError) as blocked:
            model.complete([], [], project="/project")
        self.assertTrue(blocked.exception.overflow)
        self.assertEqual(model.window, upstream.window)
        upstream.error = None
        reply, _ = model.complete([], [], project="/other")
        self.assertEqual(reply["content"], "ok")

    def test_transient_account_failure_backs_off_across_reopen_and_resets_after_success(self):
        now = time.time()
        upstream = FakeModel(error=ModelTransportError("connection closed"))
        entry = route("only", upstream)
        with patch("praxis2.routed_model.time.time", side_effect=lambda: now):
            for delay in (15, 30, 60, 120, 240, 300, 300):
                model = self.model(entry, clock=lambda: now)
                with self.assertRaises(RoutesWaiting) as blocked:
                    model.complete([], [], project="/project")
                self.assertEqual(blocked.exception.retry_at, now + delay)
                count = len(upstream.calls)
                with self.assertRaises(RoutesWaiting):
                    model.complete([], [], project="/another")
                self.assertEqual(len(upstream.calls), count)
                now += delay
            upstream.error = None
            model.complete([], [], project="/project")
            upstream.error = ModelTransportError("connection closed again")
            with self.assertRaises(RoutesWaiting) as blocked:
                model.complete([], [], project="/project")
            self.assertEqual(blocked.exception.retry_at, now + 15)
            now += 15
            upstream.error = ModelError("busy", status=503, retry_after=90)
            with self.assertRaises(RoutesWaiting) as blocked:
                model.complete([], [], project="/project")
            self.assertEqual(blocked.exception.retry_at, now + 90)
            now += 90
            upstream.error = ModelError("busy", status=503)
            with self.assertRaises(RoutesWaiting) as blocked:
                model.complete([], [], project="/project")
            self.assertEqual(blocked.exception.retry_at, now + 60)

    def test_a_failure_cools_the_entry_for_one_interval_then_falls_through(self):
        first = FakeModel(error=ModelError("upstream 500", status=500, code="server_error"))
        second = FakeModel()
        model = self.model(route("first", first), route("second", second))
        before = time.time()
        reply, usage = model.complete([], [], project="/project")
        self.assertEqual(usage["route"], "second")
        self.assertEqual(usage["route_attempts"][0]["entry"], "first")
        self.assertEqual(usage["route_attempts"][0]["status"], 500)
        self.assertEqual(usage["route_attempts"][0]["error_type"], "ModelError")
        first_status = self.status(model)["routes"][0]
        self.assertEqual(first_status["state"], "cooling")
        self.assertIn("upstream 500", first_status["detail"])
        self.assertGreaterEqual(first_status["cooldown_until"], before + RETRY_BACKOFF_START_S)

    def test_auth_and_balance_failures_only_change_the_label(self):
        cases = [
            (CredentialsUnavailable("no key"), "auth_failed"),
            (ModelError("expired", status=401), "auth_failed"),
            (ModelError("forbidden", status=403), "auth_failed"),
            (InsufficientBalance("empty"), "balance_low"),
            (ModelError("no such model", status=404), "model_missing"),
            (ModelError("bad model", code="model_not_found"), "model_missing"),
            (ModelTransportError("socket closed"), "cooling"),
        ]
        for error, expected in cases:
            with self.subTest(expected):
                self.assertEqual(failure_state(error), expected)

    def test_missing_credential_during_diagnostics_still_falls_through(self):
        error = CredentialsUnavailable("No key available")
        first = FakeModel(error=error)
        model = self.model(route("first", first), route("second", FakeModel()))
        with patch.object(first, "key", side_effect=error):
            _, usage = model.complete([], [], project="/project")
        self.assertEqual(usage["route"], "second")
        self.assertEqual(self.status(model)["routes"][0]["state"], "auth_failed")

    def test_every_failure_is_one_cooldown_without_a_special_branch(self):
        for index, error in enumerate((CredentialsUnavailable("no key"), InsufficientBalance("empty"))):
            with self.subTest(type(error).__name__):
                model = self.model(route(f"only-{index}", FakeModel(error=error),
                                         account=f"account-{index}"))
                with self.assertRaises(RoutesWaiting) as blocked:
                    model.complete([], [], project="/project")
                attempts = blocked.exception.usage["route_attempts"]
                self.assertEqual(attempts[0]["error_type"], type(error).__name__)
                self.assertEqual(blocked.exception.state, failure_state(error))
                self.assertEqual(self.status(model)["routes"][0]["state"], failure_state(error))

    def test_all_entries_failing_waits_one_interval_and_keeps_the_last_detail(self):
        first = FakeModel(error=ModelError("first broke", status=500))
        second = FakeModel(error=ModelError("second broke", status=502))
        model = self.model(route("first", first), route("second", second))
        before = time.time()
        with self.assertRaises(RoutesWaiting) as blocked:
            model.complete([], [], project="/project")
        error = blocked.exception
        self.assertEqual(error.entry, "second")
        self.assertIn("second broke", error.detail)
        self.assertEqual(error.state, "cooling")
        self.assertGreaterEqual(error.retry_at, before + RETRY_BACKOFF_START_S)
        self.assertEqual([attempt["entry"] for attempt in error.usage["route_attempts"]], ["first", "second"])

    def test_an_entry_that_waits_for_off_peak_is_tried_again_next_round(self):
        off_peak = RoutesWaiting(time.time() + 60, available_at=time.time() + 60)
        first = FakeModel(error=off_peak)
        second = FakeModel()
        model = self.model(route("cheap", first, off_peak_only=True), route("paid", second))
        reply, usage = model.complete([], [], project="/project")
        self.assertEqual(usage["route"], "paid")
        self.assertEqual(usage["route_attempts"], [])
        self.assertIsNone(self.status(model)["routes"][0]["cooldown_until"])

    def test_entries_sharing_a_credential_share_one_cooldown(self):
        failure = ModelError("denied", status=403)
        model = self.model(route("first", FakeModel(error=failure), account="shared"),
                           route("second", FakeModel(), account="shared"))
        with self.assertRaises(RoutesWaiting):
            model.complete([], [], project="/project")
        selection = model.router.select(model.workspace + "/project")
        self.assertIsNone(selection.route)
        self.assertGreater(selection.retry_at, time.time())

    def test_draining_stops_the_round_without_a_cooldown(self):
        model = self.model(route("only", FakeModel()))
        with self.assertRaises(RoutesWaiting) as blocked:
            model.complete([], [], project="/project", can_attempt=lambda: False)
        self.assertTrue(blocked.exception.draining)
        self.assertEqual(self.status(model)["routes"][0]["usage_today"]["calls"], 0)

    def test_an_edited_credential_clears_the_cooldown(self):
        credential = Path(self.enterContext(TemporaryDirectory())) / "auth.json"
        credential.write_text("{}", encoding="utf-8")
        model = self.model(route("only", FakeModel(error=ModelError("denied", status=401))))
        with patch.object(RoutedModel, "_credential_files", return_value={credential}):
            model._credential_mtimes = model._credential_snapshot()
            model.router.cooldown("only", time.time() + 300, state="auth_failed")
            model.refresh_credentials()
            self.assertEqual(self.status(model)["routes"][0]["state"], "auth_failed")
            self.assertIsNotNone(self.status(model)["routes"][0]["cooldown_until"])
            model._credential_mtimes = model._credential_snapshot()
            time.sleep(0.01)
            credential.write_text('{"deepseek": {"key": "new"}}', encoding="utf-8")
            self.assertIsNone(model.recheck_wait("/project"))
            status = self.status(model)["routes"][0]
            self.assertIsNone(status["cooldown_until"])
            self.assertEqual(status["state"], "ready")

    def test_a_known_reset_sleeps_longer_than_one_interval(self):
        selection = type("Selection", (), {"route": None, "retry_at": time.time() + 60,
                                           "available_at": time.time() + 3600,
                                           "state": "quota_exhausted"})()
        before = time.time()
        waiting = RoutedModel.waiting(selection, [])
        self.assertEqual(waiting.state, "quota_exhausted")
        self.assertEqual(waiting.available_at, selection.available_at)
        self.assertLessEqual(waiting.retry_at, before + 900)
        self.assertLessEqual(waiting.retry_at, before + 61)

    def test_waiting_without_a_known_reset_uses_the_retry_interval(self):
        selection = type("Selection", (), {"route": None, "retry_at": None, "available_at": None,
                                           "state": None})()
        before = time.time()
        waiting = RoutedModel.waiting(selection, [])
        self.assertEqual(waiting.state, "cooling")
        self.assertGreaterEqual(waiting.retry_at, before + RETRY_COOLDOWN_S)

    def test_choosing_an_entry_pins_the_project_to_it(self):
        model = self.model(route("first", FakeModel()), route("second", FakeModel()))
        status = model.choose("/project", "second")
        self.assertEqual(status["manual"], "second")
        self.assertEqual(model.router.select(model.workspace + "/project").route.label, "second")
        self.assertIsNone(model.choose("/project", None)["manual"])

    def test_recheck_wait_reports_a_hold_without_consuming_a_probe(self):
        model = self.model(route("only", FakeModel(error=ModelError("down", status=500))))
        with self.assertRaises(RoutesWaiting):
            model.complete([], [], project="/project")
        waiting = model.recheck_wait("/project")
        self.assertIsInstance(waiting, RoutesWaiting)
        self.assertEqual(self.status(model)["routes"][0]["usage_today"]["calls"], 0)

    def test_recheck_wait_returns_none_once_a_route_is_ready(self):
        model = self.model(route("only", FakeModel()))
        self.assertIsNone(model.recheck_wait("/project"))

    def test_only_subscription_windows_are_recorded(self):
        model = self.model(route("metered", FakeModel(), quota_window_names=("weekly",), reserve=10))
        model.observe("metered", [
            {"scope": "subscription", "name": "weekly", "used_percent": 20},
            {"scope": "account", "name": "weekly", "used_percent": 90},
            {"scope": "subscription", "name": "weekly", "used_percent": "20"},
            {"scope": "subscription", "name": "daily", "used_percent": 50},
        ])
        status = self.status(model)["routes"][0]
        self.assertEqual([window["name"] for window in status["windows"]], ["weekly"])
        self.assertEqual(status["remaining_percent"], 80)

    def test_reasoning_is_replayed_only_by_the_route_that_produced_it(self):
        messages = [{"role": "assistant", "content": "x", "reasoning_content": "why", REASONING_ROUTE: "first",
                     RESPONSES_REPLAY: {"id": "r"}}]
        native_keep = FakeModel()
        native_keep.replay, native_keep.mode = "native", "keep"
        strip_keep = FakeModel()
        model = self.model(route("first", native_keep), route("second", strip_keep))
        first, second = model.router.routes["first"], model.router.routes["second"]
        self.assertEqual(RoutedModel.input_for(first, messages),
                         [{"role": "assistant", "content": "x", "reasoning_content": "why",
                           RESPONSES_REPLAY: {"id": "r"}}])
        self.assertEqual(RoutedModel.input_for(second, messages), [{"role": "assistant", "content": "x"}])

    def test_spending_holds_follow_official_entries_only(self):
        official = FakeModel()
        official.official = True
        model = self.model(route("metered", official), route("plan", FakeModel()))
        self.assertEqual(model.spending_holds(), {})
        model.paid_retry_at = lambda: time.time() + 600
        holds = model.spending_holds()
        self.assertEqual(list(holds), ["metered"])

    def test_measured_official_failure_is_recorded_on_the_attempted_account(self):
        charged = FakeModel(error=ModelError("Truncated reply", usage={
            "completion_tokens": 15, "billing_nano": {"output": 60_000},
        }))
        charged.official = True
        model = self.model(route("paid", charged), route("plan", FakeModel()))
        _, usage = model.complete([], [])
        self.assertEqual(usage["route"], "plan")
        self.assertEqual(self.status(model)["routes"][0]["usage_today"],
                         {"calls": 1, "tokens": 15, "nano": 60_000})

    def test_status_reports_holds_for_official_entries(self):
        official = FakeModel()
        official.official = True
        model = self.model(route("metered", official))
        model.paid_retry_at = lambda: time.time() + 600
        status = self.status(model)["routes"][0]
        self.assertFalse(status["eligible"])
        self.assertEqual(status["state"], "cooling")

    def test_paid_project_scope_blocks_only_metered_fallback(self):
        plan, paid = FakeModel(), FakeModel()
        paid.official = True
        model = self.model(route("plan", plan), route("paid", paid))
        model.paid_projects = frozenset({"/pilot"})
        model.router.cooldown("plan", time.time() + 60)

        with self.assertRaises(RoutesWaiting):
            model.complete([], [], project="/pilot-other")
        self.assertEqual(paid.calls, [])
        status = model.status("/pilot-other")["routes"][1]
        self.assertEqual(status["state"], "disabled")
        self.assertFalse(status["eligible"])
        with self.assertRaises(ValueError):
            model.choose("/pilot-other", "paid")

        _, usage = model.complete([], [], project="/pilot/review")
        self.assertEqual(usage["route"], "paid")
        model.router.clear_account("plan")
        _, usage = model.complete([], [], project="/pilot-other")
        self.assertEqual(usage["route"], "plan")
        self.assertEqual(len(paid.calls), 1)

    def test_usage_cost_is_recorded_in_nano_yuan_for_official_pricing(self):
        evening = datetime(2026, 11, 27, 20, tzinfo=BEIJING).timestamp() * 1000
        model = self.model(route("deepseek", FakeModel(usage={
            "pricing_model": "flash", "cache_hit_tokens": 0, "cache_miss_tokens": 0,
            "completion_tokens": 1_000_000, "provider_created_ms": evening})))
        model.complete([], [], project="/project")
        usage = self.status(model)["routes"][0]["usage_today"]
        self.assertEqual(usage["tokens"], 1_000_000)
        self.assertGreater(usage["nano"], 0)


class DayBoundaryTest(TestCase):
    def test_a_new_day_starts_a_fresh_ledger(self):
        day = datetime(2026, 11, 27, 23, 59, tzinfo=BEIJING).timestamp()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        router = Router(Path(directory.name) / "routing.json", [route("only", FakeModel())], clock=lambda: day)
        router.observe_usage("only", tokens=10)
        self.assertEqual(router.status("p")["routes"][0]["usage_today"]["tokens"], 10)
