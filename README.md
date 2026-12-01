[English](README.md) · [简体中文](README.zh-CN.md)

![Praxis2 logo](praxis2/web/logo.svg)

# Praxis2

**Give it a goal. Come back to work you can verify.**

Praxis2 is a local workspace for AI teams that keep working across sessions. Give the team a project directory and a concrete outcome. It can split independent work across directories, preserve the evidence and decisions behind each result, and pick up the same workspace after a restart.

## Try it

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, open a terminal in an empty project directory:

```sh
uvx praxis2
```

Praxis2 opens the local workbench in your browser. The browser tab can close while the process continues. Stop it with Ctrl+C in the terminal, then launch it in the same project directory to return to your work.

See [Releases](https://github.com/ZisIsNotZis/praxis2/releases) for platform downloads and the verification status for each build. [Provider setup](docs/PROVIDERS.zh.md#本机配置) covers ChatGPT sign-in, Coding Plan accounts, and OpenAI-compatible endpoints. Requests made with your account can consume its quota or incur charges.

![Praxis2 connection settings with a local model endpoint](docs/media/connection.png)

## Give it a first goal

> Make an offline HTML index for the notes in this directory. Group related notes, link to the source files, and tell me how to open the result and spot-check it.

Use a workspace with a few non-sensitive Markdown notes. Send the goal, then open the HTML file the team hands back and follow one of its source links. Return to the same directory to review the saved trajectory, outcomes, and remaining work.

## How it works

- A directory owns its context and work history. Teammates can inspect shared evidence and independently review results.
- The workbench shows whether a project is running, waiting on active work, paused, or done.
- Routes can use different providers. Temporary quota exhaustion can defer requests and let the existing work resume when capacity returns.
- The harness runs locally with workspace tools that can execute commands. Use directories and credentials appropriate for the work you assign.

[Operations and recovery](docs/OPERATIONS.zh.md) · [Design index](docs/INDEX.zh.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)
