[English](README.md) · [简体中文](README.zh-CN.md)

![Praxis2 logo](praxis2/web/logo.svg)

# Praxis2

Research is on hold. Start the workbench manually in a workspace you choose. The Vibe study has ended. Its projects are maintained independently.

**Give it a goal. Come back to work you can verify.**

Praxis2 is a local workspace for AI teams that keep working across sessions. Give the team a project directory and a concrete outcome. It can split independent work across directories, preserve the evidence and decisions behind each result, and pick up the same workspace after a restart.

Describe the problem, the outcome you want, and any constraints you know. Praxis2 should choose the next steps, coordinate internal work, check the result, and keep moving toward the original goal; you do not need to provide ticket IDs or assign each step. Progress updates should explain what changed, why the current path was chosen, what effect it had, and what remains. It should ask you only for facts or access you have, or a consequential decision that belongs to you, while continuing other useful work in the meantime. Model access, quota, external services, and local permissions can affect progress; the workbench shows why work is waiting.

In this checkout, updates in the root conversation refine the current goal. The conversation shows requests, progress shared by the agent, blockers and results. **Show activity** opens the underlying records for debugging. [Operations](docs/OPERATIONS.zh.md) describes recovery and advanced options.

## Try it

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, open a terminal in an empty project directory:

```sh
uvx praxis2
```

Open the local URL printed in the terminal. This checkout opens a browser only with `serve --open`. Released builds may differ. Prefer double-click installation or a bundled runtime? [Download Praxis2](https://github.com/ZisIsNotZis/praxis2/releases/latest).

- **Windows x64.** Run Setup and open Praxis2 from Start. It opens the `Praxis2` folder under Documents. The preview installer is unsigned.
- **Linux x64 and macOS arm64.** Extract the archive and run its `praxis2` launcher from your project directory. The macOS package is a preview.

<details>
<summary>See a first result without connecting an account</summary>

This is a recorded run of the packaged workbench against a scripted local model. Praxis2 received a goal, executed a file-write tool, and returned an artifact you can open. [Inspect the resulting HTML](docs/media/note-index.html).

![A goal, tool call, and verifiable handoff](docs/media/first-result.png)

</details>

## Your first project

1. **Connect a model.** Open **Settings**. Sign in to ChatGPT, enter a Volcengine or DeepSeek key, or use **Custom or local server**. For llama.cpp, select **Chat Completions** and enter your server’s `/v1` base URL and model ID. Add one entry per account, order them by preference, and try **Test connection** before **Save providers**. Saved entries apply to the next request without a restart. Testing and running may use quota or incur charges. [Provider configuration](docs/PROVIDERS.zh.md#本机配置)
2. **Give it a small goal.** Put a few non-sensitive Markdown notes in the workspace. Send this goal:

   > Make an offline HTML index for the notes in this directory. Group related notes, link to their source files, and tell me how to open and spot-check the result.

3. **Check the result and return.** Open the resulting HTML and follow one source link. To stop the workbench, choose **Settings → Stop Praxis2**, or press Ctrl+C in the launch terminal. Closing the browser tab leaves the process running. Reopen the same workspace to see the saved work and continue.

<details>
<summary>Installation and startup help</summary>

- **The package mirror can’t find Praxis2.** Use the official PyPI index: `uvx --default-index https://pypi.org/simple praxis2`.
- **Need a specific port?** Praxis2 scans upward from 8787 by default. Use `praxis2 --port 9000 serve` to require one.
- **A project needs Git or fast file search.** With the `uvx` install, add Git and ripgrep to your system as needed.

</details>

![Praxis2 connection settings with a local model endpoint](docs/media/connection.png)

## How it works

- A directory owns its context and work history. Teammates can inspect shared evidence and independently review results.
- The workbench shows whether a project is running, waiting on active work, paused, or done.
- Routes can use different providers. Temporary quota exhaustion can defer requests and let the existing work resume when capacity returns.
- The harness runs locally with workspace tools that can execute commands. Use directories and credentials appropriate for the work you assign.

[Operations and recovery](docs/OPERATIONS.zh.md) · [Design index](docs/INDEX.zh.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)

## Feedback

[Open an issue](https://github.com/ZisIsNotZis/praxis2/issues/new) with the task you tried, where you got stuck, your platform and version, and a short way to reproduce it. Remove credentials and private workspace content. Send vulnerability details through the [private reporting channel](SECURITY.md).
