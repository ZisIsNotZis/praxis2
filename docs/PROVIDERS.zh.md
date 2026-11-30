# 模型服务、额度与轨迹

Praxis2 在同一项目里可以换模型和账号。先选足以完成当前工作的模型，再用订阅额度、等待时间和已知成本决定怎么继续。工作目标、已完成的动作和可用证据随轨迹保留。

项目选择、账号冷却、额度观测跨进程保留，跨协议从同一公开工具轨迹继续。各线路默认请求 `medium`，显式档位可覆盖默认值。ChatGPT 默认原生重放。DeepSeek 官方和火山 DeepSeek V4.1 Flash Economy 都将 `medium` 映射为 `high`。 [DeepSeek 档位说明](https://api-docs.deepseek.com/guides/thinking_mode/) · [火山模型说明](https://console.volcengine.com/ark/region%3Acn-beijing/docs/deepseek-v4-1-flash)

OpenAI 公开接口返回的请求速率计数与订阅余量分别记录。本地额度数据源和策略开关见[本机配置](#本机配置)。

## 服务与路由

一条可用线路绑定账号、端点、协议、模型与推理档位。配置接受服务声明支持的任意档位，适配器负责映射和校验。切换时使用目标线路的配置，档位名相同也可能表示不同的计算预算。自部署服务按协议和实测能力接入，额度可以来自本机调度器，也可以显示未知。

| 初始优先级 | 线路 | 策略 |
| --- | --- | --- |
| 1 | ChatGPT 订阅，`gpt-6.2-sol:medium` | 首选 Responses。已知适用窗口任一达到 85% 已用，就让自动运行离开该账号，给操作者留约 15%。 |
| 2 | 火山方舟 Coding Plan，`deepseek-v4.1-flash-economy:medium` | 依次使用显式配置的订阅账号。兼容入口的能力和额度来源见下文。 |
| 3 | DeepSeek 官方 API，`medium` | 订阅与可选本地线路均不可用时，仅在北京时间谷价时段发出请求。 [谷价规则](#本机配置) |
| 可配置 | 其他订阅、API 或本地服务 | 提供可用能力、额度来源和排序。其他付费线路需要显式加入自动池。 |

自动模式在每次请求开始时选择最高的可用层级。同一层内沿用健康账号，火山优先保留当前账号。ChatGPT 恢复后在下一次请求切回；任一订阅恢复后停止使用按量后备。在线路间切换和手动选择都发生在请求边界；已经发出的模型请求和已经执行的工具按原线路结算。手动选择可以固定线路或恢复自动模式，状态中始终能看到有效选择及原因。

限额按共享的账号与订阅额度归集，避免多个项目或模型把同一个用量窗口重复算成余额。远端数据可读时显示剩余百分比或次数、窗口、重置时间和更新时间，并在调度层统筹并发请求。每次发出请求时检查最新可用证据，订阅同时在其他客户端消耗时只能尽力守住预留。无法读取、已过期或模型归属未知时明确显示状态；本地估算单列，不能用于宣称 15% 已保留。需要严格预留时，额度无法核实的账号等待下一次有效观测或走其他线路。ChatGPT 用量页和方舟控制台已知可供人工查看，自动读取需要已获授权且可验证的接口。 [ChatGPT 用量页](https://chatgpt.com/settings/usage) · [方舟 Coding Plan 常见问题](https://docs.volcengine.com/docs/ark/coding-plan-personal-faq?lang=zh)

请求失败时按端点文档、错误体和响应头判断。用量耗尽、并发限制、临时过载、账号授权失效、模型能力不符和请求本身有误各自处理。HTTP 422 的具体含义由服务决定。对火山 Coding Plan，只有额度错误码和明确的耗尽窗口及未来重置时间同时出现时，422 才触发账号冷却和切换。可恢复或线路特有的故障可以切换；同一个错误请求在所有线路上原样重试会浪费额度，应先修复它。全部线路暂不可用时，保存待完成的工作和每条线路的下次探测时间，到期自动继续。优先遵守服务的重试或重置信号。额度耗尽但缺少恢复时间时，按账号退避 1、2、4 小时，达到 4 小时后持续重试。普通临时故障用较短的带抖动指数退避。配置或授权失效的线路在状态变化后重新核验。重启恢复等待状态；操作者明确暂停时停止发出请求。

已知恢复时间时，本地状态最迟每 15 分钟复查。未知时最迟每分钟复查。任何更早的线路期限优先，手动切线可提前唤醒已调度的等待项目。状态复查不发模型请求。

共享账号离开冷却时只开放一次探测。其他项目可以用下一条合格线路，或等探测完成再试。探测的占用有过期时间，进程意外退出后可以重新接管。普通可用线路仍允许并行工作。

## 额度来源

工作台按已配置的订阅窗口显示读数和缺测状态。ChatGPT 默认可在周额度缺测时尝试，由服务端执行已设置的应用上限。共享用量受限会在冷却期间单独显示，周额度仍按实际读数或缺测显示。开启严格预留后，自动选路需要有效周窗口。火山开启严格模式时需要有效的 5 小时、周和月三个窗口，只读到部分窗口时仍可查看已知值。

火山 Coding Plan 的推理拒绝若明确给出已耗尽的窗口及重置时间，Praxis2 会记录该窗口余量为 0%，自动调度等到重置后再尝试该账号。即使这条观测已过常规新鲜期，已知的耗尽状态仍持续到重置时间。重置时间到达只允许重新探测，新的余量需重新读取。

- **ChatGPT**。在「设置 → 用量」查看共享周额度，可为实际授权的 Praxis 或 Praxis2 设置应用周上限。官方页面示例按 10 个百分点一档；若页面提供相同选项，90% 将这个应用的周用量限制在总额度的九成，80% 则限制在八成。其他客户端仍可消耗共享额度，因此应用上限需要配合 Praxis2 的 15% 实时余量门槛。Codex App Server 的 `account/rateLimits/read` 按 `limitId` 返回额度。本机实测有一个 10080 分钟的窗口。Sign in with ChatGPT 官方说明接入应用会消耗 Codex / ChatGPT Work 的用量，但未给出 Responses OAuth 线路与 App Server `limitId` 的对应关系。采集接入前须核实账号、工作区和具体额度桶。 [应用额度](https://learn.chatgpt.com/docs/sign-in-with-chatgpt) · [Codex 额度接口](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt)
- **火山 Coding Plan**。每个账号分别查看 5 小时、周和月窗口，任一窗口耗尽即影响该账号的请求资格。官方个人版流程用 `arkcli auth login` 登录账号，再用 `arkcli usage plan --product coding-plan` 查询套餐快照。用量查询需要与推理账号匹配的 CLI 登录；Pi 推理 Key 不能单独查询套餐。本机登录、绑定和重登步骤见[本机配置](#本机配置)。 [个人版 CLI 登录](https://console.volcengine.com/ark/region%3Acn-beijing/docs/coding-plan-personal-ark-cli) · [方舟用量 CLI](https://docs.volcengine.com/docs/ark/usage-and-diagnostics?lang=zh) · [个人版额度窗口](https://console.volcengine.com/ark/region%3Acn-beijing/docs/coding-plan-personal-faq)
- **DeepSeek 官方按量**。用 `GET /user/balance` 查各币种余额及可用状态。单线路与自动模式里的手动线路列表均显示余额。查询失败时标出上次读数。首次查询失败时区分缺少官方凭据、授权被拒和其他查询失败。余额查询不改变自动选路资格。 [DeepSeek 余额接口](https://api-docs.deepseek.com/api/get-user-balance/)

本机现有 Codex 和 Praxis2 的登录声明中，邮箱一致，OAuth subject 不同，且缺少可直接比对的工作区或额度池标识。两条线路是否共享这份周额度仍待验证。

## 协议与能力

- ChatGPT 走已授权的 Sign in with ChatGPT 注册与 Responses。已有注册能覆盖 Praxis2 时可以沿用。将模型、工具、注册范围和配额能力作为配置和实测事实。无状态重放用返回的 `reasoning.encrypted_content` 和原生输出项。 [Sign in with ChatGPT 预览限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) · [OpenAI 推理指南](https://developers.openai.com/api/docs/guides/reasoning)
- 火山 Coding Plan 提供 Anthropic 和 OpenAI 兼容入口。OpenAI 兼容入口已验证 Flash Economy 普通回答和两请求工具闭环。端点接受 `reasoning_effort=high`，第二次请求省略历史思考也能完成。Vibe 根轨迹实测三个账号都完成了 high 档请求。已知超额响应提供窗口与重置时间时用于退避。日常剩余百分比仍需要独立额度来源。档位实际计算预算和 Responses 支持仍待验证。 [Anthropic 兼容入口](https://ark.cn-beijing.volces.com/api/coding) · [OpenAI 兼容入口](https://ark.cn-beijing.volces.com/api/coding/v3) · [方舟接入指南](https://docs.volcengine.com/docs/ark/coding-plan-personal-get-started?lang=zh) · [方舟错误码](https://console.volcengine.com/ark/region:cn-beijing/docs/error-codes)

  方舟 Coding Plan 为 Flash Economy 公布了 1024K 上下文窗口。Praxis2 以保守的 1,000,000 token 作为该线路的默认压力判断窗口，沿用 `PRAXIS2_CONTEXT_WINDOW_TOKENS` 和绝对 token 提醒门槛。按五个项目各最多 30 MiB 的顶层轨迹尾部抽样，旧的 128,000 默认值曾使 Dojo 与 Monopoly12 共出现 8 次极限压力提醒，最大对应输入为 122,702 token。 [方舟 Coding Plan 套餐概览](https://docs.volcengine.com/docs/ark/coding-plan-personal-plan-overview?lang=zh)
- DeepSeek 官方支持 Chat Completions、Anthropic Messages 和一部分 Responses。官方 Responses 文档目前把原生 `web_search` 限定在 `deepseek-v4-pro`；模型通过受支持的服务端搜索或抓取只计模型 token。客户端直接调用搜索 API 有单独价格。火山线路的能力和计价独立验证。服务端工具输出带来源进入轨迹，相同调用不会再由本地工具执行。 [DeepSeek Responses](https://api-docs.deepseek.com/zh-cn/guides/responses_api/) · [DeepSeek 搜索](https://api-docs.deepseek.com/zh-cn/guides/search/)
- DeepSeek 或兼容模型适合把后续工作需要的结论、约束和证据写进简洁正文。协议允许时省略历史思考，兼容端点要求字段且已验证接受空值时传空。DeepSeek 官方 Chat Completions 在请求带 `tools` 时要求带回此前回合的完整思考，即使某回合没有调用工具。该线路按协议保留必要的原生内容，或者换用满足任务和成本要求的模式。 [DeepSeek 思考模式](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/) · [DeepSeek Anthropic 兼容说明](https://api-docs.deepseek.com/zh-cn/guides/anthropic_api/)

## 同一轨迹如何重放

沿用一份事件轨迹。事件记录实际到达次序、模型看到的输入截止位置、公开正文、图片、工具调用和结果。推理附件按类型区分明文、加密载荷和服务确实提供的摘要，并分别标明可见范围与重放作用域。正文中的决定和证据可跨线路恢复，私有附件只交给兼容的原线路。Praxis1 的 `praxis/chatml.py` 可以参考输入截止位置和异步事件折叠，Praxis2 保留现有执行模型。

适配器从同一个历史边界构造 Responses item、Chat Completions message 或 Anthropic content block，保持实际输入顺序、调用 ID、参数、并行结果及图片关联。流式片段可以展示进度。完整且校验通过的调用先写入轨迹再执行，工具结果先持久化再进入下一次模型请求。断流留下的半截调用不能执行；执行结果未知时根据持久化回执和工具的幂等性恢复。请求过程中到达的新消息留给后续输入，不能插入模型已经看到的前缀。

Responses 匹配已验证的端点、模型和授权作用域，检查精确的输入前缀及公开输出投影后，再回放原生项的顺序、调用 ID、参数原串和加密思考。重放结构被明确拒绝时可从可移植历史重建一次，保留失败请求记录。切换线路或整理上下文时使用相应的新前缀；原生签名和密文只用于其支持的边界。旧记录继续可读，不能识别的旧附件仍留在原轨迹，靠已保存的公开内容继续。 [OpenAI 前缀与重放](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged)

## 账目、凭据与验证

每次尝试关联线路、模型、档位和触发原因，记录延迟、上游返回的输入／缓存／输出及推理 token，以及可知的费用和订阅扣量。失败、重试、切换导致的冷前缀也纳入比较；上游没有提供的数据明确为未知。界面汇总所有已配置线路和用量状态，调试记录可顺着请求找到重放命中、回退或等待的证据。

账号凭据从本机已授权来源读取。火山可通过 `~/.pi/agent/auth.json` 解析显式选择的账号；令牌、刷新令牌和原始响应头不进入轨迹、日志或 Git。使用账号标签与脱敏的请求标识诊断问题，原生推理附件按私有项目数据处理。

用确定性样例覆盖跨协议切换、并行工具与图片、断流、旧记录、额度预留和重启续等。隔离工作区已通过自动入口收到 ChatGPT `gpt-6.2-sol:high` 订阅回执，方舟端点通过了单账号工具闭环。实跑时比较同一垂直切片是否完成以及验收质量，再比较总 token、实际用量、重试和等待。复杂项目的长期记录用于判断使用哪条线路更划算。

## 本机配置

`python -m praxis2 chatgpt-login` 使用现有已授权的注册入口。自动模式可以重复传入 `--pi-auth-entry` 指定火山账号顺序。用 `routes --path PROJECT --pin LABEL` 固定选择，`--auto` 恢复自动。单线路兼容端点通过 `PRAXIS2_MODEL_BASE_URL` 和 `PRAXIS2_MODEL_ID` 配置。用 `--reasoning-effort` 覆盖档位，在用量回执核对实际发送值。

用 `PRAXIS2_AUTO_DEEPSEEK=0` 将官方按量 DeepSeek 从自动模式的候选和手动可选线路中移出，恢复时设为 `1`。本机后备可用 `PRAXIS2_AUTO_LOCAL=1` 加入自动模式，并设置 `PRAXIS2_LOCAL_BASE_URL`、`PRAXIS2_LOCAL_MODEL_ID` 和可选的 `PRAXIS2_LOCAL_API_KEY`。端点须为回环地址。该后备和工作台 CLI 直接连接本机，不经过环境变量配置的 HTTP 代理。路由状态默认保存在 `~/.local/state/praxis2/routing.json`，测试可用 `PRAXIS2_ROUTING_STATE` 隔离。

ChatGPT 直连不可用时，`PRAXIS2_CHATGPT_HTTPS_PROXY` 可指向已授权回环代理，只用于认证和 Responses。未验证的周额度池或来源维持未知。

有授权的采集器可原子更新 `PRAXIS2_QUOTA_FILE` 指向的 JSON，默认与路由状态同目录的 `quota.json`。键为 `routes` 返回的线路标签，值为该账号本次观测的所有窗口。每个窗口给出 `scope: "subscription"`、`used_percent`、Unix 秒 `observed_at` 和可选的 Unix 秒 `reset_at`。用 `name` 标记 `5-hour`、`weekly` 或 `monthly`，工作台会分窗口显示。同一账号的具名快照中，窗口名必须受支持且唯一，每条订阅读数都要有名称。采集读数与推理回执按窗口合并：某个窗口已有更新的读数时保留它，同时接收同一份采集快照里的其他窗口。读数写入路由状态，重启后按原观察时间和重置时间判断是否仍可用。API 请求速率计数另记在用量回执。设 `PRAXIS2_AUTO_REQUIRE_QUOTA=1` 时，自动模式只有拿到有效订阅数据才使用相应云线路。只要求 ChatGPT 严格预留时，用 `PRAXIS2_CHATGPT_REQUIRE_QUOTA=1`。默认可在 ChatGPT 周读数未知时发出请求，依赖 OpenAI 的应用上限。共享池的 15% 预留只在已知周余量时执行，应用上限约束单个应用的用量。

本机每个火山账号用 `scripts/arkcli-account.sh PI_ENTRY auth login` 单独登录。已有 `praxis2-ark-quota.timer` 按本机私有绑定采集并汇合快照。手动转换用 `python -m praxis2.quota_import --coding-plan PI_ENTRY VOLC_ACCOUNT_ID SNAPSHOT.json`，可重复传参。确认快照账号与 Pi 推理入口一致。保留其他线路读数，原子替换额度文件。凭据和账号绑定留在本机。

官方 DeepSeek 推理按北京时间选路，并在载荷和凭据准备完毕后、发出请求前再次核对谷价时段。周一至周五从 09:00 和 14:00 起进入高峰，从 12:00 和 18:00 起恢复谷价。周末与中国全国法定节日全天放行。内置日历覆盖 2026 至 2027 年，仅将明文规定的全国法定节日视作工作日高峰的例外。额外调休假日按普通时段保守处理，未录入的年份也沿用普通时段。自动、项目固定线路和直接指定官方端点均遵守此限制。

上游实际请求的失败与本地额度重查分别记录。无合格线路时，本地定时重查共享路由和授权采集快照，不为探查而构建模型上下文。比较失败和切换耗时用同线路、同档位的回执。`PRAXIS2_MODEL_TIMEOUT_S` 及 `PRAXIS2_VOLCENGINE_MODEL_TIMEOUT_S` 可分别配置默认和火山请求超时。

自动模式可用 `serve --paid-hour-cny AMOUNT` 给本工作区设置滚动一小时的按量接续门槛，默认不设。达到门槛后，暂缓新的官方按量模型请求，订阅与本地线路继续可选。已有请求照常收尾。已有计价回执随轨迹接回，最早在窗口内已记费用降到门槛以下时再考虑按量线路，仍须满足谷价、余额和服务限制。线路详情的 `spending_hold_until` 标明本项原因。门槛使用本机工作区已记录的人民币估算，费用缺测和在途请求仍可能使账单超过该数值；用它控制新增请求的节奏。

早期切换与热前缀对照见[归档索引](archive/INDEX.zh.md#实跑证据入口)。
