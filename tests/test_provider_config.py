from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
from unittest import TestCase
from unittest.mock import patch

from praxis2.__main__ import client, main
from praxis2.deepseek_tariff import BEIJING
from praxis2.model import CredentialsUnavailable, RoutesWaiting
from praxis2.provider_config import VOLCENGINE_CODING_URL, provider_routes
from praxis2.quota_import import coding_plan_snapshot, main as import_quota
from praxis2.routed_model import RoutedModel
from praxis2.routing import QuotaWindow, Router


class ProviderConfigTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch("pathlib.Path.home", return_value=Path(directory)))
        self.auth = Path(directory) / "auth.json"
        self.env = {"PRAXIS2_PI_AUTH_FILE": str(self.auth), "PRAXIS2_AUTO_DEEPSEEK": "1"}
        self.set_entries({
            "volcengine10": {"key": "fixture-ten"},
            "volcengine4": {"key": ["unusable"]},
            "volcengine2": {"key": "fixture-two"},
            "volcengine": {"key": "fixture-one", "type": "api_key"},
            "unrelated": {"key": "fixture-unrelated"},
        })

    def set_entries(self, entries):
        self.auth.write_text(json.dumps(entries), encoding="utf-8")

    def test_partial_coding_plan_snapshot_is_visible_but_cannot_pass_strict_routing(self):
        now = time.time()
        windows = coding_plan_snapshot({
            "viewer": {"account_id": "123"},
            "items": [{"product": "coding-plan", "subscribed": True,
                       "updated_at": int(now * 1000),
                       "periods": [{"label": "weekly", "percent": 42}]}],
        }, "123", now)
        with patch.dict("os.environ", {**self.env, "PRAXIS2_AUTO_REQUIRE_QUOTA": "1"}, clear=True):
            route = provider_routes()[1]
        feed = self.auth.with_name("quota.json")
        feed.write_text(json.dumps({route.label: windows}), encoding="utf-8")
        router = Router(self.auth.with_name("routes.json"), [route])
        status = RoutedModel(router, quota_file=feed).status()["routes"][0]
        self.assertEqual(status["expected_windows"], ["5-hour", "monthly", "weekly"])
        self.assertEqual([item["name"] for item in status["windows"]], ["weekly"])
        self.assertEqual(status["remaining_percent"], 58)
        self.assertFalse(status["eligible"])

    def test_quota_import_separates_accounts_and_rejects_identity_mismatch(self):
        now = time.time()
        reset = datetime.fromtimestamp(now + 3600, timezone.utc).isoformat()
        args = ["quota_import"]
        for entry, account, weekly in (("volcengine", "100", 100), ("volcengine2", "200", 51)):
            source = self.auth.with_name(f"{entry}.json")
            source.write_text(json.dumps({
                "viewer": {"account_id": account},
                "items": [{
                    "product": "coding-plan", "subscribed": True, "updated_at": int(now * 1000),
                    "periods": [
                        {"label": name, "percent": used, "reset_at": reset}
                        for name, used in (("session", 12), ("weekly", weekly), ("monthly", 4))
                    ],
                }],
            }), encoding="utf-8")
            args.extend(("--coding-plan", entry, account, str(source)))

        output = StringIO()
        with patch.dict("os.environ", {**self.env, "PRAXIS2_AUTO_REQUIRE_QUOTA": "1"}, clear=True):
            with patch("sys.argv", args), redirect_stdout(output):
                import_quota()
            routes = provider_routes(pi_auth_entries=("volcengine", "volcengine2"))
        feed = self.auth.with_name("quota.json")
        feed.write_text(output.getvalue(), encoding="utf-8")
        router = Router(self.auth.with_name("routes.json"), routes)
        status = {route["label"]: route for route in RoutedModel(router, quota_file=feed).status()["routes"]}
        for label, weekly, eligible in (("volcengine", 0, False), ("volcengine2", 49, True)):
            route = status[f"Volcengine ({label})"]
            self.assertEqual({w["name"]: w["remaining_percent"] for w in route["windows"]},
                             {"5-hour": 88, "weekly": weekly, "monthly": 96})
            self.assertEqual(route["eligible"], eligible)

        wrong_identity = [*args[:-2], "wrong", args[-1]]
        rejected = StringIO()
        with patch.dict("os.environ", self.env, clear=True), patch("sys.argv", wrong_identity):
            with redirect_stderr(StringIO()), redirect_stdout(rejected), self.assertRaises(SystemExit) as error:
                import_quota()
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(rejected.getvalue(), "")

    def test_auto_discovers_eligible_accounts_in_numeric_order(self):
        with patch.dict("os.environ", self.env, clear=True):
            routes = provider_routes()
        self.assertEqual([r.priority for r in routes], list(range(5)))
        self.assertEqual([r.account for r in routes[1:-1]], ["volcengine", "volcengine2", "volcengine10"])
        self.assertEqual([route.model.effort for route in routes], ["medium"] * len(routes))
        self.assertEqual(routes[0].reserve, 15)
        self.assertEqual(routes[1].model.url, VOLCENGINE_CODING_URL)
        self.assertEqual([r.model.window for r in routes[1:-1]], [1_000_000] * 3)
        self.assertTrue(all(r.automatic for r in routes[:-1]))
        self.assertEqual(routes[-1].label, "DeepSeek")
        self.assertTrue(routes[-1].automatic)
        self.assertEqual([r.label for r in routes if r.off_peak_only], ["DeepSeek"])
        self.assertEqual([r.label for r in routes if r.require_quota], [])

    def test_chatgpt_strict_quota_allows_coding_plan_fallback(self):
        with patch.dict("os.environ", {**self.env, "PRAXIS2_CHATGPT_REQUIRE_QUOTA": "1"}, clear=True):
            routes = provider_routes()
        self.assertEqual([r.label for r in routes if r.require_quota], ["ChatGPT"])
        router = Router(self.auth.with_name("routes.json"), routes, clock=lambda: 100)
        fallback = "Volcengine (volcengine)"
        self.assertEqual(router.select("/missing").route.label, fallback)
        router.observe("ChatGPT", [QuotaWindow(16, 200, name="weekly")])
        self.assertEqual(router.select("/available").route.label, "ChatGPT")
        router.observe("ChatGPT", [QuotaWindow(15, 200, name="weekly")])
        self.assertEqual(router.select("/available").route.label, fallback)

    def test_subscription_recovery_preempts_paid_fallback(self):
        with patch.dict("os.environ", self.env, clear=True):
            routes = provider_routes()
        now = 100
        router = Router(self.auth.with_name("routes.json"), routes, clock=lambda: now)
        self.assertEqual(router.select("/project").route.label, "ChatGPT")
        self.assertEqual(router.cooldown("ChatGPT", quota=True), now + 3600)
        self.assertEqual(router.select("/project").route.label, "Volcengine (volcengine)")
        for route in routes[1:-1]:
            router.cooldown(route.label, now + 500)
        self.assertEqual(router.select("/project").route.label, "DeepSeek")
        router.cooldown("DeepSeek", quota=True)
        self.assertIsNone(router.select("/project").route)
        now += 500
        self.assertEqual(router.select("/project").route.label, "Volcengine (volcengine)")
        now += 3100
        self.assertEqual(router.select("/project").route.label, "ChatGPT")
        self.assertEqual(router.cooldown("ChatGPT", quota=True), now + 7200)

    def test_route_commands_send_project_in_the_query_or_body(self):
        cases = [
            ([], {"params": {"path": "game"}}),
            (["--pin", "ChatGPT"], {"body": {"path": "game", "route": "ChatGPT"}}),
            (["--auto"], {"body": {"path": "game", "route": None}}),
        ]
        for flags, request in cases:
            with self.subTest(flags=flags), patch("sys.argv", [
                "praxis2", "--port", "8080", "routes", "--path", "game", *flags,
            ]), patch("praxis2.__main__.client", return_value={}) as client, patch("builtins.print"):
                main()
                client.assert_called_once_with(8080, "routes", **request)

    def test_explicit_order_preserves_preference_and_credentials_reload(self):
        env = {**self.env, "PRAXIS2_MODEL_API_KEY": "fixture-other", "PRAXIS2_AUTO_REQUIRE_QUOTA": "1"}
        with patch.dict("os.environ", env, clear=True):
            routes = provider_routes(pi_auth_entries=("volcengine10", "volcengine2"))
            self.assertTrue(all(r.require_quota for r in routes[:-1]))
            self.assertEqual(routes[1].model.key(), "fixture-ten")
            self.set_entries({"volcengine10": {"key": "fixture-rotated"}})
            self.assertEqual(routes[1].model.key(), "fixture-rotated")
            with self.assertRaises(CredentialsUnavailable):
                routes[2].model.key()

    def test_auto_can_start_without_pi_credentials(self):
        self.auth.unlink()
        with patch.dict("os.environ", self.env, clear=True):
            routes = provider_routes()
        self.assertEqual(len(routes), 2)
        self.assertEqual(routes[0].label, "ChatGPT")

    def test_auto_excludes_the_official_deepseek_route_by_default(self):
        with patch.dict("os.environ", {"PRAXIS2_PI_AUTH_FILE": str(self.auth)}, clear=True):
            routes = provider_routes(pi_auth_entries=("volcengine2",))
            self.assertEqual([route.label for route in routes], ["ChatGPT", "Volcengine (volcengine2)"])
            self.assertEqual(provider_routes("deepseek")[0].label, "DeepSeek")

    def test_local_fallback_requires_opt_in_and_loopback(self):
        env = {**self.env, "PRAXIS2_LOCAL_BASE_URL": "http://127.0.0.1:8000/v1",
               "PRAXIS2_LOCAL_MODEL_ID": "fixture-local"}
        with patch.dict("os.environ", env, clear=True):
            self.assertNotEqual(provider_routes()[-1].label, "Local")
        with patch.dict("os.environ", {**env, "PRAXIS2_AUTO_LOCAL": "1"}, clear=True):
            routes = provider_routes()
            self.assertEqual(routes[-2].label, "Local")
            self.assertEqual(routes[-2].priority, len(routes) - 2)
            self.assertFalse(routes[-2].model.key())
        with patch.dict("os.environ", {**env, "PRAXIS2_AUTO_LOCAL": "1",
                                       "PRAXIS2_LOCAL_BASE_URL": "https://remote.fixture"}, clear=True):
            with self.assertRaisesRegex(ValueError, "loopback"):
                provider_routes()

    def test_cli_and_local_fallback_bypass_the_environment_proxy(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def reply(self, body):
                requests.append(self.path)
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
        env = {**self.env, "http_proxy": endpoint, "PRAXIS2_AUTO_LOCAL": "1",
               "PRAXIS2_LOCAL_BASE_URL": endpoint + "/v1", "PRAXIS2_LOCAL_MODEL_ID": "fixture-local"}
        with patch.dict("os.environ", env, clear=True), patch("urllib.request._opener", None):
            self.assertEqual(client(server.server_port, "watch", {"seconds": 0}), {"changed": False})
            local = next(route.model for route in provider_routes() if route.label == "Local")
            local.complete([{"role": "user", "content": "hello"}], [])
        # A proxy request uses the full URL as its target, even though the
        # fixture is also the server for the origin-form targets below.
        self.assertEqual(requests, ["/api/watch?seconds=0", "/v1/chat/completions"])

    def test_manual_modes_select_single_route(self):
        with patch.dict("os.environ", self.env, clear=True):
            (deepseek,) = provider_routes("deepseek")
            (volcengine,) = provider_routes("volcengine", pi_auth_entries=("volcengine2",))
            (chatgpt,) = provider_routes("chatgpt", effort="medium")
            self.assertTrue(deepseek.model.official)
            self.assertEqual(volcengine.model.key(), "fixture-two")
            self.assertEqual(volcengine.model.window, 1_000_000)
            self.assertEqual(chatgpt.model.effort, "medium")
            self.assertFalse(any(r.automatic for r in (deepseek, volcengine, chatgpt)))

    def test_explicit_context_window_still_overrides_coding_plan_default(self):
        env = {**self.env, "PRAXIS2_CONTEXT_WINDOW_TOKENS": "200000"}
        with patch.dict("os.environ", env, clear=True):
            (route,) = provider_routes("volcengine", pi_auth_entries=("volcengine2",))
            self.assertEqual(route.model.window, 200_000)

    def test_explicit_official_endpoint_waits_at_peak_without_a_request(self):
        afternoon = datetime(2026, 11, 27, 14, tzinfo=BEIJING).timestamp()
        evening = datetime(2026, 11, 27, 18, tzinfo=BEIJING).timestamp()
        for provider in ("deepseek", "compatible"):
            env = {**self.env, "PRAXIS2_MODEL_BASE_URL": "https://api.deepseek.com/v1/",
                   "PRAXIS2_MODEL_ID": "deepseek-flash", "PRAXIS2_MODEL_API_KEY": "fixture"}
            with self.subTest(provider=provider), patch.dict("os.environ", env, clear=True):
                (route,) = provider_routes(provider)
                with patch("praxis2.model.time.time", return_value=afternoon) as clock, \
                        patch("praxis2.model.urlopen") as network:
                    with self.assertRaises(RoutesWaiting) as blocked:
                        route.model.complete([], [])
                    self.assertEqual(blocked.exception.available_at, evening)
                    self.assertEqual(blocked.exception.retry_at, evening)
                    network.assert_not_called()
                    clock.return_value = evening
                    network.side_effect = RuntimeError("fixture transport reached")
                    with self.assertRaisesRegex(RuntimeError, "fixture transport reached"):
                        route.model.complete([], [])
                    network.assert_called_once()
