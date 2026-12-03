# Packaged skills

Skills that only make sense inside this package live here as `skills/<name>/SKILL.md`.

They load **after** the user's own skills: `<directory>/.agents/skills`,
`~/.agents/skills`, then this directory. A skill with the same name in a user
directory wins, so anything worth sharing between tools belongs in
`~/.agents/skills` instead of here.
