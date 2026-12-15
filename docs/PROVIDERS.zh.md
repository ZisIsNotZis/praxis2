# 模型服务、账号、额度与路由

Praxis2 用一张**有序的 provider 条目表**决定请求发给谁。没有“自动模式”这种隐藏策略：列表从上到下就是尝试顺序，第一个可用条目拿到请求，失败就冷却该账号并试下一条。全部条目都不可用时，工作不会失败，而是按统一节奏重试，直到有一条恢复。

本文是 provider 配置的唯一事实来源。设置页、CLI 和测试都按这里的字段与语义实现。

## 条目表

配置保存在与 ChatGPT 凭据同目录的 `workbench.json`：

```json
{
  "version": 2,
  "entries": [
    {"id": "1f2a9c30", "type": "chatgpt", "label": "ChatGPT", "enabled": true,
     "effort": "", "reserve_percent": 15},
    {"id": "77b1e004", "type": "volcengine", "label": "火山 A", "enabled": true,
     "token": "…", "model": "deepseek-v4.1-flash-economy", "reserve_percent": 10},
    {"id": "c91d02aa", "type": "deepseek", "label": "DeepSeek 谷价", "enabled": true,
     "token": "sk-…", "off_peak_only": true, "reserve_cny": 5, "daily_cny": 5},
    {"id": "5e0c8b71", "type": "deepseek", "label": "DeepSeek 峰价", "enabled": true,
     "token": "sk-…", "off_peak_only": false, "reserve_cny": 20, "daily_cny": 20}
  ]
}
```

数组下标就是优先级。上下移动一行即可交换顺序，跨类型也一样（谷价排在 ChatGPT 前面是合法配置）。

相邻的自定义条目填同一个 `balance_group` 后，在该优先级内轮流接新请求。冷却、忙碌探测与手动指定仍逐线路生效。两处 llama.cpp 服务分别启用 `llama_cpp_tokenizer`，用实际接单端点检查输入预算。自定义 HTTP 地址支持 loopback 和 RFC 1918 私网 IPv4，通过直连访问。非 loopback 条目仍须提供密钥。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `[a-z0-9]{4,32}` | 创建时生成，永不变。GPT 的登录文件按它命名；自动派生的条目用 `main`、`volcengineN`、`deepseek`。 |
| `type` | `chatgpt` / `volcengine` / `deepseek` / `custom` | 决定端点默认值、协议与可用门槛。 |
| `label` | 文本 | 显示名，也是额度记录的键。改名等于给该条目换一个新账本。 |
| `enabled` | 布尔 | 取消勾选就跳过，不移除配置。 |
| `base_url` | 文本 | `chatgpt` 不用；`volcengine`/`deepseek` 有默认值；`custom` 必填。 |
| `model` | 文本 | 各类型有默认值（`gpt-6.2-sol`、`deepseek-v4.1-flash-economy`、`deepseek-flash`）；留空即用默认值。 |
| `protocol` | `chat` / `responses` | `chatgpt` 固定 `responses`。 |
| `effort` | 文本 | 留空用线路默认（`medium`）。 |
| `token` | 文本 | `volcengine`/`deepseek`/`custom` 的 API key。`chatgpt` 不使用；`deepseek` 留空表示沿用本机 `auth.json` 里已有的官方 key。 |
| `pi_entry` | 文本 | 可选。`volcengine` 条目改从 Pi `auth.json` 的 `volcengineN` 读 key。 |
| `off_peak_only` | 布尔 | 只对官方 DeepSeek 生效；勾选后该条目只在谷价时段可用。 |
| `reserve_percent` | 0–100 | 额度窗口预留百分比，只对有订阅窗口的条目生效。 |
| `reserve_cny` | 金额 | 人民币余额下限，只对官方 DeepSeek 生效。`0` 表示不设门槛。 |
| `daily_cny` | 金额 | 每自然日（北京时间）花费上限，只对官方 DeepSeek 生效。 |
| `daily_calls` | 整数 | 每自然日请求数上限，所有类型。`0` 表示不限。 |
| `daily_tokens` | 整数 | 每自然日输出 token 上限，所有类型。`0` 表示不限。 |

默认值：`chatgpt` 预留 15%；`deepseek` 默认 `off_peak_only=true`（要峰价就再加一条同 key、取消勾选的条目）；`volcengine` 模型 `deepseek-v4.1-flash-economy`、窗口 1,000,000 token。

## 账号

条目绑定的是**账号**，不只是一个 key。额度、冷却、余额、当日用量都记在账号上。

