import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from praxis2.builtin_tools import ToolError
from praxis2.server import Handler
from praxis2.tools.feedback.tool import run


class FeedbackTests(unittest.TestCase):
    def test_feedback_requires_nonblank_content(self):
        for content in ("", " \t\n"):
            with self.subTest(content=repr(content)), self.assertRaisesRegex(ToolError, "nonempty description"):
                run(None, name="Missing details", content=content, harness=True)

    def test_feedback_accepts_content_and_preserves_categories(self):
        result = run(None, name="  Misleading result  ", content=" It hid the file. ",
                     reason="Needed for the task.", tool="tree", harness=True)
        self.assertEqual(result.text, "Feedback recorded: Misleading result")
        self.assertEqual(result.feedback, {
            "name": "Misleading result", "content": " It hid the file. ",
            "reason": "Needed for the task.", "tool": "tree", "harness": True,
        })


class FeedbackApiTests(unittest.TestCase):
    def setUp(self):
        root = Path("/workspace")
        agents = []
        for name, records in (
            ("alpha", [(10, {"name": "new", "content": "a", "time": "2026-02-03T12:00:00Z",
                             "reason": "r", "tool": "read"}),
                        (4, {"name": "old", "content": "b", "time": "2026-02-01T12:00:00Z",
                             "reason": "", "harness": True})]),
            ("beta", [(7, {"name": "middle", "content": "c", "time": "2026-02-02T12:00:00Z",
                            "reason": "why", "prompt": True})]),
        ):
            agents.append(SimpleNamespace(directory=root / name, feedback=records))
        self.engine = SimpleNamespace(root=root, agents={str(i): agent for i, agent in enumerate(agents)},
                                      changed=threading.RLock())
        self.server = SimpleNamespace(engine=self.engine)

    def get(self, query=""):
        class TestHandler(Handler):
            def __init__(self, path, server):
                self.path = path
                self.server = server
                self.result = None

            def allowed(self):
                return True

            def send_json(self, value, *args, **kwargs):
                self.result = value

        handler = TestHandler("/api/feedback" + ("?" + query if query else ""), self.server)
        handler.do_GET()
        return handler.result

    def test_default_returns_latest_hundred_page_and_total(self):
        result = self.get()
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["offset"], 0)
        self.assertEqual([item["name"] for item in result["feedback"]], ["new", "middle", "old"])
        self.assertEqual(result["feedback"][0]["tool"], "read")
        self.assertEqual(result["feedback"][0]["reason"], "r")

    def test_offset_and_limit_page_sorted_feedback(self):
        result = self.get("offset=1&limit=1")
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["offset"], 1)
        self.assertEqual([item["name"] for item in result["feedback"]], ["middle"])

    def test_invalid_pagination_returns_error(self):
        for query in ("offset=-1", "limit=0", "limit=401", "offset=nope"):
            with self.subTest(query=query):
                result = self.get(query)
                self.assertIn("error", result)


if __name__ == "__main__":
    unittest.main()
