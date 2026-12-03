"""Search the web through the official DeepSeek tools endpoint."""

from typing import Annotated

from ... import web_tools
from ...builtin_tools import ToolResult


def run(ctx, query: str, limit: Annotated[int, {"minimum": 0}] = 5):
    text, billing = web_tools.search(ctx.engine.model, query, count=limit)
    return ToolResult(text, billing_nano=billing)
