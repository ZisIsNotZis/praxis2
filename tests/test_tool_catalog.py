import tempfile
import unittest
from types import ModuleType
from pathlib import Path
from unittest.mock import patch

from praxis2 import tool_catalog


def tool(root, name, *, description="Description.", implementation=None):
    folder = root / name
    folder.mkdir()
    (folder / "TOOL.md").write_text(description, encoding="utf-8")
    if implementation is not None:
        (folder / "tool.py").write_text(implementation, encoding="utf-8")
    return folder


def builtin_directories(root):
    for name in tool_catalog.BUILTINS:
        (root / name).mkdir()
        (root / name / "TOOL.md").write_text(f"{name} description.", encoding="utf-8")


class ToolCatalogTest(unittest.TestCase):
    def catalog(self, root):
        return patch.object(tool_catalog, "TOOL_ROOT", root), tool_catalog.ToolCatalog()

    def test_builtin_description_is_read_each_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            builtin_directories(root)
            source = root / "tasks" / "TOOL.md"
            source.write_text("First description.", encoding="utf-8")
            context, catalog = self.catalog(root)
            with context:
                self.assertEqual(catalog.specs()[0]["function"]["name"], "tree")
                tasks = next(spec for spec in catalog.specs() if spec["function"]["name"] == "tasks")
                self.assertEqual(tasks["function"]["description"], "First description.")
                source.write_text("Second description.", encoding="utf-8")
                tasks = next(spec for spec in catalog.specs() if spec["function"]["name"] == "tasks")
                self.assertEqual(tasks["function"]["description"], "Second description.")

    def test_plugin_description_change_reloads_module(self):
        module = ModuleType("probe")
        module.run = lambda ctx, name="": name
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            builtin_directories(root)
            folder_ = tool(root, "probe", description="First description.",
                           implementation="def run(ctx, name: str = ''):\n    return name\n")
            context, catalog = self.catalog(root)
            with patch.object(tool_catalog.importlib, "import_module", return_value=module), \
                    patch.object(tool_catalog.importlib, "reload", return_value=module), context:
                before = next(spec for spec in catalog.specs() if spec["function"]["name"] == "probe")
                self.assertEqual(before["function"]["description"], "First description.")
                module = catalog.plugins["probe"]
                (folder_ / "TOOL.md").write_text("Second description.", encoding="utf-8")
                after = next(spec for spec in catalog.specs() if spec["function"]["name"] == "probe")
                self.assertEqual(after["function"]["description"], "Second description.")
                self.assertIs(catalog.plugins["probe"], module)

    def test_missing_tool_markdown_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            builtin_directories(root)
            (root / "read" / "TOOL.md").unlink()
            context, catalog = self.catalog(root)
            with context, self.assertRaisesRegex(FileNotFoundError, "needs TOOL.md"):
                catalog.specs()

    def test_builtin_implementation_belongs_in_builtin_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            builtin_directories(root)
            (root / "read" / "tool.py").write_text("def run():\n    return ''\n", encoding="utf-8")
            context, catalog = self.catalog(root)
            with context, self.assertRaisesRegex(FileNotFoundError, "builtin_tools.py"):
                catalog.specs()

    def test_plugin_without_implementation_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            builtin_directories(root)
            tool(root, "probe")
            context, catalog = self.catalog(root)
            with context, self.assertRaisesRegex(FileNotFoundError, "needs tool.py"):
                catalog.specs()


if __name__ == "__main__":
    unittest.main()
