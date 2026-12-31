[English](README.md) · [简体中文](README.zh-CN.md)

![Praxis2 标志](praxis2/web/logo.svg)

# Praxis2

[研究与交接](HANDOFF.md) · [自主分工验证](research/frontier/README.md)

**交代目标，回来验收成果。**

Praxis2 是给 AI 团队用的本地工作台。给它一个项目目录和一个明确成果，它可以把独立工作分给不同目录，保留决策和证据，并在重启后接续同一个工作区。

Praxis2 同时是作者自写的本地 Agent Harness 和研究装置：它研究中小模型能否在陌生、路线不明的长期项目上开展开放性研发——自己找问题、派工、留下可核验的成果，并在证据改变或会话重开后纠偏。相关实验还没有证明这种收益；已知情况见[研究与交接](HANDOFF.md)。

## 开始试用

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/) 后，在空项目目录里打开终端，运行：

```sh
uvx praxis2
```

Praxis2 会在浏览器打开本地工作台。关闭标签页后进程仍可继续工作。需要停止时在终端按 Ctrl+C。下次在同一个项目目录启动，就能看到原来的工作。

也可以从 [GitHub Releases](https://github.com/ZisIsNotZis/praxis2/releases/latest) 下载自带运行时的包。

- **Windows x64** 双击用户级 Setup 安装器，再从开始菜单打开 Praxis2。工作区是「文档」中的 `Praxis2` 文件夹。预览版安装器未签名。
- **Linux x64** 解压后，以你的项目为当前目录运行包里的 `praxis2` 启动器。
- **macOS arm64** 便携包为预览。解压后在项目目录运行启动器。

工作台使用系统浏览器。如果走 `uvx` 路径，项目需要版本管理或快速文件搜索时，请在系统安装 Git 和 ripgrep。

在工作台打开 **Settings** 登录 ChatGPT、填写火山引擎或 DeepSeek 的 key，或连接兼容端点。首次启动检测不到连接时会打开这个面板。用 llama.cpp 时选 **Custom or local server** 和 **Chat Completions**，填写服务的 `/v1` 地址及模型 ID。点 **Test connection** 验证工具能力，再点 **Save connection** 并重开。测试和使用可能消耗额度或产生费用。 [供应商配置](docs/PROVIDERS.zh.md#本机配置)

![Praxis2 的本地模型连接设置](docs/media/connection.png)

## 交给它第一个目标

> 给这个目录里的笔记做一页离线 HTML 索引。按主题整理，链接到原始文件，并告诉我怎样打开和抽查结果。

选一个有几份非敏感 Markdown 笔记的工作区。发出目标后，打开交付的 HTML，再顺着一条链接核对原文。下次回到同一个目录，可以查看轨迹、成果和待办。

<details>
<summary>无需配置账号，先看一份交付</summary>

这是发行包连接脚本化本地模型所得的记录。Praxis2 收到目标后执行写文件工具，交回可打开的成果。[查看生成的 HTML](docs/media/note-index.html)。

![目标、工具调用和可以验证的交付](docs/media/first-result.png)

</details>

## 它怎么工作

- 每个目录拥有自己的上下文和工作记录。同伴可以查看共享证据，也可以独立复核交付。
- 工作台显示项目是在运行、等待正在执行的工作、暂停，还是已经完成。
- 同一工作可以跨供应商接续。额度暂时用完时，模型请求可以延后，有可用额度时继续。
- Harness 在本地运行，工作区工具可以执行命令。请为派出的工作选择适当的目录和凭据。

[运行与恢复](docs/OPERATIONS.zh.md) · [设计索引](docs/INDEX.zh.md) · [版本记录](CHANGELOG.md) · [参与贡献](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)
