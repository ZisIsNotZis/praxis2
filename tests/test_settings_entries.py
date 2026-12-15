# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false
import json
import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from praxis2.chatgpt_auth import ChatGPTAuth
from praxis2.provider_config import chatgpt_auth_path
from praxis2.settings import (
    MAX_ENTRIES,
    build_routes,
    load_settings,
    migrate,
    new_entry,
    public_settings,
    save_settings,
    settings_path,
    validate_entry,
    validate_settings,
)
from praxis2.builtin_tools import ToolError
from praxis2.responses import default_model as default_chatgpt_model

KEY = "fixture-token"
PLAN_SCOPE = "chatgpt.tokens.use.direct"


class SettingsEntriesTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.auth = self.root / "auth.json"
        self.auth.write_text(json.dumps({"volcengine": {"key": "pi-token"}}), encoding="utf-8")
        for name, value in (("PRAXIS2_PI_AUTH_FILE", str(self.auth)),
                            ("PRAXIS2_CHATGPT_AUTH_FILE", str(self.root / "chatgpt.json"))):
            self.enterContext(patch.dict(os.environ, {name: value}))
        self.enterContext(patch("pathlib.Path.home", return_value=self.root))

    def save(self, *entries):
        return save_settings({"entries": list(entries)})

    def chatgpt(self, entry_id="abcd1234"):
        return {"id": entry_id, "type": "chatgpt", "label": "ChatGPT", "enabled": True}

    def sign_in(self, entry_id, email="someone@example.com"):
        path = chatgpt_auth_path(entry_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"scopes": [PLAN_SCOPE], "email": email}), encoding="utf-8")
        path.chmod(0o600)

    def test_lan_chat_route_can_share_a_group_and_use_its_own_tokenizer(self):
        base = {"type": "custom", "model": "m", "token": KEY, "balance_group": "qwen",
                "llama_cpp_tokenizer": True}
        entry = validate_entry({**base, "base_url": "http://192.168.169.190:8080/v1"})
        route = build_routes({"entries": [entry]})[0]
        self.assertEqual(route.balance_group, "qwen")
        self.assertTrue(route.model.use_llama_cpp_tokenizer)
        self.assertIsNotNone(route.model.opener)
        with self.assertRaises(ToolError):
            validate_entry({**base, "base_url": "http://example.org/v1"})

    def test_missing_settings_derive_and_save_the_discovered_accounts(self):
        config = load_settings()
        self.assertEqual([(entry["type"], entry["id"], entry["model"], entry["effort"])
                          for entry in config["entries"]],
                         [("volcengine", "volcengine", "deepseek-v4.1-flash-economy", "medium")])
        self.assertTrue(settings_path().exists())
        self.assertEqual(stat.S_IMODE(settings_path().stat().st_mode), 0o600)
        self.assertEqual(json.loads(settings_path().read_text(encoding="utf-8")), config)
        settings = public_settings()
        self.assertFalse(settings["setup_needed"])
        self.assertFalse(settings["chatgpt_signed_in"])

    def test_a_legacy_config_is_upgraded_once_and_written_back(self):
        settings_path().parent.mkdir(parents=True, exist_ok=True)
        settings_path().write_text(json.dumps({"kind": "deepseek", "token": KEY}), encoding="utf-8")
        config = load_settings()
        self.assertEqual([entry["type"] for entry in config["entries"]], ["deepseek"])
        self.assertEqual(json.loads(settings_path().read_text(encoding="utf-8"))["version"], 2)

    def test_a_saved_config_wins_over_newly_discovered_accounts(self):
        self.save({"type": "custom", "label": "Mine", "base_url": "https://example.test/v1",
                   "model": "mine", "protocol": "chat", "token": KEY})
        self.assertEqual([entry["label"] for entry in load_settings()["entries"]], ["Mine"])

    def test_a_deepseek_entry_may_leave_the_key_to_the_ambient_file(self):
        ambient = self.root / ".agents" / "auth.json"
        ambient.parent.mkdir(parents=True, exist_ok=True)
        ambient.write_text(json.dumps({"deepseek": {"key": KEY}}), encoding="utf-8")
        ambient.chmod(0o600)
        entry = validate_entry({"type": "deepseek", "label": "Cheap"})
        self.assertEqual(entry["token"], "")
        route, = build_routes({"version": 2, "entries": [entry]})
        self.assertIsNone(route.model._credential_supplier)

    def test_the_default_chatgpt_entry_reuses_the_saved_sign_in(self):
        self.sign_in("main")
        entry = load_settings()["entries"][0]
        self.assertEqual((entry["type"], entry["id"], entry["model"]),
                         ("chatgpt", "main", default_chatgpt_model()))
        self.assertEqual(chatgpt_auth_path("main"), ChatGPTAuth().path)
        self.assertTrue(public_settings()["chatgpt_signed_in"])

    def test_a_chatgpt_entry_runs_the_model_and_effort_it_names(self):
        self.sign_in("main")
        entry = validate_entry({"id": "main", "type": "chatgpt", "label": "ChatGPT",
                                "model": "gpt-6.2-sol", "effort": "high"})
        route, = build_routes({"version": 2, "entries": [entry]})
        self.assertEqual((route.model.model, route.model.effort), ("gpt-6.2-sol", "high"))

    def test_an_old_single_connection_becomes_one_entry(self):
        config = migrate({"kind": "deepseek", "token": KEY, "model": "deepseek-pro"})
        self.assertEqual(len(config["entries"]), 1)
        entry = config["entries"][0]
        self.assertEqual((entry["type"], entry["model"], entry["token"]), ("deepseek", "deepseek-pro", KEY))

    def test_the_old_automatic_mode_becomes_the_signed_in_accounts(self):
        legacy = ChatGPTAuth().path
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(json.dumps({"scopes": [PLAN_SCOPE], "email": "someone@example.com"}), encoding="utf-8")
        legacy.chmod(0o600)
        settings_path().parent.mkdir(parents=True, exist_ok=True)
        settings_path().write_text(json.dumps({"kind": "auto"}), encoding="utf-8")
        config = load_settings()
        self.assertEqual([entry["type"] for entry in config["entries"]], ["chatgpt", "volcengine"])
        self.assertEqual(config["entries"][0]["id"], "main")
        self.assertEqual(config["entries"][1]["pi_entry"], "volcengine")

    def test_entries_keep_their_order_and_are_publicly_redacted(self):
        self.save(self.chatgpt(), {"type": "deepseek", "label": "Cheap", "token": KEY})
        settings = public_settings()
        self.assertEqual([entry["label"] for entry in settings["entries"]], ["ChatGPT", "Cheap"])
        self.assertNotIn("token", settings["entries"][1])
        self.assertTrue(settings["entries"][1]["has_token"])
        self.assertFalse(settings["setup_needed"])

    def test_a_saved_sign_in_is_reported_per_entry(self):
        self.save(self.chatgpt("aaaa1111"), self.chatgpt("bbbb2222"))
        self.sign_in("aaaa1111")
        entries = public_settings()["entries"]
        self.assertEqual([entry["signed_in"] for entry in entries], [True, False])
        self.assertEqual(entries[0]["email"], "someone@example.com")
        self.assertTrue(public_settings()["chatgpt_signed_in"])

    def test_entries_use_separate_sign_in_files(self):
        first = validate_entry(self.chatgpt("aaaa1111"))
        second = validate_entry(self.chatgpt("bbbb2222"))
        self.assertNotEqual(chatgpt_auth_path(first["id"]), chatgpt_auth_path(second["id"]))
        self.assertEqual(ChatGPTAuth(chatgpt_auth_path("aaaa1111")).path, chatgpt_auth_path("aaaa1111"))

    def test_a_blank_token_keeps_the_saved_key(self):
        self.save({"type": "deepseek", "token": KEY})
        prior = load_settings()["entries"][0]
        updated = validate_entry({**prior, "token": ""}, prior)
        self.assertEqual(updated["token"], KEY)

    def test_a_new_token_replaces_the_saved_key(self):
        self.save({"type": "deepseek", "token": KEY})
        prior = load_settings()["entries"][0]
        updated = validate_entry({**prior, "token": "other-token"}, prior)
        self.assertEqual(updated["token"], "other-token")

    def test_the_official_endpoint_is_the_only_paid_deepseek_entry(self):
        with self.assertRaisesRegex(ToolError, "official DeepSeek endpoint"):
            validate_entry({"type": "deepseek", "token": KEY, "base_url": "https://proxy.example.com"})

    def test_a_remote_custom_entry_needs_a_key(self):
        with self.assertRaisesRegex(ToolError, "API key is required"):
            validate_entry({"type": "custom", "model": "m", "base_url": "https://proxy.example.com"})
        entry = validate_entry({"type": "custom", "model": "m", "base_url": "http://127.0.0.1:8080/v1"})
        self.assertEqual(entry["protocol"], "chat")

    def test_chatgpt_entries_ignore_base_urls_and_keep_their_sign_in(self):
        entry = validate_entry({**self.chatgpt(), "base_url": "https://api.deepseek.com", "pi_entry": ""})
        self.assertEqual((entry["base_url"], entry["protocol"], entry["model"]),
                         ("", "responses", default_chatgpt_model()))
        with self.assertRaisesRegex(ToolError, "own sign-in"):
            validate_entry({**self.chatgpt(), "pi_entry": "volcengine"})

    def test_a_volcengine_entry_must_name_a_known_pi_entry(self):
        with self.assertRaisesRegex(ToolError, "no usable key"):
            validate_entry({"type": "volcengine", "pi_entry": "volcengine9"})
        entry = validate_entry({"type": "volcengine", "pi_entry": "volcengine"})
        self.assertEqual(entry["token"], "")

    def test_limits_must_be_sane(self):
        with self.assertRaisesRegex(ToolError, "Reserve must be a percentage"):
            validate_entry({"type": "deepseek", "token": KEY, "reserve_percent": 101})
        with self.assertRaisesRegex(ToolError, "non-negative"):
            validate_entry({"type": "deepseek", "token": KEY, "daily_cny": -1})
        with self.assertRaisesRegex(ToolError, "non-negative"):
            validate_entry({"type": "deepseek", "token": KEY, "daily_tokens": "many"})

    def test_settings_reject_duplicates_and_overflow(self):
        with self.assertRaisesRegex(ToolError, "own identity"):
            validate_settings({"entries": [self.chatgpt("aaaa1111"), self.chatgpt("aaaa1111")]})
        with self.assertRaisesRegex(ToolError, "at most"):
            validate_settings({"entries": [new_entry("chatgpt") for _ in range(MAX_ENTRIES + 1)]})
        with self.assertRaisesRegex(ToolError, "must list provider entries"):
            validate_settings({"entries": "chatgpt"})

    def test_routes_follow_the_saved_order_and_skip_disabled_entries(self):
        self.save(self.chatgpt("aaaa1111"), {"type": "deepseek", "token": KEY, "label": "Paid"},
                  {"type": "custom", "model": "m", "base_url": "http://127.0.0.1:9/v1", "enabled": False})
        routes = build_routes(load_settings())
        self.assertEqual([route.label for route in routes], ["ChatGPT", "Paid"])

    def test_saving_writes_the_entries(self):
        saved = self.save({"type": "deepseek", "token": KEY, "label": "Cheap"})
        self.assertEqual(saved["entries"][0]["label"], "Cheap")
        self.assertEqual(json.loads(settings_path().read_text(encoding="utf-8"))["version"], 2)
        self.assertEqual(settings_path().stat().st_mode & 0o777, 0o600)
