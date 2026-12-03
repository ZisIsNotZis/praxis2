# pyright: reportOptionalSubscript=false, reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false, reportCallIssue=false, reportIndexIssue=false, reportOperatorIssue=false, reportGeneralTypeIssues=false
import json
from pathlib import Path
from tempfile import TemporaryDirectory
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

    def test_relation_classifies_same_covered_covers_and_disjoint(self):
        other = self.root.parent / "praxis2-disjoint"
        record = {"root": str(self.root)}
        self.assertEqual(running.relation(self.root, record), "same")
        self.assertEqual(running.relation(self.root / "child", record), "covered")
        self.assertEqual(running.relation(self.root.parent, record), "covers")
        self.assertEqual(running.relation(other, record), "disjoint")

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

    def test_explicit_port_does_not_scan(self):
        with patch("praxis2.__main__.Server", side_effect=OSError("busy")) as server, \
                self.assertRaises(SystemExit):
            bind_server(8790, inspect_root=False, track_root_tasks=True)
        self.assertEqual(server.call_args.args[0], ("127.0.0.1", 8790))
