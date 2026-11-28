# 模型服务、额度与轨迹

Praxis2 在同一项目里可以换模型和账号。先选足以完成当前工作的模型，再用订阅额度、等待时间和已知成本决定怎么继续。工作目标、已完成的动作和可用证据随轨迹保留。

项目选择、账号冷却、额度观测跨进程保留，跨协议从同一公开工具轨迹继续。各线路默认请求 `medium`，显式档位可覆盖默认值。ChatGPT 默认原生重放。DeepSeek 官方和火山 DeepSeek V4.1 Flash Economy 都将 `medium` 映射为 `high`。 [DeepSeek 档位说明](https://api-docs.deepseek.com/guides/thinking_mode/) · [火山模型说明](https://console.volcengine.com/ark/region%3Acn-beijing/docs/deepseek-v4-1-flash)

OpenAI 公开接口返回的请求速率计数与订阅余量分别记录。本地额度数据源和策略开关见运行手册。 [运行手册](OPERATIONS.zh.md)

## 服务与路由

一条可用线路绑定账号、端点、协议、模型与推理档位。配置接受服务声明支持的任意档位，适配器负责映射和校验。切换时使用目标线路的配置，档位名相同也可能表示不同的计算预算。自部署服务按协议和实测能力接入，额度可以来自本机调度器，也可以显示未知。

| 初始优先级 | 线路 | 策略 |
| --- | --- | --- |
| 1 | ChatGPT 订阅，`gpt-6.2-sol:medium` | 首选 Responses。已知适用窗口任一达到 85% 已用，就让自动运行离开该账号，给操作者留约 15%。 |
| 2 | 火山方舟 Coding Plan，`deepseek-v4.1-flash-economy:medium` | 依次使用显式配置的订阅账号。方舟将 `medium` 按 `high` 执行。兼容入口的工具轮次和额度来源见下文。 |
| 3 | DeepSeek 官方 API，`medium` | 订阅与可选本地线路均不可用时，仅在北京时间谷价时段发出请求。 [谷价规则](OPERATIONS.zh.md#启动与观察) |
| 可配置 | 其他订阅、API 或本地服务 | 提供可用能力、额度来源和排序。其他付费线路需要显式加入自动池。 |

自动模式在每次请求开始时选择最高的可用层级。同一层内沿用健康账号，火山优先保留当前账号。ChatGPT 恢复后在下一次请求切回；任一订阅恢复后停止使用按量后备。在线路间切换和手动选择都发生在请求边界；已经发出的模型请求和已经执行的工具按原线路结算。手动选择可以固定线路或恢复自动模式，状态中始终能看到有效选择及原因。

限额按共享的账号与订阅额度归集，避免多个项目或模型把同一个用量窗口重复算成余额。远端数据可读时显示剩余百分比或次数、窗口、重置时间和更新时间，并在调度层统筹并发请求。每次发出请求时检查最新可用证据，订阅同时在其他客户端消耗时只能尽力守住预留。无法读取、已过期或模型归属未知时明确显示状态；本地估算单列，不能用于宣称 15% 已保留。需要严格预留时，额度无法核实的账号等待下一次有效观测或走其他线路。ChatGPT 用量页和方舟控制台已知可供人工查看，自动读取需要已获授权且可验证的接口。 [ChatGPT 用量页](https://chatgpt.com/settings/usage) · [方舟 Coding Plan 常见问题](https://docs.volcengine.com/docs/ark/coding-plan-personal-faq?lang=zh)

请求失败时按端点文档、错误体和响应头判断。用量耗尽、并发限制、临时过载、账号授权失效、模型能力不符和请求本身有误各自处理。HTTP 422 的具体含义由服务决定。对火山 Coding Plan，只有额度错误码和明确的耗尽窗口及未来重置时间同时出现时，422 才触发账号冷却和切换。可恢复或线路特有的故障可以切换；同一个错误请求在所有线路上原样重试会浪费额度，应先修复它。全部线路暂不可用时，保存待完成的工作和每条线路的下次探测时间，到期自动继续。优先遵守服务的重试或重置信号。额度耗尽但缺少恢复时间时，按账号退避 1、2、4 小时，达到 4 小时后持续重试。普通临时故障用较短的带抖动指数退避。配置或授权失效的线路在状态变化后重新核验。重启恢复等待状态；操作者明确暂停时停止发出请求。

共享账号离开冷却时只开放一次探测。其他项目可以用下一条合格线路，或等探测完成再试。探测的占用有过期时间，进程意外退出后可以重新接管。普通可用线路仍允许并行工作。

## 额度来源

工作台按已配置的订阅窗口显示读数和缺测状态。ChatGPT 默认可在周额度缺测时尝试，由服务端执行已设置的应用上限。开启严格预留后，自动选路需要有效周窗口。火山开启严格模式时需要有效的 5 小时、周和月三个窗口，只读到部分窗口时仍可查看已知值。

火山 Coding Plan 的推理拒绝若明确给出已耗尽的窗口及重置时间，Praxis2 会记录该窗口余量为 0%，自动调度等到重置后再尝试该账号。即使这条观测已过常规新鲜期，已知的耗尽状态仍持续到重置时间。重置时间到达只允许重新探测，新的余量需重新读取。

- **ChatGPT**。在「设置 → 用量」查看共享周额度，可为实际授权的 Praxis 或 Praxis2 设置应用周上限。官方页面示例按 10 个百分点一档；若页面提供相同选项，90% 将这个应用的周用量限制在总额度的九成，80% 则限制在八成。其他客户端仍可消耗共享额度，因此应用上限需要配合 Praxis2 的 15% 实时余量门槛。Codex App Server 的 `account/rateLimits/read` 按 `limitId` 返回额度。本机实测有一个 10080 分钟的窗口。Sign in with ChatGPT 官方说明接入应用会消耗 Codex / ChatGPT Work 的用量，但未给出 Responses OAuth 线路与 App Server `limitId` 的对应关系。采集接入前须核实账号、工作区和具体额度桶。 [应用额度](https://learn.chatgpt.com/docs/sign-in-with-chatgpt) · [Codex 额度接口](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt)
- **火山 Coding Plan**。每个账号分别查看 5 小时、周和月窗口，任一窗口耗尽即影响该账号的请求资格。官方个人版流程用 `arkcli auth login` 登录账号，再用 `arkcli usage plan --product coding-plan` 查询套餐快照。绑定采集器时需核对每个查询会话对应的推理账号。Pi 文件中的推理 Key 已用于调用，本机用 Ark CLI 1.0.65 实测，当前没有套餐查询登录。各 Pi 推理 Key 分别通过 `ARK_API_KEY` 传入时，套餐查询仍返回未配置。各账号仍需绑定可验证的套餐查询会话。 [个人版 CLI 登录](https://console.volcengine.com/ark/region%3Acn-beijing/docs/coding-plan-personal-ark-cli) · [方舟用量 CLI](https://docs.volcengine.com/docs/ark/usage-and-diagnostics?lang=zh) · [个人版额度窗口](https://console.volcengine.com/ark/region%3Acn-beijing/docs/coding-plan-personal-faq)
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

2026-11-25 的 Vibe 首轮在 ChatGPT 传输失败后自动切到火山 Flash Economy，写入一条工具回执。成功请求有 44,400 个输入 token，缓存命中为 0。这是对现有长轨迹接续的实测，也是继续排查切换时首次请求成本的对照。可用工作区根轨迹的 04:45:14 UTC 用量回执复核。

同一条火山线路的随后两轮分别命中 44,288/45,159 和 45,056/45,760 个输入 token（约 98%）。接续成本应分别核对首次冷前缀和留在线路后的热前缀。两轮回执同时确认了项目继续执行，不能由首轮零命中推断持续零命中。

同日数学项目的火山回合耗尽 8,192 个输出 token。该端点在省略 effort 的恢复请求中仍默认开启思考，又耗尽了输出。现在短重试显式关闭思考。独立实测短请求返回 7 个输出 token，其中推理为 0。项目级恢复仍以接续后的工具或正文回执为准。 [方舟深度思考](https://docs.volcengine.com/docs/ark/deep-thinking?lang=en)

同日上午根目录及其直接子目录的首批 355 条带火山线路的用量回执覆盖 11 个目录。供应商报告约 1,633 万输入 token、1,534 万缓存命中（约 94%），以及约 41.2 万输出 token，其中约 31.1 万为推理。9 条失败都在第一账号，用尽 8,192 个输出 token 且全部用于推理。该样本用于定位重试与输出预算的压力，包含修复上线前后的回执；它不衡量订阅扣量、未上报的失败用量或交付质量。

修复上线后，`agentworld` 和 `fat_kakeya_needle` 分别在 05:12:23 和 05:13:17 UTC 遇到新的 8,192-token 输出上限。随后分别在约 9 秒和 4 秒内写入短重试用量和工具回执。两次输出为 212 和 106 token，推理均为 0。恢复已在真实项目验证，常规 `high` 回合仍可能耗尽预算。

06:41 UTC 自动池进入全部退避状态，后备账号可用后自行恢复。06:49 UTC 更新加入共享冷却探测，保留旧工作和受管进程。更新后的实跑又观察到第三火山账号成功回合以及明确的 `429 AccountQuotaExceeded` 回执。按量 DeepSeek 未参与自动恢复。这些回执用于区分账号限制与实际线路恢复，不能推算未知订阅余额。

2026-11-26 07:20:11（UTC+8）第一火山账号的已知冷却到期。实跑先观察到一个在途项目，07:20:59 根目录 `/api/stats` 采样确认该目录成功回合从 16,920 增至 16,921，回执确认为第一火山账号的 `deepseek-v4-1-flash-economy:high`。该接口按 `path` 统计，省略时只读根目录。约 07:28 对各目录轨迹按同一恢复时间汇总，15 个活动目录共完成 325 个回合，均走第一火山账号，输入缓存命中量约占 96.4%。恢复期间没有手动切换、补跑或重启。

同日 07:48:50，第一火山账号再次明确报告 5 小时窗口耗尽，下一次重置为 12:20:11。按恢复期轨迹分页汇总，15 个目录有 1,198 个成功用量回执，输入 81,705,774 token，其中缓存命中 79,165,312（96.9%），输出 1,460,604。拒绝之后收到的最后 11 个成功回执都来自拒绝前已开始的轮次。该窗口约半小时的实际可用时间可用于评估并发消耗；回执数与 token 数不能换算成套餐扣量。第二账号最早待 09:01:14 重置。

`python -m praxis2 --port 8787 stats --workspace` 读取当前实例各目录的累计回合、等待回执和输入用量，缓存命中率按已测输入 token 加权。单目录详情仍通过 `stats --path DIRECTORY` 查看。

07:15 UTC，ChatGPT 在仅对认证和 Responses 启用宿主回环代理后恢复。接下来的约一分钟内，根目录和 12 个项目目录共记录 15 条含原生项的成功回执，均无需回退投影。这验证了恢复后跨多个在途项目继续工具回合。额度百分比仍缺测，成功回执仅表示对应请求获得服务。

10:50:48 UTC，Vibe 更新 Praxis2 后继续用原生重放。恢复后的根目录抽检有 18 条记录原生重放的请求，17 条携带原生项，未记录重试或投影回退。计数限于这个时间窗口与根目录轨迹，不能据此推断所有项目的重放结果。
