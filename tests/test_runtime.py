# ruff: noqa: SIM117, B023, PLW1510
# pyright: reportOptionalSubscript=false, reportIncompatibleMethodOverride=false,  reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false, reportOperatorIssue=false, reportGeneralTypeIssues=false
import base64
import errno
import hashlib
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from praxis2.migrate import adopt
from praxis2.model import (
    ConcurrencyLimit,
    CredentialsUnavailable,
    InsufficientBalance,
    Model,
    ModelError,
    ModelTransportError,
    context_parts,
    usage_record,
)
from praxis2.processes import Processes, child_environment, create_command_scratch
from praxis2.routed_model import RoutedModel, RoutesWaiting
from praxis2.routing import Router
from praxis2 import runtime as runtime_module
from praxis2.runtime import Agent, Harness, row
from praxis2.server import Handler, Server
from praxis2.builtin_tools import ToolError, WorkspaceTools, declare_function
from praxis2.trajectory import Trajectory
from praxis2.work_store import WorkStore


def call(call_id, tool_name, **kwargs):
    return {"id": call_id, "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps(kwargs)}}


class ScriptedModel:
    model = "script"
    mode = "strip"
    window = 100_000

    def __init__(self, expected):
        self.expected = iter(expected)
        self.messages = []
        self.short_retries = []
        self.tool_names = []

    def complete(self, messages, tools, *, short_retry=False):
        self.messages.append(messages)
        self.short_retries.append(short_retry)
        self.tool_names.append({tool["function"]["name"] for tool in tools})
        answer = next(self.expected)
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        return answer, {"prompt_tokens": 100}


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        # Temporary Git repositories use their own config. On Windows, restoring an inherited empty
        # config value between tests can remove its environment entry while leaving its count set.
        self.settings = patch.dict("os.environ", {"PRAXIS2_WAKE_HIGH_DELAY_S": "0", "PRAXIS2_WAKE_LOW_DELAY_S": "60",
                                                "PRAXIS2_MODEL_RETRY_DELAY_S": ".01", "GIT_CONFIG_COUNT": "0"})
        self.settings.start()
        self.addCleanup(self.settings.stop)

    def harness(self, *responses, hold=False):
        engine = Harness(self.folder.name, ScriptedModel(responses), hold=hold)
        self.addCleanup(engine.close)
        return engine

    def test_dormant_dependency_receipt_once_per_external_checkpoint(self):
        from praxis2.work import WorkState
        engine = self.harness(hold=True)
        parent = engine.agents["/"]
        states = {"/": {"waiting_for": [], "status_reason": "dependency"}}
        with engine.changed:
            for path in ("/", "/first", "/second"):
                engine.work.states[path] = WorkState(tasks=[{"id": 1, "time": 1.0}])
                if path != "/":
                    states["/"]["waiting_for"].append({"kind": "agent", "path": path})
                    states[path] = {"status_reason": "timer"}
            parent.summary_version = 2
            entries = [row("user", "Observation", kind="supervisor_note"),
                       row("_meta", "", kind="usage", usage={"compacted": True, "follow": False})]
            for i, entry in enumerate(entries):
                parent.index_row(i, entry)
            self.assertEqual(engine.dormant_dependencies(parent, states), ["first", "second"])
            states["/second"]["status_reason"] = "executing"
            self.assertFalse(engine.dormant_dependencies(parent, states))
            states["/second"]["status_reason"] = "dependency"
            task = engine.work.states["/second"].tasks[0]
            task["time"] = time.time() + 1
            self.assertFalse(engine.dormant_dependencies(parent, states))
            task["time"] = 1
            with patch.object(engine, "agent_states", return_value=states):
                engine.schedule_unsourced_work()
                self.assertEqual(parent.rows[-1]["kind"], "dependency_receipt")
                self.assertIn("first, second", parent.rows[-1]["content"])
                self.assertIsNotNone(parent.wake_at)
            parent.index_row(3, entries[1])
            self.assertFalse(engine.dormant_dependencies(parent, states))
            engine.work.states.clear()

    def test_open_assignment_wakes_on_restart_with_a_verified_larger_context_window(self):
        root = self.folder.name
        with closing(Harness(root, Model(window=10_000))) as first:
            first.user_input("/", "Continue the existing assignment.", track_task=True)
            self.wait_for(lambda: first.agents["/"].context_blocked)
            task_id = first.work.states["/"].tasks[0]["id"]

        for window, should_wake in ((10_000, False), (11_000, False), (200_000, True)):
            with self.subTest(window=window), closing(Harness(root, Model(window=window), hold=True)) as reopened:
                agent = reopened.agents["/"]
                self.assertEqual(reopened.work.states["/"].tasks[0]["id"], task_id)
                self.assertEqual(agent.wake_at is not None, should_wake)
                self.assertEqual(agent.context_blocked, not should_wake)

    def test_legacy_tool_heavy_preflight_recovers_once(self):
        root = self.folder.name
        with closing(Harness(root, Model(window=65536), hold=True)) as first:
            first.user_input("/", "Keep going.", track_task=True)
            error = row("_meta", "Tokenized prompt 90,413 plus 8,192 output exceeds the configured "
                        "65,536-token window. No model request was sent.", kind="error", paused=True,
                        context_blocked=True, usage={"context_parts": {"tool_specs": 2, "tool": 88000}})
            with first.changed:
                first.append(first.agents["/"], [error])
        with closing(Harness(root, Model(window=65536), hold=True)) as second:
            agent = second.agents["/"]
            self.assertEqual(agent.forced, "capacity_compact")
            self.assertIsNotNone(agent.wake_at)
            with second.changed:
                second.append(agent, [{**error, "capacity_projection": 1}])
        with closing(Harness(root, Model(window=65536), hold=True)) as third:
            self.assertTrue(third.agents["/"].context_blocked)
            self.assertIsNone(third.agents["/"].wake_at)

    def test_capacity_projection_preserves_receipt_pairs_and_source_rows(self):
        messages = [row("user", "Keep the assignment."),
                    row("assistant", "", tool_calls=[call("old", "write", content="x" * 10000)]),
                    row("tool", "error: " + "y" * 10000 + " end", tool_call_id="old"),
                    row("assistant", "", tool_calls=[call("new", "read", file="result")]),
                    row("tool", "latest" * 60, tool_call_id="new")]
        original = json.dumps(messages)
        self.assertIs(Harness.capacity_tool_projection(messages, 65536), messages)
        small = Harness.capacity_tool_projection(messages, 8192)
        self.assertEqual(json.dumps(messages), original)
        self.assertEqual(small[0], messages[0])
        self.assertEqual(small[-2:], messages[-2:])
        self.assertEqual(small[1]["tool_calls"][0]["id"], small[2]["tool_call_id"])
        self.assertIn("arguments_excerpt", json.loads(small[1]["tool_calls"][0]["function"]["arguments"]))
        self.assertTrue(small[2]["content"].startswith("error: "))
        self.assertTrue(small[2]["content"].endswith(" end"))
        self.assertLess(len(json.dumps(small)), 2000)

    def test_file_submit_is_reviewed_in_a_new_generation_before_execution(self):
        def approve():
            self.assertFalse((Path(self.folder.name) / "result.txt").exists())
            review = str(engine.model.messages[-1])
            self.assertIn("Pending Ops", review)
            self.assertIn("result.txt", review)
            self.assertNotIn("private draft", review)
            return {"role": "assistant", "content": "", "tool_calls": [
                call("approve", "submit", ops=[{"op": "agree"}])]}

        proposal = {"role": "assistant", "content": "private draft", "tool_calls": [
            call("propose", "submit", compact="Write the requested result file.",
                 ops=[{"op": "write", "file": "result.txt", "text": "verified"}])]}
        with patch.dict(os.environ, {"PRAXIS2_SUBMIT_FILE_OPS": "1"}):
            engine = self.harness(proposal, approve, {"role": "assistant", "content": "Done."})
        engine.user_input("/", "Create the result file.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertEqual((Path(self.folder.name) / "result.txt").read_text(), "verified")
        self.assertNotIn("write", engine.model.tool_names[0])

    def test_context_overflow_can_checkpoint_once_without_tools(self):
        blocked = ModelError("Local context preflight rejected the request.",
                             code="context_blocked", overflow=True)
        engine = self.harness(blocked, blocked, {"role": "assistant", "content": "Verified evidence to keep."}, blocked)
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.attach_subtrees([root.directory / "child"], root)
            child = engine.agents["/child"]
            engine.compact(child, "Detailed child checkpoint.", engine.snapshot(child))
            version = child.summary_version
            engine.compact(root, "Keep the owner's prior decision.", engine.snapshot(root))
            image = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
            attachment = [{"type": "image_url", "image_url": {"url": image}}]
            engine.user_input("/", "Keep working on the existing result.", track_task=True)
            engine.append(root, [row("user", attachment, kind="tool_image")])
        self.wait_for(lambda: root.context_blocked)
        self.assertEqual(len(engine.model.messages), 4)
        self.assertTrue(engine.model.tool_names[0])
        self.assertEqual(engine.model.tool_names[1], set())
        self.assertEqual(engine.model.tool_names[2], set())
        self.assertTrue(engine.model.tool_names[3])
        self.assertIn("Keep working on the existing result.", str(engine.model.messages[1]))
        self.assertIn("Detailed child checkpoint.", str(engine.model.messages[0]))
        self.assertIn(image, str(engine.model.messages[1]))
        retry = str(engine.model.messages[2])
        self.assertNotIn("Detailed child checkpoint.", retry)
        self.assertIn(f'"child" {version}', retry)
        self.assertIn("Keep the owner", retry)
        self.assertIn(image, str(engine.model.messages[0]))
        self.assertNotIn(image, retry)
        self.assertIn("reopen it afterward", retry)
        self.assertEqual(next(entry["content"] for entry in root.rows if entry.get("kind") == "tool_image"), attachment)
        self.assertEqual(WorkspaceTools(engine, root).history(agent_path="child", checkpoint_version=version),
                         "Detailed child checkpoint.")
        self.assertIn("Verified evidence to keep.", str(engine.model.messages[3]))
        self.assertEqual(len(engine.work.states["/"].tasks), 1)
        errors = [row for row in root.rows if row.get("kind") == "error"]
        self.assertEqual(errors[0]["retry_checkpoint"], "capacity_compact")
        self.assertNotIn("retry_checkpoint", errors[-1])
        project = engine.wait_for_changes(None, 0)["projects"]["."]
        receipt = root.rows[project["capacity_checkpoint_row"]]
        self.assertEqual((receipt["role"], receipt["checkpoint"]), ("compact", "capacity_compact"))

    def test_image_preflight_can_retry_with_the_image_and_no_tools(self):
        blocked = ModelError("Local context preflight rejected the request.",
                             code="context_blocked", overflow=True)
        engine = self.harness(blocked, {"role": "assistant", "content": "The shape has a visible gap."},
                              {"role": "assistant", "content": "The observation is recorded."})
        root = engine.agents["/"]
        image = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
        with engine.changed:
            engine.user_input("/", "Look at this shape.")
            engine.append(root, [row("user", [{"type": "image_url", "image_url": {"url": image}}],
                                     kind="tool_image"),
                                 row("user", "The evidence probe exited.", kind="process")])
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertEqual(len(engine.model.messages), 3)
        self.assertTrue(engine.model.tool_names[0])
        self.assertEqual(engine.model.tool_names[1], set())
        self.assertIn(image, str(engine.model.messages[1]))
        self.assertIn("what you can actually see", str(engine.model.messages[1]))
        self.assertTrue(engine.model.tool_names[2])
        self.assertNotIn(image, str(engine.model.messages[2]))
        self.assertIn("The shape has a visible gap.", str(engine.model.messages[2]))
        self.assertTrue(any((entry.get("usage") or {}).get("checkpoint_kept_image") for entry in root.rows))

    def test_context_overflow_checkpoint_survives_restart(self):
        blocked = ModelError("Local context preflight rejected the request.",
                             code="context_blocked", overflow=True)
        engine = self.harness(blocked)
        schedule = engine.schedule

        def defer_capacity_checkpoint(agent, delay, **options):
            schedule(agent, 600 if agent.forced == "capacity_compact" else delay, **options)

        with patch.object(engine, "schedule", side_effect=defer_capacity_checkpoint):
            engine.user_input("/", "Keep the original responsibility.", track_task=True)
            root = engine.agents["/"]
            self.wait_for(lambda: any(r.get("retry_checkpoint") == "capacity_compact" for r in root.rows))
            task = engine.work.states["/"].tasks[0]["id"]
            engine.close()

        resumed = self.harness({"role": "assistant", "content": "Saved after restart."}, blocked)
        root = resumed.agents["/"]
        self.wait_for(lambda: root.context_blocked)
        self.assertEqual(resumed.model.tool_names[0], set())
        self.assertIn("Keep the original responsibility.", str(resumed.model.messages[0]))
        self.assertEqual(root.summary, "Saved after restart.")
        self.assertEqual([t["id"] for t in resumed.work.states["/"].tasks], [task])
        recovery = resumed.wait_for_changes(None, 0)
        self.assertEqual(recovery["projects"]["."]["capacity_checkpoint_row"], root.summary_version - 1)
        resumed.close()
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as reopened:
            self.assertFalse(reopened.wait_for_changes(recovery["cursor"], 0)["changed"])

    def test_explicit_input_budget_forces_checkpoint_before_reserved_output(self):
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [call("inspect", "tree")]},
            {"role": "assistant", "content": "Saved the probe and its failing baseline."},
            {"role": "assistant", "content": "Done."},
        )
        engine.model.window = 65_536
        original_complete = engine.model.complete
        tokens = iter([54_511, 50_000, 12_000])

        def complete(*args, **kwargs):
            reply, usage = original_complete(*args, **kwargs)
            return reply, {**usage, "prompt_tokens": next(tokens), "context_input_budget": 57_344}

        with patch.object(engine.model, "complete", side_effect=complete):
            engine.user_input("/", "Check why the probe failed.")
            self.assertTrue(engine.wait_for_idle(8)["idle"])

        rows = engine.agents["/"].rows
        self.assertTrue(any(row.get("kind") == "context_extreme" for row in rows))
        self.assertEqual(engine.model.tool_names[1], set())
        self.assertIn("Saved the probe and its failing baseline.", engine.model.messages[2][1]["content"])

    def test_large_window_gets_one_focused_notice_before_ratio_threshold(self):
        def tool_reply(identifier):
            return {"role": "assistant", "content": "", "tool_calls": [call(identifier, "tree")]}

        engine = self.harness(tool_reply("first"), tool_reply("second"), {"role": "assistant", "content": "Done."})
        engine.model.window = 922_000
        engine.focused_tokens = 64_000
        original_complete = engine.model.complete

        def complete(*args, **kwargs):
            reply, usage = original_complete(*args, **kwargs)
            return reply, {**usage, "prompt_tokens": 90_000}

        with patch.object(engine.model, "complete", side_effect=complete):
            engine.user_input("/", "Inspect the workspace.")
            self.assertTrue(engine.wait_for_idle(8)["idle"])
        rows = engine.agents["/"].rows
        self.assertEqual(sum(row.get("kind") == "context_focused" for row in rows), 1)
        self.assertFalse(any(row.get("kind") in {"context_economic", "context_degrade"} for row in rows))

    def test_large_window_gets_one_economic_notice_after_the_focused_notice(self):
        calls = [{"role": "assistant", "content": "", "tool_calls": [call(str(i), "tree")]}
                 for i in range(3)]
        tokens = iter([90_000, 192_000, 218_000, 218_000])
        engine = self.harness(*calls, {"role": "assistant", "content": "Done."})
        engine.model.window = 922_000
        engine.focused_tokens = 64_000
        engine.economic_tokens = 192_000
        original_complete = engine.model.complete

        def complete(*args, **kwargs):
            reply, usage = original_complete(*args, **kwargs)
            return reply, {**usage, "prompt_tokens": next(tokens)}

        with patch.object(engine.model, "complete", side_effect=complete):
            engine.user_input("/", "Inspect the workspace.")
            self.assertTrue(engine.wait_for_idle(8)["idle"])
        rows = engine.agents["/"].rows
        notice_kinds = {"context_focused", "context_economic", "context_degrade", "context_extreme"}
        self.assertEqual([row["kind"] for row in rows if row.get("kind") in notice_kinds],
                         ["context_focused", "context_economic"])
        self.assertFalse(any(row.get("usage", {}).get("compacted") for row in rows))

    def test_read_blocks_configured_provider_files_outside_the_workspace(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        protected = {
            "PRAXIS2_CHATGPT_AUTH_FILE": directory / "sign-in.json",
            "PRAXIS2_PI_AUTH_FILE": directory / "pi-accounts.json",
            "PRAXIS2_AUTH_FILE": directory / "deepseek-account.json",
        }
        files = [*protected.values(), directory / "workbench.json", directory / "chatgpt-secondary.json"]
        for file in [*files, directory / "readable.txt"]:
            file.write_text("fixture", encoding="utf-8")
        with patch.dict(os.environ, {key: str(value) for key, value in protected.items()}):
            engine = self.harness(hold=True)
            tools = WorkspaceTools(engine, engine.agents["/"])
            for file in files:
                with self.subTest(file=file.name), self.assertRaisesRegex(ToolError, "Credential files"):
                    tools.read(str(file))
            self.assertIn("fixture", tools.read(str(directory / "readable.txt")))

    def test_economic_context_notice_identifies_large_notes_without_repeating_them(self):
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [call("first", "tree")]},
            {"role": "assistant", "content": "", "tool_calls": [call("second", "tree")]},
            {"role": "assistant", "content": "Verified."},
        )
        engine.model.window = 180
        root = engine.agents["/"]
        with engine.changed:
            for index in range(5):
                engine.work.memory(root, f"note-{index}", "x" * 8_000, 0, 0, "")
        engine.user_input("/", "Finish the verification.")
        self.assertTrue(engine.wait_for_idle(8)["idle"])
        warnings = [row["content"] for row in root.rows if row.get("kind") == "context_economic"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Your private notes hold 40,000 characters", warnings[0])
        self.assertNotIn("x" * 100, warnings[0])

    def test_compact_indexes_old_private_notes_and_keeps_active_reminders_after_restart(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        notes = [f"evidence from draft {index}:".ljust(8_000, str(index)) for index in range(5)]
        for index, text in enumerate(notes):
            tools.memory(f"draft-{index}", text)
        tools.memory("reminder", "Check the active result.", timer_period_s=3600)
        tools.compact("Check the last result first.")
        projection = engine.messages(root)[1]["content"]
        self.assertIn('history(note_name="draft-0")', projection)
        self.assertNotIn(notes[0], projection)
        for text in notes[1:]:
            self.assertIn(text, projection)
        self.assertIn("Check the active result.", projection)
        self.assertEqual(tools.history(note_name="draft-0"), notes[0])
        with self.assertRaisesRegex(ToolError, "without other filters"):
            tools.history(note_name="draft-0", agent_path=".")

        engine.close()
        resumed = self.harness(hold=True)
        root = resumed.agents["/"]
        tools = WorkspaceTools(resumed, root)
        self.assertEqual(resumed.messages(root)[1]["content"], projection)
        self.assertEqual(tools.history(note_name="draft-0"), notes[0])
        with resumed.changed:
            (root.directory / "child").mkdir()
            resumed.attach_subtrees([root.directory / "child"], root)
        child = resumed.agents["/child"]
        with self.assertRaisesRegex(ToolError, "No active private note"):
            WorkspaceTools(resumed, child).history(note_name="draft-0")

    def test_zero_note_budget_indexes_even_short_notes_on_recovery(self):
        with patch.dict("os.environ", {"PRAXIS2_MEMORY_NOTE_INLINE_CHARS": "0"}):
            engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        tools.memory("evidence", "Short evidence worth retaining.")
        tools.memory("reminder", "Check the active result.", timer_period_s=3600)
        engine.operator_compact("/", "Resume from the latest evidence.")
        projection = engine.messages(root)[1]["content"]
        self.assertIn('history(note_name="evidence")', projection)
        self.assertNotIn("Short evidence worth retaining.", projection)
        self.assertIn("Check the active result.", projection)

        engine.close()
        resumed = self.harness(hold=True)
        root = resumed.agents["/"]
        self.assertEqual(resumed.messages(root)[1]["content"], projection)
        self.assertEqual(WorkspaceTools(resumed, root).history(note_name="evidence"),
                         "Short evidence worth retaining.")

    def test_transport_errors_recover_without_operator_or_reexecuting_tools(self):
        requests = [
            {"role": "assistant", "content": "", "tool_calls": [call("tree", "tree")]},
            *(ModelTransportError("TLS EOF") for _ in range(6)),
            {"role": "assistant", "content": "Verified."},
            {"role": "assistant", "content": "Saved the result."},
        ]
        engine = self.harness(*requests)
        root = engine.agents["/"]
        engine.user_input("/", "Verify the workspace.", track_task=True)
        self.assertTrue(engine.wait_for_idle(8)["idle"])
        failures = [r for r in root.rows if r.get("kind") == "error"]
        self.assertEqual([r["transport_faults"] for r in failures], list(range(1, 7)))
        self.assertTrue(all(r["faults"] == 0 and not r["paused"] for r in failures))
        self.assertEqual(sum(r.get("tool_call_id") == "tree" for r in root.rows), 1)
        self.assertEqual(root.summary, "Saved the result.")
        self.assertEqual(root.transport_faults, 0)

    def test_new_input_and_restart_preserve_transport_cooldown(self):
        directory = self.folder.name
        model = ScriptedModel([ModelTransportError("TLS EOF")])
        with closing(Harness(directory, model)) as engine:
            engine.retry_delay = 30
            root = engine.agents["/"]
            engine.user_input("/", "Check the baseline.")
            self.wait_for(lambda: root.transport_faults == 1 and not root.active)
            deadline = root.transport_retry_at
            engine.user_input("/", "Check the control too.", track_task=True)
            self.assertGreaterEqual(root.wake_at, deadline)
            self.assertEqual(len(model.messages), 1)

        recovered = ScriptedModel([{"role": "assistant", "content": "Checked both."},
                                   {"role": "assistant", "content": "Saved both."}])
        with closing(Harness(directory, recovered)) as engine:
            with engine.changed:
                root = engine.agents["/"]
                self.assertEqual(root.transport_faults, 1)
                self.assertGreater(root.wake_at - time.monotonic(), 15)
                self.assertEqual(recovered.messages, [])
                root.transport_retry_at = time.monotonic()
                engine.changed.notify_all()
            self.assertTrue(engine.wait_for_idle(5)["idle"])
            initial = self.harness_message(engine, 0)
            for text in ("Check the baseline.", "Check the control too."):
                self.assertEqual(initial.count(text), 1)

    def test_route_wait_polls_without_repeating_receipts_or_losing_attempts(self):
        waits = [RoutesWaiting(time.time(), []) for _ in range(3)]
        attempt = {"route": "fallback", "status": 429}
        engine = self.harness(*waits, RoutesWaiting(time.time(), [attempt]),
                              RoutesWaiting(time.time(), []),
                              {"role": "assistant", "content": "Verified."})
        engine.user_input("/", "Check the workspace.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        errors = [entry for entry in engine.agents["/"].rows if entry.get("kind") == "error"]
        self.assertEqual([entry.get("route_wait") for entry in errors], [True, None, True])
        self.assertEqual(errors[1]["usage"]["route_attempts"], [attempt])
        self.assertEqual(len(engine.model.messages), 6)

    def test_route_wait_records_a_changed_reason_without_a_new_deadline(self):
        now = time.time()
        waits = [
            RoutesWaiting(now, [], state="cooling", detail="Connection timed out", entry="local"),
            RoutesWaiting(now, [], state="cooling", detail="Connection timed out", entry="local"),
            RoutesWaiting(now, [], state="cooling", detail="Token counter unavailable", entry="remote"),
            RoutesWaiting(now, [], state="cooling", detail="Token counter unavailable", entry="remote"),
        ]
        engine = self.harness(*waits, {"role": "assistant", "content": "Verified."})
        engine.user_input("/", "Check the workspace.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        errors = [entry for entry in engine.agents["/"].rows if entry.get("route_wait")]
        self.assertEqual(
            [(entry["route_wait_entry"], entry["route_wait_detail"]) for entry in errors],
            [("local", "Connection timed out"), ("remote", "Token counter unavailable")],
        )

    def test_workbench_login_rechecks_routed_work_before_its_retry_deadline(self):
        from praxis2.routing import Route

        directory = Path(self.folder.name)
        credential = directory / "chatgpt.json"
        provider = ScriptedModel([{"role": "assistant", "content": "Resumed."}])
        router = Router(directory / "routes.json", [Route("plan", provider)])
        router.cooldown("plan", time.time() + 3600, state="auth_failed")
        with patch.dict(os.environ, {"PRAXIS2_CHATGPT_AUTH_FILE": str(credential)}):
            with closing(Harness(directory, RoutedModel(router))) as engine, Server(("127.0.0.1", 0), engine) as server:
                serving = threading.Thread(target=server.serve_forever, daemon=True)
                serving.start()
                root = engine.agents["/"]
                try:
                    engine.user_input("/", "Continue the pending work.")
                    self.wait_for(lambda: root.capacity_wait is not None and not root.active)
                    self.assertEqual(provider.messages, [])
                    self.assertGreater(root.wake_at, time.monotonic() + 30)
                    with patch("praxis2.chatgpt_auth.login",
                               side_effect=lambda **_: credential.write_text("{}", encoding="utf-8")):
                        request = Request(f"http://127.0.0.1:{server.server_port}/api/chatgpt-login",
                                          data=b'{"entry":"main"}', headers={"Content-Type": "application/json"})
                        with urlopen(request, timeout=3):
                            pass
                        self.assertTrue(engine.wait_for_idle(5)["idle"])
                    self.assertEqual(server.login_status, "connected")
                    self.assertEqual(len(provider.messages), 1)
                    self.assertIsNone(root.capacity_wait)
                finally:
                    server.shutdown()
                    serving.join(timeout=5)

    def test_waiting_agent_resumes_when_the_provider_probe_succeeds(self):
        from praxis2.routing import Route, Router

        started = threading.Event()
        release = threading.Event()

        def probe():
            started.set()
            release.wait(8)
            return {"role": "assistant", "content": "Probe succeeded."}

        directory = Path(self.folder.name)
        provider = ScriptedModel([probe, {"role": "assistant", "content": "Child resumed."}])
        router = Router(directory / "routes.json", [Route("plan", provider)])
        with closing(Harness(directory, RoutedModel(router))) as engine:
            try:
                root = engine.agents["/"]
                (directory / "child").mkdir()
                with engine.changed:
                    engine.compact(root, "Check the provider and let the child continue.", engine.snapshot(root))
                engine.user_input("/", "Check the provider.")
                self.assertTrue(started.wait(5))
                engine.ring(root, "/child", note="Continue after the provider is available.")
                child = engine.agents["/child"]
                with engine.changed:
                    self.assertTrue(engine.changed.wait_for(
                        lambda: child.capacity_wait is not None and not child.active, 5))
                    self.assertGreater(child.wake_at, time.monotonic() + 20)
                    self.assertEqual(len(provider.messages), 1)
                release.set()
                self.assertTrue(engine.wait_for_idle(4)["idle"])
                self.assertEqual(len(provider.messages), 2)
                self.assertIsNone(child.capacity_wait)
            finally:
                release.set()

    def test_cooling_route_recheck_does_not_rebuild_input(self):
        from praxis2.routed_model import RoutedModel
        from praxis2.routing import Route, Router

        now = time.time()
        provider = ScriptedModel([{"role": "assistant", "content": "Recovered."}])
        router = Router(Path(self.folder.name) / "routes.json", [Route("plan", provider)], clock=lambda: now)
        router.cooldown("plan", now + 25)
        model = RoutedModel(router)
        with closing(Harness(self.folder.name, model)) as engine:
            with engine.changed, patch.object(engine, "messages", wraps=engine.messages) as projection:
                root = engine.agents["/"]
                engine.user_input("/", "Continue the pending work.")
                self.assertTrue(engine.changed.wait_for(
                    lambda: len(root.rows) > 0 and root.rows[-1].get("route_wait"), 5))
                self.assertEqual(projection.call_count, 1)
                self.assertEqual(provider.messages, [])
                root.transport_retry_at = 0
                engine.run_turn(root)
                self.assertEqual(projection.call_count, 1)
                self.assertEqual(provider.messages, [])
                self.assertEqual(sum(bool(row.get("route_wait")) for row in root.rows), 1)
                engine.append(root, [row("_meta", "", kind="scheduled_wait")])
                root.transport_retry_at = 0
                engine.run_turn(root)
                self.assertEqual(projection.call_count, 1)
                self.assertEqual(provider.messages, [])
                self.assertEqual(sum(bool(row.get("route_wait")) for row in root.rows), 1)
                now += 30
                root.transport_retry_at = 0
                engine.changed.notify_all()
                self.assertTrue(engine.changed.wait_for(lambda: len(provider.messages) == 1, 5))
                self.assertEqual(projection.call_count, 2)
                self.assertEqual(sum("Continue the pending work." in (m.get("content") or "")
                                     for m in provider.messages[0]), 1)

    def test_a_cooled_route_recheck_does_not_rebuild_input(self):
        from praxis2.routed_model import RoutedModel
        from praxis2.routing import Route, Router

        offset = [0.0]
        provider = ScriptedModel([
            ModelError("Account limit", status=429, account_limited=True),
            {"role": "assistant", "content": "Recovered."},
        ])
        router = Router(Path(self.folder.name) / "routes.json", [Route("plan", provider)],
                        clock=lambda: time.time() + offset[0])
        model = RoutedModel(router)
        with closing(Harness(self.folder.name, model)) as engine:
            with engine.changed, patch.object(engine, "messages", wraps=engine.messages) as projection:
                root = engine.agents["/"]
                engine.user_input("/", "Continue the pending work.")
                self.assertTrue(engine.changed.wait_for(lambda: root.capacity_wait is not None, 5))
                failure = root.rows[root.last_turn_row]
                self.assertEqual(failure["usage"]["route_attempts"][0]["status"], 429)
                self.assertEqual(failure["route_wait_state"], "cooling")
                self.assertEqual(projection.call_count, 1)
                root.transport_retry_at = 0
                engine.run_turn(root)
                self.assertEqual(len(provider.messages), 1)
                self.assertEqual(projection.call_count, 1)
            offset[0] = 400
            with engine.changed:
                root.transport_retry_at = 0
                engine.schedule(root, 0)
            self.assertTrue(engine.wait_for_idle(5)["idle"])
            self.assertEqual(len(provider.messages), 2)
            self.assertEqual(sum("Continue the pending work." in (m.get("content") or "")
                                 for m in provider.messages[1]), 1)

    def test_paid_hour_limit_holds_metered_routes_and_resumes_from_history(self):
        from decimal import Decimal

        from praxis2.routed_model import RoutedModel
        from praxis2.routing import Route, Router

        folder = Path(self.folder.name)
        now = time.time_ns() // 1_000_000
        expiry = (now + 60_000) / 1000
        paid = ScriptedModel([{"role": "assistant", "content": "Metered route recovered."}])
        paid.official = True
        subscription = ScriptedModel([{"role": "assistant", "content": "Subscription still works."}])
        routes = [Route("subscription", subscription), Route("metered", paid)]

        def model():
            return RoutedModel(Router(folder / "routes.json", routes, clock=lambda: now / 1000))

        with patch("praxis2.runtime.time.time_ns", side_effect=lambda: now * 1_000_000):
            first = model()
            with closing(Harness(folder, first, hold=True, paid_hour_cny=Decimal(1))) as engine:
                root = engine.agents["/"]
                with engine.changed:
                    for earlier, cost in ((3_540_000, 450_000_000), (1_800_000, 650_000_000)):
                        when = datetime.fromtimestamp((now - earlier) / 1000, UTC).isoformat()
                        engine.append(root, [row("tool", "", time=when, billing_nano={"search": cost})])
                state = first.status()
                self.assertEqual(state["next_route"], "subscription")
                limit = next(route for route in state["routes"] if route["label"] == "metered")
                self.assertEqual(limit["spending_hold_until"], expiry)
                self.assertFalse(limit["eligible"])
                result, _ = first.complete([], [])
                self.assertEqual(result["content"], "Subscription still works.")
                first.router.set_manual("/", "metered")
                self.assertIsNone(first.status()["next_route"])
                self.assertEqual(first.recheck_wait("/").available_at, expiry)
                with self.assertRaises(RoutesWaiting):
                    first.complete([], [])
                self.assertEqual(paid.messages, [])

            recovered = model()
            with closing(Harness(folder, recovered, hold=True, paid_hour_cny=Decimal(1))):
                self.assertEqual(recovered.recheck_wait("/").available_at, expiry)
                now += 60_001
                self.assertEqual(recovered.status()["next_route"], "metered")
                self.assertIsNone(recovered.recheck_wait("/"))
                result, _ = recovered.complete([], [])
                self.assertEqual(result["content"], "Metered route recovered.")
                self.assertEqual(len(paid.messages), 1)

    def test_hold_keeps_an_assignment_waiting_until_normal_restart(self):
        held_model = ScriptedModel([])
        with_hold = Harness(self.folder.name, held_model, hold=True)
        try:
            with_hold.user_input("/", "Keep this assignment queued.", track_task=True)
            root = with_hold.agents["/"]
            self.assertTrue(with_hold.overview()["scheduling_held"])
            self.assertEqual(with_hold.status(root), "pause")
            self.assertFalse(with_hold.wait_for_idle(.05)["idle"])
            self.assertEqual(held_model.messages, [])
        finally:
            with_hold.close()

        resumed = self.harness({"role": "assistant", "content": "Resumed."},
                               {"role": "assistant", "content": "Assignment completed."})
        self.assertTrue(resumed.wait_for_idle(4)["idle"])
        self.assertFalse(resumed.overview()["scheduling_held"])
        self.assertIn("Keep this assignment queued.", str(resumed.model.messages[0]))

    def test_auth_file_defaults_and_expands_home_in_an_override(self):
        home = Path(self.folder.name)
        default = home / ".agents" / "auth.json"
        default.parent.mkdir()
        default.write_text('{"deepseek":{"key":"default-fixture"}}', encoding="utf-8")
        (home / "other.json").write_text('{"deepseek":{"key":"override-fixture"}}', encoding="utf-8")
        settings = {"PRAXIS2_AUTH_FILE": "", "PRAXIS2_MODEL_API_KEY": "",
                    "PRAXIS2_MODEL_BASE_URL": "https://api.deepseek.com"}
        with patch.dict(os.environ, settings), patch("pathlib.Path.home", return_value=home), \
                patch("os.path.expanduser", return_value=str(home)) as expanded:
            self.assertEqual(Model().key(), "default-fixture")
            expanded.assert_not_called()
            os.environ["PRAXIS2_AUTH_FILE"] = "~/other.json"
            self.assertEqual(Model().key(), "override-fixture")
            self.assertIn("~", expanded.call_args.args[0])

    def test_missing_credentials_waits_and_resumes_existing_work(self):
        for case in ("live", "legacy", "legacy-updated"):
            with self.subTest(case=case):
                legacy = case != "live"
                updated = case == "legacy-updated"
                root = Path(self.folder.name) / case
                root.mkdir()
                auth = root / "auth.json"
                settings = {"PRAXIS2_AUTH_FILE": str(auth), "PRAXIS2_MODEL_API_KEY": "",
                            "PRAXIS2_MODEL_BASE_URL": "https://api.deepseek.com"}
                with patch.dict(os.environ, settings), patch("praxis2.runtime.CREDENTIALS_RECHECK_S", .03):
                    if legacy:
                        previous = Harness(root, ScriptedModel([]), hold=True)
                        try:
                            previous.user_input("/", "Review the original task.", track_task=True)
                            with previous.changed:
                                agent = previous.agents["/"]
                                previous.append(agent, [row("_meta", "No DeepSeek key found in Pi auth.json.",
                                                            kind="error", paused=True, faults=1,
                                                            input_through=len(agent.rows))])
                            if updated:
                                previous.user_input("/", "Include the late clarification.", track_task=True)
                        finally:
                            previous.close()
                    model = ScriptedModel([{"role": "assistant", "content": "Reviewed."},
                                          {"role": "assistant", "content": "The original task is complete."}])
                    model.key = Model().key
                    respond = model.complete

                    def authorized_response(messages, tools, **kwargs):
                        model.key()
                        return respond(messages, tools, **kwargs)

                    with patch.object(model, "complete", side_effect=authorized_response):
                        engine = Harness(root, model)
                        try:
                            agent = engine.agents["/"]
                            if not legacy:
                                engine.user_input("/", "Review the original task.", track_task=True)
                            self.wait_for(lambda: engine.hold_reason == "credentials_unavailable" and not agent.active)
                            self.assertEqual(engine.status(agent), "run")
                            self.assertFalse(agent.paused)
                            self.assertEqual(model.messages, [])
                            self.assertEqual(sum(r.get("kind") == "error" for r in agent.rows), 1)
                            auth.write_text('{"deepseek":{"key":"fixture-only"}}', encoding="utf-8")
                            self.assertTrue(engine.wait_for_idle(6)["idle"])
                            self.assertIsNone(engine.hold_reason)
                            self.assertEqual(agent.summary, "The original task is complete.")
                            self.assertEqual(sum(r.get("kind") == "input" for r in agent.rows), 2 if updated else 1)
                            self.assertIn("Review the original task.", str(model.messages[0]))
                            if updated:
                                self.assertEqual(str(model.messages[0]).count("Include the late clarification."), 1)
                        finally:
                            engine.close()

    def test_router_only_waits_for_entries_after_replaying_a_legacy_credentials_hold(self):
        directory = Path(self.folder.name)
        with closing(Harness(directory, ScriptedModel([]), hold=True)) as previous:
            previous.user_input("/", "Review the original task.", track_task=True)
            with previous.changed:
                root = previous.agents["/"]
                previous.append(root, [row("_meta", "No DeepSeek key found in Pi auth.json.",
                                           kind="error", paused=True, faults=1,
                                           input_through=len(root.rows))])

        model = RoutedModel(Router(directory / "routing.json", []))
        with closing(Harness(directory, model)) as engine:
            self.wait_for(lambda: engine.agents["/"].capacity_wait is not None)
            self.assertTrue(engine.scheduler.is_alive())
            self.assertIsNone(engine.credentials_hold)

    def test_checking_for_restored_credentials_does_not_block_new_input(self):
        checking, finish = threading.Event(), threading.Event()
        engine = self.harness(CredentialsUnavailable("Fixture key missing"),
                              {"role": "assistant", "content": "Both requirements verified."},
                              {"role": "assistant", "content": "Keep both verified results."})

        def read_key():
            checking.set()
            if not finish.wait(5):
                raise AssertionError("Credential test read was not released")
            return "fixture-only"

        engine.model.key = read_key
        root = engine.agents["/"]
        engine.user_input("/", "Verify the original requirement.", track_task=True)
        with ThreadPoolExecutor(max_workers=1) as inputs:
            try:
                self.assertTrue(checking.wait(4))
                late = inputs.submit(engine.user_input, "/", "Also check the amended requirement.", track_task=True)
                self.assertEqual(late.result(timeout=1), "recorded")
                self.assertTrue(any(entry["content"] == "Also check the amended requirement." for entry in root.rows))
                self.assertEqual(engine.hold_reason, "credentials_unavailable")
            finally:
                finish.set()
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertEqual(root.summary, "Keep both verified results.")
        self.assertEqual(str(engine.model.messages[1]).count("Also check the amended requirement."), 1)

    def test_rejected_deepseek_credentials_wait_for_rotation_without_losing_work(self):
        directory = Path(self.folder.name)
        auth = directory / "auth.json"
        old_key, new_key = "rejected-fixture-key", "accepted-fixture-key"
        auth.write_text(json.dumps({"deepseek": {"key": old_key}}), encoding="utf-8")
        (directory / "child").mkdir()
        settings = {"PRAXIS2_AUTH_FILE": str(auth), "PRAXIS2_MODEL_API_KEY": "",
                    "PRAXIS2_MODEL_BASE_URL": "https://api.deepseek.com"}
        requests = []

        def respond(request, **_):
            authorization = request.get_header("Authorization")
            requests.append(authorization)
            if authorization == f"Bearer {old_key}":
                raise HTTPError(request.full_url, 401, "Unauthorized", {}, BytesIO(old_key.encode()))
            self.assertEqual(authorization, f"Bearer {new_key}")
            return BytesIO(b'{"choices":[{"message":{"content":"Verified."},"finish_reason":"stop"}]}')

        with patch.dict(os.environ, settings), patch("praxis2.model.urlopen", side_effect=respond), \
                patch("praxis2.runtime.CREDENTIALS_RECHECK_S", .05):
            model = Model()
            with patch.object(model, "key", wraps=model.key) as reads, closing(Harness(directory, model)) as engine:
                root = engine.agents["/"]
                engine.user_input("/", "Keep this root assignment.", track_task=True)
                self.wait_for(lambda: engine.hold_reason == "credentials_unavailable" and not root.active)
                engine.dispatch_tasks(root, [{"path": "child", "task": "Keep this child assignment."}],
                                      compact="Resume the original work.", structured=True)
                self.wait_for(lambda: reads.call_count >= 3)
                self.assertEqual(requests, [f"Bearer {old_key}"])
                for member in engine.agents.values():
                    self.assertFalse(member.paused)
                    self.assertEqual(member.faults, 0)
                    self.assertTrue(engine.work.active(member.path))
                auth.write_text(json.dumps({"deepseek": {"key": new_key}}), encoding="utf-8")
                self.assertTrue(engine.wait_for_idle(5)["idle"])
                self.assertIsNone(engine.hold_reason)
                for member in engine.agents.values():
                    self.assertEqual(member.summary, "Verified.")
                    self.assertNotIn(old_key.encode(), member.log_file.read_bytes())
                    self.assertNotIn(new_key.encode(), member.log_file.read_bytes())

    def test_switching_to_chatgpt_resumes_a_deepseek_balance_hold(self):
        directory = self.folder.name
        with closing(Harness(directory, ScriptedModel([]), hold=True)) as previous:
            previous.user_input("/", "Keep the original assignment.", track_task=True)
            root = previous.agents["/"]
            with previous.changed:
                previous.append(root, [row("_meta", "HTTP 402: Insufficient Balance", kind="error",
                                           paused=False, balance_insufficient=True, input_through=0)])

        model = ScriptedModel([{"role": "assistant", "content": "Done."},
                               {"role": "assistant", "content": "Saved."}])
        model.chatgpt = True
        with closing(Harness(directory, model)) as engine:
            self.assertTrue(engine.wait_for_idle(5)["idle"])
            self.assertIsNone(engine.hold_reason)
            self.assertEqual(len(model.messages), 2)
            self.assertEqual(str(model.messages[0]).count("Keep the original assignment."), 1)

    def test_provider_concurrency_rejection_retries_without_blocking_another_agent(self):
        root_started, child_started, release = threading.Event(), threading.Event(), threading.Event()

        def wait_in_root():
            root_started.set()
            self.assertTrue(release.wait(5))
            return {"role": "assistant", "content": "Root work ready."}

        def accept_extra_turn():
            child_started.set()
            return {"role": "assistant", "content": "Child work ready."}

        limit_errors = [ConcurrencyLimit("HTTP 429: concurrency limit of 1", 1) for _ in range(6)]
        with patch.dict(os.environ, {"PRAXIS2_MODEL_RETRY_DELAY_S": ".02"}):
            engine = self.harness(*limit_errors, wait_in_root, accept_extra_turn,
                                  *[{"role": "assistant", "content": "Verified and complete."}] * 6)
        self.addCleanup(release.set)
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        engine.user_input("/", "Check the original goal.", track_task=True)
        self.assertTrue(root_started.wait(5))
        self.assertEqual(root.faults, 0)
        self.assertFalse(root.paused)
        self.assertEqual(sum(r.get("provider_concurrency_limit") == 1 for r in root.rows), 6)
        engine.dispatch_tasks(root, [{"path": "child", "task": "Check the fixture."}], compact="Goal and fixture.")
        self.assertTrue(child_started.wait(4))
        release.set()
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertFalse(any(agent.paused for agent in engine.agents.values()))

    def test_model_distinguishes_a_provider_concurrency_limit_from_other_429s(self):
        model = Model()
        model.official = True
        with patch.object(model, "key", return_value="test-key"):
            for detail, expected in ((("Your current concurrency is 7, which exceeds your concurrency limit of 7 "
                                      "based on your remaining balance."), ConcurrencyLimit),
                                     ("Too many requests per minute.", ModelError)):
                error = HTTPError(model.url, 429, "Too Many Requests", {},
                                  BytesIO(json.dumps({"error": {"message": detail}}).encode()))
                with patch("praxis2.model.urlopen", side_effect=error), self.assertRaises(expected) as raised:
                    model.complete([{"role": "user", "content": "Check the fixture."}], [])
                self.assertIs(type(raised.exception), expected)
                self.assertTrue(raised.exception.retryable)
                if expected is ConcurrencyLimit:
                    self.assertEqual(raised.exception.limit, 7)

    def wait_for(self, predicate, timeout=3):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            if predicate():
                return
            time.sleep(.01)
        self.fail("Timed out waiting for the expected Agent state")

    def test_entry_skill_is_loaded_before_first_reply_and_scoped_to_root(self):
        root_dir = Path(self.folder.name)
        skill_path = root_dir / "SKILL.md"
        skill_text = "---\nname: guided-chat\n---\nOffer a short discussion.\n"
        skill_path.write_bytes(b"\xef\xbb\xbf" + skill_text.replace("\n", "\r\n").encode("utf-8"))
        (root_dir / "child").mkdir()
        model = ScriptedModel([{"role": "assistant", "content": "Welcome."},
                               {"role": "assistant", "content": "Child done."}])
        engine = Harness(root_dir, model, entry_skill="guided-chat")
        self.addCleanup(engine.close)
        skill_path.write_text("Revised after startup.", encoding="utf-8")
        status = engine.workspace_overview(engine.overview(previews=False))
        self.assertEqual(status["entry_skill"], {"name": "guided-chat", "path": str(skill_path.resolve()),
                                                 "sha256": hashlib.sha256(skill_text.encode("utf-8")).hexdigest()})
        root = engine.agents["/"]
        skill_spec = next(tool["function"] for tool in engine.tool_specs(root)
                          if tool["function"]["name"] == "skill")
        self.assertIn("guided-chat: Revised after startup.", skill_spec["description"])
        engine.user_input("/", "Let's talk.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        with engine.changed:
            engine.compact(root, "Delegate the file work.", engine.snapshot(root))
            engine.ring(root, "/child")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertEqual(model.messages[0][0]["content"].splitlines()[0],
                         f"Your working directory is {root_dir.resolve()}.")
        self.assertNotIn("Offer a short discussion.", model.messages[0][0]["content"])
        self.assertEqual(model.messages[0][1]["role"], "user")
        self.assertIn("Revised after startup.", model.messages[0][1]["content"])
        self.assertNotIn("Offer a short discussion.", model.messages[1][0]["content"])
        self.assertIn(engine.prompt, model.messages[1][0]["content"])

    def test_root_entry_skill_preserves_bytes_and_reports_catalog_conflict(self):
        root = Path(self.folder.name).resolve()
        source = root / "SKILL.md"
        catalog = root / ".agents" / "skills" / "entry-conflict" / "SKILL.md"
        catalog.parent.mkdir(parents=True)
        raw = b"\xef\xbb\xbf---\r\nname: entry-conflict\r\n---\r\nRoot instructions.\r\n"
        source.write_bytes(raw)
        catalog.write_bytes(b"Catalog instructions.\n")
        engine = Harness(root, ScriptedModel([]), entry_skill="entry-conflict", entry_skill_root=True, hold=True)
        self.addCleanup(engine.close)
        overview = engine.workspace_overview(engine.overview(previews=False))
        self.assertEqual(overview["entry_skill"], {
            "name": "entry-conflict", "path": str(source), "sha256": hashlib.sha256(raw).hexdigest(),
            "shadowed": [{"path": str(catalog), "sha256": hashlib.sha256(catalog.read_bytes()).hexdigest()}],
        })
        self.assertEqual(engine.entry_skill.split("\n\n", 1)[1].encode(), raw)

    def test_root_entry_skill_starts_with_unreadable_shadow(self):
        root = Path(self.folder.name).resolve()
        crumb = root / ".agents" / "skills" / "local-entry" / "SKILL.md"
        crumb.mkdir(parents=True)
        (root / "SKILL.md").write_text("---\nname: local-entry\n---\nRoot instructions.\n", encoding="utf-8")
        engine = Harness(root, ScriptedModel([]), entry_skill="local-entry", entry_skill_root=True, hold=True)
        self.addCleanup(engine.close)
        self.assertIn("Root instructions.", engine.entry_skill)

    def test_reopen_uses_skill_from_legacy_receipt_until_compact(self):
        folder = Path(self.folder.name)
        (folder / "SKILL.md").write_text("---\nname: guided-chat\n---\nKeep discussion short.\n", encoding="utf-8")
        old = self.harness()
        agent = old.agents["/"]
        old.append(agent, [row("assistant", "", tool_calls=[call("legacy", "skill", name="guided-chat")]),
                           row("tool", WorkspaceTools(old, agent).skill("guided-chat"),
                               name="skill", tool_call_id="legacy")])
        old.close()

        current = self.harness()
        agent = current.agents["/"]
        tools = WorkspaceTools(current, agent)
        repeated = current.invoke(agent, tools, "repeat", "skill", {"name": "guided-chat"})
        self.assertIn("already loaded", repeated)
        current.compact(agent, "Resume the discussion.", current.snapshot(agent))
        fresh = current.invoke(agent, tools, "fresh", "skill", {"name": "guided-chat"})
        self.assertEqual(fresh.loaded_skill, "guided-chat")
        self.assertIn("Keep discussion short.", fresh.text)

    def test_reopen_can_reload_an_old_skill_receipt_that_was_truncated(self):
        folder = Path(self.folder.name)
        (folder / "SKILL.md").write_text("---\nname: sample\n---\nA complete final instruction.\n", encoding="utf-8")
        old = self.harness(hold=True)
        agent = old.agents["/"]
        old.append(agent, [row("assistant", "", tool_calls=[call("clipped", "skill", name="sample")]),
                           row("tool", f"Loaded skill: sample ({folder / 'SKILL.md'})\n\n"
                               "A complete\n[truncated by character budget. Read a narrower range to see details.]",
                               name="skill", tool_call_id="clipped", loaded_skill="sample")])
        old.close()

        resumed = self.harness(hold=True)
        agent = resumed.agents["/"]
        response = resumed.invoke(agent, WorkspaceTools(resumed, agent), "retry", "skill", {"name": "sample"})
        self.assertEqual(response.loaded_skill, "sample")
        self.assertIn("A complete final instruction.", response.text)

    def test_skill_names_are_frozen_when_the_agent_loads(self):
        path = Path(self.folder.name) / "SKILL.md"
        path.write_text("---\nname: starting-skill\ndescription: >-\n  Guide a short\n  discussion.\n---\nInitial instruction",
                        encoding="utf-8")
        engine = self.harness()
        root = engine.agents["/"]
        skill = next(tool["function"] for tool in engine.tool_specs(root) if tool["function"]["name"] == "skill")
        self.assertIn("starting-skill: Guide a short discussion.", skill["description"])
        path.write_text("---\nname: renamed-skill\n---\nUpdated instruction", encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        self.assertIn("Updated instruction", tools.skill("starting-skill"))
        with self.assertRaisesRegex(ToolError, "Skill not found"):
            tools.skill("renamed-skill")

    def test_skill_catalog_preserves_discovery_without_inlining_the_full_description(self):
        folder = Path(self.folder.name)
        description = "Check a published handoff. " + "Additional examples. " * 100 + "Final discovery detail."
        path = folder / "SKILL.md"
        path.write_text(f"---\nname: handoff-review\ndescription: \x22{description}\x22\n---\nFull instructions.",
                        encoding="utf-8")
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        skill = next(tool["function"] for tool in engine.tool_specs(root) if tool["function"]["name"] == "skill")
        hint = next(line for line in skill["description"].splitlines() if line.startswith("- handoff-review: "))
        self.assertIn("Check a published handoff.", hint)
        self.assertLessEqual(len(hint.removeprefix("- handoff-review: ")), 144)
        self.assertNotIn("Final discovery detail.", hint)
        loaded = WorkspaceTools(engine, root).skill("handoff-review")
        self.assertIn("Final discovery detail.", loaded)
        self.assertIn("Full instructions.", loaded)

    def test_skill_can_be_retried_after_a_batch_has_no_room_for_the_full_text(self):
        folder = Path(self.folder.name)
        (folder / "SKILL.md").write_text("---\nname: guided-chat\n---\n"
                                        + "Reading guide. " * 60 + "\nFinal condition.\n", encoding="utf-8")
        (folder / "large.txt").write_text("Probe data. " * 200, encoding="utf-8")
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [call("read", "read", file="large.txt"),
                                                                call("overflow", "skill", name="guided-chat")]},
            {"role": "assistant", "content": "", "tool_calls": [call("retry", "skill", name="guided-chat"),
                                                                call("twin", "skill", name="guided-chat")]},
            {"role": "assistant", "content": "Done."})
        engine.max_result_chars = 1300
        engine.user_input("/", "Load the guide.")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        receipts = {entry["tool_call_id"]: entry for entry in engine.agents["/"].rows if entry["role"] == "tool"}
        self.assertIn("Retry skill by itself", receipts["overflow"]["content"])
        self.assertNotIn("loaded_skill", receipts["overflow"])
        self.assertIn("Final condition.", receipts["retry"]["content"])
        self.assertEqual(receipts["retry"]["loaded_skill"], "guided-chat")
        self.assertIn("already loaded", receipts["twin"]["content"])

    def test_overview_previews_survive_reopening_trajectory(self):
        engine = self.harness()
        agent = engine.agents["/"]
        reply = row("assistant", "answer " * 400)
        with engine.changed:
            engine.append(agent, [reply, row("assistant", None, tool_calls=[call("1", "pwd")])])
            engine.compact(agent, "summary", engine.snapshot(agent))
        preview = engine.overview()["agents"][0]
        self.assertEqual(preview["last_assistant"], {"time": reply["time"], "content": reply["content"][:1600]})
        self.assertEqual(preview["summary_time"], agent.rows[-1]["time"])
        sidebar = engine.overview(previews=False)["agents"][0]
        omitted = {"last_assistant", "summary", "summary_time", "visible_paths", "work"}
        self.assertEqual({key: value for key, value in sidebar.items() if key != "work"},
                         {key: value for key, value in preview.items() if key not in omitted})
        self.assertEqual(sidebar["work"], {"memories": preview["work"]["memories"]})
        self.assertEqual(preview["latest"], agent.rows[-1]["time"])
        agent.rows.cache_recent(False)
        with patch.object(agent.rows, "range", side_effect=AssertionError("Overview read a cold row")):
            self.assertEqual(engine.overview()["agents"][0]["summary_time"], preview["summary_time"])
            self.assertEqual(engine.overview(previews=False)["agents"][0]["latest"], preview["latest"])
        engine.close()
        replayed = self.harness().overview()["agents"][0]
        self.assertEqual(replayed["last_assistant"], preview["last_assistant"])
        self.assertEqual(replayed["summary_time"], preview["summary_time"])
        self.assertEqual(replayed["latest"], preview["latest"])

    def test_uncompacted_trajectory_bounds_decoded_cache_and_retains_all_rows(self):
        path = Path(self.folder.name) / "bounded.jsonl"
        rows = [row("assistant", "a" * length) for length in (16, 32, 16, 1024, 8) * 4]
        with patch.object(Trajectory, "HOT_ROWS", 4), patch.object(Trajectory, "HOT_BYTES", 512):
            trajectory = Trajectory(path)
            trajectory.append(rows)
            self.assertLessEqual(trajectory.hot_bytes, 512)
            self.assertLessEqual(len(trajectory.hot[1]), 4)
            self.assertEqual(trajectory[:], rows)
            loaded = Trajectory(path)
            self.assertEqual(list(loaded.replay()), rows)
            self.assertEqual(loaded.hot, trajectory.hot)
            self.assertEqual(loaded[:], rows)

    def test_cold_range_cannot_skip_indexed_history_if_file_is_truncated(self):
        path = Path(self.folder.name) / "truncated.jsonl"
        with patch.object(Trajectory, "HOT_ROWS", 1):
            trajectory = Trajectory(path)
            trajectory.append([row("user", "Original task"), row("assistant", "Hot reply")])
            path.write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "before indexed row 0"):
                list(trajectory.range(0, len(trajectory)))

    def test_trajectory_replay_retries_transient_enomem_at_the_same_record(self):
        path = Path(self.folder.name) / "transient.jsonl"
        records = [row("user", "first"), row("assistant", "second"), row("user", "third")]
        Trajectory(path).append(records)
        original_open = Path.open

        class InterruptedRead:
            def __init__(self, stream):
                self.stream = stream
                self.calls = 0

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *details):
                return self.stream.__exit__(*details)

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def readline(self):
                self.calls += 1
                line = self.stream.readline()
                if self.calls == 2:
                    raise OSError(errno.ENOMEM, "transient mounted-file read")
                return line

        def open_with_interrupt(file, *args, **kwargs):
            return InterruptedRead(original_open(file, *args, **kwargs))

        original_bytes = path.read_bytes()
        reopened = Trajectory(path)
        with patch.object(Path, "open", open_with_interrupt):
            self.assertEqual(list(reopened.replay()), records)
        self.assertEqual(path.read_bytes(), original_bytes)
        self.assertEqual(len(reopened), len(records))

    def test_startup_reports_interior_corruption_in_a_child_trajectory(self):
        original = self.harness(hold=True)
        root = original.agents["/"]
        paths = [root.directory / name for name in ("a", "b")]
        for directory in paths:
            directory.mkdir()
        with original.changed:
            first, second = original.attach_subtrees(paths, root)
            original.append(first, [row("assistant", "Valid history")])
            original.append(second, [row("assistant", "Still here")])
        original.close()

        first_bytes = first.log_file.read_bytes()
        second_bytes = second.log_file.read_bytes()
        torn = b'{"role":"assistant","content":'
        first.log_file.write_bytes(first_bytes + torn)
        corrupt = b'{invalid}\n' + second_bytes
        second.log_file.write_bytes(corrupt)
        with self.assertRaisesRegex(ValueError, "Invalid interior trajectory record"):
            self.harness(hold=True)
        self.assertEqual(second.log_file.read_bytes(), corrupt)
        self.assertEqual(first.log_file.read_bytes(), first_bytes)
        [tail] = first.log_file.parent.glob("interrupted-tail-*.txt")
        self.assertEqual(tail.read_bytes(), torn)

        second.log_file.write_bytes(second_bytes)
        restored = self.harness(hold=True)
        self.assertEqual(restored.agents["/a"].last_assistant["content"], "Valid history")
        self.assertEqual(restored.agents["/b"].last_assistant["content"], "Still here")

    def test_compacted_history_pages_from_disk_with_original_reasoning(self):
        engine = self.harness()
        agent = engine.agents["/"]
        old = [row("assistant", f"old {index}", reasoning_content="历史思考") for index in range(900)]
        new = [row("assistant", f"new {index}") for index in range(430)]
        with engine.changed:
            engine.append(agent, old)
            engine.compact(agent, "current work", engine.snapshot(agent))
            engine.append(agent, new)
        original = agent.log_file.read_bytes()
        self.assertGreater(agent.rows.hot[0], 0)
        self.assertEqual(agent.rows[1:4], old[:3])
        self.assertNotIn("old 899", json.dumps(engine.messages(agent)))
        engine.close()
        agent = self.harness().agents["/"]
        self.assertEqual(agent.log_file.read_bytes(), original)
        self.assertEqual(agent.rows[897:900], old[896:899])
        self.assertEqual(agent.rows[-2:], new[-2:])
        hot_start = agent.rows.hot[0]
        self.assertEqual(agent.rows[hot_start - 1:hot_start + 1],
                         [agent.rows[hot_start - 1], agent.rows[hot_start]])

    def test_history_prioritizes_recent_matches_over_long_context_and_search_echoes(self):
        engine = self.harness()
        agent = engine.agents["/"]
        with engine.changed:
            engine.append(agent, [row("user", "early-label"),
                                  row("user", "Long summary\n" * 120 + "deploy marker: new build"),
                                  row("user", "newer context\nfarther context"),
                                  row("assistant", "", tool_calls=[call("search", "history", pattern="deploy marker")]),
                                  row("tool", "deploy marker: search echo", name="history", tool_call_id="search")])
        tools = WorkspaceTools(engine, agent)
        match = tools.history(pattern="deploy marker", context_after=6, limit=1, max_columns=120)
        self.assertEqual(len(match.splitlines()), 1)
        self.assertIn("deploy marker: new build", match)
        history = tools.history(pattern="deploy marker", context_after=6, limit=2, max_columns=120)
        self.assertEqual(len(history.splitlines()), 2)
        self.assertIn("deploy marker: new build", history)
        self.assertIn("newer context", history)
        self.assertNotIn("farther context", history)
        self.assertNotIn("search echo", history)

    def test_history_character_budget_keeps_the_newest_match(self):
        engine = self.harness()
        agent = engine.agents["/"]
        older = [f"deployment {number:02d} " + "x" * 950 for number in range(25)]
        with engine.changed:
            engine.append(agent, [row("user", "\n".join(older)), row("assistant", "deployment latest")])
        tools = WorkspaceTools(engine, agent)
        history = tools.history(pattern="deployment", limit=40)
        self.assertIn("deployment latest\n[History limited by character budget.", history)
        self.assertIn("deployment 24", history)
        self.assertNotIn("deployment 00", history)
        self.assertEqual(tools.history(pattern="deployment", limit=0), history)
        self.assertEqual(tools.history(pattern="deployment", limit=1).split(" | ")[-1], "deployment latest")

        with engine.changed:
            engine.append(agent, [row("assistant", "x" * 60_000 + " newest evidence")])
        history = tools.history(pattern="newest evidence", max_columns=100_000)
        self.assertIn("newest evidence", history)
        self.assertLessEqual(len(history), 18_000)

    def test_compact_keeps_queued_peer_updates_but_projects_the_latest_only_once(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "child", "task": "Inspect the fixture."}], compact="Starting work.")
            child = engine.agents["/child"]
            root.turn_started_ms = 1
            engine.compact(child, "First child reading.", engine.snapshot(child))
            engine.compact(child, "Second child reading.", engine.snapshot(child))
            checkpoint = engine.compact(root, "Resume root work.", engine.snapshot(root))
            root.turn_started_ms = None
            engine.flush(root)

            updates = [entry for entry in root.rows if entry.get("kind") == "memory"]
            self.assertEqual([entry.get("covered_by_compact") for entry in updates], [checkpoint, checkpoint])
            self.assertIn("First child reading.", updates[0]["content"])
            self.assertIn("Second child reading.", updates[1]["content"])
            pending_rows = []
            projected = str(engine.messages(root, projected_user_rows=pending_rows))
            self.assertNotIn("First child reading.", projected)
            self.assertEqual(projected.count("Second child reading."), 1)
            self.assertEqual(pending_rows, [])

            engine.compact(child, "Third child reading.", engine.snapshot(child))
            projected = str(engine.messages(root, projected_user_rows=pending_rows))
            self.assertIn("Third child reading.", projected)
            self.assertEqual(pending_rows, [len(root.rows)])

    def test_request_records_only_new_user_rows_projected_into_chatml(self):
        engine = self.harness({"role": "assistant", "content": "Done."}, {"role": "assistant", "content": "Again."})
        agent = engine.agents["/"]
        with engine.changed:
            old_line = len(agent.rows) + 1
            engine.append(agent, [row("user", "Superseded update", kind="memory", source="/child"),
                                  row("user", "Newest update", kind="memory", source="/child"),
                                  row("user", "Legacy status", kind="agent_status", source="/child")])
        engine.user_input("/", "Read the update.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertEqual(agent.usage["projected_user_rows"], [old_line + 1, old_line + 3])
        self.assertEqual([m["content"] for m in engine.model.messages[0] if m["role"] == "user"][-2:],
                         ["Newest update", "Read the update."])
        next_line = len(agent.rows) + 1
        engine.user_input("/", "Read the update again.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertEqual(agent.usage["projected_user_rows"], [next_line])

    def test_statistics_stay_in_the_snapshot_between_checkpoints(self):
        engine = self.harness(*({"role": "assistant", "content": "Saved."} for _ in range(4)))
        root = engine.agents["/"]
        engine.user_input(root.path, "First assignment.", track_task=True)
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        item = next(entry for entry in root.rows if entry.get("kind") == "input")
        tools = WorkspaceTools(engine, root)
        original = tools.history(task_id=item["task_id"])
        self.assertIn("task update", original)
        self.assertIn("First assignment.", original)
        excerpt = engine.invoke(root, tools, "record", "history", {"task_id": item["task_id"], "limit": 1})
        self.assertEqual(excerpt.splitlines()[0], original.splitlines()[0])
        self.assertIn("[truncated:", excerpt)
        self.assertEqual(tools.history(task_id=item["task_id"], limit=0), original)
        with self.assertRaisesRegex(ToolError, "without date, pattern, or context filters"):
            tools.history(task_id=item["task_id"], pattern="First")
        self.assertFalse(any(entry.get("kind") == "batch_stats" for entry in root.rows))
        self.assertEqual(len(engine.model.messages), 2)
        engine.user_input(root.path, "Second assignment.", track_task=True)
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertFalse(any(entry.get("kind") == "batch_stats" for entry in root.rows))
        self.assertNotIn("Stats:", self.harness_message(engine, 2))

    def test_subagent_appends_tasks_and_delivers_its_final_memory(self):
        engine = self.harness({"role": "assistant", "content": "Finished."},
                              {"role": "assistant", "content": "A decision I need later."},
                              {"role": "assistant", "content": "Delivery reviewed."})
        parent = engine.agents["/"]
        (parent.directory / "child").mkdir()
        with engine.changed:
            with self.assertRaises(ToolError):
                engine.dispatch_tasks(parent, [{"path": "child", "task": "one"},
                                          {"path": "missing", "task": "two"}], compact="Shared")
            self.assertNotIn("/child", engine.agents)
            self.assertIsNone(parent.summary)
            engine.dispatch_tasks(parent, [{"path": "child", "task": "one", "reason": "compare"},
                                      {"path": "child", "task": "two", "reason": "alternate"}],
                             compact="Shared decision", reason="share direction")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        child = engine.agents["/child"]
        self.assertEqual(child.summary, "A decision I need later.")
        self.assertEqual(engine.work.view(child)["tasks"], [])
        checkpoint = next(row for row in parent.rows if row["role"] == "compact")
        self.assertEqual(checkpoint["reason"], "share direction")
        for reason in ("compare", "alternate"):
            self.assertIn(reason, self.harness_message(engine, 0))
        self.assertIn("There are no active dependencies", self.harness_message(engine, 1))
        result = next(r for r in parent.rows if r.get("kind") == "task_delivery")
        self.assertEqual(len(result["task_ids"]), 2)
        confirmation = self.harness_message(engine, 1)
        self.assertIn("closes every open assignment", confirmation)
        self.assertIn("only when every listed assignment is resolved", confirmation)
        self.assertIn("compact with completed_task_ids", confirmation)
        for task_id, assignment in zip(result["task_ids"], ("one", "two"), strict=False):
            self.assertIn(f"#{task_id}: {assignment}", confirmation)
        for text in ("one", "two", "A decision I need later."):
            self.assertIn(text, result["content"])
        self.assertEqual(self.harness_message(engine, 2).count("A decision I need later."), 1)
        delivery = next(m["content"] for m in engine.model.messages[2] if m["role"] == "user"
                        and "A decision I need later." in m["content"])
        self.assertIn("Original assignments: history(task_id=...)", delivery)
        self.assertNotIn("Reason: alternate", delivery)
        self.assertIn("Reason: alternate", WorkspaceTools(engine, parent).history(task_id=result["task_ids"][-1]))
        legacy = {k: v for k, v in result.items() if k != "memory_offset"}
        self.assertEqual(engine.project_task_delivery(legacy), delivery)
        self.assertFalse(any(r.get("kind") == "memory" and r.get("source") == child.path for r in parent.rows))
        self.assertNotIn("message_parent", {t["function"]["name"] for t in engine.tool_specs(parent)})
        completed = result["task_ids"][-1]
        original = WorkspaceTools(engine, child).history(task_id=completed)
        self.assertIn("Task #", original)
        self.assertIn("Reason: alternate", original)
        engine.close()

        resumed = Harness(self.folder.name, ScriptedModel([]), hold=True)
        self.addCleanup(resumed.close)
        self.assertEqual(WorkspaceTools(resumed, resumed.agents["/child"]).history(task_id=completed), original)
        self.assertEqual(WorkspaceTools(resumed, resumed.agents["/"]).history(task_id=completed), result["content"])

    def test_child_message_wakes_parent_without_finishing_the_assignment(self):
        engine = self.harness()
        parent = engine.agents["/"]
        (parent.directory / "child").mkdir()
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(parent, [{"path": "child", "task": "Improve import."}], compact="Shared goal.")
            child = engine.agents["/child"]
            names = {t["function"]["name"] for t in engine.tool_specs(child)}
            self.assertIn("message_parent", names)
            self.assertNotIn("message", names)
            self.assertEqual(engine.invoke(child, WorkspaceTools(engine, child), "msg", "message_parent",
                                           {"content": "Try the import preview.", "reason": "Validate the workflow."}),
                             'Message sent to your parent at "..".')
            update = next(r for r in parent.rows if r.get("kind") == "agent_message")
            self.assertEqual(update["priority"], "high")
            self.assertEqual(update["content"], "Message from Agent child:\nTry the import preview.\nReason: Validate the workflow.")
            self.assertTrue(engine.work.active(child.path))
            self.assertIsNone(child.summary)
            with self.assertRaisesRegex(ToolError, "Only a child Agent"):
                engine.invoke(parent, WorkspaceTools(engine, parent), "msg", "message_parent", {"content": "Hi"})
            self.assertEqual(engine.invoke(child, WorkspaceTools(engine, child), "old", "message",
                                           {"content": "Legacy invocation."}),
                             'Message sent to your parent at "..".')

    def test_brief_only_reviewer_keeps_upstream_memory_out_through_reload(self):
        engine = self.harness(hold=True)
        parent = engine.agents["/"]
        spec = next(tool["function"] for tool in engine.tool_specs(parent) if tool["function"]["name"] == "tasks")
        fields = spec["parameters"]["properties"]["tasks"]["items"]["properties"]
        self.assertEqual(fields["brief_only"]["type"], "boolean")
        for name in ("review", "collaborator"):
            (parent.directory / name).mkdir()
        with engine.changed:
            first = engine.compact(parent, "Expected answer before assignment.", engine.snapshot(parent))
            receipt = engine.dispatch_tasks(parent, [
                {"path": "review", "task": "Try the ordinary entry.", "brief_only": True},
                {"path": "collaborator", "task": "Work on the feature."},
            ], structured=True, reuse_memory=True)
            self.assertRegex(receipt, r"review #\d+ assignment pending delivery \(brief only\)")
            self.assertRegex(receipt, r"collaborator #\d+ assignment pending delivery \(upstream memory allowed\)")
            reviewer = engine.agents["/review"]
            ordinary = engine.agents["/collaborator"]
            self.assertIn("Try the ordinary entry.", str(engine.messages(reviewer)))
            self.assertNotIn("Expected answer", str(engine.messages(reviewer)))
            self.assertIn("Expected answer before assignment.", str(engine.messages(ordinary)))
            with self.assertRaisesRegex(ToolError, "outside your visible context"):
                WorkspaceTools(engine, reviewer).history(agent_path="..", checkpoint_version=first)
            with self.assertRaisesRegex(ToolError, "fresh reviewer directory"):
                engine.dispatch_tasks(parent, [{"path": "collaborator", "task": "Try again.", "brief_only": True}],
                                      structured=True)
            engine.compact(reviewer, "Observed the ordinary entry.", engine.snapshot(reviewer))
            (reviewer.directory / "helper").mkdir()
            engine.dispatch_tasks(reviewer, [{"path": "helper", "task": "Take a second look."}],
                                  structured=True, reuse_memory=True)
            helper = engine.agents["/review/helper"]
            engine.compact(parent, "Expected answer after assignment.", engine.snapshot(parent))
            self.assertNotIn("Expected answer", str(engine.messages(reviewer)))
            self.assertNotIn("Expected answer", str(engine.messages(helper)))
            self.assertIn("Observed the ordinary entry.", str(engine.messages(helper)))
            self.assertIn("Expected answer after assignment.", str(engine.messages(ordinary)))
        engine.close()

        reopened = Harness(self.folder.name, ScriptedModel([]), hold=True)
        self.addCleanup(reopened.close)
        with reopened.changed:
            parent = reopened.agents["/"]
            reviewer = reopened.agents["/review"]
            helper = reopened.agents["/review/helper"]
            reopened.compact(parent, "Expected answer after reload.", reopened.snapshot(parent))
            self.assertNotIn("Expected answer", str(reopened.messages(reviewer)))
            self.assertNotIn("Expected answer", str(reopened.messages(helper)))
            self.assertIn("Expected answer after reload.", str(reopened.messages(reopened.agents["/collaborator"])))
            self.assertIn("Observed the ordinary entry.", str(reopened.messages(parent)))

    @staticmethod
    def harness_message(engine, index):
        return "\n".join(str(message["content"]) for message in engine.model.messages[index])

    def test_subagents_can_wait_without_an_extra_request_and_reports_assignment_id(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [call(
            "dispatch", "tasks", compact="Shared", wait_for_event=True,
            tasks=[{"path": "child", "task": "Check the output"}])]},
            {"role": "assistant", "content": "The output is verified."},
            {"role": "assistant", "content": "Verified the output independently."},
            {"role": "assistant", "content": "I reviewed the delivery."})
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        engine.user_input("/", "Delegate and wait for the result.")
        self.assertTrue(engine.wait_for_idle(8)["idle"])
        self.assertEqual(len(engine.model.messages), 4)
        receipt = next(r["content"] for r in root.rows if r.get("name") == "tasks" and r["role"] == "tool")
        delivery = next(r for r in root.rows if r.get("kind") == "task_delivery")
        self.assertIn(f"child #{delivery['task_ids'][0]} assignment pending delivery", receipt)
        parent_reply = self.harness_message(engine, 3)
        self.assertIn("Verified the output independently.", parent_reply)
        self.assertEqual(root.last_assistant["content"], "I reviewed the delivery.")
        self.assertIn("child: done", WorkspaceTools(engine, root).tasks([]).splitlines())

    def test_child_delivery_confirmation_restates_the_parents_own_outcome(self):
        outcome = "Deliver a picture whose action a first-time reader can understand."
        child_assignment = "Describe what you see in this one frame."
        child_result = "The chair is clear. I cannot tell who is yielding."

        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [call(
            "dispatch", "tasks", own_memory="Work on the picture.", wait_for_event=True,
            tasks=[{"path": "reader", "task": child_assignment}])]},
            {"role": "assistant", "content": child_result},
            {"role": "assistant", "content": child_result},
            {"role": "assistant", "content": child_result},
            {"role": "assistant", "content": "Save the verified picture and how to rebuild it."})
        root = engine.agents["/"]
        (root.directory / "reader").mkdir()
        with engine.changed:
            engine.user_input(root.path, outcome, track_task=True)
            parent_id = engine.work.states[root.path].tasks[0]["id"]
        self.assertTrue(engine.wait_for_idle(8)["idle"])
        self.assertEqual(len(engine.model.messages), 5)
        parent_confirmation = engine.model.messages[4]
        self.assertIn(child_result, self.harness_message(engine, 4))
        prompt = parent_confirmation[-1]["content"]
        self.assertIn("User goal and updates", prompt)
        self.assertIn("A second reply without tools ends the active conversation", prompt)
        self.assertIn(outcome, prompt)
        self.assertNotIn(f"#{parent_id}:", prompt)
        self.assertIn("A child's report is evidence for your work", prompt)
        self.assertNotIn(child_assignment, prompt)
        self.assertNotIn(child_result, prompt)

    def test_new_child_reuses_a_saved_checkpoint_across_restart(self):
        directory = self.folder.name
        memory = "Keep the compatibility check on the normal entry point."
        task = "Verify the fixture through the normal entry point."
        with closing(Harness(directory, ScriptedModel([]), hold=True)) as previous:
            root = previous.agents["/"]
            (root.directory / "child").mkdir()
            tools = WorkspaceTools(previous, root)
            assignments = [{"path": "child", "task": task}]
            with self.assertRaisesRegex(ToolError, "Save your own working memory first"):
                tools.tasks(assignments, reuse_memory=True)
            self.assertNotIn("/child", previous.agents)
            with previous.changed:
                version = previous.compact(root, memory, previous.snapshot(root))
            tools.tasks(assignments, reuse_memory=True)
            self.assertEqual(root.summary_version, version)

        model = ScriptedModel([{"role": "assistant", "content": "Verified."},
                               {"role": "assistant", "content": "Saved the evidence."},
                               {"role": "assistant", "content": "I checked the result."}])
        with closing(Harness(directory, model)) as engine:
            self.assertTrue(engine.wait_for_idle(5)["idle"])
            self.assertEqual(engine.agents["/"].summary_version, version)
            first = self.harness_message(engine, 0)
            self.assertEqual(first.count(memory), 1)
            self.assertEqual(first.count(task), 1)
            self.assertEqual(engine.agents["/child"].summary, "Saved the evidence.")

    def test_tasks_without_assignments_explains_how_to_save_memory(self):
        engine = self.harness()
        root = engine.agents["/"]
        spec = next(item["function"] for item in engine.tool_specs(root) if item["function"]["name"] == "tasks")
        self.assertEqual(set(spec["parameters"]["required"]), {"tasks"})
        self.assertEqual(spec["parameters"]["properties"]["own_memory"]["type"], ["string", "null"])
        self.assertNotIn("compact", spec["parameters"]["properties"])
        self.assertIn("your own entire checkpoint", spec["parameters"]["properties"]["own_memory"]["description"])
        with self.assertRaisesRegex(ToolError, "Supply your checkpoint once"):
            engine.invoke(root, WorkspaceTools(engine, root), "dispatch", "tasks",
                          {"tasks": [], "compact": "Old checkpoint", "own_memory": "New checkpoint"})
        with self.assertRaisesRegex(ToolError, r"^Supply tasks.*use compact"):
            engine.invoke(root, WorkspaceTools(engine, root), "dispatch", "tasks", {"compact": "Memory"})
        self.assertIsNone(root.summary)

    def test_task_errors_point_to_the_single_dispatch_that_can_be_retried(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        task = {"path": "child", "task": "Verify the ordinary import path."}
        with engine.changed:
            engine.draining = True
            with self.assertRaisesRegex(ToolError, r"Child directory child does not exist. Create it"):
                tools.tasks([task], own_memory="Current memory.")
            self.assertIsNone(root.summary)
            self.assertFalse((root.directory / "child").exists())
            (root.directory / "child").mkdir()
            with self.assertRaisesRegex(ToolError, r'Task entry 1 needs nonempty task text'):
                tools.tasks([{"path": "child", "state": "run"}], own_memory="Current memory.")
            with self.assertRaisesRegex(ToolError, r'Task entry 1 has unknown fields: task_id'):
                tools.tasks([{**task, "task_id": 7}], own_memory="Current memory.")
            with self.assertRaisesRegex(ToolError, r'Use own_memory in the tasks tool'):
                tools.tasks([task], own_memory=None)
            self.assertIsNone(root.summary)
            self.assertNotIn("/child", engine.agents)
            self.assertIn("assignment pending delivery", tools.tasks([task], own_memory="Current memory."))
            self.assertEqual(root.summary, "Current memory.")
            self.assertEqual(sum(r["role"] == "compact" for r in root.rows), 1)

    def test_task_status_wait_without_open_children_continues_the_turn(self):
        query = call("status", "tasks", compact=None, tasks=[], wait_for_event=True)
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [query]},
                              {"role": "assistant", "content": "My own verification is complete."},
                              {"role": "assistant", "content": "Verified and ready to deliver."})
        root = engine.agents["/"]
        engine.user_input(root.path, "Verify the result.", track_task=True)
        self.assertTrue(engine.wait_for_idle(6)["idle"])
        self.assertFalse(engine.work.active(root.path))
        self.assertIn("No direct child has open work", self.harness_message(engine, 1))

    def test_task_status_can_wait_when_a_child_has_open_work(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.draining = True
            tools = WorkspaceTools(engine, root)
            tools.tasks([{"path": "child", "task": "Review the import dialog."}], own_memory="Use the fixture.")
            (root.directory / "finished").mkdir()
            tools.tasks([{"path": "finished", "task": "Verify completed work."}], own_memory="Use the fixture.")
            engine.work.states["/finished"].tasks.clear()

            waiting = tools.tasks([], own_memory=None, wait_for_event=True)
            self.assertIn("child:", waiting)
            self.assertNotIn("finished:", waiting)
            self.assertIn("finished:", tools.tasks([], own_memory=None))

    def test_tasks_appends_an_update_without_rewriting_the_parents_checkpoint(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        (root.directory / "new").mkdir()
        with engine.changed:
            engine.draining = True
            tools = WorkspaceTools(engine, root)
            tools.tasks([{"path": "child", "task": "Review the import dialog."}], own_memory="Use the test fixture.")
            child = engine.agents["/child"]
            checkpoint = root.summary_version
            prior_id = engine.work.sequence
            correction = {"path": "child", "task": "Include the retry after the network returns."}
            with self.assertRaisesRegex(ToolError, 'start an assignment for "new"'):
                tools.tasks([correction, {"path": "new", "task": "Review the export dialog."}], own_memory="null")
            self.assertEqual(engine.work.sequence, prior_id)
            self.assertEqual(len(engine.work.view(child)["tasks"]), 1)
            self.assertNotIn("/new", engine.agents)

            result = engine.invoke(root, tools, "update", "tasks", {"tasks": [correction], "compact": "null"})
            self.assertEqual(result, f"Accepted: child #{prior_id + 1} assignment pending delivery.")
            self.assertEqual(root.summary_version, checkpoint)
            self.assertEqual(root.summary, "Use the test fixture.")
            with self.assertRaisesRegex(ToolError, "requires nonempty working memory"):
                tools.compact("null")
            self.assertEqual(root.summary_version, checkpoint)
            child_inputs = [r["content"] for r in child.rows if r.get("kind") == "task_assignment"]
            self.assertEqual(len(child_inputs), 2)
            self.assertIn(correction["task"], child_inputs[1])


    def test_empty_tasks_list_reads_direct_child_status_without_changing_work(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "working" / "nested").mkdir(parents=True)
        (root.directory / "stopped").mkdir()
        (root.directory / "ordinary").mkdir()
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "working", "task": "Check the output"},
                                         {"path": "stopped", "task": "Check the fixture"}], compact="Parent memory")
            working = engine.agents["/working"]
            engine.dispatch_tasks(working, [{"path": "nested", "task": "Check the input"}], compact="Child memory")
            stopped = engine.agents["/stopped"]
            tools = WorkspaceTools(engine, root)
            update = tools.tasks([{"path": "working", "task": "Include the retry path."}])
            latest = engine.work.view(working)["tasks"][-1]["id"]
            other = engine.work.view(stopped)["tasks"][-1]["id"]
            self.assertIn(f"working #{latest}", update)
            stopped.paused = True
            before = engine.work.sequence, len(root.rows), root.summary
            process = {"agent": stopped.path, "started_at": row("tool", "Started")["time"]}
            with patch.object(working, "active", True), patch.dict(engine.processes.running, {123: process}):
                report = engine.invoke(root, tools, "status", "tasks", {"tasks": []})
            self.assertIn("wait = awaiting a named dependency", report)
            self.assertIn("Deliveries arrive separately", report)
            self.assertEqual(set(report.splitlines()[2:]),
                             {f"working: run (executing; 2 open assignments, IDs: #{engine.work.states[working.path].tasks[0]['id']}, #{latest})",
                              f"stopped: pause (paused; parent can resume with a fresh assignment; assignment #{other})"})
            self.assertEqual((engine.work.sequence, len(root.rows), root.summary), before)
            engine.work.user_task(working, "Private operator detail", "operator")
            mixed = tools.tasks([])
            self.assertIn("3 open in total including goals, 1 from other issuers", mixed)
            self.assertNotIn("Private operator detail", mixed)
            self.assertNotIn(f"#{engine.work.sequence}", mixed)
            nested = engine.agents["/working/nested"]
            with patch.object(type(root.directory), "is_dir", autospec=True, side_effect=Path.is_dir) as probe:
                self.assertIn("nested:", engine.invoke(working, WorkspaceTools(engine, working), "branch", "tasks",
                                                      {"tasks": []}))
                self.assertEqual({call.args[0] for call in probe.call_args_list}, {nested.directory})
                probe.reset_mock()
                self.assertEqual(engine.invoke(nested, WorkspaceTools(engine, nested), "leaf", "tasks", {"tasks": []}),
                                 "No direct child Agents.")
                probe.assert_not_called()
            with self.assertRaisesRegex(ToolError, "Omit the checkpoint"):
                engine.invoke(root, WorkspaceTools(engine, root), "status", "tasks",
                              {"tasks": [], "compact": "New memory"})

    def test_tasks_checkpoint_request_preserves_the_callers_working_memory(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "child", "task": "Check the seed file"}],
                                  compact="Parent working memory", structured=True)
            result = engine.dispatch_tasks(root, [{"path": "child", "state": "compact"}],
                                           compact="Requesting a checkpoint", structured=True)
            self.assertIn("Checkpoint scheduled for child", result)
            self.assertEqual(root.summary, "Parent working memory")

    def test_dispatch_reports_operator_review_when_a_child_cannot_resume(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "child", "task": "Original work"}],
                                  compact="Parent memory", structured=True)
            child = engine.agents["/child"]
            child.paused = True
            child.requires_tool_review = True
            result = engine.dispatch_tasks(root, [{"path": "child", "task": "Follow-up work"}],
                                           compact="Parent memory", structured=True)
            self.assertIn("recorded for child", result)
            self.assertIn("paused pending operator review of interrupted tools", result)
            self.assertTrue(child.paused)
            self.assertEqual([t["task"] for t in engine.work.view(child)["tasks"]],
                             ["Original work", "Follow-up work"])

    def test_review_request_survives_server_restart_until_dismissed(self):
        engine = self.harness()
        request = {"title": "Try the importer", "url": "http://127.0.0.1:8797/", "prompt": "Where would you click next?"}
        with Server(("127.0.0.1", 0), engine) as server, engine.changed:
            review = server.update_review(request)["review"]
        with Server(("127.0.0.1", 0), engine) as server, engine.changed:
            self.assertEqual(server.review, {**request, "id": review["id"]})
            with self.assertRaisesRegex(ToolError, "already changed"):
                server.update_review({"dismiss": "old-id"})
            with self.assertRaisesRegex(ToolError, "local HTTP"):
                server.update_review({**request, "url": "https://example.org/"})
            self.assertIsNone(server.update_review({"dismiss": review["id"]})["review"])
        with Server(("127.0.0.1", 0), engine) as server:
            self.assertIsNone(server.review)
        self.assertEqual(len(engine.model.messages), 0)

    def test_message_accepts_no_recipient_override(self):
        engine = self.harness()
        root = engine.agents["/"]
        with self.assertRaisesRegex(ToolError, "Provide nonempty message content"):
            engine.invoke(root, WorkspaceTools(engine, root), "old", "message",
                          {"content": "Hello", "path": "child"})

    def test_unavailable_http_port_leaves_workspace_unopened(self):
        from praxis2.__main__ import main
        from praxis2.routing import Route

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = str(listener.getsockname()[1])
            with patch("sys.argv", ["praxis2", "--port", port, "serve", "--root", self.folder.name]), \
                    patch("praxis2.settings.build_routes", return_value=[Route("plan", ScriptedModel([]))]), \
                    patch("praxis2.__main__.Harness") as open_workspace:
                with self.assertRaisesRegex(SystemExit, "Cannot listen"):
                    main()
                open_workspace.assert_not_called()

    def test_inspection_server_accepts_normal_root_input_without_creating_work(self):
        engine = self.harness({"role": "assistant", "content": "Example answer."})
        root = engine.agents["/"]
        with Server(("127.0.0.1", 0), engine, inspect_root=True) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                req = Request(f"http://127.0.0.1:{server.server_port}/api/input",
                              data=json.dumps({"content": "Talk through the example."}).encode(),
                              headers={"Content-Type": "application/json"})
                with urlopen(req, timeout=3) as response:  # noqa: S310
                    self.assertEqual(json.load(response)["status"], "recorded")
                self.assertTrue(engine.wait_for_idle(5)["idle"])
                self.assertEqual(root.last_assistant["content"], "Example answer.")
                self.assertEqual(len(engine.model.messages), 1)
                self.assertIn("read", engine.model.tool_names[0])
                self.assertNotIn("write", engine.model.tool_names[0])
                self.assertFalse(engine.work.active(root.path))
                self.assertFalse(any(r.get("kind") == "work_confirm" for r in root.rows))
            finally:
                server.shutdown()
                serving.join(3)

    def test_application_root_turns_keep_tool_results_and_wait_without_assignments(self):
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [call(
                "open", "process", name="open-question", wait_for_event=True,
                argv=[sys.executable, "-c", "print('Question state ready.')"])]},
            {"role": "assistant", "content": "What makes a good example?"},
            {"role": "assistant", "content": "That answers the question. We are done."},
        )
        root = engine.agents["/"]
        with Server(("127.0.0.1", 0), engine, track_root_tasks=False) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                for content, expected in (("Ask one question.", "What makes a good example?"),
                                          ("One that I can check.", "That answers the question. We are done.")):
                    request = Request(f"http://127.0.0.1:{server.server_port}/api/input",
                                      data=json.dumps({"content": content}).encode(),
                                      headers={"Content-Type": "application/json"})
                    with urlopen(request, timeout=3) as response:  # noqa: S310
                        self.assertEqual(json.load(response)["status"], "recorded")
                    self.assertTrue(engine.wait_for_idle(8)["idle"])
                    self.assertEqual(root.last_assistant["content"], expected)
                    self.assertFalse(engine.work.active(root.path))
            finally:
                server.shutdown()
                serving.join(3)
        first, question, answer = engine.model.messages
        self.assertIn("process", engine.model.tool_names[0])
        self.assertIn("write", engine.model.tool_names[0])
        self.assertEqual(first[-1]["content"], "Ask one question.")
        self.assertTrue(any("Question state ready." in message["content"] for message in question))
        self.assertTrue(any(message.get("content") == "What makes a good example?" for message in answer))
        self.assertEqual(answer[-1]["content"], "One that I can check.")
        self.assertFalse(any(entry.get("kind") == "work_confirm" for entry in root.rows))

    def test_root_http_updates_are_separate_and_survive_compact(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def checkpoint():
            entered.set()
            self.assertTrue(release.wait(5))
            return {"role": "assistant", "content": "", "tool_calls": [
                call("checkpoint", "compact", compact="Use the normal itinerary entry point.")]}

        engine = self.harness(checkpoint, {"role": "assistant", "content": "Finished checking itinerary."},
                              {"role": "assistant", "content": "Sichuan itinerary verified."})
        root = engine.agents["/"]
        with Server(("127.0.0.1", 0), engine) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}/api/input"

            def send(**body):
                request = Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=8) as response:  # noqa: S310
                    return json.load(response)["status"]

            try:
                with self.assertRaises(HTTPError) as idle_note:
                    send(content="Early observation.", source="supervisor", note=True)
                idle_note.exception.close()
                self.assertEqual(idle_note.exception.code, 400)
                for index, content in enumerate(("给我出个旅游攻略", "四川的")):
                    self.assertEqual(send(content=content), "recorded" if index == 0 else "queued")
                    if index == 0:
                        self.assertTrue(entered.wait(5))
                with self.assertRaises(HTTPError) as ordinary_note:
                    send(content="普通输入必须记入工单。", note=True)
                ordinary_note.exception.close()
                self.assertEqual(ordinary_note.exception.code, 400)
                self.assertEqual(send(content="Independently checked the entry.", source="supervisor", note=True),
                                 "queued")
                conversation, = engine.work.states[root.path].tasks
                self.assertEqual(conversation["updates"][0]["content"], "四川的")
                release.set()
                self.assertTrue(engine.wait_for_idle(8)["idle"])
            finally:
                release.set()
                server.shutdown()
                thread.join()
        self.assertEqual([r["content"] for r in root.rows if r.get("kind") == "input"],
                         ["给我出个旅游攻略", "四川的"])
        projection = self.harness_message(engine, 1)
        self.assertIn("给我出个旅游攻略", projection)
        self.assertIn("四川的", projection)
        self.assertEqual(projection.count("四川的"), 1)
        self.assertTrue(any(m.get("content") == "Automated supervisor observation:\nIndependently checked the entry."
                            for m in engine.model.messages[1]))
        self.assertTrue(any(r.get("kind") == "supervisor_note" for r in root.rows))
        self.assertFalse(any("Independently checked" in str(m.get("content", "")) for m in engine.messages(root)))
        self.assertEqual(root.summary, "Sichuan itinerary verified.")
        self.assertFalse(engine.work.active("/"))
        release_row = next(r for r in root.rows if r.get("kind") == "work_release")
        self.assertIn("harness no longer tracks it", release_row["content"])
        self.assertFalse(any("Finished assignments:" in str(message.get("content", ""))
                             for message in engine.messages(root)))

    def test_root_checkpoint_preserves_the_origin_of_current_and_legacy_assignments(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        with engine.changed:
            engine.user_input("/", "Human requirement.", track_task=True)
            engine.user_input("/", "Supervisor follow-up.", source="supervisor", track_task=True)
            engine.user_input("/", "Older supervisor input.", source="supervisor", track_task=True)
            self.assertIn("Automated supervisor message:", str(engine.messages(root)))
            tasks = engine.work.states[root.path].tasks
            self.assertEqual([task["source"] for task in tasks], ["operator", "supervisor", "supervisor"])
            snapshot = engine.snapshot(root)
            snapshot.pop("show_assignment_ids")
            for task in snapshot["work"]["tasks"]:
                task["issuer_label"] = "user"
            tasks[-1].pop("source")
            engine.work.save((root.path,))
            engine.compact(root, "An earlier checkpoint with only user labels.", snapshot)
            old_projection = engine.messages(root)
        engine.close()

        resumed = self.harness(hold=True)
        root = resumed.agents["/"]
        with resumed.changed:
            self.assertEqual(resumed.messages(root), old_projection)
            resumed.compact(root, "Saved findings.", resumed.snapshot(root))
            text = resumed.messages(root)[1]["content"]
        self.assertIn(" | user | conversation | Human requirement.", text)
        self.assertIn(" | automated supervisor | conversation | Supervisor follow-up.", text)
        self.assertIn(" | automated supervisor | conversation | Older supervisor input.", text)
        self.assertEqual(text.count("Older supervisor input."), 1)

    def test_goal_stays_open_across_slice_delivery_and_requires_explicit_finish_after_restart(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "project").mkdir()
        with engine.changed:
            reply = WorkspaceTools(engine, root).tasks([
                {"path": "project", "task": "Release the complete project.", "goal": True},
                {"path": "project", "task": "Review the first slice."},
            ], own_memory="Release after the remaining scope is verified.")
            child = engine.agents["/project"]
            goal, partial = [task["id"] for task in engine.work.states[child.path].tasks]
            self.assertIn(f"#{goal} assignment pending delivery (full goal)", reply)
            self.assertIn("Full goal: Release the complete project.", engine.work.assignment_text(child, goal))
            receiver = WorkspaceTools(engine, child, task_cutoff=partial)
            with self.assertRaisesRegex(ToolError, "Keep the goal open"):
                receiver.compact("The complete result.", completed_task_ids=[goal])
            before = engine.wait_for_changes(None, 0)
            self.assertEqual(before["projects"]["project"]["goal_task_id"], goal)
            receiver.compact("The first slice is verified.", completed_task_ids=[partial])
            after = engine.wait_for_changes(before["cursor"], 0)
            self.assertTrue(after["changed"])
            self.assertEqual(after["projects"]["project"]["goal_task_id"], goal)
            self.assertIsNotNone(after["projects"]["project"]["own_delivery_row"])
            self.assertEqual([t["id"] for t in engine.work.states[child.path].tasks], [goal])
            self.assertNotEqual(engine.status(child), "done")
            statement = {"content": "The first slice is complete."}
            self.assertTrue(engine.after_turn(child, statement, [], False, partial, False))
            self.assertIn("stays open", child.rows[-1]["content"])
            self.assertIn("in your next reply, without tools", child.rows[-1]["content"])
            blocked = {"content": "Publication needs approval from the rights holder."}
            self.assertFalse(engine.after_turn(child, blocked, [], False, partial, False))
            self.assertEqual(child.summary, blocked["content"])
            self.assertTrue(engine.work.active(child.path))
        engine.close()

        model_reply = {"role": "assistant", "content": "", "tool_calls": [
            call("complete", "compact", compact="Published the project and checked its normal entry point.",
                 completed_task_ids=[goal], goal_achieved=True)
        ]}
        restored = self.harness(model_reply, hold=True)
        root, child = (restored.agents[path] for path in ("/", "/project"))
        with restored.changed:
            child.grace_due = child.due = None
            self.assertTrue(restored.work.states[child.path].tasks[0]["goal"])
            self.assertNotEqual(restored.status(child), "done")
            with self.assertRaisesRegex(ToolError, "on its own"):
                WorkspaceTools(restored, child, single_call=False).compact("Too early.", completed_task_ids=[goal])
            restored.work.memory(child, "publication", "Confirm the release published.", 500, 1, "")
            with self.assertRaisesRegex(ToolError, "dependencies"):
                WorkspaceTools(restored, child).compact("Too early.", completed_task_ids=[goal])
            restored.work.memory(child, "publication", "", 0, 0, "")
            with self.assertRaisesRegex(ToolError, "goal stays open"):
                WorkspaceTools(restored, child).compact("Goal is unmet.", completed_task_ids=[goal])
            self.assertEqual([task["id"] for task in restored.work.states[child.path].tasks], [goal])
            follow = restored.perform_turn(child, restored.messages(child), len(child.rows), cutoff=partial)
            self.assertFalse(follow)
            self.assertEqual(restored.status(child), "done")
            self.assertNotIn("goal_task_id", restored.wait_for_changes(None, 0)["projects"]["project"])
            deliveries = [r for r in root.rows if r.get("kind") == "task_delivery"]
            self.assertEqual([r["task_ids"] for r in deliveries], [[partial], [goal]])
            self.assertTrue(deliveries[0]["partial_delivery"])
            self.assertFalse(deliveries[1].get("partial_delivery", False))
        restored.close()

        final = self.harness(hold=True)
        self.assertEqual(final.status(final.agents["/project"]), "done")

    def test_completion_marker_setting_rejects_an_ephemeral_project_scope(self):
        with patch.dict(os.environ, {"PRAXIS2_REQUIRE_PROJECT_COMPLETION_MARKER": "1"}):
            with self.assertRaisesRegex(ToolError, "requires persistent project scope"):
                Harness(self.folder.name, ScriptedModel(()), hold=True)

    def test_portfolio_goal_requires_a_completion_marker_in_the_cited_project_commit(self):
        def git(directory, *args):
            return subprocess.check_output(["git", "-C", str(directory), "-c", "user.name=Test",
                                            "-c", "user.email=test@example.com", *args], text=True).strip()

        project = Path(self.folder.name) / "project"
        project.mkdir()
        with patch.dict(os.environ, {"PRAXIS2_REQUIRE_PROJECT_COMPLETION_MARKER": "1"}):
            engine = Harness(self.folder.name, ScriptedModel(()), hold=True, projects=(".", "project"),
                             resume_project_scope=True)
        self.addCleanup(engine.close)
        root = engine.agents["/"]
        git(root.directory, "init", "-q")
        (root.directory / "COMPLETION.md").write_text("Portfolio marker\n")
        git(root.directory, "add", "COMPLETION.md")
        git(root.directory, "commit", "-qm", "Record the portfolio")
        portfolio_commit = git(root.directory, "rev-parse", "HEAD")
        with engine.changed:
            WorkspaceTools(engine, root).tasks([
                {"path": "project", "task": "Release the complete project.", "goal": True},
                {"path": "project", "task": "Review the first slice."},
            ], own_memory="Review the candidate release.")
            child = engine.agents["/project"]
            goal, partial = [task["id"] for task in engine.work.states[child.path].tasks]
            receiver = WorkspaceTools(engine, child)
            specs = {agent.path: next(spec["function"] for spec in engine.tool_specs(agent)
                                      if spec["function"]["name"] == "compact") for agent in (root, child)}
            self.assertIn("completion_commit", specs[child.path]["parameters"]["properties"])
            self.assertNotIn("completion_commit", specs[root.path]["parameters"]["properties"])
            receiver.compact("The first slice is verified.", completed_task_ids=[partial])
            with self.assertRaisesRegex(ToolError, "full Git commit ID"):
                receiver.compact("The complete result.", completed_task_ids=[goal], goal_achieved=True)
            with self.assertRaisesRegex(ToolError, "own Git repository"):
                receiver.compact("The complete result.", completed_task_ids=[goal], goal_achieved=True, completion_commit=portfolio_commit)
            git(project, "init", "-q")
            git(project, "commit", "-qm", "Create the project", "--allow-empty")
            old_commit = git(project, "rev-parse", "HEAD")
            (project / "COMPLETION.md").write_text("Project marker\n")
            with self.assertRaisesRegex(ToolError, "regular COMPLETION.md"):
                receiver.compact("The complete result.", completed_task_ids=[goal], goal_achieved=True, completion_commit=old_commit)
            self.assertEqual(engine.wait_for_changes(None, 0)["projects"]["project"]["goal_task_id"], goal)
            self.assertNotEqual(engine.status(child), "done")
            git(project, "add", "COMPLETION.md")
            git(project, "commit", "-qm", "Record the completed project")
            commit = git(project, "rev-parse", "HEAD")
            with self.assertRaisesRegex(ToolError, "remote-tracking branch"):
                receiver.compact("The complete result.", completed_task_ids=[goal], goal_achieved=True, completion_commit=commit)
            self.assertEqual(engine.wait_for_changes(None, 0)["projects"]["project"]["goal_task_id"], goal)
            remote = root.directory / "published.git"
            git(root.directory, "init", "--bare", "-q", str(remote))
            git(project, "remote", "add", "origin", str(remote))
            git(project, "push", "-q", "origin", "HEAD:refs/heads/main")
            engine.model.expected = iter([{"role": "assistant", "content": "", "tool_calls": [
                call("complete", "compact", compact="Published the project and checked its normal entry point.",
                     goal_achieved=True, completion_commit=commit),
            ]}])
            child.grace_due = child.due = None
            self.assertFalse(engine.perform_turn(child, engine.messages(child), len(child.rows), cutoff=partial))
            self.assertEqual(engine.status(child), "done")
            self.assertTrue(any(r.get("delivery", {}).get("completion_commit") == commit for r in child.rows))
            receipt, = [r for r in root.rows if r.get("kind") == "task_delivery"
                        and r.get("completion_commit") == commit]
            self.assertIn(f"Completion candidate: {commit}", receipt["content"])
            self.assertIn("before archiving", receipt["content"])
        engine.close()
        with patch.dict(os.environ, {"PRAXIS2_REQUIRE_PROJECT_COMPLETION_MARKER": "1"}):
            with closing(Harness(self.folder.name, ScriptedModel(()), hold=True, resume_project_scope=True)) as restored:
                self.assertEqual(restored.status(restored.agents["/project"]), "done")
                project, = restored.schedule_projects(restored.agents["/"], None, "")["projects"]
                self.assertEqual(project["last_goal_commit"], commit)
                self.assertNotIn("open_goal", project)
                self.assertIn(commit[:12], WorkspaceTools(restored, restored.agents["/"]).tasks([]))

    def test_portfolio_slice_cannot_mark_a_project_without_a_full_goal_done(self):
        (Path(self.folder.name) / "project").mkdir()
        settings = {"hold": True, "projects": (".", "project"), "resume_project_scope": True}
        reply = {"role": "assistant", "content": "The first slice is verified."}
        with patch.dict(os.environ, {"PRAXIS2_REQUIRE_PROJECT_COMPLETION_MARKER": "1"}):
            with closing(Harness(self.folder.name, ScriptedModel((reply, reply)), **settings)) as engine:
                root = engine.agents["/"]
                dispatched = WorkspaceTools(engine, root).tasks([
                    {"path": "project", "task": "Review the first slice."},
                ], own_memory="Review the first result.")
                self.assertIn("full project goal not recorded", dispatched)
                child = engine.agents["/project"]
                cutoff = engine.work.sequence
                with engine.changed:
                    child.due = child.grace_due = None
                    self.assertTrue(engine.perform_turn(child, engine.messages(child), len(child.rows), cutoff=cutoff))
                    confirmation, = [r for r in child.rows if r.get("kind") == "work_confirm"]
                    self.assertIn("The project needs a recorded full goal", confirmation["content"])
                    child.due = child.grace_due = None
                    self.assertFalse(engine.perform_turn(child, engine.messages(child), len(child.rows), cutoff=cutoff))
                    self.assertFalse(engine.work.active(child.path))
                    self.assertEqual(engine.agent_states()[child.path]["status_reason"], "goal_required")
                    self.assertIn("goal_required", WorkspaceTools(engine, root).tasks([]))
                    project, = engine.schedule_projects(root, None, "")["projects"]
                    self.assertFalse(project["goal_recorded"])
                    receipt, = [entry for entry in root.rows if entry.get("kind") == "task_delivery"]
                    self.assertTrue(receipt["partial_delivery"])
                    self.assertIn("Record the full project goal", receipt["content"])
            with closing(Harness(self.folder.name, ScriptedModel(()), **settings)) as restored:
                child = restored.agents["/project"]
                self.assertEqual(restored.status(child), "pause")
                self.assertEqual(restored.agent_states()[child.path]["status_reason"], "goal_required")

    def test_only_first_project_goal_is_protected_and_old_duplicate_stays_an_assignment(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "project").mkdir()
        first = {"path": "project", "task": "Deliver the project.", "goal": True}
        second = {"path": "project", "task": "Repair the reproduction command."}
        duplicate = {**second, "goal": True}
        with engine.changed:
            tools = WorkspaceTools(engine, root)
            with self.assertRaisesRegex(ToolError, "Provide one full goal"):
                tools.tasks([first, duplicate], own_memory="Review the release.")
            self.assertNotIn("/project", engine.agents)
            tools.tasks([first, second], own_memory="Review the release.")
            child = engine.agents["/project"]
            state = engine.work.states[child.path]
            goal, repair = [task["id"] for task in state.tasks]
            with self.assertRaisesRegex(ToolError, f"already has full goal #{goal}"):
                tools.tasks([duplicate])
            # Simulate a journal written before dispatch checked this invariant.
            state.tasks[-1]["goal"] = True
            engine.work.save((child.path,))
        engine.close()

        restored = self.harness(hold=True)
        root, child = (restored.agents[path] for path in ("/", "/project"))
        with restored.changed:
            state = restored.work.states[child.path]
            self.assertEqual([task["id"] for task in state.tasks], [goal, repair])
            self.assertEqual(state.goal["id"], goal)
            self.assertNotIn("goal", state.tasks[-1])
            self.assertIn(f"goal #{goal}; assignment #{repair}", WorkspaceTools(restored, root).tasks([]))
            WorkspaceTools(restored, child).compact("The repair now works.", completed_task_ids=[repair])
            self.assertEqual(restored.work.states[child.path].goal["id"], goal)
            self.assertNotEqual(restored.status(child), "done")

    def test_compact_completes_only_selected_assignments_and_recovers_delivery(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.dispatch_tasks(root, [{"path": "child", "task": "First work"}],
                                  compact="Parent memory", structured=True)
            engine.dispatch_tasks(root, [{"path": "child", "task": "Second work"}], structured=True)
            child = engine.agents["/child"]
            first, second = [task["id"] for task in engine.work.states[child.path].tasks]
            tools = WorkspaceTools(engine, child, task_cutoff=second)
            engine.dispatch_tasks(root, [{"path": "child", "task": "Arrived later"}], structured=True)
            third = engine.work.states[child.path].tasks[-1]["id"]
            engine.work.memory(child, "recheck", "Keep the reminder.", 500, 1, "")
            with self.assertRaisesRegex(ToolError, r"unavailable for completion.*New or revised after the turn began"):
                engine.invoke(child, tools, "late", "compact", {
                    "compact": "No completion.", "completed_task_ids": [third]})
            with patch.object(engine.work, "save", side_effect=OSError("interrupted save")):
                with self.assertRaisesRegex(OSError, "interrupted save"):
                    engine.invoke(child, tools, "partial", "compact", {
                        "compact": "Second work passed the independent check.", "completed_task_ids": [second]})
        engine.close()
        for _ in range(2):
            engine = self.harness(hold=True)
            root = engine.agents["/"]
            child = engine.agents["/child"]
            state = engine.work.states[child.path]
            self.assertEqual([task["id"] for task in state.tasks], [first, third])
            self.assertIn("recheck", state.memories)
            deliveries = [entry for entry in root.rows if entry.get("kind") == "task_delivery"]
            self.assertEqual([entry["task_ids"] for entry in deliveries], [[second]])
            self.assertIn("child's working memory", engine.project_task_delivery(deliveries[0]))
            engine.set_scheduling_projects(str(engine.root), ["."])
            status = engine.agent_states()[child.path]
            self.assertEqual((status["status"], status["status_reason"]), ("pause", "scope"))
            self.assertEqual([task["id"] for task in state.tasks], [first, third])
            engine.close()

    def test_delivery_releases_notes_after_saving_memory_and_recovers_stale_note_file(self):
        engine = self.harness()
        root = engine.agents["/"]
        with engine.changed:
            engine.draining = True
            engine.user_input(root.path, "Finish the checks.", track_task=True)
            engine.work.memory(root, "finding", "Why the old check failed.", 0, 0, "Keep during review.")
            path = root.log_file.parent / "memory.json"
            stale_memory = path.read_bytes()
            self.assertTrue(engine.after_turn(root, {"content": "Ready."}, [], False,
                                              engine.work.sequence, False))
            self.assertIn("notes will be released", root.rows[-1]["content"].lower())
            self.assertFalse(engine.after_turn(root, {"content": "The old check read stale input."}, [], False,
                                               engine.work.sequence, False))
            self.assertEqual(engine.work.view(root)["memories"], [])
            checkpoint = next(r for r in root.rows if r.get("released_memories"))
            self.assertEqual(checkpoint["snapshot"]["work"]["memories"], [])
            self.assertEqual(checkpoint["released_memories"][0]["reason"], "Keep during review.")
        engine.close()

        path.write_bytes(stale_memory)
        reopened = self.harness()
        root = reopened.agents["/"]
        self.assertEqual(root.summary, "The old check read stale input.")
        self.assertEqual(reopened.work.view(root)["memories"], [])

    def test_history_context_counts_lines_across_rows(self):
        engine = self.harness()
        root = engine.agents["/"]
        with engine.changed:
            engine.append(root, [row("user", "\n".join(f"old {i}" for i in range(1, 11))),
                                 row("assistant", "line one\nline two\nneedle\nafter")])
        text = WorkspaceTools(engine, root).history(pattern="needle", context_before=10, context_after=2)
        self.assertNotIn("old 3", text)
        self.assertIn("old 4", text)
        self.assertIn("after", text)
        self.assertEqual(len(text.splitlines()), 11)

    def test_tool_field_errors_guide_correction_before_effects(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        target = root.directory / "notes.txt"
        target.write_text("a.b\n", encoding="utf-8")
        replacements = [{"pattern": "a.b", "replacement": "c.d"}]
        with self.assertRaisesRegex(ToolError, r'Put it inside each applicable "replacements" item'):
            engine.invoke(root, tools, "bad-edit", "edit",
                          {"file": "notes.txt", "replacements": replacements, "literal": True})
        self.assertEqual(target.read_text(encoding="utf-8"), "a.b\n")
        with self.assertRaisesRegex(ToolError, r'Use "globs" as an array'):
            engine.invoke(root, tools, "bad-grep", "grep", {"globS": ["notes.txt"], "pattern": r"a\.b"})
        with self.assertRaisesRegex(ToolError, r'soft_timeout_s.*process keeps running'):
            engine.invoke(root, tools, "bad-process", "process",
                          {"name": "status", "argv": ["python"], "timeout_s": 3})
        self.assertFalse(engine.processes.running)
        replacements[0]["literal"] = True
        engine.invoke(root, tools, "edit", "edit", {"file": "notes.txt", "replacements": replacements})
        self.assertEqual(target.read_text(encoding="utf-8"), "c.d\n")
        engine.invoke(root, tools, "append", "write", {"file": "notes.txt", "append": "Legacy\n"})
        self.assertEqual(target.read_text(encoding="utf-8"), "c.d\nLegacy\n")
        for method in (WorkspaceTools.compact, WorkspaceTools.tasks, WorkspaceTools.process):
            wait = declare_function(method)["function"]["parameters"]["properties"]["wait_for_event"]
            self.assertEqual(wait["type"], "boolean")
            self.assertIs(wait["default"], False)

    def test_history_date_search_keeps_context_and_out_of_order_matches_after_restart(self):
        def entry(role, content, seconds):
            return row(role, content, time=f"2026-11-20T09:12:{seconds:02d}+08:00")

        with patch.object(Trajectory, "PAGE_SIZE", 4):
            engine = self.harness()
            root = engine.agents["/"]
            with engine.changed:
                engine.append(root, [entry("user", "distant", 0), entry("user", "outside needle", 1),
                                     entry("user", "previous one\nprevious two", 2), entry("_meta", "hidden", 3),
                                     entry("assistant", "needle on boundary\nafter", 10), entry("user", "bridge", 5),
                                     entry("user", "nearer needle", 11), entry("user", "more recent append", 6),
                                     entry("user", "last append", 7)])
            options = {"since": "2026-11-20T01:12:10Z", "pattern": "needle", "context_before": 3, "context_after": 2}
            original = WorkspaceTools(engine, root).history(**options)
            self.assertIn("previous one", original)
            self.assertIn("previous two", original)
            self.assertIn("needle on boundary", original)
            self.assertIn("nearer needle", original)
            self.assertNotIn("outside needle", original)
            engine.close()

            reopened = self.harness()
            tools = WorkspaceTools(reopened, reopened.agents["/"])
            self.assertEqual(tools.history(**options), original)
            self.assertEqual(tools.history(**{**options, "since": "2026-11-20T01:12:12Z"}), "(no matching history)")
            with self.assertRaisesRegex(ToolError, "full ISO date"):
                tools.history(since="11-20 09:12")

    def test_feedback_accepts_multiple_components_and_requires_title(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("feedback-1", "feedback", tool="tree", harness=True, name="Filtered outputs",
                 content="The filtered directory looked empty.")]}, {"role": "assistant", "content": "Recorded"})
        root = engine.agents["/"]
        engine.user_input("/", "Record the problem.")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        _, feedback = root.feedback[-1]
        self.assertEqual((feedback["tool"], feedback["harness"], feedback["name"]),
                         ("tree", True, "Filtered outputs"))
        with self.assertRaisesRegex(ToolError, "nonempty title"):
            engine.invoke(root, WorkspaceTools(engine, root), "wrong", "feedback",
                          {"tool": "tree", "content": "No title."})

    def test_tasks_resolve_paths_from_the_calling_agent(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "Child" / "dir").mkdir(parents=True)
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "./Child", "task": "Check outputs"}], compact="Context")
            child = engine.agents["/Child"]
            with self.assertRaises(ToolError):
                engine.resolve_agent_path(root, "/Child")
            with self.assertRaises(ToolError):
                engine.resolve_agent_path(child, "/")
            self.assertEqual(engine.resolve_agent_path(root, str(child.directory)), child.path)
            spellings = [{}, {"path": None}, {"path": ""}, {"path": ".."}, {"path": "dir/../.."},
                         {"path": str(root.directory)}]
            if os.name == "nt":
                spellings.append({"path": str(root.directory).swapcase()})
            for choice in spellings:
                self.assertEqual(engine.resolve_agent_path(child, choice.get("path"), default_parent=True), "/")

    def test_parent_location_can_be_several_directory_levels_up(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "packages" / "core").mkdir(parents=True)
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "packages/core", "task": "Check outputs"}], compact="Context")
            child = engine.agents["/packages/core"]
            self.assertEqual(engine.resolve_agent_path(child, None, default_parent=True), "/")
            self.assertEqual(engine.resolve_agent_path(child, ".."), "/packages")
            self.assertEqual(engine.resolve_agent_path(child, "../.."), "/")
            assignment = next(row for row in child.rows if row.get("kind") == "task_assignment")
            self.assertEqual(assignment["source_relative"], "../..")
            visible = {member["label"] for member in engine.snapshot(child)["agents"]}
            self.assertEqual(visible, {".", "../.."})

    def test_checkpoint_preserves_tasks_and_stops_subtree_bottom_up(self):
        def waiting():
            return {"role": "assistant", "content": "", "tool_calls": [call("c", "compact", summary="Waiting", wait_for_event=True)]}

        engine = self.harness(waiting, waiting, {"role": "assistant", "content": "Checkpoint memory"}, waiting,
                              {"role": "assistant", "content": "Leaf final"},
                              {"role": "assistant", "content": "Branch final"},
                              {"role": "assistant", "content": "Reviewed stop"})
        root = engine.agents["/"]
        (root.directory / "branch" / "leaf").mkdir(parents=True)
        with engine.changed:
            engine.dispatch_tasks(root, [{"path": "branch", "task": "branch work"}], compact="Branch background")
            branch = engine.agents["/branch"]
            engine.work.memory(branch, "review", "Check the branch draft", 60, 1, "deadline")
        self.wait_for(lambda: not branch.active and branch.summary is not None)
        with engine.changed:
            engine.dispatch_tasks(branch, [{"path": "leaf", "task": "leaf work"}], compact="Leaf background")
            leaf = engine.agents["/branch/leaf"]
            engine.work.memory(leaf, "review", "Check the leaf draft", 60, 1, "deadline")
        self.wait_for(lambda: not leaf.active and leaf.summary is not None)
        engine.dispatch_tasks(root, [{"path": "branch", "task": "/compact"}])
        self.wait_for(lambda: len(engine.model.messages) >= 4 and not branch.active)
        self.assertEqual(engine.work.view(branch)["tasks"][0]["task"], "branch work")
        self.assertEqual(engine.model.tool_names[2], set())
        self.assertIn("branch work", self.harness_message(engine, 2))
        self.assertIn("branch work", self.harness_message(engine, 3))
        engine.dispatch_tasks(root, [{"path": "branch", "task": "/decommission"}])
        self.assertTrue(engine.wait_for_idle(7)["idle"])
        self.assertEqual(engine.model.tool_names[4:6], [set(), set()])
        self.assertEqual(leaf.summary, "Leaf final")
        self.assertEqual(branch.summary, "Branch final")
        self.assertEqual(engine.status(branch), "pause")
        self.assertEqual(engine.status(leaf), "pause")
        self.assertEqual(engine.work.view(leaf)["memories"], [])
        self.assertEqual(WorkspaceTools(engine, root).resolve("branch/leaf"), leaf.directory)
        self.assertTrue(any(r.get("task_status") == "stopped" and r.get("source") == leaf.path for r in branch.rows))
        self.assertFalse(any(r.get("kind") == "memory" and r.get("source") == leaf.path
                             and "Leaf final" in r["content"] for r in branch.rows))
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "branch/leaf", "task": "Resume"}], compact="Context")
            self.assertFalse(engine.work.retired(leaf.path))

    def test_new_task_batch_attaches_multiple_paths(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        for label in ("first", "second"):
            (root.directory / label).mkdir()
        engine.dispatch_tasks(root, [{"path": name, "task": "Check input."}
                                     for name in ("first", "second")], compact="Coordinate the checks.",
                             structured=True)
        self.assertEqual(set(engine.agents), {"/", "/first", "/second"})
        self.assertEqual(sorted(json.loads((root.log_file.parent / "children.json").read_bytes())),
                         ["first", "second"])

    def test_indexed_idle_checkpoint_keeps_active_and_pending_peer_memory_inline(self):
        engine = self.harness()
        engine.index_idle_memory = True
        root = engine.agents["/"]
        for name in ("idle", "active", "pending", "paused"):
            (root.directory / name).mkdir()
        with engine.changed:
            engine.attach_subtrees([root.directory / name for name in ("idle", "active", "pending", "paused")], root)
            idle = engine.agents["/idle"]
            active = engine.agents["/active"]
            pending = engine.agents["/pending"]
            paused = engine.agents["/paused"]
            for child in (idle, active, pending, paused):
                engine.compact(child, f"Checkpoint from {child.path}", engine.snapshot(child))
            engine.scheduling_projects = frozenset({"/"})
            paused.due = time.monotonic() + 3600
            active.turn_started_ms = 100
            root.pending.append(row("user", "Unread event", kind="memory", source=pending.path,
                                    version=pending.summary_version))
            snapshot = engine.snapshot(root)
            root.pending.pop()
            projection = engine.context_text(root.path, snapshot)
            self.assertIn(f'"idle" {idle.summary_version}', projection)
            self.assertNotIn(idle.summary, projection)
            self.assertIn(f'"paused" {paused.summary_version}', projection)
            self.assertNotIn(paused.summary, projection)
            self.assertIn(active.summary, projection)
            self.assertIn(pending.summary, projection)
            self.assertEqual(WorkspaceTools(engine, root).history(agent_path="idle",
                             checkpoint_version=idle.summary_version), idle.summary)
            engine.compact(root, "Resume using peer references.", snapshot)
            indexed_projection = engine.messages(root)[1]["content"]
            engine.index_idle_memory = False
            self.assertIn(idle.summary, engine.context_text(root.path, engine.snapshot(root)))

        engine.close()
        resumed = self.harness(hold=True)
        root = resumed.agents["/"]
        self.assertEqual(resumed.messages(root)[1]["content"], indexed_projection)
        self.assertEqual(WorkspaceTools(resumed, root).history(agent_path="idle",
                         checkpoint_version=idle.summary_version), idle.summary)

    def test_history_reads_exact_published_checkpoint_from_visible_peer(self):
        engine = self.harness()
        root = engine.agents["/"]
        for name in ("child", "sibling"):
            (root.directory / name).mkdir()
        with engine.changed:
            engine.attach_subtrees([root.directory / "child", root.directory / "sibling"], root)
            child = engine.agents["/child"]
            sibling = engine.agents["/sibling"]
            version = engine.compact(child, "Older published evidence.\nStored detail.", engine.snapshot(child))
            engine.append(child, [row("user", "Private message.")])
            private_row = len(child.rows)
            engine.compact(child, "Newer published evidence.", engine.snapshot(child))

        root_tools = WorkspaceTools(engine, root)
        hit = root_tools.history(pattern="Stored detail", context_before=0, context_after=0)
        self.assertIn('| peer checkpoint "child" | Stored detail.', hit)
        self.assertNotIn("Older published evidence.", hit)
        args = {"agent_path": "child", "checkpoint_version": version}
        self.assertEqual(engine.invoke(root, root_tools, "checkpoint", "history", args),
                         "Older published evidence.\nStored detail.")
        self.assertEqual(root_tools.history(agent_path="child", limit=1),
                         f"Checkpoint version {child.summary_version}\n\nNewer published evidence.")
        with self.assertRaisesRegex(ToolError, "no saved checkpoint"):
            root_tools.history(agent_path="sibling")
        with self.assertRaisesRegex(ToolError, "No saved checkpoint"):
            root_tools.history(agent_path="child", checkpoint_version=private_row)
        with self.assertRaisesRegex(ToolError, "outside your visible context"):
            WorkspaceTools(engine, sibling).history(agent_path="../child", checkpoint_version=version)
        excerpt = root_tools.history(**args, limit=1)
        self.assertTrue(excerpt.startswith("Older published evidence.\n[truncated: 1 more lines."))
        self.assertNotIn("Stored detail.", excerpt)
        with self.assertRaisesRegex(ToolError, "without search filters"):
            root_tools.history(**args, pattern="Private")

    def test_retired_agent_is_visible_without_consuming_depth(self):
        engine = self.harness()
        engine.index_idle_memory = True
        engine.up_depth = engine.down_depth = 1
        root = engine.agents["/"]
        (root.directory / "branch" / "leaf").mkdir(parents=True)
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "branch", "task": "Branch work"}], compact="Root memory")
            branch = engine.agents["/branch"]
            engine.dispatch_tasks(branch, [{"path": "leaf", "task": "Leaf work"}], compact="Branch memory")
            engine.work.states[branch.path].retired = True
            leaf = engine.agents["/branch/leaf"]
            with patch.object(engine, "live_state", side_effect=AssertionError("A memory snapshot needs no live board")):
                visible = engine.snapshot(root)["agents"]
        self.assertEqual([item["path"] for item in visible], ["/", "/branch", "/branch/leaf"])
        self.assertEqual(visible[1]["status"], "decommissioned")
        self.assertEqual(visible[1]["summary"], "Branch memory")
        self.assertEqual([item.path for item in engine.visible_agents(leaf)], ["/branch", "/", "/branch/leaf"])
        self.assertEqual([item.path for item in engine.work.children(root)], [leaf.path])
        self.assertEqual([item.path for item in engine.observers(root)], [leaf.path])
        self.assertEqual([item.path for item in engine.observers(leaf)], [root.path])
        tools = WorkspaceTools(engine, root)
        self.assertEqual(tools.resolve("branch/new.txt"), branch.directory / "new.txt")
        with self.assertRaisesRegex(ToolError, "branch/leaf owns this path"):
            tools.resolve("branch/leaf/new.txt")
        if sys.platform == "win32":
            with self.assertRaisesRegex(ToolError, "branch/leaf owns this path"):
                engine.check_path(root, root.directory / "BRANCH" / "LEAF" / "new.txt")

    def test_snapshot_shows_active_child_assignment_once_at_either_visibility_depth(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "child", "task": "Check the seed file"}],
                                  compact="Root memory", reason="Verify the fixture")
            for depth in (1, 0):
                with self.subTest(depth=depth):
                    engine.down_depth = depth
                    context = engine.context_text(root.path, engine.snapshot(root))
                    self.assertEqual(context.count("Check the seed file"), 1)
                    self.assertEqual(context.count("Verify the fixture"), 1)
                    self.assertIn("child | assigned #", context)

    def test_child_assignment_index_preserves_goal_and_exposes_intermediate_updates_on_request(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        (root.directory / "peer").mkdir()
        original = "Original goal. " + ("Supporting detail. " * 20) + "Keep the original constraint."
        latest = ("Latest result to verify. " + ("Background near the start. " * 25)
                  + "Exact middle evidence. " + ("Background near the end. " * 35)
                  + "Verify the negative control before signing off.")
        with engine.changed:
            engine.draining = True
            for task in (original, "Intermediate constraint.", latest):
                engine.dispatch_tasks(root, [{"path": "child", "task": task}], compact="Plan", reason="Original reason.")
            engine.dispatch_tasks(root, [{"path": "peer", "task": "Independent work."}], compact="Plan")
            child, peer = engine.agents["/child"], engine.agents["/peer"]
            task_id = engine.work.states[child.path].tasks[1]["id"]
            snapshot = root.rows[root.summary_version - 1]["snapshot"]
            child_view = next(item for item in snapshot["work"]["subagents"] if item["path"] == child.path)
            self.assertEqual(child_view["tasks"][1], {"id": task_id})
            context = engine.context_text(root.path, snapshot)
            first_id = child_view["tasks"][0]["id"]
            self.assertIn("Original goal.", context)
            self.assertIn(f"history(task_id={first_id})", context)
            self.assertNotIn("Keep the original constraint.", context)
            self.assertIn("Latest result to verify.", context)
            self.assertIn("Verify the negative control before signing off.", context)
            self.assertNotIn("Exact middle evidence.", context)
            latest_id = child_view["tasks"][-1]["id"]
            self.assertIn(f"history(task_id={latest_id})", context)
            self.assertIn(latest, WorkspaceTools(engine, root).history(task_id=latest_id))
            self.assertIn(latest, engine.context_text(child.path, engine.snapshot(child)))
            self.assertIn(f"earlier assignments | #{task_id}", context)
            self.assertNotIn("Intermediate constraint.", context)
            self.assertIn("Intermediate constraint.", WorkspaceTools(engine, root).history(task_id=task_id))
            self.assertIn("Intermediate constraint.", WorkspaceTools(engine, child).history(task_id=task_id))
            original_receipt = WorkspaceTools(engine, root).history(task_id=first_id)
            self.assertIn(original, original_receipt)
            self.assertIn("Original reason.", original_receipt)
            receipt = next(item for item in [*child.rows, *child.pending] if item.get("task_id") == first_id)
            self.assertIn(original, receipt["content"])
            with self.assertRaisesRegex(ToolError, "unavailable"):
                WorkspaceTools(engine, peer).history(task_id=task_id)

    def test_clarification_keeps_assignment_and_survives_restart_during_generation(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.dispatch_tasks(root, [{"path": "child", "task": "Audit the original checkout."}],
                                  compact="Review the user's outcome.", structured=True)
            child = engine.agents["/child"]
            original, = engine.work.states[child.path].tasks
            cutoff = engine.work.sequence
            child.turn_started_ms = 1
            note = "The private recovery already passed. Keep the checkout."
            clarification = [{"path": "child", "clarify_task_id": original["id"], "task": note}]
            workspace = WorkspaceTools(engine, root)
            self.assertIn(f"#{original['id']}", workspace.tasks(clarification))
            workspace.tasks(clarification)
            revised, = engine.work.states[child.path].tasks
            self.assertEqual(revised["id"], original["id"])
            self.assertEqual(revised["time"], original["time"])
            self.assertIn(note, workspace.history(task_id=original["id"]))
            self.assertEqual(sum(entry.get("kind") == "task_clarification" for entry in child.pending), 1)
            with self.assertRaisesRegex(ToolError, "no open full project goal"):
                WorkspaceTools(engine, child).compact("No IDs supplied.", goal_achieved=True)
            with self.assertRaisesRegex(ToolError, "unavailable for completion in this turn.*revised after"):
                engine.work.finish_selected(child, [original["id"]], cutoff, "Stale result.",
                                            engine.snapshot(child), "", single_call=True)
        engine.close()

        for _ in range(2):
            with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as reopened:
                child = reopened.agents["/child"]
                task, = reopened.work.states[child.path].tasks
                self.assertEqual(task["id"], original["id"])
                self.assertIn(note, task["task"])
                self.assertEqual(sum(entry.get("kind") == "task_clarification" for entry in child.rows), 1)
                self.assertIsNotNone(child.wake_at)
                messages = reopened.messages(child)
                self.assertTrue(any(note in str(message.get("content")) for message in messages))

    def test_clarification_retry_repairs_issuer_copy_after_write_failure(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            workspace = WorkspaceTools(engine, root)
            workspace.tasks([{"path": "child", "task": "Audit the original."}], own_memory="Review the audit.")
            task, = engine.work.states["/child"].tasks
            note = "The original stays in place."
            request = [{"path": "child", "clarify_task_id": task["id"], "task": note}]
            with patch.object(engine.work.store, "save", side_effect=OSError("issuer write failed")):
                with self.assertRaisesRegex(OSError, "issuer write failed"):
                    workspace.tasks(request)
        engine.close()
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as reopened:
            root, child = reopened.agents["/"], reopened.agents["/child"]
            workspace = WorkspaceTools(reopened, root)
            with reopened.changed:
                workspace.tasks(request)
                self.assertEqual(sum(entry.get("kind") == "task_clarification" for entry in child.rows), 1)
                saved, = reopened.work.store.data["states"]["/"]["delegations"]
                self.assertEqual(saved["id"], task["id"])
                self.assertIn(note, saved["task"])

    def test_first_dispatch_projects_current_parent_checkpoint_and_tasks_once(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.compact(root, "Previous parent plan.", engine.snapshot(root))
            WorkspaceTools(engine, root).tasks([{"path": "child", "task": "Confirm the outcome."}],
                                               own_memory="Current parent decision.")
            child = engine.agents["/child"]
            before_update = engine.messages(child)
            self.assertIn("Current parent decision.", before_update[1]["content"])
            self.assertIn("Confirm the outcome.", before_update[1]["content"])
            self.assertEqual(len(before_update), 2)
            self.assertNotIn("Previous parent plan.", str(before_update))
            self.assertTrue(any(r.get("kind") == "task_assignment" for r in child.rows))
            self.assertTrue(any(r.get("kind") == "memory" for r in child.rows))
            engine.compact(root, "Later parent decision.", engine.snapshot(root))
            with_update = engine.messages(child)
            self.assertEqual(with_update[:2], before_update)
            self.assertEqual(len(with_update), 3)
            self.assertIn("Later parent decision.", with_update[2]["content"])
        engine.close()
        reopened = self.harness(hold=True)
        self.assertEqual(reopened.messages(reopened.agents["/child"]), with_update)

    def test_fresh_context_orders_saved_memory_and_assignments_by_time(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.draining = True
            engine.user_input(root.path, "Private parent assignment.", track_task=True)
            engine.work.memory(root, "parent-note", "Private parent note.", 0, 0, "")
            engine.dispatch_tasks(root, [{"path": "child", "task": "Check the seed file"}],
                                  compact="Root memory")
            child = engine.agents["/child"]
            snapshot = engine.snapshot(child)
            parent_memory = next(member for member in snapshot["agents"] if member["path"] == root.path)
            parent_memory["summary_time"] = "2020-01-01T00:00:00+00:00"
            snapshot["work"]["tasks"][0]["time"] = 1_700_000_000
            engine.compact(child, "Child memory", snapshot)
            context = engine.messages(child)[1]["content"]
            self.assertLess(context.index("Root memory"), context.index("Check the seed file"))
            self.assertLess(context.index("Check the seed file"), context.index("Child memory"))
            self.assertEqual(context.count("Check the seed file"), 1)
            self.assertNotIn("Private parent assignment.", context)
            self.assertNotIn("Private parent note.", context)
            snapshot.pop("timeline")
            previous = engine.context_text(child.path, snapshot, "Child memory")
            self.assertGreater(previous.index("Check the seed file"), previous.index("Root memory"))
            next(member for member in snapshot["agents"] if member["path"] == child.path)["status"] = "wait"
            self.assertIn("You (.) [wait]", engine.context_text(child.path, snapshot, "Child memory"))

    def test_checkpoint_queued_during_delivery_confirmation_keeps_assignment_open(self):
        confirming = threading.Event()
        release = threading.Event()

        def interrupted_confirmation():
            confirming.set()
            if not release.wait(5):
                raise AssertionError("Checkpoint command was not submitted")
            return {"role": "assistant", "content": "Premature final memory"}

        engine = self.harness({"role": "assistant", "content": "Ready to deliver"}, interrupted_confirmation,
                              {"role": "assistant", "content": "Checkpoint memory"},
                              {"role": "assistant", "content": "Ready after checkpoint"},
                              {"role": "assistant", "content": "Actual final memory"},
                              {"role": "assistant", "content": "Reviewed delivery"})
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        engine.dispatch_tasks(root, [{"path": "child", "task": "Original assignment"}], compact="Background")
        try:
            self.assertTrue(confirming.wait(5))
            engine.dispatch_tasks(root, [{"path": "child", "task": "/compact"}])
        finally:
            release.set()
        self.assertTrue(engine.wait_for_idle(8)["idle"])
        self.assertEqual(engine.model.tool_names[2], set())
        self.assertIn("Original assignment", self.harness_message(engine, 2))
        deliveries = [r for r in root.rows if r.get("kind") == "task_delivery"]
        self.assertEqual(len(deliveries), 1)
        self.assertIn("Actual final memory", deliveries[0]["content"])

    def test_stop_collects_process_output_and_keeps_tasks_appended_after_stop(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()

        def answer(messages, tools, **kwargs):
            body = "\n".join(str(message["content"]) for message in messages)
            if messages[0]["content"] == engine.system_prompt(root):
                reply = {"role": "assistant", "content": "Reviewed"}
            elif not tools:
                self.assertNotIn("New assignment after stop", body)
                reply = {"role": "assistant", "content": "Stopped with a partial result"}
            elif "Delivery checkpoint" in body:
                reply = {"role": "assistant", "content": "New result"}
            elif "New assignment after stop" in body:
                reply = {"role": "assistant", "content": "Finished new assignment"}
            else:
                reply = {"role": "assistant", "content": "", "tool_calls":
                         [call("c", "compact", summary="Old work waiting", wait_for_event=True)]}
            return reply, {"prompt_tokens": 100}

        with patch.object(engine.model, "complete", side_effect=answer):
            with engine.changed:
                engine.dispatch_tasks(root, [{"path": "child", "task": "Old assignment"}], compact="Context")
                child = engine.agents["/child"]
                engine.work.memory(child, "review", "Check the old result", 60, 1, "deadline")
            self.wait_for(lambda: child.summary == "Old work waiting" and not child.active)
            engine.processes.start(child, "process", WorkspaceTools(engine, child),
                                   [sys.executable, "-u", "-c", "import time; print('partial'); time.sleep(30)"])
            record = next(iter(engine.processes.running.values()))
            self.wait_for(lambda: Path(record["output"]).read_text().strip() == "partial", timeout=15)
            with engine.changed:
                engine.dispatch_tasks(root, [{"path": "child", "task": "/idle"}])
                engine.dispatch_tasks(root, [{"path": "child", "task": "New assignment after stop"}], compact="Updated")
            self.assertTrue(engine.wait_for_idle(8)["idle"])
        deliveries = [r for r in root.rows if r.get("kind") == "task_delivery"]
        self.assertEqual([r["task_status"] for r in deliveries], ["stopped", "delivered"])
        self.assertIn("Old assignment", deliveries[0]["content"])
        self.assertNotIn("New assignment after stop", deliveries[0]["content"])
        self.assertTrue(any(r.get("kind") == "process" and "partial" in r["content"] for r in child.rows))
        stop_checkpoint = next(r for r in child.rows if r.get("role") == "compact"
                               and r["content"] == "Stopped with a partial result")
        self.assertEqual(stop_checkpoint["snapshot"]["work"]["tasks"], [])

    def test_work_without_due_actions_does_not_probe_directories(self):
        engine = self.harness()
        root = engine.agents["/"]
        with engine.changed:
            engine.draining = True
            engine.user_input(root.path, "Review the build.", track_task=True)
            engine.work.deliver()
            self.assertFalse(engine.work.outbox)
            engine.work.memory(root, "format", "Review text output.", 0, 0, "")
            with patch.object(Path, "is_dir", side_effect=AssertionError("unexpected directory probe")):
                self.assertEqual(engine.work.tick(), [])
                self.assertIsNone(engine.work.next_timer())

            engine.work.memory(root, "check-in", "Check the build result.", 60, 1, "")
            deadline = engine.work.states[root.path].memories["check-in"]["due"]
            with patch.object(Path, "is_dir", side_effect=AssertionError("timer is not due")):
                self.assertEqual(engine.work.tick(), [])
            self.assertEqual(engine.work.next_timer(), deadline)

    @unittest.skipIf(os.name == "nt", "Windows prevents moving directories with open locks")
    def test_work_delivery_isolates_a_recipient_with_unavailable_storage(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "child", "task": "Verify the output."}], compact="Context.")
            child = engine.agents["/child"]
            journal = child.log_file.parent
            saved = journal.with_name(".saved-review")
            journal.rename(saved)
            try:
                engine.work.emit(child.path, "First child result.", "process", event_id="first")
                engine.work.emit(root.path, "Independent result.", "process", event_id="independent")
                engine.work.emit(child.path, "Second child result.", "process", event_id="second")
                engine.work.save(())
                engine.work.deliver()
                persisted = json.loads((root.log_file.parent / WorkStore.filename).read_bytes())["outbox"]
                self.assertEqual([event["id"] for event in persisted], ["first", "independent", "second"])
                self.assertFalse(journal.exists())
                self.assertIn("independent", root.work_receipts)
                self.assertNotIn("first", child.work_receipts)
                self.assertNotIn("second", child.work_receipts)
            finally:
                saved.rename(journal)

            append = engine.append
            def fail_child(agent, entries):
                if agent is child:
                    raise OSError("Transient trajectory write error")
                append(agent, entries)

            with patch.object(engine, "append", side_effect=fail_child):
                engine.work.emit(root.path, "Another independent result.", "process", event_id="another")
                engine.work.deliver()
                self.assertIn("another", root.work_receipts)
                self.assertNotIn("first", child.work_receipts)
                self.assertNotIn("second", child.work_receipts)

            engine.work.deliver()
            engine.work.deliver()
            self.assertEqual([r.get("work_id") for r in child.rows if r.get("kind") == "process"],
                             ["first", "second"])
            self.assertFalse(engine.work.outbox)

    def test_work_outbox_and_timer_survive_restart(self):
        engine = self.harness()
        root = engine.agents["/"]
        with engine.changed:
            engine.draining = True
            engine.work.memory(root, "one reminder", "Remember the evidence", 1, 1, "review")
            engine.work.emit("/", "Saved delivery", "task_delivery", "/child")
            engine.work.save()
        engine.close()
        reopened = self.harness({"role": "assistant", "content": "Seen."},
                                {"role": "assistant", "content": "Remembered."})
        self.assertTrue(reopened.wait_for_idle(5)["idle"])
        entries = reopened.agents["/"].rows
        self.assertEqual(sum(r.get("kind") == "task_delivery" for r in entries), 1)
        self.assertEqual(sum(r.get("kind") == "memory_timer" for r in entries), 1)
        self.assertEqual(reopened.work.view(reopened.agents["/"])["memories"], [])

    def test_restart_finishes_delivery_already_saved_in_the_checkpoint(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": "child", "task": "Verify the report"}], compact="Parent plan")
            child = engine.agents["/child"]
            cutoff = engine.work.sequence
            engine.after_turn(child, {"content": "Ready."}, [], False, cutoff, False)
            engine.append(child, [row("_meta", "", kind="usage",
                                      usage={"input_through": len(child.rows), "follow": False})])
            with patch.object(engine.work, "save", side_effect=OSError("interrupted before work journal write")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    engine.after_turn(child, {"content": "Verified report."}, [], False, cutoff, False)
            self.assertEqual(child.summary, "Verified report.")
        engine.close()

        for _ in range(2):
            reopened = Harness(self.folder.name, ScriptedModel([]), hold=True)
            try:
                child = reopened.agents["/child"]
                self.assertFalse(reopened.work.active(child.path))
                self.assertEqual(reopened.status(child), "done")
                self.assertEqual(child.summary, "Verified report.")
                parent_rows = reopened.agents["/"].rows
                deliveries = [r for r in parent_rows if r.get("kind") == "task_delivery"]
                self.assertEqual([r["task_ids"] for r in deliveries], [[cutoff]])
                self.assertIn("Verified report.", deliveries[0]["content"])
                self.assertEqual(sum(r.get("kind") == "work_release" for r in child.rows), 1)
            finally:
                reopened.close()

    def test_withdraw_releases_paused_child_without_a_delivery_or_a_model_turn(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        directory = root.directory / "reader"
        directory.mkdir()
        evidence = directory / "observations.txt"
        evidence.write_text("Earlier review observations.\n", encoding="utf-8")
        with engine.changed:
            engine.draining = True
            engine.user_input("/", "Finish the new review.", track_task=True)
            engine.dispatch_tasks(root, [{"path": "reader", "task": "Review the old edition."}],
                                  compact="Review the current edition.", structured=True)
            child = engine.agents["/reader"]
            task_id = engine.work.states[child.path].tasks[0]["id"]
            engine.work.memory(child, "evidence", "Earlier observations are preserved.", 0, 0, "")
            version = engine.compact(child, "Old work is available for reuse.", engine.snapshot(child))
            child.due = child.grace_due = None
            engine.append(child, [row("_meta", "Model request rejected.", kind="error", paused=True,
                                      input_through=len(child.rows))])
            engine.restore_wake(child)
            self.assertTrue(child.paused)
            engine.after_turn(root, {"content": "The old reader is the only dependency."}, [],
                              False, engine.work.sequence, False)
            self.assertEqual(root.stop_confirmation, "blocked")
            self.assertIn("no runnable dependency", root.rows[-1]["content"])
            self.assertFalse(engine.work.can_wait(root))
            with self.assertRaisesRegex(ToolError, "All direct children with open work are paused"):
                engine.dispatch_tasks(root, [], wait_for_event=True, structured=True)
            before = engine.wait_for_changes(None, 0, path="reader")
            outbox = engine.work.outbox.copy()
            withdrawal = {"path": "reader", "state": "withdraw", "reason": "New edition reviewed."}
            with patch.object(engine.work, "save", side_effect=OSError("journal write interrupted")):
                with self.assertRaisesRegex(OSError, "journal write interrupted"):
                    engine.dispatch_tasks(root, [withdrawal], structured=True)
            self.assertEqual(engine.work.dependencies(root), {"paused_subagents": ["reader"]})
            self.assertEqual(engine.work.outbox, outbox)
        body = {"path": ".", "tasks": [withdrawal]}
        with Server(("127.0.0.1", 0), engine) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                request = Request(f"http://127.0.0.1:{server.server_port}/api/dispatch",
                                  data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
                with patch.object(engine.work, "deliver"):
                    with urlopen(request, timeout=3) as response:  # noqa: S310
                        self.assertIn(f"Withdrew assignments #{task_id} from reader", json.load(response)["targets"])
                    with urlopen(request, timeout=3) as response:  # noqa: S310
                        self.assertIn("no open assignments", json.load(response)["targets"])
            finally:
                server.shutdown()
                serving.join(timeout=3)
        self.assertEqual(engine.work.dependencies(root), {})
        current = engine.wait_for_changes(before["cursor"], 0, path="reader")
        self.assertTrue(current["changed"])
        self.assertEqual(current["projects"]["reader"]["tasks"], [])
        self.assertEqual(current["projects"]["reader"]["delivery_row"], before["projects"]["reader"]["delivery_row"])
        self.assertFalse(any(r.get("kind") == "task_withdrawn" for r in root.rows))
        self.assertEqual(engine.model.messages, [])
        engine.close()

        for _ in range(2):
            with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as reopened:
                root, child = reopened.agents["/"], reopened.agents["/reader"]
                self.assertEqual(reopened.work.dependencies(root), {})
                self.assertIsNone(root.stop_confirmation)
                self.assertEqual(child.summary_version, version)
                self.assertEqual(reopened.work.note(child, "evidence")["content"], "Earlier observations are preserved.")
                self.assertEqual(evidence.read_text(encoding="utf-8"), "Earlier review observations.\n")
                self.assertIn("New edition reviewed.", reopened.work.assignment_text(root, task_id))
                self.assertIn("Review the old edition.", reopened.work.assignment_text(child, task_id))
                self.assertEqual(sum(r.get("kind") == "task_withdrawn" for r in root.rows), 1)
                self.assertEqual(sum(r.get("kind") == "work_withdrawn" for r in child.rows), 1)
                self.assertIsNone(root.last_delivery_row)
                self.assertIsNone(child.own_delivery_row)
                self.assertEqual(reopened.model.messages, [])
        model = ScriptedModel([{"role": "assistant", "content": "The current review is verified."},
                               {"role": "assistant", "content": "The new edition has independent evidence."}])
        with closing(Harness(self.folder.name, model)) as reopened:
            root, child = reopened.agents["/"], reopened.agents["/reader"]
            self.assertTrue(reopened.wait_for_idle(4)["idle"])
            self.assertEqual(len(model.messages), 2)
            self.assertIsNotNone(root.own_delivery_row)
            self.assertIsNone(child.own_delivery_row)
            self.assertTrue(child.paused)
            self.assertIn("New edition reviewed.", str(model.messages[0]))
            self.assertIn("There are no active dependencies.", str(model.messages[1]))
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as reopened:
            root, child = reopened.agents["/"], reopened.agents["/reader"]
            reopened.dispatch_tasks(root, [{"path": "reader", "task": "Review a new edition independently."}],
                                    structured=True, reuse_memory=True)
            self.assertFalse(child.paused)
            assignments = reopened.work.states[child.path].tasks
            self.assertEqual([task["task"] for task in assignments], ["Review a new edition independently."])

    def test_withdraw_rejects_mixed_ownership_live_dependencies_and_interrupted_tools(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "reader" / "helper").mkdir(parents=True)
        (root.directory / "second").mkdir()
        withdraw = {"path": "reader", "state": "withdraw", "reason": "Superseded review."}
        with engine.changed:
            engine.draining = True
            engine.dispatch_tasks(root, [{"path": name, "task": "Review the original."} for name in ("reader", "second")],
                                  compact="Current plan.", structured=True)
            child = engine.agents["/reader"]
            with self.assertRaisesRegex(ToolError, "inside your directory"):
                engine.dispatch_tasks(engine.agents["/second"], [{**withdraw, "path": "../reader"}], structured=True)
            with self.assertRaisesRegex(ToolError, "separate batch"):
                engine.dispatch_tasks(root, [withdraw, {"path": "second", "state": "compact"}], structured=True)
            with self.assertRaisesRegex(ToolError, "scheduled turn"):
                engine.dispatch_tasks(root, [withdraw], structured=True)
            child.paused = True
            child.requires_tool_review = True
            with self.assertRaisesRegex(ToolError, "unresolved tool effects"):
                engine.dispatch_tasks(root, [withdraw], structured=True)
            child.requires_tool_review = False
            engine.dispatch_tasks(child, [{"path": "helper", "task": "Check the reference."}],
                                  compact="Independent review.", structured=True)
            with self.assertRaisesRegex(ToolError, "another Agent"):
                engine.dispatch_tasks(root, [{**withdraw, "path": "reader/helper"}], structured=True)
            with self.assertRaisesRegex(ToolError, "dependent work"):
                engine.dispatch_tasks(root, [withdraw], structured=True)
            engine.work.user_task(child, "Operator-owned research.", "operator")
            with self.assertRaisesRegex(ToolError, "another issuer"):
                engine.dispatch_tasks(root, [withdraw], structured=True)
            self.assertEqual(len(engine.work.states[child.path].tasks), 2)
            self.assertEqual(len(engine.work.states["/reader/helper"].tasks), 1)
            self.assertFalse(any(row.get("kind") == "task_withdrawn" for row in root.rows))

    def test_failed_turn_preparation_releases_wake_for_parent_withdrawal(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "reader").mkdir()
        engine.dispatch_tasks(root, [{"path": "reader", "task": "Review the old edition."}],
                              compact="Review the current edition.", structured=True)
        child = engine.agents["/reader"]
        self.assertIsNotNone(child.wake_at)
        with engine.changed:
            engine.set_active(child, True)
        with patch.object(engine, "run_turn", side_effect=ValueError("Trajectory ended before indexed row 1.")):
            with self.assertLogs("praxis2.runtime", level="ERROR"):
                engine.execute_scheduled_turn(child)
        self.assertTrue(child.paused)
        self.assertIsNone(child.wake_at)
        self.assertIn("Check the workspace and trajectory", root.rows[-1]["content"])
        receipt = engine.dispatch_tasks(root, [{"path": "reader", "state": "withdraw",
                                               "reason": "Review already recorded."}], structured=True)
        self.assertIn("Withdrew assignments", receipt)
        self.assertFalse(engine.work.active(child.path))
        self.assertIsNone(child.own_delivery_row)

    def test_work_events_wait_for_their_recipient_to_rejoin(self):
        controller = self.harness()
        with controller.changed:
            controller.work.emit("/project", "Undelivered project update", "agent_message", "/")
            controller.work.save()
            controller.work.deliver()
            saved_id = controller.work.outbox[0]["id"]
        controller.close()

        rejoined = self.harness()
        root = rejoined.agents["/"]
        (root.directory / "project").mkdir()
        with rejoined.changed:
            rejoined.draining = True
            rejoined.dispatch_tasks(root, [{"path": "project", "task": "Continue"}], compact="Saved goal")
            project = rejoined.agents["/project"]
            rejoined.work.deliver()
            matches = [row for row in project.rows if row.get("work_id") == saved_id]
        self.assertEqual([row["content"] for row in matches], ["Undelivered project update"])

    def test_inflight_assignment_can_finish_in_a_standalone_root_and_report_on_rejoin(self):
        controller = self.harness()
        root = controller.agents["/"]
        project = root.directory / "packages" / "project"
        project.mkdir(parents=True)
        with controller.changed:
            controller.draining = True
            controller.dispatch_tasks(root, [{"path": "packages/project", "task": "Verify the release"}], compact="Goal")
            task_id = controller.work.states["/packages/project"].tasks[0]["id"]
        controller.close()

        standalone = Harness(project, ScriptedModel([{"role": "assistant", "content": "Ready to deliver"},
                                                     {"role": "assistant", "content": "The release is verified"}]))
        self.addCleanup(standalone.close)
        self.assertTrue(standalone.wait_for_idle(5)["idle"])
        self.assertFalse(standalone.work.view(standalone.agents["/"])["tasks"])
        queued = [event for event in standalone.work.outbox if event["kind"] == "task_delivery"]
        self.assertEqual([(event["path"], event["task_ids"]) for event in queued], [("../..", [task_id])])
        standalone.close()

        rejoined = self.harness({"role": "assistant", "content": "Delivery reviewed"})
        self.assertTrue(rejoined.wait_for_idle(5)["idle"])
        result = [row for row in rejoined.agents["/"].rows if row.get("kind") == "task_delivery"]
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["task_ids"], [task_id])
        self.assertIn("The release is verified", result[0]["content"])
        self.assertEqual(result[0]["source"], "/packages/project")

    def test_receipts_from_another_root_cannot_hide_new_assignment_events(self):
        controller = self.harness()
        root = controller.agents["/"]
        project = root.directory / "project"
        log = project / ".praxis2" / "trajectory.jsonl"
        log.parent.mkdir(parents=True)
        old = row("user", "Standalone receipt", kind="agent_message", work_id=2)
        log.write_text(json.dumps(old) + "\n", encoding="utf-8")
        with controller.changed:
            controller.draining = True
            controller.dispatch_tasks(root, [{"path": "project", "task": "New assignment"}], compact="Shared")
            entries = list(controller.agents["/project"].rows)
        assignment = next(entry for entry in entries if entry.get("kind") == "task_assignment")
        self.assertIsInstance(assignment["work_id"], str)
        self.assertIn("New assignment", assignment["content"])
        self.assertIn(2, controller.agents["/project"].work_receipts)

    def test_subtree_stop_continues_under_the_mounted_root(self):
        controller = self.harness()
        root = controller.agents["/"]
        project = root.directory / "project"
        project.mkdir()
        with controller.changed:
            controller.draining = True
            controller.dispatch_tasks(root, [{"path": "project", "task": "Original work"}], compact="Goal")
            controller.dispatch_tasks(root, [{"path": "project", "task": "/idle"}])
        controller.close()

        standalone = Harness(project, ScriptedModel([{"role": "assistant", "content": "Stopped at the boundary"}]))
        self.addCleanup(standalone.close)
        self.assertTrue(standalone.wait_for_idle(5)["idle"])
        self.assertEqual(standalone.model.tool_names, [set()])
        queued = next(event for event in standalone.work.outbox if event["kind"] == "task_delivery")
        self.assertEqual((queued["path"], queued["task_status"]), ("..", "stopped"))
        standalone.close()

        rejoined = self.harness({"role": "assistant", "content": "Stop reviewed"})
        self.assertTrue(rejoined.wait_for_idle(5)["idle"])
        delivery = next(row for row in rejoined.agents["/"].rows if row.get("kind") == "task_delivery")
        self.assertIn("Stopped at the boundary", delivery["content"])

    def test_decommissioned_directory_can_be_archived_while_harness_is_running(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [call(
            "save", "compact", summary="Working memory", wait_for_event=True)]},
            {"role": "assistant", "content": "Archived working memory"},
            {"role": "assistant", "content": "Reviewed"})
        root = engine.agents["/"]
        directory = root.directory / "project"
        directory.mkdir()
        with engine.changed:
            engine.dispatch_tasks(root, [{"path": "project", "task": "Check"}], compact="Goal")
            member = engine.agents["/project"]
            engine.work.memory(member, "review", "Check the project result", 60, 1, "deadline")
        self.wait_for(lambda: member.summary == "Working memory" and not member.active)
        engine.dispatch_tasks(root, [{"path": "project", "task": "/decommission"}])
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertEqual(engine.status(member), "pause")

        archived = directory.with_name("archived")
        directory.rename(archived)
        with engine.changed:
            engine.save_agents()
        self.assertFalse(directory.exists())
        self.assertEqual([entry["path"] for entry in engine.overview()["agents"]], ["/"])
        self.assertIn("Archived working memory", (archived / ".praxis2" / "trajectory.jsonl").read_text(encoding="utf-8"))

    def test_memory_and_queued_reminder_follow_a_project_across_roots(self):
        controller = self.harness({"role": "assistant", "content": "Project ready"})
        root = controller.agents["/"]
        project_dir = root.directory / "project"
        project_dir.mkdir()
        controller.compact(root, "Supervisor memory", controller.snapshot(root))
        controller.ring(root, "/project")
        self.assertTrue(controller.wait_for_idle(5)["idle"])
        project = controller.agents["/project"]
        with controller.changed:
            controller.work.memory(project, "note", "Remember this", 0, 0, "")
            controller.work.memory(project, "one", "Resume the review", 60, 1, "")
        controller.close()

        standalone = Harness(project_dir, ScriptedModel([]))
        self.addCleanup(standalone.close)
        project = standalone.agents["/"]
        with standalone.changed:
            standalone.draining = True
            self.assertEqual({memory["name"] for memory in standalone.work.view(project)["memories"]}, {"note", "one"})
            standalone.work.memory(project, "note", "", 0, 0, "")
            state = standalone.work.states["/"]
            standalone.work.update_timers(project, state, time.time() + 120)
        standalone.close()

        rejoined = self.harness({"role": "assistant", "content": "Reminder received"})
        self.assertTrue(rejoined.wait_for_idle(5)["idle"])
        project = rejoined.agents["/project"]
        reminders = [row for row in project.rows if row.get("kind") == "memory_timer"]
        self.assertEqual(len(reminders), 1)
        self.assertIn("Resume the review", reminders[0]["content"])
        self.assertFalse(rejoined.work.view(project)["memories"])
        rejoined.close()

        final = Harness(project_dir, ScriptedModel([]))
        self.addCleanup(final.close)
        self.assertEqual(sum(row.get("kind") == "memory_timer" for row in final.agents["/"].rows), 1)
        self.assertFalse(final.work.view(final.agents["/"])["memories"])

    def test_legacy_memory_migrates_and_an_empty_local_journal_prevents_resurrection(self):
        internal = Path(self.folder.name) / ".praxis2"
        internal.mkdir()
        legacy = {"states": {"/": {"memories": {"note": {"name": "note", "content": "Saved before migration",
                   "reason": "", "period": 0, "remaining": None, "due": None}}}}}
        (internal / "work.json").write_text(json.dumps(legacy), encoding="utf-8")
        first = self.harness()
        root = first.agents["/"]
        self.assertEqual(first.work.view(root)["memories"][0]["content"], "Saved before migration")
        self.assertTrue((internal / "memory.json").exists())
        with first.changed:
            first.work.memory(root, "note", "", 0, 0, "")
        first.close()
        second = self.harness()
        self.assertFalse(second.work.view(second.agents["/"])["memories"])

    def test_legacy_work_import_preserves_sequence_and_delivers_pending_receipt_once(self):
        internal = Path(self.folder.name) / ".praxis2"
        internal.mkdir()
        legacy = {"sequence": 4, "states": {"/": {"tasks": [
            {"id": 4, "task": "Continue the original work.", "issuer": None, "time": time.time(), "reason": ""},
        ]}}, "outbox": [{"id": "legacy-receipt", "path": "/", "content": "Previous verification arrived.",
                        "kind": "process", "source": "process", "priority": None}]}
        archive = internal / "work.json"
        archive.write_bytes(json.dumps(legacy).encode())
        first = Harness(self.folder.name, ScriptedModel([]), hold=True)
        self.addCleanup(first.close)
        with first.changed:
            root = first.agents["/"]
            self.assertEqual(first.work.states[root.path].tasks[0]["id"], 4)
            first.work.user_task(root, "Follow up on the result.", "operator")
            first.work.deliver()
        first.close()

        second = Harness(self.folder.name, ScriptedModel([]), hold=True)
        self.addCleanup(second.close)
        root = second.agents["/"]
        self.assertEqual([task["id"] for task in second.work.states[root.path].tasks], [4, 5])
        self.assertEqual(sum(entry.get("work_id") == "legacy-receipt" for entry in root.rows), 1)
        self.assertEqual(json.loads(archive.read_bytes()), legacy)

    def test_failed_snapshot_replace_preserves_previous_state_and_receipts(self):
        directory = Path(self.folder.name)
        store = WorkStore(directory)
        previous = {"/": {"tasks": [{"id": 1, "task": "Original task"}]}}
        event = {"id": "original", "content": "Original receipt"}
        store.save(1, previous, (), [event])
        with patch("praxis2.builtin_tools.os.replace", side_effect=OSError("cannot replace snapshot")):
            with self.assertRaises(OSError):
                store.save(2, {"/": {"tasks": []}}, (), [])
        self.assertEqual(store.event_ids, {"original"})
        self.assertEqual(WorkStore(directory).load(), {"sequence": 1, "states": previous, "outbox": [event]})
        self.assertEqual(list(directory.iterdir()), [store.path])

    def test_snapshot_write_does_not_recreate_a_missing_owner(self):
        directory = Path(self.folder.name) / "missing" / ".praxis2"
        with self.assertRaises(FileNotFoundError):
            WorkStore(directory).save(1, {}, (), [])
        self.assertFalse(directory.parent.exists())

    def test_existing_agent_database_becomes_a_non_authoritative_archive(self):
        internal = Path(self.folder.name) / ".praxis2"
        internal.mkdir()
        database = internal / "work.sqlite3"
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript("""
                PRAGMA user_version=1;
                CREATE TABLE states (path TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE outbox (id TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE sequence (value INTEGER NOT NULL);
                INSERT INTO sequence VALUES (7);
            """)
            state = {"tasks": [{"id": 7, "task": "Original assignment", "issuer": None, "time": time.time()}]}
            db.execute("INSERT INTO states VALUES (?, ?)", ("/", json.dumps(state)))
        first = self.harness(hold=True)
        self.assertEqual(first.work.states["/"].tasks[0]["id"], 7)
        first.user_input("/", "New evidence to follow up", track_task=True)
        first.close()
        self.assertTrue((internal / WorkStore.filename).is_file())
        database.write_bytes(b"unreadable archive; current snapshot must win")
        second = self.harness(hold=True)
        self.assertEqual([task["id"] for task in second.work.states["/"].tasks], [7, 8])

    def test_named_process_handoff_survives_restart_and_releases_only_at_new_owner(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        child_dir = root.directory / "child"
        child_dir.mkdir()
        with engine.changed:
            engine.dispatch_tasks(root, [{"path": "child", "task": "Make a preview"}],
                                  compact="Background", structured=True)
            child = engine.agents["/child"]
            tools = WorkspaceTools(engine, child)
            handles = []
            popen = subprocess.Popen

            def launch(*args, **kwargs):
                process = popen(*args, **kwargs)
                handles.append(process)
                return process

            with patch("praxis2.processes.subprocess.Popen", side_effect=launch):
                engine.invoke(child, tools, "start", "process", {
                    "name": "preview", "argv": [sys.executable, "-u", "-c", "import time; time.sleep(20)"],
                    "reason": "Leave the preview available"})
            self.addCleanup(handles[0].wait)
            running, = engine.processes.running.values()
            self.assertTrue(engine.after_turn(child, {"content": "Ready for review."}, [], False,
                                              engine.work.sequence, False))
            prompt = next(r["content"] for r in child.rows if r.get("kind") == "work_confirm")
            handoff = 'process(action="handoff", name=...)'
            self.assertIn("You can deliver once you have no active dependencies.", prompt)
            self.assertLess(prompt.index(handoff), prompt.index("Otherwise put your updated working memory"))
            release = engine.invoke(child, tools, "handoff", "process",
                                    {"name": "preview", "action": "handoff"})
            self.assertIn("harness no longer tracks it", release)
            self.assertIn("Leave the preview available", release)
            self.assertEqual(running["agent"], "/")
            self.assertEqual(running["name"], "child/preview")
            self.assertEqual(engine.work.dependencies(root)["processes"], ["child/preview"])
            root_tools = WorkspaceTools(engine, root)
            engine.invoke(root, root_tools, "background", "process", {
                "action": "background", "name": "child/preview"})
            self.assertNotIn("processes", engine.work.dependencies(root))
            self.assertTrue(engine.process_view(running)["background"])
            with self.assertRaisesRegex(ToolError, "separate finite check"):
                root_tools.process(name="child/preview", action="status", wait_for_event=True, call_id="wait")
            self.assertFalse(engine.work.dependencies(child))
            self.assertTrue(any(r.get("kind") == "process_ended" for r in child.rows))
        engine.close()
        reopened = self.harness(hold=True)
        root = reopened.agents["/"]
        moved, = reopened.processes.running.values()
        self.assertEqual(moved["agent"], "/")
        self.assertEqual(moved["output"], running["output"])
        self.assertEqual(moved["name"], "child/preview")
        self.assertTrue(moved["background"])
        self.assertNotIn("processes", reopened.work.dependencies(root))
        self.assertIn(moved["pid"], root.activity.process_starts)
        with reopened.changed:
            reopened.processes.kill(root, moved["pid"])
        self.wait_for(lambda: any("harness no longer tracks it" in r["content"] and "child/preview" in r["content"]
                                  for r in root.rows), timeout=8)
        self.assertNotIn(moved["pid"], root.activity.process_starts)
        exit_receipts = [r for r in root.rows if r.get("process_exit_name") == "child/preview"]
        self.assertEqual(len(exit_receipts), 1)
        self.assertIsNone(exit_receipts[0]["priority"])
        self.assertTrue(exit_receipts[0]["background_process"])
        self.assertFalse(any(r.get("process_exit_name") for r in reopened.agents["/child"].rows))
        self.assertEqual(reopened.model.messages, [])
        reopened.stop_when_idle(str(reopened.root), 5)

    def test_parent_reclaims_paused_child_process_without_resuming_child(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        for path in ("reader", "other"):
            (root.directory / path).mkdir()
        with engine.changed:
            engine.dispatch_tasks(root, [{"path": "reader", "task": "Check this preview"},
                                         {"path": "other", "task": "Check other evidence"}], compact="Plan")
            reader, other = (engine.agents["/" + path] for path in ("reader", "other"))
            tool = WorkspaceTools(engine, root)
            reader_tool = WorkspaceTools(engine, reader)
            launch = subprocess.Popen

            def start(*args, **kwargs):
                process = launch(*args, **kwargs)
                self.addCleanup(process.wait, timeout=24)
                return process

            with patch("praxis2.processes.subprocess.Popen", side_effect=start):
                reader_tool.process(name="check", argv=[sys.executable, "-c", "import time; time.sleep(20)"],
                                    call_id="launch")
            running, = engine.processes.running.values()
            with self.assertRaisesRegex(ToolError, "direct child that is paused"):
                tool.process(action="reclaim", path="reader", name="check", call_id="active")
            engine.append(reader, [row("_meta", "Model request failed.", kind="error", paused=True,
                                       input_through=len(reader.rows))])
            engine.restore_wake(reader)
            withdrawal = {"path": "reader", "state": "withdraw", "reason": "This check was superseded."}
            with self.assertRaisesRegex(ToolError, "dependent work"):
                engine.dispatch_tasks(root, [withdrawal], structured=True)
            with self.assertRaisesRegex(ToolError, "direct child that is paused"):
                WorkspaceTools(engine, other).process(action="status", path="../reader", call_id="sibling")
            with self.assertRaisesRegex(ToolError, "For a paused child"):
                tool.process(action="status", path="reader", wait_for_event=True, call_id="not-mine")
            status = tool.process(action="status", path="reader", call_id="inspect")
            self.assertIn('"name": "check"', status)
            self.assertIn(f'"pid": {running["pid"]}', status)
            with patch.object(engine.processes, "save", side_effect=OSError("journal unreachable")):
                with self.assertRaisesRegex(OSError, "journal unreachable"):
                    tool.process(action="reclaim", path="reader", name="check", call_id="failed")
            self.assertEqual(running["agent"], reader.path)
            receipt = tool.process(action="reclaim", path="reader", name="check", call_id="reclaim")
            self.assertEqual(receipt, 'Reclaimed "check" from reader as "reader/check".')
            self.assertEqual(engine.work.dependencies(root)["processes"], ["reader/check"])
            self.assertFalse(engine.work.processes(reader))
            self.assertTrue(reader.paused)
        engine.close()

        restored = self.harness(hold=True)
        root, reader = (restored.agents[path] for path in ("/", "/reader"))
        with restored.changed:
            moved, = restored.processes.running.values()
            self.assertEqual((moved["agent"], moved["pid"]), (root.path, running["pid"]))
            WorkspaceTools(restored, root).process(action="kill", name="reader/check", call_id="stop")
        self.wait_for(lambda: any(r.get("process_exit_name") == "reader/check" for r in root.rows))
        with restored.changed:
            restored.dispatch_tasks(root, [withdrawal], structured=True)
            self.assertFalse(restored.work.active(reader.path))
            self.assertFalse(any(r.get("process_exit_name") for r in reader.rows))
            self.assertEqual(restored.model.messages, [])

    def test_model_excludes_legacy_status_rows_but_keeps_ring_and_exit_output(self):
        engine = self.harness()
        agent = engine.agents["/"]
        with engine.changed:
            engine.append(agent, [
                row("user", "child running", kind="agent_status", source="/child"),
                row("user", "child waiting", kind="agent_status", source="/child"),
                row("user", "ring", kind="ring", source="/child", priority="high"),
                row("user", "child running again", kind="agent_status", source="/child"),
                row("user", "process started", kind="process_status", source="/child", pid=10),
                row("user", "process exited", kind="process_status", source="/child", pid=10),
                row("user", "my exit and output", kind="process", source="process", priority="high", pid=11),
            ])
            projection = engine.messages(agent)
            contents = [message["content"] for message in projection]
            self.assertEqual(contents[-2:], ["ring", "my exit and output"])
            self.assertTrue(any(entry["content"] == "process started" for entry in agent.rows))
            engine.append(agent, [
                row("_meta", "", kind="usage", usage={"input_through": len(agent.rows)}),
                row("user", "child idle", kind="agent_status", source="/child"),
            ])
            self.assertEqual(engine.messages(agent), projection)

    def test_compact_projection_reports_ring_results_separately_from_the_saved_plan(self):
        engine = self.harness()
        agent = engine.agents["/"]
        with engine.changed:
            version = engine.compact(agent, "I dispatched /child.", engine.snapshot(agent))
            self.assertIn("Rings actually sent in this compacted turn: none", engine.messages(agent)[1]["content"])
            engine.append(agent, [
                row("assistant", "", tool_calls=[call("ok", "ring", path="/child"),
                                                call("bad", "ring", path="/missing")], compact_version=version),
                row("tool", "Wake scheduled for /child.", tool_call_id="ok", compact_version=version),
                row("tool", "error: target missing", tool_call_id="bad", compact_version=version),
            ])
            projected = engine.messages(agent)[1]["content"]
        self.assertIn("Rings actually sent in this compacted turn: child", projected)
        self.assertIn("error: target missing", projected)

    def test_parent_ring_receipt_survives_compaction_until_a_new_assignment(self):
        engine = self.harness()
        root = engine.agents["/"]
        directory = root.directory / "child"
        directory.mkdir()
        with engine.changed:
            child = engine.attach_subtrees([directory], root)[0]
            engine.append(child, [row("user", "First assignment", kind="ring", source="/")])
            engine.compact(child, "I rang my parent.", engine.snapshot(child))
            self.assertIn("as of this checkpoint: none.", engine.messages(child)[1]["content"])
            engine.append(child, [row("tool", "Wake scheduled for /.", name="ring", tool_call_id="ok")])
            engine.compact(child, "Continue from the first assignment.", engine.snapshot(child))
            first = engine.messages(child)[1]["content"]
            self.assertIn("as of this checkpoint: at least one confirmed.", first)
            engine.append(child, [row("user", "Second assignment", kind="ring", source="/")])
            self.assertEqual(engine.messages(child)[1]["content"], first)
            engine.compact(child, "Second assignment finished.", engine.snapshot(child))
            self.assertIn("as of this checkpoint: none.", engine.messages(child)[1]["content"])
        engine.close()
        reopened = self.harness()
        self.assertIn("as of this checkpoint: none.", reopened.messages(reopened.agents["/child"])[1]["content"])

    def test_compact_keeps_inflight_input_after_first_user(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def respond():
            entered.set()
            if not release.wait(2):
                raise AssertionError("Input was not released")
            return {"role": "assistant", "content": "next", "tool_calls": [
                call("tree-1", "tree"), call("compact-1", "compact", summary="Keep working on the fix."),
            ]}

        engine = self.harness(respond, {"role": "assistant", "content": "done"})
        engine.user_input("/", "first input")
        self.assertTrue(entered.wait(2))
        self.assertEqual(engine.user_input("/", "new constraint"), "queued")
        self.assertNotIn("new constraint", engine.agents["/"].log_file.read_text(encoding="utf-8"))
        release.set()
        self.wait_for(lambda: len(engine.model.messages) >= 2, timeout=8)
        model_input = engine.model.messages[1]
        self.assertIn("Keep working on the fix.", model_input[1]["content"])
        self.assertIn("tree(", model_input[1]["content"])
        self.assertNotIn("compact(", model_input[1]["content"])
        self.assertTrue(any(m["role"] == "user" and m["content"] == "new constraint" for m in model_input[2:]))
        self.assertNotIn("tool", {m["role"] for m in model_input})

    def test_restart_recovers_untracked_input_queued_during_generation(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        with engine.changed:
            root.turn_started_ms = 1
            self.assertEqual(engine.user_input("/", "New user constraint"), "queued")
            self.assertFalse(any(entry["content"] == "New user constraint" for entry in root.rows))
        engine.close()

        for _ in range(2):
            with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as reopened:
                root = reopened.agents["/"]
                inputs = [entry for entry in root.rows if entry["content"] == "New user constraint"]
                self.assertEqual(len(inputs), 1)
                self.assertEqual(inputs[0]["kind"], "input")
                self.assertIsNotNone(root.wake_at)

    def test_restart_recovers_supervisor_note_queued_during_generation(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        with engine.changed:
            engine.user_input("/", "Review the published result", track_task=True)
            root.turn_started_ms = 1
            note = "The original link still works"
            self.assertEqual(engine.user_input("/", note, source="supervisor", note=True), "queued")
            self.assertFalse(any(entry["content"] == note for entry in root.rows))
        engine.close()

        for _ in range(2):
            with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as reopened:
                root = reopened.agents["/"]
                self.assertEqual([entry["kind"] for entry in root.rows if entry["content"] == note],
                                 ["supervisor_note"])
                self.assertEqual(len(reopened.work.states["/"].tasks), 1)
                self.assertIsNotNone(root.wake_at)

    def test_child_starts_with_parent_summary_then_note(self):
        engine = self.harness({"role": "assistant", "content": "ack"})
        agent = engine.agents["/"]
        (agent.directory / "child").mkdir()
        with engine.changed:
            engine.compact(agent, "Work on /child first.", engine.snapshot(agent))
            engine.ring(agent, "/child", "Use the fixture.")
        child = engine.agents["/child"]
        self.assertIn("Work on /child first.", child.rows[0]["content"])
        self.assertEqual(child.rows[1]["content"], "Ring from Agent /. Note: Use the fixture.")
        self.wait_for(lambda: not child.active and any(entry["role"] == "assistant" for entry in child.rows))
        (child.directory / "fixture.txt").write_text("delegated", encoding="utf-8")
        self.assertEqual(WorkspaceTools(engine, agent).read("child/fixture.txt"), "delegated")

    def test_failed_request_flushes_queue_before_retry(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def fail():
            entered.set()
            release.wait(2)
            return ModelError("temporary", retryable=True)

        engine = self.harness(fail, {"role": "assistant", "content": "done"})
        engine.user_input("/", "before request")
        self.assertTrue(entered.wait(2))
        engine.user_input("/", "during failure")
        release.set()
        self.wait_for(lambda: len(engine.model.messages) == 2)
        self.assertIn({"role": "user", "content": "during failure"}, engine.model.messages[1])

    def test_untracked_turn_reports_wait_while_retry_is_scheduled(self):
        now = start = int(time.time())

        def verify_wait(engine, elapsed_ms):
            snapshot = engine.wait_for_idle(0)
            self.assertFalse(snapshot["idle"])
            entry, = snapshot["agents"]
            self.assertEqual(entry["status"], "run")
            self.assertGreater(entry["wake_in_s"], 0)
            self.assertFalse(engine.work.active("/"))
            self.assertEqual(entry["timing"]["run_since_compact_ms"], 0)
            self.assertEqual(entry["timing"]["non_idle_since_compact_ms"], elapsed_ms)
            self.assertTrue(entry["timing"]["non_idle_live"])

        with (patch.dict("os.environ", {"PRAXIS2_MODEL_RETRY_DELAY_S": "30"}),
              patch("praxis2.runtime.time.time_ns", side_effect=lambda: now * 1_000_000_000),
              patch("praxis2.runtime.timestamp",
                    side_effect=lambda: datetime.fromtimestamp(now, UTC).isoformat())):
            engine = self.harness(ModelError("temporary transport failure", retryable=True))
            root = engine.agents["/"]
            with engine.changed:
                engine.compact(root, "Continue the dialogue.", engine.snapshot(root))
            engine.user_input(root.path, "Keep this dialogue question.", track_task=False)
            self.wait_for(lambda: root.faults == 1 and not root.active)
            now = start + 2
            verify_wait(engine, 2000)
            engine.close()

            resumed = self.harness({"role": "assistant", "content": "Answered the original question."})
            now = start + 5
            verify_wait(resumed, 5000)
            with resumed.changed:
                resumed.schedule(resumed.agents["/"], 0)
            done = resumed.wait_for_idle(3)
            self.assertTrue(done["idle"])
            self.assertEqual(done["agents"][0]["status"], "done")
            timing = done["agents"][0]["timing"]
            self.assertEqual(timing["non_idle_since_compact_ms"], 5000)
            self.assertEqual(timing["run_since_compact_ms"], 0)
            self.assertFalse(timing["non_idle_live"])
            self.assertIn("Keep this dialogue question.", str(resumed.model.messages[0]))
            resumed.close()

            now = start + 7
            self.assertEqual(self.harness(hold=True).overview()["agents"][0]["timing"], timing)

    def test_output_budget_gets_one_recovery_attempt(self):
        engine = self.harness(ModelError("truncated", output_limited=True),
                              ModelError("truncated again", output_limited=True))
        engine.user_input("/", "Continue the project.")
        self.wait_for(lambda: engine.agents["/"].paused)
        self.assertEqual(len(engine.model.messages), 2)
        self.assertEqual(engine.model.short_retries, [False, True])
        retry = next(msg["content"] for msg in engine.model.messages[1]
                     if "No previous tools ran." in msg.get("content", ""))
        self.assertIn("one small line range with overwrite=true", retry)
        self.assertIn("Preserve the rest of the file.", retry)

    def test_reasoning_exhaustion_does_not_suggest_splitting_a_file_write(self):
        error = ModelError("truncated", output_limited=True,
                           usage={"completion_tokens": 8192, "reasoning_tokens": 8192})
        engine = self.harness(error, {"role": "assistant", "content": "I took the next small step."})
        engine.user_input("/", "Continue the project.")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        retry = next(msg["content"] for msg in engine.model.messages[1]
                     if "No previous tools ran." in msg.get("content", ""))
        self.assertIn("whole budget as reasoning", retry)
        self.assertNotIn("overwrite=true", retry)
        self.assertEqual(engine.model.short_retries, [False, True])

    def test_reasoning_heavy_process_truncation_retries_without_file_advice(self):
        error = ModelError("truncated", output_limited=True,
                           usage={"completion_tokens": 8192, "reasoning_tokens": 7935},
                           reply={"role": "assistant", "content": "", "tool_calls": [call("probe", "process")]})
        engine = self.harness(error, {"role": "assistant", "content": "I took the next small step."})
        engine.user_input("/", "Continue the project.")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        retry = next(msg["content"] for msg in engine.model.messages[1]
                     if "No previous tools ran." in msg.get("content", ""))
        self.assertIn("Reasoning used 7,935 of 8,192 output tokens.", retry)
        self.assertNotIn("overwrite=true", retry)
        self.assertEqual(engine.model.short_retries, [False, True])

    def test_truncated_dispatch_recovers_without_executing_the_partial_batch(self):
        attempted = call("cut", "tasks", tasks=[{"path": "worker", "task": "Investigate."}],
                         compact="Stable context")
        attempted["function"]["arguments"] = attempted["function"]["arguments"][:-2]
        error = ModelError("truncated", output_limited=True,
                           reply={"role": "assistant", "tool_calls": [attempted]})
        engine = self.harness(error, {"role": "assistant", "content": "The dispatch is still pending."})
        (engine.root / "worker").mkdir()
        engine.user_input("/", "Update the existing work.")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertEqual(engine.model.short_retries, [False, True])
        retry = next(msg["content"] for msg in engine.model.messages[1]
                     if "No previous tools ran." in msg.get("content", ""))
        self.assertIn("Send the highest-impact task update first", retry)
        self.assertIn("Send other updates in separate calls.", retry)
        self.assertNotIn("overwrite", retry)
        self.assertNotIn("/worker", engine.agents)
        self.assertFalse(any(r["role"] == "compact" for r in engine.agents["/"].rows))

    def test_reasoning_only_reply_does_not_silently_stop_work(self):
        empty = {"role": "assistant", "content": "  ", "reasoning_content": "unfinished thought"}
        engine = self.harness(empty, empty)
        engine.user_input("/", "Continue the project.")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        agent = engine.agents["/"]
        self.assertTrue(agent.paused)
        self.assertEqual(engine.model.short_retries, [False, True])
        self.assertTrue(any("previous answer was empty" in m["content"] for m in engine.model.messages[1]))
        rejected = [r["model_reply"] for r in agent.rows if r.get("kind") == "error"]
        self.assertEqual(rejected, [empty, empty])
        self.assertFalse(any(r["role"] == "assistant" for r in agent.rows))
        self.assertNotIn("unfinished thought", json.dumps(engine.messages(agent)))

    def test_repeated_empty_process_checks_resume_from_a_checkpoint(self):
        engine = self.harness(
            *({"role": "assistant", "content": "", "tool_calls": [call(f"empty-{i}", "process")]}
              for i in range(3)),
            {"role": "assistant", "content": "Keep the promised result. A new check can produce it."},
            {"role": "assistant", "content": "", "tool_calls": [
                call("result", "write", file="result.txt", text="verified")]},
            {"role": "assistant", "content": "Result is ready."},
        )
        engine.user_input("/", "Produce a verifiable result.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        root = engine.agents["/"]
        self.assertEqual((root.directory / "result.txt").read_text(), "verified")
        self.assertEqual(engine.model.tool_names[3], set())
        self.assertTrue(engine.model.tool_names[4])
        self.assertEqual(sum(entry.get("kind") == "tool_stalled" for entry in root.rows), 1)
        self.assertIn("one action or concrete dependency", str(engine.model.messages[3]))

    def test_replayed_empty_process_checks_can_recover_once_without_new_evidence(self):
        first = self.harness(hold=True)
        root = first.agents["/"]
        tools = WorkspaceTools(first, root)
        with first.changed:
            empty = tools.process(call_id="status")
            for index in range(4):
                first.append(root, [row("tool", empty, name="process", tool_call_id=str(index))])
        first.close()
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as reopened:
            root = reopened.agents["/"]
            self.assertEqual(root.empty_process_checks, 3)
            self.assertFalse(root.empty_process_recovery_requested)
            with reopened.changed:
                reopened.append(root, [row("user", "Recover once.", kind="tool_stalled")])
                reopened.append(root, [row("tool", empty, name="process", tool_call_id="again")])
                self.assertTrue(root.empty_process_recovery_requested)
                reopened.append(root, [row("user", "Use the new result.", kind="input")])
                self.assertFalse(root.empty_process_recovery_requested)
                self.assertEqual(root.empty_process_checks, 0)

    def test_repeated_output_limits_keep_short_mode_until_work_is_done(self):
        engine = self.harness(
            ModelError("limit", output_limited=True),
            {"role": "assistant", "content": "", "tool_calls": [call("first", "tree")]},
            ModelError("limit", output_limited=True),
            {"role": "assistant", "content": "", "tool_calls": [call("second", "tree")]},
            {"role": "assistant", "content": "done"},
            {"role": "assistant", "content": "new input read"},
        )
        engine.user_input("/", "Continue the current work.")
        self.assertTrue(engine.wait_for_idle(10)["idle"])
        self.assertEqual(engine.model.short_retries, [False, True, False, True, True])
        engine.user_input("/", "Start separate work.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertFalse(engine.model.short_retries[-1])

    def test_output_limit_retry_can_complete_an_unchanged_delivery_confirmation(self):
        engine = self.harness({"role": "assistant", "content": "The result is verified."},
                              ModelError("limit", output_limited=True),
                              {"role": "assistant", "content": "Keep the verified result and where to find it."})
        agent = engine.agents["/"]
        engine.user_input("/", "Verify the result and deliver.", track_task=True)
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertEqual(engine.model.short_retries, [False, False, True])
        self.assertFalse(agent.paused)
        self.assertFalse(engine.work.active(agent.path))
        self.assertEqual(agent.summary, "Keep the verified result and where to find it.")
        self.assertEqual(sum(entry.get("kind") == "work_confirm" for entry in agent.rows), 1)
        self.assertFalse(any(entry.get("kind") == "work_confirmation_invalid" for entry in agent.rows))
        self.assertTrue(any("confirmation still applies" in message["content"] for message in engine.model.messages[-1]))

    def test_delivery_confirmation_survives_a_restart_before_the_empty_reply_retry(self):
        def interrupt_after_reply():
            with previous.changed:
                previous.hold = True
            return {"role": "assistant", "content": ""}

        previous = self.harness({"role": "assistant", "content": "Acceptance passed."}, interrupt_after_reply)
        root = previous.agents["/"]
        previous.user_input("/", "Confirm the result.", track_task=True)
        self.wait_for(lambda: any(entry.get("kind") == "error" for entry in root.rows))
        self.assertEqual(root.stop_confirmation, "deliver")
        previous.close()

        resumed = self.harness({"role": "assistant", "content": "Store the accepted result."})
        self.assertTrue(resumed.wait_for_idle(5)["idle"])
        root = resumed.agents["/"]
        self.assertEqual(root.summary, "Store the accepted result.")
        self.assertEqual(resumed.model.short_retries, [True])
        self.assertEqual(sum(entry.get("kind") == "work_confirm" for entry in root.rows), 1)

    def test_deepseek_keep_drops_responses_summaries_from_new_and_legacy_rows(self):
        engine = self.harness(hold=True)
        engine.model.deepseek = True
        engine.model.mode = "keep"
        root = engine.agents["/"]
        with engine.changed:
            engine.append(root, [
                row("assistant", "Legacy GPT answer.", reasoning_content="Legacy GPT summary."),
                row("_meta", "", kind="usage", usage={"model": "gpt-6.2-sol"}),
                row("assistant", "New GPT answer.", reasoning_content="New GPT summary.", reasoning_provider="responses"),
                row("_meta", "", kind="usage", usage={"model": "gpt-6.2-sol"}),
                row("assistant", "DeepSeek answer.", reasoning_content="DeepSeek native reasoning."),
                row("_meta", "", kind="usage", usage={"model": "deepseek-flash"}),
            ])
            messages = [message for message in engine.messages(root) if message["role"] == "assistant"]
        self.assertEqual([message.get("reasoning_content") for message in messages],
                         [None, None, "DeepSeek native reasoning."])
        self.assertEqual([message["content"] for message in messages],
                         ["Legacy GPT answer.", "New GPT answer.", "DeepSeek answer."])

    def test_chat_projection_reuses_only_unchanged_read_in_same_checkpoint(self):
        engine = self.harness()
        root = engine.agents["/"]
        full = "A substantive line of evidence.\n" * 25

        def recorded_read(call_id, content, *, start=0):
            engine.append(root, [
                row("assistant", "", tool_calls=[call(call_id, "read", file="proof.txt",
                                                      ranges=[{"start": start}], reason=call_id)]),
                row("tool", content, name="read", tool_call_id=call_id),
            ])

        with engine.changed:
            recorded_read("first", full)
            recorded_read("repeat", full)
            recorded_read("another-range", full, start=1)
            recorded_read("changed", full + "new evidence")
            receipts = {m["tool_call_id"]: m["content"] for m in engine.messages(root) if m["role"] == "tool"}
            self.assertEqual(receipts, {"first": full, "repeat": "Same read result as tool call first above.",
                                        "another-range": full, "changed": full + "new evidence"})
            self.assertEqual(root.rows[-5]["content"], full)
            engine.compact(root, "Evidence to verify.", engine.snapshot(root))
            recorded_read("after", full + "new evidence")
            self.assertEqual(engine.messages(root)[-1]["content"], full + "new evidence")

    def test_invalid_line_ranges_return_tool_errors_without_pausing_the_agent(self):
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [
                call("bad-read", "read", file="example.txt", ranges=[1, 2, 3]),
                call("bad-bound", "read", file="example.txt", ranges=[{"start": True, "end": 3}]),
                call("bad-write", "write", file="example.txt", ranges=[[0, 1, "changed"]], overwrite=True),
                call("flat-write", "write", file="example.txt", ranges=[0, 1], overwrite=True),
                call("missing-text", "write", file="example.txt", ranges=[
                    {"start": 0, "end": 1, "text": "changed"}, {"start": 1, "end": 2},
                ], overwrite=True),
                call("misspelled-bound", "write", file="example.txt", ranges=[
                    {"start_line": 1, "text": "changed"},
                ], overwrite=True),
            ]},
            {"role": "assistant", "content": "", "tool_calls": [
                call("good-read", "read", file="example.txt", ranges=[{"start": 0, "end": 1}]),
                call("short-read", "read", file="example.txt", ranges=[-1, None]),
            ]},
            {"role": "assistant", "content": "Checked."},
        )
        root = engine.agents["/"]
        path = root.directory / "example.txt"
        path.write_text("original", encoding="utf-8")
        engine.user_input(root.path, "Read the example.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        results = {r["tool_call_id"]: r["content"] for r in root.rows if r["role"] == "tool"}
        self.assertIn('ranges=[{"start":0,"end":1}]', results["bad-read"])
        self.assertIn('needs "start" as an integer or null', results["bad-bound"])
        self.assertIn('ranges=[{"start":0,"end":1,"text":"replacement\\n"}]', results["bad-write"])
        self.assertIn('ranges=[{"start":0,"end":1,"text":"replacement\\n"}]', results["flat-write"])
        self.assertIn('Write range #2 needs a string "text"', results["missing-text"])
        self.assertIn('Write range #1 has unknown field "start_line"', results["misspelled-bound"])
        self.assertEqual(results["good-read"], "original")
        self.assertEqual(results["short-read"], results["good-read"])
        self.assertEqual(path.read_text(encoding="utf-8"), "original")
        self.assertFalse(root.paused)

    def test_string_false_does_not_authorize_writes_or_recursive_deletion(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("overwrite", "write", file="kept.txt", text="changed", overwrite="false"),
            call("recursive", "delete", globs=["nested"], recursive="false"),
            call("replace", "edit", file="repeat.txt", replacements=[
                {"pattern": "repeat", "replacement": "changed", "replace_all": "false"},
                {"pattern": "one", "replacement": "done"},
            ]),
        ]}, {"role": "assistant", "content": "Checked tool errors."})
        root = engine.agents["/"]
        (root.directory / "nested").mkdir()
        (root.directory / "nested" / "file.txt").write_bytes(b"source")
        kept = root.directory / "kept.txt"
        kept.write_bytes(b"original")
        repeat = root.directory / "repeat.txt"
        repeat.write_bytes(b"repeat\nrepeat\none\n")
        engine.user_input(root.path, "Check the existing files.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        receipts = {r["tool_call_id"]: r["content"] for r in root.rows if r["role"] == "tool"}
        self.assertIn('write field "overwrite" must be boolean', receipts["overwrite"])
        self.assertIn('delete field "recursive" must be boolean', receipts["recursive"])
        self.assertIn("entry 1: literal and replace_all must be boolean", receipts["replace"])
        self.assertEqual(kept.read_bytes(), b"original")
        self.assertEqual((root.directory / "nested" / "file.txt").read_bytes(), b"source")
        self.assertEqual(repeat.read_bytes(), b"repeat\nrepeat\ndone\n")

    def test_missing_tool_fields_name_the_fields_before_a_corrected_retry(self):
        replacements = [{"pattern": "before", "replacement": "after", "literal": True}]
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [
                call("missing-file", "edit", replacements=replacements),
                call("missing-both", "edit"),
            ]},
            {"role": "assistant", "content": "", "tool_calls": [
                call("retry", "edit", file="example.txt", replacements=replacements),
            ]},
            {"role": "assistant", "content": "Edited."},
        )
        root = engine.agents["/"]
        path = root.directory / "example.txt"
        path.write_text("before\n", encoding="utf-8")
        engine.user_input(root.path, "Change before to after.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        receipts = {r["tool_call_id"]: r["content"] for r in root.rows if r["role"] == "tool"}
        self.assertEqual(receipts["missing-file"], 'error: Missing required edit field "file".')
        self.assertEqual(receipts["missing-both"], 'error: Missing required edit fields "file", "replacements".')
        self.assertEqual(path.read_text(encoding="utf-8"), "after\n")
        self.assertFalse(root.paused)

    def test_write_content_alias_uses_normal_overwrite_checks(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("create", "write", file="example.txt", content="original\n"),
            call("without-permission", "write", file="example.txt", content="denied\n"),
            call("ambiguous", "write", file="example.txt", text="one", content="two", overwrite=True),
            call("mixed-range", "write", file="example.txt", content="two", ranges=[{"text": "one"}], overwrite=True),
            call("canonical", "write", file="canonical.txt", text="works\n"),
        ]}, {"role": "assistant", "content": "Checked the writes."})
        root = engine.agents["/"]
        engine.user_input(root.path, "Write the sample files.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertEqual((root.directory / "example.txt").read_bytes(), b"original\n")
        self.assertEqual((root.directory / "canonical.txt").read_bytes(), b"works\n")
        results = {r["tool_call_id"]: r["content"] for r in root.rows if r["role"] == "tool"}
        self.assertIn("wrote example.txt", results["create"])
        self.assertIn("file exists", results["without-permission"])
        self.assertIn("Supply whole-file text once", results["ambiguous"])
        self.assertIn("without ranges or append", results["mixed-range"])
        self.assertFalse(root.paused)

    def test_edit_bad_replacement_template_keeps_the_rest_of_the_batch(self):
        edit = call("edit", "edit", file="example.txt", replacements=[
            {"pattern": "(?P<first>first)", "replacement": r"\g<missing>"},
            {"pattern": "second", "replacement": r"\w"},
            {"pattern": "(third)", "replacement": r"\1 changed"},
            {"pattern": "** copied", "replacement": "excerpt"},
        ])
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [edit]},
                              {"role": "assistant", "content": "Checked the partial edit."})
        root = engine.agents["/"]
        path = root.directory / "example.txt"
        path.write_bytes(b"first\nsecond\nthird\n")
        engine.user_input(root.path, "Apply the edits.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertFalse(root.paused)
        self.assertEqual(path.read_bytes(), b"first\nsecond\nthird changed\n")
        receipt = next(r["content"] for r in root.rows if r.get("tool_call_id") == "edit")
        self.assertTrue(receipt.startswith("Partial edit. Saved entries: 3. Retry only the failed entries below."))
        self.assertIn("entry 1: invalid replacement template", receipt)
        self.assertIn("unknown group name 'missing'", receipt)
        self.assertIn("entry 2: invalid replacement template", receipt)
        self.assertIn("entry 4: invalid regex: nothing to repeat", receipt)
        self.assertIn("literal=true", receipt)

    def test_edit_zero_matches_diagnoses_literal_and_already_present_text(self):
        engine = self.harness()
        agent = engine.agents["/"]
        path = agent.directory / "sample.txt"
        original = "update(item[0]);\r\nconst existing = 12345;\r\n"
        path.write_bytes(original.encode())
        tools = WorkspaceTools(engine, agent)
        with self.assertRaisesRegex(ToolError, "0 matches.*literal=true"):
            tools.edit(path.name, [{"pattern": "update(item[0]);", "replacement": "update(item[1]);"}])
        with self.assertRaisesRegex(ToolError, "0 matches.*replacement text already occurs"):
            tools.edit(path.name, [{"pattern": "const older = 0;", "replacement": "const existing = 12345;",
                                    "literal": True}])
        self.assertEqual(path.read_bytes(), original.encode())
        tools.edit(path.name, [{"pattern": "update(item[0]);", "replacement": "update(item[1]);",
                                "literal": True}])
        self.assertEqual(path.read_bytes(), original.replace("item[0]", "item[1]").encode())

    def test_invalid_edit_json_reports_location_and_executes_no_partial_edit(self):
        malformed = call("bad-edit", "edit")
        malformed["function"]["arguments"] = r'{"file":"edit.txt","replacements":[{"pattern":"\s"}]}'
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [malformed]},
                              {"role": "assistant", "content": "read the diagnostic"})
        agent = engine.agents["/"]
        path = agent.directory / "edit.txt"
        path.write_text("unchanged", encoding="utf-8")
        engine.user_input("/", "Edit the file.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        receipt = next(r["content"] for r in agent.rows if r.get("tool_call_id") == "bad-edit")
        self.assertIn("line 1, column", receipt)
        self.assertIn("two backslashes", receipt)
        self.assertIn("literal=true", receipt)
        self.assertEqual(path.read_text(encoding="utf-8"), "unchanged")

    def test_edit_identifies_crlf_regex_mismatch_and_accepts_a_local_retry(self):
        engine = self.harness()
        agent = engine.agents["/"]
        path = agent.directory / "sample.py"
        tools = WorkspaceTools(engine, agent)
        original = b"import io\r\nimport json\r\nimport tempfile\r\n\r\n# keep\r\n"
        path.write_bytes(original)
        args = {"file": path.name, "replacements": [{
            "pattern": r"^(import io)(\n)import json\2import tempfile$",
            "replacement": r"\1\2import json\2import pathlib\2import tempfile",
        }]}
        with self.assertRaisesRegex(ToolError, "matches after normalizing CRLF") as failure:
            engine.invoke(agent, tools, "edit-import", "edit", args)
        self.assertIn(r"\r?\n", str(failure.exception))
        self.assertEqual(path.read_bytes(), original)

        args["replacements"][0]["pattern"] = r"^(import io)(\r?\n)import json\2import tempfile(?=\r?$)"
        engine.invoke(agent, tools, "retry-import", "edit", args)
        self.assertEqual(path.read_bytes(), original.replace(b"import tempfile", b"import pathlib\r\nimport tempfile"))

    def test_literal_line_breaks_in_tool_strings_are_preserved_and_reencoded(self):
        original = "first\n\tsecond"
        write = call("write-lines", "write", file="lines.txt", ranges=[{"text": original}])
        write["function"]["arguments"] = write["function"]["arguments"].replace(r"\n\t", "\n\t")
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [write]},
                              {"role": "assistant", "content": "Written."})
        root = engine.agents["/"]
        engine.user_input("/", "Write the two lines.")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertEqual((root.directory / "lines.txt").read_text(encoding="utf-8"), original)
        replay = next(row for row in engine.model.messages[1] if row.get("tool_calls"))
        text = replay["tool_calls"][0]["function"]["arguments"]
        self.assertEqual(json.loads(text)["ranges"][0]["text"], original)
        self.assertNotIn("\n", text)

    def test_duplicate_json_fields_reject_only_the_ambiguous_calls(self):
        ambiguous = call("duplicate-file", "write")
        ambiguous["function"]["arguments"] = (
            '{"file":"first.txt","file":"second.txt","overwrite":true,"text":"wrong"}')
        nested = call("duplicate-range", "write")
        nested["function"]["arguments"] = (
            '{"file":"first.txt","overwrite":true,"ranges":[{"start":0,"start":1,"end":2,"text":"wrong\nline"}]}')
        valid = call("valid-write", "write", file="third.txt", text="saved")
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [ambiguous, nested, valid]},
                              {"role": "assistant", "content": "Received the diagnostics."})
        root = engine.agents["/"]
        for name in ("first.txt", "second.txt"):
            (root.directory / name).write_text("keep\nboth", encoding="utf-8")

        engine.user_input("/", "Write the selected files.")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        receipts = {r["tool_call_id"]: r["content"] for r in root.rows if r["role"] == "tool"}
        self.assertIn('Duplicate JSON field "file"', receipts["duplicate-file"])
        self.assertIn('Duplicate JSON field "start"', receipts["duplicate-range"])
        for name in ("first.txt", "second.txt"):
            self.assertEqual((root.directory / name).read_text(encoding="utf-8"), "keep\nboth")
        self.assertEqual((root.directory / "third.txt").read_text(encoding="utf-8"), "saved")

    def test_supervisor_input_is_visible_as_automated_in_chatml(self):
        engine = self.harness({"role": "assistant", "content": "ack"})
        engine.user_input("/", "Recorded a model review.", source="supervisor")
        self.wait_for(lambda: bool(engine.model.messages))
        self.assertIn({
            "role": "user", "content": "Automated supervisor message:\nRecorded a model review.",
        }, engine.model.messages[0])
        self.assertTrue(any(row["content"] == "Recorded a model review." and row["source"] == "supervisor"
                            for row in engine.agents["/"].rows if row.get("kind") == "input"))

    def test_inspection_blocks_unadvertised_write_until_another_input(self):
        write = call("write", "write", file="output.txt", ranges=[{"text": "authorized"}])
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [call("tree", "tree")]},
            {"role": "assistant", "content": "", "tool_calls": [write]},
            {"role": "assistant", "content": "", "tool_calls": [write]},
            {"role": "assistant", "content": "Done."},
        )
        root = engine.agents["/"]
        destination = root.directory / "output.txt"
        engine.user_input("/", "Only inspect.", inspect=True)
        self.wait_for(lambda: any("outside this read-only inspection" in r["content"]
                                  for r in root.rows if r.get("kind") == "error"))
        self.assertFalse(destination.exists())
        self.assertIn("read", engine.model.tool_names[0])
        self.assertNotIn("start_process", engine.model.tool_names[0])
        self.assertNotIn("write", engine.model.tool_names[1])
        engine.user_input("/", "Now write it.")
        self.wait_for(lambda: any(r.get("content") == "Done." for r in root.rows))
        self.assertIn("write", engine.model.tool_names[2])
        self.assertEqual(destination.read_text(encoding="utf-8"), "authorized")

    def test_parent_work_order_ends_child_inspection_but_child_ring_does_not(self):
        engine = self.harness(
            {"role": "assistant", "content": "Initial work."},
            {"role": "assistant", "content": "Inspection findings."},
            {"role": "assistant", "content": "Read-only reply to a descendant."},
            {"role": "assistant", "content": "Saving.",
             "tool_calls": [call("write", "write", file="result.txt", ranges=[{"text": "saved"}])]},
            {"role": "assistant", "content": "Saved."},
        )
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.compact(root, "Assign /child.", engine.snapshot(root))
            engine.ring(root, "/child")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        child = engine.agents["/child"]
        engine.user_input(child.path, "Only inspect.", inspect=True)
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        engine.receive(child, "Ring from your child.", "high", "/child/grandchild", kind="ring")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertNotIn("write", engine.model.tool_names[1])
        self.assertNotIn("write", engine.model.tool_names[2])
        engine.ring(root, child.path, note="Now write the result.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertIn("write", engine.model.tool_names[3])
        self.assertEqual((child.directory / "result.txt").read_text(encoding="utf-8"), "saved")

    def test_warning_band_prompts_once_and_keeps_tools_available(self):
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [call("tree", "tree")]},
            {"role": "assistant", "content": "", "tool_calls": [call("tree-again", "tree")]},
            {"role": "assistant", "content": "", "tool_calls": [call("save", "compact", summary="Next action.")]},
            {"role": "assistant", "content": "Done."},
        )
        engine.model.window = 120
        engine.user_input("/", "Continue the work.")
        self.wait_for(lambda: any(r.get("content") == "Done." for r in engine.agents["/"].rows), timeout=8)
        self.assertIn("tree", engine.model.tool_names[1])
        warning = self.harness_message(engine, 1)
        self.assertIn("[DEGRADE]", warning)
        self.assertIn("use compact before starting new work", warning)
        self.assertIn("Next action.", engine.model.messages[-1][1]["content"])
        self.assertEqual(sum(r.get("kind") == "context_degrade" for r in engine.agents["/"].rows), 1)

    def test_read_attaches_an_image_in_degrade_band(self):
        from PIL import Image  # pyright: ignore[reportMissingImports]

        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("first", "read", file="first.png"), call("second", "read", file="second.png")]},
            {"role": "assistant", "content": "Checked."})
        engine.model.window = 120
        root = engine.agents["/"]
        for name in ("first.png", "second.png"):
            Image.new("RGB", (2, 2), "red").save(root.directory / name)
        engine.user_input(root.path, "Inspect the screenshots.")
        self.assertTrue(engine.wait_for_idle(6)["idle"])
        images = [r for r in root.rows if r.get("kind") == "tool_image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(sum(part["type"] == "image_url" for part in images[0]["content"]), 1)
        second = next(r for r in root.rows if r.get("tool_call_id") == "second")
        self.assertIn("Read this file on its own", second["content"])
        self.assertIn("data:image/png;base64,", str(engine.model.messages[1]))

    def test_stale_fixed_target_does_not_ask_for_compaction_at_five_percent(self):
        with patch.dict(os.environ, {"PRAXIS2_COMPACT_TARGET_TOKENS": "10000"}):
            engine = self.harness({"role": "assistant", "content": "", "tool_calls": [call("tree", "tree")]},
                                  {"role": "assistant", "content": "Done."})
        engine.model.window = 1_000_000
        complete = engine.model.complete

        def measured(*args, **kwargs):
            reply, usage = complete(*args, **kwargs)
            return reply, {**usage, "prompt_tokens": 51_696}

        with patch.object(engine.model, "complete", side_effect=measured):
            engine.user_input("/", "Continue the work.")
            self.assertTrue(engine.wait_for_idle(6)["idle"])
        self.assertIn("tree", engine.model.tool_names[1])
        self.assertFalse(any(str(r.get("kind")).startswith("context_") and r["kind"] != "context_binding"
                             for r in engine.agents["/"].rows))

    def test_pressure_checkpoint_preserves_process_wake_live_and_on_legacy_replay(self):
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as engine:
            root = engine.agents["/"]
            with engine.changed:
                engine.append(root, [row("user", "Pressure", kind="context_extreme",
                                         source="harness", priority="high")])
                self.assertFalse(engine.pressure_consumed_wake(root, len(root.rows)))
                engine.append(root, [row("user", "Background ended", kind="process", source="process",
                                         background_process=True, priority=None)])
                self.assertFalse(engine.pressure_consumed_wake(root, len(root.rows)))
                cutoff = len(root.rows)
                engine.append(root, [row("user", "Job ended", kind="process", source="process", priority="high")])
                self.assertFalse(engine.pressure_consumed_wake(root, cutoff))
                usage = {"input_through": len(root.rows)}
                follow = engine.save_forced_turn(root, {"content": "Job finished."}, usage,
                                                 time.monotonic(), "pressure")
                self.assertTrue(follow)
                self.assertTrue(usage["follow"])
                self.assertFalse(engine.pressure_consumed_wake(root, len(root.rows)))
                engine.append(root, [row("user", "Pressure", kind="context_extreme", source="harness",
                                         priority="high"),
                                     row("user", "Decision", kind="input", source="operator", priority="high")])
                legacy = {"input_through": len(root.rows), "follow": False, "checkpoint": "pressure",
                          "compacted": True}
                engine.append(root, [row("assistant", "Saved."), row("_meta", "", kind="usage", usage=legacy)])
                engine.compact(root, "Saved.", engine.snapshot(root), checkpoint="pressure")
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as engine:
            root = engine.agents["/"]
            self.assertIsNotNone(root.wake_at)
            self.assertEqual(root.summary, "Saved.")
            self.assertFalse(root.paused)

    def test_extreme_pressure_saves_a_tool_free_checkpoint_after_plain_reply(self):
        engine = self.harness({"role": "assistant", "content": "Answer"},
                              {"role": "assistant", "content": "", "reasoning_content": "Diagnostic only"},
                              ModelError("Output incomplete", output_limited=True,
                                         usage={"prompt_tokens": 100},
                                         reply={"role": "assistant", "content": "Incomplete checkpoint"}),
                              {"role": "assistant", "content": "Recovered checkpoint."})
        engine.model.window = 100
        with engine.changed:
            root = engine.agents["/"]
            engine.compact(root, "Previous valid memory.", engine.snapshot(root))
        engine.user_input("/", "Answer the question.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertEqual(engine.model.tool_names[1:], [set(), set(), set()])
        self.assertEqual(engine.model.short_retries[1:], [False, True, True])
        self.assertEqual([r["content"] for r in root.rows if r["role"] == "compact"],
                         ["Previous valid memory.", "Recovered checkpoint."])

    def test_extreme_checkpoint_retries_a_rejected_model_reply_without_tools(self):
        engine = self.harness({"role": "assistant", "content": "Answer"},
                              ModelError("The endpoint returned tool protocol markup", retryable=True, protocol_error=True,
                                         usage={"prompt_tokens": 100},
                                         reply={"role": "assistant", "content": "<｜｜DSML｜｜ calls>"}),
                              {"role": "assistant", "content": "Saved after retry."})
        engine.model.window = 100
        engine.user_input("/", "Answer the question.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        agent = engine.agents["/"]
        self.assertFalse(agent.paused)
        self.assertEqual(engine.model.tool_names[1:], [set(), set()])
        self.assertEqual(engine.model.short_retries, [False, False, True])
        self.assertEqual(agent.summary, "Saved after retry.")
        error = next(r for r in agent.rows if r.get("kind") == "error")
        self.assertEqual(error["retry_checkpoint"], "pressure")

    def test_checkpoint_retry_survives_restart(self):
        engine = self.harness({"role": "assistant", "content": "Answer", "tool_calls": [call("t", "tree")]},
                              ModelError("Model connection: TLS EOF", retryable=True))
        engine.model.window = 100
        engine.retry_delay = 60
        engine.user_input("/", "Look at the project.")
        self.wait_for(lambda: any(r.get("retry_checkpoint") == "compact" for r in engine.agents["/"].rows))
        engine.close()

        restarted = self.harness({"role": "assistant", "content": "Checkpoint after restart."},
                                 {"role": "assistant", "content": "Done."})
        self.assertTrue(restarted.wait_for_idle(5)["idle"])
        self.assertEqual(restarted.model.tool_names[0], set())
        self.assertIn("tree", restarted.model.tool_names[1])
        self.assertEqual(restarted.agents["/"].summary, "Checkpoint after restart.")

    def test_failed_process_launch_names_the_executable_without_leaving_a_log(self):
        engine = self.harness(hold=True)
        agent = engine.agents["/"]
        missing = agent.directory / "missing-fixture-command.exe"
        tools = WorkspaceTools(engine, agent)
        logs = agent.log_file.parent / "process" / missing.name
        error = r"Cannot start .*missing-fixture-command\.exe.*Check the installed executable"
        with self.assertRaisesRegex(ToolError, error):
            tools.process("verify", argv=[str(missing)], call_id="missing")
        self.assertEqual(list(logs.glob("*.txt")), [])
        old_log = logs / "run-verify.txt"
        old_log.write_bytes(b"Previous process output")
        with self.assertRaisesRegex(ToolError, error):
            tools.process("verify", argv=[str(missing)], call_id="missing-again")
        self.assertFalse(engine.processes.running)
        self.assertEqual(list(logs.glob("*.txt")), [old_log])
        self.assertEqual(old_log.read_bytes(), b"Previous process output")

    def test_missing_python_suggests_installed_python3(self):
        engine = self.harness(hold=True)
        agent = engine.agents["/"]
        tools = WorkspaceTools(engine, agent)
        with patch("praxis2.processes.subprocess.Popen", side_effect=FileNotFoundError) as launch, \
             patch("praxis2.processes.shutil.which", return_value=sys.executable):
            with self.assertRaisesRegex(ToolError, "Use 'python3'"):
                tools.process("verify", argv=["python", "-V"], call_id="missing-python")
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(launch.call_args.args[0][-2:], ["python", "-V"])
        self.assertFalse(engine.processes.running)
        self.assertEqual(list((agent.directory / ".tmp" / "praxis2").glob("run-*")), [])

    def test_process_exit_starts_a_follow_up_turn_and_log_is_readable(self):
        process = call("p", "process", name="verification", path="verify-cwd",
                       argv=[sys.executable, "-c", "from pathlib import Path; print(Path.cwd().name)"])
        engine = self.harness({"role": "assistant", "content": "ready"},
                              {"role": "assistant", "content": "", "tool_calls": [process]},
                              {"role": "assistant", "content": "waiting"}, {"role": "assistant", "content": "done"})
        root = engine.agents["/"]
        (root.directory / "verify-cwd").mkdir()
        (root.directory / "child").mkdir()
        engine.operator_dispatch("/", "The child is ready to observe.", [{"path": "/child"}])
        child = engine.agents["/child"]
        self.wait_for(lambda: not child.active and any(r.get("content") == "ready" for r in child.rows))
        engine.user_input("/", "run")
        self.wait_for(lambda: any(m.get("call_id") == "p" and "exited with code 0" in m["content"] for m in root.rows),
                      timeout=15)
        exit_report = next(r for r in root.rows if r.get("kind") == "process" and r.get("call_id") == "p")
        self.assertIn("verify-cwd", exit_report["content"])
        self.assertTrue(any("(project-relative)" in r["content"] for r in root.rows
                            if r.get("tool_call_id") == "p"))
        self.assertEqual(exit_report["priority"], "high")
        events = [r for r in root.rows if r.get("kind") == "process_started" and r.get("pid") == exit_report["pid"]]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["role"], "_meta")
        self.assertFalse(any(r.get("pid") == exit_report["pid"] for r in child.rows))
        log = next(root.log_file.parent.glob("process/*/*.txt"))
        self.assertEqual(log.name, "run-verification.txt")
        self.assertIn(f"Output: {log.relative_to(root.directory).as_posix()}", exit_report["content"])
        self.assertEqual(WorkspaceTools(engine, root).read(str(log)), "verify-cwd")
        with self.assertRaises(ToolError):
            WorkspaceTools(engine, root).write(str(log), [{"text": "oops"}], overwrite=True)

    def test_reused_process_name_preserves_the_previous_log(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        engine.draining = True
        for tag in ("first", "second"):
            tools.process("check", [sys.executable, "-c", f"print({tag!r})"], call_id=tag)
            self.wait_for(lambda: not engine.processes.running, timeout=10)
        logs = list(root.log_file.parent.glob("process/*/*.txt"))
        if os.name != "nt":
            self.assertEqual([stat.S_IMODE(log.stat().st_mode) for log in logs], [0o600, 0o600])
        outputs = {log.name: tools.read(str(log)) for log in logs}
        self.assertEqual(outputs.pop("run-check.txt"), "first")
        self.assertEqual(list(outputs.values()), ["second"])

    def test_root_saves_memory_when_waiting_then_receives_exit(self):
        process = call("p", "process", name="verification", argv=[
            sys.executable, "-c", "import time; time.sleep(1.25); print('FINISHED')"])
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [process]},
                              {"role": "assistant", "content": "Wait for test"},
                              {"role": "assistant", "content": "Test was started."},
                              {"role": "assistant", "content": "Saw the result."},
                              {"role": "assistant", "content": "Verification passed."})
        root = engine.agents["/"]
        engine.user_input("/", "Run verification.", track_task=True)
        self.wait_for(lambda: root.summary == "Test was started." and engine.status(root) == "wait")
        self.assertTrue(engine.work.active("/"))
        self.assertTrue(engine.wait_for_idle(15)["idle"])
        self.assertEqual(root.summary, "Verification passed.")
        self.assertTrue(any("Started with:" in r["content"] and "FINISHED" in r["content"] for r in root.rows))

    def test_compact_can_end_a_turn_until_the_next_input(self):
        engine = self.harness({"role": "assistant", "content": "Waiting", "tool_calls": [
            call("c", "compact", summary="Waiting for new information.", wait_for_event=True),
        ]}, {"role": "assistant", "content": "Resumed"})
        engine.user_input("/", "Save the current state and wait.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertEqual(len(engine.model.messages), 1)
        engine.user_input("/", "New information.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertEqual(len(engine.model.messages), 2)
        self.assertIn("Waiting for new information.", engine.model.messages[-1][1]["content"])

    def test_compact_keeps_work_moving_when_the_assignment_has_nothing_to_wait_for(self):
        checkpoint = "The old edition is closed. Verify the new edition next."

        def park_at_restart_boundary(messages, tools, **options):
            with engine.changed:
                engine.hold = True
            return ({
                "role": "assistant", "content": "", "reasoning_content": "A private summary.",
                "tool_calls": [call("checkpoint", "compact", compact=checkpoint, wait_for_event=True)],
            }, {"prompt_tokens": 100, "terminal_public_text": False})

        engine = self.harness()
        root = engine.agents["/"]
        with patch.object(engine.model, "complete", side_effect=park_at_restart_boundary) as complete:
            engine.user_input("/", "Verify the current edition.", track_task=True)
            self.wait_for(lambda: root.summary == checkpoint and not root.active)
            self.assertEqual(complete.call_count, 1)
        self.assertTrue(engine.work.active(root.path))
        self.assertFalse(engine.work.dependencies(root))
        self.assertTrue(root.usage["compacted"])
        self.assertTrue(root.usage["follow"])
        self.assertIsNone(root.own_delivery_row)
        self.assertFalse(any(entry.get("kind") == "error" for entry in root.rows))
        engine.close()

        reopened = self.harness({"role": "assistant", "content": "The new edition is verified."},
                                {"role": "assistant", "content": "Keep the verification evidence."})
        self.assertTrue(reopened.wait_for_idle(4)["idle"])
        self.assertEqual(len(reopened.model.messages), 2)
        self.assertTrue(any("no event to wait for" in str(item["content"]) for item in reopened.model.messages[0]))
        self.assertFalse(reopened.work.active("/"))

    def test_checkpoint_with_only_a_paused_child_remains_runnable(self):
        checkpoint = "The review is paused. Keep the evidence."
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("checkpoint", "compact", compact=checkpoint, wait_for_event=True),
        ]}, hold=True)
        root = engine.agents["/"]
        (root.directory / "reader").mkdir()
        with engine.changed:
            engine.user_input(root.path, "Verify the current result.", track_task=True)
            engine.dispatch_tasks(root, [{"path": "reader", "task": "Review the result."}],
                                  compact="Get an independent review.", structured=True)
            child = engine.agents["/reader"]
            child.paused = True
            root.due = root.grace_due = None
            self.assertFalse(engine.work.can_wait(root))
        self.assertTrue(engine.perform_turn(root, engine.messages(root), len(root.rows), cutoff=engine.work.sequence))
        self.assertTrue(root.usage["compacted"])
        self.assertTrue(root.usage["follow"])
        self.assertIsNone(root.own_delivery_row)
        self.assertTrue(engine.work.active(child.path))
        self.assertIn("Paused children cannot wake you", root.rows[-1]["content"])

    def test_compact_can_wait_for_a_reminder_added_later_in_the_same_batch(self):
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [
                call("checkpoint", "compact", compact="Check when the planned reminder arrives.", wait_for_event=True),
                call("timer", "memory", name="review", content="Review now.", timer_period_s=60),
            ]},
            {"role": "assistant", "content": "The reminder arrived and the review is verified."},
            {"role": "assistant", "content": "The review is complete."},
        )
        root = engine.agents["/"]
        engine.user_input("/", "Review the result when it is due.", track_task=True)
        self.wait_for(lambda: root.usage and root.usage.get("compacted") and not root.active)
        self.assertFalse(root.usage["follow"])
        self.assertEqual(engine.work.dependencies(root), {"timers": ["review"]})
        self.assertEqual(len(engine.model.messages), 1)
        self.assertIsNone(root.wake_at)
        with engine.changed:
            timer = engine.work.note(root, "review")
            engine.work.update_timers(root, engine.work.states[root.path], timer["due"] + 1)
            engine.work.deliver()
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertEqual(len(engine.model.messages), 3)

    def test_compact_can_wait_for_a_managed_process(self):
        program = ("from pathlib import Path\n"
                   "import time\n"
                   "for _ in range(200):\n"
                   "    if Path('finish-check').is_file():\n"
                   "        break\n"
                   "    time.sleep(.02)\n"
                   "else:\n"
                   "    raise SystemExit(7)\n")
        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [
                call("checkpoint", "compact", compact="Wait for the test result.", wait_for_event=True),
                call("check", "process", name="review", argv=[sys.executable, "-c", program], report_interval_s=0),
            ]},
            {"role": "assistant", "content": "The check succeeded."},
            {"role": "assistant", "content": "The review is complete."},
        )
        root = engine.agents["/"]
        gate = root.directory / "finish-check"
        self.addCleanup(gate.touch)
        engine.user_input("/", "Review the test result.", track_task=True)
        self.wait_for(lambda: root.usage and root.usage.get("compacted") and not root.active)
        self.assertFalse(root.usage["follow"])
        self.assertEqual(engine.work.dependencies(root), {"processes": ["review"]})
        self.assertEqual(len(engine.model.messages), 1)
        gate.touch()
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertEqual(len(engine.model.messages), 3)
        self.assertIn("exited with code 0", str(engine.model.messages[1]))

    def test_checkpoint_with_only_preview_processes_remains_runnable(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("checkpoint", "compact", compact="The previews are available.", wait_for_event=True),
        ]}, hold=True)
        root = engine.agents["/"]
        previews = {
            42424: {"agent": root.path, "name": "baseline", "pid": 42424, "deadline": 0, "interval": 0},
            42425: {"agent": root.path, "name": "candidate", "pid": 42425, "deadline": 0, "interval": 0},
        }
        with engine.changed:
            engine.user_input("/", "Keep comparing the two previews.", track_task=True)
            root.due = root.grace_due = None
        with patch.dict(engine.processes.running, previews):
            self.assertEqual(engine.work.dependencies(root), {"processes": ["baseline", "candidate"]})
            self.assertTrue(engine.perform_turn(root, engine.messages(root), len(root.rows), cutoff=engine.work.sequence))
        self.assertTrue(root.usage["compacted"])
        self.assertTrue(root.usage["follow"])
        self.assertTrue(engine.work.active(root.path))
        self.assertIn("Keep working with the preview", root.rows[-1]["content"])

    def test_compact_can_wait_for_a_live_child(self):
        child_started, child_release = threading.Event(), threading.Event()

        def review_child():
            child_started.set()
            if not child_release.wait(4):
                raise AssertionError("Child review was not released.")
            return {"role": "assistant", "content": "The report is correct."}

        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [
                call("dispatch", "tasks", tasks=[{"path": "reviewer", "task": "Check the report."}],
                     compact="Wait for the independent reviewer."),
                call("checkpoint", "compact", compact="Use the review to decide.", wait_for_event=True),
            ]},
            review_child,
            {"role": "assistant", "content": "The report has independent evidence."},
            {"role": "assistant", "content": "The review confirms the result."},
            {"role": "assistant", "content": "The report is ready."},
        )
        self.addCleanup(child_release.set)
        root = engine.agents["/"]
        (root.directory / "reviewer").mkdir()
        engine.user_input("/", "Independently verify the report.", track_task=True)
        self.assertTrue(child_started.wait(4))
        self.wait_for(lambda: root.usage and root.usage.get("compacted") and not root.active)
        self.assertFalse(root.usage["follow"])
        self.assertEqual(engine.work.dependencies(root), {"subagents": ["reviewer"]})
        self.assertEqual(len(engine.model.messages), 2)
        child_release.set()
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertEqual(len(engine.model.messages), 5)
        self.assertIn("delivered assignments", str(engine.model.messages[3]))

    def test_visibility_update_in_current_request_does_not_schedule_another_turn(self):
        engine = self.harness({"role": "assistant", "content": "Done."},
                              {"role": "assistant", "content": "", "tool_calls": [
                                  call("save", "compact", compact="Waiting for review.", wait_for_event=True),
                                  call("review", "memory", name="review", content="Check the review evidence.", timer_period_s=60),
                              ]})
        root = engine.agents["/"]
        child = root.directory / "retired"
        child.mkdir()
        engine.compact(root, "Keep the review criteria.", engine.snapshot(root))
        engine.ring(root, "/retired")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        engine.dispatch_tasks(root, [{"path": "retired", "state": "decommission"}], structured=True)
        self.assertIn("/retired", root.known_visible)
        child.rename(root.directory / "archived")

        engine.user_input("/", "Save state and check the review again at the deadline.", track_task=True)
        self.wait_for(lambda: root.summary == "Waiting for review." and not root.active)

        self.assertIn("Agents no longer visible: retired", "\n".join(
            message["content"] for message in engine.model.messages[-1] if message["role"] == "user"))
        self.assertIsNone(root.wake_at)

    def test_failed_tool_prevents_compact_from_waiting(self):
        engine = self.harness({"role": "assistant", "content": "Dispatching", "tool_calls": [
            call("c", "compact", summary="Dispatch the missing path.", wait_for_event=True),
            call("r", "read", file="missing"),
        ]}, {"role": "assistant", "content": "Reviewed the failure"})
        engine.user_input("/", "Dispatch work.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertEqual(len(engine.model.messages), 2)
        self.assertIn("error:", engine.model.messages[-1][1]["content"])

    def test_tools_execute_in_model_order_across_checkpoints(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("first", "write", file="state.txt", ranges=[{"text": "first"}]),
            call("save-first", "compact", summary="First checkpoint"),
            call("second", "write", file="state.txt", overwrite=True, ranges=[{"text": "second"}]),
            call("save-second", "compact", summary="Second checkpoint"),
        ]}, {"role": "assistant", "content": "Done."})
        agent = engine.agents["/"]
        path = agent.directory / "state.txt"
        checkpoints = []
        compact = engine.compact

        def capture(*args, **kwargs):
            checkpoints.append((args[1], path.read_text(encoding="utf-8").strip()))
            return compact(*args, **kwargs)

        with patch.object(engine, "compact", side_effect=capture):
            engine.user_input("/", "Save both changes in order.")
            self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertEqual(checkpoints, [("First checkpoint", "first"), ("Second checkpoint", "second")])
        projection = engine.model.messages[1][1]["content"]
        self.assertIn("Second checkpoint", projection)
        self.assertNotIn("First checkpoint", projection)
        self.assertNotIn("compact(", projection)

    def test_invalid_compact_leaves_other_calls_independent(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("first", "write", file="first.txt", ranges=[{"text": "first"}]),
            call("invalid", "compact", summary=""),
            call("second", "write", file="second.txt", ranges=[{"text": "second"}]),
        ]}, {"role": "assistant", "content": "Done."})
        agent = engine.agents["/"]
        engine.user_input("/", "Make two changes.")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertIsNone(agent.summary)
        self.assertTrue((agent.directory / "first.txt").is_file())
        self.assertTrue((agent.directory / "second.txt").is_file())
        result = next(row for row in agent.rows if row.get("tool_call_id") == "invalid")
        self.assertIn("error: compact requires nonempty working memory", result["content"])

    def test_context_breakdown_uses_projection_sources_and_plain_chatml(self):
        engine = self.harness({"role": "assistant", "content": "Reviewed."})
        agent = engine.agents["/"]
        process = "A background command finished."
        operator = "Process this request."
        with engine.changed:
            engine.compact(agent, "Keep this decision.", engine.snapshot(agent))
            engine.receive(agent, process, None, "process", kind="process")
            engine.user_input("/", operator)
        self.assertTrue(engine.wait_for_idle(6)["idle"])
        incoming = engine.model.messages[0]
        parts = agent.usage["context_parts"]
        self.assertEqual(parts["compact"], len(incoming[1]["content"]))
        self.assertEqual(parts["event"], len(process))
        self.assertEqual(parts["user"], len(operator))
        self.assertTrue(all(set(message) == {"role", "content"} for message in incoming))

    def test_context_breakdown_excludes_provider_reasoning_from_assistant_text(self):
        messages = [{"role": "assistant", "content": "Reviewed.",
                     "reasoning_content": "Reasoning kept in the trajectory."},
                    {"role": "tool", "content": "Verified."}]

        parts = context_parts(messages, [])

        self.assertEqual(parts, {"tool_specs": 2, "assistant_text": 9, "tool": 9})

    def test_process_preview_keeps_initial_failure_and_latest_output(self):
        engine = self.harness()
        output = Path(self.folder.name) / "process.txt"
        output.write_text("FIRST FAILURE\n" + "verbose warning\n" * 1000 + "LAST LINE\n", encoding="utf-8")
        record = {"output": str(output), "cursor": 0}
        with patch.dict("os.environ", {"PRAXIS2_PROCESS_MAX_CHARS": "180", "PRAXIS2_PROCESS_MAX_LINES": "8"}):
            report = engine.processes.output_since(record)
            self.assertTrue(report.startswith("FIRST FAILURE\n"))
            self.assertTrue(report.endswith("LAST LINE"))
            self.assertIn(str(output), report)
            self.assertLessEqual(len(report.splitlines()), 9)
            self.assertEqual(engine.processes.output_since(record), "")
            with output.open("a", encoding="utf-8") as stream:
                stream.write("NEW OUTPUT\n")
            self.assertEqual(engine.processes.output_since(record), "NEW OUTPUT")

    def test_process_preview_keeps_utf8_across_byte_boundaries(self):
        engine = self.harness()
        output = Path(self.folder.name) / "process.txt"
        line = "A" + "编" * 800 + "🙂" * 200 + "结束!"
        output.write_bytes(line.encode())
        record = {"output": str(output), "cursor": 0}
        with patch.dict("os.environ", {"PRAXIS2_PROCESS_MAX_CHARS": "180", "PRAXIS2_PROCESS_MAX_LINES": "0"}):
            preview = engine.processes.output_since(record)
        self.assertEqual(preview, f"{line[:60]}\n[output truncated; full output: {output}]\n{line[-120:]}")
        self.assertEqual(record["cursor"], len(line.encode()))

    def test_live_process_cursor_keeps_unfinished_utf8_for_next_read(self):
        engine = self.harness()
        output = Path(self.folder.name) / "process.txt"
        mark = "🙂".encode()
        output.write_bytes(b"first\n" + mark[:3])
        record = {"output": str(output), "cursor": 0}
        self.assertEqual(engine.processes.output_since(record, final=False), "first")
        self.assertEqual(record["cursor"], len(b"first\n"))
        self.assertEqual(engine.processes.output_since(record, final=False), "")
        with output.open("ab") as stream:
            stream.write(mark[3:] + b"\n" + mark[:2])
        self.assertEqual(engine.processes.output_since(record, final=False), "🙂")
        with patch("praxis2.builtin_tools.PROCESS_OUTPUT_FALLBACK", None):
            self.assertEqual(engine.processes.output_since(record), "\uFFFD")
        self.assertEqual(engine.processes.output_since(record), "")

    def test_process_exit_references_long_parameters_only_while_original_call_is_visible(self):
        script = ("import sys; print('Started with: literal output'); print('complete', len(sys.stdin.read()))\n# "
                  + "script marker " * 30)
        stdin = "input marker " * 30
        launch = call("long-process", "process", name="verify", argv=[sys.executable, "-c", script],
                      stdin=stdin, reason="Verify standard input.", wait_for_event=True)
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [launch]},
                              {"role": "assistant", "content": "Observed the result."})
        agent = engine.agents["/"]
        engine.user_input(agent.path, "Run the local verification.")
        self.assertTrue(engine.wait_for_idle(8)["idle"])
        result = next(entry for entry in agent.rows if entry.get("process_exit_name") == "verify")
        self.assertIn("script marker", result["content"])
        self.assertIn(stdin, result["content"])
        projected = next(m["content"] for m in engine.model.messages[-1]
                         if m["role"] == "user" and m["content"].startswith("Process verify exited"))
        self.assertIn(f"complete {len(stdin)}", projected)
        self.assertIn("Started with: literal output", projected)
        self.assertIn("Reason: Verify standard input.", projected)
        self.assertIn("Original process call long-process above contains argv, stdin.", projected)
        self.assertNotIn("script marker", projected)
        self.assertNotIn(stdin, projected)
        other = call("long-process", "process", name="verify", argv=[sys.executable, "-V"])
        self.assertEqual(engine.project_process_exit(result["content"], result["process_release_start"], other),
                         result["content"])
        with engine.changed:
            older = {key: value for key, value in result.items() if key != "process_release_start"}
            engine.append(agent, [older])
            self.assertEqual(engine.messages(agent)[-1]["content"], older["content"])
            engine.compact(agent, "Working memory.", engine.snapshot(agent))
            engine.append(agent, [result])
            self.assertEqual(engine.messages(agent)[-1]["content"], result["content"])

    def test_unnamed_process_exit_references_large_launch_arguments(self):
        script = "print('verified')  # " + "large argument " * 30
        launch = call("unnamed-process", "process", argv=[sys.executable, "-c", script],
                      reason="Run a local check.", wait_for_event=True)
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [launch]},
                              {"role": "assistant", "content": "Observed the result."})
        agent = engine.agents["/"]
        engine.user_input(agent.path, "Run the local check.")
        self.assertTrue(engine.wait_for_idle(8)["idle"])
        result = next(entry for entry in agent.rows if entry.get("process_exit_name"))
        self.assertIn(script, result["content"])
        projected = next(m["content"] for m in engine.model.messages[-1]
                         if m["role"] == "user" and m["content"].startswith(f'Process {result["pid"]} exited'))
        self.assertIn("verified", projected)
        self.assertIn("Original process call unnamed-process above contains argv.", projected)
        self.assertNotIn(script, projected)

    def test_process_preview_and_read_handle_native_and_utf8_output(self):
        engine = self.harness()
        root = engine.agents["/"]
        output = root.log_file.parent / "process" / "cmd" / "result.txt"
        output.parent.mkdir(parents=True)
        original = "UTF-8 输出\n".encode() + "错误: 无效参数。\n".encode("gbk")
        output.write_bytes(original)
        record = {"output": str(output), "cursor": 0}
        with patch("praxis2.builtin_tools.PROCESS_OUTPUT_FALLBACK", "gbk"):
            expected = "UTF-8 输出\n错误: 无效参数。"
            self.assertEqual(engine.processes.output_since(record), expected)
            self.assertEqual(WorkspaceTools(engine, root).read(str(output)), expected)
        self.assertEqual(output.read_bytes(), original)

    def test_process_disappearing_offline_returns_unread_output_once(self):
        engine = self.harness()
        root = engine.agents["/"]
        log = root.log_file.parent / "process" / "python" / "result.txt"
        log.parent.mkdir(parents=True)
        prefix = b"previously reported\n"
        log.write_bytes(prefix + b"unread evidence\n")
        (root.log_file.parent / "processes.json").write_text(json.dumps([
            {"agent": "/", "pid": 4000, "created": 1, "call_id": "run", "output": str(log), "cursor": len(prefix)}
        ]), encoding="utf-8")
        engine.close()
        with patch("praxis2.processes.process_identity", return_value=None):
            reopened = self.harness({"role": "assistant", "content": "Received"})
        self.assertTrue(reopened.wait_for_idle(3)["idle"])
        reports = [r for r in reopened.agents["/"].rows if r.get("kind") == "process" and r.get("pid") == 4000]
        self.assertEqual(len(reports), 1)
        self.assertIn("Exit status unknown", reports[0]["content"])
        self.assertIn("unread evidence", reports[0]["content"])
        self.assertNotIn("previously reported", reports[0]["content"])
        reopened.close()
        self.assertTrue(self.harness().wait_for_idle(3)["idle"])

    def test_restart_recovers_process_exit_queued_during_generation(self):
        engine = self.harness()
        root = engine.agents["/"]
        log = root.log_file.parent / "process" / "verification.txt"
        log.parent.mkdir(parents=True)
        log.write_text("final evidence\n", encoding="utf-8")
        journal = root.log_file.parent / "processes.json"
        record = {"agent": root.path, "name": "verification", "pid": 42424, "created": 1,
                  "call_id": "p", "output": str(log), "interval": 0, "deadline": 0, "warned": False}
        with engine.changed:
            engine.draining = True
            root.turn_started_ms = 1
            engine.processes.running[record["pid"]] = record
            engine.processes.save(root)
            before_exit = journal.read_bytes()
            self.assertIsNone(engine.processes.observe_once(record, lambda: 17, 0))
            self.assertEqual(json.loads(journal.read_bytes()), [])
            self.assertTrue(any(r.get("kind") == "process" for r in root.pending))
            self.assertFalse(any(r.get("kind") == "process" for r in root.rows))
        engine.close()

        for reload_old_process_journal in (False, True):
            if reload_old_process_journal:
                journal.write_bytes(before_exit)
            with patch("praxis2.processes.process_identity", return_value=None):
                reopened = Harness(self.folder.name, ScriptedModel([]), hold=True)
            try:
                reports = [r for r in reopened.agents["/"].rows if r.get("kind") == "process"]
                self.assertEqual(len(reports), 1)
                self.assertIn("exited with code 17", reports[0]["content"])
                self.assertIn("final evidence", reports[0]["content"])
                self.assertEqual(json.loads(journal.read_bytes()), [])
            finally:
                reopened.close()

    def test_wait_for_idle_includes_process_exit_followup(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def finish():
            messages = engine.model.messages[-1]
            self.assertTrue(any("exited with code 0" in str(message.get("content")) for message in messages))
            entered.set()
            self.assertTrue(release.wait(10))
            return {"role": "assistant", "content": "Checked the exit."}

        process = call("p", "process", name="verification",
                       argv=[sys.executable, "-c", "print('probe')"])
        checkpoint = call("checkpoint", "compact", compact="Waiting for verification.", wait_for_event=True)
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [process, checkpoint]}, finish)
        engine.user_input("/", "run")
        self.assertFalse(engine.wait_for_idle(0)["idle"])
        self.assertTrue(entered.wait(15))
        self.assertFalse(engine.wait_for_idle(0)["idle"])
        release.set()
        result = engine.wait_for_idle(10)
        self.assertTrue(result["idle"])
        self.assertEqual(result["processes"], [])

    def test_spawn_only_turn_collects_fast_process_result_before_model_continues(self):
        spawn = call("start", "process", name="quick", argv=["fixture"])
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [spawn]},
                              {"role": "assistant", "content": "Verified."})
        root = engine.agents["/"]
        engine.high_delay = .5
        with patch.object(engine.processes, "invoke", return_value="Started process quick. Output: quick.txt"):
            engine.user_input(root.path, "Check whether it passes.")
            self.wait_for(lambda: root.grace_due is not None and not root.active and len(engine.model.messages) == 1)
            with engine.changed:
                self.assertEqual(engine.status(root), "run")
                engine.receive(root, "Process quick exited with code 0. Output: PASSED",
                               "high", "process", kind="process")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertEqual(len(engine.model.messages), 2)
        self.assertIn("PASSED", str(engine.model.messages[-1]))

    def test_process_can_yield_until_exit_without_a_checkpoint(self):
        script = ("from pathlib import Path\nimport time\n"
                  "stop = time.monotonic() + 20\n"
                  "while not Path('release').exists() and time.monotonic() < stop: time.sleep(.05)\n"
                  "assert Path('release').exists()\nprint('COMPLETE')")
        spawn = call("start", "process", name="verification", argv=[sys.executable, "-c", script],
                     wait_for_event=True)
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [spawn]},
                              {"role": "assistant", "content": "Verified."},
                              {"role": "assistant", "content": "Verification returned COMPLETE."})
        root = engine.agents["/"]
        gate = root.directory / "release"
        self.addCleanup(gate.touch)
        engine.user_input(root.path, "Verify the process result.", track_task=True)
        self.wait_for(lambda: engine.status(root) == "wait" and bool(engine.processes.running))
        self.assertEqual(len(engine.model.messages), 1)
        self.assertIsNone(root.summary_version)
        self.assertTrue(engine.work.active(root.path))
        with engine.changed:
            record = next(iter(engine.processes.running.values()))
            self.assertEqual(record["deadline"], 180)
            receipt = next(row["content"] for row in root.rows if row.get("role") == "tool")
            self.assertIn("still running after 180s", receipt)
        gate.touch()
        self.assertTrue(engine.wait_for_idle(10)["idle"])
        self.assertEqual(len(engine.model.messages), 3)
        self.assertTrue(any("Process verification exited with code 0" in str(m["content"])
                            for m in engine.model.messages[1]))

    def test_spawn_recovers_displaced_options_and_waits_for_the_original_command(self):
        def response():
            options = {"output_chars": 0, "path": str(root.directory), "reason": "Verify the fixture.",
                       "wait_for_event": True}
            name = 'verification",", ", ' + json.dumps(options)[1:]
            script = ("from pathlib import Path\nimport time\n"
                      "stop = time.monotonic() + 20\n"
                      "while not Path('release').exists() and time.monotonic() < stop: time.sleep(.05)\n"
                      "assert Path('release').exists()\n"
                      "with Path('started').open('a') as receipt: receipt.write('once\\n')")
            return {"role": "assistant", "content": "", "tool_calls": [
                call("start", "process", name=name, argv=[sys.executable, "-c", script], timeout_spec=1200),
            ]}

        engine = self.harness(response, {"role": "assistant", "content": "The check exited successfully."})
        root = engine.agents["/"]
        gate = root.directory / "release"
        self.addCleanup(gate.touch)
        engine.user_input(root.path, "Run the bounded check.")
        self.wait_for(lambda: bool(engine.processes.running) or len(engine.model.messages) > 1)
        self.assertTrue(engine.processes.running, "The original launch should not require a correction turn.")
        self.wait_for(lambda: not root.active)
        self.assertEqual(len(engine.model.messages), 1)
        self.assertEqual(engine.status(root), "wait")
        gate.touch()
        self.assertTrue(engine.wait_for_idle(10)["idle"])
        self.assertEqual((root.directory / "started").read_text(), "once\n")
        self.assertEqual(len(engine.model.messages), 2)
        receipts = [entry for entry in root.rows if entry.get("process_exit_name") == "verification"]
        self.assertEqual(len(receipts), 1)
        self.assertIn("exited with code 0", receipts[0]["content"])
        self.assertIn('"output_chars": 0', receipts[0]["content"])
        self.assertIn('"soft_timeout_s": 1200', receipts[0]["content"])
        result = next(entry for entry in root.rows if entry.get("tool_call_id") == "start")
        self.assertIn("after 1200s, you get a reminder and the process continues", result["content"])
        [launch] = [tool for entry in root.rows if entry["role"] == "assistant"
                    for tool in entry.get("tool_calls", [])]
        canonical = json.loads(launch["function"]["arguments"])
        self.assertEqual(canonical["name"], "verification")
        self.assertIs(canonical["wait_for_event"], True)
        self.assertEqual(canonical["reason"], "Verify the fixture.")
        self.assertEqual(canonical["soft_timeout_s"], 1200)
        self.assertNotIn("timeout_spec", canonical)

    def test_displaced_process_options_keep_ambiguous_spawns_rejected(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        argv = [sys.executable, "-c", "print('verify')"]
        cases = (
            ('"path": "another-directory", "wait_for_event": true}', {}),
            ('"output_chars": 0}', {"output_chars": 80}),
            ('"output_chars": 0, "output_chars": 80}', {}),
            ('"stdin": "other data"}', {}),
        )
        for suffix, explicit in cases:
            with self.subTest(suffix=suffix, explicit=explicit):
                spawn = call("start", "process", argv=argv, name='verify",", ", ' + suffix, **explicit)
                [(_, call_id, name, args)] = engine.parse_calls({"tool_calls": [spawn]}, root.directory)
                with self.assertRaisesRegex(ToolError, "provide spawn options as separate fields"):
                    engine.invoke(root, tools, call_id, name, args)
        for options in ({"timeout_spec": {"signal": "kill"}}, {"timeout_spec": True}, {"timeout_spec": -1},
                        {"timeout_spec": 10, "soft_timeout_s": 20}, {"timeout_spec": 10, "action": "status"}):
            with self.subTest(options=options):
                process_call = call("invalid", "process", argv=argv, name="verify", **options)
                [(_, call_id, name, args)] = engine.parse_calls({"tool_calls": [process_call]}, root.directory)
                with self.assertRaisesRegex(ToolError, r'soft_timeout_s|Unknown process field "timeout_spec"'):
                    engine.invoke(root, tools, call_id, name, args)
        self.assertFalse(engine.processes.running)

    def test_failed_spawn_with_wait_requests_a_followup_to_correct_it(self):
        spawn = call("start", "process", name="verification", argv=[], wait_for_event=True)
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [spawn]},
                              {"role": "assistant", "content": "Corrected the invocation."})
        engine.user_input("/", "Verify the process result.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertEqual(len(engine.model.messages), 2)
        self.assertIn("Provide a nonempty argv", str(engine.model.messages[1]))

    def test_process_status_wait_uses_the_exit_queued_during_generation(self):
        def answer_while_process_exits():
            root = engine.agents["/"]
            record = {"pid": 172, "created": 1, "name": "quick", "call_id": "start",
                      "output": str(root.log_file.parent / "process/python/run-quick.txt")}
            with engine.changed, patch.object(engine.processes, "release", return_value=""):
                engine.processes.queue_exit(root, record, "exited with code 0", "PASSED")
                engine.work.deliver()
                self.assertTrue(root.pending)
                with self.assertRaisesRegex(ToolError, "No matching managed process"):
                    WorkspaceTools(engine, root).process("other", action="status", wait_for_event=True,
                                                        call_id="wrong-process")
            return {"role": "assistant", "content": "", "tool_calls": [
                call("wait", "process", name="quick", wait_for_event=True)]}

        engine = self.harness(answer_while_process_exits, {"role": "assistant", "content": "Verified."})
        engine.user_input("/", "Verify the result.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertEqual(len(engine.model.messages), 2)
        root = engine.agents["/"]
        waits = [entry for entry in root.rows if entry.get("tool_call_id") == "wait"]
        self.assertEqual(waits[0]["content"], "The process exited during this turn. Its exit result will follow.")
        usages = [entry["usage"] for entry in root.rows if entry.get("kind") == "usage"]
        self.assertFalse(usages[0]["follow"])
        self.assertEqual(sum("PASSED" in message["content"] for message in engine.model.messages[1]), 1)

    def test_named_process_wait_brings_forward_the_default_reminder(self):
        settled = {"role": "assistant", "content": "Probe settled."}
        engine = self.harness(settled, settled)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)

        def release_probes():
            (root.directory / "release").touch()
            self.assertTrue(engine.wait_for_idle(5)["idle"])

        self.addCleanup(release_probes)
        script = ("from pathlib import Path\nimport time\n"
                  "while not Path('release').exists(): time.sleep(.05)")
        with patch.dict(os.environ):
            os.environ.pop("PRAXIS2_PROCESS_SOFT_TIMEOUT_S", None)
            tools.process("probe", [sys.executable, "-c", script], call_id="start")
            tools.process("other", [sys.executable, "-c", script], call_id="other-start")
            tools.process("explicit", [sys.executable, "-c", script],
                          soft_timeout_s=900, call_id="explicit-start")
        with engine.changed:
            probe = engine.processes.named(root, "probe")
            explicit = engine.processes.named(root, "explicit")
            self.assertEqual(probe["deadline"], 3600)
            tools.process("probe", action="status", call_id="inspect")
            self.assertEqual(probe["deadline"], 3600)
            requested = time.time()
            tools.process("probe", action="status", wait_for_event=True, call_id="wait")
            self.assertLessEqual(probe["created"] + probe["deadline"], requested + 182)
            self.assertIsNone(engine.processes.notice_due(probe, requested + 175, requested))
            self.assertEqual(engine.processes.notice_due(probe, requested + 182, requested), "timeout")
            journal = json.loads((root.log_file.parent / "processes.json").read_text(encoding="utf-8"))
            saved = next(record for record in journal if record["name"] == "probe")
            self.assertEqual(saved["deadline"], probe["deadline"])
            tools.process("explicit", action="status", wait_for_event=True, call_id="explicit-wait")
            self.assertEqual(explicit["deadline"], 900)
            self.assertEqual(saved["spawn_deadline"], 3600)
            other = engine.processes.named(root, "other")
            self.assertEqual(other["deadline"], 3600)
            requested = time.time()
            tools.process(action="status", wait_for_event=True, call_id="wait-any")
            self.assertLessEqual(other["created"] + other["deadline"], requested + 182)
            self.assertEqual(probe["deadline"], saved["deadline"])
            self.assertEqual(explicit["deadline"], 900)

    def test_process_status_wait_does_not_sleep_again_after_the_only_timeout_notice(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        record = {"agent": root.path, "name": "verify", "pid": 172, "argv": ["python", "verify.py"],
                  "cwd": str(root.directory), "started_at": "2026-01-01T00:00:00+00:00",
                  "output": str(root.log_file.parent / "process/python/run-verify.txt"),
                  "deadline": 180, "warned": True}
        log = Path(record["output"])
        log.parent.mkdir(parents=True)
        log.write_text("Still verifying.", encoding="utf-8")
        log_name = log.relative_to(root.directory).as_posix()
        with engine.changed, patch.dict(engine.processes.running, {172: record}):
            with self.assertRaisesRegex(ToolError, "already sent its soft timeout reminder"):
                tools.process("verify", action="status", wait_for_event=True, call_id="wait")
            self.assertIn('"pid": 172', tools.process("verify", action="status", call_id="status"))
            self.assertFalse(engine.work.can_wait(root))
            self.assertFalse(tools.read(log_name).running_log_has_deadline)
            record["hard_timeout_s"] = 300
            self.assertTrue(engine.work.can_wait(root))
            self.assertTrue(tools.read(log_name).running_log_has_deadline)
            self.assertIn('"pid": 172', tools.process("verify", action="status",
                                                     wait_for_event=True, call_id="bounded-wait"))
            record["background"] = True
            self.assertFalse(engine.work.can_wait(root))
            self.assertFalse(tools.read(log_name).running_log_has_deadline)

    def test_process_status_shows_only_owned_records_and_duplicate_spawn_returns_existing_record(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        preview = {"agent": root.path, "name": "preview", "pid": 172, "argv": ["python", "preview.py"],
                   "cwd": str(root.directory), "started_at": "2026-01-01T00:00:00+00:00",
                   "output": str(root.log_file.parent / "process/python/run-preview.txt")}
        other = {**preview, "agent": "/child", "name": "other", "pid": 173}
        self.assertIn("To start the next command, pass argv.", tools.process(None, action="status", call_id="empty"))
        with self.assertRaisesRegex(ToolError, r"No matching managed process to wait for.*wait_for_event=true on the spawn"):
            tools.process(None, action="status", wait_for_event=True, call_id="empty-wait")
        with engine.changed, patch.dict(engine.processes.running, {172: preview, 173: other}), \
                patch.object(engine.processes, "start") as start:
            listing = engine.invoke(root, tools, "list", "process", {"action": "status"})
            self.assertEqual(listing, tools.process(None, action="status", call_id="all"))
            self.assertEqual(listing, engine.invoke(root, tools, "list-default", "process", {}))
            self.assertEqual(listing, tools.process("preview", action="status", call_id="named"))
            self.assertEqual(listing, tools.process("preview", action="status", wait_for_event=True, call_id="wait"))
            self.assertEqual(listing, engine.invoke(root, tools, "wait-default", "process",
                                                    {"name": "preview", "wait_for_event": True}))
            self.assertEqual(listing, engine.invoke(root, tools, "wait-null", "process",
                                                    {"name": "preview", "wait_for_event": True, "action": None}))
            self.assertIn(None, declare_function(WorkspaceTools.process)["function"]["parameters"]
                          ["properties"]["action"]["enum"])
            self.assertIn('"pid": 172', listing)
            self.assertIn('"output": ".praxis2/process/python/run-preview.txt"', listing)
            self.assertNotIn('"pid": 173', listing)
            self.assertEqual(tools.process("other", action="status", call_id="other"),
                             'No managed process named "other".')
            with self.assertRaisesRegex(ToolError, r'Existing record: .*"pid": 172'):
                tools.process("preview", argv=["python", "replacement.py"], call_id="retry")
            with self.assertRaisesRegex(ToolError, "Process action must be one of"):
                tools.process("preview", action="check", call_id="unknown-action")
            start.assert_not_called()

    def test_process_temporary_directories_are_owned_by_each_run(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "review").mkdir()
        engine.operator_dispatch("/", "Independent check.", [{"path": "/review"}])
        child = engine.agents["/review"]
        check = """
import json, os, sys, tempfile
from pathlib import Path
temporary = Path(tempfile.gettempdir())
marker = temporary / 'owned-marker'
previous = marker.read_text() if marker.exists() else None
marker.write_text(sys.argv[2])
Path(sys.argv[1] + '.json').write_text(json.dumps({
    'temporary': str(temporary),
    'previous': previous,
    'env': [os.environ[name] for name in ('TMPDIR', 'TEMP', 'TMP')],
}))
"""

        def verify(agent, tag, value):
            tools = WorkspaceTools(engine, agent)
            tools.process(tag, argv=[sys.executable, "-c", check, tag, value], call_id=tag)
            self.wait_for(lambda: any(r.get("process_exit_name") == tag for r in agent.rows))
            return json.loads((agent.directory / (tag + ".json")).read_text())

        first = verify(root, "first", "parent")
        peer = verify(child, "peer", "child")
        for agent, result in ((root, first), (child, peer)):
            base = agent.directory / ".tmp" / "praxis2"
            temporary = Path(result["temporary"])
            self.assertEqual(temporary.parent, base)
            self.assertEqual(result["env"], [str(temporary)] * 3)
            self.assertEqual((base / ".gitignore").read_text(), "*\n")
            if sys.platform.startswith("linux") and Path("/proc/thread-self/children").is_file():
                self.assertFalse(temporary.exists())
            self.assertIsNone(result["previous"])
        engine.close()
        engine = self.harness(hold=True)
        recovered = verify(engine.agents["/"], "recovered", "parent again")
        self.assertNotEqual(first["temporary"], recovered["temporary"])
        self.assertIsNone(recovered["previous"])

    @unittest.skipIf(os.name == "nt", "Creating a directory symlink may require administrator rights")
    def test_managed_temp_resolves_an_explicit_backing_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / ".tmp").mkdir()
            backing = root / "backing"
            backing.mkdir()
            link = root / ".tmp" / "praxis2"
            link.symlink_to(backing, target_is_directory=True)
            with self.assertRaisesRegex(ToolError, "inside your repository"):
                create_command_scratch(root)
            self.assertEqual(list(backing.iterdir()), [])
            link.unlink()
            inside = root / ".tmp" / "backing"
            inside.mkdir()
            link.symlink_to(inside, target_is_directory=True)
            scratch = create_command_scratch(root)
            env = child_environment(scratch)
            self.assertEqual(scratch.parent, inside)
            self.assertEqual([env[key] for key in ("TMPDIR", "TEMP", "TMP")], [str(scratch)] * 3)
            self.assertEqual((inside / ".gitignore").read_text(), "*\n")

    def test_managed_temporary_paths_cross_from_wsl_to_windows(self):
        scratch = Path(self.folder.name)
        existing = "OTHER/l:TMPDIR/p:Temp/u:TMP"
        with patch.dict(os.environ, {"WSLENV": existing}), patch("praxis2.processes.WSL_HOST", True):
            env = child_environment(scratch)
        self.assertEqual(env["WSLENV"], "OTHER/l:TMPDIR/pw:TEMP/pw:TMP/pw")
        self.assertEqual([env[key] for key in ("TMPDIR", "TEMP", "TMP")], [str(scratch)] * 3)
        with patch.dict(os.environ, {"WSLENV": existing}), patch("praxis2.processes.WSL_HOST", False):
            self.assertEqual(child_environment(scratch)["WSLENV"], existing)

    def test_unnamed_process_returns_pid_and_exit_result(self):
        launch = {"role": "assistant", "content": "", "tool_calls": [
            call("spawn", "process", argv=[sys.executable, "-c", "print(input())"],
                 stdin="unnamed result\n", wait_for_event=True),
        ]}
        engine = self.harness(launch, {"role": "assistant", "content": "Verified."})
        engine.user_input("/", "Verify the result.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        rows = engine.agents["/"].rows
        receipt = next(r["content"] for r in rows if r["role"] == "tool" and r.get("tool_call_id") == "spawn")
        pid = receipt.split()[2].rstrip(".")
        self.assertTrue(pid.isdecimal(), receipt)
        result = next(r for r in rows if r.get("process_exit_name") == pid)
        self.assertIn(f"Process {pid} exited with code 0.", result["content"])
        self.assertIn("unnamed result", result["content"])

    def test_periodic_process_update_requires_new_output(self):
        engine = self.harness()
        root = engine.agents["/"]
        log = root.log_file.parent / "process" / "python" / "buffered.txt"
        log.parent.mkdir(parents=True)
        log.touch()
        record = {"agent": root.path, "name": "buffered", "pid": 42424, "output": str(log),
                  "interval": 1, "deadline": 0, "warned": False, "call_id": "p", "created": time.time()}
        with engine.changed, patch.object(engine.processes, "save") as save:
            engine.processes.running[record["pid"]] = record
            mark = len(root.rows)
            then = engine.processes.observe_once(record, lambda: None, 0)
            self.assertGreater(then, 0)
            self.assertEqual(len(root.rows), mark)
            self.assertIsNone(root.wake_at)
            save.assert_not_called()
            log.write_text("New progress.", encoding="utf-8")
            engine.processes.observe_once(record, lambda: None, 0)
            self.assertIn("New progress.", root.rows[-1]["content"])
            self.assertEqual(root.rows[-1]["priority"], "low")
            save.assert_called_once()

    def test_process_exit_log_read_allows_concurrent_input(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        started, release = threading.Event(), threading.Event()
        original = engine.processes.read_pending_output

        def slow_log(record, *, final=True):
            started.set()
            if not release.wait(5):
                raise AssertionError("Process log read was not released")
            return original(record, final=final)

        with patch.object(engine.processes, "read_pending_output", side_effect=slow_log):
            engine.processes.start(root, "probe", WorkspaceTools(engine, root),
                                   [sys.executable, "-c", "print('exit evidence')"], name="probe")
            with ThreadPoolExecutor(max_workers=1) as inputs:
                try:
                    self.assertTrue(started.wait(4))
                    pending = inputs.submit(engine.user_input, "/", "New assignment.", track_task=True)
                    self.assertEqual(pending.result(timeout=2), "recorded")
                finally:
                    release.set()
            self.wait_for(lambda: any(entry.get("process_exit_name") == "probe" for entry in root.rows))
        with engine.changed:
            self.assertFalse(engine.processes.running)
            events = [entry for entry in root.rows if entry.get("kind") == "process"]
            self.assertEqual(len(events), 1)
            self.assertIn("exited with code 0", events[0]["content"])
            self.assertIn("exit evidence", events[0]["content"])
            self.assertEqual(engine.work.view(root)["tasks"][0]["task"], "New assignment.")

    def test_process_exit_retries_a_busy_journal_without_losing_the_monitor(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        processes = engine.processes
        tools = WorkspaceTools(engine, root)
        save = processes.save
        failures = 0

        def busy_journal(owner):
            nonlocal failures
            if not processes.running and failures < 2:
                failures += 1
                raise PermissionError("process journal is busy")
            save(owner)

        with self.assertLogs("praxis2.processes", "ERROR") as logs, patch.object(processes, "save", busy_journal):
            tools.process("first", argv=[sys.executable, "-c", "print('first output')"], call_id="first")
            self.wait_for(lambda: failures == 2 and not processes.watches)
        self.assertEqual(len(logs.records), 1)
        self.assertTrue(processes.thread.is_alive())
        tools.process("second", argv=[sys.executable, "-c", "print('second output')"], call_id="second")
        self.wait_for(lambda: not processes.watches)
        with engine.changed:
            exits = [entry for entry in root.rows if entry.get("process_exit_name")]
            self.assertEqual([entry["process_exit_name"] for entry in exits], ["first", "second"])
            for entry in exits:
                self.assertIn(f"{entry['process_exit_name']} output", entry["content"])
                self.assertIn("exited with code 0", entry["content"])
            self.assertEqual(sum(entry.get("kind") == "process_ended" for entry in root.rows), 2)
            self.assertEqual(json.loads((root.log_file.parent / "processes.json").read_bytes()), [])

    def test_disabling_report_during_log_read_preserves_exit_output(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        log = root.log_file.parent / "progress.txt"
        log.write_text("Unreported evidence.", encoding="utf-8")
        record = {"agent": root.path, "name": "worker", "pid": 42424, "output": str(log),
                  "interval": 1, "deadline": 0, "warned": False, "call_id": "p", "created": time.time(),
                  "cursor": 0}
        with engine.changed:
            engine.processes.running[record["pid"]] = record
        original = engine.processes.read_pending_output

        def disable_report(snapshot, *, final):
            engine.processes.set_report_interval(root, record, 0)
            return original(snapshot, final=final)

        mark = len(root.rows)
        with patch.object(engine.processes, "read_pending_output", side_effect=disable_report):
            engine.processes.observe_once(record, lambda: None, 0)
        self.assertEqual(record["cursor"], 0)
        self.assertEqual(len(root.rows), mark)
        engine.processes.observe_once(record, lambda: 0, 0)
        self.assertIn("Unreported evidence.", root.rows[-1]["content"])

    def test_host_resources_and_status_queries_do_not_leave_write_recovery_markers(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("host", "process", action="resources", reason="Check capacity before starting a build."),
            call("processes", "process"),
            call("children", "tasks", tasks=[]),
        ]}, {"role": "assistant", "content": "Capacity checked."})
        root = engine.agents["/"]
        ram = MagicMock(available=7 * 2**30, total=32 * 2**30)
        temporary = root.directory / ".tmp"
        temporary.mkdir()
        free = {root.directory: 2**30, temporary: 3 * 2**30, Path("/tmp"): 0}  # noqa: S108
        with patch("praxis2.processes.psutil.virtual_memory", return_value=ram), \
                patch("praxis2.processes.psutil.cpu_percent", return_value=37) as cpu, \
                patch("praxis2.processes.shutil.disk_usage", side_effect=lambda p: MagicMock(free=free[p])):
            engine.user_input(root.path, "Check capacity and current work.")
            self.assertTrue(engine.wait_for_idle(5)["idle"])
        cpu.assert_called_once_with(interval=.1)
        results = {r["tool_call_id"]: r["content"] for r in root.rows if r["role"] == "tool"}
        self.assertIn("7.0 / 32.0 GiB RAM available", results["host"])
        self.assertIn("CPU 37% over 100 ms", results["host"])
        self.assertIn("Disk free: workspace 1.00 GiB, temp directory 3.00 GiB", results["host"])
        if os.name != "nt" and Path("/tmp").is_dir():  # noqa: S108
            self.assertIn("/tmp 0.00 GiB", results["host"])  # noqa: S108
        self.assertTrue(results["processes"].startswith("No managed processes."))
        self.assertEqual(results["children"], "No direct child Agents.")
        self.assertFalse(any(r.get("kind") == "tools_started" for r in root.rows))
        self.assertFalse(engine.processes.running)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux cgroup resource check")
    def test_process_resources_distinguishes_service_and_pool_rejections(self):
        engine = self.harness()
        root = engine.agents["/"]
        service = root.directory / "service"
        supervisor = service / "supervisor"
        pool = service / "praxis2-commands"
        supervisor.mkdir(parents=True)
        pool.mkdir()
        for group, current, maximum, rejected in ((service, 13, 20, 1), (pool, 10, 12, 4)):
            (group / "pids.current").write_text(str(current))
            (group / "pids.max").write_text(str(maximum))
            (group / "pids.events").write_text("max 100\n")
            (group / "pids.events.local").write_text(f"max {rejected}\n")
        with patch("praxis2.process_exit.cgroup_membership", return_value=supervisor), \
                patch.dict(os.environ, {"PRAXIS2_PROCESS_TASK_POOL_LIMIT": "12"}):
            result = WorkspaceTools(engine, root).process(call_id="capacity", action="resources")

        self.assertIn("service 13 / 20, local rejected forks in current counter 1", result)
        self.assertIn("shared command pool 10 / 12, local rejected forks in current counter 4", result)
        self.assertNotIn("local rejected forks in current counter 100", result)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux cgroup resource check")
    def test_named_process_status_reports_only_its_own_cgroup_capacity(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        gate = root.directory / "release"
        def release_probe():
            gate.touch()
            self.wait_for(lambda: not engine.processes.running)

        self.addCleanup(release_probe)
        script = ("from pathlib import Path\nimport time\n"
                  "while not Path('release').exists(): time.sleep(.05)")
        with engine.changed:
            engine.draining = True
            tools.process("preview", argv=[sys.executable, "-c", script], call_id="start", hard_timeout_s=10)
            record = engine.processes.named(root, "preview")
            group = root.directory / f"praxis2-process-{record['exit_token']}"
            group.mkdir()
            (group / "pids.current").write_text("80")
            (group / "pids.max").write_text("192")
            (group / "pids.events").write_text("max 100\n")
            (group / "pids.events.local").write_text("max 7\n")
            with patch("praxis2.process_exit.cgroup_membership", return_value=group) as membership:
                status = tools.process("preview", action="status", call_id="diagnose")
                membership.assert_called_once_with(record["pid"])
                listing = tools.process(action="status", call_id="listing")
                membership.assert_called_once_with(record["pid"])
            with patch("praxis2.process_exit.cgroup_membership", return_value=group.parent / "other-group"):
                unrelated = tools.process("preview", action="status", call_id="stale")

        self.assertIn("Linux command processes and threads: 80 / 192, local rejected forks in current counter 7.", status)
        self.assertNotIn("local rejected forks in current counter 100", status)
        self.assertNotIn("Linux command processes and threads", listing)
        self.assertNotIn("Linux command processes and threads", unrelated)

    def test_process_report_preserves_live_log_and_exit_receipt(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        gate = root.directory / "release"
        self.addCleanup(gate.touch)
        script = ("from pathlib import Path\nimport time\n"
                  "print('ACCESS LOG', flush=True)\n"
                  "deadline = time.monotonic() + 20\n"
                  "while not Path('release').exists() and time.monotonic() < deadline: time.sleep(.05)\n"
                  "assert Path('release').exists()")
        with engine.changed:
            engine.draining = True
            tools.process("preview", argv=[sys.executable, "-c", script], call_id="start",
                          report_interval_s=300, soft_timeout_s=0)
            record = next(iter(engine.processes.running.values()))
            pid = record["pid"]
            with patch.object(engine.processes, "save", side_effect=OSError("test journal failure")):
                with self.assertRaisesRegex(OSError, "test journal failure"):
                    tools.process("preview", action="report", report_interval_s=0, call_id="failed")
            self.assertEqual(record["interval"], 300)
            self.assertNotIn("spawn_interval", record)
            self.assertEqual(tools.process("preview", action="report", report_interval_s=0, call_id="mute"),
                             'Periodic updates for "preview": off.')
            journal = json.loads((root.log_file.parent / "processes.json").read_text(encoding="utf-8"))[0]
            self.assertEqual((journal["pid"], journal["interval"], journal["spawn_interval"]), (pid, 0, 300))
            self.assertIn('"report_interval_s": 0', tools.process("preview", action="status", call_id="verify"))
        log = Path(record["output"])
        self.wait_for(lambda: "ACCESS LOG" in log.read_text(encoding="utf-8"))
        with engine.changed:
            self.assertEqual(engine.processes.observe_once(record, lambda: None, 0), 0)
            self.assertFalse(any(r.get("kind") == "process" for r in root.rows))
        gate.touch()
        self.wait_for(lambda: any(r.get("kind") == "process" for r in root.rows))
        receipt = next(r for r in root.rows if r.get("kind") == "process")
        self.assertNotIn(pid, engine.processes.running)
        self.assertEqual(receipt["priority"], "high")
        self.assertIn("ACCESS LOG", receipt["content"])
        self.assertIn('"report_interval_s": 300', receipt["content"])

    @unittest.skipUnless(os.name == "nt", "requires Windows WSL launchers")
    def test_process_preserves_legacy_wsl_bash_script_arguments(self):
        import shutil

        wsl = shutil.which("wsl.exe")
        bash = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "bash.exe"
        if not wsl or not bash.is_file() or subprocess.run([wsl, "--exec", "true"], capture_output=True,
                                                           timeout=15).returncode:
            self.skipTest("WSL is not available.")
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        script = """value=$(printf '%s' kept); false; code=$?; printf '%s|%s\\n' "$value" "$code" """
        tools.process(name="literal", argv=[str(bash), "-lc", script], call_id="wsl-literal")
        self.wait_for(lambda: any(x.get("process_exit_name") == "literal" for x in root.rows), timeout=15)
        receipt = next(x for x in root.rows if x.get("process_exit_name") == "literal")
        self.assertIn("kept|1", receipt["content"])

    def test_process_can_limit_automatic_output_without_changing_the_log(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        text = "head\n" + "probe detail " * 200 + "\ntail\n"
        script = root.directory / "verbose.py"
        script.write_text(f"print({text!r}, end='')\nraise SystemExit(7)\n", encoding="utf-8")
        argv = [sys.executable, str(script)]
        process_spec = next(item["function"] for item in engine.tool_specs(root)
                            if item["function"]["name"] == "process")
        self.assertEqual(process_spec["parameters"]["properties"]["output_chars"]["minimum"], 0)
        self.assertEqual("hard_timeout_s" in process_spec["parameters"]["properties"], os.name != "nt")
        if os.name == "nt":
            with self.assertRaisesRegex(ToolError, "set a deadline in the command and omit hard_timeout_s"):
                engine.invoke(root, tools, "unsupported-timeout", "process", {"argv": argv, "hard_timeout_s": 1})
        with engine.changed:
            engine.draining = True
            with self.assertRaisesRegex(ToolError, "output_chars"):
                tools.process("invalid", argv=argv, call_id="bad", output_chars=-1)
            with self.assertRaisesRegex(ToolError, 'Unknown process field "chars"'):
                engine.invoke(root, tools, "unknown-limit", "process", {"argv": argv, "chars": 60})
            with self.assertRaisesRegex(ToolError, 'Unknown process field "chars"'):
                engine.invoke(root, tools, "status-limit", "process",
                              {"action": "status", "output_chars": 60, "chars": 0})
            with self.assertRaisesRegex(ToolError, "provide spawn options as separate fields"):
                engine.invoke(root, tools, "misplaced-options", "process", {
                    "argv": argv,
                    "name": 'unit"," , "output_chars": 2000, "path": "child", "wait_for_event": true}',
                })
            self.assertFalse(engine.processes.running)
            engine.invoke(root, tools, "quiet", "process",
                          {"name": "quiet", "argv": argv, "output_chars": 0, "chars": "unused"})
            engine.invoke(root, tools, "excerpt", "process",
                          {"name": "excerpt", "argv": argv, "output_chars": 60, "chars": 0})
            records = {record["name"]: record for record in engine.processes.running.values()}
            journal = json.loads((root.log_file.parent / "processes.json").read_text(encoding="utf-8"))
            self.assertEqual({record["name"]: record["output_chars"] for record in journal},
                             {"quiet": 0, "excerpt": 60})
        self.wait_for(lambda: sum(r.get("kind") == "process" for r in root.rows) == 2, timeout=10)
        receipts = {r["process_exit_name"]: r["content"] for r in root.rows if r.get("kind") == "process"}
        for name, record in records.items():
            log = Path(record["output"])
            self.assertEqual(log.read_text(encoding="utf-8"), text)
            self.assertIn("exited with code 7", receipts[name])
            self.assertIn(f'"output_chars": {record["output_chars"]}', receipts[name])
            self.assertIn("probe detail", tools.read(str(log), ranges=[{"start": 1, "end": 2}]))
        self.assertNotIn("probe detail", receipts["quiet"])
        self.assertIn("output truncated", receipts["excerpt"])
        self.assertIn("\nhead\n", receipts["excerpt"])
        self.assertIn("\ntail\n", receipts["excerpt"])

    def test_process_capture_off_discards_both_output_streams_at_launch(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        fixture = ("synthetic-stdout-value", "synthetic-stderr-value")
        (root.directory / "fixture.txt").write_text("\n".join(fixture), encoding="utf-8")
        program = ("from pathlib import Path; import sys; "
                   "out, err = Path('fixture.txt').read_text().splitlines(); "
                   "print(out); print(err, file=sys.stderr); sys.exit(7)")
        args = {"name": "private-check", "argv": [sys.executable, "-c", program]}
        process_spec = next(item["function"] for item in engine.tool_specs(root)
                            if item["function"]["name"] == "process")
        self.assertEqual(process_spec["parameters"]["properties"]["capture_output"]["type"], "boolean")
        with self.assertRaisesRegex(ToolError, "capture_output"):
            engine.invoke(root, tools, "invalid-capture", "process", {**args, "capture_output": "false"})
        self.assertFalse(engine.processes.running)
        started = engine.invoke(root, tools, "private-check", "process", {**args, "capture_output": False})
        self.assertIn("Output capture is off.", started)
        self.wait_for(lambda: any(row.get("process_exit_name") == "private-check" for row in root.rows))
        receipt = next(row for row in root.rows if row.get("process_exit_name") == "private-check")
        self.assertIn("exited with code 7", receipt["content"])
        self.assertIn('"capture_output": false', receipt["content"])
        log = Path(receipt["log_path"])
        self.assertEqual(log.read_bytes(), b"")
        self.assertIn("is empty.", tools.read(str(log)))
        self.assertEqual(tools.grep("synthetic-.*-value", path=str(log)), "(no matches)")
        persisted = root.log_file.read_text(encoding="utf-8")
        for marker in fixture:
            self.assertNotIn(marker, persisted)

    def test_successful_process_uses_short_excerpt_unless_explicitly_overridden(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        text = "Start\n" + "A" * 1800 + "\nMiddle evidence\n" + "B" * 1800 + "\nResult\n"
        script = root.directory / "check.py"
        script.write_text(f"import sys\nprint({text!r}, end='')\nraise SystemExit(int(sys.argv[1]))\n", encoding="utf-8")
        options = {"PRAXIS2_PROCESS_SUCCESS_MAX_CHARS": "2000", "PRAXIS2_PROCESS_MAX_CHARS": "8000"}
        launches = (("success", 0, {}), ("failure", 7, {}), ("long", 0, {"output_chars": 4000}))
        with patch.dict(os.environ, options):
            for name, code, extra in launches:
                tools.process(name, argv=[sys.executable, str(script), str(code)], call_id=name, **extra)
            self.wait_for(lambda: sum(bool(entry.get("process_exit_name")) for entry in root.rows) == 3)
        results = {entry["process_exit_name"]: entry for entry in root.rows if entry.get("process_exit_name")}
        for name, code, _ in launches:
            result = results[name]
            self.assertEqual(Path(result["log_path"]).read_text(encoding="utf-8"), text)
            self.assertIn(f"exited with code {code}", result["content"])
            self.assertIn("\nResult\n", result["content"])
        self.assertIn("[output truncated;", results["success"]["content"])
        self.assertNotIn("Middle evidence", results["success"]["content"])
        self.assertIn("Middle evidence", tools.read(results["success"]["log_path"], ranges=[{"start": 2, "end": 3}]))
        self.assertIn("Middle evidence", results["failure"]["content"])
        self.assertIn("Middle evidence", results["long"]["content"])

    def test_process_log_preserves_utf8_child_output_after_wsl_diagnostic(self):
        engine = self.harness()
        root = engine.agents["/"]
        log = root.log_file.parent / "process" / "bash" / "mixed.txt"
        log.parent.mkdir(parents=True)
        raw = ("wsl: 检测到代理设置。\r\nwsl: 附加提示。\n".encode("utf-16-le")
               + "哈希\t9b2908c20586\ndocs_exit=0\n".encode())
        log.write_bytes(raw)
        tools = WorkspaceTools(engine, root)
        expected = "wsl: 检测到代理设置。\nwsl: 附加提示。\n哈希\t9b2908c20586\ndocs_exit=0"
        self.assertEqual(tools.read(str(log)), expected)
        raw_window = tools.read(str(log), byte_offset=0, byte_limit=len(raw))
        self.assertEqual("\n".join(raw_window.splitlines()[1:]), expected)
        event_output = engine.processes.output_since({"output": str(log)})
        self.assertEqual("\n".join(event_output.splitlines()), expected)
        self.assertEqual(log.read_bytes(), raw)
        ordinary = root.directory / "mixed.txt"
        ordinary.write_bytes(raw)
        with self.assertRaisesRegex(ToolError, "is binary"):
            tools.read(str(ordinary))

    def test_grep_accepts_a_named_process_log_without_exposing_internal_records(self):
        engine = self.harness()
        root = engine.agents["/"]
        log = root.log_file.parent / "process" / "node" / "booking.txt"
        log.parent.mkdir(parents=True)
        log.write_text("start\nfirst failure: end hour not hit-testable\ncleanup complete\n",
                       encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        self.assertIn("first failure: end hour not hit-testable",
                      tools.grep("first failure", path=str(log)))
        with self.assertRaisesRegex(ToolError, "internal records"):
            tools.grep("failure", path=str(root.log_file))
        with self.assertRaisesRegex(ToolError, "internal records"):
            tools.grep("failure", path=str(log.parent), globs=["*.txt"])
        other_log = root.directory / "child" / ".praxis2" / "process" / "node" / "test.txt"
        other_log.parent.mkdir(parents=True)
        other_log.write_text("private log\n", encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "owning Agent"):
            tools.grep("failure", path=str(other_log))
        with self.assertRaisesRegex(ToolError, "workspace evidence file"):
            tools.read(str(other_log))

    def test_empty_live_process_log_explains_how_to_wait(self):
        engine = self.harness()
        root = engine.agents["/"]
        log = root.log_file.parent / "process" / "python" / "buffered.txt"
        log.parent.mkdir(parents=True)
        log.touch()
        tools = WorkspaceTools(engine, root)
        with engine.changed:
            record = {"agent": root.path, "name": "buffered", "pid": 42424, "output": str(log)}
            with patch.dict(engine.processes.running, {record["pid"]: record}):
                message = tools.read(str(log)).text
                self.assertIn('Process "buffered" is still running', message)
                self.assertIn("exit event", message)
            self.assertTrue(tools.read(str(log)).endswith(" is empty."))

    def test_empty_log_read_allows_other_work_then_yields_if_repeated(self):
        log_file = ".praxis2/process/python/buffered.txt"
        reads = [{"role": "assistant", "content": "", "tool_calls": [call(f"reader-{i}", "read", file=log_file)]}
                 for i in range(3)]
        work = {"role": "assistant", "content": "", "tool_calls": [call("work", "write", file="review.txt", text="Checked")]}
        engine = self.harness(reads[0], work, *reads[1:], {"role": "assistant", "content": "Got the update."},
                              {"role": "assistant", "content": "Done."})
        root = engine.agents["/"]
        log = root.directory / log_file
        log.parent.mkdir(parents=True)
        log.touch()
        with engine.changed:
            engine.processes.running[42424] = {"agent": root.path, "name": "buffered", "pid": 42424,
                                               "output": str(log), "deadline": 3600,
                                               "started_at": "2026-11-20T00:00:00+00:00"}
            engine.user_input("/", "Check the work.", track_task=True)
        self.wait_for(lambda: len(engine.model.messages) == 4 and not root.active)
        self.assertEqual((root.directory / "review.txt").read_text(encoding="utf-8"), "Checked")
        receipts = [r["content"] for r in root.rows if r.get("name") == "read"]
        self.assertIn("has no output yet", receipts[0])
        self.assertTrue(all("Waiting for the next event" not in result for result in receipts[:2]))
        self.assertIn("Waiting for the next event", receipts[2])
        self.assertIsNone(root.wake_at)
        self.assertEqual(engine.status(root), "wait")
        with engine.changed:
            del engine.processes.running[42424]
            engine.receive(root, "The process finished.", "high", "process")
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertIn("The process finished.", str(engine.model.messages[4]))

    def test_empty_log_in_tool_batch_does_not_stop_other_work(self):
        log_file = ".praxis2/process/python/buffered.txt"
        reply = {"role": "assistant", "content": "", "tool_calls": [
            call("reader", "read", file=log_file), call("next", "tree")]}
        engine = self.harness(reply, {"role": "assistant", "content": "Checked the workspace."})
        root = engine.agents["/"]
        log = root.directory / log_file
        log.parent.mkdir(parents=True)
        log.touch()
        with patch.dict(engine.processes.running, {42424: {"agent": root.path, "name": "buffered",
                            "pid": 42424, "output": str(log), "started_at": "2026-11-20T00:00:00+00:00"}}):
            engine.user_input(root.path, "Check the workspace while the process runs.")
            self.wait_for(lambda: len(engine.model.messages) == 2 and not root.active)
            self.assertIn("has no output yet", str(engine.model.messages[-1]))

    def test_running_log_waits_only_after_same_selection_and_output(self):
        log_file = ".praxis2/process/python/progress.txt"

        def read(index, start):
            return {"role": "assistant", "content": "", "tool_calls": [
                call(str(index), "read", file=log_file, ranges=[{"start": start, "end": start + 1}])]}

        def append_progress():
            with log.open("a", encoding="utf-8") as stream:
                stream.write("new progress\n")
            return read(3, 1)

        engine = self.harness(read(1, 0), read(2, 1), append_progress, read(4, 1),
                              read(5, 1), read(6, 1))
        root = engine.agents["/"]
        log = root.directory / log_file
        log.parent.mkdir(parents=True)
        log.write_text("same line\nsame line\n", encoding="utf-8")
        with engine.changed:
            engine.processes.running[42424] = {"agent": root.path, "name": "progress", "pid": 42424,
                                               "output": str(log), "deadline": 3600,
                                               "started_at": "2026-11-20T00:00:00+00:00"}
            engine.user_input("/", "Follow the process.", track_task=True)
        self.wait_for(lambda: len(engine.model.messages) == 4 and not root.active)
        self.assertIsNone(root.wake_at)
        self.assertEqual(engine.status(root), "wait")
        tool_results = [r["content"] for r in root.rows if r.get("name") == "read"]
        self.assertTrue(all("Waiting for the next event" not in result for result in tool_results[:3]))
        self.assertIn("Waiting for the next event", tool_results[-1])
        engine.user_input("/", "Check the process again.", track_task=True)
        self.wait_for(lambda: len(engine.model.messages) == 6 and not root.active)
        self.assertIsNone(root.wake_at)

    def test_unchanged_preview_log_without_a_reminder_keeps_the_assignment_running(self):
        log_file = ".praxis2/process/node/preview.txt"
        reads = [{"role": "assistant", "content": "", "tool_calls": [call(str(i), "read", file=log_file)]}
                 for i in range(2)]
        next_step = {"role": "assistant", "content": "", "tool_calls": [
            call("review", "write", file="review.txt", text="Continued from the screenshot.")
        ]}
        engine = self.harness(*reads, next_step, {"role": "assistant", "content": "The review continued."})
        root = engine.agents["/"]
        log = root.directory / log_file
        log.parent.mkdir(parents=True)
        log.write_text("Screenshot ready.\n", encoding="utf-8")
        record = {"agent": root.path, "name": "preview", "pid": 42424, "output": str(log),
                  "deadline": 0, "interval": 0, "started_at": "2026-11-20T00:00:00+00:00"}
        with patch.dict(engine.processes.running, {record["pid"]: record}):
            engine.user_input("/", "Continue the interactive review.")
            self.wait_for(lambda: len(engine.model.messages) == 4 and not root.active)
        self.assertIn("Continue the interaction", str(engine.model.messages[2]))
        self.assertEqual((root.directory / "review.txt").read_text(encoding="utf-8"),
                         "Continued from the screenshot.")

    def test_wait_confirmation_uses_the_managed_process_name(self):
        engine = self.harness()
        root = engine.agents["/"]
        with engine.changed:
            engine.draining = True
            engine.user_input(root.path, "Wait for the installer build.", track_task=True)
            record = {"agent": root.path, "name": "build-installer", "pid": 42424}
            with patch.dict(engine.processes.running, {record["pid"]: record}):
                self.assertTrue(engine.after_turn(root, {"content": "Waiting."}, [], False,
                                                  engine.work.sequence, False))
            prompt = next(r["content"] for r in root.rows if r.get("kind") == "work_confirm")
            self.assertIn('"processes": ["build-installer"]', prompt)
            self.assertNotIn("42424", prompt)
            self.assertNotIn("process handoff", prompt)
            self.assertTrue(engine.after_turn(root, {"content": "Waiting."}, [], False,
                                              engine.work.sequence, False))
            self.assertTrue(engine.work.active(root.path))
            self.assertEqual(root.stop_confirmation, "deliver")
            self.assertFalse(engine.after_turn(root, {"content": "Work is complete."}, [], False,
                                               engine.work.sequence, False))
            self.assertFalse(engine.work.active(root.path))

    def test_unsolicited_checkpoint_preserves_confirmation_and_does_not_wake(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.attach_subtrees([root.directory / "child"], root)
            child = engine.agents["/child"]
            engine.bind_context(root)
            engine.user_input("/", "Check the project.", track_task=True)
            root.grace_due = None
            engine.compact(child, "Routine checkpoint.", engine.snapshot(child))
            self.assertIsNone(root.wake_at)
            self.assertTrue(engine.after_turn(root, {"content": "Ready."}, [], False,
                                              engine.work.sequence, False))
            wake = root.wake_at
            engine.compact(child, "Latest routine checkpoint.", engine.snapshot(child))
            self.assertEqual(root.stop_confirmation, "deliver")
            self.assertEqual(root.wake_at, wake)
            self.assertIn("Latest routine checkpoint.", str(engine.messages(root)))
            self.assertFalse(any(entry.get("kind") == "work_confirmation_invalid" for entry in root.rows))
        engine.close()

        restored = self.harness(hold=True)
        root = restored.agents["/"]
        child = restored.agents["/child"]
        with restored.changed:
            self.assertEqual(root.stop_confirmation, "deliver")
            WorkspaceTools(restored, child).message_parent("A result changed the acceptance decision.")
            self.assertIsNone(root.stop_confirmation)
            self.assertEqual(root.rows[-1]["kind"], "work_confirmation_invalid")

    def test_incoming_event_invalidates_delivery_confirmation(self):
        engine = self.harness()
        root = engine.agents["/"]
        with engine.changed:
            engine.draining = True
            engine.user_input(root.path, "Check the original input.", track_task=True)
            self.assertTrue(engine.after_turn(root, {"content": "Ready."}, [], False,
                                              engine.work.sequence, False))
            self.assertEqual(root.stop_confirmation, "deliver")
            confirmation = root.rows[-1]["content"]
            engine.receive(root, "The input changed.", "low", "fixture", kind="memory")
            self.assertIsNone(root.stop_confirmation)
            self.assertEqual(root.rows[-1]["kind"], "work_confirmation_invalid")
            self.assertTrue(any(r["content"] == confirmation for r in root.rows))
            projected = engine.messages(root)
            self.assertNotIn(confirmation, [m["content"] for m in projected])
            self.assertIn("The input changed.", [m["content"] for m in projected])
            self.assertIn("ordinary turn", projected[-1]["content"])
            self.assertTrue(engine.after_turn(root, {"content": "Rechecked."}, [], False,
                                              engine.work.sequence, False))
            self.assertTrue(engine.work.active(root.path))
        engine.close()
        restored = self.harness(hold=True)
        confirmations = [m["content"] for m in restored.messages(restored.agents["/"])
                         if "A second reply without tools" in m["content"]]
        self.assertEqual(confirmations, [confirmation])  # The newer, still valid confirmation.

    def test_input_during_confirmation_settles_only_the_request_visible_assignment(self):
        engine = self.harness(
            {"role": "assistant", "content": "Ready to deliver."},
            {"role": "assistant", "content": "Original assignment verified."},
            {"role": "assistant", "content": "Rechecked the updated goal."},
            {"role": "assistant", "content": "Current checkpoint."},
        )
        root = engine.agents["/"]
        parse_calls = engine.parse_calls

        def during_parse(reply, directory):
            if reply["content"] == "Original assignment verified.":
                engine.user_input("/", "There is another requirement.", track_task=True)
            return parse_calls(reply, directory)

        with patch.object(engine, "parse_calls", side_effect=during_parse):
            engine.user_input("/", "Check the original input.", track_task=True)
            self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertEqual(root.summary, "Current checkpoint.")
        self.assertFalse(any(r.get("kind") == "work_confirmation_invalid" for r in root.rows))
        deliveries = [row for row in root.rows if row.get("delivery")]
        self.assertEqual([(row["content"], row["delivery"]["tasks"]) for row in deliveries],
                         [("Original assignment verified.", [1]), ("Current checkpoint.", [2])])
        self.assertNotIn("There is another requirement.", str(engine.model.messages[1]))
        self.assertIn("There is another requirement.", str(engine.model.messages[2]))

    def test_low_priority_peer_update_is_consumed_after_inflight_wait_confirmation(self):
        confirming, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def confirm_wait():
            confirming.set()
            self.assertTrue(release.wait(5))
            return {"role": "assistant", "content": "Initial wait checkpoint."}

        engine = self.harness({"role": "assistant", "content": "I should wait."}, confirm_wait,
                              {"role": "assistant", "content": "I reconsidered the plan."},
                              {"role": "assistant", "content": "Current wait checkpoint."})
        engine.low_delay = .05
        root = engine.agents["/"]
        with engine.changed:
            engine.work.memory(root, "check-in", "Review the dependency.", 500, 1, "")
            engine.user_input("/", "Verify the result.", track_task=True)
        self.assertTrue(confirming.wait(5))
        engine.receive(root, "New peer evidence.", "low", "fixture", kind="memory")
        release.set()
        self.wait_for(lambda: root.summary == "Current wait checkpoint." and not root.active)
        self.assertTrue(engine.work.active(root.path))
        self.assertEqual(engine.work.dependencies(root), {"timers": ["check-in"]})
        self.assertEqual([r["confirmation"] for r in root.rows if r.get("kind") == "work_confirm"],
                         ["wait", "wait"])
        self.assertFalse(any(r.get("kind") == "work_confirmation_invalid" for r in root.rows))
        self.assertTrue(any(r["role"] == "compact" and r["content"] == "Initial wait checkpoint." for r in root.rows))
        self.assertNotIn("New peer evidence.", str(engine.model.messages[1]))
        self.assertIn("New peer evidence.", str(engine.model.messages[2]))

    def test_late_low_priority_event_wakes_a_delivered_agent_after_restart(self):
        confirming, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def confirm_delivery():
            confirming.set()
            self.assertTrue(release.wait(5))
            return {"role": "assistant", "content": "Verified before the notification."}

        engine = self.harness({"role": "assistant", "content": "Ready to deliver."}, confirm_delivery)
        root = engine.agents["/"]
        engine.user_input("/", "Verify the first result.", track_task=True)
        self.assertTrue(confirming.wait(5))
        engine.receive(root, "Peer evidence arrived during delivery.", "low", "fixture", kind="memory")
        release.set()
        self.wait_for(lambda: root.summary == "Verified before the notification." and not root.active)
        self.assertFalse(engine.work.active(root.path))
        self.assertIsNotNone(root.wake_at)
        engine.close()

        with patch.dict(os.environ, {"PRAXIS2_WAKE_NORMAL_DELAY_S": "0"}):
            reopened = self.harness({"role": "assistant", "content": "Read the peer evidence."})
        self.assertTrue(reopened.wait_for_idle(5)["idle"])
        self.assertEqual(len(reopened.model.messages), 1)
        self.assertIn("Peer evidence arrived during delivery.", str(reopened.model.messages[0]))

    def test_process_supplies_utf8_stdin_through_eof(self):
        process = call(
            "stdin", "process", name="stdin-test", wait_for_event=True,
            stdin="你好\n" + "x" * 70_000 + "\n",
            argv=[sys.executable, "-c", "import sys; data=sys.stdin.buffer.read(); print(len(data), data[:7].decode())"],
        )
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [process]},
                              {"role": "assistant", "content": "done"})
        root = engine.agents["/"]
        engine.user_input("/", "run")
        self.wait_for(lambda: any(entry.get("kind") == "process" and "exited with code 0" in entry["content"]
                                  for entry in root.rows), timeout=10)
        self.assertTrue(any("70008 你好" in entry["content"] for entry in root.rows if entry.get("kind") == "process"))
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        self.assertFalse(root.paused)
        self.assertEqual(len(engine.model.messages), 2)

    def test_live_process_survives_harness_restart(self):
        first = self.harness()
        agent = first.agents["/"]
        handles = []
        popen = subprocess.Popen

        def run(*args, **kwargs):
            process = popen(*args, **kwargs)
            handles.append(process)
            return process

        with patch("praxis2.processes.subprocess.Popen", side_effect=run):
            first.processes.start(agent, "original", WorkspaceTools(first, agent),
                                  [sys.executable, "-c", "import time; time.sleep(1); print('RECOVERED')"])
        self.addCleanup(handles[0].wait)
        pid = next(iter(first.processes.running))
        first.close()
        recovered = self.harness({"role": "assistant", "content": "observed"})
        root = recovered.agents["/"]
        self.assertIn(pid, recovered.processes.running)
        self.wait_for(lambda: any(r.get("call_id") == "original" and "RECOVERED" in r["content"] for r in root.rows),
                      timeout=12)
        self.assertNotIn(pid, recovered.processes.running)
        if os.name != "nt":
            reply = next(r for r in root.rows if r.get("call_id") == "original" and "RECOVERED" in r["content"])
            self.assertIn("exited with code 0", reply["content"])

    def test_process_follows_project_from_standalone_to_managed(self):
        root_path = Path(self.folder.name).resolve()
        project = root_path / "project"
        project.mkdir()
        standalone = Harness(project, ScriptedModel([]))
        self.addCleanup(standalone.close)
        agent = standalone.agents["/"]
        handles = []
        popen = subprocess.Popen

        def run(*args, **kwargs):
            process = popen(*args, **kwargs)
            handles.append(process)
            return process

        script = "import time\nfrom pathlib import Path\nwhile not Path('finish').exists(): time.sleep(.02)\nprint('FINISHED')"
        with patch("praxis2.processes.subprocess.Popen", side_effect=run):
            standalone.processes.start(agent, "standalone", WorkspaceTools(standalone, agent),
                                       [sys.executable, "-B", "-c", script])
        self.addCleanup(handles[0].wait, timeout=8)
        self.addCleanup((project / "finish").touch)
        pid = handles[0].pid
        standalone.close()

        controller = self.harness({"role": "assistant", "content": "attached"},
                                  {"role": "assistant", "content": "result observed"})
        root = controller.agents["/"]
        controller.compact(root, "Continue the project.", controller.snapshot(root))
        controller.ring(root, "/project")
        child = controller.agents["/project"]
        self.assertEqual(controller.processes.running[pid]["agent"], child.path)
        self.assertNotIn(pid, [record["pid"] for record in controller.snapshot(root)["processes"]])
        self.assertIn(pid, [record["pid"] for record in controller.snapshot(child)["processes"]])
        self.wait_for(lambda: any(r.get("content") == "attached" for r in child.rows))
        (project / "finish").touch()
        self.assertTrue(controller.wait_for_idle(15)["idle"])
        self.assertEqual(sum(r.get("call_id") == "standalone" and "FINISHED" in r["content"]
                             for r in child.rows), 1)
        controller.close()
        reopened = Harness(project, ScriptedModel([]))
        self.addCleanup(reopened.close)
        self.assertFalse(reopened.processes.running)
        self.assertTrue(reopened.wait_for_idle(0)["idle"])

    def test_legacy_process_journal_moves_a_child_record_to_its_directory(self):
        root = Path(self.folder.name).resolve()
        project = root / "project"
        project.mkdir()
        internal = root / ".praxis2"
        internal.mkdir()
        (internal / "agents.json").write_text('{"/": null, "/project": "/"}', encoding="utf-8")
        legacy = {"agent": "/project", "pid": 123, "created": 1, "argv": ["python"], "cwd": str(project),
                  "started_at": "2026-01-01T00:00:00+00:00", "output": str(project / "record.txt")}
        (internal / "processes.json").write_text(json.dumps([legacy]), encoding="utf-8")
        with patch("praxis2.processes.process_identity", return_value=object()), \
                patch("praxis2.processes.Processes.monitor"):
            engine = self.harness()
        self.assertEqual(engine.processes.running, {123: legacy})
        self.assertEqual(json.loads((internal / "processes.json").read_bytes()), [])
        owner_file = project / ".praxis2" / "processes.json"
        self.assertEqual(json.loads(owner_file.read_bytes()), [{**legacy, "agent": "/"}])
        engine.close()
        # If a migration was interrupted, do not replay progress from the older root copy.
        (internal / "processes.json").write_text(json.dumps([{**legacy, "cursor": 10}]), encoding="utf-8")
        owner_file.write_text(json.dumps([{**legacy, "agent": "/", "cursor": 90}]), encoding="utf-8")
        with patch("praxis2.processes.process_identity", return_value=object()), \
                patch("praxis2.processes.Processes.monitor") as monitor:
            recovered = self.harness()
        self.assertEqual(recovered.processes.running[123]["cursor"], 90)
        self.assertEqual(monitor.call_count, 1)
        self.assertEqual(json.loads((internal / "processes.json").read_bytes()), [])

    def test_process_that_exits_offline_is_removed_from_observers_after_restart(self):
        first = self.harness({"role": "assistant", "content": "ready"})
        root = first.agents["/"]
        (root.directory / "child").mkdir()
        first.operator_dispatch("/", "Observe the working state.", [{"path": "/child"}])
        child = first.agents["/child"]
        self.wait_for(lambda: not child.active and any(r.get("content") == "ready" for r in child.rows))

        handles = []
        popen = subprocess.Popen

        def run(*args, **kwargs):
            process = popen(*args, **kwargs)
            handles.append(process)
            self.addCleanup(process.wait, timeout=10)
            self.addCleanup(lambda: process.kill() if process.poll() is None else None)
            return process

        script = "import sys, time; from pathlib import Path\nwhile not Path('finish').exists(): time.sleep(.02)\nsys.exit(7)"
        with patch("praxis2.processes.subprocess.Popen", side_effect=run):
            first.processes.start(root, "offline", WorkspaceTools(first, root), [sys.executable, "-c", script])
        pid = handles[0].pid
        self.assertTrue(any(r.get("pid") == pid and r["kind"] == "process_started" for r in root.rows))
        first.close()
        (root.directory / "finish").touch()
        self.assertEqual(handles[0].wait(timeout=10), 7)

        recovered = self.harness({"role": "assistant", "content": "observed"})
        self.assertNotIn(pid, recovered.processes.running)
        owner_reports = [r for r in recovered.agents["/"].rows if r.get("pid") == pid and r["kind"] == "process"]
        self.assertEqual(len(owner_reports), 1)
        self.assertEqual(owner_reports[0]["call_id"], "offline")
        expected = "Exit status unknown" if os.name == "nt" else "exited with code 7"
        self.assertIn(expected, owner_reports[0]["content"])
        child = recovered.agents["/child"]
        self.assertFalse(any(r.get("pid") == pid for r in child.rows))
        self.assertIsNone(child.due)

    @unittest.skipUnless(sys.platform.startswith("linux") and Path("/proc/thread-self/children").is_file(),
                         "Linux process tree supervision")
    def test_hard_timeout_stops_detached_descendants_and_survives_harness_shutdown(self):
        first = self.harness(hold=True)
        root = first.agents["/"]
        tools = WorkspaceTools(first, root)
        worker = """
import subprocess, sys, tempfile, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"], start_new_session=True)
Path(tempfile.gettempdir(), "fixture").write_text("recover after exit")
Path("child-pid").write_text(str(child.pid))
time.sleep(15)
"""
        handles = []
        popen = subprocess.Popen

        def run(*args, **kwargs):
            process = popen(*args, **kwargs)
            handles.append(process)
            self.addCleanup(process.wait, timeout=10)
            return process

        with patch("praxis2.process_exit.subprocess.Popen", side_effect=run):
            launch = tools.process("verification", argv=[sys.executable, "-c", worker],
                                   call_id="start", hard_timeout_s=3, soft_timeout_s=0, wait_for_event=True)
        self.assertIn("stops the command after 3s", launch)
        status = tools.process("verification", action="status", call_id="status")
        self.assertIn('"hard_timeout_s": 3', status)
        self.assertIn("set wait_for_event=true", status)
        waiting = tools.process("verification", action="status", wait_for_event=True, call_id="wait")
        self.assertNotIn("set wait_for_event=true", waiting)
        [reported] = first.workspace_overview(first.overview(previews=False))["processes"]
        self.assertEqual(reported["hard_timeout_s"], 3)
        self.assertEqual(reported["soft_timeout_s"], 0)
        [record] = first.processes.running.values()
        pid = record["pid"]
        marker = root.directory / "child-pid"
        self.wait_for(lambda: marker.is_file() and marker.read_text().isdigit())
        child = Path("/proc") / marker.read_text()
        self.assertTrue(child.exists())
        scratch = Path(record["temporary"])
        self.assertTrue((scratch / "fixture").is_file())
        with self.assertRaisesRegex(ToolError, "still uses it"):
            tools.check_move(scratch)
        first.close()
        self.assertTrue(scratch.is_dir())
        self.assertEqual(handles[0].wait(timeout=8), 137)
        self.assertFalse(child.exists())
        self.assertFalse(scratch.exists())

        recovered = self.harness({"role": "assistant", "content": "observed"})
        self.assertNotIn(pid, recovered.processes.running)
        [notice] = [r for r in recovered.agents["/"].rows if r.get("process_exit_name") == "verification"]
        self.assertIn("exited with code -9", notice["content"])
        self.assertIn("reached its hard timeout of 3 seconds", notice["content"])
        self.assertIn("confirmed the command's descendants exited", notice["content"])
        self.assertIn('"hard_timeout_s": 3', notice["content"])

    @unittest.skipUnless(sys.platform.startswith("linux") and Path("/proc/self/task").is_dir(),
                         "Linux process tree supervision")
    def test_process_exit_reaps_detached_descendants(self):
        import psutil

        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        worker = """
import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
Path(sys.argv[1]).write_text(str(child.pid))
if sys.argv[1] == "forced":
    time.sleep(30)
sys.exit(7)
"""
        for name, code in (("ordinary", 7), ("forced", -9)):
            with self.subTest(name=name):
                tools.process(name, argv=[sys.executable, "-c", worker, name], call_id=name)
                marker = root.directory / name
                self.wait_for(lambda: marker.is_file() and marker.read_text().isdigit())
                child_pid = int(marker.read_text())
                try:
                    child = psutil.Process(child_pid)
                except psutil.NoSuchProcess:
                    child = None
                try:
                    if name == "forced":
                        tools.process(name, action="kill", call_id="stop")
                    self.wait_for(lambda: any(r.get("process_exit_name") == name for r in root.rows))
                    result = next(r for r in root.rows if r.get("process_exit_name") == name)
                    self.assertIn(f"exited with code {code}", result["content"])
                    self.assertFalse(child and child.is_running(), "the exit result must follow descendant cleanup")
                    cleanup = "The supervisor confirmed the command's descendants exited."
                    if name == "forced":
                        self.assertIn(cleanup, result["content"])
                    else:
                        self.assertNotIn(cleanup, result["content"])
                finally:
                    if child and child.is_running():
                        try:
                            child.kill()
                        except psutil.NoSuchProcess:
                            pass

    @unittest.skipUnless(sys.platform.startswith("linux") and Path("/proc/thread-self/children").is_file(),
                         "Linux process tree supervision")
    def test_managed_worker_reaps_orphan_exits_during_the_run(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        worker = """
import os, sys, time
from pathlib import Path

reader, writer = os.pipe()
parent = os.fork()
if parent == 0:
    os.close(reader)
    orphan = os.fork()
    if orphan:
        os.write(writer, str(orphan).encode())
    os._exit(0)
os.close(writer)
with os.fdopen(reader) as pipe:
    orphan_pid = pipe.read()
os.waitpid(parent, 0)
Path('orphan').write_text(orphan_pid)
while not Path('finish').exists():
    time.sleep(.02)
sys.exit(7)
"""
        tools.process("ongoing", argv=[sys.executable, "-c", worker], call_id="start")
        marker = root.directory / "orphan"
        finish = root.directory / "finish"
        try:
            self.wait_for(lambda: marker.is_file() and marker.read_text().isdigit())
            orphan = Path("/proc") / marker.read_text()
            self.wait_for(lambda: not orphan.exists())
            self.assertFalse(any(r.get("process_exit_name") == "ongoing" for r in root.rows))
        finally:
            finish.touch()
            self.wait_for(lambda: any(r.get("process_exit_name") == "ongoing" for r in root.rows))
        receipt = next(r for r in root.rows if r.get("process_exit_name") == "ongoing")
        self.assertIn("exited with code 7", receipt["content"])

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_interrupted_process_keeps_the_worker_exit_code(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        script = ("import signal, sys; from pathlib import Path\n"
                  "signal.signal(signal.SIGINT, lambda *_: sys.exit(23))\n"
                  "Path('worker-ready').touch()\n"
                  "signal.pause()")
        tools.process("interruptible", argv=[sys.executable, "-c", script], call_id="run")
        self.wait_for(lambda: (root.directory / "worker-ready").exists())
        tools.process("interruptible", action="interrupt", call_id="interrupt")
        self.wait_for(lambda: any(r.get("kind") == "process" and "exited with code 23" in r["content"]
                                  for r in root.rows))

    @unittest.skipUnless(os.name == "nt", "Windows process handles")
    def test_process_reattached_before_exit_keeps_its_real_exit_code(self):
        first = self.harness()
        root = first.agents["/"]
        script = ("import sys, time\nfrom pathlib import Path\n"
                  "while not Path('finish').exists(): time.sleep(.02)\n"
                  "print('reattached output', flush=True)\nsys.exit(17)\n")
        popen = subprocess.Popen
        handles = []

        def launch(*args, **kwargs):
            process = popen(*args, **kwargs)
            handles.append(process)
            self.addCleanup(process.wait, timeout=10)
            self.addCleanup((root.directory / "finish").touch)
            return process

        with patch("praxis2.processes.subprocess.Popen", side_effect=launch):
            first.processes.start(root, "reattach", WorkspaceTools(first, root), [sys.executable, "-c", script])
        pid = handles[0].pid
        first.close()

        observing = threading.Event()
        observe_once = Processes.observe_once

        def observe(processes, record, poll, last):
            if record["pid"] == pid and poll is not None:
                observing.set()
            return observe_once(processes, record, poll, last)

        with patch.object(Processes, "observe_once", observe):
            recovered = self.harness({"role": "assistant", "content": "Observed."})
            self.assertTrue(observing.wait(5))
        (root.directory / "finish").touch()
        self.assertTrue(recovered.wait_for_idle(8)["idle"])
        owner = recovered.agents["/"]
        reports = [r for r in owner.rows if r.get("pid") == pid and r["kind"] == "process"]
        self.assertEqual(len(reports), 1)
        self.assertIn("exited with code 17", reports[0]["content"])
        self.assertIn("reattached output", reports[0]["content"])
        self.assertNotIn(pid, recovered.processes.running)

    def test_high_priority_consumes_pending_low_input(self):
        engine = self.harness({"role": "assistant", "content": "both inputs read"})
        root = engine.agents["/"]
        engine.receive(root, "slow memory", "low", "/child")
        self.assertFalse(engine.model.messages)
        engine.user_input("/", "fast user input")
        self.wait_for(lambda: not root.active and bool(engine.model.messages))
        wire = engine.model.messages[0]
        self.assertIn({"role": "user", "content": "slow memory"}, wire)
        self.assertIn({"role": "user", "content": "fast user input"}, wire)
        self.assertIsNone(root.due)

    def test_recorded_ring_survives_restart_and_is_consumed_once(self):
        with patch.dict("os.environ", {"PRAXIS2_WAKE_HIGH_DELAY_S": "60"}):
            first = self.harness()
            root = first.agents["/"]
            (root.directory / "child").mkdir()
            first.compact(root, "Read the assignment.", first.snapshot(root))
            first.ring(root, "/child", note="Durable work item.")
            self.assertIsNotNone(first.agents["/child"].wake_at)
            first.close()
        second = self.harness({"role": "assistant", "content": "resumed"})
        self.assertTrue(second.wait_for_idle(3)["idle"])
        self.assertEqual(len(second.model.messages), 1)
        self.assertTrue(any("Durable work item." in message["content"] for message in second.model.messages[0]))
        second.close()
        third = self.harness()
        self.assertTrue(third.wait_for_idle(0)["idle"])
        self.assertFalse(third.model.messages)

    def test_restart_continues_after_a_committed_tool_result(self):
        first = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("write-result", "write", file="readback.txt", ranges=[{"text": "saved"}])
        ]})
        agent = first.agents["/"]
        self.assertTrue(first.perform_turn(agent, first.messages(agent), len(agent.rows)))
        self.assertEqual((agent.directory / "readback.txt").read_text(encoding="utf-8"), "saved")
        first.close()
        second = self.harness({"role": "assistant", "content": "read the result"})
        self.assertTrue(second.wait_for_idle(3)["idle"])
        self.assertEqual(len(second.model.messages), 1)
        self.assertTrue(any(message.get("tool_call_id") == "write-result" and "wrote readback.txt" in message["content"]
                            for message in second.model.messages[0]))
        self.assertEqual(sum(r.get("kind") == "tools_started" for r in second.agents["/"].rows), 1)

    def test_server_refuses_a_second_listener_on_the_same_port(self):
        engine = self.harness()
        with Server(("127.0.0.1", 0), engine) as first:
            def bind_again():
                with Server(first.server_address, engine):
                    self.fail("A second listener took the first server's port")

            with self.assertRaises(OSError):
                bind_again()

    def test_wait_for_a_project_finishes_while_other_work_is_pending(self):
        engine = self.harness({"role": "assistant", "content": "Verified."},
                              {"role": "assistant", "content": "Ready."})
        (engine.root / "child").mkdir()
        engine.operator_dispatch("/", "Check the project.", [{"path": "/child"}])
        done = engine.wait_for_idle(3, path="child")
        self.assertTrue(done["idle"])
        self.assertEqual(done["path"], "child")
        with engine.changed:
            engine.draining = True
        engine.user_input("/", "Keep a separate assignment open.", track_task=True)
        self.assertFalse(engine.wait_for_idle(0, summary=True)["idle"])
        self.assertTrue(engine.wait_for_idle(0, path="child")["idle"])
        with engine.changed, patch.dict(engine.processes.running, {"outside": {"agent": "/"}}):
            engine.scheduling_projects = ("/child",)
            scheduled = engine.wait_for_idle(0, summary=True)
            self.assertTrue(scheduled["idle"])
            self.assertEqual(scheduled["managed_processes"], 0)
            self.assertEqual(engine.wait_for_idle(0, path=".")["managed_processes"], 1)

    def test_http_wait_caps_a_long_poll_and_returns_busy_state(self):
        engine = self.harness(hold=True)
        engine.user_input("/", "An active assignment.", track_task=True)
        current_state = engine.wait_for_idle
        with (
            Server(("127.0.0.1", 0), engine) as server,
            patch.object(engine, "wait_for_idle",
                         side_effect=lambda seconds, **options: current_state(0, **options)) as wait_for_idle,
        ):
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            url = f"http://127.0.0.1:{server.server_port}/api/wait?seconds="
            try:
                with urlopen(url + "60", timeout=3) as response:  # noqa: S310
                    state = json.load(response)
                wait_for_idle.assert_called_once_with(45)
                self.assertFalse(state["idle"])
                self.assertEqual(state["agents"][0]["path"], ".")
                self.assertTrue(state["agents"][0]["work"]["tasks"])
                cli = [sys.executable, "-X", "utf8", "-B", "-m", "praxis2", "--port", str(server.server_port),
                       "wait", "--seconds", "60"]
                for options, expect_details in (([], False), (["--summary"], False), (["--details"], True)):
                    with self.subTest(options=options):
                        result = subprocess.run(cli + options, capture_output=True, encoding="utf-8", timeout=5)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        output = json.loads(result.stdout)
                        self.assertFalse(output["idle"])
                        self.assertEqual("agents" in output, expect_details)
                self.assertEqual([call.args for call in wait_for_idle.call_args_list], [(45,)] * 4)
                for value in ("-1", "nan", "inf"):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(url + value, timeout=3)  # noqa: S310
                    with error.exception as response:
                        self.assertEqual(response.code, 400)
            finally:
                server.shutdown()
                serving.join()

    def test_status_poll_omits_unchanged_overview_and_delivers_updates(self):
        engine = self.harness()
        with engine.changed:
            engine.draining = True
            engine.user_input("/", "An active assignment.", track_task=True)
            WorkspaceTools(engine, engine.agents["/"]).memory("note", "Visible in the sidebar")
        with Server(("127.0.0.1", 0), engine) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            url = f"http://127.0.0.1:{server.server_port}/api/status"
            try:
                with urlopen(url, timeout=3) as response:  # noqa: S310
                    tag = response.headers["ETag"]
                    initial = json.load(response)
                self.assertTrue(initial["agents"][0]["work"]["tasks"])
                request = Request(url, headers={"If-None-Match": tag})
                with self.assertRaises(HTTPError) as error:
                    urlopen(request, timeout=3)  # noqa: S310
                with error.exception as response:
                    self.assertEqual(response.code, 304)
                    self.assertEqual(response.read(), b"")
                with engine.changed:
                    engine.append(engine.agents["/"], [row("user", "New state.")])
                with urlopen(request, timeout=3) as response:  # noqa: S310
                    self.assertNotEqual(response.headers["ETag"], tag)
                    changed = json.load(response)
                self.assertEqual(changed["agents"][0]["rows"], initial["agents"][0]["rows"] + 1)
                with urlopen(url + "?view=sidebar", timeout=3) as response:  # noqa: S310
                    sidebar_tag = response.headers["ETag"]
                    shown = json.load(response)["agents"][0]
                    self.assertNotIn("summary", shown)
                    self.assertNotIn("tasks", shown["work"])
                    self.assertNotIn("subagents", shown["work"])
                    self.assertEqual(shown["work"]["memories"][0]["content"], "Visible in the sidebar")
                    self.assertEqual(shown["directory"], str(engine.root))
                    self.assertEqual(shown["label"], str(engine.root))
                    self.assertEqual(shown["path"], ".")
                compact_view = url + "?view=sidebar&notes=metadata"
                with urlopen(Request(compact_view, headers={"If-None-Match": sidebar_tag}), timeout=3) as response:  # noqa: S310
                    self.assertNotEqual(response.headers["ETag"], sidebar_tag)
                    note, = json.load(response)["agents"][0]["work"]["memories"]
                self.assertEqual(note, {"name": "note", "characters": len("Visible in the sidebar"),
                                        "due": None, "forever": False, "remaining": None})
                memory_url = url.rsplit("/", 1)[0] + "/memory?path=.&name=note"
                with urlopen(memory_url, timeout=3) as response:  # noqa: S310
                    self.assertEqual(json.load(response), shown["work"]["memories"][0])
                with self.assertRaises(HTTPError) as error:
                    urlopen(memory_url + "-missing", timeout=3)  # noqa: S310
                with error.exception as response:
                    self.assertEqual(response.code, 400)
                cursor = initial["agents"][0]["rows"]
                tail = f"http://127.0.0.1:{server.server_port}/api/trajectory?after={cursor}"
                with urlopen(tail, timeout=3) as response:  # noqa: S310
                    page = json.load(response)
                self.assertEqual(page["start"], cursor)
                self.assertEqual([row["content"] for row in page["rows"]], ["New state."])
            finally:
                server.shutdown()
                serving.join(3)

    def test_status_and_wait_directory_probes_leave_scheduler_lock_available(self):
        engine = self.harness(hold=True)
        started, release = threading.Event(), threading.Event()
        saved = engine.present_agent_paths

        def slow_probe():
            started.set()
            if not release.wait(4):
                raise AssertionError("Status directory probe was not released")
            return saved()

        def status_request(url):
            with urlopen(url, timeout=5) as response:  # noqa: S310
                return json.load(response)

        with Server(("127.0.0.1", 0), engine) as server, patch.object(engine, "present_agent_paths", side_effect=slow_probe):
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with ThreadPoolExecutor(max_workers=1) as requests:
                    for route in ("/api/status?view=sidebar", "/api/wait?seconds=0"):
                        with self.subTest(route=route):
                            started.clear()
                            release.clear()
                            request = requests.submit(status_request, base + route)
                            try:
                                self.assertTrue(started.wait(2))
                                self.assertTrue(engine.changed.acquire(timeout=1))
                                engine.changed.release()
                                if route.startswith("/api/wait"):
                                    engine.user_input("/", "Work arrived during the directory probe.", track_task=True)
                            finally:
                                release.set()
                            result = request.result()
                            self.assertEqual(result["agents"][0]["path"], ".")
                            if route.startswith("/api/wait"):
                                self.assertFalse(result["idle"])
            finally:
                server.shutdown()
                serving.join(3)

    def test_archive_page_allows_concurrent_append_and_keeps_its_cursor(self):
        engine = self.harness()
        root = engine.agents["/"]
        with engine.changed:
            first = len(root.rows)
            engine.append(root, [row("user", "Archived.")] * root.rows.PAGE_SIZE)
            engine.compact(root, "Checkpoint.", engine.snapshot(root))
            engine.append(root, [row("user", "Recent.")] * root.rows.PAGE_SIZE)
            total = len(root.rows)
        self.assertGreater(root.rows.hot[0], first)

        started, release = threading.Event(), threading.Event()
        saved_range = root.rows.range

        def slow_read(start, end):
            started.set()
            if not release.wait(4):
                raise AssertionError("Archive page was not released")
            yield from saved_range(start, end)

        def archive_request(url):
            with urlopen(url, timeout=5) as response:  # noqa: S310
                return json.load(response)

        with Server(("127.0.0.1", 0), engine) as server, patch.object(root.rows, "range", side_effect=slow_read):
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            url = f"http://127.0.0.1:{server.server_port}/api/trajectory?before={first + 1}&limit=1"
            try:
                with ThreadPoolExecutor(max_workers=1) as requests:
                    request = requests.submit(archive_request, url)
                    try:
                        self.assertTrue(started.wait(2))
                        self.assertTrue(engine.changed.acquire(timeout=1))
                        try:
                            engine.append(root, [row("user", "Appended while reading.")])
                        finally:
                            engine.changed.release()
                    finally:
                        release.set()
                    page = request.result()
                    self.assertEqual((page["start"], page["end"], page["total"]), (first, first + 1, total))
                    self.assertEqual([item["content"] for item in page["rows"]], ["Archived."])
                    self.assertEqual(len(root.rows), total + 1)
            finally:
                server.shutdown()
                serving.join(3)

    def test_missing_child_directory_reports_open_work_once_and_keeps_history(self):
        folder = Path(self.folder.name).resolve()
        project, archived = folder / "project", folder / "archived"
        project.mkdir()
        previous = Harness(folder, ScriptedModel([]), hold=True)
        try:
            parent = previous.agents["/"]
            previous.user_input(parent.path, "Finish the project.", track_task=True)
            previous.dispatch_tasks(parent, [{"path": "project", "task": "Produce verified evidence."}],
                                    compact="Wait for the results.")
            task_id = previous.work.states["/project"].tasks[0]["id"]
        finally:
            previous.close()
        project.rename(archived)

        def directory_events(engine):
            return [r for r in engine.agents["/"].rows if r.get("kind") == "assignment_directory"]

        with patch("praxis2.work.DIRECTORY_CHECK_S", .03):
            engine = Harness(folder, ScriptedModel([]), hold=True)
            try:
                self.wait_for(lambda: bool(directory_events(engine)))
                self.assertEqual(engine.present_agent_paths(), {"/"})
                event, = directory_events(engine)
                self.assertEqual(event["priority"], "high")
                self.assertIn(f"Open assignments #{task_id} still need resolution", event["content"])
                self.assertIn("Produce verified evidence.", WorkspaceTools(engine, engine.agents["/"]).history(task_id=task_id))
            finally:
                engine.close()

            resumed = Harness(folder, ScriptedModel([]), hold=True)
            self.addCleanup(resumed.close)
            self.wait_for(lambda: resumed.work.next_directory_check > 0)
            self.assertEqual(len(directory_events(resumed)), 1)
            self.assertTrue(resumed.work.states["/project"].directory_missing)
            archived.rename(project)
            self.wait_for(lambda: len(directory_events(resumed)) == 2)
            self.assertIn("is available again", directory_events(resumed)[1]["content"])
            state = resumed.work.states["/project"]
            self.assertFalse(state.directory_missing)
            self.assertEqual([task["id"] for task in state.tasks], [task_id])

    def test_restart_preserves_assignments_when_only_the_child_records_are_missing(self):
        folder = Path(self.folder.name).resolve()
        project = folder / "project"
        project.mkdir()
        metadata = project / ".praxis2"
        retained = project / ".saved-review"
        previous = Harness(folder, ScriptedModel([]), hold=True)
        try:
            parent = previous.agents["/"]
            previous.dispatch_tasks(parent, [{"path": "project", "task": "Verify the original review."}],
                                    compact="Shared plan.")
            task_id = previous.work.states["/project"].tasks[0]["id"]
        finally:
            previous.close()
        metadata.rename(retained)

        with patch("praxis2.work.DIRECTORY_CHECK_S", .03):
            engine = Harness(folder, ScriptedModel([]), hold=True)
            self.addCleanup(engine.close)
            root = engine.agents["/"]
            self.wait_for(lambda: engine.work.states["/project"].directory_missing)
            self.assertNotIn("/project", engine.agents)
            self.assertFalse(metadata.exists())
            with self.assertRaisesRegex(ToolError, "Restore the work records"):
                engine.dispatch_tasks(root, [{"path": "project", "task": "Resume."}], structured=True)
            self.assertFalse(metadata.exists())
            self.assertIn("Verify the original review.", WorkspaceTools(engine, root).history(task_id=task_id))
            retained.rename(metadata)
            self.wait_for(lambda: not engine.work.states["/project"].directory_missing)
            engine.dispatch_tasks(root, [{"path": "project", "task": "Review the recovered result."}], structured=True)
            self.assertIn("/project", engine.agents)
            self.assertEqual(engine.work.states["/project"].tasks[0]["id"], task_id)

    def test_restart_rejects_a_replacement_trajectory_without_open_assignment_receipts(self):
        folder = Path(self.folder.name).resolve()
        project = folder / "project"
        project.mkdir()
        with closing(Harness(folder, ScriptedModel([]), hold=True)) as previous:
            root = previous.agents["/"]
            previous.dispatch_tasks(root, [{"path": "project", "task": "Verify the original review."}],
                                    compact="Shared plan.")
            task_id = previous.work.states["/project"].tasks[0]["id"]
            trace = previous.agents["/project"].log_file
            self.wait_for(lambda: task_id in previous.agents["/project"].task_rows
                          and ("/project", task_id) not in previous.work.pending_assignments())
        original = trace.read_bytes()
        replacement = next(line.decode("utf-8") for line in original.splitlines(keepends=True)
                           if json.loads(line).get("kind") == "context_binding")
        trace.write_text(replacement, encoding="utf-8")

        with closing(Harness(folder, ScriptedModel([]), hold=True)) as engine:
            root = engine.agents["/"]
            child = engine.agents["/project"]
            self.assertTrue(engine.work.states["/project"].directory_missing)
            self.assertEqual(engine.agent_states()[child.path]["status_reason"], "missing_records")
            self.assertIsNone(child.wake_at)
            self.assertTrue(any(event.get("kind") == "assignment_directory" for event in root.rows))
            with self.assertRaisesRegex(ToolError, "Restore the work records"):
                engine.dispatch_tasks(root, [{"path": "project", "task": "Resume."}], structured=True)
            self.assertEqual(trace.read_text(encoding="utf-8"), replacement)

        trace.write_bytes(original)
        with closing(Harness(folder, ScriptedModel([]), hold=True)) as restored:
            state = restored.work.states["/project"]
            self.assertFalse(state.directory_missing)
            self.assertEqual([task["id"] for task in state.tasks], [task_id])
            self.assertIsNotNone(restored.agents["/project"].wake_at)
            with restored.changed:
                child = restored.agents["/project"]
                child.grace_due = None
                restored.work.finish(child, "delivered", restored.work.sequence, "Verified.", restored.snapshot(child))
                state.directory_missing = True
                self.assertEqual(restored.status(child), "done")
                restored.dispatch_tasks(restored.agents["/"], [{"path": "project", "task": "Verify a second result."}],
                                        compact="Second review.")
                self.assertFalse(state.directory_missing)

    def test_late_model_reply_cannot_recreate_a_missing_workspace(self):
        entered, release = threading.Event(), threading.Event()

        def late_reply():
            entered.set()
            self.assertTrue(release.wait(5))
            return {"role": "assistant", "content": "", "tool_calls": [
                call("late-write", "write", file="late.txt", text="Not applied."),
            ]}

        engine = self.harness(late_reply, {"role": "assistant", "content": "I will check the archive."})
        self.addCleanup(release.set)
        root = engine.agents["/"]
        child_dir, archive = root.directory / "project", root.directory / "archive"
        child_dir.mkdir()
        engine.dispatch_tasks(root, [{"path": "project", "task": "Return verified evidence."}], compact="Waiting.")
        child = engine.agents["/project"]
        self.assertTrue(entered.wait(3))
        with engine.changed:
            child_dir.rename(archive)
            archived_log = archive / ".praxis2" / "trajectory.jsonl"
            original = archived_log.read_bytes()
        release.set()
        self.wait_for(lambda: not child.active and any(r.get("kind") == "unavailable_reply" for r in root.rows))
        self.assertFalse(child_dir.exists())
        self.assertEqual(archived_log.read_bytes(), original)
        self.assertTrue(engine.work.active(child.path))
        audit, = (r for r in root.rows if r.get("kind") == "unavailable_reply")
        self.assertEqual(audit["usage"]["prompt_tokens"], 100)
        self.assertEqual(audit["model_reply"]["tool_calls"][0]["id"], "late-write")
        self.assertTrue(any(r.get("kind") == "assignment_directory" for r in root.rows))

    def test_assignment_directory_scan_does_not_block_input_or_apply_an_old_observation(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        directory = root.directory / "project"
        directory.mkdir()
        engine.dispatch_tasks(root, [{"path": "project", "task": "Produce verified evidence."}],
                              compact="A child is working.")
        with engine.changed:
            engine.work.deliver()
            self.assertFalse(engine.work.outbox)
            engine.work.next_directory_check = time.monotonic() + 60
        checking, release = threading.Event(), threading.Event()
        original = engine.work.directory_is_missing

        def observe(path):
            if path == directory and threading.current_thread() is engine.work.thread and not checking.is_set():
                checking.set()
                release.wait(6)
                return True
            return original(path)

        with patch.object(engine.work, "directory_is_missing", observe), ThreadPoolExecutor(max_workers=1) as requests:
            with engine.changed:
                engine.work.next_directory_check = 0
                engine.changed.notify_all()
            try:
                self.assertTrue(checking.wait(3))
                request = requests.submit(engine.user_input, root.path, "An unrelated input.", track_task=True)
                self.assertEqual(request.result(timeout=2), "recorded")
                engine.dispatch_tasks(root, [{"path": "project", "task": "Check the final artifact as well."}],
                                      structured=True)
            finally:
                release.set()
            self.wait_for(lambda: engine.work.next_directory_check > 0)
        with engine.changed:
            self.assertFalse(engine.work.states["/project"].directory_missing)
            self.assertFalse(any(r.get("kind") == "assignment_directory" for r in root.rows))
            self.assertEqual(len(engine.work.states["/project"].tasks), 2)

    def test_operator_dispatch_can_reuse_the_saved_checkpoint(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            version = engine.compact(root, "Keep the release evidence.", engine.snapshot(root))
        body = {"path": ".", "tasks": [{"path": "child", "task": "Verify the release."}], "reuse_memory": True}
        with Server(("127.0.0.1", 0), engine) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                request = Request(f"http://127.0.0.1:{server.server_port}/api/dispatch",
                                  data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=3) as response:  # noqa: S310
                    self.assertIn("child", json.load(response)["targets"])
            finally:
                server.shutdown()
                serving.join(timeout=3)
        self.assertEqual(root.summary_version, version)
        self.assertEqual(engine.work.states["/child"].tasks[0]["task"], "Verify the release.")

    def test_storage_io_failure_keeps_agents_visible_and_recovery_changes_status_tag(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        child = root.directory / "project"
        child.mkdir()
        engine.dispatch_tasks(root, [{"path": "project", "task": "Preserve open work."}], compact="Shared.")
        original_stat = Path.stat

        def fail_stat(path, *args, **kwargs):
            if path in {root.directory, child}:
                raise OSError(5, "Input/output error")
            return original_stat(path, *args, **kwargs)

        with Server(("127.0.0.1", 0), engine) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            url = f"http://127.0.0.1:{server.server_port}/api/status?view=sidebar"
            try:
                with urlopen(url, timeout=3) as response:  # noqa: S310
                    healthy_tag = response.headers["ETag"]
                with patch.object(Path, "stat", fail_stat):
                    engine.work.check_assignment_directories()
                    with urlopen(Request(url, headers={"If-None-Match": healthy_tag}), timeout=3) as response:  # noqa: S310
                        unavailable = json.load(response)
                        outage_tag = response.headers["ETag"]
                    post = Request(url.split("/api/", 1)[0] + "/api/input",
                                   data=b'{"content":"Record once."}',
                                   headers={"Content-Type": "application/json"})
                    with self.assertRaises(HTTPError) as rejected:
                        urlopen(post, timeout=3)  # noqa: S310
                    with rejected.exception as response:
                        self.assertEqual(response.code, 503)
                self.assertFalse(any(row.get("content") == "Record once." for row in root.rows))
                with urlopen(post, timeout=3) as response:  # noqa: S310
                    self.assertEqual(json.load(response)["status"], "recorded")
                self.assertEqual(sum(row.get("content") == "Record once." for row in root.rows), 1)
                self.assertTrue(unavailable["workspace_storage_unavailable"])
                self.assertEqual({a["path"] for a in unavailable["agents"]}, {".", "project"})
                self.assertFalse(engine.work.states["/project"].directory_missing)
                self.assertFalse(any(row.get("kind") == "assignment_directory" for row in root.rows))
                with urlopen(Request(url, headers={"If-None-Match": outage_tag}), timeout=3) as response:  # noqa: S310
                    self.assertFalse(json.load(response)["workspace_storage_unavailable"])
            finally:
                server.shutdown()
                serving.join(3)

    @unittest.skipIf(os.name == "nt", "Windows prevents moving directories with open locks")
    def test_failed_directory_scan_save_rolls_back_in_memory_flags_and_outbox(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        directory = root.directory / "project"
        directory.mkdir()
        engine.dispatch_tasks(root, [{"path": "project", "task": "Preserve open work."}], compact="Shared.")
        with engine.changed:
            engine.work.next_directory_check = time.monotonic() + 60
            directory.rename(root.directory / "elsewhere")
            with patch.object(engine.work.store, "save", side_effect=OSError("cannot replace snapshot")):
                with self.assertLogs("praxis2.work", level="ERROR"):
                    engine.work.check_assignment_directories()
            self.assertFalse(engine.work.states["/project"].directory_missing)
            self.assertFalse(any(event["kind"] == "assignment_directory" for event in engine.work.outbox))
            engine.work.check_assignment_directories()
            self.assertTrue(engine.work.states["/project"].directory_missing)
            self.assertEqual(sum(event["kind"] == "assignment_directory" for event in engine.work.outbox), 1)

    def test_status_cache_invalidates_when_agent_directory_disappears(self):
        engine = self.harness()
        directory = engine.root / "removed"
        directory.mkdir()
        engine.agents["/removed"] = Agent("/removed", directory, "/")
        with Server(("127.0.0.1", 0), engine) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            url = f"http://127.0.0.1:{server.server_port}/api/status?view=sidebar"
            try:
                with urlopen(url, timeout=3) as response:  # noqa: S310
                    before = json.load(response)
                    tag = response.headers["ETag"]
                self.assertIn("removed", [agent["path"] for agent in before["agents"]])
                child = next(agent for agent in before["agents"] if agent["path"] == "removed")
                self.assertEqual(child["parent"], ".")
                base = url.split("/api/", 1)[0]
                query = urlencode({"path": "/"})
                with self.assertRaises(HTTPError) as bad_path:
                    urlopen(f"{base}/api/instructions?{query}", timeout=3)  # noqa: S310
                with bad_path.exception as response:
                    self.assertEqual(response.code, 400)
                    self.assertIn('Use "."', json.load(response)["error"])
                for name in ("removed", str(directory)):
                    query = urlencode({"path": name})
                    with urlopen(f"{base}/api/instructions?{query}", timeout=3) as response:  # noqa: S310
                        self.assertTrue(json.load(response)["system"].startswith(
                            f"Your working directory is {directory}."))
                directory.rmdir()
                with urlopen(Request(url, headers={"If-None-Match": tag}), timeout=3) as response:  # noqa: S310
                    after = json.load(response)
                    self.assertNotEqual(response.headers["ETag"], tag)
                self.assertEqual(after["revision"], before["revision"])
                self.assertEqual([agent["path"] for agent in after["agents"]], ["."])
                with self.assertRaisesRegex(ToolError, "No Agent directory"):
                    engine.lookup("/removed")
            finally:
                server.shutdown()
                serving.join(3)

    def test_instruction_reload_applies_one_complete_snapshot(self):
        engine = self.harness(hold=True)
        agent = engine.agents["/"]
        folder = engine.root / ".agents"
        folder.mkdir(exist_ok=True)
        source = folder / "AGENTS.md"
        source.write_text("New review boundary.", encoding="utf-8")
        rows = len(agent.rows)
        self.assertEqual(1, engine.reload_instructions(str(engine.root)))
        self.assertIn("New review boundary.", engine.system_prompt(agent))
        self.assertEqual(0, engine.reload_instructions(str(engine.root)))
        source.write_bytes(b"\xff")
        self.assertEqual(1, engine.reload_instructions(str(engine.root)))
        self.assertNotIn("New review boundary.", engine.system_prompt(agent))
        source.unlink()
        self.assertEqual(0, engine.reload_instructions(str(engine.root)))
        self.assertNotIn("New review boundary.", engine.system_prompt(agent))
        self.assertEqual(rows, len(agent.rows))
        self.assertFalse(engine.stop_event.is_set())

    def test_scope_paused_child_is_not_a_wake_source(self):
        workspace = Path(self.folder.name)
        (workspace / "project").mkdir()
        with closing(Harness(workspace, ScriptedModel([]), projects=(".",), hold=True)) as engine:
            root = engine.agents["/"]
            tools = WorkspaceTools(engine, root)
            engine.user_input("/", "Finish the project.", track_task=True)
            tools.tasks([{"path": "project", "task": "Verify the outcome."}],
                        own_memory="Review the result when it arrives.")
            child = engine.agents["/project"]
            self.assertIsNotNone(child.wake_at)
            self.assertEqual(engine.status(child), "pause")
            self.assertEqual(engine.work.dependencies(root), {"paused_subagents": ["project"]})
            self.assertFalse(engine.work.can_wait(root))
            with self.assertRaisesRegex(ToolError, "All direct children with open work are paused"):
                tools.tasks([], wait_for_event=True)
            self.assertIn("project: pause (scope", tools.tasks([]))

            engine.set_scheduling_projects(str(workspace), [".", "project"])
            self.assertEqual(engine.work.dependencies(root), {"subagents": ["project"]})
            self.assertTrue(engine.work.can_wait(root))
            self.assertIn("assignment #", tools.tasks([], wait_for_event=True))

    def test_dispatch_to_scope_paused_child_keeps_parent_turn_moving(self):
        workspace = Path(self.folder.name)
        (workspace / "project").mkdir()
        assignment = call("delegate", "tasks", tasks=[{"path": "project", "task": "Check the old result."}],
                          own_memory="Review when the project can run.", wait_for_event=True)
        model = ScriptedModel([
            {"role": "assistant", "content": "", "tool_calls": [assignment]},
            {"role": "assistant", "content": "There is independent work I can do now."},
        ])
        with closing(Harness(workspace, model, projects=(".",), hold=True)) as engine:
            engine.user_input("/", "Keep the portfolio moving.")
            with engine.changed:
                engine.hold = False
                engine.changed.notify_all()
            root = engine.agents["/"]
            self.wait_for(lambda: len(model.messages) == 2 and not root.active)
            self.assertIn("No direct child can currently wake you", str(model.messages[1]))
            self.assertIn("paused outside the current project scope", str(model.messages[1]))
            child = engine.agents["/project"]
            self.assertEqual(engine.status(child), "pause")
            self.assertTrue(engine.work.active(child.path))

    def test_project_scope_leaves_other_assignments_queued(self):
        workspace = Path(self.folder.name)
        for name in ("first", "second"):
            (workspace / name).mkdir()
        model = ScriptedModel((
            {"role": "assistant", "content": "First project inspected."},
            {"role": "assistant", "content": "Second project inspected."},
        ))
        engine = Harness(workspace, model, projects=("first",))
        self.addCleanup(engine.close)
        engine.operator_dispatch("/", "Check the project.", [{"path": "/first"}, {"path": "/second"}])
        first, second = engine.agents["/first"], engine.agents["/second"]
        self.wait_for(lambda: any(r.get("content") == "First project inspected." for r in first.rows))
        self.assertIsNotNone(second.wake_at)
        self.assertTrue(any("Check the project." in r.get("content", "") for r in second.rows))
        self.assertFalse(second.active)
        self.assertEqual(engine.status(second), "pause")
        self.assertNotIn(second.path, {agent.path for agent, _ in engine.scheduled_wakes()})
        self.assertGreater(first.rows.hot_bytes, 0)
        self.assertEqual(second.rows.hot_bytes, 0)
        with self.assertRaises(ToolError):
            engine.set_scheduling_projects(str(workspace), [".."], seconds=2)
        self.assertEqual(engine.scheduling_projects, frozenset({first.path}))
        self.assertEqual(engine.set_scheduling_projects(str(workspace), ["second"], seconds=2), ["second"])
        self.wait_for(lambda: any(r.get("content") == "Second project inspected." for r in second.rows))
        self.assertEqual(first.rows.hot_bytes, 0)
        self.assertGreater(second.rows.hot_bytes, 0)
        self.assertTrue(any(r.get("content") == "First project inspected." for r in first.rows))
        self.assertFalse(engine.stop_event.is_set())

    def test_root_input_can_supersede_recorded_work_without_closing_child_assignments(self):
        folder = Path(self.folder.name)
        (folder / "project").mkdir()
        with closing(Harness(folder, ScriptedModel([]), hold=True)) as engine:
            root = engine.agents["/"]
            engine.user_input("/", "Old portfolio direction.", track_task=True)
            engine.user_input("/", "Independent obligation.", track_task=True)
            older, independent = [task["id"] for task in engine.work.states[root.path].tasks]
            engine.dispatch_tasks(root, [{"path": "project", "task": "Verify the handoff."}], compact="Project work.")
            child = engine.agents["/project"]
            assignment = engine.work.states[child.path].tasks[0]["id"]
            with self.assertRaisesRegex(ToolError, "recorded, open root"):
                engine.user_input("/", "Reject unrelated IDs.", track_task=True, supersedes=[older, assignment])
            with patch.object(engine.work.store, "save", side_effect=OSError("write failed")):
                with self.assertRaisesRegex(OSError, "write failed"):
                    engine.user_input("/", "Do not retain a partial update.", track_task=True, supersedes=[older])
            self.assertEqual([task["id"] for task in engine.work.states[root.path].tasks], [older, independent])

            with Server(("127.0.0.1", 0), engine) as server:
                serving = threading.Thread(target=server.serve_forever, daemon=True)
                serving.start()
                try:
                    body = {"path": ".", "content": "New portfolio direction.", "supersedes": [older]}
                    request = Request(f"http://127.0.0.1:{server.server_port}/api/input",
                                      data=json.dumps(body).encode(),
                                      headers={"Content-Type": "application/json"})
                    with urlopen(request, timeout=3) as response:  # noqa: S310
                        self.assertEqual(json.load(response)["status"], "recorded")
                finally:
                    server.shutdown()
                    serving.join(3)

            remaining = engine.work.states[root.path].tasks
            replacement = remaining[-1]["id"]
            self.assertEqual([task["id"] for task in remaining], [independent, replacement])
            self.assertEqual([task["id"] for task in engine.work.states[child.path].tasks], [assignment])
            event, = [entry for entry in root.rows if entry.get("kind") == "work_superseded"]
            self.assertEqual((event["task_ids"], event["replacement_id"]), ([older], replacement))
            self.assertIn("Old portfolio direction.", WorkspaceTools(engine, root).history(task_id=older))

        with closing(Harness(folder, ScriptedModel([]), hold=True)) as restored:
            self.assertEqual([task["id"] for task in restored.work.states["/"].tasks], [independent, replacement])
            self.assertIsNotNone(restored.agents["/"].wake_at)

    def test_root_schedule_tool_includes_subscription_capacity_without_a_request(self):
        from praxis2.routed_model import RoutedModel
        from praxis2.routing import QuotaWindow, Route, Router

        workspace = Path(self.folder.name)
        subscribed = ScriptedModel([])
        router = Router(workspace / "routes.json", [Route("subscription", subscribed)])
        reset = time.time() + 3600
        router.observe("subscription", [QuotaWindow(0, reset, name="5-hour")])
        with closing(Harness(workspace, RoutedModel(router), hold=True, resume_project_scope=True)) as engine:
            report = json.loads(WorkspaceTools(engine, engine.agents["/"]).schedule_projects())
            self.assertEqual(report["routing"], {"next_route": None, "routes": [
                {"label": "subscription", "eligible": False, "available_at": reset,
                 "windows": [{"name": "5-hour", "remaining_percent": 0, "fresh": True}]},
            ]})
            self.assertEqual(subscribed.messages, [])

    def test_root_keeps_out_of_scope_assignment_details_available_on_demand(self):
        workspace = Path(self.folder.name)
        for name in ("active", "parked"):
            (workspace / name).mkdir()
        with closing(Harness(workspace, ScriptedModel([]), hold=True,
                             projects=(".", "active"), resume_project_scope=True)) as engine:
            root = engine.agents["/"]
            engine.dispatch_tasks(root, [
                {"path": "active", "task": "Review the preview.\nActive acceptance details."},
                {"path": "parked", "task": "Keep the archive recoverable.\nParked acceptance details."},
            ], compact="Portfolio continuity.")
            parked = engine.agents["/parked"]
            task_id = engine.work.states[parked.path].tasks[0]["id"]
            original = engine.snapshot(root)
            with engine.changed:
                engine.compact(root, "Keep working on the portfolio.", original)
            rendered = str(engine.messages(root))
            self.assertIn("Active acceptance details.", rendered)
            self.assertNotIn("Parked acceptance details.", rendered)
            self.assertIn(f"outside scope · history(task_id={task_id})", rendered)
            self.assertIn("Parked acceptance details.", WorkspaceTools(engine, root).history(task_id=task_id))
            self.assertNotIn("assignments_outside_scope", original)

            engine.set_scheduling_projects(str(workspace), [".", "parked"])
            resumed = str(engine.messages(root))
            self.assertIn("Parked acceptance details.", resumed)
            self.assertNotIn("Active acceptance details.", resumed)

    def test_root_schedule_tool_uses_cost_and_keeps_root_active_across_restart(self):
        workspace = Path(self.folder.name)
        for name in ("first", "second"):
            (workspace / name).mkdir()
        with closing(Harness(workspace, ScriptedModel([]), hold=True,
                             projects=(".", "first"), resume_project_scope=True)) as engine:
            root = engine.agents["/"]
            engine.dispatch_tasks(root, [{"path": name, "task": "Verify a deliverable."}
                                         for name in ("first", "second")], compact="Project goals.")
            first, second = (engine.agents["/" + name] for name in ("first", "second"))
            tool = WorkspaceTools(engine, root)
            fields = {item["function"]["name"] for item in engine.tool_specs(root)}
            self.assertIn("schedule_projects", fields)
            self.assertNotIn("schedule_projects", {item["function"]["name"] for item in engine.tool_specs(first)})
            with self.assertRaisesRegex(ToolError, "workspace root"):
                WorkspaceTools(engine, first).schedule_projects([])
            (workspace / "first" / "review").mkdir()
            engine.dispatch_tasks(first, [{"path": "review", "task": "Check the user-facing result."}],
                                  compact="Project review.")
            review = engine.agents["/first/review"]
            with engine.changed:
                engine.append(first, [row("tool", "", billing_nano={"search": 20_000_000})])
                engine.append(review, [row("tool", "", billing_nano={"search": 30_000_000})])
                engine.append(second, [row("_meta", "", kind="usage", usage={"prompt_tokens": 12})])
                self.assertEqual(json.loads(tool.schedule_projects())["projects"], [
                    {"path": "first", "scheduled": True, "status": "pause", "status_reason": "held",
                     "open_tasks": 1, "latest_delivery": None, "known_cny": .05, "priced": 2, "receipts": 2},
                    {"path": "second", "scheduled": False, "status": "pause", "status_reason": "scope",
                     "open_tasks": 1, "latest_delivery": None, "known_cny": 0, "priced": 0, "receipts": 1},
                ])
                original = engine.work.states[second.path].tasks[0]["id"]
                changes = json.loads(tool.schedule_projects(add=["second"], reason="Also review this."))
                self.assertEqual(changes["scheduled"], [".", "first", "second"])
                self.assertEqual(changes["added"], ["second"])
                self.assertEqual(changes["removed"], [])
                with self.assertRaises(ToolError):
                    tool.schedule_projects(["second"], remove=["first"], reason="Mixed.")
                with self.assertRaises(ToolError):
                    tool.schedule_projects(add=["second"], remove=["second"], reason="Overlap.")
                changes = json.loads(tool.schedule_projects(remove=["second"], reason="Wait."))
                self.assertEqual(changes["scheduled"], [".", "first"])
                self.assertEqual(changes["removed"], ["second"])
                with patch.object(root, "active", True):
                    result = engine.invoke(root, tool, "scope", "schedule_projects",
                                           {"projects": ["second"], "reason": "First has enough work for this window."})
                self.assertEqual(json.loads(result), {"scheduled": [".", "second"],
                                                     "added": ["second"], "removed": ["first"],
                                                     "reason": "First has enough work for this window."})
                self.assertTrue(engine.in_scheduling_scope(root.path))
                self.assertFalse(engine.in_scheduling_scope(first.path))
                self.assertTrue(engine.in_scheduling_scope(second.path))
                self.assertEqual(engine.work.states[second.path].tasks[0]["id"], original)
                with self.assertRaisesRegex(ToolError, "registered top-level"):
                    tool.schedule_projects(["second/subdirectory"], reason="Invalid.")
                second.grace_due = second.grace_started_ms = None
                engine.work.finish(second, "delivered", original, "Slice published.", engine.snapshot(second))
                self.assertEqual(engine.status(second), "done")
                result = json.loads(tool.schedule_projects(["first", "second"], reason="Resume portfolio work."))
                self.assertEqual(result["scheduled"], [".", "first", "second"])
                self.assertEqual(result["no_open_assignments"], ["second"])
                self.assertIn("assign the remaining outcome", result["next_step"])
                self.assertEqual(engine.status(second), "done")
                engine.dispatch_tasks(root, [{"path": "second", "task": "Finish the remaining outcome."}],
                                      compact="Continue after the published slice.")
                original = engine.work.states[second.path].tasks[0]["id"]
                result = json.loads(tool.schedule_projects(["second"], reason="Work on the next outcome."))
                self.assertNotIn("no_open_assignments", result)

        with closing(Harness(workspace, ScriptedModel([]), hold=True,
                             resume_project_scope=True)) as restored:
            self.assertEqual(restored.scheduling_projects, frozenset({"/", "/second"}))
            self.assertEqual(restored.work.states["/second"].tasks[0]["id"], original)
            root = restored.agents["/"]
            tool = WorkspaceTools(restored, root)
            first, second = json.loads(tool.schedule_projects())["projects"]
            self.assertEqual((first["known_cny"], first["priced"], first["receipts"]), (.05, 2, 2))
            self.assertEqual((second["known_cny"], second["priced"], second["receipts"]), (0, 0, 1))
            selected = tool.schedule_projects([], reason="Wait for project spending to cool.")
            self.assertEqual(json.loads(selected)["scheduled"], ["."])
            self.assertTrue(restored.in_scheduling_scope("/"))
            self.assertFalse(restored.in_scheduling_scope("/second"))

    def test_scope_recovery_keeps_unscheduled_history_readable_without_caching_payloads(self):
        workspace = Path(self.folder.name)
        for name in ("first", "second"):
            (workspace / name).mkdir()
        with closing(Harness(workspace, ScriptedModel(()), hold=True)) as engine:
            engine.operator_dispatch("/", "Keep this instruction.", [{"path": "/first"}, {"path": "/second"}])
            old_rows = list(engine.agents["/second"].rows)
            self.assertTrue(old_rows)
        with closing(Harness(workspace, ScriptedModel(()), hold=True, projects=("first",))) as engine:
            agent = engine.agents["/second"]
            self.assertEqual(agent.rows.hot_bytes, 0)
            self.assertEqual(agent.rows[:len(old_rows)], old_rows)
            self.assertGreater(engine.agents["/first"].rows.hot_bytes, 0)

    def test_idle_delegate_under_a_scheduled_project_releases_trajectory_cache(self):
        workspace = Path(self.folder.name).resolve()
        delegate_path = workspace / "project" / "delegate"
        delegate_path.mkdir(parents=True)
        with closing(Harness(workspace, ScriptedModel(()), hold=True, projects=("project",))) as engine:
            with engine.changed:
                project, = engine.attach_subtrees([delegate_path.parent], engine.agents["/"])
                delegate, = engine.attach_subtrees([delegate_path], project)
                engine.append(delegate, [row("assistant", "Old delegated work.")])
                self.assertTrue(engine.in_scheduling_scope(delegate.path))
                self.assertEqual(delegate.rows.hot_bytes, 0)
                engine.set_active(delegate, True)
                engine.append(delegate, [row("assistant", "New delegated work.")])
                self.assertGreater(delegate.rows.hot_bytes, 0)
                engine.set_active(delegate, False)
                self.assertEqual(delegate.rows.hot_bytes, 0)
                expected = delegate.rows[:]
        with closing(Harness(workspace, ScriptedModel(()), hold=True, projects=("project",))) as engine:
            delegate = engine.agents["/project/delegate"]
            self.assertEqual(delegate.rows.hot_bytes, 0)
            self.assertEqual(delegate.rows[:len(expected)], expected)

    def test_project_scope_can_resume_after_a_restart(self):
        workspace = Path(self.folder.name)
        for name in ("first", "second"):
            (workspace / name).mkdir()
        initial = {"hold": True, "projects": ("first",)}
        with closing(Harness(workspace, ScriptedModel(()), **initial, resume_project_scope=True)) as engine:
            with patch("praxis2.runtime.write_atomic", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(ToolError, "disk full"):
                    engine.set_scheduling_projects(str(workspace), ["second"])
            self.assertEqual(engine.scheduling_projects, frozenset({"/first"}))
            engine.set_scheduling_projects(str(workspace), ["second"])
        (workspace / "first").rmdir()
        with closing(Harness(workspace, ScriptedModel(()), **initial, resume_project_scope=True)) as engine:
            self.assertEqual(engine.scheduling_projects, frozenset({"/second"}))
        (workspace / "first").mkdir()
        with closing(Harness(workspace, ScriptedModel(()), **initial)) as engine:
            self.assertEqual(engine.scheduling_projects, frozenset({"/first"}))

    def test_project_rotation_while_retained_turn_is_running(self):
        workspace = Path(self.folder.name)
        for name in ("retained", "leaving", "entering"):
            (workspace / name).mkdir()
        started = threading.Event()
        release = threading.Event()

        def answer():
            started.set()
            if not release.wait(5):
                raise AssertionError("retained turn was not released")
            return {"role": "assistant", "content": "Retained turn completed."}

        engine = Harness(workspace, ScriptedModel((answer,)), projects=("retained", "leaving"))
        self.addCleanup(engine.close)
        self.addCleanup(release.set)
        engine.operator_dispatch("/", "Check the retained project.", [{"path": "/retained"}])
        self.assertTrue(started.wait(3))
        with self.assertRaisesRegex(ToolError, "still running"):
            engine.set_scheduling_projects(str(workspace), ["entering"])
        self.assertEqual(engine.scheduling_projects, frozenset({"/retained", "/leaving"}))
        self.assertEqual(engine.set_scheduling_projects(str(workspace), ["retained", "entering"]),
                         ["entering", "retained"])
        retained = engine.agents["/retained"]
        self.assertTrue(retained.active)
        release.set()
        self.wait_for(lambda: any(r.get("content") == "Retained turn completed." for r in retained.rows))

    def test_local_stop_refuses_wrong_workspace_or_active_turn(self):
        entered = threading.Event()
        release = threading.Event()

        def answer():
            entered.set()
            if not release.wait(5):
                raise AssertionError("waiting model was not released")
            return {"role": "assistant", "content": "completed"}

        engine = self.harness(answer)
        with Server(("127.0.0.1", 0), engine) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()

            def stop(root):
                request = Request(f"http://127.0.0.1:{server.server_port}/api/stop",
                                  data=json.dumps({"root": str(root)}).encode(),
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=3) as response:  # noqa: S310
                    return json.load(response)

            try:
                with self.assertRaises(HTTPError) as error:
                    stop(engine.root / "different")
                with error.exception as response:
                    self.assertEqual(response.code, 400)
                engine.user_input("/", "Work first.")
                self.assertTrue(entered.wait(3))
                with self.assertRaises(HTTPError) as error:
                    stop(engine.root)
                with error.exception as response:
                    self.assertIn("still running", response.read().decode())
                release.set()
                self.assertTrue(engine.wait_for_idle(3)["idle"])
                self.assertEqual(stop(engine.root)["status"], "stopping")
                serving.join(3)
                self.assertFalse(serving.is_alive())
            finally:
                release.set()
                server.shutdown()
        engine.close()
        resumed = self.harness()
        self.assertTrue(any(r["content"] == "completed" for r in resumed.agents["/"].rows))

    def test_drain_commits_inflight_tools_and_recovers_queued_work(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def answer():
            entered.set()
            if not release.wait(5):
                raise AssertionError("waiting model was not released")
            return {"role": "assistant", "content": "saving",
                    "tool_calls": [call("write-result", "write", file="drained.txt", ranges=[{"text": "saved"}])]}

        engine = self.harness(answer)
        agent = engine.agents["/"]
        engine.user_input("/", "Write the file.")
        self.assertTrue(entered.wait(3))
        with self.assertRaisesRegex(ToolError, "Work has resumed"):
            engine.stop_when_idle(str(engine.root), seconds=1)
        self.assertFalse(engine.draining)
        self.assertFalse(engine.stop_event.is_set())
        result = []
        with Server(("127.0.0.1", 0), engine) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()

            def drain():
                request = Request(f"http://127.0.0.1:{server.server_port}/api/stop",
                                  data=json.dumps({"root": str(engine.root), "drain_seconds": 3}).encode(),
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=4) as response:  # noqa: S310
                    result.append(json.load(response))

            client = threading.Thread(target=drain, daemon=True)
            try:
                client.start()
                self.wait_for(lambda: engine.draining)
                self.assertEqual(engine.user_input("/", "Check it after writing."), "queued")
                release.set()
                client.join(4)
                serving.join(3)
                self.assertEqual([item["status"] for item in result], ["stopping"])
            finally:
                release.set()
                server.shutdown()
        self.assertEqual(len(engine.model.messages), 1)
        self.assertEqual((agent.directory / "drained.txt").read_text(encoding="utf-8"), "saved")
        engine.close()
        resumed = self.harness({"role": "assistant", "content": "checked"})
        self.assertTrue(resumed.wait_for_idle(3)["idle"])
        self.assertEqual(len(resumed.model.messages), 1)
        self.assertTrue(any("Check it after writing." in str(message["content"])
                            for message in resumed.model.messages[0]))

    def test_restart_pauses_when_tool_effects_are_unknown(self):
        first = self.harness()
        agent = first.agents["/"]
        first.append(agent, [row("user", "Run the task.", kind="input", priority="high"),
                             row("_meta", "write", kind="tools_started")])
        first.close()
        second = self.harness({"role": "assistant", "content": "checked"})
        agent = second.agents["/"]
        self.assertTrue(agent.paused)
        self.assertFalse(second.model.messages)
        second.user_input("/", "The file exists. Check what remains.")
        self.assertTrue(second.wait_for_idle(3)["idle"])
        self.assertTrue(any("Check their effects" in message["content"] for message in second.model.messages[0]))

    def test_interrupted_batch_identifies_the_operations_to_review(self):
        reply = {"role": "assistant", "content": "", "tool_calls": [
            call("read", "read", file="source.txt"),
            call("write", "write", text="evidence\n" * 4000, file="copied.txt"),
            call("start", "process", name="build-preview", argv=[sys.executable, "-V"]),
        ]}
        first = self.harness(reply, hold=True)
        agent = first.agents["/"]
        (agent.directory / "source.txt").write_text("Source", encoding="utf-8")
        first.user_input("/", "Save the evidence, then start a preview.")
        invoke = first.invoke

        def interrupt(owner, workspace, call_id, name, args):
            if name == "process":
                raise RuntimeError("Simulated interruption before the last tool ran")
            return invoke(owner, workspace, call_id, name, args)

        with patch.object(first, "invoke", interrupt):
            with self.assertRaisesRegex(RuntimeError, "Simulated interruption"):
                first.perform_turn(agent, [], len(agent.rows))
        self.assertTrue((agent.directory / "copied.txt").is_file())
        self.assertFalse(first.processes.running)
        first.close()

        for _ in range(2):
            resumed = self.harness(hold=True)
            agent = resumed.agents["/"]
            self.assertTrue(agent.requires_tool_review)
            notices = [entry["content"] for entry in agent.rows if entry.get("kind") == "interrupted_tools"]
            self.assertEqual(len(notices), 1)
            self.assertIn("Their completion is unknown", notices[0])
            self.assertIn("file='copied.txt'", notices[0])
            self.assertIn("name='build-preview'", notices[0])
            self.assertNotIn("source.txt", notices[0])
            self.assertLess(len(notices[0]), 1000)
            resumed.close()

    def test_parent_ring_recovers_child_after_model_failure(self):
        engine = self.harness(ModelError("Model request rejected"), {"role": "assistant", "content": "Parent notified"},
                              {"role": "assistant", "content": "Recovered"})
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        engine.operator_dispatch("/", "First assignment", [{"path": "/child"}])
        child = engine.agents["/child"]
        self.wait_for(lambda: child.paused)
        self.wait_for(lambda: root.last_assistant is not None)
        self.assertIn("A fresh assignment from you", self.harness_message(engine, 1))
        self.assertEqual(engine.ring(root, "/child", "Try the alternate route."), "Wake scheduled for /child.")
        self.wait_for(lambda: child.last_assistant is not None)
        self.assertFalse(child.paused)
        self.assertIn("Try the alternate route.", engine.model.messages[-1][-1]["content"])

    def test_assignment_queued_during_a_failed_request_is_still_run(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def rejected():
            entered.set()
            if not release.wait(3):
                raise TimeoutError("new assignment not sent")
            return ModelError("Model request rejected")

        engine = self.harness(rejected, {"role": "assistant", "content": "Recovered"})
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        engine.operator_dispatch("/", "First assignment", [{"path": "/child"}])
        self.assertTrue(entered.wait(3))
        engine.ring(root, "/child", "New assignment during the request.")
        release.set()
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertEqual(len(engine.model.messages), 2)
        self.assertFalse(engine.agents["/child"].paused)

    def test_restarts_with_durable_parent_ring_after_model_failure(self):
        first = self.harness()
        root = first.agents["/"]
        directory = root.directory / "child"
        directory.mkdir()
        with first.changed:
            child = first.attach_subtrees([directory], root)[0]
            first.append(child, [row("_meta", "Request rejected", kind="error", paused=True, input_through=0),
                                 row("user", "Try again with a new assignment.", kind="ring", priority="high", source="/")])
        first.close()
        second = self.harness({"role": "assistant", "content": "Recovered after restart"})
        self.assertTrue(second.wait_for_idle(3)["idle"])
        self.assertEqual(len(second.model.messages), 1)
        self.assertIn("new assignment", second.model.messages[-1][-1]["content"])

    def test_ring_does_not_claim_to_wake_child_with_interrupted_tools(self):
        engine = self.harness({"role": "assistant", "content": "Parent notified"})
        root = engine.agents["/"]
        directory = root.directory / "child"
        log = directory / ".praxis2" / "trajectory.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps(row("_meta", "write", kind="tools_started")) + "\n", encoding="utf-8")
        with engine.changed:
            engine.compact(root, "Check the project", engine.snapshot(root))
            with self.assertRaisesRegex(ToolError, "paused after interrupted execution"):
                engine.ring(root, "/child")
        child = engine.agents["/child"]
        self.assertTrue(child.paused)
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertEqual(len(engine.model.messages), 1)
        self.assertIn("Tool effects may be incomplete", self.harness_message(engine, 0))
        self.assertFalse(any(r.get("kind") == "ring" for r in child.rows))

    def test_portfolio_parent_checkpoint_can_be_read_on_demand(self):
        engine = self.enterContext(closing(Harness(self.folder.name, ScriptedModel([]), hold=True,
                                                   resume_project_scope=True)))
        root = engine.agents["/"]
        project = root.directory / "project"
        project.mkdir()
        with engine.changed:
            engine.attach_subtrees([project], root)
            child = engine.agents["/project"]
            first = engine.compact(root, "Portfolio checkpoint before the project started.", engine.snapshot(root))
            engine.compact(child, "Project work remains here.", engine.snapshot(child))
            latest = engine.compact(root, "New portfolio checkpoint unrelated to this project.", engine.snapshot(root))
            standard = str(engine.messages(child))
            self.assertIn("Portfolio checkpoint before the project started.", standard)
            self.assertIn("New portfolio checkpoint unrelated to this project.", standard)
            engine.index_portfolio_parent = True
            indexed = str(engine.messages(child))
            engine.ring(root, "/project", note="Review the actual preview when it arrives.")
            self.assertIn("Review the actual preview when it arrives.", str(engine.messages(child)))

        self.assertNotIn("Portfolio checkpoint before the project started.", indexed)
        self.assertNotIn("New portfolio checkpoint unrelated to this project.", indexed)
        self.assertIn(f'".." {first}', indexed)
        self.assertIn(f'checkpoint_version={latest}', indexed)
        self.assertIn("Project work remains here.", indexed)
        self.assertEqual(root.rows[latest - 1]["content"], "New portfolio checkpoint unrelated to this project.")
        self.assertEqual(WorkspaceTools(engine, child).history(agent_path="..", checkpoint_version=first),
                         "Portfolio checkpoint before the project started.")

    def test_parent_memory_reaches_child_without_scheduling_a_turn(self):
        engine = self.harness({"role": "assistant", "content": "initial work"},
                              {"role": "assistant", "content": "new assignment read"})
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        engine.compact(root, "Initial assignment.", engine.snapshot(root))
        engine.ring(root, "/child")
        child = engine.agents["/child"]
        self.wait_for(lambda: len(engine.model.messages) == 1 and not child.active)
        engine.compact(child, "Waiting for the input file.", engine.snapshot(child))
        self.assertIsNone(root.due)
        engine.compact(root, "Unrelated portfolio update.", engine.snapshot(root))
        self.assertIsNone(child.due)
        self.assertEqual(child.rows[-1]["kind"], "memory")
        self.assertIn("Unrelated portfolio update.", child.rows[-1]["content"])
        engine.compact(root, "The input file is available.", engine.snapshot(root))
        engine.ring(root, "/child", note="Resume with the input file.")
        self.wait_for(lambda: len(engine.model.messages) == 2 and not child.active)
        inputs = "\n".join(message["content"] for message in engine.model.messages[1] if message["role"] == "user")
        self.assertNotIn("Unrelated portfolio update.", inputs)
        self.assertTrue(any("Unrelated portfolio update." in r["content"] for r in child.rows))
        self.assertLess(inputs.index("The input file is available."), inputs.index("Resume with the input file."))

    def test_observation_during_child_confirmation_does_not_cancel_tools(self):
        confirming = threading.Event()
        release = threading.Event()

        def confirm():
            confirming.set()
            if not release.wait(5):
                raise AssertionError("No observation sent during delivery")
            return {"role": "assistant", "content": "Invalidated child memory",
                    "tool_calls": [call("stale", "write", file="stale.txt", ranges=[{"text": "stale"}])]}

        engine = self.harness({"role": "assistant", "content": "Ready"}, confirm,
                              {"role": "assistant", "content": "Rechecked"},
                              {"role": "assistant", "content": "Final child memory"},
                              {"role": "assistant", "content": "Reviewed"})
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        engine.dispatch_tasks(root, [{"path": "child", "task": "Read the local result"}], compact="Parent memory")
        try:
            self.assertTrue(confirming.wait(5))
            with engine.changed:
                child = engine.agents["/child"]
                engine.compact(root, "Latest shared checkpoint.", engine.snapshot(root))
                self.assertIsNone(child.grace_due)
                engine.ring(root, child.path, note="Acceptance evidence changed. Recheck it.")
                self.assertIsNotNone(child.grace_due)
        finally:
            release.set()
        self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertFalse(engine.work.active(child.path))
        self.assertIsNone(child.wake_at)
        self.assertEqual(child.summary, "Final child memory")
        self.assertEqual((child.directory / "stale.txt").read_text(), "stale")
        self.assertFalse(any(r.get("kind") == "work_confirmation_invalid" for r in child.rows))
        self.assertTrue(any("Acceptance evidence changed." in (r["content"] or "") for r in child.rows))
        engine.close()
        restored = self.harness()
        self.assertIsNone(restored.agents[child.path].wake_at)

    def test_scheduler_resumes_open_work_that_has_no_event_source(self):
        model = ScriptedModel([{"role": "assistant", "content": "Checked the outcome."},
                               {"role": "assistant", "content": "Verified and delivered."}])
        with closing(Harness(self.folder.name, model, hold=True)) as engine:
            root = engine.agents["/"]
            with engine.changed:
                engine.user_input("/", "Verify the deliverable.", track_task=True)
                root.due = root.grace_due = None
                engine.hold = False
                engine.changed.notify_all()
            self.assertTrue(engine.wait_for_idle(5)["idle"])
            recovery, = [entry for entry in root.rows if entry.get("kind") == "work_resume"]
            self.assertEqual(recovery["attempt"], 1)
            self.assertIn("nothing is scheduled to wake it", str(model.messages[0]))
            self.assertEqual(engine.status(root), "done")

    def test_paused_child_cannot_leave_parent_asleep_without_a_wake(self):
        model = ScriptedModel([
            {"role": "assistant", "content": "Wait for the review."},
            {"role": "assistant", "content": "Review still pending."},
            {"role": "assistant", "content": "", "tool_calls": [call(
                "withdraw", "tasks", tasks=[{"path": "review", "state": "withdraw",
                                              "reason": "I can verify the artifact directly."}])]},
            {"role": "assistant", "content": "Verified the artifact directly."},
            {"role": "assistant", "content": "Verified and delivered."},
        ])
        with closing(Harness(self.folder.name, model, hold=True)) as engine:
            root = engine.agents["/"]
            (root.directory / "review").mkdir()
            with engine.changed:
                engine.user_input("/", "Verify the artifact.", track_task=True)
                engine.dispatch_tasks(root, [{"path": "review", "task": "Review the artifact."}],
                                      compact="Use the review to verify.")
                child = engine.agents["/review"]
                child.paused = True
                child.due = child.grace_due = None
                engine.hold = False
                engine.changed.notify_all()
            self.assertTrue(engine.wait_for_idle(5)["idle"],
                            [(r.get("kind"), r.get("content")) for r in root.rows[-16:]])
            self.assertEqual(engine.status(root), "done")
            self.assertEqual(sum(entry.get("kind") == "work_resume" for entry in root.rows), 1)
            self.assertFalse(engine.work.active(child.path))

    def test_public_conversation_uses_real_entry_and_omits_private_checkpoint(self):
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": [
            call("checkpoint", "compact", compact="Private coordination #212", progress="The preview now opens.",
                 blocked_on="Need the owner's consent.")]})
        with Server(("127.0.0.1", 0), engine) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            address = f"http://127.0.0.1:{server.server_port}/api/"
            try:
                request = Request(address + "input", data=json.dumps({"content": "Open the preview."}).encode(),
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=5) as response:
                    self.assertEqual(json.load(response)["status"], "recorded")
                self.wait_for(lambda: engine.agent_states()["/"]["status_reason"] == "external_wait")
                with urlopen(address + "trajectory?view=conversation", timeout=5) as response:
                    public = json.load(response)
                self.assertEqual(public["total"], 2)
                self.assertEqual(public["rows"][0]["content"], "Open the preview.")
                self.assertEqual(public["rows"][1]["content"], "The preview now opens.\n\nNeed the owner's consent.")
                for private in ("#212", "task_id", "snapshot", "tool_calls", "reasoning_content"):
                    self.assertNotIn(private, json.dumps(public))
                with urlopen(address + "trajectory?view=conversation&after=1", timeout=5) as response:
                    self.assertEqual(json.load(response)["rows"], public["rows"][1:])
                with urlopen(address + "trajectory", timeout=5) as response:
                    self.assertIn("Private coordination #212", response.read().decode())
                self.assertEqual(len(engine.model.messages), 1)
            finally:
                server.shutdown()
                thread.join()

    def test_conversation_keeps_followups_across_replay_and_invalidates_stale_turn(self):
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as engine:
            root = engine.agents["/"]
            with engine.changed:
                engine.user_input("/", "Plan a trip.", track_task=True, conversation=True)
                cutoff = engine.work.sequence
                engine.user_input("/", "By train only.", track_task=True, conversation=True)
                engine.user_input("/", "Timetable changed.", source="supervisor", track_task=True, conversation=True)
                thread, = engine.work.states["/"].tasks
                self.assertEqual(thread["id"], cutoff)
                self.assertGreater(thread["updated_id"], cutoff)
                self.assertFalse(engine.after_turn(root, {"content": "Old reply."}, [], False, cutoff, False))
                self.assertTrue(engine.work.active("/"))
                engine.compact(root, "Planning.", engine.snapshot(root))
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as engine:
            body = engine.messages(engine.agents["/"])[1]["content"]
            self.assertIn("Plan a trip.", body)
            self.assertEqual(body.count("By train only."), 1)
            self.assertIn("automated supervisor | follow-up | Timetable changed.", body)
            self.assertNotIn("task update #", body)
            self.assertEqual(len(engine.work.states["/"].tasks), 1)

    def test_external_wait_persists_without_polling_and_resumes_on_real_input(self):
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as engine:
            root = engine.agents["/"]
            with engine.changed:
                engine.user_input("/", "Prepare a release.", track_task=True, conversation=True)
                root.due = root.grace_due = None
                root.input_through = len(root.rows)
                engine.append(root, [row("_meta", "", kind="usage", usage={"input_through": len(root.rows)})])
                WorkspaceTools(engine, root).compact("Ready for review.", blocked_on="Approval required.")
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as engine:
            with engine.changed:
                root = engine.agents["/"]
                engine.hold = False
                self.assertEqual(engine.agent_states()["/"]["status_reason"], "external_wait")
                self.assertIsNone(engine.schedule_unsourced_work())
                self.assertIsNone(root.wake_at)
                engine.hold = True
                engine.user_input("/", "Approved.", track_task=True, conversation=True)
                self.assertIsNone(root.blocked_on)
                self.assertIsNotNone(root.wake_at)

    def test_confirmed_goal_wait_defers_recovery_but_new_input_wakes_early(self):
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as engine:
            root = engine.agents["/"]
            (root.directory / "project").mkdir()
            with engine.changed:
                WorkspaceTools(engine, root).tasks([
                    {"path": "project", "task": "Publish after approval.", "goal": True},
                ], own_memory="Review publication.")
                child = engine.agents["/project"]
                cutoff = engine.work.sequence
                reply = {"content": "Waiting for publication approval."}
                self.assertTrue(engine.after_turn(child, reply, [], False, cutoff, False))
                engine.append(child, [row("_meta", "", kind="usage", usage={"input_through": len(child.rows)})])
                self.assertFalse(engine.after_turn(child, reply, [], False, cutoff, False))
                child.due = child.grace_due = None
                engine.hold = False
                engine.schedule_unsourced_work()
                self.assertGreater(child.wake_at - time.monotonic(), 1790)
                engine.hold = True
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as restored:
            child = restored.agents["/project"]
            self.assertGreater(child.wake_at - time.monotonic(), 1790)
            restored.user_input("/project", "Approval received.", track_task=True)
            self.assertLess(child.wake_at - time.monotonic(), 60)
            self.assertTrue(restored.work.active(child.path))

    def test_confirmed_goal_wait_stops_after_reassessment_until_new_input(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "project").mkdir()
        with engine.changed:
            WorkspaceTools(engine, root).tasks([
                {"path": "project", "task": "Publish after approval.", "goal": True},
            ], own_memory="Review publication.")
            child = engine.agents["/project"]
            for attempt in range(2):
                cutoff = engine.work.sequence
                reply = {"content": "Private coordination #212"}
                self.assertTrue(engine.after_turn(child, reply, [], False, cutoff, False))
                engine.append(child, [row("_meta", "", kind="usage", usage={"input_through": len(child.rows)})])
                self.assertFalse(engine.after_turn(child, reply, [], False, cutoff, False))
                child.due = child.grace_due = None
                engine.hold = False
                engine.schedule_unsourced_work()
                engine.hold = True
                if not attempt:
                    self.assertGreater(child.wake_at - time.monotonic(), 1790)
            self.assertIsNone(child.wake_at)
            engine.hold = False
            self.assertEqual(engine.agent_states()[child.path]["status_reason"], "external_wait")
            engine.hold = True
            self.assertNotIn("#212", child.blocked_on)
            engine.user_input(child.path, "Approval received.")
            self.assertEqual(child.confirmed_goal_waits, 0)
            self.assertIsNone(child.blocked_on)
            self.assertLess(child.wake_at - time.monotonic(), 60)

    def test_unsourced_work_backoff_survives_restart_without_duplicate_wakes(self):
        folder = self.folder.name
        with closing(Harness(folder, ScriptedModel([]), hold=True)) as engine:
            root = engine.agents["/"]
            with engine.changed:
                engine.user_input("/", "Keep working until the result is verified.", track_task=True)
                engine.hold = False
                for attempt in (1, 2):
                    root.due = root.grace_due = None
                    engine.append(root, [row("_meta", "", kind="usage", usage={"input_through": len(root.rows)})])
                    self.assertIsNotNone(engine.schedule_unsourced_work())
                    self.assertEqual(root.orphan_wake[2], attempt)
                    self.assertIsNone(engine.schedule_unsourced_work())
                self.assertGreater(root.wake_at - time.monotonic(), 55)
                engine.hold = True

        with closing(Harness(folder, ScriptedModel([]), hold=True)) as restored:
            root = restored.agents["/"]
            self.assertGreater(root.wake_at - time.monotonic(), 55)
            self.assertEqual(root.orphan_wake[2], 2)
            self.assertEqual(sum(entry.get("kind") == "work_resume" for entry in root.rows), 2)

    def test_recovery_wakes_a_child_once_without_waking_its_waiting_parent(self):
        with closing(Harness(self.folder.name, ScriptedModel([]), hold=True)) as engine:
            root = engine.agents["/"]
            (root.directory / "review").mkdir()
            with engine.changed:
                engine.user_input("/", "Finish the project.", track_task=True)
                engine.dispatch_tasks(root, [{"path": "review", "task": "Verify acceptance."}],
                                      compact="Use the result to finish.")
                child = engine.agents["/review"]
                root.due = root.grace_due = child.due = child.grace_due = None
                engine.hold = False
                self.assertIsNotNone(engine.schedule_unsourced_work())
                self.assertIsNone(root.wake_at)
                self.assertEqual(engine.agent_states()[root.path]["waiting_for"], [{"kind": "agent", "path": child.path}])
                self.assertEqual(child.orphan_wake[2], 1)
                self.assertIsNone(engine.schedule_unsourced_work())
                engine.hold = True

    def test_scheduler_starts_all_due_agents_without_disk_checks(self):
        engine = MagicMock()
        engine.scheduled_wakes.side_effect = lambda: Harness.scheduled_wakes(engine)
        engine.work.states = {}
        engine.work.retired.return_value = False
        engine.work.assignment_directory_unavailable.return_value = False
        ready = [MagicMock(path=f"/agent-{i}", wake_at=i, active=False, paused=False) for i in range(40)]
        future = MagicMock(path="/future", wake_at=20, active=False, paused=False)
        later = MagicMock(path="/later", wake_at=30, active=False, paused=False)
        engine.agents = {agent.path: agent for agent in (*reversed(ready), future, later)}

        future.wake_at, later.wake_at = 50, 60
        with patch("praxis2.runtime.threading.Thread") as worker:
            self.assertEqual(Harness.schedule_ready_turns(engine, now=40), (40, 50))
            self.assertEqual([invocation.kwargs["args"][0] for invocation in worker.call_args_list], ready)
            self.assertEqual(worker.return_value.start.call_count, len(ready))
            for agent in engine.agents.values():
                agent.directory.is_dir.assert_not_called()

            engine.agents = {agent.path: agent for agent in (future, later)}
            self.assertEqual(Harness.schedule_ready_turns(engine, now=40), (0, 50))
            self.assertEqual(worker.call_count, len(ready))

    def test_one_slow_directory_check_does_not_block_another_agent_turn(self):
        checking, release, answered = (threading.Event() for _ in range(3))

        def answer():
            answered.set()
            return {"role": "assistant", "content": "The root can continue independently."}

        engine = self.harness(answer, *([{"role": "assistant", "content": "Evidence is saved."}] * 5), hold=True)
        self.addCleanup(release.set)
        root = engine.agents["/"]
        directory = root.directory / "slow-project"
        directory.mkdir()
        engine.dispatch_tasks(root, [{"path": "slow-project", "task": "Finish the independent child work."}],
                              compact="Work can proceed independently.")
        original = Path.is_dir

        def slow_check(path):
            thread = threading.current_thread()
            scheduled = (path == directory and thread is engine.scheduler
                         or path == directory / ".praxis2" and thread.name.startswith("praxis2-turn"))
            if scheduled and not checking.is_set():
                checking.set()
                release.wait(6)
            return original(path)

        with patch.object(Path, "is_dir", slow_check), ThreadPoolExecutor(max_workers=1) as requests:
            with engine.changed:
                engine.work.next_directory_check = time.monotonic() + 60
                engine.hold = False
                engine.changed.notify_all()
            try:
                self.assertTrue(checking.wait(3))
                request = requests.submit(engine.user_input, root.path, "Handle a separate root question.")
                self.assertEqual(request.result(timeout=2), "recorded")
                self.assertTrue(answered.wait(2))
            finally:
                release.set()
                engine.wait_for_idle(5)

    def test_unavailable_trajectory_retries_the_original_turn(self):
        engine = self.harness({"role": "assistant", "content": "I handled the original input."}, hold=True)
        root = engine.agents["/"]
        original = Path.is_dir
        unavailable = threading.Event()
        unavailable.set()
        checks = []

        def check_storage(path):
            if path == root.log_file.parent:
                checks.append(time.monotonic())
                if unavailable.is_set():
                    return False
            return original(path)

        engine.user_input(root.path, "Keep this question queued during the storage check.")
        with patch("praxis2.runtime.DIRECTORY_CHECK_S", .25), patch.object(Path, "is_dir", check_storage):
            with engine.changed:
                engine.hold = False
                engine.changed.notify_all()
            self.wait_for(lambda: root.storage_retry_at > 0 and not root.active)
            self.assertEqual(len(checks), 1)
            self.assertFalse(root.paused)
            self.assertEqual(engine.status(root), "run")
            self.assertFalse(engine.model.messages)
            unavailable.clear()
            self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertGreaterEqual(checks[1] - checks[0], .25)
        self.assertEqual(root.storage_retry_at, 0)
        self.assertEqual(len(engine.model.messages), 1)
        self.assertEqual(sum(r.get("kind") == "input" for r in root.rows), 1)
        self.assertEqual(sum(r.get("kind") == "scheduled_wait" for r in root.rows), 1)
        self.assertIn("Keep this question queued", str(engine.model.messages[0]))

    def test_cold_trajectory_read_error_retries_without_losing_the_turn(self):
        engine = self.harness({"role": "assistant", "content": "The original input was answered."}, hold=True)
        root = engine.agents["/"]
        original = Path.open
        project = engine.messages
        failed = threading.Event()

        def open_trajectory(path, mode="r", *args, **kwargs):
            if path == root.log_file and mode == "rb" and not failed.is_set():
                failed.set()
                raise OSError(errno.ENOMEM, "temporary trajectory read failure")
            return original(path, mode, *args, **kwargs)

        def project_messages(*args, **kwargs):
            with patch.object(Path, "open", open_trajectory):
                return project(*args, **kwargs)

        with patch.object(Trajectory, "HOT_BYTES", 0):
            engine.user_input(root.path, "Finish this original task after the read failure.")
            with patch("praxis2.runtime.DIRECTORY_CHECK_S", .1), patch.object(engine, "messages", project_messages):
                with engine.changed:
                    engine.hold = False
                    engine.changed.notify_all()
                self.assertTrue(failed.wait(1))
                self.assertTrue(engine.wait_for_idle(2)["idle"])

        self.assertFalse(root.paused)
        self.assertEqual(len(engine.model.messages), 1)
        self.assertIn("Finish this original task", str(engine.model.messages[0]))
        self.assertEqual(sum(r.get("kind") == "input" for r in root.rows), 1)

    def test_directory_check_respects_a_new_schedule_hold(self):
        engine = self.harness({"role": "assistant", "content": "Answered after the hold."}, hold=True)
        agent = engine.agents["/"]
        checking, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        original = Path.is_dir

        def check_storage(path):
            if path == agent.log_file.parent and not checking.is_set():
                checking.set()
                release.wait(6)
            return original(path)

        engine.user_input(agent.path, "Keep the original input through a new hold.")
        with patch.object(Path, "is_dir", check_storage):
            with engine.changed:
                engine.hold = False
                engine.changed.notify_all()
            try:
                self.assertTrue(checking.wait(3))
                with engine.changed:
                    engine.hold = True
            finally:
                release.set()
            self.wait_for(lambda: not agent.active)
            self.assertFalse(engine.model.messages)
            self.assertIsNotNone(agent.wake_at)
            with engine.changed:
                engine.hold = False
                engine.changed.notify_all()
            self.assertTrue(engine.wait_for_idle(4)["idle"])
        self.assertEqual(len(engine.model.messages), 1)
        self.assertIn("Keep the original input", str(engine.model.messages[0]))

    def test_high_priority_run_waits_until_the_last_event_is_quiet(self):
        ran_at = []

        def answer():
            ran_at.append(time.monotonic())
            return {"role": "assistant", "content": "done"}

        with patch.dict("os.environ", {"PRAXIS2_WAKE_HIGH_DELAY_S": ".18"}):
            engine = self.harness(answer)
        agent = engine.agents["/"]
        with engine.changed:
            engine.user_input("/", "First.")
            first_deadline = agent.wake_at
            self.assertEqual(engine.status(agent), "run")
            self.assertFalse(agent.active)
            time.sleep(.035)
            engine.receive(agent, "Last event in the same batch.", "high", "harness")
            final_deadline = agent.wake_at
            self.assertGreater(final_deadline, first_deadline)
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertGreaterEqual(ran_at[0], final_deadline)
        self.assertEqual(len(engine.model.messages), 1)
        self.assertIn({"role": "user", "content": "Last event in the same batch."}, engine.model.messages[0])
        self.assertEqual(engine.status(agent), "done")

    def test_restart_grace_uses_the_last_important_event(self):
        now = datetime.now(UTC)
        with patch.dict("os.environ", {"PRAXIS2_WAKE_HIGH_DELAY_S": "30"}):
            previous = self.harness(hold=True)
            with previous.changed:
                root = previous.agents["/"]
                previous.append(root, [row("_meta", "", kind="usage", usage={"input_through": len(root.rows)})])
                for age, priority, content in ((20, "high", "First requirement."),
                                               (10, "high", "Updated requirement."),
                                               (1, "low", "Peer working memory.")):
                    previous.append(root, [row("user", content, source="fixture", priority=priority,
                                               time=(now - timedelta(seconds=age)).isoformat())])
            previous.close()

            with patch("praxis2.runtime.datetime", wraps=datetime) as clock:
                clock.now.return_value = now
                resumed = self.harness(hold=True)
            root = resumed.agents["/"]
            self.assertAlmostEqual(root.wake_at - time.monotonic(), 20, delta=1)
            self.assertEqual([m["content"] for m in resumed.messages(root)[-3:]],
                             ["First requirement.", "Updated requirement.", "Peer working memory."])

    def test_wait_counts_managed_processes_and_grace_at_any_depth(self):
        engine = self.harness({"role": "assistant", "content": "project ready"},
                              {"role": "assistant", "content": "worker ready"})
        root = engine.agents["/"]
        (root.directory / "project" / "work").mkdir(parents=True)
        engine.compact(root, "Project work.", engine.snapshot(root))
        engine.ring(root, "/project")
        project = engine.agents["/project"]
        self.wait_for(lambda: any(r.get("content") == "project ready" for r in project.rows))
        with engine.changed:
            engine.compact(project, "Nested work.", engine.snapshot(project))
            engine.ring(project, "/project/work")
            worker = engine.agents["/project/work"]
            self.assertEqual(engine.status(worker), "run")
            self.assertEqual(engine.status(project), "wait")
            self.assertEqual(engine.status(root), "wait")
            overview = engine.workspace_overview(engine.overview(previews=False))
            waits = {entry["path"]: entry["waiting_for"] for entry in overview["agents"]}
            self.assertEqual(waits["."], [{"kind": "agent", "path": "project"}])
            self.assertEqual(waits["project"], [{"kind": "agent", "path": "project/work"}])
            self.assertEqual(waits["project/work"], [])
        self.wait_for(lambda: engine.status(worker) == "done")
        with engine.changed:
            engine.processes.running[123] = {"agent": worker.path, "started_at": "2026-11-19T00:00:00+00:00",
                                             "pid": 123, "name": "verification"}
            self.assertEqual([engine.status(member) for member in (root, project, worker)],
                             ["wait", "wait", "wait"])
            tools = WorkspaceTools(engine, project)
            self.assertIn("work: wait (waiting for verification (pid 123))", tools.tasks([]))
            engine.processes.running.clear()
            self.assertEqual([engine.status(member) for member in (root, project, worker)],
                             ["pause", "done", "done"])
            self.assertNotIn("pid 123", tools.tasks([]))

    def test_projection_keeps_latest_unread_summary_without_rewriting_sent_context(self):
        engine = self.harness()
        agent = engine.agents["/"]

        def summary(source, content):
            return row("user", content, kind="memory", priority="low", source=source)

        engine.append(agent, [summary("/a", "a draft"), summary("/b", "b checkpoint"),
                              summary("/a", "a decided")])
        first = engine.messages(agent)
        self.assertNotIn("a draft", [m["content"] for m in first])
        self.assertIn("a decided", [m["content"] for m in first])
        self.assertIn("b checkpoint", [m["content"] for m in first])
        used = len(agent.rows)
        engine.append(agent, [row("_meta", "", kind="usage", usage={"input_through": used}),
                              summary("/a", "a before ring"),
                              row("user", "check the assignment now", kind="ring", priority="high"),
                              summary("/a", "a later draft"), summary("/a", "a later decision")])
        second = engine.messages(agent)
        self.assertEqual(second[:len(first)], first)
        self.assertEqual([m["content"] for m in second[len(first):]],
                         ["a before ring", "check the assignment now", "a later decision"])
        self.assertIn("a draft", [r["content"] for r in agent.rows])
        self.assertIn("a later draft", [r["content"] for r in agent.rows])

    def test_workspace_read_tools_cross_agent_boundaries_but_writes_and_cwd_cannot(self):
        engine = self.harness({"role": "assistant", "content": "child ready"},
                              {"role": "assistant", "content": "grandchild ready"})
        root = engine.agents["/"]
        project = root.directory / "project"
        nested = project / "nested"
        nested.mkdir(parents=True)
        (project / "report.txt").write_text("independent check result", encoding="utf-8")
        (nested / "work.txt").write_text("grandchild working file", encoding="utf-8")
        engine.compact(root, "Project work.", engine.snapshot(root))
        engine.ring(root, "/project")
        child = engine.agents["/project"]
        self.wait_for(lambda: any(r.get("content") == "child ready" for r in child.rows))
        with engine.changed:
            engine.compact(child, "Nested work.", engine.snapshot(child))
            engine.ring(child, "/project/nested")
        tools = WorkspaceTools(engine, root)
        self.assertEqual(tools.read("project/report.txt"), "independent check result")
        self.assertEqual(tools.read("project/nested/work.txt"), "grandchild working file")
        self.assertIn("work.txt", tools.tree("project/nested", depth=1))
        nested_tools = WorkspaceTools(engine, engine.agents["/project/nested"])
        self.assertEqual(nested_tools.read("../report.txt"), "independent check result")
        self.assertIn("independent check result", nested_tools.grep("check result", ["../*.txt"]))
        outside = root.directory.parent / "outside-tree"
        outside.mkdir(exist_ok=True)
        (outside / "visible.txt").write_text("tree outside\n", encoding="utf-8")
        self.assertIn("visible.txt", tools.tree(outside.as_posix(), depth=1))
        with self.assertRaisesRegex(ToolError, "internal records"):
            tools.read("project/.praxis2/trajectory.jsonl", fingerprint=True)
        with self.assertRaisesRegex(ToolError, "project owns this path. Assign changes to that Agent with tasks"):
            tools.write("project/report.txt", [{"text": "rewrite"}], overwrite=True)
        with self.assertRaisesRegex(ToolError, "project owns this path"):
            tools.resolve("project/nested/work.txt")
        with self.assertRaisesRegex(ToolError, "project owns this path.*use read, grep, or tree directly"):
            tools.process("probe", [sys.executable, "-c", "pass"], path="project", call_id="probe")

    def test_standalone_and_delegated_agent_share_one_directory_memory(self):
        directory = Path(self.folder.name) / "project"
        directory.mkdir()
        standalone = Harness(directory, ScriptedModel([]))
        self.addCleanup(standalone.close)
        project = standalone.agents["/"]
        standalone.compact(project, "Earlier project work.", standalone.snapshot(project))
        previous = project.log_file.read_bytes()
        coordinator = Harness(self.folder.name, ScriptedModel([
            {"role": "assistant", "content": "ready", "tool_calls": [
                call("checkpoint", "compact", summary="Delegated project work."),
            ]},
            {"role": "assistant", "content": "done"},
        ]))
        self.addCleanup(coordinator.close)
        root = coordinator.agents["/"]
        coordinator.compact(root, "Work on /project.", coordinator.snapshot(root))
        coordinator.ring(root, "/project")
        standalone.close()
        child = coordinator.agents["/project"]
        self.wait_for(lambda: not child.active and child.summary == "Delegated project work.")
        first_context = coordinator.model.messages[0][1]["content"]
        self.assertIn("Earlier project work.", first_context)
        self.assertIn("Work on /project.", first_context)
        self.assertIn(". | working memory | Earlier project work.", first_context)
        self.assertEqual(child.log_file, project.log_file)
        self.assertTrue(child.log_file.read_bytes().startswith(previous))
        coordinator.close()
        restarted = Harness(directory, ScriptedModel([]))
        self.addCleanup(restarted.close)
        resumed = restarted.agents["/"]
        self.assertEqual(resumed.summary, "Delegated project work.")
        self.assertEqual(resumed.log_file, project.log_file)
        self.assertIn("Delegated project work.", restarted.messages(resumed)[1]["content"])
        self.assertNotIn("Work on /project.", restarted.messages(resumed)[1]["content"])
        restarted.close()
        reopened = Harness(self.folder.name, ScriptedModel([]))
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.agents["/project"].summary, "Delegated project work.")

    def test_legacy_histories_require_an_explicit_offline_choice(self):
        directory = Path(self.folder.name)
        legacy = directory / ".praxis2" / "sessions" / "experiment" / "trajectory.jsonl"
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"old trajectory")
        with self.assertRaisesRegex(RuntimeError, "Adopt the current memory offline"):
            Harness(directory, ScriptedModel([]))
        self.assertFalse((directory / ".praxis2" / "trajectory.jsonl").exists())
        self.assertEqual(legacy.read_bytes(), b"old trajectory")
        legacy.rename(legacy.with_name("archived-trajectory.jsonl"))
        output = legacy.parent / "process" / "python" / "old.txt"
        output.parent.mkdir(parents=True)
        output.write_text("old output", encoding="utf-8")
        engine = self.harness()
        tools = WorkspaceTools(engine, engine.agents["/"])
        self.assertEqual(tools.read(str(output)), "old output")
        with self.assertRaisesRegex(ToolError, "internal records"):
            tools.read(str(legacy.with_name("archived-trajectory.jsonl")))

    def test_reopening_refreshes_visible_members_even_at_the_same_path(self):
        first = self.harness()
        root = first.agents["/"]
        first.compact(root, "Keep existing work.", first.snapshot(root))
        first.close()
        (root.directory / "added").mkdir()
        registry = root.directory / ".praxis2" / "children.json"
        registry.write_text('["added"]', encoding="utf-8")
        second = self.harness()
        reopened = second.agents["/"]
        self.assertTrue(any("from Agent added" in m["content"] for m in second.messages(reopened)[2:]))
        self.assertIn("Keep existing work.", second.messages(reopened)[1]["content"])

    def test_delegating_existing_project_restores_its_nested_agents(self):
        root = Path(self.folder.name).resolve()
        directory = root / "project"
        (directory / "work").mkdir(parents=True)
        standalone = Harness(directory, ScriptedModel([{"role": "assistant", "content": "worker ready"}]))
        self.addCleanup(standalone.close)
        project = standalone.agents["/"]
        standalone.compact(project, "Delegate the working subtree.", standalone.snapshot(project))
        standalone.ring(project, "/work")
        self.assertTrue(standalone.wait_for_idle(3)["idle"])
        work = standalone.agents["/work"]
        standalone.compact(work, "Retained nested result.", standalone.snapshot(work))
        standalone.close()
        controller = self.harness({"role": "assistant", "content": "project resumed"})
        controller.index_idle_memory = True
        supervisor = controller.agents["/"]
        controller.compact(supervisor, "Continue the existing project.", controller.snapshot(supervisor))
        controller.ring(supervisor, "/project")
        self.assertTrue(controller.wait_for_idle(3)["idle"])
        nested = controller.agents["/project/work"]
        self.assertEqual(nested.parent, "/project")
        self.assertEqual(nested.log_file, work.log_file)
        self.assertEqual(nested.summary, "Retained nested result.")
        request = controller.model.messages[0][1]["content"]
        self.assertIn("work | working memory | Retained nested result.", request)
        self.assertIn("Retained nested result.", request)

    def test_standalone_root_and_supervisor_resume_the_same_project_topology(self):
        controller = self.harness({"role": "assistant", "content": "project ready"},
                                  {"role": "assistant", "content": "worker ready"})
        root = controller.agents["/"]
        directory = root.directory / "project"
        (directory / "lib" / "work").mkdir(parents=True)
        (directory / "later").mkdir()
        controller.compact(root, "Root memory", controller.snapshot(root))
        controller.ring(root, "/project")
        self.assertTrue(controller.wait_for_idle(5)["idle"])
        project = controller.agents["/project"]
        controller.compact(project, "Project memory", controller.snapshot(project))
        controller.ring(project, "/project/lib/work")
        worker = controller.agents["/project/lib/work"]
        self.wait_for(lambda: worker.last_assistant and not worker.active, timeout=5)
        controller.compact(worker, "Worker memory", controller.snapshot(worker))
        controller.close()

        standalone = Harness(directory, ScriptedModel([{"role": "assistant", "content": "new worker ready"}]))
        self.addCleanup(standalone.close)
        self.assertEqual(standalone.agents["/lib/work"].summary, "Worker memory")
        self.assertEqual(standalone.agents["/lib/work"].parent, "/")
        standalone.ring(standalone.agents["/"], "/later")
        later = standalone.agents["/later"]
        self.wait_for(lambda: later.last_assistant and not later.active, timeout=5)
        standalone.close()

        recovered = self.harness()
        self.assertEqual(recovered.agents["/project/lib/work"].summary, "Worker memory")
        self.assertEqual(recovered.agents["/project/later"].parent, "/project")

    def test_offline_adoption_keeps_legacy_bytes_and_refuses_an_open_writer(self):
        root = Path(self.folder.name).resolve()
        project = root / "project"
        for path, summary in ((root, "Coordinate projects."), (project, "Saved project diagnosis.")):
            branch = path / ".praxis2" / "sessions" / "chosen"
            branch.mkdir(parents=True)
            marker = row("compact", summary, snapshot={"agents": [], "processes": []}, version=1)
            (branch / "trajectory.jsonl").write_bytes(json.dumps(marker).encode() + b"\n")
        chosen = root / ".praxis2" / "sessions" / "chosen"
        (chosen / "agents.json").write_text('{"/": null, "/project": "/"}', encoding="utf-8")
        (chosen / "processes.json").write_text("[]", encoding="utf-8")
        other = root / ".praxis2" / "sessions" / "earlier"
        other.mkdir()
        (other / "trajectory.jsonl").write_bytes(b"historical raw bytes")
        self.assertEqual(adopt(root, "chosen")["archived"], 3)
        self.assertFalse((root / ".praxis2" / "trajectory.jsonl").exists())
        self.assertFalse((root / ".praxis2" / "trajectory.jsonl").exists())
        self.assertEqual(adopt(root, "chosen", apply=True)["canonical_files"], 4)
        self.assertEqual((other / "archived-trajectory.jsonl").read_bytes(), b"historical raw bytes")
        self.assertEqual((chosen / "archived-trajectory.jsonl").read_bytes(),
                         (root / ".praxis2" / "trajectory.jsonl").read_bytes())
        self.assertEqual(adopt(root, "chosen", apply=True)["archived"], 0)
        engine = self.harness()
        self.assertEqual(engine.agents["/project"].summary, "Saved project diagnosis.")
        self.assertTrue(engine.wait_for_idle(0)["idle"])

    def test_operator_dispatch_sets_work_before_child_wakes(self):
        engine = self.harness({"role": "assistant", "content": "done"})
        parent = engine.agents["/"]
        (parent.directory / "child").mkdir()
        result = engine.operator_dispatch("/", "Child should verify the baseline.", [{"path": "/child"}])
        self.assertEqual(result[0]["status"], "scheduled")
        child = engine.agents["/child"]
        self.assertIn("Child should verify the baseline.", child.rows[0]["content"])
        self.wait_for(lambda: not child.active and any(r["role"] == "assistant" for r in child.rows))
        self.assertIsNone(parent.due)

    def test_read_accepts_a_single_span_or_multiple_ranges(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "example.txt").write_text("first\nsecond\nthird\n", encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        specs = {item["function"]["name"]: item["function"]["parameters"] for item in engine.tool_specs(root)}
        for method in ("read", "write"):
            ranges = specs[method]["properties"]["ranges"]
            self.assertIn("array", ranges["type"])
            self.assertEqual(ranges["items"]["type"], "object")
            self.assertIn("start", ranges["items"]["properties"])
            self.assertIn("end", ranges["items"]["properties"])
        self.assertEqual(tools.read("example.txt", offset=1, limit=2), "second\nthird")
        self.assertEqual(tools.read("example.txt", ranges=[{"offset": 1, "limit": 2}]), "second\nthird")
        self.assertEqual(tools.read("example.txt", start=-1, end=None), "third")
        self.assertEqual(tools.read("example.txt", start=-1, end=-1), "[empty line slice]")
        self.assertEqual(tools.read("example.txt", ranges=[{"start": 1, "end": None}, {"start": -1}]),
                         "second\nthird")
        self.assertEqual(tools.read("example.txt", ranges=[{"start": 1}], limit=2), "second\nthird")
        with patch.dict("os.environ", {"PRAXIS2_READ_DEFAULT_LIMIT": "1"}):
            self.assertEqual(tools.read("example.txt"), "first\n[truncated. Next start: 1]")
            self.assertEqual(tools.read("example.txt", limit=0), "first\nsecond\nthird")
            self.assertEqual(tools.read("example.txt", ranges=[{}]), "first\nsecond\nthird")
            self.assertTrue(tools.read("example.txt", offset=1).startswith("second\n["))
            self.assertTrue(tools.read("example.txt", ranges=[{"offset": 1}]).startswith("second\n["))

    def test_read_directory_points_to_tree(self):
        engine = self.harness()
        agent = engine.agents["/"]
        (agent.directory / "folder").mkdir()
        tools = WorkspaceTools(engine, agent)
        for fingerprint in (False, True):
            with self.assertRaisesRegex(ToolError, r'folder is a directory\. List it with tree\(path="folder"\)'):
                tools.read("folder", fingerprint=fingerprint)

    def test_read_decodes_utf16_line_slices_using_the_file_bom(self):
        engine = self.harness()
        agent = engine.agents["/"]
        tools = WorkspaceTools(engine, agent)
        file = agent.directory / "powershell.out"
        for bom, encoding in ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
            with self.subTest(encoding=encoding):
                original = bom + "第一行\r\nnext\r\n末行".encode(encoding)
                file.write_bytes(original)
                args = {"file": file.name, "line_numbers": True, "ranges": [{"start": -2}]}
                self.assertEqual(engine.invoke(agent, tools, "read", "read", args), "2 next\n3 末行")
                self.assertEqual(file.read_bytes(), original)
        file.write_bytes(b"\xff\xfeA")
        with self.assertRaisesRegex(ToolError, "invalid UTF-16 sequence"):
            tools.read(file.name)

    def test_read_can_seek_to_bounded_text_in_large_files(self):
        engine = self.harness()
        agent = engine.agents["/"]
        path = agent.directory / "large.json"
        with path.open("wb") as stream:
            stream.write(b"start")
            stream.seek(33_000_000)
            stream.write(b"end")
        tools = WorkspaceTools(engine, agent)
        with self.assertRaisesRegex(ToolError, "32 MB line reader limit"):
            tools.read("large.json")
        self.assertTrue(tools.read("large.json", byte_limit=5).endswith("\nstart"))
        self.assertTrue(tools.read("large.json", byte_offset=-3).endswith("\nend"))
        with self.assertRaisesRegex(ToolError, "line ranges"):
            tools.read("large.json", byte_offset=0, offset=0)
        with self.assertRaisesRegex(ToolError, "binary data"):
            tools.read("large.json", byte_offset=5, byte_limit=3)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        self.assertEqual(engine.invoke(agent, tools, "probe", "read", {"file": "large.json", "fingerprint": True}),
                         f"large.json (33000003 bytes, SHA-256 {digest})")
        with self.assertRaisesRegex(ToolError, "without line ranges or byte offsets"):
            tools.read("large.json", fingerprint=True, byte_limit=5)

    def test_shallow_tree_does_not_scan_nested_files(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "visible" / "nested").mkdir(parents=True)
        (root.directory / "one.txt").write_text("sample", encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        with patch.object(tools, "files", side_effect=AssertionError("shallow tree must not recurse")):
            self.assertIn("visible/", tools.tree(depth=1, include_ignored=True))

    def test_shallow_tree_labels_filtered_output(self):
        engine = self.harness()
        root = engine.agents["/"]
        output = root.directory / ".tmp"
        output.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=root.directory, check=True)
        (root.directory / ".gitignore").write_text(".tmp/\n", encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        self.assertEqual(tools.tree(".tmp", depth=1), "(empty directory)")
        (output / "evidence.json").touch()
        self.assertEqual(tools.tree(".tmp", depth=1),
                         "(no entries visible with these filters; use include_ignored=true)")
        self.assertIn("evidence.json  0 B", tools.tree(".tmp", depth=1, include_ignored=True))
        shown = tools.tree(depth=1, include_hidden=True)
        self.assertIn("./  1 files, 0 dirs (+1 filtered)", shown)
        self.assertIn("To show filtered entries, use include_ignored=true.", shown)
        self.assertNotIn(".tmp/", shown)
        self.assertNotIn("filtered", tools.tree(depth=1, include_hidden=True, include_ignored=True))

    def test_tree_batches_git_checks_without_crossing_worktrees(self):
        from praxis2.builtin_tools import ignored_paths

        engine = self.harness()
        root = engine.agents["/"]
        subprocess.run(["git", "init", "-q"], cwd=root.directory, check=True)
        (root.directory / ".gitignore").write_text("*.bin\n", encoding="utf-8")
        for name in ("first", "second", "nested"):
            directory = root.directory / name
            directory.mkdir()
            (directory / "file.bin").touch()
            (directory / "keep.txt").touch()
        subprocess.run(["git", "init", "-q"], cwd=root.directory / "nested", check=True)
        tools = WorkspaceTools(engine, root)
        with patch("praxis2.builtin_tools.ignored_paths", wraps=ignored_paths) as checks:
            shown = tools.tree(depth=2, include_hidden=True)
        self.assertEqual(checks.call_count, 3)
        self.assertNotIn("first/file.bin", shown)
        self.assertNotIn("second/file.bin", shown)
        self.assertIn("nested/file.bin", shown)

        module = root.directory / "module"
        module.mkdir()
        (module / "file.bin").touch()
        subprocess.run(["git", "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},module"],
                       cwd=root.directory, check=True)
        shown = tools.tree(depth=2, include_hidden=True)
        self.assertNotIn("second/file.bin", shown)
        self.assertIn("nested/file.bin", shown)

    def test_grep_accepts_absolute_globs_inside_agent_directory(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "engine").mkdir()
        (root.directory / "engine" / "api.rs").write_text("exported\n", encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        expected = tools.grep("exported", ["engine/**/*.rs"])
        for glob in ("engine/**/*.rs", ["engine/**/*.rs"]):
            self.assertEqual(engine.invoke(root, tools, "legacy-spelling", "grep",
                                           {"glob": glob, "pattern": "exported"}), expected)
        with self.assertRaisesRegex(ToolError, "search paths once"):
            engine.invoke(root, tools, "ambiguous", "grep", {"globs": ["engine/**/*.rs"],
                                                             "glob": "docs/*", "pattern": "exported"})
        self.assertIn("api.rs", expected)
        self.assertEqual(tools.grep("exported", [f"{root.directory.as_posix()}/engine/**/*.rs"]), expected)
        partial = tools.grep("exported", ["engine/old.rs", "engine/api.rs"], limit=1)
        self.assertIn("[Skipped missing paths: engine/old.rs]", partial)
        self.assertIn("api.rs:1:exported", partial)
        with self.assertRaisesRegex(ToolError, "No files searched.*ghost.rs"):
            tools.grep("exported", ["engine/ghost.rs"])
        outside = root.directory.parent / "outside-read.rs"
        outside.write_text("exported outside\n", encoding="utf-8")
        self.assertIn("exported outside", tools.grep("exported", [outside.as_posix()]))
        self.assertEqual(tools.read(outside.as_posix()), "exported outside")

    def test_grep_uses_workspace_directory_as_base_for_relative_globs(self):
        engine = self.harness()
        root = engine.agents["/"]
        source = root.directory / "src"
        source.mkdir()
        (source / "api.py").write_text("needle here\n", encoding="utf-8")
        (root.directory / "api.py").write_text("needle elsewhere\n", encoding="utf-8")
        tools = WorkspaceTools(engine, root)

        for glob in ("*.py", "api.py"):
            result = engine.invoke(root, tools, "scoped-search", "grep",
                                   {"path": str(source), "globs": [glob], "pattern": "needle"})
            self.assertIn("src/api.py:1:needle here", result)
            self.assertNotIn("needle elsewhere", result)
        self.assertIn("needle elsewhere", tools.grep("needle", [str(root.directory / "api.py")], path="src"))
        parameters = next(spec["function"]["parameters"] for spec in engine.tool_specs(root)
                          if spec["function"]["name"] == "grep")
        self.assertEqual(parameters["required"], ["pattern"])
        self.assertIsNone(parameters["properties"]["globs"]["default"])
        file_search = {"path": "src/api.py", "pattern": "needle"}
        direct = engine.invoke(root, tools, "file-search", "grep", file_search)
        self.assertIn("src/api.py:1:needle here", direct)
        self.assertNotIn("needle elsewhere", direct)
        for globs in (None, ["api.py"], ["*.py"], ["other.txt", "api.*"]):
            self.assertEqual(engine.invoke(root, tools, "file-search-globs", "grep", {**file_search, "globs": globs}),
                             direct)
        search = {"path": "src", "globs": ["api.py"], "pattern": "needle"}
        for field in ("globals", "globos", "globes", "globts"):
            for duplicate in (None, [], ["api.py"]):
                self.assertEqual(engine.invoke(root, tools, "redundant", "grep", {**search, field: duplicate}),
                                 direct)
            with self.assertRaisesRegex(ToolError, "Conflicting search selections"):
                engine.invoke(root, tools, "conflict", "grep", {**search, field: ["elsewhere.py"]})
        two_extras = {**search, "globos": None, "globes": ["api.py"]}
        self.assertEqual(engine.invoke(root, tools, "redundant", "grep", two_extras), direct)
        self.assertIn("globos", two_extras)
        with self.assertRaisesRegex(ToolError, 'Unknown grep field "globos"'):
            engine.invoke(root, tools, "typo-only", "grep", {**file_search, "globos": ["api.py"]})
        with self.assertRaisesRegex(ToolError, 'Unknown grep field "glob_reason"'):
            engine.invoke(root, tools, "different-field", "grep", {**search, "glob_reason": None})
        nested = source / "detail" / "extra.py"
        nested.parent.mkdir()
        nested.write_text("needle nested\n", encoding="utf-8")
        unrestricted = {"path": "src", "pattern": "needle"}
        directory_matches = engine.invoke(root, tools, "directory-search", "grep", unrestricted)
        self.assertEqual(directory_matches.splitlines(),
                         ["src/api.py:1:needle here", "src/detail/extra.py:1:needle nested"])
        self.assertEqual(engine.invoke(root, tools, "directory-search-with-empty-globs", "grep",
                                       {**unrestricted, "globs": []}), directory_matches)
        self.assertEqual(tools.grep("needle", ["**/*"], path="src"), directory_matches)
        with self.assertRaisesRegex(ToolError, "path|globs"):
            engine.invoke(root, tools, "no-selection", "grep", {"pattern": "needle"})
        with self.assertRaisesRegex(ToolError, r"Grep path does not exist: src/missing\.py\. Use tree"):
            engine.invoke(root, tools, "missing-file", "grep", {**file_search, "path": "src/missing.py"})
        self.assertEqual(tools.grep("needle", ["*.rs"], path="src/api.py"), "(no matching files)")
        self.assertEqual(tools.grep("needle", ["../api.py"], path="src/api.py"), "(no matching files)")
        outside = root.directory.parent / "outside-dir"
        outside.mkdir(exist_ok=True)
        (outside / "api.py").write_text("needle outside\n", encoding="utf-8")
        self.assertIn("needle outside", tools.grep("needle", ["*.py"], path=outside.as_posix()))
        self.assertEqual(tools.read((outside / "api.py").as_posix()), "needle outside")

    def test_grep_bounded_preview_keeps_glob_order_and_sorts_each_glob(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        a, b, c = (root.directory / f"{name}.txt" for name in "abc")
        for file in (a, b, c):
            file.write_text(f"needle {file.stem}\n", encoding="utf-8")
        search = {"pattern": "needle", "context_before": 0, "context_after": 0, "limit": 2}
        with patch.object(tools, "_listed_files", side_effect=([c.name, b.name, a.name], [b.name, a.name, c.name])):
            glob_first = tools.grep(globs=["*.txt"], **search)
            explicit_first = tools.grep(globs=["c.txt", "*.txt"], **search)
        self.assertEqual(glob_first.splitlines()[:2], ["a.txt:1:needle a", "b.txt:1:needle b"])
        self.assertEqual(explicit_first.splitlines()[:2], ["c.txt:1:needle c", "a.txt:1:needle a"])

    def test_grep_empty_glob_explains_the_active_filters(self):
        engine = self.harness()
        root = engine.agents["/"]
        subprocess.run(["git", "init", "-q"], cwd=root.directory, check=True)
        (root.directory / ".gitignore").write_text("sessions/*\n", encoding="utf-8")
        path = root.directory / "sessions" / "earlier" / "asked.md"
        path.parent.mkdir(parents=True)
        path.write_text("The actual question.\n", encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        globs = ["sessions/**/asked.md"]
        filtered = tools.grep("question", globs, include_ignored=False, include_hidden=True)
        self.assertIn("(no matching files)", filtered)
        self.assertIn("include_ignored=true", filtered)
        self.assertNotIn("include_hidden=true", filtered)
        unfiltered = tools.grep("question", globs, include_ignored=True, include_hidden=True)
        self.assertEqual(unfiltered, "sessions/earlier/asked.md:1:The actual question.")
        directory_search = {"path": "sessions", "include_hidden": True}
        self.assertEqual(tools.grep("question", **directory_search), filtered)
        self.assertEqual(tools.grep("question", include_ignored=True, **directory_search), unfiltered)
        self.assertIn("The actual question.", tools.read(path.relative_to(root.directory).as_posix()))

    def test_grep_sees_delegated_files_but_mutation_globs_still_prune_them(self):
        engine = self.harness({"role": "assistant", "content": "done"})
        root = engine.agents["/"]
        delegated = root.directory / "projects" / "child"
        delegated.mkdir(parents=True)
        (delegated / "nested").mkdir()
        (delegated / "nested" / "private.md").write_text("needle", encoding="utf-8")
        (root.directory / "projects" / "public.md").write_text("needle", encoding="utf-8")
        engine.compact(root, "Assign the child project.", engine.snapshot(root))
        engine.ring(root, "/projects/child")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        tools = WorkspaceTools(engine, root)
        result = tools.grep("needle", ["**/*.md"], include_ignored=True)
        self.assertIn("public.md", result)
        self.assertIn("private.md", result)
        with patch.object(engine, "check_path", wraps=engine.check_path) as checked:
            files = tools.select(["**/*.md"], include_hidden=False, include_ignored=True)
        self.assertIn(root.directory / "projects" / "public.md", files)
        self.assertNotIn(delegated / "nested" / "private.md", files)
        self.assertFalse(any(args.args[1].is_relative_to(delegated) for args in checked.call_args_list))

    def test_grep_reuses_listing_for_globs_with_the_same_directory(self):
        engine = self.harness()
        root = engine.agents["/"]
        directory = root.directory / "docs"
        directory.mkdir()
        for name in ("first.md", "second.txt", "third.md", ".hidden.md"):
            (directory / name).write_text("needle\n", encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        with patch.object(tools, "_listed_files", wraps=tools._listed_files) as scans:
            result = tools.grep("needle", ["docs/f*.md", "docs/second.txt", "docs/t*.md", "docs/*.md"])
        self.assertEqual(scans.call_count, 1)
        self.assertIn("first.md", result)
        self.assertIn("second.txt", result)
        self.assertIn("third.md", result)
        self.assertEqual(result.count("first.md"), 1)
        self.assertNotIn(".hidden.md", result)

    def test_grep_preview_keeps_the_full_search_prefix_with_multiline_context(self):
        engine = self.harness()
        root = engine.agents["/"]
        path = root.directory / "many.txt"
        path.write_text("\n".join(f"before {i}\nhit {i}\nvalue {i}\nafter {i}" for i in range(30)), encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        options = {"context_before": 1, "context_after": 1}
        pattern = r"hit \d+\r?\nvalue \d+"
        full = tools.grep(pattern, ["many.txt"], limit=0, **options).splitlines()
        preview = tools.grep(pattern, ["many.txt"], limit=7, **options).splitlines()
        lean = tools.grep(pattern, ["many.txt"], limit=7).splitlines()
        self.assertGreater(len(full), 30)
        self.assertEqual(preview[:-1], full[:7])
        self.assertIn("Results limited to 7 lines", preview[-1])
        self.assertEqual(lean[:2], ["many.txt:2:hit 0", "many.txt:3:value 0"])
        self.assertEqual(lean[6], "many.txt:14:hit 3")
        self.assertIn("Results limited to 7 lines", lean[-1])

    def test_grep_retains_matches_when_ripgrep_cannot_read_another_file(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        for name in ("notes.txt", "unreadable.txt"):
            (root.directory / name).touch()
        failure = b"rg: unreadable.txt: Permission denied (os error 13)\n"
        reply = subprocess.CompletedProcess([], 2, b"notes.txt:1:match\n", failure)
        with patch("praxis2.builtin_tools.subprocess.run", return_value=reply):
            result = tools.grep("match", ["notes.txt", "unreadable.txt"])
        self.assertIn("[Search incomplete:", result)
        self.assertIn("Permission denied", result)
        self.assertIn("notes.txt:1:match", result)

    def test_grep_checks_for_extra_results_after_a_full_batch(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        for index in range(20):
            (root.directory / f"{index:02d}.txt").write_text("hit\n", encoding="utf-8")
        last = root.directory / "20.txt"
        last.write_text("unrelated\n", encoding="utf-8")
        options = {"globs": ["*.txt"], "limit": 20, "context_before": 0, "context_after": 0}
        complete = tools.grep("hit", **options)
        self.assertEqual(len(complete.splitlines()), 20)
        last.write_text("hit\n", encoding="utf-8")
        preview = tools.grep("hit", **options)
        self.assertEqual(preview.splitlines()[:20], complete.splitlines())
        self.assertIn("Results limited to 20 lines", preview)

    def test_grep_checks_only_the_bounded_file_preview(self):
        engine = self.harness()
        agent = engine.agents["/"]
        tools = WorkspaceTools(engine, agent)
        for index in range(20):
            (agent.directory / f"{index:02d}.txt").write_text("hit\n", encoding="utf-8")
        check_path = engine.check_path

        def check(agent, path, **kwargs):
            if path.name == "00.txt":
                raise ToolError("Not readable in the workspace.")
            return check_path(agent, path, **kwargs)

        with patch.dict(os.environ, {"PRAXIS2_GREP_MAX_FILES": "3"}):
            with patch.object(engine, "check_path", side_effect=check) as checked:
                result = tools.grep("hit", ["*.txt", "0*.txt"], context_before=0, context_after=0)
        checked_files = [call.args[1].name for call in checked.call_args_list if call.args[1].suffix == ".txt"]
        self.assertEqual(checked_files, ["00.txt", "01.txt", "02.txt", "03.txt", "04.txt"])
        self.assertEqual(result.splitlines()[:3], ["01.txt:1:hit", "02.txt:1:hit", "03.txt:1:hit"])
        self.assertIn("at most 3 files", result)

    def test_delete_protects_a_live_process_directory_until_exit(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        directory = root.directory / "review"
        directory.mkdir()
        release = directory / "release"
        self.addCleanup(lambda: release.touch() if directory.exists() else None)
        command = ("from pathlib import Path\nimport time\n"
                   "deadline = time.monotonic() + 10\n"
                   "while not Path('release').exists() and time.monotonic() < deadline: time.sleep(.05)")
        tools.process("review", argv=[sys.executable, "-c", command], path="review", call_id="start")
        with self.assertRaisesRegex(ToolError, 'Cannot delete .*process "review" still uses it'):
            tools.delete(["review"], recursive=True)
        self.assertTrue(directory.is_dir())
        release.touch()
        self.wait_for(lambda: not engine.processes.running)
        self.assertIn("deleted review", tools.delete(["review"], recursive=True))

    def test_mutation_globs_only_cross_directory_boundaries_with_double_star(self):
        engine = self.harness(hold=True)
        agent = engine.agents["/"]
        tools = WorkspaceTools(engine, agent)
        root_file = agent.directory / "one.json"
        direct = agent.directory / "configs" / "two.json"
        nested = agent.directory / "configs" / "nested" / "three.json"
        nested.parent.mkdir(parents=True)
        for path in (direct, nested):
            path.write_text("fixture", encoding="utf-8")

        self.assertEqual(tools.delete(["*.json"]), "(no matches)")
        root_file.write_text("fixture", encoding="utf-8")
        self.assertEqual(tools.delete(["*.json"]), "deleted one.json")
        self.assertFalse(root_file.exists())
        self.assertTrue(direct.exists())
        self.assertTrue(nested.exists())
        self.assertEqual(tools.delete(["configs/*.json"]), "deleted configs/two.json")
        self.assertTrue(nested.exists())
        direct.write_text("fixture", encoding="utf-8")
        self.assertEqual(set(tools.delete(["configs/**/*.json"]).splitlines()),
                         {"deleted configs/two.json", "deleted configs/nested/three.json"})
        self.assertFalse(direct.exists())
        self.assertFalse(nested.exists())

    def test_recursive_delete_uses_one_exact_target(self):
        engine = self.harness()
        agent = engine.agents["/"]
        shared = agent.directory / ".venv"
        temporary = agent.directory / "worktree" / ".venv"
        for dependency_dir in (shared, temporary):
            dependency_dir.mkdir(parents=True)
            (dependency_dir / "installed.txt").write_text("installed", encoding="utf-8")
        tools = WorkspaceTools(engine, agent)
        with self.assertRaisesRegex(ToolError, "one exact target"):
            tools.delete([".venv", "worktree/.venv"], recursive=True)
        self.assertTrue((shared / "installed.txt").exists())
        with self.assertRaisesRegex(ToolError, "include_hidden=true"):
            tools.delete([str(temporary)], recursive=True)
        self.assertIn("deleted", tools.delete(["worktree/.venv"], recursive=True, include_hidden=True))
        self.assertFalse(temporary.exists())
        self.assertTrue((shared / "installed.txt").exists())

    def test_directory_copy_omits_ignored_artifacts_unless_requested(self):
        engine = self.harness(hold=True)
        agent = engine.agents["/"]
        tools = WorkspaceTools(engine, agent)
        subprocess.run(["git", "init", "-q"], cwd=agent.directory, check=True)
        source = agent.directory / "source"
        source.mkdir()
        (source / ".gitignore").write_text(".tmp/\n*.trace\ncache/\n", encoding="utf-8")
        (source / "entry.txt").touch()
        (source / "build.trace").touch()
        (source / "assets/cache").mkdir(parents=True)
        (source / "assets/cache/large.bin").touch()
        (source / "assets/visible.txt").touch()
        (source / ".tmp").mkdir()
        (source / ".tmp" / "result.txt").touch()
        subprocess.run(["git", "add", "-f", "source/.tmp/result.txt"], cwd=agent.directory, check=True)
        (source / ".tmp" / "scratch.txt").touch()
        receipt = tools.copy(["source"], "review")
        self.assertIn("copied source", receipt)
        self.assertRegex(receipt, r"skipped [1-9][0-9]* Git-ignored paths")
        review = agent.directory / "review"
        self.assertTrue((review / "entry.txt").is_file())
        self.assertTrue((review / ".gitignore").is_file())
        self.assertTrue((review / ".tmp/result.txt").is_file())
        self.assertFalse((review / ".tmp/scratch.txt").exists())
        self.assertFalse((review / "build.trace").exists())
        self.assertTrue((review / "assets/visible.txt").is_file())
        self.assertFalse((review / "assets/cache").exists())
        self.assertIn("copied source", tools.copy(["source"], "full", include_ignored=True))
        self.assertTrue((agent.directory / "full" / ".tmp/scratch.txt").is_file())

        (agent.directory / ".gitignore").write_text(".scratch/\n", encoding="utf-8")
        archive = agent.directory / ".scratch" / "archive"
        archive.mkdir(parents=True)
        for name in ("evidence.bundle", "checksums.txt", "restore.txt"):
            (archive / name).touch()
        receipt = tools.copy([".scratch/archive"], "empty-review")
        self.assertIn("skipped 3 Git-ignored paths", receipt)
        self.assertEqual(list((agent.directory / "empty-review").iterdir()), [])

    def test_exact_copy_can_read_a_child_artifact_without_owning_the_child(self):
        engine = self.harness(hold=True)
        agent = engine.agents["/"]
        child = agent.directory / "child"
        child.mkdir()
        (child / "image.png").write_bytes(b"artifact")
        engine.operator_dispatch("/", "Prepare an independent artifact.", [{"path": "/child"}])
        tools = WorkspaceTools(engine, agent)

        self.assertIn("copied child/image.png", tools.copy(["child/image.png"], "review/A.png"))
        self.assertEqual((agent.directory / "review/A.png").read_bytes(), b"artifact")
        self.assertTrue((child / "image.png").is_file())
        with self.assertRaisesRegex(ToolError, "owns this path"):
            tools.move(["child/image.png"], "review/moved.png")
        with self.assertRaisesRegex(ToolError, "owns this path"):
            tools.copy(["review/A.png"], "child/replacement.png")
        (child / ".praxis2" / "private.txt").touch()
        with self.assertRaisesRegex(ToolError, "internal records"):
            tools.copy(["child/.praxis2/private.txt"], "review/private.txt")

    def test_delete_preflights_hidden_and_ignored_descendants(self):
        engine = self.harness()
        agent = engine.agents["/"]
        metadata = agent.directory / ".git"
        (metadata / "objects").mkdir(parents=True)
        (metadata / "refs").mkdir()
        (metadata / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (agent.directory / ".gitignore").write_text("scratch/cache/\n", encoding="utf-8")
        directory = agent.directory / "scratch"
        cached = directory / "cache"
        cached.mkdir(parents=True)
        (directory / "visible.txt").touch()
        (directory / ".hidden").touch()
        tools = WorkspaceTools(engine, agent)
        with self.assertRaisesRegex(ToolError, "include_hidden=true"):
            tools.delete([str(directory)], recursive=True)
        with self.assertRaisesRegex(ToolError, "include_ignored=true"):
            tools.delete([str(directory)], recursive=True, include_hidden=True)
        with self.assertRaisesRegex(ToolError, "include_ignored=true"):
            tools.delete(["scratch/visible.txt", "scratch/cache"], include_hidden=True)
        self.assertTrue((directory / "visible.txt").exists())
        self.assertTrue((directory / ".hidden").exists())
        self.assertTrue(cached.is_dir())
        self.assertIn("error:", tools.delete(["scratch"], include_hidden=True))
        self.assertEqual(tools.delete(["scratch/cache"], include_ignored=True), "deleted scratch/cache")
        self.assertEqual(tools.delete([str(directory)], recursive=True, include_hidden=True), "deleted scratch")

    def test_grep_can_show_a_match_beyond_the_default_line_preview(self):
        engine = self.harness()
        root = engine.agents["/"]
        (root.directory / "generated.html").write_text("x" * 800 + "visibleSelector\n", encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        default = tools.grep("visibleSelector", ["generated.html"])
        self.assertNotIn("visibleSelector", default)
        self.assertIn("max_columns", default)
        expanded = tools.grep("visibleSelector", ["generated.html"], max_columns=1000)
        self.assertIn("visibleSelector", expanded)
        with self.assertRaisesRegex(ToolError, "between 1 and 2000"):
            tools.grep("visibleSelector", ["generated.html"], max_columns=2001)

    def test_literal_edit_matches_copied_lines_and_inserts_verbatim(self):
        schema = declare_function(WorkspaceTools.edit)["function"]["parameters"]
        self.assertEqual(schema["properties"]["replacements"]["items"]["properties"]["literal"]["type"], "boolean")
        engine = self.harness()
        root = engine.agents["/"]
        path = root.directory / "example.txt"
        path.write_bytes(b"first\r\n[a]+\r\nsecond\r\nlast\r\n")
        tools = WorkspaceTools(engine, root)
        pattern = "\n".join(tools.read("example.txt", offset=1, limit=2).splitlines()[:2])
        result = tools.edit("example.txt", [{
            "pattern": pattern,
            "replacement": "\\1.\\new",
            "literal": True,
        }])
        self.assertIn("original lines: 2", result)
        self.assertEqual(path.read_bytes(), b"first\r\n\\1.\\new\r\nlast\r\n")

    @unittest.skipUnless(os.name == "posix", "requires POSIX path handling")
    def test_drive_absolute_file_paths_are_translated_before_workspace_checks(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        windows_path = r"D:\vibe\notes\report.md"
        destination = root.directory / "report.md"
        with patch("praxis2.builtin_tools.shutil.which", return_value=None):
            with self.assertRaisesRegex(ToolError, "Use a POSIX path"):
                tools.write(windows_path, text="wrong")
        self.assertFalse((root.directory / windows_path).exists())

        with patch("praxis2.builtin_tools.shutil.which", return_value="/usr/bin/wslpath"), \
             patch("praxis2.builtin_tools.command", return_value=str(destination) + "\n") as convert:
            tools.write(windows_path, text="review")
            self.assertEqual(tools.read(windows_path), "review")
            convert.assert_called_with(["/usr/bin/wslpath", "-u", windows_path], root.directory, timeout=5)
            convert.return_value = str(root.directory.parent / "outside.md") + "\n"
            with self.assertRaisesRegex(ToolError, "outside the Agent"):
                tools.write(windows_path, text="outside")
        self.assertEqual(destination.read_text(), "review")
        self.assertFalse((root.directory / windows_path).exists())

    @unittest.skipUnless(os.name == "nt", "requires Windows path handling")
    def test_wsl_mounted_drive_paths_are_translated_before_workspace_checks(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        drive = root.directory.drive
        self.assertRegex(drive, r"^[A-Za-z]:$")
        wsl_root = "/mnt/" + root.directory.as_posix().replace(":", "", 1)
        tools.write(wsl_root + "/report.md", text="review")
        self.assertEqual(tools.read(wsl_root + "/report.md"), "review")
        self.assertEqual(tools.resolve(wsl_root, existing=True), root.directory)
        with self.assertRaisesRegex(ToolError, "internal records"):
            tools.read(wsl_root + "/.praxis2/.gitignore")
        with self.assertRaisesRegex(ToolError, "outside the Agent"):
            tools.write(wsl_root + "/../outside.md", text="outside")

    def test_file_tool_rejects_serialized_parameter_instead_of_creating_a_directory(self):
        engine = self.harness()
        root = engine.agents["/"]
        workspace = WorkspaceTools(engine, root)
        malformed = 'file" string="true">.scratch/3264/manifest-keys-control.py'
        for path in (malformed, '<parameter name="' + malformed):
            with self.assertRaisesRegex(ToolError, "path starts with a tool parameter marker"):
                engine.invoke(root, workspace, "malformed", "write", {"file": path, "text": "fixture"})
            self.assertFalse((root.directory / path.split("/")[0]).exists())
        result = engine.invoke(root, workspace, "corrected", "write",
                               {"file": ".scratch/3264/manifest-keys-control.py", "text": "fixture"})
        self.assertIn("wrote .scratch/3264/manifest-keys-control.py", result)

    def test_write_conflict_leaves_existing_file_untouched(self):
        engine = self.harness()
        root = engine.agents["/"]
        path = root.directory / "existing.txt"
        original = b"long prior content\n" * 1000
        path.write_bytes(original)
        with self.assertRaisesRegex(ToolError, "retry the same write with overwrite=true") as failure:
            WorkspaceTools(engine, root).write("existing.txt", [{"text": "new"}])
        self.assertIn("use append without ranges or overwrite", str(failure.exception))
        self.assertNotIn("long prior content", str(failure.exception))
        self.assertEqual(path.read_bytes(), original)

    def test_write_append_preserves_original_bytes_and_rejects_replacement_options(self):
        engine = self.harness()
        root = engine.agents["/"]
        path = root.directory / "report.md"
        original = b"previous acceptance evidence\r\n"
        path.write_bytes(original)
        tools = WorkspaceTools(engine, root)
        addition = "\n后续结论\n"
        advertised = next(tool["function"] for tool in engine.tool_specs(root) if tool["function"]["name"] == "write")
        self.assertIn("append", advertised["parameters"]["properties"])
        receipt = engine.invoke(root, tools, "add", "write", {"file": "report.md", "append": addition})
        self.assertIn("appended", receipt)
        self.assertNotIn("no line breaks", receipt)
        expected = original + addition.encode("utf-8")
        self.assertEqual(path.read_bytes(), expected)
        for options in ({"overwrite": True}, {"ranges": [{"text": "replace"}]}):
            with self.assertRaisesRegex(ToolError, "without ranges or overwrite"):
                tools.write("report.md", append="another", **options)
        self.assertEqual(path.read_bytes(), expected)
        literal = r"\nFollow-up evidence\n"
        receipt = engine.invoke(root, tools, "literal", "write", {"file": "report.md", "append": literal})
        self.assertIn("literal backslash-n and contained no line breaks", receipt)
        self.assertEqual(path.read_bytes(), expected + literal.encode("utf-8"))

    def test_text_tools_keep_existing_bom_and_encoding(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        for encoding, bom in (("utf-8", BOM_UTF8), ("utf-16-le", BOM_UTF16_LE), ("utf-16-be", BOM_UTF16_BE)):
            with self.subTest(encoding=encoding):
                path = root.directory / (encoding + ".txt")
                path.write_bytes(bom + "第一行\r\n旧结论\r\n".encode(encoding))
                self.assertEqual(tools.read(path.name), "第一行\n旧结论")
                tools.write(path.name, append="新证据\r\n")
                self.assertEqual(path.read_bytes(), bom + "第一行\r\n旧结论\r\n新证据\r\n".encode(encoding))
                tools.edit(path.name, [{"pattern": "^第一行", "replacement": "抬头"}])
                tools.write(path.name, ranges=[{"start": 1, "end": 2, "text": "更新结论\r\n"}], overwrite=True)
                self.assertEqual(path.read_bytes(), bom + "抬头\r\n更新结论\r\n新证据\r\n".encode(encoding))
                tools.write(path.name, text="重新整理\r\n", overwrite=True)
                self.assertEqual(path.read_bytes(), bom + "重新整理\r\n".encode(encoding))

    def test_text_append_rejects_non_text_without_changing_original_bytes(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        path = root.directory / "broken.txt"
        for data in (b"prefix\x00suffix", b"invalid \xff text", BOM_UTF16_LE + b"\x00"):
            path.write_bytes(data)
            with self.assertRaisesRegex(ToolError, "File unchanged"):
                tools.write(path.name, append="should not be written")
            self.assertEqual(path.read_bytes(), data)

    def test_write_uses_python_line_slice_bounds(self):
        engine = self.harness()
        root = engine.agents["/"]
        path = root.directory / "report.txt"
        path.write_bytes(b"one\r\ntwo\r\nlast\r\n")
        tools = WorkspaceTools(engine, root)
        specification = next(tool["function"] for tool in engine.tool_specs(root) if tool["function"]["name"] == "write")
        overwrite = specification["parameters"]["properties"]["overwrite"]
        self.assertFalse(overwrite["default"])
        self.assertIn("including edits to a single line", overwrite["description"])
        edit = {"file": "report.txt", "ranges": [{"start": 1, "end": 2, "text": "second\r\n"}]}
        with self.assertRaisesRegex(ToolError, "Keep the same ranges"):
            engine.invoke(root, tools, "edit-line", "write", edit)
        self.assertEqual(path.read_bytes(), b"one\r\ntwo\r\nlast\r\n")
        engine.invoke(root, tools, "retry-line", "write", {**edit, "overwrite": True})
        self.assertEqual(path.read_bytes(), b"one\r\nsecond\r\nlast\r\n")
        tools.write("report.txt", [{"start": -1, "end": -1, "text": "inserted\r\n"}], overwrite=True)
        self.assertEqual(path.read_bytes(), b"one\r\nsecond\r\ninserted\r\nlast\r\n")
        receipt = tools.write("report.txt", [{"start": -1, "end": None, "text": "replacement\r\n"}], overwrite=True)
        self.assertIn("original zero-based ranges [3:4]", receipt)
        self.assertEqual(path.read_bytes(), b"one\r\nsecond\r\ninserted\r\nreplacement\r\n")
        for bounds in ({}, {"start": None, "end": None}, {"start": 0, "end": None}):
            tools.write("report.txt", [{**bounds, "text": "first\r\nlast\r\n"}], overwrite=True)
            self.assertEqual(path.read_bytes(), b"first\r\nlast\r\n")
        receipt = tools.write("report.txt", [{"start": 99, "end": -99, "text": "clipped\r\n"}], overwrite=True)
        self.assertIn("original zero-based ranges [2:2]", receipt)
        self.assertEqual(path.read_bytes(), b"first\r\nlast\r\nclipped\r\n")

    def test_write_expected_text_rejects_stale_bounds_atomically(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        path = root.directory / "report.txt"
        original = b"first\r\ninserted\r\nsecond\r\n"
        path.write_bytes(original)
        ranges = [{"start": 0, "end": 1, "expected": "first\n", "text": "updated\r\n"},
                  {"start": 1, "end": 2, "expected": "second\n", "text": ""}]
        args = {"file": "report.txt", "ranges": ranges, "overwrite": True}
        with self.assertRaisesRegex(ToolError, "range #2 does not match expected text"):
            engine.invoke(root, tools, "stale-bounds", "write", args)
        self.assertEqual(path.read_bytes(), original)
        ranges[1].update(start=2, end=3)
        engine.invoke(root, tools, "fresh-bounds", "write", args)
        self.assertEqual(path.read_bytes(), b"updated\r\ninserted\r\n")

    def test_write_whole_file_text_preserves_overwrite_and_parameter_checks(self):
        engine = self.harness()
        root = engine.agents["/"]
        tools = WorkspaceTools(engine, root)
        path = root.directory / "result.txt"
        engine.invoke(root, tools, "create", "write", {"file": "result.txt", "text": "First\r\n"})
        self.assertEqual(path.read_bytes(), b"First\r\n")
        with self.assertRaisesRegex(ToolError, "file exists"):
            tools.write("result.txt", text="Unauthorized replacement.")
        for conflict in ({"append": "End"}, {"ranges": [{"text": "Other"}]}):
            with self.assertRaisesRegex(ToolError, "without ranges or append"):
                tools.write("result.txt", text="Conflicting input.", overwrite=True, **conflict)
        self.assertEqual(path.read_bytes(), b"First\r\n")
        tools.write("result.txt", text="", overwrite=True)
        self.assertEqual(path.read_bytes(), b"")

    def test_deepseek_read_rejects_overheight_png_without_attaching_it(self):
        engine = self.harness()
        engine.model.official = True
        root = engine.agents["/"]
        path = root.directory / "full-page.png"
        header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
        path.write_bytes(header + (1425).to_bytes(4, "big") + (9117).to_bytes(4, "big"))
        with self.assertRaisesRegex(ToolError, "1425×9117px.*viewport screenshot"):
            WorkspaceTools(engine, root).read("full-page.png")

    def test_corrupt_image_is_rejected_and_old_receipt_does_not_block_the_model(self):
        from PIL import Image  # pyright: ignore[reportMissingImports]

        engine = self.harness({"role": "assistant", "content": "Continued."})
        root = engine.agents["/"]
        buffer = BytesIO()
        Image.new("RGB", (20, 20), "red").save(buffer, format="PNG")
        complete = buffer.getvalue()
        incomplete = complete[:len(complete) // 2]
        (root.directory / "broken.png").write_bytes(incomplete)
        (root.directory / "good.png").write_bytes(complete)
        tools = WorkspaceTools(engine, root)
        with self.assertRaisesRegex(ToolError, "Unable to decode the image"):
            tools.read("broken.png")
        good = tools.read("good.png").image
        bad = "data:image/png;base64," + base64.b64encode(incomplete).decode("ascii")
        safe_part = {"type": "image_url", "image_url": {"url": good}}
        bad_part = {"type": "image_url", "image_url": {"url": bad}}
        original = [{"type": "text", "text": "Prior images."}, bad_part, safe_part]
        with engine.changed:
            engine.append(root, [row("user", original, kind="tool_image")])

        engine.user_input(root.path, "Continue with the valid image.")
        self.assertTrue(engine.wait_for_idle(6)["idle"])
        messages = engine.model.messages[0]
        shown = next(message["content"] for message in messages if isinstance(message["content"], list))
        self.assertEqual(shown[0], original[0])
        self.assertIn("Saved image omitted", shown[1]["text"])
        self.assertEqual(shown[2], safe_part)
        self.assertEqual([part["image_url"]["url"] for part in shown if part["type"] == "image_url"], [good])
        self.assertEqual(next(entry["content"] for entry in root.rows if entry.get("kind") == "tool_image"), original)

    def test_image_read_identifies_the_bytes_attached_before_overwrite(self):
        engine = self.harness()
        root = engine.agents["/"]
        image = root.directory / "render.gif"
        old = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
        image.write_bytes(old)
        result = WorkspaceTools(engine, root).read("render.gif")
        image.write_bytes(old + b"new render")
        self.assertIn(hashlib.sha256(old).hexdigest(), result.text)
        self.assertEqual(base64.b64decode(result.image.split(",", 1)[1]), old)

    def test_read_batch_distinguishes_the_attached_image_from_metadata(self):
        from PIL import Image  # pyright: ignore[reportMissingImports]

        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [
                call("first", "read", file="first.png"), call("second", "read", file="second.png")]},
            {"role": "assistant", "content": "I received one image."},
        )
        root = engine.agents["/"]
        for name, color in (("first", "red"), ("second", "blue")):
            Image.new("RGB", (16, 16), color).save(root.directory / f"{name}.png")
        engine.user_input("/", "Observe both files.")
        self.assertTrue(engine.wait_for_idle(5)["idle"])
        record = next(entry for entry in root.rows if entry.get("kind") == "tool_image")
        self.assertEqual(record["image_read_call_id"], "first")
        self.assertEqual(len(record["content"]), 2)
        self.assertIn("read call first", record["content"][0]["text"])
        omitted = next(entry for entry in root.rows if entry.get("tool_call_id") == "second")
        self.assertTrue(omitted["content"].startswith("Image not attached. Metadata only."))
        self.assertIn("second.png", omitted["content"])
        self.assertNotIn("image_read_call_id", engine.model.messages[1][-1])

    def test_read_image_preview_preserves_the_source_and_reports_both_sizes(self):
        from PIL import Image  # pyright: ignore[reportMissingImports]

        engine = self.harness(hold=True)
        root = engine.agents["/"]
        source = root.directory / "figure.png"
        image = Image.new("RGBA", (240, 160), (255, 0, 0, 255))
        image.save(source)
        before = source.read_bytes()
        tools = WorkspaceTools(engine, root)
        receipt = engine.invoke(root, tools, "preview", "read", {"file": "figure.png", "image_preview": 120})
        self.assertIn("JPEG preview 120×80px from 240×160px", receipt.text)
        self.assertIn(hashlib.sha256(before).hexdigest(), receipt.text)
        self.assertTrue(receipt.image.startswith("data:image/jpeg;base64,"))
        with Image.open(BytesIO(base64.b64decode(receipt.image.split(",", 1)[1]))) as preview:
            self.assertEqual(preview.size, (120, 80))
        self.assertEqual(source.read_bytes(), before)
        with self.assertRaisesRegex(ToolError, "without a crop"):
            tools.read("figure.png", image_region=[0, 0, 30, 30], image_preview=120)

    def test_read_image_region_attaches_exact_scaled_pixels_with_source_fingerprint(self):
        from PIL import Image  # pyright: ignore[reportMissingImports]

        engine = self.harness(
            {"role": "assistant", "content": "", "tool_calls": [
                call("crop", "read", file="render.png", image_region=[1, 0, 2, 1, 2])]},
            {"role": "assistant", "content": "Checked the image."},
        )
        root = engine.agents["/"]
        path = root.directory / "render.png"
        with Image.new("RGBA", (4, 3), (1, 2, 3, 255)) as source:
            source.putpixel((1, 0), (13, 53, 92, 120))
            source.putpixel((2, 0), (19, 59, 99, 255))
            source.save(path)
        original = path.read_bytes()
        engine.user_input(root.path, "Inspect a local part of the render.", inspect=True)
        self.assertTrue(engine.wait_for_idle(5)["idle"])

        rows = list(root.rows)
        receipt = next(entry for entry in rows if entry.get("tool_call_id") == "crop")
        self.assertIn(hashlib.sha256(original).hexdigest(), receipt["content"])
        self.assertIn("PNG region [1, 0, 2, 1, 2]", receipt["content"])
        image_row = next(entry for entry in rows if entry.get("kind") == "tool_image")
        url = next(part["image_url"]["url"] for part in image_row["content"] if part["type"] == "image_url")
        cropped = base64.b64decode(url.split(",", 1)[1])
        self.assertIn(hashlib.sha256(cropped).hexdigest(), receipt["content"])
        with Image.open(BytesIO(cropped)) as image:
            self.assertEqual(image.size, (4, 2))
            self.assertEqual(image.getpixel((0, 1)), (13, 53, 92, 120))
            self.assertEqual(image.getpixel((3, 1)), (19, 59, 99, 255))
        self.assertEqual(path.read_bytes(), original)

        tools = WorkspaceTools(engine, root)
        for region, detail in (([True, 0, 2, 2], "expects"), ([3, 0, 2, 1], "outside"),
                               ([0, 0, 4000, 4000, 8], "output pixel limit")):
            with self.subTest(region=region), self.assertRaisesRegex(ToolError, detail):
                tools.read("render.png", image_region=region)
        with self.assertRaisesRegex(ToolError, "without fingerprinting"):
            tools.read("render.png", image_region=[0, 0, 1, 1], fingerprint=True)

    def test_explicit_relative_executable_is_resolved_from_command_cwd(self):
        engine = self.harness()
        root = engine.agents["/"]
        executable = root.directory / "child" / "venv" / "python.exe"
        executable.parent.mkdir(parents=True)
        executable.touch()
        tools = WorkspaceTools(engine, root)
        with patch("praxis2.processes.subprocess.Popen", side_effect=OSError("test capture")) as launch:
            with self.assertRaisesRegex(ToolError, "test capture"):
                engine.processes.start(root, "p", tools, ["venv/python.exe", "-V"], cwd="child")
        self.assertEqual(launch.call_args.args[0][-2:], [str(executable), "-V"])

    def test_git_status_excludes_delegated_path(self):
        import shutil

        if not shutil.which("git"):
            self.skipTest("Git is unavailable")
        engine = self.harness({"role": "assistant", "content": "done"})
        root = engine.agents["/"]
        subprocess.run(["git", "-c", "core.symlinks=false", "init", "-q", "--template="],
                       cwd=root.directory, check=True)
        if sys.platform == "win32":
            for probe in (root.directory / ".git").iterdir():
                if probe.is_symlink() and not probe.exists():
                    probe.unlink()
        (root.directory / "child").mkdir()
        (root.directory / "child" / "private.txt").write_text("delegated", encoding="utf-8")
        (root.directory / "document.txt").write_text("root file", encoding="utf-8")
        engine.compact(root, "/child has work.", engine.snapshot(root))
        engine.ring(root, "/child")
        tools = WorkspaceTools(engine, root)
        text = tools.git("status")
        self.assertIn("document.txt", text)
        self.assertNotIn("child", text)
        self.assertNotIn(".praxis2", text)
        (root.directory / "other.txt").write_text("other file", encoding="utf-8")
        self.assertNotIn("other.txt", tools.git("status", path="document.txt"))
        subprocess.run(["git", "add", "document.txt"], cwd=root.directory, check=True)
        stat = tools.git("diff", path="document.txt", staged=True, stat=True)
        self.assertIn("document.txt", stat)
        self.assertNotIn("+root file", stat)
        with self.assertRaisesRegex(ToolError, "Accepted options: ref, path, stat, limit"):
            tools.git("show", staged=True)
        child = engine.agents["/child"]
        self.wait_for(lambda: not child.active and any(r["role"] == "assistant" for r in child.rows))

    def test_git_timeout_suggests_narrowing_the_path(self):
        engine = self.harness()
        tools = WorkspaceTools(engine, engine.agents["/"])
        with patch("praxis2.builtin_tools.subprocess.run",
                   side_effect=subprocess.TimeoutExpired(["git", "status"], 20)):
            with self.assertRaisesRegex(ToolError, "Git status timed out.*specific file"):
                tools.git("status")
            with self.assertRaisesRegex(ToolError, "Git diff timed out.*specific file"):
                tools.git("diff")

    def test_git_explicit_path_can_review_a_child_repository(self):
        import shutil

        if not shutil.which("git"):
            self.skipTest("Git is unavailable")
        engine = self.harness()
        root = engine.agents["/"]
        directory = root.directory / "child"
        directory.mkdir()
        with engine.changed:
            engine.attach_subtrees([directory], root)
        document = directory / "result.txt"
        document.write_text("Original.\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "--template="], cwd=directory, check=True)
        subprocess.run(["git", "add", "result.txt"], cwd=directory, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "Baseline"], cwd=directory, check=True)
        document.write_text("Original.\nChanged.\n", encoding="utf-8")
        tools = WorkspaceTools(engine, root)
        status = tools.git("status", path="child")
        self.assertIn("M result.txt", status)
        self.assertNotIn(".praxis2", status)
        self.assertIn("+Changed.", tools.git("diff", path=str(document)))
        self.assertIn("Baseline", tools.git("log", path="child"))
        self.assertIn("+Original.", tools.git("show", path="child/result.txt"))
        for action in ("diff", "log", "show"):
            expected = tools.git(action, path="child/result.txt", ref="HEAD")
            self.assertEqual(tools.git(action, path="child/result.txt", commit="HEAD"), expected)
            self.assertEqual(tools.git(action, path="child/result.txt", ref="HEAD", commit="HEAD"), expected)
            with self.assertRaisesRegex(ToolError, "ref and commit select different revisions"):
                tools.git(action, path="child/result.txt", ref="HEAD", commit="HEAD~1")
        self.assertIn("Original.", tools.git("blame", path=str(document), start=1, end=1))
        subprocess.run(["git", "branch", "published"], cwd=directory, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qam", "Local change"], cwd=directory, check=True)
        self.assertIn("Local change", tools.git("log", path="child"))
        published = tools.git("log", path="child", ref="published")
        self.assertIn("Baseline", published)
        self.assertNotIn("Local change", published)
        with self.assertRaisesRegex(ToolError, "not a git repository"):
            tools.git("status", path="..")
        with self.assertRaisesRegex(ToolError, "internal records"):
            tools.git("status", path="child/.git")

    def test_tail_is_recoverable(self):
        engine = self.harness()
        root = engine.agents["/"]
        engine.append(root, [row("user", "valid")])
        with root.log_file.open("ab") as log:
            log.write(b'{"role":"user","content":')
        engine.close()
        fresh = self.harness()
        self.assertEqual(fresh.agents["/"].rows[-1]["content"], "valid")
        self.assertEqual(len(list(root.log_file.parent.glob("interrupted-tail-*.txt"))), 1)

    def test_usage_uses_real_hits_and_keeps_an_explicit_price_band(self):
        from praxis2.billing import token_cost
        from praxis2.metrics import milliseconds

        record = usage_record({"usage": {"prompt_tokens": 1000, "completion_tokens": 50,
                                         "prompt_cache_hit_tokens": 750, "prompt_cache_miss_tokens": 250}},
                              "deepseek-flash", .1, "strip", [], official=True)
        self.assertEqual(record["cache_hit_tokens"], 750)
        peak = milliseconds("2026-11-19T03:00:00+00:00")
        self.assertEqual(token_cost(record, peak, peak),
                         {"input_hit": 30_000, "input_miss": 500_000, "output": 400_000})

    def test_http_402_is_an_account_hold_only_for_official_deepseek(self):
        for official in (True, False):
            with self.subTest(official=official):
                endpoint = "https://api.deepseek.com" if official else "http://endpoint.invalid"
                body = BytesIO(b'{"error":{"message":"Insufficient Balance"}}')
                failure = HTTPError(endpoint, 402, "Payment Required", None, body)
                with patch.dict(os.environ, {"PRAXIS2_MODEL_BASE_URL": endpoint}), \
                        patch.object(Model, "key", return_value="fixture-key"), \
                        patch("praxis2.model.urlopen", side_effect=failure):
                    with self.assertRaises(ModelError) as exc:
                        Model().complete([{"role": "user", "content": "Test."}], [])
                    self.assertEqual(isinstance(exc.exception, InsufficientBalance), official)
                    self.assertIn("HTTP 402", str(exc.exception))

    def test_strip_retains_returned_thinking_for_trajectory_only(self):
        engine = self.harness({"role": "assistant", "content": "Reply.", "reasoning_content": "Private draft."})
        agent = engine.agents["/"]
        engine.user_input("/", "Ask.")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        self.assertTrue(any(entry.get("reasoning_content") == "Private draft." for entry in agent.rows))
        self.assertFalse(any("reasoning_content" in message for message in engine.messages(agent)))

        response = MagicMock()
        response.__enter__.return_value.read1.side_effect = [b"\n", json.dumps({"choices": [
            {"finish_reason": "stop", "message": {"content": "Reply.", "reasoning_content": "New draft."}}
        ]}).encode(), b""]
        with patch.dict("os.environ", {"PRAXIS2_REASONING_REPLAY": "strip"}), \
                patch.object(Model, "key", return_value="test-key"), \
                patch("praxis2.model.urlopen", return_value=response) as transport:
            answer, _ = Model().complete(
                [{"role": "assistant", "content": "Reply.", "reasoning_content": "Old draft."}], [])
        self.assertEqual(answer["reasoning_content"], "New draft.")
        self.assertNotIn(b"Old draft.", transport.call_args.args[0].data)

    def test_dashboard_epoch_sums_subtree_requests_after_the_row_agents_compact(self):
        engine = self.harness({"role": "assistant", "content": "Ready."})
        root = engine.agents["/"]
        (root.directory / "child").mkdir()
        with engine.changed:
            engine.compact(root, "Assign child.", engine.snapshot(root))
            engine.ring(root, "/child")
        self.assertTrue(engine.wait_for_idle(3)["idle"])
        child = engine.agents["/child"]
        priced = {"prompt_tokens": 100, "cache_hit_tokens": 50, "work_ms": 2000,
                  "billing_nano": {"output": 1_000_000}}
        with engine.changed:
            engine.append(child, [row("_meta", "", kind="usage", time="2001-01-01T00:00:00+00:00", usage=priced)])
            now = time.time_ns() // 1_000_000
            engine.append(child, [row("_meta", "", kind="usage", usage={**priced, "started_at_ms": now})])
            engine.append(root, [row("_meta", "", kind="usage", usage={**priced, "cache_hit_tokens": 75,
                                                                      "started_at_ms": now})])
            engine.append(child, [row("tool", "page", name="fetch", billing_nano={"fetch": 5_000_000})])
        root_state, child_state = engine.overview()["agents"]
        self.assertEqual(root_state["since_compact"]["cache_hit_tokens"], 125)
        self.assertEqual(root_state["since_compact"]["cost_nano"], 7_000_000)
        self.assertEqual(root_state["before_compact"]["cost_nano"], 1_000_000)
        self.assertEqual(root_state["before_compact"]["cache_hit_tokens"], 50)
        self.assertIsNone(child_state["since_compact"])
        self.assertGreaterEqual(root_state["timing"]["non_idle_ms"], root_state["timing"]["run_ms"])
        self.assertIsNotNone(root_state["timing"]["run_since_compact_ms"])

    def test_recorded_token_price_selects_tariff_at_provider_request_time(self):
        from praxis2.metrics import Activity, UsageIndex, milliseconds

        activity = Activity()
        for when in ("2026-11-19T03:00:00+00:00", "2026-11-19T04:00:00+00:00",
                     "2026-10-01T03:00:00+00:00"):
            activity.record("/", row("_meta", "", time=when, usage={
                "pricing_model": "flash", "cache_hit_tokens": 100,
                "cache_miss_tokens": 200, "completion_tokens": 10,
                "provider_created_ms": milliseconds(when),
            }))
        index = UsageIndex()
        index.extend(activity.samples)
        totals, _ = index.split()
        self.assertEqual(totals["priced"], 3)
        self.assertEqual(totals["cost_nano"], 968_000)

    def test_token_pricing_uses_the_shared_beijing_calendar_across_years(self):
        from praxis2.billing import token_cost
        from praxis2.metrics import milliseconds

        usage = {"pricing_model": "flash", "cache_hit_tokens": 100,
                 "cache_miss_tokens": 200, "completion_tokens": 10}
        off_peak = {"input_hit": 2_000, "input_miss": 200_000, "output": 40_000}
        peak = {part: cost * 2 for part, cost in off_peak.items()}
        for when, expected in (
            ("2026-08-16T23:59:59+08:00", None),
            ("2026-08-17T00:00:00+08:00", off_peak),
            ("2027-01-01T09:30:00+08:00", off_peak),
            ("2027-01-04T09:30:00+08:00", peak),
            ("2027-01-04T12:00:00+08:00", off_peak),
            ("2028-01-01T00:00:00+08:00", None),
        ):
            with self.subTest(when=when):
                at = milliseconds(when)
                self.assertEqual(token_cost(usage, at, at), expected)

    def test_search_and_fetch_record_only_billable_results_on_tool_rows(self):
        from io import BytesIO

        calls = [call("s", "search", query="one", limit=1),
                 call("f", "fetch", url="https://example.com/", limit=8),
                 call("missing", "fetch", url="https://example.com/missing"),
                 call("empty", "search", query="none")]
        engine = self.harness({"role": "assistant", "content": "", "tool_calls": calls},
                              {"role": "assistant", "content": "Done."})
        root = engine.agents["/"]
        web = {"search", "fetch"}
        self.assertFalse(web & {spec["function"]["name"] for spec in engine.tool_specs(root)})
        engine.model.official = True
        self.assertTrue(web <= {spec["function"]["name"] for spec in engine.tool_specs(root)})
        engine.model.key = lambda: "test-key"
        def reply(req, **kwargs):
            obj = json.loads(req.data)
            if obj.get("url") == "https://example.com/missing":
                raise HTTPError(req.full_url, 404, "Not Found", None, None)
            values = {"content": "Page text", "title": "Example"} if req.full_url.endswith("/fetch") else {
                "results": [{"title": "Example", "url": "https://example.com/"}] if obj["query"] == "one" else []}
            response = BytesIO(json.dumps(values).encode())
            response.status = 200
            return response

        with patch("praxis2.web_tools.urlopen", side_effect=reply):
            engine.user_input("/", "Look it up.")
            self.assertTrue(engine.wait_for_idle(3)["idle"])
        tool_rows = [entry for entry in engine.agents["/"].rows if entry["role"] == "tool"]
        self.assertEqual([entry.get("billing_nano") for entry in tool_rows],
                         [{"search": 5_000_000}, {"fetch": 5_000_000}, None, {"search": 0}])
        self.assertIn("HTTP 404", tool_rows[2]["content"])
        self.assertIn("search for the source title", tool_rows[2]["content"])
        self.assertNotIn("image omitted", tool_rows[0]["content"])
        self.assertEqual(engine.overview()["agents"][0]["before_compact"]["cost_nano"], 10_000_000)

    def test_restart_aggregates_history_through_decommissioned_parent(self):
        from praxis2.metrics import milliseconds

        folder = Path(self.folder.name)
        (folder / "branch" / "leaf").mkdir(parents=True)
        origin = milliseconds("2026-11-21T14:00:00.000+00:00")

        def record(engine, path, start, stop, charge):
            engine.append(engine.agents[path], [row("_meta", "", kind="usage", run_started_ms=origin + start,
                time=f"2026-11-21T14:00:00.{stop:03d}+00:00", usage={"started_at_ms": origin + start,
                    "prompt_tokens": 100, "cache_hit_tokens": 80, "billing_nano": {"output": charge}})])

        previous = Harness(folder, ScriptedModel([]), hold=True)
        try:
            with previous.changed:
                previous.dispatch_tasks(previous.agents["/"], [{"path": "branch", "task": "Branch work."}],
                                        compact="Root memory.")
                branch = previous.agents["/branch"]
                previous.dispatch_tasks(branch, [{"path": "leaf", "task": "Leaf work."}], compact="Branch memory.")
                previous.work.states[branch.path].retired = True
                previous.work.save((branch.path,))
                record(previous, branch.path, 100, 150, 120)
                record(previous, "/branch/leaf", 140, 190, 280)
        finally:
            previous.close()

        engine = Harness(folder, ScriptedModel([]), hold=True)
        self.addCleanup(engine.close)
        root, branch, leaf = (engine.agents[path] for path in ("/", "/branch", "/branch/leaf"))
        before, after = root.usage_index.split(origin + 140)
        self.assertEqual((before["cost_nano"], after["cost_nano"]), (120, 280))
        self.assertEqual(branch.usage_index.split()[0]["cost_nano"], 120)
        self.assertEqual(root.active_index.split(origin + 200)[0], 90)
        self.assertEqual(branch.active_index.split(origin + 200)[0], 50)
        self.assertEqual(leaf.work_index.split(origin + 200)[0], 50)
        with engine.changed:
            record(engine, leaf.path, 80, 110, 50)
        self.assertEqual(root.usage_index.split(origin + 140)[0]["cost_nano"], 170)
        self.assertEqual(branch.usage_index.split()[0]["cost_nano"], 120)
        self.assertEqual(root.active_index.split(origin + 200)[0], 110)

    def test_usage_and_time_indexes_handle_late_results_and_overlapping_waits(self):
        from praxis2.metrics import Sample, TimeIndex, UsageIndex

        usage = UsageIndex()
        usage.extend([Sample(30, 100, 80, {"output": 300})])
        self.assertEqual(usage.split(20)[1]["cost_nano"], 300)
        usage.extend([Sample(10, None, None, {"search": 500}), Sample(20, 100, 30, {"output": 200})])
        before, after = usage.split(20)
        self.assertEqual((before["cost_nano"], after["cost_nano"]), (500, 500))
        self.assertEqual((after["prompt_tokens"], after["cache_hit_tokens"]), (200, 110))

        time_index = TimeIndex()
        time_index.add(10, 20)
        time_index.add(40, 60)
        self.assertEqual(time_index.split(70, 35), (10, 20))
        time_index.add(15, 45)
        self.assertEqual(time_index.split(80, 35, live_start=55), (25, 45))

    def test_reminder_wait_is_counted_during_work_then_recovers_once(self):
        now = int(time.time()) + 120
        start = now

        def dashboard(engine):
            agent, = engine.overview(previews=False)["agents"]
            return agent["status"], agent["timing"]["non_idle_since_compact_ms"]

        with (patch("praxis2.work.time.time", side_effect=lambda: now),
              patch("praxis2.runtime.time.time_ns", side_effect=lambda: now * 1_000_000_000),
              patch("praxis2.runtime.timestamp",
                    side_effect=lambda: datetime.fromtimestamp(now, UTC).isoformat())):
            engine = self.harness(hold=True)
            root = engine.agents["/"]
            with engine.changed:
                engine.compact(root, "Initial checkpoint.", engine.snapshot(root))
                engine.work.memory(root, "first", "Review later.", 12, 1, "")
                now = start + 3
                engine.work.memory(root, "second", "Independent reminder.", 30, 1, "")
                now = start + 7
                self.assertEqual(dashboard(engine), ("pause", 7000))
            engine.close()

            resumed = self.harness(hold=True)
            root = resumed.agents["/"]
            with resumed.changed:
                now = start + 12
                self.assertEqual(dashboard(resumed), ("pause", 12000))
                resumed.work.update_timers(root, resumed.work.states["/"], now)
                now = start + 15
                self.assertEqual(dashboard(resumed), ("pause", 15000))
                root.turn_started_ms = now * 1000
                resumed.work.memory(root, "second", "", 0, 0, "")
                self.assertTrue(any(row.get("kind") == "wait_time" for row in root.pending))
                self.assertEqual(dashboard(resumed)[1], 15000)
            resumed.close()

            recovered = self.harness(hold=True)
            now = start + 18
            with recovered.changed:
                # The expired reminder is still queued for a model turn after both timers have ended.
                self.assertEqual(dashboard(recovered), ("pause", 18000))
                entries = recovered.agents["/"].rows
                closed = [r for r in entries if r.get("kind") == "wait_time"]
                self.assertEqual(len(closed), 2)
                self.assertEqual(max(datetime.fromisoformat(r["time"]).timestamp() for r in closed), start + 15)
                recovered.work.deliver()
                self.assertEqual(sum(r.get("kind") == "wait_time" for r in entries), 2)

    def test_in_flight_child_assignment_wait_joins_parent_timeline_across_checkpoints(self):
        now = int(time.time()) + 120
        start = now

        def timings(engine):
            return {agent["path"]: (agent["status"], agent["timing"])
                    for agent in engine.overview(previews=False)["agents"]}

        with (patch("praxis2.work.time.time", side_effect=lambda: now),
              patch("praxis2.runtime.time.time_ns", side_effect=lambda: now * 1_000_000_000),
              patch("praxis2.runtime.timestamp",
                    side_effect=lambda: datetime.fromtimestamp(now, UTC).isoformat())):
            engine = self.harness(hold=True)
            root = engine.agents["/"]
            (root.directory / "child").mkdir()
            with engine.changed:
                engine.dispatch_tasks(root, [{"path": "child", "task": "Review the project."}],
                                      compact="Review plan.", structured=True)
                child = engine.agents["/child"]
                child.grace_due = child.grace_started_ms = None
                now = start + 5
                engine.compact(child, "Started the review.", engine.snapshot(child))
                now = start + 8
                mid = timings(engine)
                self.assertEqual(mid["/"][1]["non_idle_since_compact_ms"], 8000)
                self.assertEqual(mid["/child"][1]["non_idle_ms"], 5000)
                self.assertEqual(mid["/child"][1]["non_idle_since_compact_ms"], 3000)
                self.assertEqual(mid["/child"][1]["run_ms"], 0)
                now = start + 10
                engine.append(child, [row("_meta", "", kind="usage",
                                          usage={"input_through": len(child.rows), "follow": False})])
                engine.work.finish(child, "delivered", engine.work.sequence, "Reviewed.", engine.snapshot(child))
                done = timings(engine)
                self.assertEqual(done["/child"][0], "done")
                self.assertEqual(done["/child"][1]["non_idle_ms"], 10000)
                self.assertEqual(done["/"][1]["non_idle_since_compact_ms"], 10000)
            engine.close()

            now = start + 20
            reopened = self.harness(hold=True)
            after = timings(reopened)
            self.assertEqual(after["/child"], done["/child"])
            parent_state, parent_timing = after["/"]
            self.assertEqual(parent_state, "pause")
            self.assertEqual(parent_timing["run_since_compact_ms"], 0)
            self.assertEqual(parent_timing["non_idle_since_compact_ms"], 20000)

    def test_model_retries_an_incomplete_response_body(self):
        response = MagicMock()
        response.__enter__.return_value.read1.side_effect = IncompleteRead(b"")
        with patch.object(Model, "key", return_value="test-key"), \
                patch("praxis2.model.urlopen", return_value=response):
            with self.assertRaises(ModelError) as error:
                Model().complete([{"role": "user", "content": "hello"}], [])
        self.assertTrue(error.exception.retryable)
        self.assertIsNone(error.exception.usage)

    def test_model_rejects_null_envelope_and_tolerates_bad_optional_usage_fields(self):
        response = MagicMock()
        model = Model()
        request = [{"role": "user", "content": "hello"}]
        with patch.object(Model, "key", return_value="test-key"), \
                patch("praxis2.model.urlopen", return_value=response):
            response.__enter__.return_value.read1.side_effect = [b"null", b""]
            with self.assertRaisesRegex(ModelError, "Chat Completions object") as failure:
                model.complete(request, [])
            self.assertTrue(failure.exception.retryable)
            payload = {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                       "usage": {"prompt_tokens_details": [1], "completion_tokens_details": "unknown"}}
            response.__enter__.return_value.read1.side_effect = [json.dumps(payload).encode(), b""]
            reply, usage = model.complete(request, [])
            self.assertEqual(reply["content"], "ok")
            self.assertIsNone(usage["cache_hit_tokens"])
            self.assertIsNone(usage["reasoning_tokens"])

    def test_model_retries_an_unparsed_tool_protocol_reply(self):
        markup = '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="write">'
        response = MagicMock()
        model = Model()
        model.deepseek = True
        def payload(content):
            return [json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}).encode(), b""]
        with patch.object(Model, "key", return_value="test-key"), \
                patch("praxis2.model.urlopen", return_value=response):
            response.__enter__.return_value.read1.side_effect = payload(markup)
            with self.assertRaisesRegex(ModelError, "tool protocol markup") as failure:
                model.complete([{"role": "user", "content": "hello"}], [])
            self.assertTrue(failure.exception.retryable)
            self.assertEqual(failure.exception.reply["content"], markup)
            quoted = "```text\n" + markup + "\n```"
            response.__enter__.return_value.read1.side_effect = payload(quoted)
            reply, _ = model.complete([{"role": "user", "content": "hello"}], [])
            self.assertEqual(reply["content"], quoted)

    def test_model_heartbeats_do_not_extend_the_response_deadline(self):
        response = MagicMock()
        response.__enter__.return_value.read1.side_effect = [b"\n", b"\n", b"\n"]
        with patch.object(Model, "key", return_value="test-key"), \
                patch("praxis2.model.urlopen", return_value=response), \
                patch("praxis2.model.time", wraps=time) as clock:
            clock.monotonic.side_effect = [0, 120, 240, 360]
            model = Model()
            model.timeout = 300
            with self.assertRaisesRegex(ModelError, "No complete model response within 300s") as error:
                model.complete([{"role": "user", "content": "hello"}], [])
        self.assertTrue(error.exception.retryable)
        response.__exit__.assert_called_once()

    def test_model_retains_rejected_partial_reply(self):
        message = {"role": "assistant", "content": "partial text", "reasoning_content": "partial reasoning"}
        response = MagicMock()
        response.__enter__.return_value.read1.side_effect = [json.dumps({
            "choices": [{"finish_reason": "length", "message": message}]
        }).encode(), b""]
        with patch.object(Model, "key", return_value="test-key"), \
                patch("praxis2.model.urlopen", return_value=response):
            with self.assertRaises(ModelError) as error:
                Model().complete([{"role": "user", "content": "hello"}], [])
        self.assertTrue(error.exception.output_limited)
        self.assertEqual(error.exception.reply, message)
        self.assertEqual(error.exception.usage["returned_reasoning_chars"], len(message["reasoning_content"]))

    def test_usage_summary_excludes_missing_cache_and_note_measurements(self):
        engine = self.harness()
        agent = engine.agents["/"]
        with engine.changed:
            engine.append(agent, [
                row("_meta", "", usage={"prompt_tokens": 100, "cache_hit_tokens": 80,
                                       "tool_calls": 1, "assistant_text_chars": 0,
                                       "native_replay_items": 3}),
                row("_meta", "", usage={"prompt_tokens": 100, "tool_calls": 1,
                                       "native_replay_items": 0,
                                       "assistant_text_chars": 12, "compacted": True}),
                row("_meta", "", usage={"prompt_tokens": 200, "tool_calls": 1, "route_attempts": [
                    {"route": "coding", "status": 429, "error_type": "ModelError", "duration_ms": 10},
                    {"entry": "coding", "code": "provider_limit", "status": 429, "usage": {"prompt_tokens": 8}},
                    {"route": "legacy", "duration_ms": 20},
                ]}),
                row("tool", "page", name="fetch", billing_nano={"fetch": 5_000_000}),
            ])
        summary = agent.activity.diagnostics()
        self.assertEqual(summary["cache_hit_rate"], .8)
        self.assertEqual(summary["cache_hit_rate_requests"], 1)
        self.assertEqual(summary["native_replay_measured_requests"], 2)
        self.assertEqual(summary["native_replay_requests_with_items"], 1)
        self.assertEqual(summary["tool_turns_with_note_data"], 2)
        self.assertEqual(summary["tool_turns_without_public_text"], 1)
        self.assertEqual(summary["turns_with_compaction_data"], 1)
        self.assertEqual(summary["compacted_turns"], 1)
        self.assertEqual(summary["billing"]["cost_nano"], 5_000_000)
        self.assertEqual(summary["billing"]["requests"], 4)
        self.assertEqual(summary["failed_routes"], {
            "coding": {"attempts": 2, "duration_ms": 10, "unmeasured_attempts": 1, "prompt_tokens": 8,
                       "reasons": {"HTTP 429": 1, "provider_limit": 1}, "reason_duration_ms": {"HTTP 429": 10}},
            "legacy": {"attempts": 1, "duration_ms": 20, "unmeasured_attempts": 1},
        })
        engine.close()
        self.assertEqual(self.harness().agents["/"].activity.diagnostics(), summary)


    def test_billed_failed_attempt_counts_toward_paid_guard_after_replay(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        start = time.time_ns() // 1_000_000
        charge = 510_000_000
        with engine.changed:
            engine.append(root, [row("_meta", "", kind="usage", usage={
                "route": "plan", "prompt_tokens": 10, "cache_hit_tokens": 2, "started_at_ms": start,
                "route_attempts": [{"entry": "paid", "usage": {"billing_nano": {"output": charge}}}],
            })])
        engine.close()
        root = self.harness(hold=True).agents["/"]
        report = root.activity.usage_in_range([root.activity], start, start + 1)
        self.assertEqual(report["billing"]["cost_nano"], charge)
        self.assertEqual(report["model_usage"][0]["route"], "plan")
        self.assertNotIn("cost_nano", report["model_usage"][0])
        self.assertEqual(root.usage_index.spending_retry_ms(start, 3_600_000, 500_000_000),
                         start + 3_600_000)

    def test_route_wait_receipts_are_distinct_from_model_turns_after_reload(self):
        engine = self.harness()
        agent = engine.agents["/"]
        with engine.changed:
            engine.append(agent, [
                row("_meta", "", kind="usage", usage={"prompt_tokens": 100}),
                row("_meta", "route failed", kind="error", usage={
                    "route_attempts": [{"route": "coding", "status": 429}],
                }),
                row("_meta", "route waiting", kind="error", route_wait=True, paused=False),
            ])
        summary = agent.activity.diagnostics()
        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["completed_model_turns"], 1)
        self.assertEqual(summary["failed_model_turns_with_usage"], 1)
        self.assertEqual(summary["route_wait_receipts"], 1)
        self.assertEqual(summary["failed_routes"]["coding"]["reasons"], {"HTTP 429": 1})
        engine.close()
        self.assertEqual(self.harness(hold=True).agents["/"].activity.diagnostics(), summary)

    def test_harness_state_is_ignored_by_git_without_project_configuration(self):
        root = Path(self.folder.name)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        self.harness(hold=True)
        subprocess.run(["git", "check-ignore", "-q", ".praxis2/.gitignore"], cwd=root, check=True)

    def test_watch_returns_capacity_and_delivery_changes_but_ignores_normal_turns(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        cursor = engine.wait_for_changes(None, 0)["cursor"]
        with engine.changed:
            engine.append(root, [row("_meta", "", kind="usage", usage={"prompt_tokens": 5})])
        self.assertFalse(engine.wait_for_changes(cursor, 0)["changed"])
        with engine.changed:
            engine.append(root, [row("_meta", "", kind="error", model_capacity_wait=True,
                                     capacity_available_at=200)])
        waiting = engine.wait_for_changes(cursor, 0)
        self.assertEqual(waiting["projects"]["."]["available_at"], 200)
        with engine.changed:
            engine.append(root, [row("_meta", "", kind="error", model_capacity_wait=True,
                                     capacity_available_at=200)])
        self.assertFalse(engine.wait_for_changes(waiting["cursor"], 0)["changed"])
        with engine.changed:
            engine.append(root, [row("_meta", "", kind="usage", usage={"prompt_tokens": 5})])
        resumed = engine.wait_for_changes(waiting["cursor"], 0)
        self.assertIsNotNone(resumed["projects"]["."]["resumed_at_row"])
        self.assertIsNone(resumed["projects"]["."]["waiting_since_row"])
        with engine.changed:
            engine.append(root, [row("_meta", "", kind="usage", usage={"checkpoint": "capacity_compact"})])
        self.assertFalse(engine.wait_for_changes(resumed["cursor"], 0)["changed"])
        with engine.changed:
            engine.compact(root, "Recovered work.", engine.snapshot(root), checkpoint="capacity_compact")
        recovered = engine.wait_for_changes(resumed["cursor"], 0)
        self.assertEqual(recovered["projects"]["."]["capacity_checkpoint_row"], root.summary_version - 1)
        with engine.changed:
            engine.append(root, [row("compact", "Delivered", delivery=True)])
        delivered = engine.wait_for_changes(recovered["cursor"], 0)
        self.assertIsNotNone(delivered["projects"]["."]["delivery_row"])
        with engine.changed:
            engine.append(root, [row("_meta", "", kind="usage", usage={"route": "DeepSeek"})])
        fallback = engine.wait_for_changes(delivered["cursor"], 0)
        self.assertEqual(fallback["projects"]["."]["route"], "DeepSeek")
        with engine.changed:
            engine.append(root, [row("_meta", "", kind="usage", usage={"route": "DeepSeek"})])
        self.assertFalse(engine.wait_for_changes(fallback["cursor"], 0)["changed"])
        with engine.changed:
            engine.append(root, [row("_meta", "", kind="usage", usage={"route": "ChatGPT"})])
        self.assertEqual(engine.wait_for_changes(fallback["cursor"], 0)["projects"]["."]["route"], "ChatGPT")

    def test_cli_watch_keeps_its_cursor_across_a_local_restart(self):
        workspace = Path(self.folder.name).resolve()
        watcher = None
        try:
            with closing(Harness(workspace, ScriptedModel([]), hold=True)) as engine:
                cursor = engine.wait_for_changes(None, 0)["cursor"]
                entered = threading.Event()
                wait = engine.wait_for_changes

                def observe(previous, timeout, *, path=None):
                    if previous == cursor and timeout > 0:
                        entered.set()
                    return wait(previous, timeout, path=path)

                with Server(("127.0.0.1", 0), engine) as server, patch.object(engine, "wait_for_changes", observe):
                    port = server.server_port
                    serving = threading.Thread(target=server.serve_forever, daemon=True)
                    serving.start()
                    cli = [sys.executable, "-X", "utf8", "-B", "-m", "praxis2", "--port", str(port), "watch"]
                    try:
                        watcher = subprocess.Popen(cli + ["--cursor", cursor, "--follow-restarts", str(workspace)],
                                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
                        self.assertTrue(entered.wait(5))
                        request = Request(f"http://127.0.0.1:{port}/api/stop",
                                          data=json.dumps({"root": str(workspace)}).encode(),
                                          headers={"Content-Type": "application/json"})
                        with urlopen(request, timeout=3) as response:  # noqa: S310
                            self.assertEqual(json.load(response)["status"], "stopping")
                        serving.join(3)
                        self.assertFalse(serving.is_alive())
                    finally:
                        server.shutdown()

            with closing(Harness(workspace, ScriptedModel([]), hold=True)) as engine:
                engine.user_input("/", "An assignment arrived before the port reopened.", track_task=True)
                expected = engine.wait_for_changes(cursor, 0)
                time.sleep(1.2)
                self.assertIsNone(watcher.poll())
                unavailable = threading.Event()
                handle_get = Handler.do_GET

                def watch_during_startup(handler):
                    if not unavailable.is_set():
                        unavailable.set()
                        handler.send_response(503)
                        handler.send_header("Content-Length", "0")
                        handler.end_headers()
                        return
                    return handle_get(handler)

                with Server(("127.0.0.1", port), engine) as server, patch.object(Handler, "do_GET", watch_during_startup):
                    serving = threading.Thread(target=server.serve_forever, daemon=True)
                    serving.start()
                    try:
                        output, error = watcher.communicate(timeout=12)
                        self.assertTrue(unavailable.is_set())
                        self.assertEqual(watcher.returncode, 0, error)
                        self.assertEqual(error.count("Praxis2 watch unavailable"), 1, error)
                        self.assertEqual(error.count("Praxis2 watch reconnected"), 1, error)
                        self.assertEqual(json.loads(output), {"workspace": str(workspace), **expected})
                        wrong = subprocess.run(cli + ["--cursor", expected["cursor"],
                                                      "--follow-restarts", str(workspace / "other")],
                                               capture_output=True, encoding="utf-8", timeout=5)
                        self.assertNotEqual(wrong.returncode, 0)
                        self.assertIn("expected workspace", wrong.stderr)
                        self.assertEqual(wrong.stdout, "")
                    finally:
                        server.shutdown()
                        serving.join(3)
        finally:
            if watcher is not None:
                if watcher.poll() is None:
                    watcher.kill()
                watcher.communicate(timeout=5)

    def test_cli_persistent_watch_resumes_and_reports_scope_and_goal_changes(self):
        workspace = Path(self.folder.name).resolve()
        (workspace / "project").mkdir()
        state = workspace / ".praxis2" / "observer.json"
        with closing(Harness(workspace, ScriptedModel([]), hold=True, projects=(".",),
                             resume_project_scope=True)) as engine, Server(("127.0.0.1", 0), engine) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            cmd = [sys.executable, "-X", "utf8", "-B", "-m", "praxis2", "--port", str(server.server_port), "watch",
                   "--follow-restarts", str(workspace), "--state-file", str(state)]

            def observe(change, cursor):
                with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      encoding="utf-8") as watcher:
                    try:
                        self.wait_for(lambda: state.exists() and json.loads(state.read_bytes())["cursor"] == cursor)
                        change()
                        self.wait_for(lambda: json.loads(state.read_bytes())["cursor"] != cursor)
                    finally:
                        watcher.terminate()
                        output, errors = watcher.communicate(timeout=5)
                self.assertFalse(errors, errors)
                start, event = [json.loads(line) for line in output.splitlines()]
                self.assertEqual(start["cursor"], cursor)
                self.assertEqual(event["cursor"], json.loads(state.read_bytes())["cursor"])
                return event

            try:
                root = engine.agents["/"]
                WorkspaceTools(engine, root).tasks([{"path": "project", "task": "Ship the project.", "goal": True}],
                                                  own_memory="Keep the full goal open.")
                goal = engine.work.states["/project"].goal["id"]
                cursor = engine.wait_for_changes(None, 0)["cursor"]
                added = observe(lambda: engine.set_scheduling_projects(str(workspace), [".", "project"]), cursor)
                self.assertTrue(added["changes"]["project"]["scheduled"])
                self.assertEqual(added["changes"]["project"]["goal_task_id"], goal)
                removed = observe(lambda: engine.set_scheduling_projects(str(workspace), ["."]), added["cursor"])
                self.assertEqual(removed["changes"]["project"], {"scheduled": False})
                self.assertEqual(engine.work.states["/project"].goal["id"], goal)
            finally:
                server.shutdown()
                serving.join(3)

    def test_watch_reports_a_projects_own_delivery_and_restores_it(self):
        engine = self.harness(hold=True)
        root = engine.agents["/"]
        (root.directory / "project").mkdir()
        with engine.changed:
            engine.dispatch_tasks(root, [{"path": "project", "task": "Review the release."}],
                                  compact="Acceptance criteria.", structured=True)
            project = engine.agents["/project"]
            pending = engine.wait_for_changes(None, 0, path="project")
            engine.compact(project, "Midpoint.", engine.snapshot(project))
            self.assertFalse(engine.wait_for_changes(pending["cursor"], 0, path="project")["changed"])
            engine.work.finish(project, "delivered", engine.work.sequence,
                               "Verified the release.", engine.snapshot(project))
        result = engine.wait_for_changes(pending["cursor"], 0, path="project")
        self.assertTrue(result["changed"])
        self.assertEqual(result["projects"]["project"]["tasks"], [])
        index = result["projects"]["project"]["delivery_row"]
        self.assertIsNotNone(index)
        self.assertEqual(project.rows[index]["content"], "Verified the release.")
        self.assertEqual(result["projects"]["project"]["own_delivery_row"], index)
        overview = engine.wait_for_changes(None, 0)
        with engine.changed:
            (project.directory / "reviewer").mkdir()
            engine.dispatch_tasks(project, [{"path": "reviewer", "task": "Check the next artifact."}],
                                  reuse_memory=True, structured=True)
            reviewer = engine.agents["/project/reviewer"]
            WorkspaceTools(engine, reviewer).message_parent("The local preview is ready.")
            internal = engine.wait_for_changes(result["cursor"], 0, path="project")
            self.assertTrue(internal["changed"])
            message_index = internal["projects"]["project"]["agent_message_row"]
            self.assertEqual(project.rows[message_index]["source"], reviewer.path)
            self.assertFalse(engine.wait_for_changes(overview["cursor"], 0)["changed"])
            engine.work.finish(reviewer, "delivered", engine.work.sequence,
                               "Checked the next artifact.", engine.snapshot(reviewer))
        reviewed = engine.wait_for_changes(result["cursor"], 0, path="project")
        self.assertTrue(reviewed["changed"])
        child_index = reviewed["projects"]["project"]["delivery_row"]
        self.assertGreater(child_index, index)
        self.assertEqual(project.rows[child_index]["kind"], "task_delivery")
        self.assertEqual(reviewed["projects"]["project"]["own_delivery_row"], index)
        self.assertFalse(engine.wait_for_changes(overview["cursor"], 0)["changed"])
        current = engine.wait_for_changes(None, 0)["projects"]["project"]
        self.assertEqual(current["delivery_row"], child_index)
        self.assertEqual(current["own_delivery_row"], index)
        with engine.changed:
            WorkspaceTools(engine, project).message_parent("Please review the remaining scope.")
        notified = engine.wait_for_changes(overview["cursor"], 0)
        self.assertTrue(notified["changed"])
        message_row = notified["projects"]["."]["agent_message_row"]
        self.assertEqual(root.rows[message_row]["source"], project.path)
        self.assertFalse(engine.wait_for_changes(notified["cursor"], 0)["changed"])
        engine.close()
        reopened = self.harness(hold=True)
        self.assertEqual(reopened.wait_for_changes(None, 0, path="project")["cursor"], reviewed["cursor"])
        self.assertEqual(reopened.wait_for_changes(None, 0)["cursor"], notified["cursor"])

    def test_stats_billing_period_counts_start_boundary_tools_and_scheduled_scope(self):
        engine = self.harness(hold=True)
        child = Agent("/child", Path(self.folder.name) / "child", "/")
        child.directory.mkdir()
        start = "2026-11-25T03:00:00Z"
        end = "2026-11-25T04:00:00Z"
        with engine.changed:
            root = engine.agents["/"]
            engine.agents[child.path] = child
            engine.scheduling_projects = frozenset({child.path})
            root.activity.record(root.path, row("tool", "", time="2026-11-25T02:59:59Z", billing_nano={"fetch": 1}))
            root.activity.record(root.path, row("_meta", "", time="2026-11-25T03:30:00Z", kind="usage",
                                                usage={"billing_nano": {"output": 200}, "thinking_enabled": False}))
            child.activity.record(child.path, row("tool", "", time="2026-11-25T03:40:00Z", billing_nano={"search": 700}))
            child.activity.record(child.path, row("tool", "", time=end, billing_nano={"search": 1000}))
            child.activity.record(child.path, row("_meta", "", time="2026-11-25T04:01:00Z", kind="usage",
                                                  usage={"started_at_ms": round(datetime.fromisoformat(start).timestamp() * 1000),
                                                         "prompt_tokens": 100, "cache_hit_tokens": 60,
                                                         "route": "fixture", "model": "model-a",
                                                         "reasoning_effort": "medium", "completion_tokens": 20,
                                                         "reasoning_tokens": 0, "compacted": True, "tool_calls": 1,
                                                         "thinking_enabled": True,
                                                         "billing_nano": {"input_hit": 300}}))
            child.activity.record(child.path, row("_meta", "", time="2026-11-25T03:20:00Z", kind="error",
                                                  usage={"prompt_tokens": 200, "cache_hit_tokens": 80,
                                                         "route": "fixture", "model": "model-a",
                                                         "reasoning_effort": "medium", "completion_tokens": 7,
                                                         "route_attempts": [
                                                             {"entry": "ChatGPT", "duration_ms": 7,
                                                              "code": "subscription_sharing_usage_limit_exceeded"},
                                                             {"route": "fixture", "status": 503, "duration_ms": 11,
                                                              "usage": {"completion_tokens": 7}},
                                                         ]}))

        with Server(("127.0.0.1", 0), engine) as server:
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            url = f"http://127.0.0.1:{server.server_port}/api/stats"

            def stats(**params):
                with urlopen(url + "?" + urlencode(params), timeout=3) as response:  # noqa: S310
                    return json.load(response)

            try:
                local_start = "2026-11-25T11:00:00+08:00"
                cli = [sys.executable, "-X", "utf8", "-B", "-m", "praxis2", "--port", str(server.server_port),
                       "stats"]
                bounds = ["--since", local_start, "--until", end]
                result = subprocess.run([*cli, "--scheduled", *bounds],
                                        capture_output=True, encoding="utf-8", timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                scheduled = json.loads(result.stdout)
                self.assertEqual(scheduled["paths"], ["child"])
                self.assertEqual(scheduled["since"], local_start)
                self.assertEqual(scheduled["until"], end)
                billing = scheduled["billing"]
                self.assertEqual((billing["requests"], billing["priced"], billing["cost_nano"]), (3, 2, 1000))
                self.assertEqual((billing["prompt_tokens"], billing["cache_hit_tokens"]), (300, 140))
                direct = stats(path="child", since=start, until=end)
                self.assertEqual(direct["billing"], billing)
                failures = {
                    "ChatGPT": {"attempts": 1, "duration_ms": 7, "unmeasured_attempts": 1,
                                "reasons": {"subscription_sharing_usage_limit_exceeded": 1},
                                "reason_duration_ms": {"subscription_sharing_usage_limit_exceeded": 7}},
                    "fixture": {"attempts": 1, "duration_ms": 11, "completion_tokens": 7,
                                "reasons": {"HTTP 503": 1}, "reason_duration_ms": {"HTTP 503": 11}},
                }
                self.assertEqual(scheduled["failed_routes"], failures)
                self.assertEqual(direct["failed_routes"], failures)
                self.assertEqual(stats(scope="workspace", since=end)["failed_routes"], {})
                group, = scheduled["model_usage"]
                self.assertEqual(direct["model_usage"], [group])
                self.assertEqual((group["route"], group["model"], group["reasoning_effort"]),
                                 ("fixture", "model-a", "medium"))
                self.assertEqual((group["requests"], group["failed_requests"], group["priced"], group["cost_nano"]),
                                 (2, 1, 1, 300))
                self.assertEqual((group["completion_tokens"], group["completion_tokens_samples"]), (27, 2))
                self.assertEqual((group["reasoning_tokens"], group["reasoning_tokens_samples"]), (0, 1))
                self.assertEqual((group["compacted_turns"], group["compacted_turns_samples"]), (1, 1))
                self.assertEqual((group["compacted_completion_tokens"], group["compacted_completion_tokens_samples"]), (20, 1))
                self.assertEqual((group["single_tool_turns"], group["single_tool_turns_samples"]), (1, 1))
                self.assertEqual((group["single_tool_completion_tokens"], group["single_tool_completion_tokens_samples"]), (20, 1))
                self.assertEqual((group["thinking_disabled_requests"], group["thinking_disabled_requests_samples"]), (0, 1))
                workspace = stats(scope="workspace", since=start, until=end)
                self.assertEqual(workspace["billing"]["cost_nano"], 1200)
                historical, = [item for item in workspace["model_usage"] if item["route"] is None]
                self.assertNotIn("reasoning_tokens", historical)
                self.assertNotIn("single_tool_turns", historical)
                self.assertEqual((historical["thinking_disabled_requests"], historical["thinking_disabled_requests_samples"]), (1, 1))
                self.assertEqual(stats(scope="workspace", until=start)["billing"]["cost_nano"], 1)

                with engine.changed:
                    review = Agent("/child/review", child.directory / "review", child.path)
                    other = Agent("/childhood", child.directory.parent / "childhood", root.path)
                    for member, amount in ((review, 500), (other, 900)):
                        member.directory.mkdir()
                        engine.agents[member.path] = member
                        member.activity.record(member.path, row("tool", "", time="2026-11-25T03:50:00Z",
                                                                billing_nano={"search": amount}))
                result = subprocess.run([*cli, "--subtree", "child", *bounds],
                                        capture_output=True, encoding="utf-8", timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                subtree = json.loads(result.stdout)
                self.assertEqual(subtree["scope"], "subtree")
                self.assertEqual(subtree["paths"], ["child", "child/review"])
                self.assertEqual(subtree["billing"]["cost_nano"], 1500)
                self.assertEqual(subtree["model_usage"], direct["model_usage"])
                self.assertEqual(stats(scope="subtree", path="child")["paths"], subtree["paths"])
                self.assertEqual(stats(scope="subtree", path=".", since=start, until=end)["billing"]["cost_nano"], 2600)

                for params in ({"since": ""}, {"since": "2026-11-25"}, {"since": end, "until": start},
                               {"scope": "scheduled", "path": "child"}):
                    with self.subTest(params=params), self.assertRaises(HTTPError) as error:
                        stats(**params)
                    self.assertEqual(error.exception.code, 400)
                    error.exception.close()
            finally:
                server.shutdown()
                serving.join(3)

    def test_workspace_stats_weight_cache_by_tokens_without_changing_default_scope(self):
        engine = self.harness(hold=True)
        child = Agent("/child", Path(self.folder.name) / "child", "/")
        with engine.changed:
            root = engine.agents["/"]
            engine.agents[child.path] = child
            engine.scheduling_projects = frozenset({child.path})
            root.activity.record(root.path, row("_meta", "", kind="usage",
                                                usage={"prompt_tokens": 100, "cache_hit_tokens": 100,
                                                       "billing_nano": {"input_hit": 500}}))
            child.activity.record(child.path, row("_meta", "", kind="usage",
                                                  usage={"prompt_tokens": 900, "cache_hit_tokens": 0,
                                                         "completion_tokens": 20, "reasoning_tokens": 5,
                                                         "compacted": True}))
            root.activity.record(root.path, row("_meta", "", kind="error", usage={
                "completion_tokens": 60, "reasoning_tokens": 50, "duration_ms": 1_000}))
            child.activity.record(child.path, row("_meta", "", kind="error", usage={
                "completion_tokens": 100, "reasoning_tokens": 0, "cache_miss_tokens": 200,
                "route_attempts": [{"route": "fallback", "usage": {"completion_tokens": 3}}]}))
            child.activity.record(child.path, row("tool", "Found a result", billing_nano={"search": 700}))
            child.activity.record(child.path, row("_meta", "", kind="error", route_wait=True))
        with Server(("127.0.0.1", 0), engine) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}/api/stats"
                with urlopen(base, timeout=5) as response:  # noqa: S310
                    directory = json.load(response)
                self.assertEqual(directory["completed_model_turns"], 1)
                self.assertEqual(directory["failed_model_usage"],
                                 {"completion_tokens": 60, "reasoning_tokens": 50, "duration_ms": 1_000})
                with urlopen(base + "?scope=workspace", timeout=5) as response:  # noqa: S310
                    workspace = json.load(response)
                self.assertEqual(workspace["scope"], "workspace")
                self.assertEqual(workspace["directories"], 2)
                self.assertEqual(workspace["completed_model_turns"], 2)
                self.assertEqual(workspace["route_wait_receipts"], 1)
                self.assertEqual(workspace["cache_hit_rate"], 0.1)
                self.assertEqual(workspace["failed_model_turns_with_usage"], 2)
                self.assertEqual(workspace["reasoning_tokens"], 55)
                self.assertEqual(workspace["failed_model_usage"],
                                 {"completion_tokens": 160, "reasoning_tokens": 50,
                                  "cache_miss_tokens": 200, "duration_ms": 1_000})
                self.assertEqual(workspace["billing"]["requests"], 5)
                self.assertEqual(workspace["billing"]["priced"], 2)
                self.assertEqual(workspace["billing"]["cost_nano"], 1200)
                with urlopen(base + "?scope=scheduled", timeout=5) as response:  # noqa: S310
                    scheduled = json.load(response)
                self.assertEqual(scheduled["scope"], "scheduled")
                self.assertEqual(scheduled["directories"], 1)
                self.assertEqual(scheduled["paths"], ["child"])
                self.assertEqual(scheduled["completed_model_turns"], 1)
                self.assertEqual(scheduled["turns_with_compaction_data"], 1)
                self.assertEqual(scheduled["compacted_turns"], 1)
                self.assertEqual(workspace["turns_with_compaction_data"], 1)
                self.assertEqual(scheduled["prompt_tokens"], 900)
                self.assertEqual(scheduled["cache_hit_rate"], 0)
                self.assertEqual(scheduled["failed_model_turns_with_usage"], 1)
                self.assertEqual(scheduled["failed_model_usage"],
                                 {"completion_tokens": 100, "reasoning_tokens": 0, "cache_miss_tokens": 200})
                self.assertEqual(scheduled["billing"]["requests"], 3)
                self.assertEqual(scheduled["billing"]["priced"], 1)
                self.assertEqual(scheduled["billing"]["billing_nano"]["search"], 700)
                self.assertEqual(scheduled["billing"]["cost_nano"], 700)
            finally:
                server.shutdown()
                worker.join()


class InstructionLayeringTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name).resolve()

    def harness(self):
        engine = Harness(self.root, ScriptedModel([]), hold=True)
        self.addCleanup(engine.close)
        return engine

    def test_directory_agents_file_is_injected_before_the_harness_baseline(self):
        (self.root / "AGENTS.md").write_text("Root project rule.", encoding="utf-8")
        (self.root / "Child").mkdir()
        (self.root / "Child" / "AGENTS.md").write_text("Child rule.", encoding="utf-8")
        engine = self.harness()
        with engine.changed:
            child = engine.prepare_agent("/Child", self.root / "Child", "/")
        prompt = engine.system_prompt(child)
        self.assertLess(prompt.index("Child rule."), prompt.index("Root project rule."))
        self.assertLess(prompt.index("Root project rule."), prompt.index("Instructions come from"))
        self.assertNotIn("Harness instructions are missing", prompt)

    def test_identical_instruction_text_is_injected_once(self):
        (self.root / ".agents").mkdir()
        (self.root / "AGENTS.md").write_text("Shared rule.", encoding="utf-8")
        (self.root / ".agents" / "AGENTS.md").write_text("Shared rule.", encoding="utf-8")
        engine = self.harness()
        self.assertEqual(engine.system_prompt(engine.agents["/"]).count("Shared rule."), 1)

    def test_packaged_skills_are_read_after_user_skills(self):
        engine = self.harness()
        resources = engine.instruction_resources(engine.agents["/"].directory)
        self.assertEqual(resources[0], self.root / ".agents")
        self.assertEqual(resources[-1], Path(runtime_module.__file__).resolve().parent)
        packaged = Path(self.folder.name) / "package"
        for name, text in (("shared", "Packaged."), ("private", "Private method.")):
            folder = packaged / "skills" / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(text, encoding="utf-8")
        user = self.root / ".agents" / "skills" / "shared"
        user.mkdir(parents=True)
        (user / "SKILL.md").write_text("User version.", encoding="utf-8")
        with patch.object(runtime_module, "PACKAGE", packaged):
            engine.resources.clear()
            agent = engine.prepare_agent("/fresh", self.root, "/")
        self.assertEqual(agent.skills["shared"], user / "SKILL.md")
        self.assertEqual(agent.skills["private"], packaged / "skills" / "private" / "SKILL.md")


if __name__ == "__main__":
    unittest.main()
