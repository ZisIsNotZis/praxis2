# pyright: reportOptionalSubscript=false, reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false, reportOperatorIssue=false, reportGeneralTypeIssues=false
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from praxis2 import running
from praxis2.__main__ import bind_server


class RunningTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.addCleanup(running.release, self.root)

    def test_marker_is_found_from_a_descendant_and_blocks_overlapping_trees(self):
        running.claim(self.root, 8787)
        (self.root / "child").mkdir()
        self.assertEqual(running.find(self.root / "child")["port"], 8787)
        self.assertEqual([item["root"] for item in running.conflicts(self.root / "child")],
                         [str(self.root)])

    def test_child_marker_blocks_its_parent(self):
        child = self.root / "child"
        child.mkdir()
        (self.root / "assets" / "images").mkdir(parents=True)
        self.addCleanup(running.release, child)
        running.claim(child, 8788)
        with patch.object(running, "read", wraps=running.read) as read:
            self.assertEqual([item["root"] for item in running.conflicts(self.root)], [str(child)])
        self.assertEqual([Path(call.args[0]) for call in read.call_args_list],
                         [self.root, *self.root.parents, child])

    def test_independent_branches_overlap_reads_without_crossing_a_live_owner(self):
        left, right = self.root / "left", self.root / "right"
        nested = left / "nested"
        nested.mkdir(parents=True)
        right.mkdir()
        for directory, port in ((left, 8787), (nested, 8788), (right, 8789)):
            running.claim(directory, port)
            self.addCleanup(running.release, directory)
        barrier = Barrier(2)
        original = running.scan_children
        _, branches = original(self.root)

        def scan(directory):
            if Path(directory) in (left, right):
                barrier.wait(timeout=3)
            self.assertNotEqual(Path(directory), nested)
            return original(directory)

        with patch.object(running, "scan_children", side_effect=scan):
            found = running.conflicts(self.root)
        self.assertEqual([record["root"] for record in found], branches)

    def test_release_removes_only_the_current_process_marker(self):
        running.claim(self.root, 8787)
        running.release(self.root)
        self.assertIsNone(running.find(self.root))
        self.assertFalse(running.path(self.root).exists())

    def test_conflicts_does_not_descend_through_directory_symlinks(self):
        other = Path(self.enterContext(TemporaryDirectory()))
        try:
            (self.root / "alias").symlink_to(other, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("Directory symlinks are unavailable.")
        self.addCleanup(running.release, other)
        running.claim(other, 8788)
        self.assertEqual(running.conflicts(self.root), [])

    def test_stale_marker_is_ignored(self):
        marker = running.path(self.root)
        marker.parent.mkdir()
        marker.write_text('{"pid": 2147483647, "started_at": "2000-01-01T00:00:00+00:00", "port": 8787}')
        self.assertIsNone(running.find(self.root))
        self.assertEqual(running.conflicts(self.root), [])

    def test_marker_with_a_reused_pid_is_stale(self):
        running.claim(self.root, 8787)
        marker = running.path(self.root)
        record = json.loads(marker.read_text(encoding="utf-8"))
        self.assertIn("created", record)
        record["created"] += 60
        marker.write_text(json.dumps(record), encoding="utf-8")
        self.assertIsNone(running.find(self.root))

    def test_exited_child_waiting_to_be_reaped_is_not_a_live_owner(self):
        with patch.object(running.psutil, "Process") as process:
            process.return_value.create_time.return_value = 123.0
            process.return_value.status.return_value = running.psutil.STATUS_ZOMBIE
            self.assertFalse(running._alive(9000, 123.0))

    def test_relation_classifies_same_covered_covers_and_disjoint(self):
        other = self.root.parent / "praxis2-disjoint"
        record = {"root": str(self.root)}
        self.assertEqual(running.relation(self.root, record), "same")
        self.assertEqual(running.relation(self.root / "child", record), "covered")
        self.assertEqual(running.relation(self.root.parent, record), "covers")
        self.assertEqual(running.relation(other, record), "disjoint")

    def test_cli_only_opens_an_existing_workspace_when_explicitly_requested(self):
        from praxis2.__main__ import main
        record = {"root": str(self.root), "port": 8788}
        for flag, expected in [([], False), (["--noopen"], False), (["--open"], True)]:
            with self.subTest(flag=flag), patch("sys.argv", ["praxis2", "serve", "--root", str(self.root), *flag]), \
                    patch("praxis2.__main__.provider_routes"), \
                    patch.dict("os.environ", {"PRAXIS2_MODEL_PROVIDER": "compatible"}), \
                    patch.object(running, "conflicts", return_value=[record]), \
                    patch("praxis2.__main__.webbrowser.open") as launch:
                main()
                self.assertEqual(launch.called, expected)
                if expected:
                    launch.assert_called_once_with("http://127.0.0.1:8788/")

    def test_port_zero_scans_from_8787(self):
        calls = []

        def server(address, **kwargs):
            calls.append(address[1])
            if len(calls) < 3:
                raise OSError("busy")
            return object()

        with patch("praxis2.__main__.Server", side_effect=server):
            bind_server(0, inspect_root=False, track_root_tasks=True)
        self.assertEqual(calls, [8787, 8788, 8789])

    def test_takeover_drains_the_identified_child_through_the_stop_api(self):
        record = {"root": str(self.root), "pid": 9000, "port": 8788, "created": 123.0}
        with patch.object(running, "_alive", side_effect=[True, False, False]) as alive, \
                patch.object(running.http.client, "HTTPConnection") as connect:
            connection = connect.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"status":"stopping"}'
            running.stop(record)
            args, options = connection.request.call_args
            self.assertEqual(args, ("POST", "/api/stop"))
            self.assertEqual(json.loads(options["body"]), {"root": str(self.root), "drain_seconds": 15})
            self.assertTrue(all(call.args == (9000, 123.0) for call in alive.call_args_list))

    def test_rejected_drain_leaves_the_child_running(self):
        record = {"root": str(self.root), "pid": 9000, "port": 8788}
        with patch.object(running, "_alive", return_value=True), \
                patch.object(running.os, "kill") as kill, \
                patch.object(running.http.client, "HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 400
            response.read.return_value = b'{"error":"Timed out waiting for current turns. Work has resumed."}'
            with self.assertRaisesRegex(RuntimeError, "Could not drain Harness"):
                running.stop(record)
            kill.assert_not_called()

    def test_explicit_port_does_not_scan(self):
        with patch("praxis2.__main__.Server", side_effect=OSError("busy")) as server, \
                self.assertRaises(SystemExit):
            bind_server(8790, inspect_root=False, track_root_tasks=True)
        self.assertEqual(server.call_args.args[0], ("127.0.0.1", 8790))
