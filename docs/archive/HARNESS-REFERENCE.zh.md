> 历史资料。当前契约从 [文档索引](../INDEX.zh.md) 进入。

# Praxis2 Harness 设计

这里维护当前设计契约。实际部署与验证进度见 [运行记录](FIELD.zh.md)，以前的设计见 [历史版本](DESIGN.v1.zh.md)。工具签名省略统一的可选参数 `reason=""`。

## 1. 工作方式

一个目录对应一个 Agent、一条追加式轨迹和一份可以继续工作的记忆。从某个项目目录独立启动和从上级派工使用同一份目录记忆。没有新建 session 的常规入口。隔离实验用另一个目录。

每个 Agent 串行收集事件、请求模型、按顺序执行工具，再决定继续或停下。不同 Agent 可同时推进。

父级负责目标、切分、需要协调的决策和验收。子级负责自己目录内的工作和进一步分工。向下用 `tasks` 共享父级记忆、追加任务。子级围绕自己的任务工作，收尾时保存自己以后还要用的记忆。Harness 把收尾结果连同这份记忆放到父级上下文里，子级只写一份。普通输入是文本，Agent 自己选工具。

目录路径向模型尽量用接收者视角。自己是 `.`，上级是实际相对目录，可能是 `../..`。UI 根显示真实绝对目录，子级显示相对组织父级的目录。操作入口接受工作区相对路径或工作区内的绝对路径。文件工具相对 Agent 自己的目录。统一解析真实路径后再验边界，Windows 按文件系统实际大小写行为解析。

工作区内的普通文件可跨属主读。写、移动、删除、Git 写入（若将来支持）和进程 cwd 不穿过其他有效 Agent 的目录。拒绝跨属主操作时，回执也指出可直接用 `read`、`grep` 或 `tree` 查看普通证据。主管曾把进程 cwd 被拒理解为无法读取子目录，因而把转交文件当成验收前提。Harness 记录和 Git 内部文件有专门的读取入口。文件系统权限仍以宿主为准，外部进程的 cwd 不是沙箱。

检查写入权限时沿目标的祖先目录查属主。遇到解任节点继续往下，遇到直接负责的子级就停止。目录索引随组织树更新，每次检查只看目标路径经过的目录，工作区里其他项目的数量不影响查找范围。

## 2. 系统提示词

系统消息由英文外壳和初始化时加载的 `AGENTS.md` 组成。外壳只提供当前工作目录、段落来源和优先级。Praxis2 自带的行为提示放在 `<程序根>/AGENTS.md`，活跃工单、状态和记忆从 user 消息进入。显式入口 skill 的正文也作为 user 素材提供。

普通 `serve` 从根输入建立工单。单独启动由 Skill 驱动的应用时，可选 `serve --entry-skill <name> --turns`。网页和 API 的根输入沿用普通用户消息及正常工具，让应用自己管理提问、作答和等待下一条用户输入。它不为这些输入创建工单，因而一次提问不必经过项目交付确认。用 `--inspect` 则是同样按回合接收输入，同时限制为只读工具。两个选项互斥，子级仍按工单运行。应用沿用一个目录一条轨迹，已有工单按原生命周期处理。

`/api/status` 的 `entry_skill` 给出启动时选用的名称、文件路径和内容 SHA-256。指纹按实际送给模型的 Skill 文本计算，使用 UTF-8、LF，去掉文件 BOM，编辑磁盘文件不改变正在运行的指纹。未选入口 Skill 时值为 `null`。Socratic Mirror 的研究目录与真人入口曾长期加载不同版本，同一名称不足以证明测到了当前用户入口。

完整英文行为提示维护在 [程序根 AGENTS.md](../../AGENTS.md)。

资源由近到远查找 `<当前目录>/.agents` 至 `<Harness 根>/.agents`，再到 `~/.agents`，再到 `<程序根>`。合并时由远到近处理。

- `skills/<name>/SKILL.md` 同名取最近层。初始化扫描名称和描述，逐条进 `skill` 工具说明。无描述时取正文首段的短摘录。调用时按名称加载正文。运行中改资源目录结构，在下次加载时生效。
- `AGENTS.md` 按优先级从高到低拼入 system。最近目录优先，依次往上，最后是 `~/.agents` 和程序根。每段标出完整文件路径，正文原样放进独立围栏，围栏比原文最长的反引号串多一个且至少四个。

例如 system 外壳和第一份资源可以这样呈现。

`````text
Your working directory is D:/work/cache/loader.
Workspace instructions are listed from highest to lowest priority.

AGENTS.md — D:/work/cache/loader/.agents/AGENTS.md
````
Verify both cache load paths when changing invalidation.
````
`````

## 3. 工作记忆、状态和唤醒

首条 user 快照包含自己的活跃工单、正在负责的子工单、最后一次 compact、运行中的进程、便签和计时器。新快照按原始时间从早到晚排列，用 `MM-DD HH:MM | Agent | 类型 | 内容`。缺时间的记录排在末尾并显示 `—`，完整时间仍留轨迹。较早且仍有效的信息尽量留在前缀，新的记录排在后面。已落盘的旧快照保留原投影，直到下次 compact。自己发给每个子级的在途工单，最新一条短工单全文显示。超过 800 字符时保留前 320、后 480 字符并标出 `history(task_id=...)` 原文入口。真实工单常从验收回顾开头，把下一步、边界和回报要求放在末尾，所以首尾都保留。若已有追加，最早一条给出最多 240 字符的预览和原文入口，中间工单仅列编号。主管可以按编号核对工单正文与原因，接单者的在途工单仍自动显示全文。对其他可见 Agent，只显示归属和最后一次 compact。默认向上、向下各一层。解任节点透明且不消耗深度，仍可看到路过节点的最后记忆。祖先的其他孩子不进入视野。统计由轨迹与 UI 持有。

缓存复用依赖连续相同的前缀。按栏目排列时，开头一段自己的记忆变化，后面整段没变的同伴记忆也无法命中。时间排序能让较早、仍有效的条目先留下来。同伴恰好更新了最早的那条时，收益也会消失。保留旧快照的投影让每个 Agent 一直发同一个前缀，直到它实际 compact。

模型快照只采集当前可见的记忆和代持事项。解任标记随保存的记忆保留，`run`、`wait`、`idle` 由工作台按当时的调度和依赖计算，这样保存局部记忆无需遍历整棵树。

新快照也只保存中间子工单的编号。恢复这份快照时本来就只展示编号，保留全文副本会随每次 compact 重写同一批内容。全文仍可通过在途工单或其结清回执查询，已经写入的旧快照继续按原格式读取。

模型上下文只投影当前工作相关、重要、必要的信息。每项事实以负责它的来源为准，在同一份快照出现一次。之后追加实际变化，下一次 compact 用当前值重新生成快照。审读恢复的自身记忆和其他协作者的记忆时，都把其中的判断、行动和计划与目标及证据独立核对，保留可复用的部分。发现会影响结果的偏差，可以用 `message` 告知上级，或用 `tasks` 更新自己负责的子工单。已加载的 skill 正文在当前上下文直接复用，compact 清掉原文后再按需加载。

初始快照示例。实际数据由 Harness 填充。

```text
Working context, oldest first. Saved memories are judgments.
11-20 09:08 | .. | working memory | Keep the public API stable.
11-20 09:10 | .. | task update | Fix the loader and verify both cache paths.
11-20 09:12 | .. | task update | Include a case that crosses a version change.
11-20 09:12 | . | running process | test · cwd D:/work/cache/loader · ["python", "-m", "unittest"]
11-20 09:13 | . | private note | check-in (every 2700s; 1 left): Recheck if the test is still running.
11-20 09:14 | . | working memory | The stale key is built in loader.py.
```

快照后追加自己的工单、进程、便签和计时器变化，以及可见 Agent 的最后记忆和可见范围变化。轨迹保留旧 user 消息。模型在下次 compact 后使用新快照。其他 Agent 的便签、进程、工单和统计不注入模型，自己委派的子工单继续由 Harness 代持。

全新子级在首次派工保存了父级 compact 和工单后再绑定首条快照。已经呈现在首条快照里的工单及对应记忆版本仍存轨迹，发给模型时只出现一次。这样第一次生成直接读到当前判断和目标，省去先读上一版父级判断再纠正。首次绑定之后的实际变化继续按事件追加，接入已有目录也沿用其历史。

生成期间排队的同伴记忆照常落盘。如果本轮 compact 的快照已包含该同伴的同版或更新版本，模型从快照读这条记忆。再次附上排队的版本会重复内容，还可能让旧判断出现在最新判断之后。工单、过程结果和交付回执继续依照各自事件规则投递。

根级和子级都用同一种工单。根级收到用户消息时追加一条，子级收到父级普通派工时追加一条。每条保留自己的时间、来源、编号和原文。工单一直存在，进入 wait 或更新 compact 时保留，进入 idle 时一并结清。闲置后收到新输入就开始下一批工单。

新快照将真人输入标作 `user`，自动监督追加标作 `automated supervisor`。新工单直接保存来源，旧工单在重放时按原输入记录恢复来源。主管经常在同一任务中同时收到真人目标和自动验收后的追加，浓缩后仍需知道各自来自谁，才能正确判断后续纠偏。已经保存的快照沿用原前缀，标签在下次 compact 时更新。

验收短评或一次性观察可用维护命令 `send --note` 送到已有工单、未暂停的 Agent。它照常追加到轨迹并优先投递，下一次 compact 后只靠 Agent 自己保留有用结论。主管可能长期执行一条工单，已经吸收的验收细节若都算任务更新，会随工单反复进入后续快照。新增目标、约束或待办用普通工单更新，让 Harness 保证它们在结清前一直可见。

连续收到两条用户消息时，在模型输入中各保留一条 user。

```text
<|user|> task update 2020-01-01 00:00:00.000: 给我出个旅游攻略
<|user|> task update 2020-01-01 00:00:10.000: 四川的
```

compact 后，仍有效的工单随新快照一起进入第一条 user。界面与轨迹保留各自的完整时间，快照用短时间。

```text
<|user|>
01-01 00:00 | user | task update | 给我出个旅游攻略
01-01 00:00 | user | task update | 四川的
```

