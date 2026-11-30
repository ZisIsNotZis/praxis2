import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from praxis2.deepseek_tariff import BEIJING
from praxis2.model import InsufficientBalance, Model, ModelError, RESPONSES_REPLAY, RoutesWaiting
from praxis2.routed_model import REASONING_ROUTE, RoutedModel
from praxis2.routing import QuotaWindow, Route, Router, Selection


def model(*results, native=False):
    return Mock(complete=Mock(side_effect=results), replay="native" if native else None,
                deepseek=False, mode="strip", window=128_000)


class RoutedModelTests(TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.state = Path(temporary) / "routes.json"

    def test_cross_provider_tool_history_and_sticky_restart(self):
        code = "subscription_sharing_usage_limit_exceeded"
        primary = model(InsufficientBalance("limit", retry_after=30, code=code), native=True)
        fallback = model(({"role": "assistant", "content": "verified"}, {}))
        routes = [Route("primary", primary), Route("fallback", fallback, priority=1)]
        switcher = RoutedModel(Router(self.state, routes))
        call = {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
        messages = [{"role": "assistant", "content": "", "tool_calls": [call],
                     REASONING_ROUTE: "primary", "reasoning_content": "summary",
                     RESPONSES_REPLAY: {"encrypted_content": "opaque"}},
                    {"role": "tool", "tool_call_id": "call_1", "content": "verified"}]

        reply, usage = switcher.complete(messages, [], project="/project/child")

        self.assertEqual(reply["content"], "verified")
        self.assertEqual(usage["route"], "fallback")
        self.assertEqual(usage["route_attempts"][0]["route"], "primary")
        self.assertIn(RESPONSES_REPLAY, primary.complete.call_args.args[0][0])
        sent = fallback.complete.call_args.args[0]
        self.assertEqual(sent[0]["tool_calls"], [call])
        self.assertEqual(sent[1], messages[1])
        self.assertNotIn(RESPONSES_REPLAY, sent[0])
        self.assertNotIn("reasoning_content", sent[0])
        restored = RoutedModel(Router(self.state, routes)).status("/project")
        self.assertEqual(restored["active"], "fallback")
        limited = restored["routes"][0]
        self.assertEqual(limited["cooldown_reason"], code)
        self.assertIsNone(limited["remaining_percent"])
        self.assertGreater(limited["cooldown_until"], time.time())

    def test_wait_uses_persisted_earliest_deadline(self):
        routes = [
            Route("primary", model(InsufficientBalance("limit", retry_after=20))),
            Route("fallback", model(InsufficientBalance("limit", retry_after=10)), priority=1),
        ]
        before = time.time()
        with self.assertRaises(RoutesWaiting) as error:
            RoutedModel(Router(self.state, routes)).complete([], [])
        self.assertAlmostEqual(error.exception.retry_at, before + 10, delta=1)
        self.assertEqual(Router(self.state, routes).select("/").retry_at, error.exception.retry_at)

    def test_peak_wait_skips_deepseek_and_off_peak_uses_it(self):
        peak = datetime(2026, 11, 27, 11, tzinfo=BEIJING).timestamp()
        noon = datetime(2026, 11, 27, 12, tzinfo=BEIJING).timestamp()
        subscription = model()
        deepseek = model(({"role": "assistant", "content": "resumed"}, {}))
        with patch("praxis2.routed_model.time.time", return_value=peak) as clock:
            router = Router(self.state, [Route("subscription", subscription),
                                          Route("DeepSeek", deepseek, tier=3, off_peak_only=True)],
                            clock=clock)
            router.cooldown("subscription", noon + 3600)
            switcher = RoutedModel(router)
            with self.assertRaises(RoutesWaiting) as waiting:
                switcher.complete([], [])
            self.assertEqual(waiting.exception.available_at, noon)
            subscription.complete.assert_not_called()
            deepseek.complete.assert_not_called()
            clock.return_value = noon
            self.assertEqual(switcher.complete([], [])[1]["route"], "DeepSeek")
            deepseek.complete.assert_called_once()

    def test_wait_rechecks_shared_routing_without_probing_a_cooled_account(self):
        primary = model()
        fallback = model(({"role": "assistant", "content": "resumed"}, {}))
        routes = [Route("primary", primary), Route("fallback", fallback, priority=1, reserve=15)]
        router = Router(self.state, routes)
        switcher = RoutedModel(router)
        now = time.time()
        router.cooldown("primary", now + 7200)
        router.observe("fallback", [QuotaWindow(0, now + 3600, now, "weekly")])
        with self.assertRaises(RoutesWaiting) as error:
            switcher.complete([], [])
        self.assertAlmostEqual(error.exception.retry_at, now + 900, delta=1)
        self.assertEqual(router.select("/").retry_at, now + 3600)

        Router(self.state, routes).observe("fallback", [QuotaWindow(40, now + 3600, now + 1, "weekly")])
        self.assertEqual(switcher.complete([], [])[1]["route"], "fallback")
        primary.complete.assert_not_called()

    def test_local_recheck_leaves_earlier_route_deadlines_in_place(self):
        now = 1000
        with patch("praxis2.routed_model.time") as clock:
            clock.time.return_value = now
            unknown = RoutedModel.waiting(Selection(None, now + 3600), [])
            soon = RoutedModel.waiting(Selection(None, now + 10, available_at=now + 3600), [])
        self.assertEqual(unknown.retry_at, now + 60)
        self.assertEqual(soon.retry_at, now + 10)
        self.assertEqual(soon.available_at, now + 3600)

    def test_peak_boundary_during_credential_lookup_defers_the_request(self):
        peak = datetime(2026, 11, 27, 14, tzinfo=BEIJING).timestamp()
        evening = datetime(2026, 11, 27, 18, tzinfo=BEIJING).timestamp()
        clock = Mock(return_value=peak - 0.1)

        def read_key():
            clock.return_value = peak
            return "fixture"

        deepseek = Model(base_url="https://api.deepseek.com", off_peak_only=True, credential_supplier=read_key)
        router = Router(self.state, [Route("DeepSeek", deepseek, off_peak_only=True)], clock=clock)
        with patch("praxis2.model.time.time", clock), \
                patch("praxis2.model.urlopen", side_effect=AssertionError("Peak request reached the network")):
            with self.assertRaises(RoutesWaiting) as waiting:
                RoutedModel(router).complete([], [])
            self.assertEqual(waiting.exception.available_at, evening)
            self.assertIsNone(waiting.exception.usage)
            self.assertIsNone(router.status("/")["routes"][0]["cooldown_until"])

    def test_invalid_requests_do_not_fall_through_or_go_to_paid_route(self):
        primary = model(ModelError("invalid", status=422))
        fallback = model(({"role": "assistant", "content": "unused"}, {}))
        paid = model(({"role": "assistant", "content": "unused"}, {}))
        routes = [Route("primary", primary), Route("fallback", fallback, priority=1),
                  Route("paid", paid, automatic=False)]
        switcher = RoutedModel(Router(self.state, routes))
        with self.assertRaisesRegex(ModelError, "invalid"):
            switcher.complete([], [])
        fallback.complete.assert_not_called()
        paid.complete.assert_not_called()
        switcher.choose("/", "paid")
        self.assertEqual(switcher.complete([], [])[1]["route"], "paid")

    def test_quota_feed_applies_85_percent_reserve_before_request(self):
        primary = model(({"role": "assistant", "content": "unused"}, {}))
        fallback = model(({"role": "assistant", "content": "verified"}, {}))
        routes = [Route("primary", primary, reserve=15), Route("fallback", fallback, priority=1)]
        feed = self.state.with_name("feed.json")
        now = time.time()
        feed.write_text(json.dumps({"primary": [
            {"scope": "subscription", "used_percent": 85, "observed_at": now, "reset_at": now + 100},
            {"scope": "request_rate", "used_percent": 0, "observed_at": now},
        ]}), encoding="utf-8")
        switcher = RoutedModel(Router(self.state, routes), quota_file=feed)
        self.assertEqual(switcher.complete([], [])[1]["route"], "fallback")
        self.assertEqual(switcher.status()["routes"][0]["remaining_percent"], 15)
        primary.complete.assert_not_called()

    def test_quota_feed_retries_same_revision_after_io_failure(self):
        feed = self.state.with_name("feed.json")
        feed.write_text(json.dumps({"primary": [{
            "scope": "subscription", "name": "weekly",
            "used_percent": 80, "observed_at": time.time(),
        }]}), encoding="utf-8")
        route = Route("primary", model(), reserve=15, require_quota=True,
                      quota_window_names=("weekly",))
        switcher = RoutedModel(Router(self.state, [route]), quota_file=feed)
        with patch.object(Path, "read_text", side_effect=OSError("transient")), self.assertLogs(
                "praxis2.routed_model", level="WARNING"):
            self.assertFalse(switcher.status()["routes"][0]["eligible"])
        route_status = switcher.status()["routes"][0]
        self.assertTrue(route_status["eligible"])
        self.assertEqual(route_status["remaining_percent"], 20)

    def test_invalid_account_snapshot_preserves_the_previous_reserve(self):
        feed = self.state.with_name("feed.json")
        switcher = RoutedModel(Router(self.state, [Route("primary", model(), reserve=15)]),
                               quota_file=feed)
        now = time.time()
        weekly = {"scope": "subscription", "name": "weekly", "used_percent": 85, "observed_at": now}
        monthly = {**weekly, "name": "monthly", "used_percent": 30}
        feed.write_text(json.dumps({"primary": [weekly, monthly]}))
        self.assertFalse(switcher.status()["routes"][0]["eligible"])
        for corrupt in ({"used_percent": "corrupt"}, {"reset_at": 10 ** 400}):
            with self.subTest(field=next(iter(corrupt))):
                feed.write_text(json.dumps({"primary": [{**weekly, **corrupt}, monthly]}))
                with self.assertLogs("praxis2.routed_model", level="WARNING"):
                    route = switcher.status()["routes"][0]
                self.assertEqual(route["remaining_percent"], 15)
                self.assertFalse(route["eligible"])
        newer = {**weekly, "observed_at": now + 1, "used_percent": 10}
        for ambiguous in ([newer, {**newer, "used_percent": 20}],
                          [newer, {**monthly, "name": None}],
                          [newer, {**monthly, "name": "wekly"}]):
            with self.subTest(ambiguous=ambiguous):
                feed.write_text(json.dumps({"primary": ambiguous}))
                with self.assertLogs("praxis2.routed_model", level="WARNING"):
                    route = switcher.status()["routes"][0]
                self.assertEqual(route["remaining_percent"], 15)
                self.assertFalse(route["eligible"])

    def test_quota_feed_rechecks_while_a_project_is_held_until_reset(self):
        primary = model(({"role": "assistant", "content": "resumed"}, {}))
        feed = self.state.with_name("feed.json")
        router = Router(self.state, [Route("primary", primary, reserve=15)])
        switcher = RoutedModel(router, quota_file=feed)
        now = time.time()
        weekly = {"scope": "subscription", "name": "weekly", "used_percent": 85,
                  "observed_at": now, "reset_at": now + 3600}
        feed.write_text(json.dumps({"primary": [weekly]}))

        with self.assertRaises(RoutesWaiting) as error:
            switcher.complete([], [])
        self.assertAlmostEqual(error.exception.retry_at, now + 900, delta=1)
        self.assertEqual(router.select("/").retry_at, now + 3600)
        primary.complete.assert_not_called()

        feed.write_text(json.dumps({"primary": [{**weekly, "used_percent": 70, "observed_at": now + 1}]}))
        self.assertEqual(switcher.complete([], [])[0]["content"], "resumed")

    def test_quota_feed_fills_missing_windows_without_replacing_newer_limit(self):
        feed = self.state.with_name("feed.json")
        router = Router(self.state, [Route("plan", model())])
        switcher = RoutedModel(router, quota_file=feed)
        now = time.time()
        window = {"scope": "subscription", "observed_at": now, "reset_at": now + 3600}
        switcher.observe("plan", [{**window, "name": "5-hour", "used_percent": 100,
                                    "observed_at": now + 1}])
        feed.write_text(json.dumps({"plan": [
            {**window, "name": "5-hour", "used_percent": 40},
            {**window, "name": "weekly", "used_percent": 30},
            {**window, "name": "monthly", "used_percent": 20},
        ]}))
        route = switcher.status()["routes"][0]
        self.assertEqual({item["name"]: item["remaining_percent"] for item in route["windows"]},
                         {"5-hour": 0, "weekly": 70, "monthly": 80})
        self.assertFalse(route["eligible"])

    def test_drain_defers_fallback_after_the_current_request(self):
        primary = model(InsufficientBalance("limit", retry_after=20))
        fallback = model(({"role": "assistant", "content": "unused"}, {}))
        routes = [Route("primary", primary), Route("fallback", fallback, priority=1)]
        switcher = RoutedModel(Router(self.state, routes))
        allowed = iter([True, False])
        with self.assertRaisesRegex(RoutesWaiting, "draining") as error:
            switcher.complete([], [], can_attempt=lambda: next(allowed))
        self.assertEqual(error.exception.usage["route_attempts"][0]["route"], "primary")
        fallback.complete.assert_not_called()
