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

Praxis2 会在浏览器打开本地工作台。关闭标签页后进程仍可继续工作。需要停止时在终端按 Ctrl+C。下次在同一个项目目录启动，就能看到原来的工作。

平台安装包和验证范围见 [Releases](https://github.com/ZisIsNotZis/praxis2/releases)。[供应商配置](docs/PROVIDERS.zh.md#本机配置)涵盖 ChatGPT 登录、Coding Plan 账号和 OpenAI 兼容端点。使用你的账号发出请求可能消耗额度或产生费用。

![Praxis2 的本地模型连接设置](docs/media/connection.png)

## 交给它第一个目标

> 给这个目录里的笔记做一页离线 HTML 索引。按主题整理，链接到原始文件，并告诉我怎样打开和抽查结果。

选一个有几份非敏感 Markdown 笔记的工作区。发出目标后，打开交付的 HTML，再顺着一条链接核对原文。下次回到同一个目录，可以查看轨迹、成果和待办。

## 它怎么工作

- 每个目录拥有自己的上下文和工作记录。同伴可以查看共享证据，也可以独立复核交付。
- 工作台显示项目是在运行、等待正在执行的工作、暂停，还是已经完成。
- 同一工作可以跨供应商接续。额度暂时用完时，模型请求可以延后，有可用额度时继续。
- Harness 在本地运行，工作区工具可以执行命令。请为派出的工作选择适当的目录和凭据。

[运行与恢复](docs/OPERATIONS.zh.md) · [设计索引](docs/INDEX.zh.md) · [版本记录](CHANGELOG.md) · [参与贡献](CONTRIBUTING.md) · [AGPL-3.0](LICENSE)
