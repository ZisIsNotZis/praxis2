[English](README.md) · [简体中文](README.zh-CN.md)

![Praxis2 标志](praxis2/web/logo.svg)

# Praxis2

**交代目标，回来验收成果。**

Praxis2 是给 AI 团队用的本地工作台。给它一个项目目录和一个明确成果，它可以把独立工作分给不同目录，保留决策和证据，并在重启后接续同一个工作区。

## 开始试用

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/) 后，在空项目目录里打开终端，运行：

```sh
uvx praxis2
```

Praxis2 会在浏览器打开本地工作台。想双击安装，或使用自带运行时的包？[下载 Praxis2](https://github.com/ZisIsNotZis/praxis2/releases/latest)。

- **Windows x64** 双击 Setup 安装器，再从开始菜单打开 Praxis2。工作区是「文档」中的 `Praxis2` 文件夹。预览版安装器未签名。
- **Linux x64 和 macOS arm64** 解压后，以项目目录为当前目录运行包里的 `praxis2` 启动器。macOS 包目前为预览。

<details>
<summary>无需配置账号，先看一份交付</summary>

这是发行包连接脚本化本地模型所得的记录。Praxis2 收到目标后执行写文件工具，交回可打开的成果。[查看生成的 HTML](docs/media/note-index.html)。

![目标、工具调用和可以验证的交付](docs/media/first-result.png)

</details>

## 跑通第一个项目

1. **连接模型。** 打开 **Settings**，登录 ChatGPT、填写火山引擎或 DeepSeek 的 key，或者选择 **Custom or local server**。用 llama.cpp 时选 **Chat Completions**，填服务的 `/v1` 地址和模型 ID。每个账号添加一条条目，用上移下移决定先后，可以先点 **Test connection**，再点 **Save providers**；保存后下一个请求就按新顺序走，不用重启。测试和使用可能消耗额度或产生费用。 [供应商配置](docs/PROVIDERS.zh.md#本机配置)
2. **交代一个小目标。** 在工作区放几份非敏感的 Markdown 笔记，然后发送：

   > 给这个目录里的笔记做一页离线 HTML 索引。按主题整理，链接到原始文件，并告诉我怎样打开和抽查结果。

3. **验收，下次接着做。** 打开交付的 HTML，顺着一条链接核对原文。需要停止时，选 **Settings → Stop Praxis2**，或在启动终端按 Ctrl+C。关闭标签页后进程仍会运行。下次打开同一个工作区，就能看到原来的工作并继续。

<details>
<summary>安装和启动排错</summary>

- **镜像找不到 Praxis2。** 指定官方 PyPI 索引：`uvx --default-index https://pypi.org/simple praxis2`。
- **需要固定端口？** 默认从 8787 向上找空闲端口；用 `--port 9000` 指定端口，或用 `--noopen` 不自动打开浏览器。
- **项目需要 Git 或快速文件搜索。** 走 `uvx` 路径时，按项目需要在系统安装 Git 和 ripgrep。

</details>

![Praxis2 的本地模型连接设置](docs/media/connection.png)

## 它怎么工作

- 每个目录拥有自己的上下文和工作记录。同伴可以查看共享证据，也可以独立复核交付。
- 工作台显示项目是在运行、等待正在执行的工作、暂停，还是已经完成。
- 同一工作可以跨供应商接续。额度暂时用完时，模型请求可以延后，有可用额度时继续。
- Harness 在本地运行，工作区工具可以执行命令。请为派出的工作选择适当的目录和凭据。

[运行与恢复](docs/OPERATIONS.zh.md) · [设计索引](docs/INDEX.zh.md) · [版本记录](CHANGELOG.md) · [参与贡献](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)

## 反馈

欢迎[提交问题](https://github.com/ZisIsNotZis/praxis2/issues/new)。写下你想做什么、在哪一步卡住、平台与版本，以及最短的复现步骤。发出前移除凭据和私有工作区内容。安全问题请走[私下报告渠道](SECURITY.md)。
