# Contributing

Use Python 3.11+.

Install the checkout once into the environment you develop in, then run it from any workspace directory:

```sh
uv pip install -e .
python -m unittest discover -s tests
python -m praxis2 serve --hold --root .tmp/preview
```

`/path/to/praxis2/run` then just runs the active environment with `python -m praxis2` and keeps the caller's directory as the workspace root. Activate the environment first (for example `source ~/.venv/bin/activate`).

Create the preview directory before launching. Use an isolated workspace for smoke checks. For changes to startup or packaging, build a wheel and run `python packaging/smoke.py PATH_TO_WHEEL` outside the installed development environment. The smoke check uses uv to install the wheel into a separate environment.

Report the version, platform, expected outcome, and smallest reproducible case. Sanitize model traffic, local paths and credentials before attaching any logs. See [AGENTS.md](AGENTS.md) for the documentation index.
