# ruff: noqa: SIM117
# pyright: reportOptionalSubscript=false, reportIncompatibleMethodOverride=false,  reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false, reportOperatorIssue=false, reportGeneralTypeIssues=false
import json
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from praxis2 import provider_config
from praxis2.__main__ import client
from praxis2.deepseek_tariff import BEIJING
from praxis2.model import CredentialsUnavailable, RoutesWaiting

FIXTURE_KEY = "fixture-key"
OTHER_KEY = "fixture-other"
DIRECT_KEY = "fixture-direct"


def entry(kind, entry_id, **fields):
    return {"id": entry_id, "type": kind, "label": fields.pop("label", f"{kind} {entry_id}"),
            "enabled": True, **fields}


class ProviderConfigTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch("pathlib.Path.home", return_value=Path(directory)))
        self.auth = Path(directory) / "auth.json"
        self.env = {"PRAXIS2_PI_AUTH_FILE": str(self.auth)}
        self.set_entries({
            "volcengine10": {"key": "fixture-ten"},
            "volcengine4": {"key": ["unusable"]},
            "volcengine2": {"key": "fixture-two"},
            "volcengine": {"key": "fixture-one", "type": "api_key"},
            "unrelated": {"key": "fixture-unrelated"},
        })

    def set_entries(self, entries):
        self.auth.write_text(json.dumps(entries), encoding="utf-8")

    def test_entries_become_routes_in_list_order(self):
        entries = [
            entry("chatgpt", "aa1", reserve_percent=15),
            entry("volcengine", "bb2", pi_entry="volcengine", reserve_percent=10),
            entry("deepseek", "cc3", off_peak_only=True),
        ]
        with patch.dict("os.environ", self.env, clear=True):
            routes = provider_config.entry_routes(entries, pi_auth_entries=("volcengine",))
        self.assertEqual([route.label for route in routes],
                         ["chatgpt aa1", "volcengine bb2", "deepseek cc3"])
        self.assertEqual([route.priority for route in routes], [0, 1, 2])
        self.assertEqual(routes[0].quota_window_names, ("weekly",))
        self.assertEqual(routes[0].reserve, 15)
        self.assertEqual(routes[1].quota_window_names, ("5-hour", "weekly", "monthly"))
        self.assertEqual(routes[1].reserve, 10)
        self.assertEqual(routes[1].model.url, provider_config.VOLCENGINE_CODING_URL)
        self.assertEqual([route.label for route in routes if route.off_peak_only], ["deepseek cc3"])
        self.assertTrue(routes[2].model.official)

    def test_disabled_entries_are_skipped_and_numbers_close_up(self):
        routes = provider_config.entry_routes([
            entry("chatgpt", "aa1", enabled=False),
            entry("chatgpt", "bb2"),
        ])
        self.assertEqual([route.label for route in routes], ["chatgpt bb2"])
        self.assertEqual([route.priority for route in routes], [0])

    def test_entries_with_the_same_key_share_an_account(self):
        first = entry("deepseek", "aa1", token=FIXTURE_KEY)
        second = entry("deepseek", "bb2", token=FIXTURE_KEY)
        other = entry("deepseek", "cc3", token=OTHER_KEY)
        self.assertEqual(provider_config.account_key(first), provider_config.account_key(second))
        self.assertNotEqual(provider_config.account_key(first), provider_config.account_key(other))
        self.assertNotIn(FIXTURE_KEY, provider_config.account_key(first))
        self.assertEqual(provider_config.account_key(entry("chatgpt", "dd4")), "chatgpt:dd4")
        self.assertNotEqual(provider_config.account_key(entry("chatgpt", "dd4")), provider_config.account_key(entry("chatgpt", "ee5")))

    def test_policy_defaults_only_fill_unset_thresholds(self):
        routes = provider_config.entry_routes([
            entry("deepseek", "aa1", token=FIXTURE_KEY),
            entry("deepseek", "bb2", token=OTHER_KEY, reserve_cny=42),
        ], policy={"reserve_cny": 10, "reserve_percent": 20})
        self.assertEqual([(route.reserve_cny, route.reserve) for route in routes], [(10, 0), (42, 0)])

    def test_coding_plan_entries_are_discovered_in_numeric_order(self):
        self.assertEqual(provider_config.discover_coding_plan_entries(self.auth), ("volcengine", "volcengine2", "volcengine10"))

    def test_volcengine_entry_reads_pi_credentials_and_rereads_them(self):
        with patch.dict("os.environ", self.env, clear=True):
            (route,) = provider_config.entry_routes([entry("volcengine", "bb2", pi_entry="volcengine10")],
                                    pi_auth_entries=("volcengine10",))
            self.assertEqual(route.model.key(), "fixture-ten")
            self.set_entries({"volcengine10": {"key": "fixture-rotated"}})
            self.assertEqual(route.model.key(), "fixture-rotated")
            (missing,) = provider_config.entry_routes([entry("volcengine", "cc3", pi_entry="volcengine2")],
                                     pi_auth_entries=("volcengine2",))
            self.set_entries({})
            with self.assertRaises(CredentialsUnavailable):
                missing.model.key()

    def test_volcengine_entry_can_use_its_own_key_without_pi(self):
        with patch.dict("os.environ", self.env, clear=True):
            (route,) = provider_config.entry_routes([entry("volcengine", "bb2", token=DIRECT_KEY)])
        self.assertEqual(route.model.key(), DIRECT_KEY)
        self.assertEqual(provider_config.account_key({"type": "volcengine", "id": "bb2", "token": DIRECT_KEY}),
                         route.account)

    def test_responses_entries_use_the_responses_protocol(self):
        routes = provider_config.entry_routes([
            entry("custom", "aa1", protocol="responses", base_url="http://127.0.0.1:9", model="fixture"),
            entry("custom", "bb2", protocol="chat", base_url="http://127.0.0.1:9", model="fixture"),
        ])
        self.assertIsInstance(routes[0].model, provider_config.CompatibleResponses)
        self.assertEqual(routes[1].model.protocol, "chat")

    def test_debug_provider_override_builds_one_route(self):
        with patch.dict("os.environ", {**self.env, "PRAXIS2_MODEL_API_KEY": "fixture"}, clear=True):
            (deepseek,) = provider_config.provider_routes("deepseek", effort="medium")
            (volcengine,) = provider_config.provider_routes("volcengine", pi_auth_entries=("volcengine2",))
            (chatgpt,) = provider_config.provider_routes("chatgpt", effort="medium")
        self.assertTrue(deepseek.model.official)
        self.assertEqual(deepseek.priority, 0)
        self.assertEqual(volcengine.model.key(), "fixture-two")
        self.assertEqual(volcengine.model.window, 1_000_000)
        self.assertEqual(chatgpt.model.effort, "medium")

    def test_explicit_context_window_still_overrides_coding_plan_default(self):
        with patch.dict("os.environ", {**self.env, "PRAXIS2_CONTEXT_WINDOW_TOKENS": "200000"}, clear=True):
            (route,) = provider_config.entry_routes([entry("volcengine", "bb2", pi_entry="volcengine2")],
                                    pi_auth_entries=("volcengine2",))
        self.assertEqual(route.model.window, 200_000)

    def test_official_deepseek_waits_at_peak_without_a_request(self):
        afternoon = datetime(2026, 11, 27, 14, tzinfo=BEIJING).timestamp()
        evening = datetime(2026, 11, 27, 18, tzinfo=BEIJING).timestamp()
        cases = [
            ("deepseek", {"token": "fixture"}),
            ("custom", {"token": "fixture", "protocol": "chat", "off_peak_only": True}),
        ]
        for kind, extra in cases:
            fields = {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-flash", **extra}
            with self.subTest(kind=kind):
                (route,) = provider_config.entry_routes([entry(kind, "aa1", **fields)])
                clock = SimpleNamespace(time=lambda: afternoon,
                                        monotonic=time.monotonic, time_ns=time.time_ns)
                with patch("praxis2.model.time", clock), patch("praxis2.model.urlopen") as network:
                    with self.assertRaises(RoutesWaiting) as blocked:
                        route.model.complete([], [])
                    self.assertEqual(blocked.exception.available_at, evening)
                    network.assert_not_called()
                    clock.time = lambda: evening
                    network.side_effect = RuntimeError("fixture transport reached")
                    with self.assertRaisesRegex(RuntimeError, "fixture transport reached"):
                        route.model.complete([], [])
                    network.assert_called_once()

    def test_cli_and_compatible_routes_bypass_the_environment_proxy(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def reply(self, body):
                target = urlsplit(self.path)
                requests.append(target.path + (f"?{target.query}" if target.query else ""))
                encoded = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self):
                self.reply({"changed": False})

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.reply({"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]})

            def log_message(self, *args):
                pass

        server = self.enterContext(HTTPServer(("127.0.0.1", 0), Handler))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        endpoint = f"http://127.0.0.1:{server.server_port}"
        env = {**self.env, "http_proxy": endpoint, "PRAXIS2_MODEL_BASE_URL": endpoint + "/v1",
               "PRAXIS2_MODEL_ID": "fixture", "PRAXIS2_MODEL_API_KEY": "fixture"}
        with patch.dict("os.environ", env, clear=True), patch("urllib.request._opener", None):
            self.assertEqual(client(server.server_port, "watch", {"seconds": 0}), {"changed": False})
            (route,) = provider_config.provider_routes("compatible")
            route.model.complete([{"role": "user", "content": "hello"}], [])
        self.assertEqual(requests, ["/api/watch?seconds=0", "/v1/chat/completions"])
