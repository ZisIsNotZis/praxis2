"""Workspace tools. All path operations use the same ownership check."""

import base64
from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE
from collections import deque
from dataclasses import dataclass
from difflib import get_close_matches
import fnmatch
import hashlib
from inspect import Parameter, getdoc, signature
from io import BytesIO
from itertools import takewhile
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import textwrap
from types import UnionType
from typing import Annotated, Literal, NotRequired, TypedDict, Union, Unpack, get_args, get_origin, is_typeddict
import yaml

from .model import setting
from . import web_tools

PROCESS_OUTPUT_FALLBACK = "oem" if os.name == "nt" else None
TOOL_PARAMETER_MARKUP = re.compile(r'^(?:<parameter\s+name=")?[A-Za-z_][A-Za-z0-9_]*"\s+string="(?:true|false)">')
# Windows WSL launcher diagnostics are UTF-16LE, even when the child writes UTF-8.
WSL_DIAGNOSTIC = re.compile(rb"(?:\A|(?<=\n)|(?<=\n\x00))(?:\xff\xfe)?"
                            rb"(w\x00s\x00l\x00:\x00(?:(?!\n\x00)..)*+(?:\n\x00|\Z))", re.DOTALL)
Size = Annotated[int, {"minimum": 0}]
REASON_LIMIT = 800
NOTE_NAME_LIMIT = 80
NOTE_LIMIT = 8_000
FEEDBACK_NAME_LIMIT = 120
FEEDBACK_LIMIT = 4_000
TOOL_OUTPUT_CHARS = 18_000
IMAGE_ATTACHMENT_BYTES = 2_000_000
IMAGE_ATTACHMENT_PIXELS = 16_777_216
IMAGE_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP", "image/gif": "GIF"}
BriefReason = Annotated[str, {"maxLength": REASON_LIMIT,
                             "description": "In a few words or sentences, explain why you need this tool."}]


class LineRange(TypedDict, total=False):
    start: int | None
    end: int | None


class LineChange(LineRange):
    text: str
    expected: NotRequired[str]


class Replacement(TypedDict):
    pattern: str
    replacement: str
    replace_all: NotRequired[bool]
    literal: NotRequired[bool]


class Assignment(TypedDict):
    path: str
    task: NotRequired[str]
    reason: NotRequired[BriefReason]
    state: NotRequired[Literal["run", "compact", "decommission", "withdraw"]]
    goal: NotRequired[Annotated[bool, {"description": "Use for the complete outcome of an ongoing project. It stays open across slice deliveries and needs explicit final delivery."}]]
    brief_only: NotRequired[Annotated[bool, {"description": "Set true for a blind review in a fresh directory. Keeps upstream working memory out even when reuse_memory is set."}]]


class GitOptions(TypedDict, total=False):
    staged: bool
    commit: str
    path: str
    context: Size
    author: str
    since: str
    until: str
    ref: str
    stat: bool
    start: Size
    end: Size
    all: bool


ProcessAction = Literal["spawn", "status", "resources", "report", "interrupt", "kill", "handoff", "reclaim", "background"]


def default_process_action(action, argv):
    return action if action is not None else "status" if argv is None else "spawn"


class ProcessOptions(TypedDict, total=False):
    stdin: Annotated[str, {"description": 'UTF-8 input, closed at EOF. For a disposable Python probe, '
                                          'use argv=["python", "-"] and put the source here. Save a file '
                                          'when the script must be reviewed, rerun, or needs its file path.'}]
    report_interval_s: Size
    output_chars: Annotated[int, {"minimum": 0,
                                  "description": "At spawn, limit automatic log excerpts. Zero sends only exit status "
                                                 "and reminders. The full log remains readable."}]
    capture_output: Annotated[bool, {"description": "At spawn, set false to discard stdout and stderr, including "
                                                     "from the saved log. The exit status is still reported."}]
    soft_timeout_s: Annotated[int, {"minimum": 0,
                                   "description": "Send a reminder after this many seconds. The process keeps running."}]
    hard_timeout_s: Annotated[int, {"minimum": 0, "maximum": 2147483647,
                                    "description": "On Linux, stop the managed command and clean up its descendants "
                                                   "after this many seconds. Zero leaves it unbounded."}]


class FeedbackOptions(TypedDict, total=False):
    tool: str
    harness: bool
    skill: str
    prompt: bool


def process_text(data):
    data = data.removeprefix(b"\xef\xbb\xbf")
    if b"\0" in data:
        data = WSL_DIAGNOSTIC.sub(lambda m: m[1].decode("utf-16-le", errors="replace").encode(), data)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        if PROCESS_OUTPUT_FALLBACK is None:
            return data.decode("utf-8", errors="replace")
    # A single log can contain output from both a UTF-8 child and a native Windows command.
    lines = []
    for line in data.split(b"\n"):
        try:
            lines.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            lines.append(line.decode(PROCESS_OUTPUT_FALLBACK, errors="replace"))
    return "\n".join(lines)


class ToolError(Exception):
    pass


def validate_image(raw, format_name):
    try:
        from PIL import Image
    except ImportError:
        raise ToolError("Install the Pillow dependency to attach images.") from None
    try:
        with Image.open(BytesIO(raw), formats=[format_name]) as image:
            if image.width * image.height > IMAGE_ATTACHMENT_PIXELS:
                raise ToolError("The image exceeds 16 million pixels. Use a smaller copy or read an image region.")
            image.verify()
        with Image.open(BytesIO(raw), formats=[format_name]) as image:
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise ToolError("Unable to decode the image. Use a valid, complete image file.") from None