收到工单只是唤醒或补充工作。每次 compact 保存一份完整的新记忆，替换当前记忆。旧版本留在追加式轨迹里，重建只取最后一份。

compact 的验收看接手后能否识别目标、沿用可信证据、避开已经验证的弯路，并对下一步做出新判断。需要经常用到或由协作者复核的判断留在 compact。偶尔查找的简短私有便签交给 `memory`，长证据留在可定位的文件中。活跃工单、进程和计时器由 Harness 代持，结清后的约束和结果只在影响后续时带进记忆。

### 代持记忆释放

代持项结束、取消或移交时，Harness 从活跃快照移除该项，并在同一处写释放回执。回执带回建立该项时的工具参数、`reason` 和最终结果。根级工单由普通用户消息建立，带回原时间和正文。移交进程时旧属主收到释放回执，新属主接着由 Harness 代持。

```text
[2026-11-20 09:12:33.104] Process "test" finished with exit code 0.
Started with: process(name="test", argv=["python","-m","unittest"], path=".")
Reason: Verify both cache paths after the fix.
Output: Ran 18 tests. OK.
This item is now yours to remember. The harness no longer tracks it.
```

同一句提醒用于工单结清、进程退出、一次性计时器到期、移除便签或取消计时器。收到后由 Agent 判断什么还值得记。主动解除的同步回执可直接带这段内容，异步结束则作为 user 事件。进入 idle 的确认在保存 compact 前告知将要释放的内容，结清回执留在轨迹，可用 `history` 复查。下次接手从最终 compact 和新的活跃工单开始。更新一条仍在代持的便签不触发释放。普通文件工具的调用和结果只留轨迹，始终没有代持项。

- **重要，默认 1 秒。** 用户输入、给当前 Agent 的新工单或近况请求、自己持有的进程退出、自己所派任务的交付、触发自己的计时器。重要事件的短窗口以最近一条重要输入为准，沉默一秒就发。重启也按这条时间恢复，一般事件会一并投递，且不推迟重要输入。模型同步 tool 结果直接进入本轮结果序列，无需再等这一秒。
- **一般，默认 600 秒。** 可见的其他 Agent 的 compact 和组织变化。自己发出的工作有直接回执时，按上条优先。任何新输入到达尚未完成的 wait 或交付确认时，旧确认失效，Harness 说明原因并让 Agent 重新判断。失效答复随用量保留作审计，不作为下一轮的对话内容。

开始生成时，Harness 先确定可见范围并落盘已排队的事件，再消费本轮唤醒。此时发现的目录变化已经随本轮请求交给模型，重复安排唤醒只会在 Agent 已经看过变化后再发一次请求。模型生成期间新到的事件照常另行排队。

延迟配置用 `PRAXIS2_WAKE_HIGH_DELAY_S` 和 `PRAXIS2_WAKE_NORMAL_DELAY_S`，可见深度用 `PRAXIS2_MEMORY_UP_DEPTH` 和 `PRAXIS2_MEMORY_DOWN_DEPTH`。延迟和可见范围由运行时配置决定，轨迹只记录事实和各批已投递的内容。兼容边界是已有轨迹，环境变量直接用新名字。

`run` 包含准备开始的短收集窗口和回合执行。`wait` 表示当前没有执行，但仍有排定的回合，或自身及子树有活动依赖。`idle` 表示已停下且没有待开始的回合或活动依赖。`decommissioned` 表示解任。中断或模型失败可额外显示暂停原因。对话模式即使没有工单，也会把通信失败后已安排的重试显示为等待，让用户知道原问题还会继续。没有工单的子级收到一般观察变化时只记录，下次接单时读当前状态。

调度受额度、凭据或手动 hold 阻塞时，已收到的重要事件仍按原规则合并并排队。排队期间是 `wait`，只增加 Non-Idle。若当前收集窗口被中断，保留 hold 之前的 Work。受阻回合开始时记录排队区间，进程重启后从未消费的重要事件和已有的收集结束记录恢复起点。这样解除 hold 后保留原输入和累计等待，也不会把尚未生成的时间补算成 Work。

## 4. 调用、轨迹和恢复

工具是带类型标注和 docstring 的 Python 函数。Schema 从签名生成，工具说明从 docstring 生成，运行时解析出的可用 skill 目录补到 `skill` 的说明。所有工具共享一个可选的 `reason`，建议用几句话给出调用的目的。标识符短且稳定，便签和反馈正文用几句自然语言即可。Agent 通过原生 JSON tool call 调用本级工具。用户消息和 `tasks` 的普通任务正文原样保存，里面的斜杠、路径和代码都是文本。任务的派工、近况请求和闲置后的解任只通过 `tasks.state` 表达，父级不代调子级工具。

每份轨迹只有一个写入者。不在生成且上一组工具结果已经完整时，外部输入立即追加。生成中或工具结果尚未收齐时先放在业务队列，到了安全边界就按顺序写给 Python I/O，不等唤醒批次，不合并 user 消息。参数绑定、权限和执行错误回到发起的工具调用。成功发出的任务或近况请求作为 user 事件进入目标轨迹。

`PRAXIS2_MODEL_TIMEOUT_S` 默认 300 秒。模型响应每次有数据到达时检查从请求开始的用时，空白心跳也做同样的检查。超过预算的未完成回合按可重试的通信失败记录，先落盘外部输入，再进入恢复路径。

模型输出达上限时，保留原应答用于审计，整轮工具都未执行。安排一次简短恢复。若被截断的回复表明正在调用 `tasks`，恢复提示先做最重要的工单更新，用短段落和已有证据定位，后续更新分次发。已在途工单的原记忆还适用时可省略 `compact`。实盘一次四项目派工在第四项截断，通用文件修改提示无法帮助重建这次派工。

DeepSeek 默认从 `~/.agents/auth.json` 的 `deepseek.key` 读取凭据，与当前用户的 Agent 配置目录一致。本地读不到已配置的凭据时，调度统一进入「等待模型凭据恢复」。已排队回合、工单和进程继续保留。Harness 每三秒只检查本地配置，在重新读到凭据后接着调度。这次失败发生在发出模型请求之前，逐个暂停 Agent 会把同一个外部问题留成多份人工恢复工作。旧轨迹里明确记录缺凭据的回合也可以接回。执行工具时中断的回合仍按原规则等核查。

恢复凭据时在调度锁外读文件，用户输入和受管进程结果可以继续落盘。读取成功只解除这次检查对应的等待。若检查期间另一条在途请求拒绝了凭据，仍需重新核验，以免较早的成功读取覆盖新失败。

`PRAXIS2_AUTH_FILE` 留空时沿用默认文件。显式路径里的 `~` 展开到用户主目录，使服务环境中写的路径与终端或文档里写的路径含义一致。

