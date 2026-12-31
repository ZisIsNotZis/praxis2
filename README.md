[English](README.md) · [简体中文](README.zh-CN.md)

![Praxis2 logo](praxis2/web/logo.svg)

# Praxis2

[Research handoff](HANDOFF.md) · [Autonomous delegation study](research/frontier/README.md)

**Give it a goal. Come back to work you can verify.**

Praxis2 is a local workspace for AI teams that keep working across sessions. Give the team a project directory and a concrete outcome. It can split independent work across directories, preserve the evidence and decisions behind each result, and pick up the same workspace after a restart.

Praxis2 is also the author's own hand-written agent harness and research instrument: it studies whether small and medium models can carry out open-ended R&D on unfamiliar, long-horizon projects — finding problems worth investigating, delegating, keeping verifiable results, and correcting course when evidence changes or sessions restart. The ongoing experiments have not yet proven such a benefit; see the [research handoff](HANDOFF.md) for what is known.

## Try it

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, open a terminal in an empty project directory:

```sh
uvx praxis2
```

Praxis2 opens the local workbench in your browser. The browser tab can close while the process continues. Stop it with Ctrl+C in the terminal, then launch it in the same project directory to return to your work.

[Download from GitHub Releases](https://github.com/ZisIsNotZis/praxis2/releases/latest) if you prefer a bundled runtime.

- **Windows x64.** Run the user-level Setup executable and open Praxis2 from Start. The workspace is `Praxis2` in Documents. The preview installer is unsigned.
- **Linux x64.** Extract the archive, then run its `praxis2` launcher with the working directory set to your project.
- **macOS arm64.** The portable archive is a preview. Extract it and run its launcher from your project directory.

The launcher uses your regular browser. For the `uvx` route, add Git and ripgrep to your system when your projects need version control and fast file search.

Open **Settings** to sign in to ChatGPT, add a Volcengine or DeepSeek key, or connect an OpenAI-compatible server. The first run opens this panel when no connection is discovered. For llama.cpp, choose **Custom or local server**, choose **Chat Completions**, and enter the server’s `/v1` base URL and model ID. Choose **Test connection** to check tool support, then **Save connection** and reopen Praxis2. Testing and running may use quota or incur charges. [Provider configuration](docs/PROVIDERS.zh.md#本机配置)

![Praxis2 connection settings with a local model endpoint](docs/media/connection.png)

## Give it a first goal

> Make an offline HTML index for the notes in this directory. Group related notes, link to the source files, and tell me how to open the result and spot-check it.

Use a workspace with a few non-sensitive Markdown notes. Send the goal, then open the HTML file the team hands back and follow one of its source links. Return to the same directory to review the saved trajectory, outcomes, and remaining work.

<details>
<summary>See a first result without connecting an account</summary>

This is a recorded run of the packaged workbench against a scripted local model. Praxis2 received a goal, executed a file-write tool, and returned an artifact you can open. [Inspect the resulting HTML](docs/media/note-index.html).

![A goal, tool call, and verifiable handoff](docs/media/first-result.png)

</details>

## How it works

- A directory owns its context and work history. Teammates can inspect shared evidence and independently review results.
- The workbench shows whether a project is running, waiting on active work, paused, or done.
- Routes can use different providers. Temporary quota exhaustion can defer requests and let the existing work resume when capacity returns.
- The harness runs locally with workspace tools that can execute commands. Use directories and credentials appropriate for the work you assign.

[Operations and recovery](docs/OPERATIONS.zh.md) · [Design index](docs/INDEX.zh.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)