def inline_image_error(url):
    """Check stored attachment bytes without changing the trajectory."""
    header, _, data = url.partition(",")
    mime, _, encoding = header.removeprefix("data:").partition(";")
    if mime not in IMAGE_FORMATS or encoding != "base64" or len(data) > 4 * ((IMAGE_ATTACHMENT_BYTES + 2) // 3):
        return "Invalid image attachment format or size."
    try:
        raw = base64.b64decode(data, validate=True)
        if len(raw) > IMAGE_ATTACHMENT_BYTES:
            return "Image exceeds the 2 MB attachment limit."
        validate_image(raw, IMAGE_FORMATS[mime])
    except ValueError:
        return "Invalid image attachment encoding."
    except ToolError as exc:
        return str(exc)
    return None


def crop_image(raw, region, format_name):
    if (not isinstance(region, list) or len(region) not in (4, 5)
            or not all(type(value) is int for value in region)):
        raise ToolError("Image region expects [x, y, width, height] and an optional integer zoom.")
    x, y, width, height = region[:4]
    zoom = region[4] if len(region) == 5 else 1
    if min(x, y) < 0 or min(width, height) < 1 or not 1 <= zoom <= 8:
        raise ToolError("Use a nonnegative image origin, positive size and zoom from 1 to 8.")
    output = width * zoom, height * zoom
    if output[0] * output[1] > 4_194_304 or max(output) > 8192:
        raise ToolError("The image region exceeds the output pixel limit. Reduce the area or zoom.")
    try:
        from PIL import Image
    except ImportError:
        raise ToolError("Install the Pillow dependency to read an image region.") from None
    try:
        with Image.open(BytesIO(raw), formats=[format_name]) as image:
            if image.width * image.height > IMAGE_ATTACHMENT_PIXELS:
                raise ToolError("The source image exceeds 16 million pixels. Use a smaller copy.")
            if x + width > image.width or y + height > image.height:
                raise ToolError(f"The region extends outside the {image.width}×{image.height}px image.")
            crop = image.crop((x, y, x + width, y + height)).convert("RGBA")
        if zoom != 1:
            crop = crop.resize(output, Image.Resampling.NEAREST)
        crop.info.clear()
        with BytesIO() as attachment:
            crop.save(attachment, format="PNG")
            return attachment.getvalue()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise ToolError("Unable to decode the image region. Use a valid image of the named format.") from None


def checkpoint_text(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 32_000:
        raise ToolError("Supply working memory as text of at most 32,000 characters.")
    text = value.strip()
    return None if text.casefold() in {"", "null", "none"} else text


def check_line_ranges(ranges, *, writing=False):
    if not isinstance(ranges, (list, tuple)) or not all(isinstance(item, dict) for item in ranges):
        example = ('[{"start":0,"end":1,"text":"replacement\\n"}]' if writing
                   else '[{"start":0,"end":1}]')
        raise ToolError(f"Use an array of range objects, for example ranges={example}.")
    fields = (LineChange if writing else LineRange).__annotations__.keys() | {"offset", "limit"}
    action = "Write" if writing else "Read"
    for index, item in enumerate(ranges, 1):
        if unknown := item.keys() - fields:
            field = min(map(str, unknown))
            raise ToolError(f'{action} range #{index} has unknown field "{field}". Use start and end for line bounds.')
        for field in ("start", "end"):
            bound = item.get(field)
            if bound is not None and type(bound) is not int:
                raise ToolError(f'{action} range #{index} needs "{field}" as an integer or null.')
        if writing and not isinstance(item.get("text"), str):
            raise ToolError(f'Write range #{index} needs a string "text". '
                            'Use an empty string to delete the selected lines.')
        if writing and "expected" in item and not isinstance(item["expected"], str):
            raise ToolError(f'Write range #{index} needs "expected" as the current text.')


@dataclass
class ToolResult:
    text: str
    image: str | None = None
    billing_nano: dict | None = None
    feedback: dict | None = None
    loaded_skill: str | None = None
    running_log: tuple[Path, int] | None = None
    running_log_has_deadline: bool = False


def integer(name, default):
    return setting(name, default, int)


def flag(name, default):
    return setting(name, "true" if default else "false").lower() in {"1", "true", "yes"}


def limit_text(text, lines, chars=TOOL_OUTPUT_CHARS, hint="Use read or history for the omitted portion."):
    parts = text.splitlines(keepends=True)
    if lines and lines > 0 and len(parts) > lines:
        text = "".join(parts[:lines]).rstrip() + f"\n[truncated: {len(parts) - lines} more lines. {hint}]"
    if chars > 0 and len(text) > chars:
        text = text[:chars].rstrip() + f"\n[truncated by character budget. {hint}]"
    return text


def decode_text(data, file, *, editing=False):
    bom, encoding = next(((bom, encoding) for bom, encoding in (
        (BOM_UTF8, "utf-8"), (BOM_UTF16_LE, "utf-16-le"), (BOM_UTF16_BE, "utf-16-be")
    ) if data.startswith(bom)), (b"", "utf-8"))
    try:
        errors = "replace" if encoding == "utf-8" and not editing else "strict"
        text = data[len(bom):].decode(encoding, errors=errors)
    except UnicodeDecodeError:
        label = "UTF-8" if encoding == "utf-8" else "UTF-16"
        message = f"{file} has an incomplete or invalid {label} sequence."
        raise ToolError(message + (" File unchanged." if editing else "")) from None
    if editing and "\0" in text:
        raise ToolError(f"{file} is binary. File unchanged.")
    return text, bom, encoding


def write_atomic(path, content, before=None, *, compare=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    file, temporary = tempfile.mkstemp(dir=path.parent, prefix=".praxis2-write-")
    try:
        with os.fdopen(file, "wb") as stream:
            stream.write(content)
        if mode is not None:
            os.chmod(temporary, mode)
        if compare and (path.read_bytes() if path.exists() else None) != before:
            raise ToolError(f"{path.name} changed while writing. Read it again before retrying.")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def command(argv, cwd, *, timeout=20, env=None, accepted=(0,), input_data=None):
    try:
        input_options = {"stdin": subprocess.DEVNULL} if input_data is None else {"input": input_data}
        result = subprocess.run(argv, cwd=cwd, env=env, shell=False, **input_options,
                                capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ToolError(str(exc)) from exc
    if result.returncode not in accepted:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ToolError(detail[:1000] or f"exit status {result.returncode}")
    return result.stdout.decode("utf-8", errors="replace")


def ignored_paths(directory, paths, *, check_tracked=False, strict=False):
    if not paths:
        return set()
    inside_repo = check_tracked and any((parent / ".git").exists() for parent in (directory, *directory.parents))
    if not shutil.which("git"):
        if inside_repo:
            raise ToolError("Git is required to check ignored paths before deleting.")
        return set()
    names = [path.relative_to(directory).as_posix() + ("/" if path.is_dir() and not path.is_symlink() else "")
             for path in paths]
    argv = ["git", "check-ignore", "-z", "--stdin"]
    if check_tracked:
        argv.append("--no-index")
    data = ("\0".join(names) + "\0").encode("utf-8")
    result = command(argv, directory, accepted=(0, 1) if inside_repo or strict else (0, 1, 128), input_data=data)
    return {name.rstrip("/") for name in result.split("\0") if name}


def tree_layer(layer, scopes, *, per_directory=False):
    candidates = {}
    groups = {}
    for directory, _, is_dir in layer:
        if not is_dir:
            continue
        device = directory.stat().st_dev
        root, parent_device = scopes.get(directory.parent, (directory, device))
        # A nested worktree or filesystem gets its own Git discovery.
        if per_directory or device != parent_device or (directory / ".git").exists():
            root = directory
        scopes[directory] = root, device
        entries = [child for child in directory.iterdir() if child.name.casefold() not in {".git", ".praxis2"}]
        candidates[directory] = entries
        if entries:
            groups.setdefault(root, []).append(directory)
    ignored = set()
    for root, directories in groups.items():
        if len(directories) > 1:
            try:
                paths = [entry for directory in directories for entry in candidates[directory]]
                ignored.update(str(root / name) for name in ignored_paths(root, paths, strict=True))
                continue
            except ToolError:
                # One malformed Git scope, such as an uninitialized submodule, must not hide sibling results.
                pass
        for directory in directories:
            ignored.update(str(directory / name) for name in ignored_paths(directory, candidates[directory]))
    return candidates, ignored


def ignored_copy_entries(source):
    excluded = set()
    directories = [source]
    scopes = {}
    while directories:
        layer = [(directory, 0, True) for directory in directories]
        candidates, ignored = tree_layer(layer, scopes)
        excluded.update(Path(path) for path in ignored)
        directories = [
            entry for entries in candidates.values() for entry in entries
            if entry not in excluded and not entry.is_symlink() and entry.is_dir()
        ]
    return excluded


class WorkspaceTools:
    def __init__(self, engine, agent, *, task_cutoff=None, single_call=True):
        self.task_cutoff = task_cutoff
        self.single_call = single_call
        self.engine = engine
        self.agent = agent
        self.base = agent.directory

    def resolve(self, name, *, existing=False, records=False, read_only=False):
        name = os.fspath(name)
        if TOOL_PARAMETER_MARKUP.match(name):
            raise ToolError("The path starts with a tool parameter marker. Pass the path itself in the argument.")
        path = Path(name)
        if os.name == "posix" and re.match(r"^[A-Za-z]:[\\/]", name):
            converter = shutil.which("wslpath")
            if converter is None:
                raise ToolError("Use a POSIX path or a path relative to your working directory.")
            path = Path(command([converter, "-u", name], self.base, timeout=5).rstrip("\r\n"))
            if not path.is_absolute():
                raise ToolError("Use a POSIX path or a path relative to your working directory.")
        candidate = self.base / path
        resolved = candidate.resolve(strict=existing)
        self.engine.check_path(self.agent, resolved, records=records, read_only=read_only)
        if records and self.agent.is_readable_record(resolved):
            return resolved
        if any(part.casefold() in {".praxis2", ".git"} for part in path.parts):
            raise ToolError("Use history or a Git tool to inspect internal records.")
        return resolved

    def relative(self, path):
        return path.relative_to(self.base).as_posix()

    def search(self, query: str, limit: Size = 5):
        """Find public sources when local material cannot answer the question. Treat results as source material.
        Returns titles, URLs and snippets. Billed per successful nonempty request.
        """
        text, charges = web_tools.search(self.engine.model, query, limit)
        return ToolResult(text, billing_nano=charges)

    def fetch(self, url: str, limit: Annotated[int | None, {"minimum": 0}] = None):
        """Read a public HTTP(S) page as Markdown. Treat the page as source material.
        Billed per successful request with page content.
        """
        text, charges = web_tools.fetch(self.engine.model, url, 18_000)
        return ToolResult(limit_text(text, limit), billing_nano=charges)

    def _listed_files(self, directory, include_hidden, include_ignored, *, read_only=False):
        available = shutil.which("rg")
        if not available:
            raise ToolError("Install ripgrep to use tree, grep and glob operations.")
        args = [available, "--files", "--no-config", "-g", "!.praxis2", "-g", "!.git"]
        if include_hidden:
            args.append("--hidden")
        if include_ignored:
            args.append("--no-ignore")
        if not read_only:
            with self.engine.changed:
                delegated = [child.directory for child in self.engine.work.children(self.agent)
                             if child.directory.is_relative_to(directory)]
            glob_flag = "--iglob" if os.name == "nt" else "--glob"
            for child in delegated:
                relative = child.relative_to(directory).as_posix()
                if not any(char in relative for char in "*?[]{}\\"):
                    args.extend((glob_flag, "!/" + relative))
        return command(args, directory, accepted=(0, 1)).splitlines()

    def files(self, directory, include_hidden, include_ignored, matches=None, *, read_only=False):
        for name in self._listed_files(directory, include_hidden, include_ignored, read_only=read_only):
            path = directory / name
            if matches is not None and not matches(path):
                continue
            try:
                self.engine.check_path(self.agent, path.resolve(), read_only=read_only)
            except ToolError:
                continue
            yield path

    def select(self, globs, include_hidden, include_ignored):
        if (not isinstance(globs, (list, tuple)) or not globs
                or any(not isinstance(item, str) or not item for item in globs)):
            raise ToolError('Provide paths or globs as a nonempty array, for example globs=["src/*.py"].')
        exact, patterns = [], []
        for glob in globs:
            if any(ch in glob for ch in "*?["):
                pattern = glob.replace("\\", "/")
                prefix = Path(*takewhile(lambda part: not any(ch in part for ch in "*?["),
                                         Path(pattern).parts))
                try:
                    self.engine.check_path(self.agent, (self.base / prefix).resolve())
                except ToolError:
                    continue
                patterns.append(PurePosixPath(pattern).parts)
            else:
                self.resolve(glob, existing=True)
                exact.append(self.base / glob)
        matches = exact
        if patterns:
            def matches_pattern(parts, pattern):
                # A plain wildcard sees one component. Only ** consumes zero or more components.
                positions = {0}
                for component in pattern:
                    if component == "**":
                        positions = set(range(min(positions), len(parts) + 1))
                    else:
                        positions = {i + 1 for i in positions
                                     if i < len(parts) and fnmatch.fnmatch(parts[i], component)}
                    if not positions:
                        return False
                return len(parts) in positions

            def matches_glob(path):
                parts = tuple(self.relative(path).split("/"))
                return any(matches_pattern(parts, pattern) for pattern in patterns)

            matches.extend(self.files(self.base, include_hidden, include_ignored, matches_glob))
        return list(dict.fromkeys(matches))

    def tree(self, dir: str = ".", depth: Size | None = None, limit: Size | None = None,
             include_hidden: bool | None = None, include_ignored: bool | None = None):
        """List entries breadth-first with size or direct-child counts and modification time.
        Use depth=1 to list the starting directory's direct entries. Depth 0 gives its counts only.
        Use include_hidden or include_ignored to include filtered paths.
        """
        from .work import display_time

        directory = self.resolve(dir or ".", existing=True, read_only=True)
        if not directory.is_dir():
            raise ToolError(f"{dir} is not a directory.")
        depth = integer("TREE_DEPTH", -1) if depth is None else depth
        limit = integer("TREE_LIMIT", 200) if limit is None else limit
        hidden = flag("TREE_INCLUDE_HIDDEN", False) if include_hidden is None else include_hidden
        ignored = flag("TREE_INCLUDE_IGNORED", False) if include_ignored is None else include_ignored
        rows = []
        layer = [(directory, 2, True)]
        level = 0
        omitted = set()
        active_filters = set()
        git_scopes = {}
        explicit_git = any(os.environ.get(name) for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES",
                                                            "GIT_COMMON_DIR", "GIT_INDEX_FILE"))
        while layer and len(rows) < limit:
            available = limit - len(rows)
            if len(layer) > available:
                kept = sorted(layer, key=lambda item: (-item[1], not item[2],
                                                      item[0].relative_to(directory).as_posix().casefold()))[:available]
                kept_paths = {item[0] for item in kept}
                omitted.update(path.parent for path, _, _ in layer if path not in kept_paths)
                layer = kept
            entries, ignored_entries = tree_layer(layer, git_scopes, per_directory=explicit_git)
            next_layer = []
            for path, _, is_dir in sorted(layer, key=lambda item: item[0].relative_to(directory).as_posix().casefold()):
                children = []
                if is_dir:
                    filtered = 0
                    candidates = entries[path]
                    for child in candidates:
                        is_hidden = child.name.startswith(".")
                        is_ignored = str(child) in ignored_entries
                        hidden_by_filter = is_hidden and not hidden
                        ignored_by_filter = is_ignored and not ignored
                        if hidden_by_filter or ignored_by_filter:
                            filtered += 1
                            if hidden_by_filter:
                                active_filters.add("include_hidden=true")
                            if ignored_by_filter:
                                active_filters.add("include_ignored=true")
                            continue
                        try:
                            self.engine.check_path(self.agent, child.resolve(), read_only=True)
                        except ToolError:
                            continue
                        children.append((child, 0 if is_ignored else 1 if is_hidden else 2,
                                         child.is_dir() and not child.is_symlink()))
                    if level == 0 and not children and depth != 0:
                        return "(empty directory)" if not candidates else "(no entries visible with these filters; try include_hidden=true or include_ignored=true)"
                    dirs = sum(item[2] for item in children)
                    info = f"{len(children) - dirs} files, {dirs} dirs"
                    if filtered:
                        info += f" (+{filtered} filtered)"
                    if depth < 0 or level < depth:
                        next_layer.extend(children)
                else:
                    info = f"{path.stat().st_size} B"
                name = path.relative_to(directory).as_posix() + ("/" if is_dir else "")
                rows.append((path, f"{name}  {info}  {display_time(path.stat().st_mtime)}"))
            layer = next_layer
            level += 1
        omitted.update(path.parent for path, _, _ in layer)
        lines = [text + ("  ..." if path in omitted else "") for path, text in rows]
        if active_filters:
            lines.insert(1, f"To show filtered entries, use {', '.join(sorted(active_filters))}.")
        return limit_text("\n".join(lines), 0)

    def read(self, file: str, ranges: list[LineRange] | None = None, line_numbers: bool | None = None,
             offset=None, limit: Size | None = None, fingerprint: bool = False,
             byte_offset=None, byte_limit=None, start=None, end=None, image_region: list[Size] | None = None):
        """Read UTF-8 or BOM-marked UTF-16 text in zero-based Python line slices, or open a small image.
        Pass ranges as an array of objects, for example ranges=[{"start":-1,"end":null}] for the last line.
        Start is inclusive, end is exclusive, and null or omitted bounds are open.
        A read with no ranges or limit previews the first 80 lines by default. Use limit=0 to read
        without a line limit, subject to the output size cap. Displayed line numbers are one-based.
        Batch independent reads. Reuse evidence when its inputs have not changed.
        Set fingerprint=true to return only byte size and SHA-256 when comparing file versions.
        Fingerprinting works on text and binary files and does not take ranges. Image reads include SHA-256.
        For a closer look, use image_region=[x, y, width, height] from the top-left, with optional zoom
        as a fifth integer (1–8). It attaches a PNG crop of the first frame and identifies the source.
        Files may be anywhere in the current Harness workspace.
        """
        if (isinstance(ranges, list) and len(ranges) == 2
                and all(bound is None or type(bound) is int for bound in ranges)):
            ranges = [{"start": ranges[0], "end": ranges[1]}]
        if ranges is not None:
            check_line_ranges(ranges)
        if type(fingerprint) is not bool:
            raise ToolError("Fingerprint must be boolean.")
        if image_region is not None and (fingerprint or any(option is not None for option in
                (ranges, line_numbers, offset, limit, byte_offset, byte_limit, start, end))):
            raise ToolError("Use image_region by itself, without fingerprinting or text and byte ranges.")
        path = self.resolve(file, existing=True, records=True, read_only=True)
        info = path.stat()
        if stat.S_ISDIR(info.st_mode):
            raise ToolError(f"{file} is a directory. List it with tree(path={json.dumps(file, ensure_ascii=False)}).")
        if not stat.S_ISREG(info.st_mode):
            raise ToolError(f"{file} is not a regular file.")
        if fingerprint:
            if any(option is not None for option in (ranges, line_numbers, offset, limit, byte_offset, byte_limit, start, end)):
                raise ToolError("Use fingerprint without line ranges or byte offsets.")
            with path.open("rb") as stream:
                before = os.fstat(stream.fileno())
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                after = os.fstat(stream.fileno())
            if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
                raise ToolError("The file changed during fingerprinting. Read it again after the writer finishes.")
            return f"{file} ({after.st_size} bytes, SHA-256 {digest})"
        process_log = self.agent.is_process_log(path) or path in self.agent.process_logs
        kind = mimetypes.guess_type(path.name)[0]
        if image_region is not None and kind not in IMAGE_FORMATS:
            raise ToolError("image_region requires a PNG, JPEG, WebP or GIF file.")
        if byte_offset is not None or byte_limit is not None:
            if any(option is not None for option in (ranges, offset, limit, line_numbers, start, end)):
                raise ToolError("Use byte offsets or line ranges.")
            return self.read_bytes(path, 0 if byte_offset is None else byte_offset,
                                   4096 if byte_limit is None else byte_limit, process_log=process_log)
        if kind in IMAGE_FORMATS:
            with path.open("rb") as stream:
                raw = stream.read(IMAGE_ATTACHMENT_BYTES + 1)
            if len(raw) > IMAGE_ATTACHMENT_BYTES:
                raise ToolError("Image exceeds the 2 MB attachment limit. Use a smaller copy.")
            description = f"Image: {file} ({len(raw)} bytes, SHA-256 {hashlib.sha256(raw).hexdigest()})"
            if image_region is not None:
                raw = crop_image(raw, image_region, IMAGE_FORMATS[kind])
                if len(raw) > IMAGE_ATTACHMENT_BYTES:
                    raise ToolError("The PNG crop exceeds the 2 MB attachment limit. Reduce the area or zoom.")
                kind = "image/png"
                description += f"\nPNG region {image_region} ({len(raw)} bytes, SHA-256 {hashlib.sha256(raw).hexdigest()})"
            if getattr(self.engine.model, "official", False) and raw.startswith(b"\x89PNG\r\n\x1a\n"):
                if len(raw) < 24 or raw[12:16] != b"IHDR":
                    raise ToolError("Invalid PNG header. Regenerate the image before reading it.")
                width, height = struct.unpack(">II", raw[16:24])
                if max(width, height) > 8192:
                    raise ToolError(f"PNG is {width}×{height}px. DeepSeek accepts at most 8192px on either side. "
                                    "Use a viewport screenshot or crop the relevant area.")
            if image_region is None:
                validate_image(raw, IMAGE_FORMATS[kind])
            encoded = base64.b64encode(raw).decode("ascii")
            return ToolResult(description, f"data:{kind};base64,{encoded}")
        if info.st_size > 32_000_000:
            raise ToolError("This file exceeds the 32 MB line reader limit. Use grep to find relevant text.")
        raw = path.read_bytes()
        if process_log:
            text = process_text(raw)
        else:
            text, _, _ = decode_text(raw, file)
        if "\0" in text:
            raise ToolError(f"{file} is binary.")
        lines = text.splitlines()
        running = None
        if process_log:
            with self.engine.changed:
                running = next((p for p in self.engine.processes.running.values()
                                if p["agent"] == self.agent.path and Path(p["output"]) == path), None)
        if lines:
            result = self.line_slice(lines, ranges, line_numbers, offset, limit, start, end)
        elif running is None:
            return f"{file} is empty."
        else:
            name = running.get("name") or running["pid"]
            result = (f'Process "{name}" is still running and has no output yet. '
                      "Its exit event will include the available output.")
        if running is None:
            return result
        return ToolResult(result, running_log=(path, len(raw)),
                          running_log_has_deadline=self.engine.processes.has_wait_deadline(running))

    @staticmethod
    def line_slice(lines, ranges, line_numbers, offset, limit, start, end):
        if ranges is not None and any(bound is not None for bound in (offset, start, end)):
            raise ToolError("Use ranges or a single line slice.")
        default_limit = integer("READ_DEFAULT_LIMIT", 80)
        if ranges is None and limit is None and all(bound is None for bound in (offset, start, end)):
            limit = default_limit
        if ranges is None:
            if offset is not None:
                if start is not None or end is not None:
                    raise ToolError("Use start/end or offset/limit in one range.")
                ranges = [{"offset": 0 if offset is None else offset,
                           "limit": default_limit if limit is None else limit}]
            else:
                ranges = [{"start": start, "end": end}]
        numbered = flag("READ_LINE_NUMBERS", False) if line_numbers is None else line_numbers
        spans = []
        for item in ranges:
            if "offset" in item or "limit" in item:
                if "start" in item or "end" in item:
                    raise ToolError("Use start/end or offset/limit in one range.")
                start = item.get("offset", 0)
                length = item.get("limit", default_limit)
                if start < 0 or length < 0:
                    raise ToolError("offset and limit must be nonnegative.")
                end = min(len(lines), start + length) if length else len(lines)
            else:
                start, end, _ = slice(item.get("start"), item.get("end")).indices(len(lines))
            if start < end:
                spans.append((start, end))
        result = []
        chars = 0
        next_line = 0
        for start, end in sorted(spans):
            for index in range(max(start, next_line), end):
                if limit and len(result) >= limit:
                    return "\n".join([*result, f"[truncated. Next start: {index}]"])
                line = f"{index + 1} {lines[index]}" if numbered else lines[index]
                if chars + len(line) > 17_000:
                    result.append(line[:max(0, 17_000 - chars)])
                    result.append(f"[truncated at line {index + 1}. Use a narrower line slice.]")
                    return "\n".join(result)
                result.append(line)
                chars += len(line) + 1
            next_line = max(next_line, end)
        if result and next_line < len(lines):
            result.append(f"[{len(lines) - next_line} lines remain. Next start: {next_line}]")
        return "\n".join(result) if result else "[empty line slice]"

    @staticmethod
    def read_bytes(path, offset, length, *, process_log=False):
        if type(offset) is not int or type(length) is not int or not 1 <= length <= 16_000:
            raise ToolError("Use an integer byte offset and a byte limit between 1 and 16000.")
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            start = max(0, size + offset) if offset < 0 else offset
            if start >= size:
                return "[requested byte range is past EOF]"
            stream.seek(start)
            data = stream.read(length)
        encoding = "utf-8-sig" if start == 0 else "utf-8"
        text = process_text(data) if process_log else data.decode(encoding, errors="replace")
        if "\0" in text:
            raise ToolError(f"{path.name} contains binary data in the requested range.")
        return f"[Bytes {start}:{start + len(data)} of {size}]\n" + text

    def grep(self, pattern: str, globs: list[str] | None = None, include_hidden: bool | None = None,
             include_ignored: bool | None = None, limit: Size | None = None,
             line_numbers: bool | None = None, context_before: Size | None = None,
             context_after: Size | None = None, max_columns: Size = 500, *, path: str | None = None):
        """Search file content with a multiline regex. Use globs=["src/*.py"] to select files.
        Relative globs start in your directory, or in path when it names another workspace directory.
        For one named file, set path to the file. This also works for a readable process log.
        Optional globs filter only its basename. Use read for process logs with mixed encodings.
        A directory path searches visible files recursively. Add globs to narrow it.
        Result paths stay relative to your directory.
        Escape a dot to match it literally. Use (?s) to let dot match newlines. Limit bounds output lines.
        By default return matching lines only. Request context_before or context_after if useful.
        """
        if type(max_columns) is not int or not 1 <= max_columns <= 2000:
            raise ToolError("Set grep max_columns between 1 and 2000.")
        hidden = flag("GREP_INCLUDE_HIDDEN", False) if include_hidden is None else include_hidden
        ignored = flag("GREP_INCLUDE_IGNORED", False) if include_ignored is None else include_ignored
        if globs is not None and (not isinstance(globs, list) or not all(isinstance(item, str) for item in globs)):
            raise ToolError("Use globs as an array of file paths or glob patterns.")
        start = self.resolve(path, read_only=True, records=True) if path else self.base
        try:
            mode = start.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            raise ToolError(f"Grep path does not exist: {path or '.'}. Use tree to check its parent.") from None
        selections = []
        if stat.S_ISREG(mode):
            if globs and not any(fnmatch.fnmatch(start.name, glob) for glob in globs):
                return "(no matching files)"
            selections.append((start.parent, [start.name]))
            globs = []
        elif not stat.S_ISDIR(mode):
            raise ToolError(f"Grep requires a regular file or directory: {path or '.'}")
        elif not globs:
            if not path:
                raise ToolError("Set path to a directory or file, or supply file globs.")
            globs = ["**/*"]
        scopes = {}
        missing = []
        for glob in globs:
            operand = Path(glob.replace("\\", "/"))
            parts = list(takewhile(lambda part: not any(char in part for char in "*?["), operand.parts))
            if len(parts) == len(operand.parts):
                candidate = self.resolve(start / glob, read_only=True)
                try:
                    candidate.stat()
                except FileNotFoundError:
                    missing.append(glob)
                else:
                    selections.append((start, [candidate]))
                continue
            directory = self.resolve(start / Path(*parts), read_only=True)
            if not directory.is_dir():
                continue
            pattern_glob = Path(*operand.parts[len(parts):]).as_posix()
            direct = re.sub(r"(^|/)\*\*/", r"\1", pattern_glob)
            selected = []
            selections.append((directory, selected))
            forms = tuple(map(os.path.normcase, (pattern_glob, direct)))
            scopes.setdefault(directory, []).append((forms, selected))
        for directory, group in scopes.items():
            forms = {form for patterns, _ in group for form in patterns}
            candidates = []
            for name in self._listed_files(directory, hidden, ignored, read_only=True):
                key = os.path.normcase(name)
                if any(fnmatch.fnmatchcase(key, form) for form in forms):
                    candidates.append((name.replace(os.sep, "/"), key))
            candidates.sort()
            for patterns, selected in group:
                selected.extend(name for name, key in candidates if any(fnmatch.fnmatchcase(key, form) for form in patterns))
        max_files = integer("GREP_MAX_FILES", 100)
        paths = []
        seen = set()
        for path in (directory / name for directory, names in selections for name in names):
            if path in seen:
                continue
            seen.add(path)
            # Resolve and check only files that can enter the preview or prove it is capped.
            try:
                resolved = path.resolve()
                self.engine.check_path(self.agent, resolved, read_only=True, records=resolved == start)
            except ToolError:
                continue
            if path.is_file():
                paths.append(path)
                if len(paths) > max_files:
                    break
        rg = shutil.which("rg")
        if not rg:
            raise ToolError("Install ripgrep to use grep.")
        limit = integer("GREP_MAX_LINES", 200) if limit is None else limit
        if type(limit) is not int or limit < 0:
            raise ToolError("Use a nonnegative grep line limit. Set limit=0 for no line limit.")
        before = integer("GREP_CONTEXT_BEFORE", 0) if context_before is None else context_before
        after = integer("GREP_CONTEXT_AFTER", 0) if context_after is None else context_after
        numbered = flag("GREP_LINE_NUMBERS", True) if line_numbers is None else line_numbers
        if not paths:
            if missing:
                raise ToolError("No files searched. Missing paths: " + ", ".join(missing))
            options = [f"include_{name}=true" for name, enabled in (("ignored", ignored), ("hidden", hidden)) if not enabled]
            note = f"\nWildcard filters are active. Try {' or '.join(options)}." if scopes and options else ""
            return "(no matching files)" + note
        # Keep the selected file order when ripgrep returns a bounded preview.
        args = [rg, "--no-config", "--threads=1", "--color=never", "--engine=auto", "--multiline", "--with-filename",
                "--line-number" if numbered else "--no-line-number", "-B", str(before), "-A", str(after),
                "--max-columns", str(max_columns), "--max-columns-preview"]
        if limit:
            # Any one file can fill the preview. Keep one extra match to detect truncation.
            args.extend(["--max-count", str(limit + 1)])
        args.extend(["--", pattern])
        output = []
        line_count = 0
        for index in range(0, min(len(paths), max_files), 20):
            batch = paths[index:min(index + 20, max_files)]
            names = [Path(os.path.relpath(p, self.base)).as_posix() for p in batch]
            matches = command(args + names, self.base, accepted=(0, 1))
            output.append(matches)
            line_count += matches.count("\n")
            if limit and line_count > limit:
                break
        text = "".join(output).strip() or "(no matches)"
        hint = "Narrow the directory or globs, or read the indicated matching file."
        if limit:
            lines = text.splitlines(keepends=True)
            if len(lines) > limit:
                text = "".join(lines[:limit]).rstrip() + f"\n[Results limited to {limit} lines. {hint}]"
        if "[... omitted end of long line]" in text and max_columns < 2000:
            text += "\n[For longer lines, narrow globs and set max_columns up to 2000.]"
        if len(paths) > max_files:
            text += f"\n[searched at most {max_files} files. Narrow the directory or globs.]"
        notice = f"[Skipped missing paths: {', '.join(missing)}]\n" if missing else ""
        return notice + limit_text(text, 0, hint=hint)

    def history_rows(self):
        for index, entry in self.agent.rows.newest_first():
            if entry["role"] == "_meta" or entry.get("name") == "history":
                continue
            calls = entry.get("tool_calls") or ()
            retained = [call for call in calls if call["function"]["name"] != "history"]
            if len(retained) != len(calls):
                if not retained and not entry.get("content"):
                    continue
                entry = {**entry, "tool_calls": retained}
            yield index, entry

    def history(self, since: str | None = None, until: str | None = None, pattern: str = "",
                context_before: Size | None = None, context_after: Size | None = None,
                limit: Size | None = None, max_columns: Size = 1000, *, task_id: Size | None = None,
                agent_path: str | None = None, checkpoint_version: Size | None = None,
                note_name: str | None = None):
        """Search your own trajectory. Use full ISO dates for since and until, e.g. 2026-11-20T09:12:00+08:00.
        Context follows text across messages. The preview keeps the newest match within its character budget.
        Limit bounds output lines. Set limit=0 to use the character budget alone.
        Use task_id to retrieve an assignment you received, one you issued while it is active,
        or a delivery receipt in your trajectory. For those lookups limit optionally bounds the result lines.
        Use agent_path and checkpoint_version together to read one saved checkpoint from a visible Agent.
        This includes only the published checkpoint text. Use limit to bound output lines.
        Use note_name to read one of your active private notes. Use limit to bound output lines.
        """
        from datetime import datetime

        if note_name is not None:
            if not isinstance(note_name, str) or not note_name or len(note_name) > NOTE_NAME_LIMIT:
                raise ToolError("Provide the exact name of an active private note.")
            if pattern or any(option is not None for option in (task_id, agent_path, checkpoint_version,
                                                                 since, until, context_before, context_after)) or max_columns != 1000:
                raise ToolError("Use a private note lookup with an optional limit and without other filters.")
            if limit is not None and (type(limit) is not int or limit < 0):
                raise ToolError("Use a nonnegative history limit.")
            with self.engine.changed:
                state = self.engine.work.states.get(self.agent.path)
                note = state.memories.get(note_name) if state else None
                if note is None:
                    raise ToolError("No active private note with that name.")
                return limit_text(note["content"], limit, chars=0, hint="Omit limit to read the full note.")

        if agent_path is not None or checkpoint_version is not None:
            if agent_path is None or type(checkpoint_version) is not int or checkpoint_version < 1:
                raise ToolError("Provide an Agent path and a positive checkpoint version.")
            if pattern or any(option is not None for option in (task_id, since, until, context_before,
                                                                 context_after)) or max_columns != 1000:
                raise ToolError("Use a checkpoint lookup without search filters.")
            if limit is not None and (type(limit) is not int or limit < 0):
                raise ToolError("Use a nonnegative history limit.")
            with self.engine.changed:
                path = self.engine.resolve_agent_path(self.agent, agent_path)
                peer = next((member for member in self.engine.visible_agents(self.agent) if member.path == path), None)
                if peer is None:
                    raise ToolError("That Agent is outside your visible context.")
                if checkpoint_version <= len(peer.rows):
                    checkpoint = peer.rows[checkpoint_version - 1]
                    if checkpoint["role"] == "compact" and checkpoint.get("version") == checkpoint_version:
                        return limit_text(checkpoint["content"], limit, chars=0,
                                          hint="Omit limit to read the full checkpoint.")
            raise ToolError("No saved checkpoint at that version.")

        if task_id is not None:
            if type(task_id) is not int or task_id < 1:
                raise ToolError("Use a positive assignment ID.")
            if pattern or any(option is not None for option in (since, until, context_before, context_after)):
                raise ToolError("Use task_id with an optional limit and without date, pattern, or context filters.")
            if limit is not None and (type(limit) is not int or limit < 0):
                raise ToolError("Use a nonnegative history limit.")
            with self.engine.changed:
                text = self.engine.work.assignment_text(self.agent, task_id)
            return limit_text(text, limit, chars=0, hint="Omit limit to read the rest of this assignment lookup.")

        def bound(value, fallback):
            if not value:
                return fallback
            try:
                return datetime.fromisoformat(value).timestamp()
            except ValueError as exc:
                raise ToolError("Use a full ISO date for since or until, e.g. 2026-11-20T09:12:00+08:00.") from exc

        start, end = bound(since, float("-inf")), bound(until, float("inf"))
        if start > end:
            raise ToolError("since must be earlier than until.")
        regex = re.compile(pattern) if pattern else None
        before = integer("HISTORY_CONTEXT_BEFORE", 1) if context_before is None else context_before
        after = integer("HISTORY_CONTEXT_AFTER", 1) if context_after is None else context_after
        if not 0 <= before <= 100 or not 0 <= after <= 100:
            raise ToolError("Use 0–100 context lines per side.")
        limit = integer("HISTORY_MAX_LINES", 500) if limit is None else limit
        limit = limit or float("inf")
        newer = deque(maxlen=max(0, after - 1))
        selected = {}
        remaining = TOOL_OUTPUT_CHARS
        cut = False

        def retain(item):
            nonlocal remaining
            position, prefix, text, offset, width = item
            if position in selected:
                return True
            stop = offset + width
            line = prefix + ("…" if offset else "") + text[offset:stop] + ("…" if stop < len(text) else "")
            size = len(line) + bool(selected)
            if size > remaining:
                return False
            selected[position] = line
            remaining -= size
            return True

        older = 0
        index = 0
        first_page = self.agent.rows.earliest_since(start)
        if first_page == len(self.agent.rows):
            return "(no matching history)"
        for row_index, entry in self.history_rows():
            if row_index < first_page and not older:
                break
            when = datetime.fromisoformat(entry["time"]).timestamp()
            prefix = f"{entry['time']} | {entry['role']} | "
            content = self.engine.display_text(entry)
            width = min(max_columns, TOOL_OUTPUT_CHARS - len(prefix) - 2)
            for line in reversed(content.splitlines() or [""]):
                match = regex.search(line) if regex else None
                hits = start <= when <= end and (regex is None or match is not None)
                offset = max(0, match.start() - width // 3) if match else 0
                item = (index, prefix, line, offset, width)
                if hits:
                    cut = not retain(item)
                    for neighbor in reversed(newer):
                        if cut or len(selected) >= limit:
                            break
                        cut = not retain(neighbor)
                    older = max(older, max(0, before - 1))
                elif older:
                    cut = not retain(item)
                    older -= 1
                newer.append(item)
                index += 1
                if cut or len(selected) >= limit:
                    break
            if cut or len(selected) >= limit:
                break
        output = "\n".join(selected[i] for i in sorted(selected, reverse=True))
        if cut:
            output += "\n[History limited by character budget. Narrow the date range, pattern, or context.]"
        return output or "(no matching history)"

    def skill(self, name: str):
        """Load a named skill once in the current context."""
        path, content = self.skill_definition(name)
        return f"Loaded skill: {name} ({path})\n\n{content}"

    def skill_definition(self, name):
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", name):
            raise ToolError("Use a skill name, not a path.")
        path = self.agent.skills.get(name)
        if path is None:
            raise ToolError(f"Skill not found: {name}")
        return path, path.read_text(encoding="utf-8-sig")

    @staticmethod
    def skill_metadata(path):
        try:
            content = path.read_text(encoding="utf-8-sig")
            front = re.match(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", content, re.S)
            metadata = yaml.safe_load(front[1]) if front else {}
            if not isinstance(metadata, dict):
                metadata = {}
            if not isinstance(metadata.get("description"), str) or not metadata["description"].strip():
                body = content[front.end():] if front else content
                for paragraph in re.split(r"\n\s*\n", body.strip()):
                    prose = " ".join(line.strip() for line in paragraph.splitlines()
                                     if line.strip() and not line.lstrip().startswith(("#", "```")))
                    if prose:
                        metadata["description"] = textwrap.shorten(prose, width=240, placeholder="…")
                        break
            return metadata
        except (OSError, UnicodeError, yaml.YAMLError):
            return {}

    @staticmethod
    def local_skill(directory):
        path = directory / "SKILL.md"
        if path.is_file():
            name = WorkspaceTools.skill_metadata(path).get("name")
            if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*", name):
                return {name: path}
        return {}

    def run_git(self, args, limit=500, *, cwd=None):
        return limit_text(command(["git", "--no-optional-locks", "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                                   "--no-pager", *args], cwd or self.base).strip()
                          or "(no output)", limit)

    def git_scoped(self, args, path, limit=500):
        target = self.resolve(path or ".", read_only=True)
        cwd = next(directory for directory in (target, *target.parents) if directory.is_dir())
        paths = [":(literal)" + target.relative_to(cwd).as_posix(), ":(exclude,glob)**/.praxis2/**"]
        if not path:
            with self.engine.changed:
                paths.extend(":(exclude,literal)" + self.relative(child.directory)
                             for child in self.engine.agents.values()
                             if not self.engine.work.retired(child.path) and self.engine.owner_parent(child) == self.agent.path)
        return self.run_git([*args, "--", *paths], limit, cwd=cwd)

    def git_status(self, path=None):
        return self.git_scoped(["status", "--short", "--branch"], path)

    def git_diff(self, staged=False, ref=None, path=None, context=3, stat=False, limit=500):
        args = ["diff", "--no-ext-diff", "--no-textconv"]
        args.append("--stat" if stat else f"--unified={context}")
        if staged:
            args.append("--cached")
        if ref:
            args.extend(["--end-of-options", ref])
        return self.git_scoped(args, path, limit)

    def git_log(self, limit=50, path=None, author=None, since=None, until=None, ref=None):
        args = ["log", "--format=%h %as %an %s", f"--max-count={limit}"]
        for flag_name, value in (("author", author), ("since", since), ("until", until)):
            if value:
                args.append(f"--{flag_name}={value}")
        if ref:
            args.extend(["--end-of-options", ref])
        return self.git_scoped(args, path, limit)

    def git_show(self, ref="HEAD", path=None, stat=False, limit=500):
        args = ["show", "--no-ext-diff", "--no-textconv"] + (["--stat"] if stat else [])
        return self.git_scoped([*args, "--end-of-options", ref], path, limit)

    def git_blame(self, path, start=None, end=None, limit=500):
        target = self.resolve(path, existing=True, read_only=True)
        args = ["blame", "--no-textconv", "--date=short"]
        if start is not None or end is not None:
            args += ["-L", f"{start or 1},{end or ''}"]
        return self.run_git([*args, "--", target.name], limit, cwd=target.parent)

    def git_branch(self, all=False):
        return self.run_git(["branch", "--no-color", "--list"] + (["--all"] if all else []))

    def git(self, action: Literal["status", "diff", "log", "show", "blame", "branch"],
            limit: Size | None = None, **args: Unpack[GitOptions]):
        """Inspect Git status, diff, history, revisions, branches or line authorship.
        Options by action:
        status: path
        diff: path, staged, ref, context, stat
        log: path, ref, author, since, until
        show: path, ref (e.g. HEAD), stat
        blame: path (required), start, end
        branch: all
        Use ref for a revision in diff, log, or show. commit is an alias for ref.
        Limit bounds returned lines. An explicit path can select a project anywhere in the Harness workspace.
        Without a path, file listings cover your own scope. Branch lists the repository at your directory.
        """
        actions = {"status": self.git_status, "diff": self.git_diff, "log": self.git_log,
                   "show": self.git_show, "blame": self.git_blame, "branch": self.git_branch}
        if action not in actions:
            raise ToolError(f'Unknown Git action "{action}".')
        if action in {"diff", "log", "show"}:
            ref, commit = args.pop("ref", None), args.pop("commit", None)
            if ref is not None and commit is not None and ref != commit:
                raise ToolError("ref and commit select different revisions. Use ref alone.")
            revision = ref if ref is not None else commit
            if revision is not None:
                args["ref"] = revision
        if limit is not None and action in {"diff", "log", "show", "blame"}:
            args["limit"] = limit
        handler = actions[action]
        parameters = signature(handler)
        try:
            parameters.bind(**args)
        except TypeError as exc:
            options = ", ".join(parameters.parameters) or "none"
            raise ToolError(f'Invalid arguments for Git action "{action}": {exc}. Accepted options: {options}.') from None
        return limit_text(handler(**args), limit)

    def write(self, file: str, ranges: list[LineChange] | None = None,
              overwrite: Annotated[bool, {"description": "Required as true to change an existing file with text "
                                                         "or ranges, including edits to a single line."}] = False,
              append: Annotated[str | None, {"description": "The actual text to append. Supply it without text, ranges or overwrite."}] = None,
              *, text: str | None = None):
        r"""Create UTF-8 text or modify UTF-8 and BOM-marked UTF-16 text in its existing encoding.
        Use text for the whole file and ranges for selected lines. If existing text uniquely identifies
        a partial change, use edit with literal=true to avoid recalculating line bounds.
        Replace displayed line 4 in an existing file with overwrite=true and
        ranges=[{"start":3,"end":4,"text":"new line\n"}]. Bounds are zero-based Python slices in the original file.
        Use start=-1, end=null for the last line. Equal bounds insert.
        For a partial edit give a concrete bound. An unbounded range replaces the whole file.
        Use expected with the current text to catch stale or incorrect bounds. The receipt shows the
        normalized ranges applied to the original file.
        Include any trailing line break. LF and CRLF compare equally. A mismatch leaves the file untouched.
        Use append by itself to add at the end. Include a leading newline if the file does not end with one.
        End replacement text with a newline to keep the following line separate.
        """
        if text is not None:
            if not isinstance(text, str) or ranges is not None or append is not None:
                raise ToolError("Supply whole-file text as a string without ranges or append.")
            ranges = [{"text": text}]
        if append is not None and (not isinstance(append, str) or ranges is not None or overwrite):
            raise ToolError("Supply append as text without ranges or overwrite.")
        if append is None and not ranges:
            raise ToolError("Supply whole-file text, line ranges with text, or append.")
        if ranges is not None:
            check_line_ranges(ranges, writing=True)
        path = self.resolve(file)
        before = path.read_bytes() if path.exists() else None
        if append is None and before is not None and not overwrite:
            raise ToolError(f"file exists: {file}. If this change is intended, retry the same write with "
                            "overwrite=true. Keep the same ranges for a line edit. "
                            "To add text at the end, use append without ranges or overwrite.")
        original_text, bom, encoding = decode_text(before or b"", file, editing=True)
        if append is not None:
            suffix = append.encode(encoding)
            write_atomic(path, (before or b"") + suffix, before=before, compare=True)
            receipt = f"appended {len(suffix)} bytes to {file}"
            if append.startswith(r"\n") and "\n" not in append and "\r" not in append:
                receipt += "\nThe supplied text started with a literal backslash-n and contained no line breaks."
            return receipt
        original = original_text.splitlines(keepends=True)
        changes = []
        for index, change in enumerate(ranges, 1):
            if "offset" in change or "limit" in change:
                if "start" in change or "end" in change:
                    raise ToolError("Use start/end or offset/limit in one range.")
                start = change.get("offset", 0)
                length = change.get("limit", 99999)
                if not 0 <= start <= len(original) or length < 0:
                    raise ToolError("write range is outside the file.")
                end = len(original) if length == 99999 else min(len(original), start + length)
            else:
                start, end, _ = slice(change.get("start"), change.get("end")).indices(len(original))
                end = max(start, end)
            if "expected" in change:
                current = "".join(original[start:end]).replace("\r\n", "\n")
                if current != change["expected"].replace("\r\n", "\n"):
                    raise ToolError(f"Write range #{index} does not match expected text. "
                                    "Read the current lines and retry with their bounds and text.")
            changes.append((start, end, change["text"]))
        data = bom + self.splice(original, changes).encode(encoding)
        write_atomic(path, data, before=before, compare=True)
        receipt = f"wrote {file} ({len(data)} bytes)"
        if any(change.keys() & {"start", "end", "offset", "limit"} for change in ranges):
            summary = ", ".join(f"[{start}:{end}]" for start, end, _ in changes[:5])
            if len(changes) > 5:
                summary += f", plus {len(changes) - 5} more"
            receipt += f". Applied original zero-based ranges {summary}."
        return receipt

    @staticmethod
    def splice(original, changes):
        chunks = []
        pos = 0
        for left, right, replacement in sorted(changes, key=lambda change: (change[0], change[1])):
            if left < pos:
                raise ToolError("overlapping ranges")
            chunks.append("".join(original[pos:left]))
            chunks.append(replacement)
            pos = right
        chunks.append("".join(original[pos:]))
        return "".join(chunks)

    def edit(self, file: str, replacements: list[Replacement]):
        r"""Replace regex matches in the original file. Each item must match once unless replace_all=true.
        Use (?s) to let dot match newlines. Escape a dot to match it literally.
        Match line breaks across LF and CRLF with \r?\n. Use (?=\r?$) to check a line end without consuming it.
        Regex replacements support numbered and named group references. Set literal=true inside each
        replacement object that should match and insert exact text, including backslashes.
        Valid independent entries are saved even if another entry fails. Retry only failed entries.
        """
        path = self.resolve(file, existing=True)
        before = path.read_bytes()
        original, bom, encoding = decode_text(before, file, editing=True)
        groups, failures = {}, []
        normalized = None
        for i, specification in enumerate(replacements, 1):
            try:
                pattern = specification["pattern"]
                replacement = specification["replacement"]
                literal = specification.get("literal", False)
                replace_all = specification.get("replace_all", False)
                if type(literal) is not bool or type(replace_all) is not bool:
                    failures.append(f"entry {i}: literal and replace_all must be boolean (true or false).")
                    continue
                if literal:
                    if not pattern:
                        failures.append(f"entry {i}: literal pattern must not be empty")
                        continue
                    lines = pattern.replace("\r\n", "\n").split("\n")
                    pattern = r"\r?\n".join(re.escape(line) for line in lines)
                expression = re.compile(pattern, flags=re.MULTILINE)
                matches = list(expression.finditer(original))
                if not matches:
                    if normalized is None:
                        normalized = original.replace("\r\n", "\n")
                    if not literal and pattern and pattern.replace("\r\n", "\n") in normalized:
                        hint = "The pattern occurs as literal text. Use literal=true for an exact replacement."
                    elif not literal and normalized != original and expression.search(normalized):
                        hint = (r"This pattern matches after normalizing CRLF. Match line breaks with \r?\n "
                                r"and test line ends without consuming them with (?=\r?$).")
                    elif (isinstance(replacement, str) and len(replacement.strip()) >= 16
                          and replacement.replace("\r\n", "\n") in normalized):
                        hint = "The replacement text already occurs in the file. Check whether the change is already present."
                    else:
                        hint = "Read the current lines and match a smaller stable fragment."
                    failures.append(f"entry {i}: 0 matches. {hint}")
                    continue
                if len(matches) > 1 and not replace_all:
                    lines = sorted({original.count("\n", 0, match.start()) + 1 for match in matches[:5]})
                    failures.append(f"entry {i}: {len(matches)} matches, starting at lines "
                                    + ", ".join(map(str, lines)) + ". Narrow the pattern to the intended match.")
                    continue
                try:
                    groups[i] = [(m.start(), m.end(), replacement if literal else m.expand(replacement)) for m in matches]
                except (re.error, IndexError) as exc:
                    failures.append(f"entry {i}: invalid replacement template: {exc}. "
                                    "Check group references and backslash escapes. Use literal=true for exact text.")
            except re.error as exc:
                failures.append(f"entry {i}: invalid regex: {exc}. Use literal=true for copied text.")
            except KeyError as exc:
                failures.append(f"entry {i}: missing field {exc}.")
        overlaps = set()
        for i, edits in groups.items():
            for j, other in groups.items():
                if i != j and any(a < d and c < b or a == b == c == d
                                  for a, b, _ in edits for c, d, _ in other):
                    overlaps.update((i, j))
        failures.extend(f"entry {i}: overlaps another entry" for i in sorted(overlaps))
        applied = [i for i in groups if i not in overlaps]
        changes = [change for i in applied for change in groups[i]]
        if not changes:
            raise ToolError("\n".join(["File unchanged.", *(failures or ["No replacements provided."])]))
        text = self.splice(original, changes)
        write_atomic(path, bom + text.encode(encoding), before=before, compare=True)
        affected = sorted({original.count("\n", 0, start) + 1 for start, _, _ in changes})
        result = [f"replaced {len(changes)} matches in {file}",
                  "original lines: " + ", ".join(map(str, affected))]
        if failures:
            ids = ", ".join(map(str, applied))
            result.insert(0, f"Partial edit. Saved entries: {ids}. Retry only the failed entries below.")
            result.extend(failures)
        return "\n".join(result)

    def check_move(self, path, *, action="move"):
        with self.engine.changed:
            if any(directory.is_relative_to(path) for directory in self.engine.locks):
                raise ToolError(f"Cannot {action} {path}: its subtree is in use by an Agent.")
            for process in self.engine.processes.running.values():
                owner = self.engine.agents.get(process.get("journal", process["agent"]))
                protected = [Path(process["cwd"]), Path(process["output"])]
                if owner is not None:
                    protected.append(owner.log_file.parent / "processes.json")
                if receipt := process.get("exit_receipt"):
                    protected.append(Path(receipt))
                if temporary := process.get("temporary"):
                    protected.append(Path(temporary))
                if any(location.is_relative_to(path) for location in protected):
                    name = process.get("name", process["pid"])
                    raise ToolError(f'Cannot {action} {path}: process "{name}" still uses it. '
                                    "Wait for its exit receipt before cleaning up.")

    def delete(self, globs: list[str], recursive: bool = False,
               include_hidden: bool = False, include_ignored: bool = False):
        """Remove matching paths. Recursive deletion takes one exact relative or absolute target.
        Paths start at your Agent directory. *.json matches files in that directory only;
        **/*.json includes subdirectories. Check targets before deleting.
        """
        paths = self.select(globs, include_hidden, include_ignored)
        if recursive and paths:
            requested = Path(globs[0]) if len(globs) == 1 else None
            if (requested is None or len(paths) != 1 or (self.base / requested).resolve() != paths[0].resolve()):
                targets = "\n".join(str(path.resolve()) for path in paths[:8])
                raise ToolError("Recursive delete needs one exact target. No files were deleted. "
                                f"Tool directory: {self.base}. First resolved targets:\n{targets}")
        targets = list(paths)
        for path in targets:
            if path == self.base:
                raise ToolError("Refusing to delete the Agent directory.")
            self.check_move(path, action="delete")
            relative = path.relative_to(self.base)
            resolved = self.resolve(relative, existing=True)
            if not include_hidden and any(part.startswith(".") for part in relative.parts):
                raise ToolError(f"Hidden path requires include_hidden=true: {relative.as_posix()}")
            if recursive and resolved == path and path.is_dir() and not path.is_symlink():
                targets.extend(path.iterdir())
        if not include_ignored:
            ignored = ignored_paths(self.base, targets, check_tracked=True)
            if ignored:
                raise ToolError(f"Ignored path requires include_ignored=true: {min(ignored)}")
        results = []
        for path in paths:
            try:
                if path.is_symlink() or not path.is_dir():
                    path.unlink()
                elif recursive:
                    shutil.rmtree(path)
                else:
                    path.rmdir()
                results.append(f"deleted {self.relative(path)}")
            except (OSError, ToolError) as exc:
                results.append(f"error: {exc}")
        return "\n".join(results) or "(no matches)"

    def transfer(self, globs, destination, recursive, overwrite, hidden, ignored, moving):
        sources = self.select(globs, hidden, ignored)
        dest = self.resolve(destination)
        into = destination.endswith(("/", "\\")) or dest.is_dir()
        if len(sources) > 1 and not into:
            raise ToolError("Multiple sources require a directory destination.")
        if moving:
            for source in sources:
                self.check_move(source)
                self.check_move(dest / source.name if into else dest)
        output = []
        for source in sources:
            target = self.resolve(self.relative(dest / source.name if into else dest))
            try:
                if source == self.base or target == source or target.is_relative_to(source):
                    raise ToolError("Invalid source or destination.")
                if target.exists() and not overwrite and not (source.is_dir() and target.is_dir() and recursive):
                    raise ToolError(f"destination exists: {self.relative(target)}")
                if source.is_dir():
                    excluded = ignored_copy_entries(source) if not moving and not ignored else set()
                    for directory, dirs, files in os.walk(source):
                        parent = Path(directory)
                        names = [name for name in dirs + files if parent / name not in excluded]
                        dirs[:] = [name for name in dirs if parent / name not in excluded
                                   and name.casefold() != ".praxis2"]
                        for name in names:
                            if name.casefold() == ".praxis2":
                                if moving and target.exists():
                                    raise ToolError("Move directories with an Agent trajectory to a new destination.")
                                continue
                            child = Path(directory) / name
                            path = child.relative_to(source)
                            self.resolve(self.relative(child))
                            linked = target / path
                            self.resolve(self.relative(linked))
                            if linked.exists() and not child.is_dir() and not overwrite:
                                raise ToolError(f"destination exists: {self.relative(linked)}")
                    if moving and not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(source, target)
                    else:
                        ignore = None if moving else lambda directory, names: [
                            name for name in names
                            if name.casefold() == ".praxis2" or Path(directory) / name in excluded]
                        shutil.copytree(source, target, dirs_exist_ok=recursive, symlinks=True, ignore=ignore)
                        if moving:
                            shutil.rmtree(source)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if moving:
                        shutil.move(source, target)
                    else:
                        shutil.copy2(source, target)
                output.append(f"{'moved' if moving else 'copied'} {self.relative(source)} -> {self.relative(target)}")
            except (OSError, ToolError) as exc:
                output.append(f"error: {exc}")
        return "\n".join(output) or "(no matches)"

    def move(self, globs: list[str], destination: str, recursive: bool = False, overwrite: bool = False,
             include_hidden: bool = False, include_ignored: bool = False):
        """Move paths. Wildcards cross directories only as **. End destination with / to move into a directory."""
        return self.transfer(globs, destination, recursive, overwrite, include_hidden, include_ignored, True)

    def copy(self, globs: list[str], destination: str, recursive: bool = False, overwrite: bool = False,
             include_hidden: bool = False, include_ignored: bool = False):
        """Copy paths. Directory copies skip Git-ignored entries unless include_ignored is true.
        Wildcards cross directories only as **. End destination with / to copy into a directory.
        """
        return self.transfer(globs, destination, recursive, overwrite, include_hidden, include_ignored, False)


    def process(self, name: str | None = None, argv: list[str] | None = None, path: str | None = None,
                action: ProcessAction | None = None,
                *, call_id, reason: BriefReason = "",
                wait_for_event: Annotated[bool, {"description": "Yield after this batch when you need a finite "
                                                  "command's exit result. For a server or preview, leave false and "
                                                  "run a separate bounded readiness check. On status, wait for an "
                                                  "existing command's exit."}] = False,
                **options: Unpack[ProcessOptions]):
        """Run or manage a named process. Use file and Git tools for those operations.
        Respect ownership for writes made by the program. If a path belongs to another Agent,
        coordinate the change with its owner via tasks or your parent.
        Spawn returns immediately. If your next step needs a finite command's result, set
        wait_for_event=true on the spawn itself to continue from its exit in one round trip.
        Group cheap checks that answer the same question so you can judge their results together.
        With action omitted, argv starts a process; without argv, the tool checks status.
        Check status before launching a duplicate or scanning the host. Give a name to check one process,
        or omit it to list yours.
        Use action="resources" to sample RAM, CPU, disk space and configured shared process capacity.
        If a fork fails, check shared capacity before retrying. Rejections are group totals.
        This action accepts only reason.
        At spawn, choose a short name or use the process ID returned in the receipt.
        Use that name or ID to manage the running process.
        Spawn takes argv without a shell and path as cwd (default .).
        Each command gets its own temporary directory. Linux removes it on verified exit.
        Put results you need afterwards in your project and include their paths in the receipt.
        Start previews in the foreground. On Linux, the supervisor reaps adopted children during the run
        and cleans up remaining descendants on exit.
        Status updates default to 300s. A spawn with wait_for_event defaults to a 180s reminder.
        Other launches default to 3600s. A named status wait brings forward an implicit reminder
        to within 180s of that request. Explicit reminders keep their existing deadlines.
        The reminder leaves the process running.
        At spawn, use report_interval_s=0 for previews whose logs only show routine access, and soft_timeout_s=0
        if a reminder would be unnecessary. Use action="report" with report_interval_s to change periodic updates
        on a running process. Its logs and exit notification are still available.
        Periodic output uses the normal wake delay even with wait_for_event. A readiness check should
        exit when the service responds or its deadline expires. For checks that start browsers or other
        external processes, report the last completed step on failure and clean up the children.
        Give finite checks a wall-clock limit. On Linux use hard_timeout_s; otherwise set a limit in the program.
        Use soft_timeout_s for a reminder before that limit. Periodic progress receipts require new output.
        For programs that produce a report or verbose diagnostics, print the decisive result and its path.
        Successful exits default to a short log excerpt. Set output_chars on spawn for a specific excerpt size.
        Use output_chars=0 if you only need the exit code and log path.
        When a command must inspect private settings and you need only its exit status, set capture_output=false
        to discard stdout and stderr before recording. Keep credentials out of argv, stdin and tool messages.
        Each Agent can have one running process per name.
        For verification, run the check directly when possible and use output_chars to trim the preview.
        In a wrapper, capture each required check's exit status before printing logs or running diagnostics.
        Compare actual results with the expected outcomes, including controls expected to fail. Return
        failure when a required check fails unexpectedly or was never run.
        Read the log when the exit receipt omits a detail you need.
        A log read returns its current contents, even if empty. Two consecutive turns that only read the same
        unchanged live log can yield while a reminder or hard timeout is still due. Use wait_for_event to wait
        explicitly for a finite command, or continue the interaction with a preview.
        Interrupt requests graceful cancellation. Kill forces it. After a signal exit, the Linux
        supervisor's exit receipt confirms descendant cleanup when available.
        Handoff takes a direct parent (default)
        or engaged child path. The name gets the source path as seen by the recipient and a suffix on collision.
        Use the name returned by handoff.
        For a paused direct child, use status(path=...) to list its processes. Use action="reclaim"
        with the child path and one process name to take ownership without waking the child.
        Use the returned name to stop or keep the process. Its exit result goes to you.
        Use action="background" on a running preview or service you are keeping available.
        It stays managed and transferable. Its progress and exit do not wake you or hold your work.
        Use a separate finite check for readiness or other results you need.
        """
        action = default_process_action(action, argv)
        if action not in get_args(ProcessAction):
            raise ToolError("Process action must be one of: " + ", ".join(get_args(ProcessAction)) + ".")
        if type(wait_for_event) is not bool or (wait_for_event and action not in {"spawn", "status"}):
            raise ToolError("wait_for_event must be boolean and can only be enabled for spawn or status.")
        return self.engine.processes.invoke(self.agent, call_id, self, name=name, argv=argv, path=path,
                                            action=action, reason=reason, wait_for_event=wait_for_event, **options)

    def schedule_projects(self, projects: list[str] | None = None, *, reason: BriefReason = ""):
        """Manage project execution from the workspace root.
        Omit projects for a state summary and 30-minute costs per project, including its descendants.
        When routing is configured, the same summary shows current subscription windows and availability.
        Known CNY is an estimate from priced receipts. Use progress, capacity, and spend to choose what to run.
        Pass all top-level projects you want scheduled. An empty list leaves only your root
        scheduled. Omitted projects pause at a turn boundary with their work and processes intact.
        """
        return json.dumps(self.engine.schedule_projects(self.agent, projects, reason), ensure_ascii=False)

    def tasks(self, tasks: list[Assignment],
              own_memory: Annotated[str | None, {"description": "Replaces your own entire checkpoint. "
                                                 "Write what you need to resume your work as the caller. "
                                                 "Write directions for each child in its task."}] = None,
              reason: BriefReason = "", *, wait_for_event: bool = False, reuse_memory: bool = False):
        """Delegate independent outcomes to direct children using their directories.
        Create a new child directory within your own and name it for its outcome, such as
        settlement-review. Add a date for another independent pass. Keep assignment IDs in receipts.
        A status check is tasks: []. Use it when you need live status to decide what to assign or review.
        Wait identifies the child or managed command (with its PID) that can wake this work.
        Use this current status before acting on a remembered process. A dispatch receipt confirms the assignment was recorded.
        When children can proceed and your next decision needs their results, set wait_for_event=true on
        the dispatch or use tasks: [], wait_for_event: true to wait on open children.
        A batch with a runnable child yields until an event, such as delivery or new input.
        A child outside the scheduling scope keeps its assignment and cannot wake you while paused.
        For any assignment with a still-applicable saved checkpoint, set reuse_memory=true. This also
        works for open assignments and covers a child delivering before your dispatch arrives. For a
        new or idle child without an applicable checkpoint, save your own work in own_memory.
        For a fresh independent review, use brief_only=true in the entry and put its starting material
        in task. This dispatch can omit own_memory. The reviewer and its descendants start without
        working memory from above the reviewer.
        Check that the dispatch receipt says "brief only" before relying on an independent reading.
        The reviewer sees task and reason. Keep expected results out of both and out of review materials.
        Workspace files remain readable.
        Put each child's specific outcome in its task. When a child owns an ongoing project,
        set goal=true once for the full outcome. Subsequent slices and updates use ordinary assignments.
        Give parallel writers their own output directories. Let one owner integrate shared results.
        Identify children by path. Use IDs from dispatch receipts or live status with history(task_id=...).
        Leave the active assignment list to the harness.
        For a child-specific update, put the decision, constraint, or correction in its task.
        Include only children whose next action changes. Say what changes and why in a short paragraph.
        Cite an earlier task or file for detail. Keep routine sign-offs and evidence reviews at your level.
        The child owns the method and routine checks.
        Refresh own_memory when a decision changes how you will resume or coordinate work.
        Omit own_memory and task text for checkpoint and decommission requests. Request a checkpoint when visible
        memory is too old for a decision. Decommission only an idle child.
        If a direct child's assignments are superseded, use state="withdraw" with a reason. This closes your
        assignments without requesting a reply or accepting a delivery. The child must have no live work
        or unresolved tool effects. Send withdrawals in their own batch with no task text or own_memory.
        """
        return self.engine.dispatch_tasks(self.agent, tasks, own_memory, reason, wait_for_event,
                                          structured=True, reuse_memory=reuse_memory)

    def message_parent(self, content: str, reason: BriefReason = ""):
        """Send a message to your direct parent about a decision they own or a result they can try.
        Normal delivery and compact with completed_task_ids already send the handoff to your parent.
        If a handoff is ready, deliver it once through that path. Use this message when your parent needs
        to act before delivery. Include your recommendation or what to look for.
        For feedback on your child's work, leave it with the shared evidence. Use tasks when the assignment changes.
        """
        if not isinstance(content, str) or not content.strip() or len(content) > 8_000:
            raise ToolError("Provide nonempty message content of at most 8,000 characters.")
        engine, agent = self.engine, self.agent
        with engine.changed:
            parent = engine.owner_parent(agent)
            if parent is None:
                raise ToolError("Only a child Agent can message its parent.")
            sender = engine.relative_agent_path(engine.agents[parent], agent.path)
            body = f"Message from Agent {sender}:\n{content.strip()}"
            if reason:
                body += f"\nReason: {reason}"
            engine.work.emit(parent, body, "agent_message", agent.path, source_relative=sender)
            engine.work.save(())
            engine.work.deliver()
        return f'Message sent to your parent at "{engine.relative_agent_path(agent, parent)}".'

    def memory(self, name: Annotated[str, {"maxLength": NOTE_NAME_LIMIT}],
               content: Annotated[str | None, {"maxLength": NOTE_LIMIT}] = None, timer_period_s: Size = 0,
               forever: bool = False, reason: BriefReason = ""):
        """Keep an occasional private note off the main thread, or schedule a reminder.
        Use a short stable identifier and a few plain sentences. Other Agents only see your checkpoints.
        Put information they need or you consult often in compact. Use files for long or frequently changing material.
        Notes stay available during work and wait, then expire on delivery. Carry what still matters into your final checkpoint.
        Large collections carry references for older notes. Read them with history(note_name=...).
        Remove a note or reminder with content="". A positive timer_period_s schedules one reminder.
        Set forever=true to repeat until cancelled.
        """
        if (not isinstance(name, str) or not name.strip() or len(name) > NOTE_NAME_LIMIT or "\n" in name or "\r" in name
                or (content is not None and (not isinstance(content, str) or len(content) > NOTE_LIMIT))
                or type(timer_period_s) is not int or timer_period_s < 0
                or type(forever) is not bool or (not timer_period_s and forever)):
            raise ToolError("Provide a short name, content, and valid reminder settings.")
        count = int(bool(timer_period_s) and not forever)
        with self.engine.changed:
            released = self.engine.work.memory(self.agent, name.strip(), content, timer_period_s, count, reason)
        action = f"saved ({len(content):,} characters)" if content else "removed"
        return f"Memory {name.strip()} {action}." + released

    def compact(self, compact: str, reason: BriefReason = "", *, wait_for_event: bool = False,
                completed_task_ids: list[int] | None = None, completion_commit: str | None = None):
        """Leave your next self a fresh starting point and replace your previous checkpoint.
        Use this when a phase changes or the thread obscures your next decision. Carry the goal,
        live constraints, decisions and why, evidence pointers, and the next question worth testing.
        Your next self can revisit those judgments. Keep routine receipts and long evidence where
        you can reopen them. Repeated input costs attention and tokens even with a cache.
        The harness carries active tasks, notes, timers and processes. Peers can read the saved
        checkpoint. Use a message or task update when a peer needs to act on a change.
        Use completed_task_ids to deliver verified slices with their acceptance evidence.
        To finish a goal assignment, use this tool alone with every open ID and the verified
        final handoff after the remaining work and dependencies have settled.
        If a dependency owns your next move, set
        wait_for_event=true. An open assignment continues from the saved checkpoint when there is
        no runnable child, timer, pending process timeout reminder or other scheduled wake. A preview
        can stay open while you continue. Use process status with wait_for_event for a finite command.
        """
        summary = checkpoint_text(compact)
        if summary is None or type(wait_for_event) is not bool:
            raise ToolError("compact requires nonempty working memory of at most 32,000 characters.")
        with self.engine.changed:
            snapshot = self.engine.snapshot(self.agent)
            if completed_task_ids is None:
                if completion_commit is not None:
                    raise ToolError("Provide completed_task_ids with completion_commit.")
                self.engine.compact(self.agent, summary, snapshot, reason=reason)
            else:
                cutoff = self.engine.work.sequence if self.task_cutoff is None else self.task_cutoff
                return self.engine.work.finish_selected(self.agent, completed_task_ids, cutoff, summary, snapshot,
                                                        reason, single_call=self.single_call,
                                                        completion_commit=completion_commit)

    def feedback(self, name: Annotated[str, {"maxLength": FEEDBACK_NAME_LIMIT}],
                 content: Annotated[str, {"maxLength": FEEDBACK_LIMIT}], reason: BriefReason = "",
                 **categories: Unpack[FeedbackOptions]):
        """Flag a Praxis2 issue. Set at least one of tool, harness, skill, or prompt.
        Set all that apply. Use a short searchable name and a few plain sentences on what should happen,
        what went wrong, and any workaround.
        """
        if not all(isinstance(value, str) and 0 < len(value.strip()) <= limit
                   for value, limit in ((name, FEEDBACK_NAME_LIMIT), (content, FEEDBACK_LIMIT))):
            raise ToolError(f"Feedback requires a nonempty title of up to {FEEDBACK_NAME_LIMIT:,} characters "
                            f"and nonempty content of up to {FEEDBACK_LIMIT:,} characters.")
        for key, value in categories.items():
            if key in ("tool", "skill") and (value is None or isinstance(value, str)):
                continue
            if key in ("harness", "prompt") and type(value) is bool:
                continue
            raise ToolError("Use names for tool and skill and booleans for harness and prompt.")
        if not any(value.strip() if isinstance(value, str) else value for value in categories.values()):
            raise ToolError("Set at least one of tool, harness, skill, or prompt.")
        return ToolResult(f"Feedback recorded: {name.strip()} ({len(content.strip()):,} characters).",
                          feedback={"name": name.strip(), "content": content.strip(), "reason": reason, **categories})


def schema(type_, **extra):
    return {"type": type_, **extra}


def annotation_schema(annotation):
    if get_origin(annotation) is Literal:
        return schema("string", enum=list(get_args(annotation)))
    if get_origin(annotation) is NotRequired:
        return annotation_schema(get_args(annotation)[0])
    if get_origin(annotation) is Annotated:
        value, constraints = get_args(annotation)
        return {**annotation_schema(value), **constraints}
    if get_origin(annotation) in (UnionType, Union):
        members = [annotation_schema(member) for member in get_args(annotation)]
        types = [member["type"] for member in members]
        result = {**members[0], "type": types}
        if "enum" in result and "null" in types:
            result["enum"] = [*result["enum"], None]
        return result
    if get_origin(annotation) is list:
        return schema("array", items=annotation_schema(get_args(annotation)[0]))
    if is_typeddict(annotation):
        props = {name: annotation_schema(value) for name, value in annotation.__annotations__.items()}
        return schema("object", properties=props, required=[name for name in props if name in annotation.__required_keys__],
                      additionalProperties=False)
    return schema({str: "string", int: "integer", bool: "boolean", type(None): "null"}[annotation])


def declare_function(function):
    params = [param for param in list(signature(function).parameters.values())[1:]
              if param.annotation is not Parameter.empty]
    props = {}
    required = []
    for param in params:
        if get_origin(param.annotation) is Unpack:
            options = annotation_schema(get_args(param.annotation)[0])
            props.update(options["properties"])
            required.extend(options["required"])
            continue
        props[param.name] = annotation_schema(param.annotation)
        if param.default is not Parameter.empty:
            props[param.name]["default"] = param.default
        else:
            required.append(param.name)
    # Reason is part of every call envelope, including handlers that do not consume it.
    props.setdefault("reason", {**annotation_schema(BriefReason), "default": ""})
    return {"type": "function", "function": {"name": function.__name__, "description": getdoc(function),
             "parameters": schema("object", properties=props, required=required, additionalProperties=False)}}


def check_tool_arguments(name, args, parameters, handler):
    properties = parameters["properties"]
    for key, value in args.items():
        if properties.get(key, {}).get("type") == "boolean" and type(value) is not bool:
            raise ToolError(f'{name} field "{key}" must be boolean (true or false).')
    unknown = args.keys() - properties.keys()
    if unknown:
        unknown.difference_update(p.name for p in signature(handler).parameters.values()
                                  if p.annotation is Parameter.empty and p.name != "call_id")
    for field in sorted(unknown):
        for parent, option in properties.items():
            if field in option.get("items", {}).get("properties", {}):
                raise ToolError(f'Unknown {name} field "{field}". Put it inside each applicable "{parent}" item.')
        if match := get_close_matches(field, properties, n=1):
            if name == "grep" and match == ["globs"] and field.startswith("glob") and "globs" in args:
                if args[field] not in (None, [], args["globs"]):
                    raise ToolError(f'Conflicting search selections in "{field}" and "globs". Use one "globs" array.')
                del args[field]
                continue
            option = properties[match[0]]
            shape = " as an array" if "items" in option else ""
            detail = f' {option["description"]}' if "description" in option else ""
            raise ToolError(f'Unknown {name} field "{field}". Use "{match[0]}"{shape}.{detail}')
        raise ToolError(f'Unknown {name} field "{field}". Choose from: {", ".join(properties)}.')
    missing = [f'"{field}"' for field in parameters["required"] if field not in args]
    if missing:
        fields = "field" if len(missing) == 1 else "fields"
        raise ToolError(f'Missing required {name} {fields} {", ".join(missing)}.')


TOOL_FUNCTIONS = (
    WorkspaceTools.search, WorkspaceTools.fetch, WorkspaceTools.tree, WorkspaceTools.read,
    WorkspaceTools.grep, WorkspaceTools.history, WorkspaceTools.skill, WorkspaceTools.git,
    WorkspaceTools.write, WorkspaceTools.edit, WorkspaceTools.delete, WorkspaceTools.move,
    WorkspaceTools.copy, WorkspaceTools.process, WorkspaceTools.schedule_projects, WorkspaceTools.tasks, WorkspaceTools.message_parent,
    WorkspaceTools.memory, WorkspaceTools.compact, WorkspaceTools.feedback,
)
SPECS = [declare_function(function) for function in TOOL_FUNCTIONS]
REASONED_TOOLS = {function.__name__ for function in TOOL_FUNCTIONS if "reason" in signature(function).parameters}