| 类型 | 账号身份 |
| --- | --- |
| `chatgpt` | 每条目一个登录文件 `chatgpt-<id>.json`，所以同一台机器可以同时登录多个 ChatGPT 账号。 |
| `volcengine` | `pi_entry` 存在时按 Pi 入口名；否则按 key 指纹。 |
| `deepseek` | key 指纹。 |
| `custom` | key 指纹；无 key 时按端点。 |

两个条目用同一个 key（例如同一账号的谷价与峰价条目）就是一个账号：共享额度、冷却和当日花费，但各自保留自己的门槛。想让两条互不影响，就换一个 key。

凭据文件变化（你重登或改了 key）会清掉该账号的当前冷却，下一轮立刻生效，不用等退避到期。

## 上限与账本

四个门槛，检查时机都是每次选路：

- `reserve_percent`：已知窗口剩余百分比不高于预留值就跳过该条目。窗口未知时**不做判断**，也不阻塞；等读到观测再按它判断。
- `reserve_cny`：已知余额低于门槛就跳过。
- `daily_cny`：当日累计花费达到上限就跳到次日 00:00。
- `daily_calls` / `daily_tokens`：当日累计请求数或输出 token 达到上限就跳到次日 00:00。

花费按账号累计、门槛按条目判断。同一 key 的谷价条目设 `daily_cny: 5`，峰价条目花掉的钱也算进这 5 元——不能靠拆成多条绕过总额。

账本存在 `routing.json` 的账号节点下，按北京时间切日，只保留两天。余额与额度读数超过 5 分钟就在下次选路、等待复查或打开设置时刷新。

## 状态

`/api/routes` 对每个条目返回 `state`、`detail`、`usage_today`、`balance`、`windows`：

| `state` | 含义 |
| --- | --- |
| `ready` | 可用。 |
| `active` | 当前项目正在用。 |
| `waiting_off_peak` | 只在谷价时段的条目，等待下一个谷价窗口。 |
| `cooling` | 刚失败，冷却中。 |
| `quota_exhausted` / `quota_low` | 窗口耗尽或低于预留。 |
| `balance_low` | 余额低于门槛。 |
| `auth_failed` | 认证被拒。 |
| `model_missing` | 端点没有该模型。 |
| `daily_cap` | 达到当日上限。 |
| `disabled` | 已停用。 |
| `unconfigured` | 缺 key 或端点，没有生成线路。 |

`detail` 是脱敏后的一句原文（key 已替换为 `[redacted]`），直接在设置页和侧边栏显示。侧边栏的 agent 卡片显示 `route_wait`：哪一条在等、为什么、下次何时复查。

## 失败与重试

发生失败后冷却该账号，其他可用线路继续尝试。断线、超时和服务过载等可重试故障从 15 秒开始，恢复尝试仍失败才翻倍，最多 5 分钟，成功后重置。恢复尝试成功后，本实例里等待线路的任务立即重新检查可用性。已在途的多个请求失败时共享同一轮冷却。鉴权、余额不足、模型不存在等其他失败仍按 5 分钟冷却。

- 供应商返回 `cyber_policy` 时，当前请求以拒绝回执停止。其他任务继续按该账号的正常可用性选路。
- 服务给出了更长的 `Retry-After`、额度重置时间或余额恢复时间时，按更晚的那个来。
- 全部条目不可用：本轮结束，在最早的复查时间自动接续，直到有一条能用。等待期间工作台仍显示 `run`，原因是重试，等待本身不发模型请求。
- 额度耗尽的账号在重置时间之前不会重试；重置到达后只允许一次探测，避免并发项目同时打满。
- 还没有用量回执的账号，首次请求也独占探测。同账号的其他条目共享这次等待，其他可用账号仍可接续。
- 已知恢复时间时最迟 15 分钟复查一次；没有已知恢复时间或更早的重试时，5 分钟复查一次。

请求本身有错（例如工具参数非法）时不会靠换线路解决，按普通模型错误处理：先修请求，而不是刷遍所有账号。

## 凭据与登录

