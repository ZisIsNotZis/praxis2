from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from urllib.request import urlopen

from praxis2.chatgpt_auth import ChatGPTAuth, DYNAMIC_CLIENT, PLAN_SCOPE, login
from praxis2.runtime import Harness
from praxis2.responses import ResponsesModel


def tokens(access, refresh):
    return {"scope": PLAN_SCOPE, "expires_in": 3600, "token_type": "Bearer",
            "access_token": access, "refresh_token": refresh, "id_token": "fake-id-token"}


class ChatGPTAuthTests(unittest.TestCase):
    def test_serve_chatgpt_exposes_plan_status(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "PRAXIS2_QUOTA_FILE": str(Path(directory) / "quota.json"),
            "PRAXIS2_ROUTING_STATE": str(Path(directory) / "routing.json"),
        }), subprocess.Popen(
            [sys.executable, "-u", "-m", "praxis2", "--port", "0", "serve",
             "--root", directory, "--provider", "chatgpt", "--hold"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as server:
            try:
                startup = server.stdout.readline()
                self.assertTrue(startup.startswith("Praxis2: http://127.0.0.1:"), startup)
                base_url = startup.split()[1]
                with urlopen(base_url + "/api/balance", timeout=3) as response:
                    usage = json.load(response)
                self.assertEqual(usage["provider"], "chatgpt")
                self.assertIsNone(usage["remaining_percent"])

                now = time.time()
                windows = [
                    {"name": "weekly", "scope": "subscription", "used_percent": 25,
                     "observed_at": now, "reset_at": now + 3600},
                    {"name": "5-hour", "scope": "subscription", "used_percent": 99,
                     "observed_at": now, "reset_at": now + 600},
                ]
                quota_file = Path(directory) / "quota.json"

                def publish_quota():
                    pending = quota_file.with_suffix(".pending")
                    pending.write_text(json.dumps({"ChatGPT": windows}), encoding="utf-8")
                    pending.replace(quota_file)

                publish_quota()
                with urlopen(base_url + "/api/balance", timeout=3) as response:
                    usage = json.load(response)
                self.assertEqual(usage["remaining_percent"], 75)
                self.assertTrue(usage["weekly"]["fresh"])

                windows[0]["reset_at"] = now - 1
                publish_quota()
                with urlopen(base_url + "/api/balance", timeout=3) as response:
                    usage = json.load(response)
                self.assertIsNone(usage["remaining_percent"])
                self.assertFalse(usage["weekly"]["fresh"])
                with urlopen(base_url + "/api/status", timeout=3) as response:
                    status = json.load(response)
                self.assertEqual(status["model"], "gpt-6.2-sol")
            finally:
                server.terminate()
                server.wait(timeout=5)

    def test_login_reuses_issued_client_and_refreshes_only_once(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "PRAXIS2_CHATGPT_AUTH_FILE": str(Path(directory) / "auth.json"),
        }):
            with (patch("praxis2.chatgpt_auth.authorize",
                        return_value=("oaiapp_test", "nonce", {"grant_type": "authorization_code"})) as authorize,
                  patch("praxis2.chatgpt_auth.verify_id_token", return_value={"sub": "test"}),
                  patch("praxis2.chatgpt_auth.exchange", return_value=tokens("initial", "refresh")),
                  patch("builtins.print")):
                login()
                login()
                first, second = [call.args for call in authorize.call_args_list]
                self.assertEqual(first[0], DYNAMIC_CLIENT)
                self.assertEqual(second[:2], ("oaiapp_test", first[1]))
            auth = ChatGPTAuth()
            if os.name != "nt":
                self.assertEqual(auth.path.stat().st_mode & 0o777, 0o600)
            with auth.locked():
                auth.write({**auth.read(), "expires_at": 0})
            with patch("praxis2.chatgpt_auth.exchange", return_value=tokens("updated", "rotated")) as exchange:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    headers = list(pool.map(lambda _: auth.headers(), range(8)))
                exchange.assert_called_once_with(grant_type="refresh_token", client_id="oaiapp_test",
                                                 refresh_token="refresh")
            self.assertEqual(headers, [{"Authorization": "Bearer updated"}] * 8)
            self.assertEqual(auth.read()["refresh_token"], "rotated")

    def test_chatgpt_plan_status_uses_subscription_instead_of_currency(self):
        with TemporaryDirectory() as directory:
            engine = Harness(Path(directory), model=ResponsesModel(ChatGPTAuth()), hold=True)
            try:
                self.assertEqual(engine.account_balance(), {
                    "supported": True, "provider": "chatgpt", "usage_limited": False,
                    "remaining_percent": None, "usage_url": "https://chatgpt.com/settings/usage",
                })
                engine.hold = False
                engine.balance_retry_at = float("inf")
                self.assertTrue(engine.account_balance()["usage_limited"])
                self.assertEqual(engine.hold_reason, "chatgpt_usage_limit")
            finally:
                engine.close()
