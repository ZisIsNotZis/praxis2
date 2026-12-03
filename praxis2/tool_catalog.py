"""Build the tool list from code signatures and live Markdown descriptions."""

from __future__ import annotations

import hashlib
import importlib
import re
import sys
from inspect import getdoc, signature
from pathlib import Path

from .builtin_tools import TOOL_FUNCTIONS, declare_function

PACKAGE = Path(__file__).resolve().parent
TOOL_ROOT = PACKAGE / "tools"
INSPECTION_METHODS = {"tree", "read", "grep", "history", "skill", "git"}
READ_ONLY_METHODS = INSPECTION_METHODS | {"git_status", "git_diff", "git_show", "git_blame"}
BUILTINS = {function.__name__: function for function in TOOL_FUNCTIONS}


def read_text(path):
    try:
        return path.read_text(encoding="utf-8-sig", errors="ignore").strip()
    except OSError:
        return ""


def tool_document(name):
    """Read one tool's description from `tools/<name>/TOOL.md`."""
    return read_text(TOOL_ROOT / name / "TOOL.md")


class ToolCatalog:
    def __init__(self):
        self.plugins = {}
        self.versions = {}

    @staticmethod
    def tool_directories():
        """Directories under `tools/` that carry a plugin implementation."""
        if not TOOL_ROOT.is_dir():
            raise FileNotFoundError(f"Tool directory is missing: {TOOL_ROOT}")
        plugins = []
        for directory in sorted(TOOL_ROOT.iterdir()):
            if not directory.is_dir() or not re.fullmatch(r"[a-z][a-z0-9_]*", directory.name):
                continue
            name = directory.name
            if not (directory / "TOOL.md").is_file():
                raise FileNotFoundError(f"Tool directory {directory} needs TOOL.md.")
            if (directory / "tool.py").is_file():
                if name in BUILTINS:
                    raise FileNotFoundError(f"Built-in tool {name} keeps its implementation in builtin_tools.py.")
                plugins.append(directory)
            elif name not in BUILTINS:
                raise FileNotFoundError(f"Tool directory {directory} needs tool.py or a built-in implementation.")
        absent = sorted(name for name in BUILTINS if not (TOOL_ROOT / name / "TOOL.md").is_file())
        if absent:
            raise FileNotFoundError(f"Built-in tools need TOOL.md: {', '.join(absent)}")
        return plugins

    @staticmethod
    def description(name):
        return tool_document(name)

    def refresh(self):
        active = set()
        for directory in self.tool_directories():
            name = directory.name
            description = tool_document(name)
            digest = hashlib.sha256(description.encode("utf-8")).digest()
            module = self.plugins.get(name)
            if module is None:
                module = importlib.import_module(f"{__package__}.tools.{name}.tool")
            elif self.versions.get(name) != digest:
                module = importlib.reload(module)
            if not callable(getattr(module, "run", None)):
                raise TypeError(f"Tool {name} needs a run function.")
            self.plugins[name] = module
            self.versions[name] = digest
            active.add(name)
        for name in self.plugins.keys() - active:
            del self.plugins[name]
            self.versions.pop(name, None)

    def _spec(self, name):
        if name in BUILTINS:
            return declare_function(BUILTINS[name], description=self.description(name) or getdoc(BUILTINS[name]))
        module = self.plugins.get(name)
        if module is None:
            return None
        return declare_function(module.run, name=name, description=tool_document(name))

    def specs(self, *, inspect=False):
        self.refresh()
        names = [*BUILTINS, *sorted(self.plugins)]
        if inspect:
            names = [name for name in names if name in INSPECTION_METHODS]
        return [spec for name in names if (spec := self._spec(name)) is not None]

    def parameters(self, name):
        if name not in BUILTINS:
            self.refresh()
        spec = self._spec(name)
        return None if spec is None else spec["function"]["parameters"]

    def is_plugin(self, name):
        return name not in BUILTINS and name in self.plugins

    def function(self, name):
        if name in BUILTINS:
            return BUILTINS[name]
        module = self.plugins.get(name)
        return None if module is None else module.run

    def reasoned(self, name):
        if name not in BUILTINS:
            self.refresh()
        function = self.function(name)
        return function is not None and "reason" in signature(function).parameters

    def read_only(self, name):
        if name in BUILTINS:
            return name in READ_ONLY_METHODS
        return True

    def call(self, name, ctx, args):
        return self.plugins[name].run(ctx, **args)


CATALOG = ToolCatalog()


class _Fields(dict):
    """Template fields; a missing name renders as empty rather than raising."""

    def __missing__(self, key):
        return ""


def prompt_text(name, **fields):
    """Read a Harness-injected prompt and fill its `{name}` placeholders."""
    text = read_text(PACKAGE / "prompts" / f"{name}.md")
    if not fields:
        return text
    try:
        return text.format_map(_Fields(fields))
    except (IndexError, KeyError, ValueError):
        return text


if __name__ == "__main__":
    for spec in CATALOG.specs():
        function = spec["function"]
        sys.stdout.write(f"{function['name']}: {len(function['description'])} chars\n")
