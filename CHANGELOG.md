# Changelog

## 0.1.2

- Fix the Responses tool-call check for endpoints that use their default reasoning settings.
- Verify the relocated Unix builds and the installed Windows payload through the same first-run smoke test.

## 0.1.1

- Distribution preview. The Windows x64 installer and Linux x64 and macOS arm64 portable builds include Python and ripgrep.
- Add first-run connection setup, a tool-call connection test, ChatGPT quota reserve and explicit paid DeepSeek opt-in.
- Re-launching the same workspace can open an already-running workbench.
- macOS portable builds are previews pending desktop verification. The Windows installer is unsigned.

## 0.1.0

- Initial packaged preview of the local workbench and CLI.
- Start the workbench with the installed command or inspect a workspace with `serve --hold`.
- Reviewed public entry points are tracked with the artifacts on GitHub Releases.
- Official DeepSeek is opt-in in automatic routing. Existing installations can explicitly enable it with `PRAXIS2_AUTO_DEEPSEEK=1`.
