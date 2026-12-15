# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false, reportGeneralTypeIssues=false
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from praxis2.deepseek_tariff import BEIJING, next_off_peak
from praxis2.routing import (
    BALANCE_RECHECK_S,
    RETRY_COOLDOWN_S,
    QuotaWindow,
    Route,
    Router,
    day_key,
    next_day,
)


def route(label, *, account=None, reserve=0, windows=(), priority=0, **limits):
    return Route(label, SimpleNamespace(model=label, effort=None, url=label), account=account,
                 priority=priority, reserve=reserve, quota_window_names=tuple(windows), **limits)


def quota(remaining, *, name="weekly", reset_at=None, observed_at=None):
    return QuotaWindow(remaining, reset_at=reset_at, observed_at=observed_at, name=name)


class RouterTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "routing.json"
        self.now = datetime(2026, 11, 27, 10, tzinfo=BEIJING).timestamp()

    def clock(self):
        return self.now

    def router(self, *routes, **options):
        return Router(self.path, routes, clock=self.clock, **options)

    def state(self):
        if not self.path.exists():
            return {"version": 1, "projects": {}, "accounts": {}, "manual": {}}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_select_returns_routes_in_list_order(self):
        router = self.router(route("first"), route("second"), route("third"))
        self.assertEqual(router.select("work").route.label, "first")
        router.cooldown("first", self.now + 60)
        self.assertEqual(router.select("work").route.label, "second")
        router.cooldown("second", self.now + 60)
        self.assertEqual(router.select("work").route.label, "third")

    def test_all_routes_blocked_returns_the_earliest_wait_and_state(self):
        router = self.router(route("slow"), route("fast"))
        router.cooldown("slow", self.now + 900, state="auth_failed", detail="401 invalid key")
        router.cooldown("fast", self.now + 300, state="cooling", detail="HTTP 503")
        selection = router.select("work")
        self.assertIsNone(selection.route)
        self.assertEqual(selection.retry_at, self.now + 300)
        self.assertEqual(selection.state, "cooling")

    def test_balanced_routes_share_traffic_and_skip_an_unhealthy_peer(self):
        router = self.router(route("remote", balance_group="qwen"),
                             route("local", balance_group="qwen"), route("overflow"))
        self.assertEqual(router.select("a", preview=True).route.label, "remote")
        self.assertEqual(router.select("a").route.label, "remote")
        self.assertEqual(router.select("b").route.label, "local")
        self.assertEqual(router.select("a").route.label, "remote")
        router.cooldown("remote", self.now + 60)
        self.assertEqual(router.select("b", exclude={"remote"}).route.label, "local")
        self.assertEqual(router.select("a").route.label, "local")
        self.now += 61
        self.assertEqual(router.status("a")["next_route"], "remote")
        self.assertEqual(router.select("a").route.label, "remote")

    def test_exclude_skips_one_attempt_without_touching_persisted_state(self):
        router = self.router(route("first"), route("second"))
        self.assertEqual(router.select("work", exclude={"first"}).route.label, "second")
        self.assertEqual(router.select("work").route.label, "first")

    def test_unknown_quota_never_blocks_an_entry(self):
        router = self.router(route("open", reserve=90, windows=("weekly",)))
        self.assertEqual(router.select("work").route.label, "open")
        self.assertEqual(router.status("work")["routes"][0]["state"], "active")

    def test_reserve_holds_a_low_window_until_its_reset(self):
        reset = self.now + 3600
        router = self.router(route("metered", reserve=15, windows=("weekly",)))
        router.observe("metered", [quota(10, reset_at=reset)])
        selection = router.select("work")
        self.assertIsNone(selection.route)
        self.assertEqual(selection.available_at, reset)
        self.assertEqual(selection.state, "quota_low")
        status = router.status("work")["routes"][0]
        self.assertTrue(status["reserve_held"])
        self.assertEqual(status["state"], "quota_low")

    def test_exhausted_window_reports_exhaustion_separately(self):
        router = self.router(route("metered", reserve=15, windows=("weekly",)))
        router.observe("metered", [quota(0, reset_at=self.now + 3600)])
        self.assertEqual(router.select("work").state, "quota_exhausted")

    def test_manual_selection_bypasses_the_reserve(self):
        router = self.router(route("metered", reserve=15, windows=("weekly",)))
        router.observe("metered", [quota(10, reset_at=self.now + 3600)])
        router.set_manual("work", "metered")
        self.assertEqual(router.select("work").route.label, "metered")
        self.assertFalse(router.status("work")["routes"][0]["reserve_held"])

    def test_manual_selection_still_honors_a_cooldown(self):
        router = self.router(route("metered", windows=("weekly",)))
        router.cooldown("metered", self.now + 300, state="cooling")
        router.set_manual("work", "metered")
        selection = router.select("work")
        self.assertIsNone(selection.route)
        self.assertEqual(selection.retry_at, self.now + 300)

    def test_entries_sharing_an_account_share_quota_and_cooldown(self):
        router = self.router(route("cheap", account="shared"), route("expensive", account="shared"))
        router.observe("cheap", [quota(0, reset_at=self.now + 3600)])
        selection = router.select("work")
        self.assertIsNone(selection.route)
        self.assertEqual(selection.state, "quota_exhausted")
        router.observe("cheap", [quota(80, reset_at=self.now + 3600)])
        router.cooldown("cheap", self.now + 300, state="cooling", detail="HTTP 500")
        self.assertEqual(router.select("work").retry_at, self.now + 300)

    def test_cooldown_is_one_fixed_interval(self):
        router = self.router(route("only"))
        router.cooldown("only", state="cooling", detail="HTTP 503")
        self.assertEqual(router.select("work").retry_at, self.now + RETRY_COOLDOWN_S)
        self.assertEqual(self.state()["accounts"]["only"]["cooldown_reason"], None)
        self.assertEqual(self.state()["accounts"]["only"]["last_detail"], "HTTP 503")

    def test_cooldown_never_shortens_a_longer_known_reset(self):
        router = self.router(route("only"))
        router.cooldown("only", self.now + 3600, state="quota_exhausted")
        router.cooldown("only", backoff=True, state="cooling")
        self.assertEqual(router.select("work").retry_at, self.now + 3600)

    def test_in_flight_failures_do_not_advance_the_shared_backoff(self):
        router = self.router(route("first", account="shared"), route("second", account="shared"))
        deadline = router.cooldown("first", backoff=True)
        self.now += 5
        self.assertEqual(router.cooldown("second", backoff=True), deadline)
        self.now = deadline
        self.assertEqual(router.cooldown("second", backoff=True), deadline + 30)

    def test_a_finished_cooldown_is_cleared_by_the_next_success(self):
        router = self.router(route("only"))
        router.cooldown("only", self.now + 60, state="cooling", detail="HTTP 500")
        self.now += 120
        router.success("only")
        status = router.status("work")["routes"][0]
        self.assertEqual(status["state"], "ready")
        self.assertIsNone(status["cooldown_until"])
        self.assertIsNone(status["detail"])

    def test_balance_floor_blocks_until_the_balance_recovers(self):
        router = self.router(route("paid", reserve_cny=10))
        router.observe_balance("paid", 4)
        selection = router.select("work")
        self.assertIsNone(selection.route)
        self.assertEqual(selection.state, "balance_low")
        self.assertEqual(router.status("work")["routes"][0]["balance_cny"], 4)
        router.observe_balance("paid", 40)
        self.assertEqual(router.select("work").route.label, "paid")

    def test_a_stale_balance_reading_stops_blocking(self):
        router = self.router(route("paid", reserve_cny=10))
        router.observe_balance("paid", 4)
        self.now += BALANCE_RECHECK_S
        self.assertEqual(router.select("work").route.label, "paid")

    def test_balance_errors_keep_the_last_known_amount(self):
        router = self.router(route("paid", reserve_cny=10))
        router.observe_balance("paid", 40)
        router.observe_balance("paid", error="query_failed")
        status = router.status("work")["routes"][0]
        self.assertEqual(status["balance_cny"], 40)
        self.assertEqual(status["balance_error"], "query_failed")

    def test_daily_caps_count_calls_tokens_and_spend_per_account(self):
        router = self.router(route("capped", account="shared", daily_calls=2, daily_tokens=1000, daily_cny=1),
                             route("spare", account="shared"))
        router.observe_usage("capped", calls=1, tokens=600)
        self.assertEqual(router.select("work").route.label, "capped")
        router.observe_usage("capped", calls=1, tokens=600, nano=2_000_000_000)
        self.assertEqual(router.select("work").route.label, "spare")
        status = router.status("work")["routes"][0]
        self.assertEqual(status["state"], "daily_cap")
        self.assertEqual(status["usage_today"], {"calls": 2, "tokens": 1200, "nano": 2_000_000_000})
        self.assertEqual(router.select("work", exclude={"spare"}).available_at, next_day(self.now))

    def test_daily_caps_reset_after_midnight(self):
        router = self.router(route("capped", daily_calls=1))
        router.observe_usage("capped")
        self.assertIsNone(router.select("work").route)
        self.now = next_day(self.now) + 1
        self.assertEqual(router.select("work").route.label, "capped")
        self.assertEqual(router.status("work")["routes"][0]["usage_today"]["calls"], 0)

    def test_usage_keeps_only_the_last_two_days(self):
        router = self.router(route("only"))
        for offset in (0, 1, 2):
            day = datetime.fromtimestamp(self.now, BEIJING) + (datetime(2000, 1, 1) - datetime(2000, 1, 1))
            self.now = day.timestamp() + offset * 86400
            router.observe_usage("only")
        self.assertEqual(len(self.state()["accounts"]["only"]["usage"]), 2)

    def test_off_peak_only_entries_wait_for_the_discounted_window(self):
        router = self.router(route("cheap", off_peak_only=True))
        selection = router.select("work")
        self.assertIsNone(selection.route)
        self.assertEqual(selection.available_at, next_off_peak(self.now))
        self.assertEqual(selection.state, "waiting_off_peak")

    def test_status_describes_every_entry(self):
        router = self.router(route("first"), route("second", windows=("5-hour", "weekly"), priority=1))
        router.observe("second", [quota(40, name="weekly", reset_at=self.now + 3600)])
        router.cooldown("first", self.now + 300, state="auth_failed", detail="401 invalid key")
        self.assertEqual(router.select("work").route.label, "second")
        status = router.status("work")
        self.assertEqual(status["active"], "second")
        self.assertEqual(status["next_route"], "second")
        first, second = status["routes"]
        self.assertEqual((first["state"], first["detail"]), ("auth_failed", "401 invalid key"))
        self.assertEqual((second["state"], second["remaining_percent"]), ("active", 40))
        self.assertEqual(second["expected_windows"], ["5-hour", "weekly"])
        self.assertEqual(second["priority"], 1)
        self.assertIsNone(status["manual"])

    def test_replace_routes_keeps_persisted_account_state(self):
        router = self.router(route("first"), route("second"))
        router.cooldown("second", self.now + 300, state="cooling")
        router.replace_routes((route("second"), route("first")))
        self.assertEqual(router.select("work").route.label, "first")
        router.cooldown("first", self.now + 300, state="cooling")
        self.assertEqual(router.select("work").retry_at, self.now + 300)
        self.assertEqual([entry["label"] for entry in router.status("work")["routes"]], ["second", "first"])

    def test_probe_reserves_the_account_for_the_caller(self):
        router = self.router(route("only"))
        router.cooldown("only", self.now + 60, state="cooling")
        self.now += 61
        first = router.select("work", probe_seconds=30)
        self.assertEqual(first.route.label, "only")
        self.assertIsNotNone(first.probe)
        self.assertIsNone(router.select("work").route)
        status = router.status("work")["routes"][0]
        self.assertEqual(status["state"], "probing")
        self.assertIsNone(status["cooldown_until"])
        router.release_probe("only", first.probe)
        second = router.select("work")
        self.assertEqual(second.route.label, "only")
        self.assertIsNone(second.probe)

    def test_first_request_reserves_a_previously_unused_account(self):
        router = self.router(route("first", account="shared"), route("alias", account="shared"), route("other"))
        first = router.select("first-project", probe_seconds=30)
        self.assertEqual(first.route.label, "first")
        self.assertIsNotNone(first.probe)

        second = router.select("second-project", probe_seconds=30)
        self.assertEqual(second.route.label, "other")

        router.observe_usage("first")
        router.release_probe("first", first.probe)
        recovered = router.select("second-project", probe_seconds=30)
        self.assertEqual(recovered.route.label, "first")
        self.assertIsNone(recovered.probe)

    def test_holds_block_only_the_named_entry(self):
        router = self.router(route("held"), route("free"))
        selection = router.select("work", holds={"held": self.now + 600})
        self.assertEqual(selection.route.label, "free")
        status = {entry["label"]: entry for entry in router.status("work", holds={"held": self.now + 600})["routes"]}
        self.assertEqual(status["held"]["spending_hold_until"], self.now + 600)
        self.assertFalse(status["held"]["eligible"])

    def test_preview_does_not_record_the_selection(self):
        router = self.router(route("only"))
        self.assertEqual(router.select("work", preview=True).route.label, "only")
        self.assertNotIn("work", self.state()["projects"])

    def test_invalid_routes_are_rejected(self):
        cases = {
            "duplicate labels": (route("same"), route("same")),
            "blank label": (route(""),),
            "reserve above 100": (route("a", reserve=101),),
            "negative balance floor": (route("a", reserve_cny=-1),),
            "fractional call cap": (route("a", daily_calls=1.5),),
            "negative token cap": (route("a", daily_tokens=-1),),
        }
        for name, routes in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.router(*routes)

    def test_invalid_timings_are_rejected(self):
        for options in ({"quota_max_age": 0}, {"backoff_start": 0}, {"backoff_start": 600, "backoff_cap": 300}):
            with self.subTest(options), self.assertRaises(ValueError):
                self.router(route("a"), **options)

    def test_unknown_route_labels_are_rejected(self):
        router = self.router(route("only"))
        for call in (lambda: router.cooldown("missing"), lambda: router.observe("missing", []),
                     lambda: router.observe_balance("missing", 1), lambda: router.observe_usage("missing"),
                     lambda: router.success("missing"), lambda: router.clear_account("missing"),
                     lambda: router.set_manual("work", "missing")):
            with self.assertRaises((KeyError, ValueError)):
                call()

    def test_day_boundaries_follow_beijing_time(self):
        evening = datetime(2026, 11, 27, 23, 30, tzinfo=BEIJING).timestamp()
        self.assertEqual(day_key(evening), "2026-11-27")
        self.assertEqual(next_day(evening), datetime(2026, 11, 28, 0, tzinfo=BEIJING).timestamp())
