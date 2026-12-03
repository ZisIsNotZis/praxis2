"""Load one skill's instructions into the conversation."""

from ...builtin_tools import limit_text

HINT = "Read a narrower range to see details."


def run(ctx, name: str):
    path, text = ctx.skill_definition(name)
    return limit_text(f"Loaded skill: {name} ({path})\n\n{text}", 0, hint=HINT)
