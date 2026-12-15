"""Record a product problem the operator can review later."""

from typing import Annotated, Unpack

from ...builtin_tools import FEEDBACK_LIMIT, FEEDBACK_NAME_LIMIT, FeedbackOptions, ToolResult, ToolError

CATEGORIES = ("tool", "harness", "skill", "prompt")


def run(ctx, name: Annotated[str, {"maxLength": FEEDBACK_NAME_LIMIT}],
        content: Annotated[str, {"maxLength": FEEDBACK_LIMIT}] = "",
        reason: Annotated[str, {"maxLength": 200}] = "",
        **categories: Unpack[FeedbackOptions]):
    title = name.strip() if isinstance(name, str) else ""
    if not title:
        raise ToolError("Feedback needs a nonempty title of at most 120 characters.")
    if not isinstance(content, str) or not content.strip():
        raise ToolError("Feedback needs a nonempty description.")
    if len(content) > FEEDBACK_LIMIT:
        raise ToolError(f"Feedback content is limited to {FEEDBACK_LIMIT} characters.")
    selected = {key: value for key, value in categories.items() if key in CATEGORIES and value is not None}
    if not selected:
        raise ToolError("Choose at least one of tool, harness, skill, or prompt for this feedback.")
    record = {"name": title, "content": content, "reason": reason, **selected}
    return ToolResult(f"Feedback recorded: {title}", feedback=record)
