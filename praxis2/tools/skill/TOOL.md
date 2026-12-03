Load one skill's instructions into the conversation.

Call it with the skill name listed in your available skills. The instructions arrive once and stay in context until a compact; asking for the same skill twice returns a note that it is already loaded. Skills are read from SKILL.md files, nearest directory first, then `~/.agents/skills`, then the ones packaged with Praxis2.