DeepSeek 官方模型请求收到 HTTP 401 时也进入共享凭据等待。Harness 只在本进程内记住被拒密钥的指纹，密钥及指纹都不进轨迹。每三秒重读配置，换入另一个值后用原队列继续。只检查文件能否读取会把同一被拒密钥重新发出去，逐个暂停则会让一次换钥变成全树人工恢复。重启后可以重新核验一次当前密钥。[DeepSeek 错误码](https://api-docs.deepseek.com/zh-cn/quick_start/error_codes/)

DeepSeek 官方模型接口返回 HTTP 402 时，全树进入「模型余额不足，恢复后继续」。在途工单及进程原样保留，失败回合留待重试。每 60 秒由已有余额查询确认账户状态。若有新鲜的明确不可用结果，继续等待，免得反复投递原上下文、追加相同的 402。余额显示可用或查不到可靠结果时，最多用一个已排队的真实回合探测，模型接受这个回合后恢复正常调度。余额接口曾显示 ¥0.26 且可用，模型仍拒绝了 16 个 Agent，因此恢复以真实回合为准。余额查询在执行线程中完成，工单投递和进程观察可以继续。重启恢复最近已知的账户或凭据等待，即使断点之后追加了用户输入。追加决定接下来处理什么，既有账户或凭据检查仍先于回合探测。有明确不可用结果时继续等，避免直接重发完整请求。工具执行中断按原规则核查。

余额查询须收到布尔字段 `is_available` 及有效的余额列表。只有完整响应里的 `false` 才确认不可用。查到缺字段或结构异常的响应，上一份读数标作过期，允许已排队回合探测。否则代理返还一份不完整的 JSON 就可能让所有工单持续等下去。[DeepSeek 余额接口](https://api-docs.deepseek.com/zh-cn/api/get-user-balance/)

```text
Error: compact requires nonempty working memory.
Error: process action=kill requires name and does not accept argv.
Error: Agent ../worker does not own process "preview".
Error: Cannot decommission "loader" while it is waiting on a process.
```

外部输入、近况请求和进程、工单的异步结果以 user 写入。发起工具调用的 Agent 收到同步 tool 回执。事件保留时间、来源、关联调用和正文。首条快照使用短时间。后续单独投递的事件、工具输出和 UI 需要展示完整时间时使用 `YYYY-MM-DD HH:mm:ss.SSS`，例如 `2026-11-20 09:12:30.125`，不显示时区。连续的 user 消息原样保留。

```text
[2026-11-20 09:12:31.241] Save what you need to remember when you resume.

[2026-11-20 09:12:33.104] Process test is still running.
Full output: D:/work/cache/.praxis2/process/test/20261120T011229.txt

[2026-11-20 09:14:02.044] Agent loader finished task #23
Original task, assigned 2026-11-20 09:10:01.000:
Fix the loader and verify both cache paths.
Reason: Verify both cache paths against the same input.
Working memory from loader:
I fixed the cache key in loader.py. Both invalidation paths passed the recorded regression.
This item is now yours to remember. The harness no longer tracks it.
```

轨迹追加保存 ChatML 风格消息、compact 特殊角色、原始思考和诊断字段。普通推理请求从最近 compact 投影。第一条 user 包含当前快照和保存记忆，compact 轮的其他调用及结果以文本一并带回，保证 tool 消息仍有配对。近期事件继续按原角色发送。普通公开回复和工具回执跨工具调用保留到下次 compact，思考原样留档且默认不回放。需要接续的新判断可写在调用旁的简短正文里，已有回执可以直接引用。这样既保留必要判断，也免得为一次调用重写整份记忆。

下面是工具执行后的一段 ChatML 投影。进程启动是同步返回，异步退出和记忆整理提示各占一条 user。

```json
{"role":"assistant","content":"I will verify both cache paths.","tool_calls":[{"id":"call_1","type":"function","function":{"name":"process","arguments":"{\"name\":\"test\",\"argv\":[\"python\",\"-m\",\"unittest\"]}"}}]}
{"role":"tool","tool_call_id":"call_1","content":"[2026-11-20 09:12:29.090] Started \"test\". Output: .praxis2/process/test/20261120T011229.txt"}
{"role":"user","content":"[2026-11-20 09:12:32.600] Save what you need to remember when you resume."}
{"role":"user","content":"[2026-11-20 09:12:33.104] Process test finished. Exit code 0. Started with process(name=\"test\", argv=[\"python\",\"-m\",\"unittest\"]). Reason: Verify both cache paths. Ran 18 tests. OK. This item is now yours to remember. The harness no longer tracks it."}
```

已写入轨迹的事件、工单、流程请求和进程归属可重启恢复。输入回执区分「还在业务队列」和「已交给 Python 文件 I/O」。耐久性的边界到 Python I/O，不另设持久收件箱，也不逐条强制 `fsync`。可能已执行过的写工具在恢复时提示核对实际效果。进程退出事件按稳定进程身份去重。

`process` 的状态和资源查询以及 `tasks([])` 都是只读操作。回合开始执行有副作用的工具时才持久化恢复标记。只读查询中断可以从原输入重做，因为这些查询没有需要人工核对的外部效果。

## 5. 保存记忆、近况与自然停机

`compact(compact=...)` 保存 Agent 已经写好的工作记忆，参数必填且非空。同步完成后直接替换当前记忆，不再发起一轮生成。

在长轨迹上还要做多轮核查时，可以先保存已经确定的发现和证据位置，之后按需读回。大历史即使命中缓存也随每次请求计费。一个研究 Agent 曾在不到 38% 时连续重读约三十万 token；实际旧轨迹的 compact 能把同一 Agent 的后续输入降到约两万。证据已落盘且还有多轮工作的时点适合主动整理。四档提醒及自动触发条件维持原语义。

到达上下文极限，或父级在 `tasks` 中设置 `state="compact"`，引擎就在回合边界安排整理记忆。两种情况用同一段提示。整理后原任务和依赖继续有效，原来在等且依赖仍活动就回到等待，原来闲置就回到闲置。有新任务或依赖结束时按正常事件处理。

compact 流程是一轮限定生成。请求不提供工具，模型仍输出调用时舍弃。取正文为完整工作记忆，正文为空时用思考并在摘要前加提示。两者都空时保留上次有效记忆并记录失败。

可重试的模型连接错误沿用普通回合的重试上限。待完成的 compact 模式随错误记录保留，重启后先恢复这轮无工具生成，再按原模式决定是否继续工作。

```text
Save what you need to remember when you resume. Write it as your response.
Keep your decisions, evidence, constraints, and unresolved work.

Warning: The checkpoint had no public text. Its recorded reasoning was used.
Error: The checkpoint returned no text or reasoning. Previous memory was kept.
```

根级和子级第一次无工具时，Harness 根据活动计时器、进程和子级工单，提示确认 wait 或交付。提示引用已经在上下文里的活跃工单，并列出当前阻塞项。下一轮仍可用工具。若再次无工具且确认仍有效，这一轮正文就是 compact。wait 释放模型执行槽，保留工单和其他活跃代持项，依赖事件会异步唤醒。交付结清工单、清空便签并进入 idle。确认期间的新输入会使本次确认失效，即使它是一般优先级且依赖类型没变。Harness 解释失效原因，旧回答只留审计。缺正文按同一规则兜底。模型主动调用工具就退出确认。用户每次追加消息只更新工单。

确认答复耗尽输出预算或没有可用内容时，Harness 的短重试提示沿用原确认，重启后也能继续。模型仍可调用工具继续工作，真实新输入照常使确认失效。重试本身没有带来新的工单或证据，自动作废会让同一份结束判断多走一次确认。

第一轮只是提出停工，简述判断和决定性证据即可。完整的可恢复记忆写在确认后。现场可见同一任务在第一次提停时反复写长交付稿，下一轮又因有用的自查继续。保留这个改变判断的机会，同时让详细证据通过文件位置接回，减少重复正文和后续回合的输入。

新事件抢在确认请求发出前到达时，原指令和失效记录都保存在轨迹，模型收到新事件与失效说明。已经进入过模型请求的指令保留在前缀中，失效说明明确提示恢复普通回合。Socratic Mirror 曾在一秒收集窗口补交回答，下一轮同时拿到了尚未发出的旧 checkpoint 指令与新题答案。除去那条过期指令，可减少普通回复与工作记忆混写的机会。仅对写入了发出边界的新失效记录应用这条投影规则，旧轨迹前缀继续沿用原样。

确认请求失败并重启时，仍从原确认继续。轨迹里发出请求的位置只说明输入已准备好，成功回合或明确的失效事件才结束这次确认。否则余额恢复后的第一条有效答复会再触发同样的确认，多花一轮并重写工作记忆。失败期间若有新工单或依赖结果，按原规则使确认失效，先处理变化。

子级只剩进程依赖时，在等待确认的依赖列表后就说明交付条件。工单已完成且主管要继续使用预览时，对每个相关进程调用 `process(action="handoff", name=...)`，再提交工作记忆。依赖实际构建或验证结果的进程仍归自己。归属变化保留运行进程和输出位置。Socratic Mirror 一次交付中多次误以为交付会停止预览，反复检查入口后才移交；把明确的操作放在等待指示之前，让 Agent 先处理真正挡住交付的依赖。

```text
Look at your active assignments above. What can you investigate, verify, or
prepare now? Could you resequence independent work so less time is spent waiting?

A second reply without tools closes every open assignment (#21, #22) and
puts you in idle. What evidence shows the intended outcomes work at the
required quality? If you finished a slice and the larger outcome remains
open, share the verified slice with its owner and take the next independent step.
```

根级和子级用同一套提示。子级收尾后，父级上下文收到已结清的工单编号和最终记忆。完整回执保存原工单的时间、正文和 reason，可用 `history(task_id=...)` 核对。主管独立验收后决定是否再派工。

进入 idle 前的最终 compact 仍写给未来的自己。Harness 在确认提示中交还工单和普通便签的记忆责任，Agent 保存其中仍有用且难重取的部分。计时器、进程和活跃子工单仍存在时只能 wait。平时 compact 或进入 wait，Harness 继续代持尚有效的项目。普通便签适合偶尔查用的私有信息，协作者需要知道的判断写进 compact，长材料或频繁变动的清单放文件。便签仍进自己的快照，放进去的价值在于自己不用反复重写、同伴不用接收这些私有细节。能从文件快速取回的材料留一个定位就够；决策缘由、关键证据、排除过的路和接下来如何验证值得写进记忆。便签和反馈的工具回执及 UI 显示正文字数。

子级可调用 `message(content, reason="")`，请直接上级判断会改变方向的问题，或提供可体验的中间成果。收件人由组织树确定，工具没有路径参数。父级以重要 user 事件收到正文、来源和原因。发件方收到普通 tool 回执，原工单和工作记忆继续有效。根级没有该工具。

解任是闲置后的组织登记操作，由父级在 `tasks` 条目里设置 `state="decommission"`。只接受 idle 节点。已有任务、待执行的新输入、计时器、进程或仍活动的子级都应先由负责 Agent 自己处理。解任保存现有工作记忆并释放目录属主，节点在组织树中透明。若有仍登记但已闲置的后代，后代保留自己的登记和记忆，组织关系按透明节点规则计算。再次派工可以重新启用原目录。

上下文压力四档是 `FOCUSED`（38%）、`ECONOMIC`（50%）、`DEGRADE`（80%）、`EXTREME`（95%）。使用对应的 `PRAXIS2_COMPACT_<档名>_RATIO`。前三档在每次 compact 后各提醒一次。经济档说明命中缓存的输入仍按回合计费，建议在换阶段时保存记忆。退化档建议做完手头检查后先 compact，再开新工作，避免已经很大的输入一直带到极限。前三档继续提供工具，由 Agent 结合手头工作决定何时切换。到极限才进入上面的 compact 流程。

```text
[FOCUSED] Last input was {tokens} tokens ({percent}% of the window).
Consider saving memory at a natural checkpoint.

[ECONOMIC] Last input was {tokens} tokens ({percent}% of the window).
Cached input can still be billed each round. Save memory when you finish a phase
or before you open a new line of work.

[DEGRADE] Last input was {tokens} tokens ({percent}% of the window).
Finish the check already in progress, then use compact before starting new work.
Save the decisions, evidence, and next action you need to resume.

[EXTREME] The context is nearly full. Save your working memory as the next response.
```

## 6. 工具契约

模型工具以实际调用的 Python 函数签名、类型注解和 docstring 为输入契约的唯一维护处，由它们生成 JSON schema 和给模型的说明。参数类型直接表达列表、枚举和对象字段。兼容旧记录和内部调用的专用参数留在运行时，模型 schema 只展示有注解的参数。下文记录行为和示例。通用 `reason` 可省略，建议用几句说明决策原因。名称优先用简短标识符，长材料存文件。省略、null、空字符串只在定义为可选空值的参数上等价。合法的零、false、空列表、删除用的空替换各保留原义。

输出限额统一用 `limit`。文件树按条目，搜索按结果，文本按行。工具说明写明单位。过长的行由共用的输出上限截断，并提示怎样读回。

### 工作与维护

**compact(compact, wait_for_event=False)**

```text
Save only your own working memory. The required compact argument replaces
your previous memory. Save at a handoff or after a phase produces decisions
or lessons you need to carry into new work. Leave out other agents' memories and the assignments,
notes, timers, and running processes the harness already tracks. For files
and skills you can reopen, save a useful finding or where to look.
```

- `compact(compact="The stale key comes from loader.py. Both cache paths need coverage.")` → 当场保存新记忆。成功以 compact 记录表示，无需单独的模型回合。下次请求投影隐藏成功的调用和回执。
- 保存了新的判断且下一步确实要等在途结果时，可在同一调用设 `wait_for_event=true`。工具批成功后直接等正常事件。已有记忆仍适用时，可在工单或受管进程的状态查询里设置同一参数，省下重复的盘面重写。
- 错误示例 `Error: compact requires nonempty working memory.`。空值及仅含 `null` 或 `none` 的占位文本返回错误，保住已有记忆。

**tasks(tasks=[{path, task, state="run"}], compact=None, wait_for_event=False, reuse_memory=False)**

```text
Assign independent work to direct children. Set reuse_memory=true when
the saved checkpoint still applies, including for work that may finish
before your update arrives. For a new or idle child without an applicable
checkpoint, provide your complete replacement in the top-level compact.
Put each child's outcome and child-specific updates in its task.
Omit compact in a batch containing only checkpoint or
decommission requests, and omit task for those entries.
```

- 新派工 `tasks(compact="Cache key depends on version; preserve public API.", tasks=[{path:"loader",task:"Fix invalidation and test both load paths."}])` → `Accepted: loader #23.`。首次或重新接单时提供父级工作记忆，让子级继承当下的判断。
- `tasks.compact` 和单独调用 `compact` 的替换语义相同。它必须能让父级从这份记忆接手。只对某个子级适用的新要求写在该条 `task`。实跑有两次把整份工作记忆替换成单项目验收增量，省略掉的长期判断随即离开当前快照。把替换规则放在派工工具自己的说明里，使调用者能在写参数时区分两处内容。
- 子级需要据此改变下一步时，父级省略 `compact` 即可追加新决定、约束或纠偏。JSON null、空白以及误加引号的 `null` 和 `none` 都按省略处理。实际轨迹中字符串 `"null"` 曾在同批覆盖刚存好的有效记忆，因此在校验派工之前处理占位值。用一小段说明具体变化和原因，证据引用已有工单编号或文件。常规签收和证据核对留在父级，方法和日常验证由子级决定。每条在途更新会在子级 compact 后再次完整注入，逐轮复述会使已结束的阶段挤占当前目标。影响父级以后如何接手或协调其他工作的判断，可以同时更新 compact。批内有新派工时，提供完整 compact，或在已有工作记忆仍适用时显式设置 `reuse_memory=true`。复用保留原记忆版本。
- `tasks(compact=null, tasks=[])` → 逐行给出直接子级的实时 `run`、`wait` 或 `idle`，暂停另有标记。`wait` 表示仍有在途工作，若子级拥有活跃受管进程就一并标注，减少主管为判断是否仍在工作而另查文件。`idle` 只描述调度器，交付另有事件和可验收的证据。只有派工或验收决策需要时才查。查询不写记忆或工单，解任节点按组织树规则透明。
- 状态查询每个子级最多附当前调用者发出的最新在途工单编号。工单表由 Harness 持有，compact 留下决策和证据。现场主管曾把预估的编号写进 compact，后面却拿那个编号去查另一个项目。用派工回执或实时状态核对编号，可以避免让猜测随共享记忆传下去。
- 子级可以独立继续、主管下个决策依赖交付时，在派工或状态查询中设 `wait_for_event=true`。已有派工回执已确认派发成功，可以等子级交付或新输入再决定，少做一次确认派工是否生效的检查。状态查询发现没有在途子级工作时，返回 `No direct child has open work.` 并继续本轮后的生成，以免工单挂起等一个不会到来的交付。
- `tasks(compact=null, tasks=[{path:"ui",state:"compact"}])` → `Checkpoint scheduled for ui.`。目标原工单保留，新记忆保存后由 Harness 同步。平时先用已经可见的记忆和依赖状态判断。
- `tasks(compact=null, tasks=[{path:"ui",state:"decommission"}])` → `Decommissioned idle Agent ui.`。目标仍在工作或等待时拒绝。
- 只有包含普通派工的调用才更新父级的工作记忆。单独请求近况或解任时，父级原记忆保留。
- `state="run"` 需要非空任务正文。推荐一句话，必要时一个普通段落。每条保留原文、发出时间和编号。另两个 state 省略 `task`。组织关系上的直接子级可以跨解任路径，重新派工也能启用已解任的目录。
- 批量先验证结构、权限、状态和拓扑。结构错误指向具体条目与字段。失败时按回执重试同一个 `tasks` 调用，避免先单独保存一次又重写。工单编号用于 `history(task_id=...)`，派工条目用 `path` 找到子级。任务交付以 user 事件到父级，附每条任务的时间、编号和原文，以及子级目录和最终记忆。
- 子级因中断工具而暂停时，新工单照常记录。派工回执会说明需要操作员先核对工具影响，再在该子级输入以恢复。
- 错误示例 `Error: "api/tests" is owned by api. Assign work to api.`、`Error: state="compact" does not take task text.`、`Error: Supply your working memory as compact to start an assignment for "loader".`、`Error: Cannot decommission "ui" while it is running or waiting.`

**memory(name, content=None, timer_period_s=0, forever=False)**

```text
Pin a short fact that must remain visible, or schedule a reminder for
yourself. Use a stable, meaningful name and update that name when the fact
changes. A positive timer_period_s schedules one reminder by default.
Set forever=true to repeat until cancelled. Remove a note or reminder with
content="".
```

- `memory("gpu-authorization", "GPU work is paused pending user approval.")` → `Saved memory "gpu-authorization".`
- `memory("preview-check-in", "Review the preview status.", timer_period_s=2700)` → `Reminder "preview-check-in" scheduled for {time}.`
- `memory("preview-check-in", "")` → `Removed memory "preview-check-in".`。周期为 0 时是便签，正周期默认提醒一次并移除。设 `forever=True` 时循环提醒。父级的 45 分钟检查由父级自己的提醒承担。
- 错误示例 `Error: forever requires a positive timer_period_s.`

**feedback(*, tool=None, harness=False, skill=None, prompt=False, name, content)**

```text
Flag a problem for the Praxis2 maintainer. Set at least one of tool, harness,
skill, or prompt. Set all that apply. Use name as a short title and content
to describe what you expected, what happened, and any workaround you used.
```

例如 `feedback(tool="tree", harness=True, name="Ignored outputs look empty", content="tree reported an empty directory, but read opened a file in it.")` → `Feedback recorded at this turn.`。四个定位字段至少有一个有效值，`tool`、`skill` 填名称，`harness`、`prompt` 填布尔。标题与正文都必填。自动附目录、时间和轨迹位置。错误示例 `Error: Set at least one of tool, harness, skill, or prompt.`、`Error: Feedback requires a nonempty title and content.`

### 进程、Git 和资源

**process(name=None, argv=None, path=None, action=None, stdin=None, report_interval_s=300, output_chars=None, soft_timeout_s=3600, wait_for_event=False)**

```text
Run or manage a named process. Use this tool for a real build, test, program
or service. Use dedicated tools for reading, editing, search and Git.
Spawn takes argv without a shell and uses path as its working directory.
With action omitted, argv starts a process. Without argv, check status.
Give a name to check one process, or omit it to list yours.
Use action="resources" for host RAM and a brief CPU sample.
Set wait_for_event=true at spawn or when checking an active process if the next step needs its result.
Interrupt requests graceful cancellation. Kill forces termination.
Handoff transfers a running process to a direct parent or engaged child.
```

- `process("verify", argv=["python","-m","unittest"])` → `Started process verify. Output: .praxis2/process/python/run-verify.txt`。cwd 默认 `.`，stdin 是明确给出的 UTF-8 内容。程序写文件仍遵循目录归属，跨属主的修改交给负责人，因为宿主进程能访问 cwd 之外的路径。状态和退出异步到达，保留输出和退出码。Harness 先持久化退出回执，再移除运行记录。生成中暂不能写入的回执重启后继续投递。名字在同一属主的活进程中唯一。再次以同名启动时保留旧日志，为新日志追加短后缀。显示的日志路径相对接收者，PID 和创建时间让 Harness 校验进程。
- 一次性 Python 探针可以直接用 `process("probe", argv=["python", "-"], stdin=code, wait_for_event=true)`。这样一轮就能启动程序并等待，UTF-8 源码仍留在工具调用轨迹。需要审阅、复跑或依赖脚本文件位置时保存脚本。实盘中常见先写临时脚本再立即启动，短探针用已有的 stdin 接口就能少一次模型回合。
- `process()` 查询当前属主的所有受管进程，填名称可只查一个。省略动作时，传 `argv` 表示启动，否则表示查询。现场模型曾用 `name` 和 `wait_for_event=true` 等已有进程，默认启动动作把它判成重名，导致重复调用。现在这组参数直接复用状态查询与等待逻辑。显式动作照常执行，启动和其他操作仍在执行前校验名称。回执包含名称、PID、启动时间、命令、cwd 和日志路径。同名启动被拒时也附已有记录。服务能否响应仍由正常入口验证。
- `process(action="resources", reason="Check capacity before a build.")` 直接返回宿主可用及总内存，以及 100 毫秒采样的 CPU 使用率。此动作只接收 `reason`，没有受管进程或后续退出事件。主管曾反复启动 shell 查宿主容量，几种命令因 Windows 引号或命令不可用又重试。用已有的宿主库同步采样可在当前回合给出读数，采样频率和资源取舍仍由主管决定。
- 启动程序失败时，回执标出 `argv[0]`、实际工作目录和宿主错误，并清理该次启动的空日志。Windows 的裸错误有时只说找不到文件。记录失败的命令位置能让 Agent 区分是 Node 的命令名、PowerShell 的安装路径，还是其他启动问题。
- 默认每五分钟检查是否有新输出，有则追加普通进度事件。仍在运行且没有新输出时，UI 继续显示进程，不向模型追加空心跳。一小时未退出时发一次软超时提示。退出立即产生事件。
- 日志预览只读有限的头尾字节。截断时先找齐 UTF-8 字符边界，运行时遇到末尾尚未写完的字节留待下次读取，退出后按原有解码规则处理剩余字节。Monopoly12 的一份长 JSON 日志曾因预览边界截断中文字符，Windows 本地编码接着误解了同一行。原日志字节始终可读，预览也应保留可见字符的真实含义。
- 进程监视器在调度锁外读取日志预览，慢磁盘不会挡住其他 Agent 接收输入。读取后再取锁，按当前属主和报告设置投递。若读取期间关闭了进度报告，保留未读位置，退出时仍能收到这段输出。退出登记与事件落盘继续在同一锁内完成。
- 退出回执在轨迹中完整保存启动参数和 `reason`。新回执记录释放段起点，已有回执保持其模型输入前缀。若当前消息仍有原启动调用，长 `argv` 或 `stdin` 与原调用完全相同时指向该调用。退出码、输出、日志路径、`reason` 和其余参数仍直接显示。上线前抽样约 94 万字符的启动参数已出现在相同窗口。移交后、compact 以后或参数有差异时，仍可从回执正文直接得到相关原文。
- 对主要输出访问日志的长驻预览，启动时用 `report_interval_s=0`。已启动的进程可由当前属主用 `process("preview", action="report", report_interval_s=0)` 关闭定期更新，正数按秒重新启用。这样常规访问留在可查的日志中，不再反复进上下文。进程持续运行，保留软超时提醒与退出回执，回执仍给出原始启动参数。
- 已知退出码为 0 时，自动附带的日志默认取有限的头尾，正文预算 `PRAXIS2_PROCESS_SUCCESS_MAX_CHARS` 默认为 2,000 字符。失败、退出码未知、进度和软超时继续使用原预览上限。实盘成功回执中相当一部分是长诊断，每个后续请求会重带这些字符。所有情况都保留完整日志，回执给出路径，可用 `read` 查具体行。若下一步就要看长结果，在启动时显式指定 `output_chars` 覆盖该默认值，仍遵守 Harness 的总上限和截断规则。零只发退出状态和软超时提醒，退出回执仍有日志路径、启动参数和理由。诊断脚本优先直接打印决定下一步所需的读数和证据位置。
- 第一次读取活进程日志，即使为空，也照常返回并继续。现场有过正在查失败回归时，顺手读了常驻预览的空日志，整个工单因此停等一个很久才会来的事件。连续两轮只读同一活日志，范围、文件大小、正文相同且中间没有新输入时，才自动等下一事件，以减少空转。下一步确实要等进程时可主动设 `wait_for_event=true`。进程退出、不为空的进程更新到期或外部输入会按各自事件规则唤醒。
- 一轮只成功启动进程时，下一次请求复用普通的重要事件收集窗口，给短命令的退出回执留出合并机会。工具仍立即返回启动回执，其他 Agent 照常调度。
- 下一步需要进程结果时，在启动调用里就用 `process("verify", argv=[...], wait_for_event=true)`。工具仍立即返回，整个工具批次成功后让出模型执行槽，原工单和上下文保留。后续进程退出会主动投递结果。有独立工作继续做时使用默认 `false`。批次内有错误时接着生成，以便处理错误。短命令往往在下一轮状态查询发出前已经退出，在启动时决定是否等待能避免这个空查。
- 查询一个仍受管的进程时，可用 `process("verify", action="status", wait_for_event=true)` 在取回状态的同一回合让出执行槽。若匹配的进程刚退出、结果已在本轮排队，回执是 `The process exited during this turn. Its exit result will follow.`，Harness 从原队列投递一次结果。若既没有运行记录也没有匹配的排队结果，仍报错并让 Agent 继续。近期实跑的等待查询报错都发生在生成期间已排队退出的场景。下一步已知要用结果时，启动时就选等待可以省掉查询这轮。
- `process("verify", action="interrupt")` → `Interrupt requested for "verify". Its exit will be reported separately.`。不能安全调用的宿主返回明确错误。`kill` 才强制终止受管进程树。
- `process("preview", action="handoff", path="..")` → `Handed "preview" to ... New name: "ui/preview".`。path 省略默认父级，也能给已接单的直接子级。解任节点透明且不可接收。日志、cwd 和运行句柄保持原位。用来源目录前缀，遇残余撞名生成明确后缀并在回执返回新名。原属主不再控制进程，当前属主能查这份日志，之后只向当前属主报告退出。已有 `retain_process` 由移交取代。
- 错误示例：`Error: A running process named "verify" already exists here.`、`Error: Spawn requires argv. Handoff does not accept argv.`、`Error: Engage the child with tasks before handing it a process.`、`Error: This Windows process cannot receive a console interrupt. It is still running.`

**git(action, limit=None, ...)**。聚合现有查看行为，`limit` 限制输出行数。

```text
Inspect Git status, diffs, history, revisions, branches, or the origin of
lines. An explicit path can select a project anywhere in the Harness workspace.
Without a path, file listings cover your own scope. Branch lists the repository at your directory.
```

显式 `path` 按工作区读取权限检查，并从目标所在目录找到对应的仓库。主管可直接核对子项目的 Git 证据，即使工作区根目录本身没有 Git 仓库。省略 `path` 时文件列表仍跳过已委派目录，避免每次状态检查都带回整棵树的改动。

- `status` 返回分支和改动，可用 `path` 缩小范围。`diff` 接受 `staged`、`ref`、`path`、`context`、`stat`。
- `log` 接受 `path`、`author`、`since`、`until`。`show` 接受 `ref`、`path`、`stat`。
- `diff` 和 `show` 均用 `ref` 指定版本，旧参数 `commit` 在两个动作中均视为同义。现场曾将 `diff` 的参数名沿用到 `show` 而被拒。同义参数若给了不同版本就报错，避免悄悄查看错版本。
- `blame` 接受 `path`、`start`、`end`，行区间按 Git 习惯从 1 起、两端含。`branch` 可用 `all` 列全部分支。
- `git(action="diff", path="loader.py")` → 补丁或 `(no changes)`。传入不适用的参数时，错误回执列出该 action 接受的参数。

**skill(name)**。说明 `Load a named skill once in the current context.` 后面逐条列名称与描述。第一次读返回正文及来源，完整正文进入记录后，同一名称在下次 compact 前再次调用只提示 `Skill "release" is already loaded in the current context.`。若前面的工具结果占满了本批预算，回执要求单独重试。若当前上下文触发较小的预算而正文仍可在正常预算内装下，先 compact 再重试。单独一轮仍超出正常预算时，回执指出这个限制。已经截断的旧回执也允许重载，因为末尾可能有必须遵守的步骤。错误示例 `error: Skill not found: release`。

**history(since=None, until=None, pattern="", context_before=None, context_after=None, limit=None, max_columns=1000, task_id=None)**。搜索自己轨迹时保留每条消息的时间和角色，上下文按连续的正文行计算，跨消息补齐。比如 `context_before=10` 命中一条消息的第 3 行，就取上一条消息最后 7 行加本条第 1 到 3 行。上一条不足则继续往前。向后的窗口同样计算，命中行只输出一次。传 `task_id` 按编号查自己收到的工单（含已结清的）、自己发出的在途工单，或自己收到的结清回执。返回原时间、正文和当时留下的 reason，仍受工具输出大小约束。按编号查也支持 `limit` 截取前几行，因为限制预览长度不会改变工单身份。日期、正则和邻接行过滤只用于搜索。收到的工单和结清回执共用从本地轨迹重建的偏移索引，结束代持后仍能按编号回查原约束。错误示例 `Error: since must be earlier than until.`、`Error: Invalid regular expression at column 8.`

搜索先保留最近的命中及其邻接行，选行时同时检查行数和 18,000 字符预算，之后按轨迹顺序显示，预算不足时提示缩小搜索范围。`limit=0` 只用字符预算。先排序再截尾会丢掉最新证据，尤其是反复搜索同一项目的早晚结果时。

`since` 和 `until` 接受完整 ISO 日期，例如 `2026-11-20T09:12:00+08:00`。短日期少了年份，工具会提示完整格式。带 `since` 的查询按页用累计最晚时间排除不可能命中的旧轨迹，命中后仍能跨页补上下文。事件可以延迟入档，按页记累计最大值保留乱序事件，同时省掉日期下限以前的大段读取。

行数剩得少时先保留本次命中，再从紧邻的后续行填充。调用者用小 `limit` 快速核对一个事实，只有旁边的上下文会让搜索结果看起来像漏掉了匹配。

### 文件和网页

**tree(dir=".", depth=None, limit=None, include_hidden=False, include_ignored=False)**。说明 `List workspace entries breadth-first. Use depth=1 to list the starting directory's direct entries. Depth 0 gives its counts only. Limit bounds the number of entries. Use include_ignored for ignored build output and include_hidden for hidden names.`

目录行的文件数和子目录数只数当前可见条目。若过滤后只剩一部分，另写省略数量并提示这次实际生效的过滤开关，方便验收时一次找到被 Git 忽略的产物。

同一搜索层里，共用 Git 工作树的目录批量判定忽略规则，避免每个目录启动一次 Git。嵌套工作树或文件系统独立检查，显式指定 Git 工作区或搜索边界的环境仍逐目录发现。若批量检查因未初始化子模块等原因失败，退回逐目录检查，保留同层其他目录的过滤结果。

- 深度从起始目录的 0 开始，省略 `depth` 时交给 `limit` 截断。路径相对起点，目录名以 `/` 结尾。目录显示直接文件和子目录数量，文件显示大小，两者都显示 mtime。数量按当前可见过滤规则算，包含被 `limit` 省略的子项。
- 超限时从最深一层收缩。依次省略 ignored 项、hidden 项、普通文件、已无展开内容的目录。仍超限再处理上一层。用 `...` 标出被省略的分支。同类按名称稳定排序。逐层处理，确定更深的层留不下时就停止展开。目录的直接子项计数只需读一层。
- 空目录显示 `(empty directory)`。有内容但被过滤时提示对应开关。错误示例 `Error: Directory "../outside" is outside the workspace.`

```text
./         1 file, 1 dir    2026-11-20 09:12:30.125
src/       5 files, 0 dirs  2026-11-20 09:09:12.007  ...
README.md  1840 B           2026-11-20 09:07:48.210
```

**read(file, ranges=None, line_numbers=False, limit=None)** 和 **write(file, ranges=None, overwrite=False, append=None, text=None)** 共用 Python 行切片。正式 `ranges` 形状是对象数组，单个范围也写成 `[{start, end}]`。每项的两个边界都可省略，只接收整数或 `null`。起点含、终点不含，负数从末尾算，`null` 表示开放端。展示的行号仍从 1 开始。现场有 Agent 用 `[start, end]` 表示单个读取区间并多次重试，因此 `read` 把恰好两个整数或 `null` 的数组交给同一切片逻辑。`write` 的范围仍须按对象数组逐项指定。

`read` 打开常规文件；给目录时，回执指向同一路径的 `tree` 调用。Windows 曾把这种调用报成权限不足。先判断文件类型也可以避免在 Linux 上误把命名管道当成可直接读取的文件。

范围形状错误时示例对应当前工具。`read` 的示例只有边界，`write` 的示例带 `text`。写入项若遗漏 `text` 或类型不对，回执指出第一处有误的项，整批文件写入尚未开始。线上 `read` 收到过 `[78, 200]` 这类数组，原回执同时讲写入字段，调用者需要自行猜哪些要求适用。

整文件可用 `write(file="report.md", text="…")`。这一形状在现场反复出现，它等价于只传一项 `[{text: …}]`，已有文件仍须 `overwrite=true`。`text`、`ranges`、`append` 三选一。写文件末尾直接用 `write(file="report.md", append="\nFollow-up evidence.\n")`，保留原字节，不和 `overwrite` 同用。实际派工中曾用整文件替换去追加验收附注，导致报告需要恢复，所以把原有追加参数公开在工具签名里。范围项里陌生的字段在写入前报错，避免把拼错的边界当成省略两端。

已有文件未授权覆盖时，错误回执同时给行切片修改与末尾追加的用法。实跑中有 Agent 想追加却给了 `-1:null`，这会替换末行。回执给出相应的 `append` 调用方式，可以直接重试。

- `read` 按 Python 行切片读文本或打开图片。普通文本按 UTF-8 读取，带字节顺序标记的 UTF-16 文件也按同一行规则读取，避免 Windows 输出中的编码零字节被误判成二进制。未指定范围和行数时预览前 80 行，可用 `PRAXIS2_READ_DEFAULT_LIMIT` 调整。回执给出后续起点。指定切片可直接读目标行，`limit=0` 可关闭行数上限，仍受输出大小约束。`read("a.py", ranges=[{start:-1}])` 读末行。图片返回图像和对应字节的 SHA-256。每批最多附一图，其他图片的回执说明需单独读。退化档仍可查看手上检查需要的图片，省掉对文件大小的反复试探。极限档等 compact 后再读，回执明确说明。错误示例 `Error: This file is binary.`
- `read("report.json", fingerprint=true)` 对文件原始字节计算 SHA-256，回执只有路径、字节数和指纹。只用于需要确认同一版本或核对文件是否变化时，省掉启动进程写哈希脚本。文本和二进制使用同一读权限，可在一轮批量发出多个 `read`。这个模式不接收行区间或字节区间，文件读中变动时提示重试。
- 同一个 compact 之后，读取参数和较长回执都一致时，后续请求引用仍在上下文中的原回执。轨迹和 history 保留每次读取的完整结果。改变读取范围、输出变化或进入新 compact 后，回执正文照常投递。
- `write` 替换全文、所选行或追加文本。新文件用 UTF-8，修改已有文件时与 `read` 和 `edit` 一致支持 UTF-8 及带 BOM 的 UTF-16。保留已有 BOM 和字节序，匹配与切片以正文为准。原先能用 `read` 打开的 UTF-16 文件，追加时会混入 UTF-8 字节，造成乱码或读取失败。文件编码无效或含二进制零字符时拒绝写入。`ranges=[{start:-1,end:null,text:"last\n"}]` 替换末行，`start=-1,end=-1` 在末行前插入，空文本删除所选行。所有范围基于原文。回执 `wrote loader.py (2840 bytes)`。错误示例 `Error: Supply whole-file text as a string without ranges or append.`
- 修改已有文件时，即使只改一行，也需要 `overwrite=true`。这个字段直接在工具 schema 中说明。遗漏时回执提示保留同一 `ranges` 重试。现场有局部修改因为漏填这一项，Agent 转而两次生成约 11 KB 的全文；明确给出原地重试的办法，可以减少重写和扩大差分的机会。
- 全文和行切片都以 `text` 为正式字段。现场多个 Agent 在全文写入时使用了 `content`，意思同样明确，因此顶层 `content` 也交给同一写入逻辑处理，省掉一轮重发正文。两个字段同时出现就报错，覆盖授权以及与行切片、追加互斥的校验照常执行。

**grep(pattern, globs=None, include_hidden=False, include_ignored=False, limit=None, line_numbers=True, context_before=None, context_after=None)** 和 **edit(file, replacements)** 共用正则约定。pattern 匹配文件内容，跨行可用 `\n` 或 `(?s)`，字面的点用 `\.`。单文件查询可省略 `globs`，默认值在函数签名里，工具 schema 和执行共用这一处。线上旧版有 Agent 只给文件 `path` 和 `pattern`，却收到缺 `globs` 的参数错误。

`grep` 默认只返回命中行，包含跨行匹配涉及的所有行。需要看前后文时显式指定 `context_before`、`context_after`，也能用 `PRAXIS2_GREP_CONTEXT_BEFORE`、`PRAXIS2_GREP_CONTEXT_AFTER` 改默认值。现场大多数搜索只需要定位文件或符号，多带的前后文会占掉结果行预算，也会跟着后续请求重复传输。搜索某批文件恰好填满行预算时，继续查到多一行或文件查完，以便准确告知预览是否截断。

通配符未选中任何文件时，回执提示仍启用的隐藏或忽略筛选，以及对应的放开参数。Socratic Mirror 恢复时曾把被忽略的真实题面文件当作没保存。空结果说明当前查询的范围，保留过滤默认值，也无需自动扫描第二次。已知确切路径时仍可直接读取。

显式 `path` 不存在时，`grep` 明确报告缺失路径并提示查看父目录。旧回执会笼统说「不是目录」，现场重复给过文件路径，容易误判成单文件查询不受支持。现有文件和目录继续共用同一次类型检查。

`edit` 零匹配时会提示当前文件是否包含模式的字面原文，或已经包含替换文本。这两种情况分别支持改用字面匹配和核对前序写入，通常不必先重读整份文件。提示只给线索，重试仍按显式的正则或字面模式处理。

正则在原始文本上执行。工具说明给出兼容 LF 与 CRLF 的 `\r?\n`，以及检测行尾而保留换行字节的 `(?=\r?$)`。零匹配且只在将 CRLF 视为 LF 后找到匹配时，回执会指出换行差异并给出该写法。Dojo 曾因此把一个局部测试改动改成脚本重写。诊断用归一化后的文本做比对，实际写入仍由调用者给出的正则确定范围，避免在检验行尾的表达式上意外扩大替换范围。

- `grep` 以 glob 选文件，用多行正则匹配内容。返回相对路径和行号，按需附前后文。可以用 `path="src", globs=["*.py"]` 指定相对 glob 的起始目录，省得多项 glob 重写同一目录，也接得住实际轨迹里 Agent 自然使用的写法。省略 `path` 时从 Agent 目录解释相对 glob，绝对 glob 仍指原位置，回执路径始终相对 Agent。起始目录和选中的文件都必须满足工作区读权限。无内容匹配返回 `(no matches)`，无文件匹配返回 `(no matching files)`。ripgrep 按需选择正则引擎，缺少所需能力时明确报错。设置行数上限时，每个输入文件最多收集这个数加一份匹配，以显示预览是否截断。这样窄预览无需先把整批匹配传进 Harness，也不会把局部预览误报成总命中数。`limit=0` 仍取消行数上限。同一调用里，共用搜索起始目录的 glob 只枚举一次该目录。按输入的 glob 顺序选取去重后的文件，保留原有隐藏、忽略和读权限规则。
- 显式列出的个别文件不存在时，搜索其余文件并在结果开头列出跳过的路径。整批都没有可搜文件时给出缺失错误。这样一次搜索不会因为混入一条旧路径丢掉其他文件的证据，调用者也能分清查过且无匹配和没有查到的范围。
- 每个 glob 的候选按相对路径排序，整个搜索仍保留调用者给出的 glob 顺序。ripgrep 按选定文件顺序读出结果。相同的文件与参数应当看到相同的截断预览，因为并行输出原先会让刚查过的命中在下一次查询中无故换掉。
- 按上述顺序去重，确认候选的真实路径及读取权限，选满文件上限后最多再确认一个有效文件用于提示截断。内容只搜索上限内的文件，回执说明有更多候选。线上一次搜索虽然只读前 100 个文件，之前却为约 34 万个候选逐个解析真实路径并查询文件状态。先用路径文本做 glob 匹配与排序，只为可能进入结果的文件构造并解析路径，选中的每个文件仍须核对读权限。
- 工具说明使用 `globs` 数组。`path` 指向单个文件时可省略 `globs`。若同时提供 glob，则只对该文件的文件名筛选，例如 `path="report.md", globs=["*.md"]`，命中只搜这一份，不匹配返回 `(no matching files)`。现场用这组参数查看报告时曾收到目录错误。`path` 指向目录时仍需选择 glob，避免漏写参数就开始全仓扫描。运行时也接受现场常见的 `glob`，值为字符串或数组。`glob` 和 `globs` 同时出现时要求调用者选一个。模型有时在正确的 `globs` 旁再写 `globals`、`globos` 等拼写近似字段。只有已给 `globs`、字段以 `glob` 开头且最接近 `globs`、值为空或一致时才忽略多出的字段，省去查询原范围的重试。只有拼错字段或有冲突时仍报错，所有有效路径仍经过同一个范围核对。轨迹保留模型原始参数。
- `edit` 默认用正则，每项 `{pattern, replacement, replace_all=False, literal=False}`。正则替换支持 `\1`、`\2`、`\g<1>` 和 `\g<name>`。设 `literal=true` 后，按复制的原文匹配，替换文本原样插入，保留反斜杠。默认要求每项恰好命中一次。在同一份原文定位各项，应用互不重叠且匹配明确的项。命中多处时回执给出靠前的行号，方便缩小范围。若只有部分项通过，回执首行列出已经保存的项，随后列出失败项及原因，只需重试失败项。现场有 Agent 把混合回执当成全批失败，从而把成功的段落插入了两遍。复制到正则位置的普通文本若产生语法错误，回执提示用 `literal=true`。

工具执行前用同一份 schema 检查顶层参数名和布尔字段。`overwrite`、`recursive`、`include_hidden` 等明确授权只接受 JSON `true` 或 `false`，因为非空字符串 `"false"` 在 Python 里也会被当作真。`edit` 在每项替换前同样检查其布尔字段，独立有效的其他替换照常执行。显式保留的旧调用参数仍由原函数处理。能从 schema 找到可用位置时，回执会指明数组或内部对象，例如 `grep` 的 `globs` 是数组，`edit` 的 `literal` 要放在相应的 `replacements` 项里。`tasks`、`compact` 和 `process` 的 `wait_for_event` 都在 schema 中声明为布尔值，让回合何时让出执行槽可以从参数结构读到。

工具参数的 JSON 对象中，每个字段只能出现一次，嵌套的行范围也适用。Flash 曾把 `file` 发了两次，直接解析会丢掉前一个值，完整写调用可能因此改错文件。发现重复时当前调用返回带字段名的普通错误，同批其他调用按原顺序执行。

```text
Partial edit. Saved entries: 1. Retry only the failed entries below.
replaced 1 matches in loader.py
original lines: 27
entry 2: 3 matches, starting at lines 41, 68, 92. Narrow the pattern to the intended match.

error: File unchanged.
entry 1: invalid regex: unterminated character set at position 9. Use literal=true for copied text.
```

两边说明注明引擎差异。搜索启用扩展语法后，编辑仍受 Python 正则限制，例如后顾需固定长度，替换没有 `\U…\E`。

**copy(globs, destination, recursive=False, overwrite=False, include_hidden=False, include_ignored=False)**。说明 `Copy files or directories within your owned workspace paths. Directory copies always skip .praxis2. Use a trailing slash to copy into a directory.`。多目标先检查路径和冲突，任何层级的 `.praxis2` 都跳过。回执 `Copied docs to archive/docs.`。错误示例 `Error: archive/docs already exists.`

**move(globs, destination, recursive=False, overwrite=False, include_hidden=False, include_ignored=False)**。说明 `Move files within your owned workspace paths. A subtree in use by an Agent or process cannot be moved.`。先预检全部源与目的路径。待移动子树有在用的 Agent 记录，或仍被活进程用作 cwd、日志位置，就拒绝。已移交进程也算。停稳后可随目录移动记录，重接时保留轨迹，并记录目录变化。错误示例 `Error: Cannot move preview. Process "preview/server" still writes its output under that directory.`

**delete(globs, recursive=False, include_hidden=False, include_ignored=False)**。说明 `Delete matching paths you own. Directories must be empty unless recursive=true. Recursive deletion takes one exact target. Hidden and ignored descendants require explicit flags.`。先归一化和预检，跨属主、活动依赖和受保护目录都拒绝。递归目标须给一个明确的相对或绝对路径。错误示例 `Error: "cache" is not empty.`、`Error: An ignored descendant requires include_ignored=true. No files were deleted.`

**search(query, limit=5)**。说明 `Find public sources when local material cannot answer the question. Limit bounds the number of results. Successful requests with results incur a charge.`。返回标题、链接和摘要。错误示例 `Error: Search is unavailable. No search charge was recorded.`

**fetch(url, limit=None)**。说明 `Read a specific public HTTP or HTTPS page as Markdown. Limit bounds returned lines. Successful requests with page content incur a charge.`。返回正文、来源和截断提示。抓取接口返回 HTTP 404 时，回执建议使用已核实的 URL 或先按来源标题搜索。Socratic Mirror 查同一个技术事实时曾连猜四条 URL，每次失败后又用一轮模型请求换写法。提示只放在失败回执里。

## 7. 一个完整回合串

1. 用户在根说「修缓存失效」。根发现 loader 和 UI 可各自验证。它调用 `tasks`，给一份自己的 compact，分别派给 `loader` 和 `ui`。
2. 子级首条 user 展示可见记忆和自己的工单。它用文件工具修代码，用 `process("verify", argv=[...])` 跑测试。进程启动回执是 tool，退出通知是 user。
3. 主管给自己设 45 分钟提醒。若到点仍看不出子级进展，且需要据此决定下一步，发 `tasks(compact=null, tasks=[{path:"loader",state:"compact"}])`。子级保存自己的记忆，原工单继续。主管补充一句「加入跨版本变化的用例」时，Harness 将它作为带时间的新工单追加。
4. `ui` 的预览已验证。它调用 `process("preview", action="handoff")`，主管接管为 `ui/preview`。日志仍写原位。子级没有其他依赖时进入交付确认。
5. 子级二次无工具，保存最终 compact 并变成 idle。主管收到同一份记忆及工单原文。它从正常入口核对组合结果，有缺口就继续派工。
6. 根没有别的事但还管理预览，状态是 wait，页面仍可访问。预览退出后结果到根。根收尾时无活动依赖则进入 idle。

## 8. 存储、性能和 UI

工作台刷新先复制已登记的 Agent 列表，在调度锁外确认目录仍存在，再取当前状态。浏览器轮询触发的文件系统延迟不会阻塞 Agent 落盘或调度。目录外部消失时，下次刷新移除对应条目。

轨迹翻页在调度锁内确定当时的起止位置和总行数，再到锁外按偏移读取已落盘的记录。轨迹只追加，所以翻页期间 Agent 仍能写新行，旧页的行数和内容保持同一时点。

本机服务先独占绑定 HTTP 端口，再打开工作区和恢复调度。系统保留或已有进程占用端口时，入口报告失败，工作区保持原样。先打开工作区会在操作者还无法访问服务时开始模型请求。需要隔离实例时可用 `--port 0` 交由系统选端口。

轨迹每目录只追加，保持近原生 ChatML。元数据包括时间戳、来源、输入水位、工具关联及实际 token 用量。Compact 是唯一特殊的对话角色。UI 可从同一状态索引读取当前活动和统计。

启动时顺读轨迹并建立偏移和统计索引。旧页按偏移读取，热内存放当前快照、请求窗口和近期记录。工单、便签、定时事件及进程归属有可恢复记录。跨 Agent 操作先提交一个权威事实，再用带稳定 ID 的待投递事件送达，已送达的事件不重复。自然交付的最终 compact 记录结清的工单 ID 与交付 ID。若 compact 已落盘、工单日志仍显示在途，启动时据此补结工单并恢复原交付回执。进程按 PID 与创建时间接回，日志与未读偏移沿用。能取回真实退出码就记录，取不回则显示未知。

进程监视共用一个线程。某条记录遇到 I/O 错误时，该记录留给下一次轮询重试，同一轮继续检查其他进程。退出通知先进入持久投递队列，再清理进程账本，重试用同一个退出 ID。进度或超时账本写入失败时，恢复原输出偏移和告警标记再试。这样 Windows 上的短暂文件占用不会让其他工单失去进程结果，也不会提前消费尚未送出的日志。

追加和重放共用一次行索引，同时记录最近一次回合落点和最新 compact。回合落点是最后一条用量、模型错误或工具开始记录。恢复调度直接从这个位置处理后续事件，避免长时间没有生成的 Agent 从末尾反复打开旧页找边界。开始记录为有副作用的调用保存工具名和有限长度的参数预览，正常回合只把这条记录留在轨迹元数据。若回合中断，恢复提示列出这一批拟执行的操作，完成情况须核对。这样可以直接定位文件、进程和工单，也省去在正常上下文里再带一份参数。索引随原轨迹重建。

构造模型请求时，只处理仍在请求窗口里的轨迹。正文已按接收方写好的事件直接复用，需要在显示时补相对路径的旧唤醒记录和工单交付才走路径转换。这样每次准备请求时少做重复的宿主路径解析，实际发给模型的消息和轨迹显示均保持原有内容。

工单锚点的 `.praxis2/work.sqlite3` 用本机 SQLite WAL 保存任务状态、序号和待投递回执。派工或交付在同一事务写入变更的目录和相关回执。过程退出或确认回执只更新待投递项，免得每次持锁重写整棵树的工单。稳定事件 ID 仍在接收方轨迹里去重。投递队列先核对已落盘的 ID，已有回执就可结清队列项，省去重复检查目录。首次打开在一个事务导入旧 `work.json`，保留原文件，导入提交后以后从 SQLite 恢复。子目录重新启动仍按已有工单锚点接回。WAL 使用 `synchronous=NORMAL`，以应用进程重启后的恢复为目标。退回旧程序前要停稳当前实例并从库导出最新状态，导入时留的旧文件只反映迁移时点。

工单线程按需检查到期计时器、组织变动和待投递事件所涉及的目录。另外每轮巡检结束后等 30 秒再看仍有工单的目录，已解任目录和普通便签无须检查。巡检在调度锁外读取存在性，重新取锁后只采用仍对应同一组开放工单和同一已知状态的结果。这样慢目录可与无关输入并行，巡检期间已经更新或交出的工单也不会被旧结果标成缺失。目录意外消失时从侧栏隐藏，向派工者优先投递带编号的中断事件，原工单仍可用 `history(task_id=...)` 回查。恢复原目录后同样报一次，存在性变化和通知一并保存，重启或持续缺失都无需重报。

模型返回时及进入各个工具前检查工作的轨迹目录。目录已消失时截断这轮，从根轨迹保留已返回的模型响应和用量供审计，原工单维持开放。发现当前项目目录确实缺失时立即记录该项目的通知，无须顺带扫其他工单。轨迹追加只打开现有目录里的日志文件。隔离实测中，旧版会在子项目移走后被迟到的模型回复重新创建目录并写入，令原归档和一个新目录同时出现。

调度器按到期时间和路径分配执行槽，计算下次唤醒也只读内存。获槽的工作线程在调度锁外检查轨迹目录，较慢的目录只占用自身执行槽，其他线程仍可接单和启动。目录暂不可用时保留原输入和唤醒，进入 `wait`，最多每 30 秒重试该目录。恢复后补记等待时间。工单目录消失与恢复仍由原工单检查负责通知。真正构造请求前重新核对调度暂停和唤醒时间，尊重检查期间发生的暂停或限流，并让新事件仍有完整的收集窗口。

`tasks([])` 只检查请求者子树的目录存在性。直接子级是否在等待可能由更深的活动决定，因此继续看它的所有后代。已解任节点仍按属主规则透明。目录列表从组织索引获取，探测在调度锁外完成。现场采样中有非根 Agent 用此工具确认自己的委派情况，将磁盘访问缩到各自负责的子树即可得到相同的状态。

进程回执和 `read` 共用日志解码。Windows 原生输出可逐行回退到本机 OEM 编码。WSL 启动器的 `wsl:` 提示单独按 UTF-16LE 解码，因为同一文件紧跟的子进程结果可能是 UTF-8。原始字节和偏移照常保留，Agent 可以直接从回执读取结果，省掉为了绕开编码而重跑检查。

统计随用量与进程事件形成增量。记录上下文 token、缓存命中与未命中、输出、各计费项、运行和非闲置时间。按 Agent 更新本地计数及祖先的子树索引。费用按已记录的费项归集，无需扫描工具名猜价格。已知人民币价目和用量直接核算，资料不足的旧请求标为缺测。上下文成分比例按投影文本近似并标明口径。保留 compact 前后切点。

模型请求失败后仍在排队重试的时间计入 Non-Idle。用错误回执和下一轮落盘的边界重建区间，和同时间的工单、进程及运行区间取并集。Work 仍按实际运行区间计量。单轮入口没有工单，若遗漏重试区间，侧栏虽然显示 `wait`，Non-Idle 却停在失败时，恢复或重启后也会丢掉该段时间。

已按时间排序的统计前缀用连续的 64 位整型计数保存。一次请求会进入本级及祖先的统计，长期运行时这些累积值比热区里的思考原文更占内存。连续计数减少为每条请求常驻的 Python 对象，迟到的请求仍从受影响位置重建前缀，费用和 compact 切点按同一规则计算。

重启时从子级向上批量恢复用量和活跃区间，每棵子树的历史对直接负责的上级只合并一次。这样许多项目的时间线交错时，根级无需为每个子级重复处理已经合过的历史。解任节点按属主规则透明，运行期新回执仍按受影响的 Agent 增量更新。

调度目标是千级已登记 Agent 和一批同时到期的事件。在途回合由 `PRAXIS2_MAX_CONCURRENT_TURNS` 控制，默认 32。共享调度器和进程观察器。同步 HTTP 请求和阻塞工具都占用所在回合的线程，这样一次生成和它的工具序列沿着同一回合执行，等待依赖的 Agent 则归还执行槽。状态按变更更新，低频变化可以合并通知。Windows 和 Linux 共用业务规则，各用可验证的进程取消与重接实现。千级唤醒用本地模型替身覆盖派工、确认、结清和回执，另外验证长轨迹翻页和持久化恢复。模型端吞吐仍取决于实际服务。[现场记录](FIELD.zh.md)

DeepSeek 官方端点在 429 回执明确给出账户并发数时，当前 Harness 立即用它收紧共享调度槽。已在运行的回合照常结束，新请求共享最多五秒的短退避，受限回合保留输入、待做 checkpoint 和既有故障次数。轨迹记录服务回执与并发数。每两分钟没有新的明确限流时，调度可尝试加一槽，最多回到配置值。普通 429 继续按原错误规则处理；其他实例共用同一账户时仍可能短暂竞争。现场账户接近余额结清时，服务在半分钟内把允许值从 8 降到 5。让每个 Agent 各算重试既浪费调度机会，也可能把共同外部条件显示成多份人工暂停。

侧栏先查目录是否仍存在，盘面里的节点标识和相对标签直接由已归一化的目录键投影。外部挂载路径仍使用宿主相对路径转换。这样监控返回的路径语义一致，拼装整棵树时持有共享锁的时间更短。

UI 继续一条紧凑侧栏和一条轨迹。侧栏按树缩进，可拖宽。Agent 一行，名称过长省略，悬停显示目录、最后摘要和最后正文。非闲置自动展开，闲置自动折叠，可手动切换。运行进程在当前属主下显示名字、命令、起始时间和时长，退出后移除。计时器显示距下次提醒的时间，并标明一次或循环。便签悬停看内容。磁盘已移除的 Agent 从侧栏消失。

统计列保持上下文占用率、缓存命中率、人民币费用、Work、Non-Idle 分列。缓存和两列时间的主列沿用压缩前累计，悬停显示压缩后。上下文悬停看成分，费用显示压缩后子树费用并悬停显示各费项比例。顶栏显示真实目录、Sys、Tools 和本地时间。轨迹的公开正文用 Markdown，代码高亮，Mermaid 按需渲染，思考及工具结果默认折叠，进程输出纯文本，图片直接展示。上滚加载旧页。输入框 Enter 发送，Ctrl+Enter 换行。点开反馈会跳到对应回合并展开工具回执。读到这页末尾仍停留在原处，点「最新」恢复实时跟随。反馈附近的页末距整个轨迹末尾可能还有很远，自动刷新跳走会打断核查。

向上翻轨迹只渲染刚拿到的旧页，保留已打开的正文、工具结果和阅读位置。页边界切开工具调用和结果时，用调用 ID 把现有回执并回对应工具。长轨迹的每一页都可能带大量 Markdown 和代码，全量重建会重复解析正文、替换已展开的节点。

收尾确认被新输入作废时，可在轨迹中展开原回复。折叠行带时间、作废缘由和 token 用量，里面的工具标为未执行。这类生成仍计费，保留原回复可以解释那一轮消耗及为何要重做。普通用量记录继续由统计列汇总。

Work 计当前 Agent 的回合，Non-Idle 合并自己和子树里相互重叠的运行、活动工单、受管进程、活动计时器区间。开放区间从已有任务、进程和计时器的起点读出。交付时在 compact 记录里保存工单的区间起点。计时器结清时与便签变更一并保存计时回执，写入轨迹后按已有时间索引恢复。计时回执不参加生成或显示。这样等待中的时间在结清和重启后仍然对得上，重叠等待不会重复计。旧版本已经结束且未留区间的等待只能沿用既有历史。浏览器收到新的侧栏状态后校准活动时钟，之后按本地单调时钟显示，期间状态接口可以继续返回 304。Compact 已经固定的主列数值保持固定，变化的是压缩后悬停读数。

侧栏状态轮询带 `view=sidebar`，回传目录、活动、统计和当前便签。工单正文仍可从完整状态查询。摘要和最后正文在悬停或聚焦时按需取得。同一目录的轨迹行数未变时，重绘沿用已有预览，悬停和聚焦也共用同一个在途请求。其他 Agent 的变化经常触发侧栏重绘，把焦点放在一行上时无需为这些变化重读该行摘要。

本机 `GET /api/wait?seconds=60` 和 `praxis2 wait --seconds 60` 都可以等待工作区闲置。默认 30 秒，单次最多等 45 秒，结束后返回当前状态和 `idle`。`idle=false` 时可以继续等同一项工作。曾有体验脚本先发出模型请求，然后因等待时间设为 60 秒收到 HTTP 400，在回复落盘前结束实例。两个入口共用同一个上限，较长的有效时间直接截到 45 秒，负数和非有限值返回参数错误。命令行发送截限后的时长，可以查询较早的服务实例。

判断闲置只读调度队列、在途工单、受管进程和计时器，无需展开子级的工单详情。最终回执沿用状态接口在调度锁外检查目录；重新取锁时再核对是否依然闲置。这样目录慢或探测期间新输入到达，都不会让等待接口耽误接单或返回过期的完成结论。

顶栏右侧显示当前 DeepSeek 账户余额，例如 `余额 ¥110.00`。后端用现有凭据查询 `GET /user/balance`，按接口返回币种展示 `total_balance`，悬停可看赠金、充值余额和查询时间。工作区共享余额缓存；启用 `--reserve-cny` 时，调度也从该缓存读取。失败时保留上次结果并标明查询失败，无历史结果显示不可用。自定义端点没有余额能力时隐藏。API key 不发给浏览器。 [DeepSeek 查询余额接口](https://api-docs.deepseek.com/zh-cn/api/get-user-balance/)

预留模式区分三种等待原因。账户明确不可用显示「模型余额不足」，账户可用且数值达到预留线显示「余额已达预留额」，查不到可靠读数时显示「暂时无法确认余额」。实际预览拿到 `available=false` 时曾仍然显示无法确认。状态应直接反映是在等有余额，还是在等查询恢复。

确实需要用户亲自体验时，监督方可以通过本机 `POST /api/review` 提交 `{title, url, prompt}`。url 是本机 HTTP 入口。当前一张「待你体验」卡显示在顶栏，刷新和重启后保留。发出邀请后保留入口和已有对话，后续实验使用其他目录和端口。若确需更换，先验证新入口，再由监督方更新卡片并通知用户。关闭提醒会清除相同 ID 的卡。它独立于工单和 Agent 上下文。

用户名下的体验只在监督方用普通入口跑通了所问的场景后邀请。若入口卡在服务商额度或原验收条件已失效，可按 ID 收起邀请并保留预览及轨迹。工作台能打开只说明页面可访问；邀请讨论还要确认它能接住用户下一条消息。

## 9. 验收

先用一条真实工单验证根级连续输入、子级派工、自然等待和重新接手。核对释放时的参数、原因及最终结果。再检查活动 Agent 无法解任、收尾后可以解任，以及进程移交时恰好退出或重启的情况。最后查千级调度与长轨迹。项目是否成功仍看正常用户入口的实际结果。
