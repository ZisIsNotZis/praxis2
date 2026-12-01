# Contributing

Use Python 3.11+ and uv.

```sh
uv sync
uv run python -m unittest discover -s tests
uv run praxis2 serve --hold --root .tmp/preview
```

Create the preview directory before launching. Use an isolated workspace for smoke checks. For changes to startup or packaging, build a wheel and run `python packaging/smoke.py PATH_TO_WHEEL` outside the installed development environment. The smoke check uses uv to install the wheel into a separate environment.

Report the version, platform, expected outcome, and smallest reproducible case. Sanitize model traffic, local paths and credentials before attaching any logs. See [AGENTS.md](AGENTS.md) for the documentation index.
