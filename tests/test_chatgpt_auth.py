# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false
import errno
import json
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.request import urlopen

from praxis2.chatgpt_auth import DYNAMIC_CLIENT, PLAN_SCOPE, ChatGPTAuth, ChatGPTAuthError, login
from praxis2.responses import ResponsesModel
from praxis2.runtime import Harness


def tokens(access, refresh):
    return {"scope": PLAN_SCOPE, "expires_in": 3600, "token_type": "Bearer",
            "access_token": access, "refresh_token": refresh, "id_token": "fake-id-token"}


class ChatGPTAuthTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "requires Windows locking")
    def test_windows_credential_lock_retries_only_on_contention(self):
        import msvcrt

        with TemporaryDirectory() as directory:
            auth = ChatGPTAuth(Path(directory) / "auth.json")
            with patch.object(msvcrt, "locking", side_effect=OSError(errno.EINVAL, "unsupported")) as lock:
                with self.assertRaisesRegex(ChatGPTAuthError, "filesystem cannot lock"), auth.locked():
                    self.fail("Entered an unlocked credential store.")
                self.assertEqual([call.args[1] for call in lock.call_args_list], [msvcrt.LK_NBLCK])

            with patch.object(msvcrt, "locking", side_effect=[OSError(errno.EACCES, "busy"), None]) as lock:
                with auth.locked():
                    pass
                self.assertEqual([call.args[1] for call in lock.call_args_list], [msvcrt.LK_NBLCK, msvcrt.LK_LOCK])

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
                self.assertNotIn("weekly", usage)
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
                    "supported": True, "provider": "chatgpt",
                    "remaining_percent": None, "usage_url": "https://chatgpt.com/settings/usage",
                })
                engine.hold = False
                self.assertIsNone(engine.hold_reason)
            finally:
                engine.close()
