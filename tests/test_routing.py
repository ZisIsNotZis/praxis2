import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from praxis2.deepseek_tariff import BEIJING, next_off_peak
from praxis2.routing import QuotaWindow, Route, Router


def beijing(value):
    return datetime.fromisoformat(value).replace(tzinfo=BEIJING).timestamp()


class RoutingTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "routes.json"
        self.now = 100.0
        self.routes = (
            Route("preferred", object(), priority=10, account="subscription", reserve=15),
            Route("alternate-model", object(), priority=11, account="subscription"),
            Route("first-backup", object(), priority=20),
            Route("second-backup", object(), priority=30),
            Route("paid", object(), automatic=False),
        )
        self.router = self.open()

    def open(self, routes=None):
        return Router(self.path, self.routes if routes is None else routes, clock=lambda: self.now,
                      jitter=lambda low, high: high, backoff_start=5, backoff_cap=20, quota_max_age=10)

    def test_partial_quota_reply_keeps_other_windows_and_marks_expired_readings(self):
        self.router.observe("preferred", [QuotaWindow(50, 120, name="5-hour"),
                                           QuotaWindow(60, 180, name="weekly"),
                                           QuotaWindow(70, 190, name="monthly")])
        self.now = 101
        self.router.observe("preferred", [QuotaWindow(0, 120, name="5-hour")], partial=True)
        windows = {w["name"]: w for w in self.open().status("project")["routes"][0]["windows"]}
        self.assertEqual({name: w["remaining_percent"] for name, w in windows.items()},
                         {"5-hour": 0, "weekly": 60, "monthly": 70})
        self.now = 110
        windows = {w["name"]: w for w in self.router.status("project")["routes"][0]["windows"]}
        self.assertTrue(windows["5-hour"]["fresh"])
        self.assertFalse(windows["weekly"]["fresh"])
        self.now = 111
        route = self.router.status("project")["routes"][0]
        window = route["windows"][0]
        self.assertFalse(window["fresh"])
        self.assertTrue(window["exhausted"])
        self.assertEqual(route["remaining_percent"], 0)
        self.now = 120
        route = self.router.status("project")["routes"][0]
        self.assertFalse(route["windows"][0]["exhausted"])
        self.assertIsNone(route["remaining_percent"])

    def test_sticky_route_and_shared_multiwindow_reserve_survive_restart(self):
        self.assertEqual(self.router.select("a").route.label, "preferred")
        self.router.observe("alternate-model", [QuotaWindow(85, 180), QuotaWindow(15, 140)])
        self.assertEqual(self.router.select("a").route.label, "first-backup")
        self.assertEqual(self.router.select("b").route.label, "first-backup")

        reopened = self.open()
        self.assertEqual(reopened.status("a")["routes"][0]["remaining_percent"], 15)
        self.assertEqual(reopened.status("a")["routes"][1]["remaining_percent"], 15)
        self.now = 140
        self.assertEqual(reopened.select("a").route.label, "first-backup")
        self.assertEqual(reopened.select("new").route.label, "preferred")

    def test_status_explains_reserve_hold_after_displayed_percentage_expires(self):
        self.router.observe("preferred", [QuotaWindow(15, 140, name="weekly")])
        self.now = 111
        route = self.router.status("project")["routes"][0]
        self.assertIsNone(route["remaining_percent"])
        self.assertTrue(route["reserve_held"])
        self.assertEqual(route["retry_at"], 140)
        self.now = 140
        route = self.router.status("project")["routes"][0]
        self.assertFalse(route["reserve_held"])
        self.assertTrue(route["eligible"])

    def test_status_previews_next_route_without_changing_sticky_selection(self):
        self.assertEqual(self.router.select("a").route.label, "preferred")
        self.router.cooldown("preferred", 110)
        status = self.router.status("a")
        self.assertEqual(status["active"], "preferred")
        self.assertEqual(status["next_route"], self.router.select("a", preview=True).route.label)
        self.assertEqual(status["next_route"], "first-backup")
        self.assertEqual(self.router.status("a")["active"], "preferred")
        self.router.set_manual("a", "preferred")
        self.assertIsNone(self.router.status("a")["next_route"])
        self.now = 110
        self.assertEqual(self.router.status("a")["next_route"], "preferred")

    def test_deepseek_is_eligible_only_in_beijing_off_peak_windows(self):
        for start, end in (
            ("2026-11-27T08:59:59", "2026-11-27T08:59:59"),
            ("2026-11-27T09:00:00", "2026-11-27T12:00:00"),
            ("2026-11-27T12:00:00", "2026-11-27T12:00:00"),
            ("2026-11-27T14:00:00", "2026-11-27T18:00:00"),
            ("2026-11-27T18:00:00", "2026-11-27T18:00:00"),
            ("2026-11-28T10:00:00", "2026-11-28T10:00:00"),
            ("2026-10-01T10:00:00", "2026-10-01T10:00:00"),
            ("2027-02-05T10:00:00", "2027-02-05T10:00:00"),
            ("2027-02-09T10:00:00", "2027-02-09T12:00:00"),
        ):
            with self.subTest(start=start):
                self.assertEqual(next_off_peak(beijing(start)), beijing(end))

    def test_off_peak_fallback_combines_capacity_and_tariff_wait(self):
        router = self.open((
            Route("subscription", object(), tier=0),
            Route("coding-plan", object(), tier=1),
            Route("DeepSeek", object(), tier=3, off_peak_only=True),
        ))
        self.now = beijing("2026-11-27T10:00:00")
        self.assertEqual(router.select("project").route.label, "subscription")
        overnight = beijing("2026-11-28T00:00:00")
        router.cooldown("subscription", overnight)
        self.assertEqual(router.select("project").route.label, "coding-plan")
        router.cooldown("coding-plan", overnight)
        noon = beijing("2026-11-27T12:00:00")
        selection = router.select("project")
        self.assertIsNone(selection.route)
        self.assertEqual(selection.retry_at, noon)
        status = router.status("project")
        self.assertIsNone(status["next_route"])
        deepseek = status["routes"][-1]
        self.assertEqual(deepseek["off_peak_at"], noon)
        self.assertFalse(deepseek["eligible"])
        self.now = noon
        self.assertEqual(router.select("project").route.label, "DeepSeek")
        router.set_manual("project", "DeepSeek")
        router.cooldown("DeepSeek", beijing("2026-11-27T15:00:00"))
        self.assertEqual(router.select("project").retry_at, beijing("2026-11-27T18:00:00"))
        self.now = beijing("2026-11-27T14:00:00")
        self.assertIsNone(router.select("project").route)

    def test_delayed_reading_updates_only_its_older_window(self):
        self.router.observe("preferred", [QuotaWindow(80, 180, name="weekly"),
                                           QuotaWindow(70, 190, name="monthly")])
        self.now = 105
        self.router.observe("preferred", [QuotaWindow(65, 190, name="monthly")], partial=True)
        self.router.observe("preferred", [QuotaWindow(15, 180, observed_at=104, name="weekly"),
                                           QuotaWindow(90, 190, observed_at=104, name="monthly")], partial=True)

        route = self.open().status("project")["routes"][0]
        self.assertEqual(route["checked_at"], 105)
        self.assertEqual({w["name"]: w["remaining_percent"] for w in route["windows"]},
                         {"weekly": 15, "monthly": 65})
        self.assertEqual(self.router.select("project").route.label, "first-backup")

    def test_manual_pin_is_durable_bypasses_reserve_and_waits_on_exhaustion(self):
        self.router.observe("preferred", [QuotaWindow(2, 140)])
        self.router.set_manual("a", "preferred")
        reopened = self.open()
        self.assertEqual(reopened.select("a").route.label, "preferred")
        self.assertEqual(reopened.status("a")["manual"], "preferred")
        reopened.observe("preferred", [QuotaWindow(0, 140)])
        selection = self.router.select("a")
        self.assertIsNone(selection.route)
        self.assertEqual(selection.retry_at, 140)
        self.router.set_manual("a", "paid")
        self.assertEqual(reopened.select("a").route.label, "paid")
        self.router.set_manual("a", None)
        self.assertEqual(reopened.select("a").route.label, "first-backup")

    def test_next_probe_respects_shared_cooldown_and_caps_indefinite_backoff(self):
        self.assertEqual(self.router.cooldown("preferred", 110), 110)
        self.assertEqual(self.router.cooldown("first-backup", 200), 200)
        self.assertEqual(self.router.cooldown("second-backup", 150), 150)
        reopened = self.open()
        self.assertEqual(reopened.select("a").retry_at, 110)
        reopened.success("alternate-model")
        self.assertEqual(reopened.select("a").retry_at, 110)
        self.now = 110
        self.assertEqual(reopened.select("a").route.label, "preferred")
        for delay in [10, 20, 20, 20, 20]:
            deadline = reopened.cooldown("alternate-model")
            self.assertEqual(deadline - self.now, delay)
            self.now = deadline
        reopened.success("preferred")
        self.assertEqual(self.router.cooldown("alternate-model"), self.now + 5)

    def test_strict_unknown_and_stale_wait_but_opportunistic_routes_can_start(self):
        strict = Route("strict", object(), account="shared", require_quota=True, reserve=15)
        alias = Route("alias", object(), account="shared", priority=1)
        router = self.open((strict, alias))
        self.assertEqual(router.select("a").retry_at, 130)
        router.observe("alias", [QuotaWindow(65, 130)])
        self.assertEqual(router.select("a").route.label, "strict")
        router.observe("alias", [QuotaWindow(0, 130, observed_at=99)])
        self.assertEqual(router.select("a").route.label, "strict")
        self.now = 110
        self.assertEqual(router.select("a").retry_at, 140)
        self.assertIsNone(router.status("a")["routes"][0]["remaining_percent"])
        self.assertEqual(self.router.select("a").route.label, "preferred")

    def test_status_and_durable_state_exclude_models_and_read_only_probes_do_not_write(self):
        self.router.select("a")
        original = self.path.stat().st_mtime_ns
        self.assertIsInstance(json.dumps(self.router.status("a"), allow_nan=False), str)
        self.router.select("a")
        self.assertEqual(self.path.stat().st_mtime_ns, original)
        state = json.loads(self.path.read_text())
        self.assertEqual(state["projects"], {"a": "preferred"})
        self.assertEqual(state["accounts"], {})

    def test_strict_subscription_waits_for_every_configured_window(self):
        plan = Route("plan", object(), require_quota=True, quota_window_names=("5-hour", "weekly", "monthly"))
        router = self.open((plan,))
        router.observe("plan", [QuotaWindow(80, 150, name="weekly")])
        self.assertIsNone(router.select("project").route)
        self.assertEqual(set(router.status("project")["routes"][0]["expected_windows"]),
                         {"5-hour", "weekly", "monthly"})
        router.observe("plan", [QuotaWindow(60, 140, name="5-hour"),
                                QuotaWindow(70, 180, name="monthly")], partial=True)
        self.assertEqual(router.select("project").route, plan)

    def test_unknown_quota_recheck_and_known_fallback_retry_are_separate(self):
        strict = Route("subscription", object(), require_quota=True)
        backup = Route("backup", object(), tier=1)
        router = self.open((strict, backup))
        router.cooldown("backup", 180)

        selection = router.select("project")
        self.assertIsNone(selection.route)
        self.assertEqual(selection.retry_at, 130)
        self.assertEqual(selection.available_at, 180)
        self.now = 110
        status = {route["label"]: route for route in router.status("project")["routes"]}
        self.assertEqual(status["subscription"]["retry_at"], 140)
        self.assertIsNone(status["subscription"]["available_at"])
        self.assertEqual(status["backup"]["available_at"], 180)
        self.assertEqual(router.select("project").available_at, 180)

    def test_recovery_probe_is_shared_and_can_recover_after_owner_disappears(self):
        routes = self.routes[:2]
        router = self.open(routes)
        router.cooldown("preferred", 110)
        self.now = 110
        first = router.select("a", probe_seconds=20)
        self.assertIsNotNone(first.probe)
        waiting = self.open(routes).select("b", probe_seconds=20)
        self.assertIsNone(waiting.route)
        self.assertEqual(waiting.retry_at, 130)
        self.now = 130
        second = self.open(routes).select("b", probe_seconds=20)
        self.assertIsNotNone(second.probe)
        router.release_probe("preferred", first.probe)
        self.assertIsNone(router.select("c", probe_seconds=20).route)
        router.success("preferred")
        router.release_probe("preferred", second.probe)
        self.assertEqual(router.select("c", probe_seconds=20).route.label, "preferred")