- **ChatGPT**：设置页显示当前账号、计划有效期与周额度。已登录时按钮是「重新登录」，未登录时是「登录 ChatGPT」。多条 GPT 条目各自登录，互不覆盖。
- **火山 Coding Plan**：粘贴 API key，或从本机 Pi `auth.json` 的 `volcengineN` 条目读取。Praxis2 不调用方舟 CLI，也不显示方舟控制台余额；额度只来自推理响应里的窗口信息，每 5 分钟复查一次。
- **DeepSeek 官方**：粘贴 key。余额来自 `GET /user/balance`，花费按官方人民币单价估算。谷价规则见[本机配置](#本机配置)。
- **自建 / 本地**：选 Chat Completions 或 Responses，填 `/v1` 地址与模型 ID；回环地址可不填 key。

## 迁移与命令行

没有任何配置文件时，按本机现有的凭据派生一份初始列表，顺序就是优先级：默认登录的 ChatGPT → Pi 里的每个火山入口 → 存在官方 DeepSeek key 时再补一条谷价条目。模型与 effort 填各类型的默认值（`gpt-6.2-sol`、`deepseek-v4.1-flash-economy`、`deepseek-flash`，effort 都是 `medium`），条目 id 稳定（`main`、`volcengineN`、`deepseek`）。派生结果**立刻写成 v2 文件（模式 0600）**，之后一律以文件为准；要按当前凭据重新派生，删掉 `workbench.json` 再启动即可。

读到只有 `kind` 的旧配置时，同样展开成条目：`chatgpt` 登录 → 一条 GPT 条目；每个可用的 Pi 火山入口 → 一条火山条目；旧的 DeepSeek key → 一条谷价条目；`kind: auto` 的 `reserve` 迁移成 GPT 条目的预留百分比。下次保存时写成 v2，原始文件不再使用。

命令行覆盖只作用于本次进程，不写回配置：

| 参数 | 作用 |
| --- | --- |
| `--provider <type>` | 只用这一种类型的条目（调试用）。 |
| `--pi-auth-entry NAME` | 火山条目改用指定 Pi 入口。 |
| `--reserve-cny N` | 给没有显式设置 `reserve_cny` 的官方 DeepSeek 条目设默认余额门槛。 |
| `--paid-hour-cny N` | 工作区滚动一小时花费门槛，超过就暂停付费线路。 |
| `--paid-project PATH` | 仅允许指定目录及下级使用计费的官方 DeepSeek 线路，可重复。其他已调度项目仍可用套餐线路。 |
| `--reserve-percent N` | 给没有显式预留的订阅条目设默认预留百分比。 |

小时阈值依据已经记录的费用，含失败尝试中可计量的费用。首个请求或多个在途请求可能让花费越过阈值。供应商未返回计量时，回执保留失败次数，金额仍缺测。

`PRAXIS2_CHATGPT_AUTH_FILE` 覆盖默认 GPT 凭据路径；`PRAXIS2_PI_AUTH_FILE` 覆盖 Pi 凭据路径；`PRAXIS2_MODEL_API_KEY` 作为无条目时的单线路 key。

自托管 Chat Completions 线路应将 `PRAXIS2_CONTEXT_WINDOW_TOKENS` 设为引擎容量与目标请求预算的较小值，并用 `PRAXIS2_MAX_OUTPUT_TOKENS` 预留生成。显式窗口会在 HTTP 请求前检查序列化正文、工具 schema 和输出预留。当前实现按文本字节保守估计，没有共享 tokenizer，可能提前拒绝；引擎仍是实际计数的权威。超窗属于单个请求，不记作线路冷却。

对于支持 `/apply-template` 和 `/tokenize` 的 llama.cpp 服务，可将 `PRAXIS2_LLAMA_CPP_TOKENIZER_URL` 设为该线路的完整 `/v1` 地址。纯文本请求的字节估计超预算时，先用同一服务的聊天模板和 tokenizer 计算输入。多模态请求、接口不支持或回执无有效计数时沿用字节门禁。已配置的计数服务遇到连接故障或可重试的 HTTP 错误时，按线路退避接续，在取得有效计数前不发送可能超窗的推理请求。

## 本机配置

各条目默认请求 `medium`；`chatgpt` 使用原生重放，DeepSeek 官方与火山 Flash Economy 把 `medium` 映射为 `high`。 [DeepSeek 档位说明](https://api-docs.deepseek.com/guides/thinking_mode/) · [火山模型说明](https://console.volcengine.com/ark/region%3Acn-beijing/docs/deepseek-v4-1-flash)

DeepSeek 官方按北京时间区分峰谷价：工作日 09:00–12:00 与 14:00–18:00 为峰价，其余时间与周末、法定节假日为谷价，谷价按官方价目减半。谷价条目自动跳过峰价时段。 [DeepSeek 价格](https://api-docs.deepseek.com/quick_start/pricing)

ChatGPT 的周额度可以与 Codex 等客户端共享，Praxis2 只能按已知读数守住预留；应用侧周上限仍需在 ChatGPT「设置 → 用量」里设置。 [ChatGPT 用量页](https://chatgpt.com/settings/usage)

火山 Coding Plan 的推理拒绝若给出已耗尽窗口与重置时间，Praxis2 把该窗口余量记为 0% 并等到重置。5 小时、周、月窗口各自独立，任一耗尽即跳过该账号。 [Coding Plan 常见问题](https://docs.volcengine.com/docs/ark/coding-plan-personal-faq?lang=zh)
