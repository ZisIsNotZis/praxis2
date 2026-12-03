"""Fetch one page through the official DeepSeek tools endpoint."""

from typing import Annotated

from ... import web_tools
from ...builtin_tools import ToolResult

DEFAULT_LIMIT = 12_000


def run(ctx, url: str, limit: Annotated[int | None, {"minimum": 0}] = None):
    text, billing = web_tools.fetch(ctx.engine.model, url, limit=DEFAULT_LIMIT if limit is None else limit)
    return ToolResult(text, billing_nano=billing)
