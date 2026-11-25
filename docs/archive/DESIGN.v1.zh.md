> 历史资料。当前契约从 [文档索引](../INDEX.zh.md) 进入。

> 历史版本。当前契约见 [Praxis2 Harness 设计](HARNESS-REFERENCE.zh.md)。

# Praxis2 设计

> 一条 Agent 主线推进。只有确实能独立完成、值得额外消耗 token 的工作才委派。模型接口只做 Chat Completions。

## 1. Agent 与路径

- Harness 根目录是进程启动时的工作目录。一个规范化目录对应一个 Agent 和一条轨迹。Agent 看到的路径相对于自己的目录，自己是 `.`。界面使用真实工作目录和父子相对路径。首次向可委派的下级路径调用 `tasks` 可以创建子 Agent，之后沿用同一条轨迹。
- 操作者可以向根或在途 Agent 输入消息，并在界面看到回复。`tasks` 同步工作记忆并追加工单，`message` 发送中途更新，`memory` 登记便签和提醒。
- 父子关系以路径为准。可唤醒直接父 Agent、直接子 Agent，或在自己管辖的范围内创建子 Agent。首次委派的路径必须是现有子目录，且不能改变已有 Agent 的父子关系。已委派的子树由子 Agent 管辖。内建文件工具统一检查解析后的路径，双路径操作检查两端。进程工作目录也做同样检查。普通进程的实际文件访问能力由操作系统权限决定。
- 子 Agent 默认使用同一份模型配置和 `prompts/base.md`。路径和父子关系由运行时提供。每个 Agent 都用自己的上下文和同步循环工作。

### 1.1 配置

配置在启动时解析一次。工具定义和执行使用同一份默认值。

| 环境变量 | 默认值 | 用途 |
|---|---|---|
| `PRAXIS2_PORT` | `8787` | 回环 HTTP 端口 |
| `PRAXIS2_MODEL_BASE_URL` / `PRAXIS2_MODEL_ID` | `https://api.deepseek.com` / `deepseek-flash` | Chat Completions 服务地址和模型 |
| `PRAXIS2_MODEL_API_KEY` | 官方端点读取 Pi 的 `deepseek.key` | 自定义端点显式提供凭据 |
| `PRAXIS2_MODEL_REASONING_EFFORT` | DeepSeek 用 `low` | 上游支持时传为 `reasoning_effort` |
| `PRAXIS2_REASONING_REPLAY` | DeepSeek 用 `strip` | `strip` 将返回的思考保存在本地轨迹，向后续请求回传空思考，`keep` 用于对照，`off` 关闭 DeepSeek 思考 |
| `PRAXIS2_CONTEXT_WINDOW_TOKENS` | 官方端点 1,000,000，自定义端点 128,000 | 按实际模型设置上下文窗口 |
| `PRAXIS2_COMPACT_SOFT_RATIO` / `PRAXIS2_COMPACT_ECONOMIC_RATIO` / `PRAXIS2_COMPACT_HARD_RATIO` / `PRAXIS2_COMPACT_EXTREME_RATIO` | `0.38` / `0.50` / `0.80` / `0.95` | 建议、成本提醒、收尾警告、强制正文压缩的窗口比例，严格递增 |
| `PRAXIS2_MEMORY_UP_DEPTH` / `PRAXIS2_MEMORY_DOWN_DEPTH` | `2` / `1` | 按组织树边数限制上下级工作记忆的可见范围 |
| `PRAXIS2_MODEL_TIMEOUT_S` / `PRAXIS2_MODEL_RETRY_DELAY_S` | `300` / `60` | 模型请求超时和重试基础间隔 |
| `PRAXIS2_WAKE_HIGH_DELAY_S` / `PRAXIS2_WAKE_LOW_DELAY_S` | `1` / `600` | 高优先级收集窗口和低优先级唤醒延迟，满足 `0 <= high <= low` |

工具默认值见 §5。对应单次调用参数的配置可在调用时覆盖。

| 变量 | 默认 | 工具 |
|---|---|---|
| `PRAXIS2_TREE_DEPTH` | `0` | `tree.depth` |
| `PRAXIS2_TREE_LIMIT` | `200` | `tree.limit` |
| `PRAXIS2_TREE_INCLUDE_HIDDEN` | `false` | `tree.include_hidden` |
| `PRAXIS2_TREE_INCLUDE_IGNORED` | `false` | `tree.include_ignored` |
| `PRAXIS2_READ_DEFAULT_LIMIT` | `80` | 旧版 `read` 调用中省略 `limit` 时的默认值 |
| `PRAXIS2_READ_LINE_NUMBERS` | `false` | `read.line_numbers` |
| `PRAXIS2_GREP_CONTEXT_BEFORE` | `1` | `grep.context_before` |
| `PRAXIS2_GREP_CONTEXT_AFTER` | `1` | `grep.context_after` |
| `PRAXIS2_GREP_MAX_FILES` | `100` | `grep` 扫描文件上限 |
| `PRAXIS2_GREP_MAX_LINES` | `200` | `grep.limit` |
| `PRAXIS2_GREP_LINE_NUMBERS` | `true` | `grep.line_numbers` |
| `PRAXIS2_GREP_INCLUDE_HIDDEN` | `false` | `grep.include_hidden` |
| `PRAXIS2_GREP_INCLUDE_IGNORED` | `false` | `grep.include_ignored` |
| `PRAXIS2_HISTORY_CONTEXT_BEFORE` | `1` | `history.context_before` |
| `PRAXIS2_HISTORY_CONTEXT_AFTER` | `1` | `history.context_after` |
| `PRAXIS2_HISTORY_MAX_EVENTS` | `100` | `history` 事件上限 |
| `PRAXIS2_HISTORY_MAX_LINES` | `500` | `history.limit` |
| `PRAXIS2_PROCESS_REPORT_INTERVAL_S` | `300` | `start_process.report_interval_s` |
| `PRAXIS2_PROCESS_SOFT_TIMEOUT_S` | `3600` | `start_process.soft_timeout_s` 软截止 |
| `PRAXIS2_PROCESS_MAX_LINES` | `80` | 进程报告行数上限，0 不限制行数 |
| `PRAXIS2_PROCESS_MAX_CHARS` | `8000` | 进程报告字符上限，截断时保留新增输出的首尾和完整日志路径 |

## 2. 串行回合与轨迹

### 2.1 同步循环

每个 Agent 独立运行，每次只执行一个回合：读当前上下文、请求模型、同步执行工具、写轨迹，然后继续或空闲。模型回复带工具调用便进入下一轮，普通回复没有工具调用时就进入空闲。尚未处理的输入仍可按 §4 唤醒它。运行中的进程可以跨回合存在。`start_process` 同步返回 PID 与输出路径，进程状态随后以 `user` 输入追加。

- 发送模型请求前，先写入已有待收输入，再冻结本轮的输入边界。从发出请求到当前回合收尾，新到达的输入进入 FIFO 内存队列。
- 成功时先写完当前回合。常规 `assistant` 工具调用及其 `tool` 结果连续写入，再追加内存队列中的输入。含压缩的回合按 §3.2 处理。
- 截断、超时、上游错误等使模型请求失败时，不执行工具。先把待收输入写入轨迹，再按错误类别退避或暂停。下一次请求重新读取最新输入。
- 输出额度耗尽时，追加一条短提示并尝试一次更小的下一步。DeepSeek 的这次重试关闭思考，成功后恢复原配置，再次耗尽则暂停。每次返回可用的 token 统计都写入轨迹。
- 内存队列里尚未写入的输入可能在崩溃时丢失。重启从最后一个完整边界继续追加。残缺记录或不完整工具回合不发给模型。中断前的工具可能已产生实际副作用，重启后按实际状态核对，工具调用不自动重放。

### 2.2 存储与请求格式

`<path>/.praxis2/trajectory.jsonl` 由所属 Agent 的循环追加。存储以 ChatML 为基础，可带本地时间、来源和 token 用量。发送请求前去掉本地字段。固定的 `system` 提示在有效区间之前加入。

| 轨迹角色 | 内容 |
|---|---|
| `assistant` | 本 Agent 的公开答复和工具调用。常规回合保留上游的调用 ID 和参数字符串。 |
| `tool` | 常规工具的即时结果，以 `tool_call_id` 对应调用。 |
| `user` | 操作者输入、来自其他 Agent 的工作记忆、简短的唤醒提示和进程状态。 |
| `compact` | 本 Agent 的工作记忆及压缩边界。仅用于轨迹，按 §3.2 生成模型可见的 `user` 消息。 |

连续的 `user` 条目各自保留来源。兼容端点是否接受完整输入形态由接入测试确认。 [Chat Completions 接口契约](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)

调用方可用 `supervisor` 标记监督者输入，引擎会在投影中附上这个标签。普通输入通道标记为 `operator`，真人和模拟浏览器都可以使用。轨迹保留原始正文和声明的来源。验收真人体验时，需要另有证据确认参与者和试用入口。

### 2.3 首条 `user` 与状态增量

新建 Agent 时，由引擎在操作者输入或唤醒提示之前写入首条 `user`。每次压缩后，这条消息由最新 `compact` 记录重新组装，包含：

- **Agent**。默认往上两层、往下一层，并列自己。经过 `decommissioned` 节点时也显示该节点及其最近记忆，层级计算跳过它。每项显示路径、父路径、状态和最近的工作记忆。其他路径的摘要带来源，以第三方 `user` 内容呈现。
- **代持项**。引擎附上当前工单、活跃子工单以及自己的命名便签和提醒。工单原文和工具理由可随相应记录恢复。
- **进程**。列出本 Agent 仍在运行的受管进程，包含 PID、`argv`、`cwd` 和 `started_at`。完整输出和已退出的进程留在轨迹及输出文件里。
- **当轮结果**。若首条 `user` 由压缩生成，附上压缩轮的公开答复和其他工具结果，按 §3.2 呈现。

`run` 表示收集输入、请求模型或执行工具。未运行但还有工单或活跃依赖时为 `wait`。交付且无依赖时为 `idle`。`decommissioned` 保留轨迹并释放目录归属，下级可独立重新委派。

首条消息一旦形成，在下次压缩之前保持原样。Agent 的加入、状态和摘要变化，以及运行进程的启动和退出，以带来源的 `user` 消息追加，只写发生变化的部分。压缩在该工具执行时重建当前列表，并写入自己的新摘要。该轮尚未读到的更新仍按顺序追加到新首条消息之后。引擎负责维护列表，模型只总结自己的工作，以及已完成的子 Agent 或进程中对后续仍有用的结果。

## 3. 工作记忆与压缩

### 3.1 一份完整的工作记忆

`compact(summary)` 提交的是当前完整的工作记忆。Agent 直接在工具参数中写好摘要，Harness 用一条 `compact` 记录提交，无需额外发起模型请求。下一轮只拿到这份摘要、仍有效的上下级记忆和可回查的材料，就应当能接续工作。

- 保留仍有效的目标和约束、已经收敛的判断、重要证据的位置、取得的结果、阻塞和下一步。向下委派时，在同一份摘要里按目标路径写分工。下一版继续保留仍然有效的内容。
- 流水账、冗长输出和随时可查的细节留在 `history` 或原文件中。等有了值得保留的结论、任务变化或新阻塞，再更新工作记忆。需要腾出上下文时，也可以直接压缩已有状态。
- 一份新摘要会更新可见范围内的工作记忆，作为随下一轮读取的增量。相同摘要无需重复发出。上级通过 `tasks` 追加工单，子级正常交付时把自己保存的最终记忆抄送父级。来源和工单版本由引擎附上。接收方结合证据作出自己的判断。
- 同一来源连续发布的完整摘要，如果它们都位于同一批未读更新里，模型请求只携带最新版。已发送的请求前缀、跨高优先级事件的摘要以及轨迹中可查的原始记录仍按原顺序保留。
- 38% 给建议，50% 给成本提醒，80% 要求收尾并收紧工具输出。每个压缩窗口内每级提醒一次。95% 触发下一次无工具推理，优先用正文保存，只有思考时保留带警告的应急记忆。若上游因输入超限拒绝请求，仍可由操作者提供摘要恢复。

### 3.2 压缩回合在轨迹和请求中的形态

1. 按模型给出的顺序逐个执行工具，各自检查参数和提交结果。字符串内的原始换行或制表符可无歧义恢复时，保留文本并重新编码为合法 JSON。`tasks` 自带的摘要在派工预检通过后提交。多次成功压缩各自入轨，下一轮从最后一次开始。
2. 同轮其他工具正常执行并留在轨迹。成功的 `compact` 用特殊轨迹记录表示。参数不合法时，保留调用与错误结果，其他调用仍按顺序执行。其余调用和结果紧跟标记，按同一回合保留为一个完整块。若筛除后既无调用也无公开答复，则省去空的 `assistant` 记录。
3. 下一轮从最后一条 `compact` 开始，将其组装成第一条 `user`。引擎按 §2.3 贴出运行状态、代持内容和各来源的摘要，再附上本轮公开答复和工具回执。原始调用和结果仍可在轨迹中查看。
4. 回合结束时才追加在生成和执行期间排队的输入。新消息在压缩边界之后，本轮摘要不会覆盖它们。

例：模型发出 `tasks` 时，操作者又发来约束。下一轮的第一条 `user` 包含状态、摘要和派工回执，新增约束作为他们之后的 `user` 消息读入。原轨迹仍可用 `history` 检索。

## 4. 唤醒与工具执行

### 4.1 两种优先级

| 优先级 | 默认延迟 | 输入 |
|---|---|---|
| `high` | 最后一条事件后 1 秒 | 操作者输入、工单追加、`message`、工单交付、提醒、受管进程最终结果 |
| `low` | 600 秒 | 直接子 Agent 发给父 Agent 的工作记忆更新、进程例行状态 |

- 高优先级事件打开收集窗口，期间每条新事件都从收到时重新计算 1 秒静默。窗口安静后立刻请求；如果串行循环尚在处理当前回合，则在回合结束时处理。收集期间显示 `run`。
- 低优先级事件保留最早的唤醒时间。高优先级窗口生效时由它决定下一轮时间。下一轮消费已收齐的输入后清掉两种唤醒状态。
- 工作记忆和回铃按追加顺序保存在接收方轨迹。模型尚未见过的同一批消息里，同一来源的记忆更新只发送最新一条。Agent 状态和当前进程从普通运行状态读取，在首次上下文及压缩时取快照。进程输出和退出码直接送达发起者，监控界面可实时看运行状态。宿主离线期间结束的进程在恢复时也从列表移除，发起者收到退出码未知和日志路径。

### 4.2 执行顺序与实现边界

- 工具都是同步接口。普通工具按模型给出的顺序执行，单项失败只影响该调用。依赖某个工具结果的新决定，放到读到结果后的下一轮。
- `tasks` 预检目标路径、归属与整批参数后提交摘要和工单。活动中的旧工单继续可见。每个调用自行检验输入和提交结果。
- 用单进程、每 Agent 一个串行循环和一个追加入口。HTTP 与内建工具直接使用相同的轨迹和调度操作。耗时 I/O 可以在线程池执行，工具等到本次调用有可返回的结果。前端读取同一份轨迹和运行状态。
- 优先复用旧版路径规范化、文件校验、进程身份识别和卡片交互。
- 读工具结果受整轮输出预算限制，工具可以再限制行数和图片大小。截断时给出明确的续读位置。

## 5. 工具

### 5.1 原则与命名

- 读工具尽可能覆盖典型 SWE 场景。
- 写工具只在实现不复杂时提供。
- 工具和参数用 `snake_case`，Git 工具沿用对应子命令名。布尔参数用能表达动作的词，例如 `include_hidden` 和 `overwrite`。环境变量用 `PRAXIS2_` 前缀，秒数用 `_S` 后缀。Chat Completions 原生字段沿用接口名称。

### 5.2 `tree`

```text
tree(dir=".", depth=0, limit=200, include_hidden=false, include_ignored=false)
```

只读，直接返回结果。

参数：

- `dir`：目录，相对当前 Agent 路径。
- `depth`：0 是整棵子树；1 只列当前目录。
- `limit`：输出行预算。
- `include_hidden`：是否显示点文件。
- `include_ignored`：是否显示 `.gitignore` 命中项。

输出：

```text
a/	1 file, 1 dir	2026-11-18 08:41:00
	b.pdf	3KB	2026-11-18 08:41:00
	b/	5 files	2026-11-18 08:41:00
...
warning: limit reached
```

### 5.3 `read`

```text
read(file, start=null, end=null, ranges=null, line_numbers=false)
```

只读，直接返回结果。

参数：

- `file`：文件，相对当前 Agent 路径，也可传工作区内的绝对路径。`read`、`grep`、`tree` 可以跨 Agent 查阅当前 Harness 根目录内的项目文件。内部轨迹和 Git 目录走各自工具。写入与进程的 `cwd` 仍按 Agent 归属校验。
- `start`、`end`：Python 行切片，包含起点、排除终点，支持正数、负数和开放边界。默认 `null:null`。文本输出有总长度上限。
- `ranges`：可用多个 `{start,end}` 切片代替单个切片。重叠的行只返回一次。
- `line_numbers`：是否显示 1 基行号。
- 跨目录验收可通过 `message` 接收只读附件，再用 `read` 打开相应的快照路径。

输出示例（`line_numbers=true`）：

```text
1 line1
2 line2
...
warning: limit reached (12 lines remain)
```

图片返回像素；二进制返回 `this file is binary; you should not read it`；空文件返回 `<file> is empty`。

图片读取回执带本次实际发送字节的大小和 SHA-256，同名文件覆盖后仍可区分两版。官方 DeepSeek 端点读取 PNG 时先检查单边 8192 像素的尺寸限制。超限时工具返回尺寸和改用局部截图的提示。

### 5.4 `grep`

```text
grep(globs, pattern, include_hidden=false, include_ignored=false, limit=200,
     line_numbers=true, context_before=1, context_after=1, max_columns=500)
```

只读，直接返回结果。

参数：

- `globs`：文件选择器，可使用相对工作目录的通配路径或当前 Agent 目录内的绝对通配路径。
- `pattern`：跨行正则。
- `include_hidden` / `include_ignored`：是否包含点文件和 `.gitignore` 项。
- `limit`：输出行数上限。
- `line_numbers`：是否显示行号。
- `context_before` / `context_after`：命中上下文行数。
- `max_columns`：单行预览宽度，可设为 1–2000。生成的 HTML 等窄范围查询可调高，整次输出仍受原有预算限制。

输出：

```text
src/a.py:112: ...xxx
src/a.py-113- xxx...
src/a.py-114- more context...
...
warning: limit reached
```

### 5.5 `history`

```text
history(since, until, pattern="", context_before=1, context_after=1, limit=500, max_columns=1000)
```

只读，直接返回结果。

参数：

- `since` / `until`：时间范围。
- `pattern`：用于过滤内容的正则。
- `context_before` / `context_after`：命中前后的轨迹事件数，范围 0–100。
- `limit`：输出行数上限，每行预览一条轨迹事件。优先保留最近命中，历史搜索调用及其回执从搜索结果中排除。
- `max_columns`：每条预览的内容长度，范围 120–8000。长事件从命中附近截取，原文仍在轨迹中。

输出：

```text
2026-11-18T08:41:00.123456 | user | ...
2026-11-18T08:41:02.000001 | tool | ...
```

### 5.6 `skill`

```text
skill(name)
```

工具说明列出 Agent 加载时可选的 Skill 名称和前置元数据中的描述。调用后只读返回该 Skill 的正文。

输出：

```text
Loaded skill: engineering-quality

<skill 文档>
```

### 5.7 `git_status`

```text
git_status()
```

只读，直接返回结果。

输出：

```text
branch main
ahead 1, behind 0
staged: a.py
unstaged: b.py
untracked: c.txt
```

无变化输出 `clean`。

### 5.8 `git_diff`

```text
git_diff(staged=false, commit=null, path=null, context=3, limit=500)
```

只读，直接返回结果。

参数：

- `staged`：看暂存区。
- `commit`：看指定 commit。
- `path`：限定文件/目录。
- `context`：上下文行数。
- `limit`：输出行数上限。

输出：

```diff
diff --git a/a.py b/a.py
@@ -1,3 +1,3 @@
-old
+new
```

### 5.9 `git_log`

```text
git_log(limit=50, path=null, author=null, since=null, until=null)
```

只读，直接返回结果。

输出：

```text
3f2a1b9 2026-11-18 Alice fix parser
9c0d1e2 2026-11-17 Bob add tests
```

支持路径、作者、时间过滤；截断 warning。

### 5.10 `git_show`

```text
git_show(ref="HEAD", path=null, stat=false, limit=500)
```

只读，直接返回结果。

输出：

```text
commit 3f2a1b9...
Author: Alice
Date: ...

    fix parser

diff --git a/a.py b/a.py
...
```

`path` 只看某文件；`stat=true` 只输出统计。

### 5.11 `git_blame`

```text
git_blame(path, start=null, end=null, limit=500)
```

只读，直接返回结果。

输出：

```text
12 3f2a1b9 Alice     return parse(x)
13 9c0d1e2 Bob       except ValueError:
```

### 5.12 `git_branch`

```text
git_branch(all=false)
```

只读，直接返回结果。

输出：

```text
* main
  feature/parser
```

`all=true` 包含远端分支。

### 5.13 `write`

```text
write(file, ranges=[{text,start=null,end=null}], overwrite=false)
```

直接执行，返回结果。

参数：

- `file`：文件。
- `ranges`：按原文件的零基行切片 `[start:end]` 替换。包含 `start`，排除 `end`，负数从末尾计数。两个边界默认 `null`，`[None:None]`、`[0:None]` 和 `[:]` 都表示整个文件。越界按 Python 切片裁到文件边界。`[-1:]` 替换最后一行，`[-1:-1]` 在最后一行前插入。旧 `offset/limit` 调用仍可执行，同一段不可混用两种写法。
- `overwrite`：是否覆盖现有文件。
- 在行尾追加时设 `start` 为文件当前行数，`end` 留空。换行由写入文本提供。旧 `append` 参数仍可执行。

输出：

```text
wrote a.py (128 bytes)
```

错误：

```text
error: file exists: a.py. Use edit for a targeted replacement, append to add at the end, or set overwrite=true for an intentional replacement.
```

### 5.14 `edit`

```text
edit(file, replacements=[{pattern,replacement,literal=false,replace_all=false}])
```

直接执行，返回结果。

参数：

- `file`：文件。
- `replacements`：每项含正则 `pattern`、替换文本 `replacement` 和是否替换全部的 `replace_all`。
- `literal=true` 时按原文匹配，可以直接使用 `read` 返回的多行文本，换行可匹配 LF 或 CRLF。替换内容原样写入。
- 支持捕获组和跨行。
- `replace_all=false` 时，多次匹配会使该项失败。匹配范围重叠的项均失败，其余项继续。

输出：

```text
replaced 2 matches in a.py
3 context
4 new line
5 context
```

### 5.15 `delete`

```text
delete(globs, recursive=false, include_hidden=false, include_ignored=false)
```

直接执行，返回结果。

参数：

- `globs`：匹配文件。递归删除时只接受一个精确的绝对路径，不展开成一批目标。
- `recursive`：目录是否递归删除，关闭时只删除空目录。递归的相对或模糊目标会被拒绝，并提示工具工作目录与实际命中路径。`start_process` 的 `cwd` 只影响该进程。
- `include_hidden` / `include_ignored`：是否允许删除点文件和 Git 忽略项。预检覆盖精确指定的路径及递归目标内的条目。遇到受保护条目时整次删除在写入前返回原因。

输出：

```text
deleted a.py
deleted build/output.txt
```

目录未递归：

```text
warning: skipped directory build (set recursive=true)
```

### 5.16 `move`

```text
move(globs, destination, recursive=false, overwrite=false, include_hidden=false, include_ignored=false)
```

直接执行，返回结果。

参数：

- `globs`：源文件。
- `destination`：目标；以 `/` 结尾表示移入目录。
- `recursive`：目录是否合并。
- `overwrite`：是否覆盖已存在目标。
- `include_hidden` / `include_ignored`：是否包含点文件和 `.gitignore` 项。

输出：

```text
moved a.py -> src/a.py
```

### 5.17 `copy`

```text
copy(globs, destination, recursive=false, overwrite=false, include_hidden=false, include_ignored=false)
```

直接执行，返回结果。

参数同 `move`。

输出：

```text
copied a.py -> src/a.py
```

### 5.18 `start_process`

```text
start_process(argv, cwd=".", stdin=null, report_interval_s=300, soft_timeout_s=3600, wait_for_exit=false)
```

启动普通进程，立即返回启动结果。只读查阅会话不给模型提供此工具。

参数：

- `cwd`：相对当前 Agent 路径的工作目录，不能进入已委派给子 Agent 的范围。
- `argv`：命令数组，不走 shell。
- `stdin`：可选的 UTF-8 文本，最多 128,000 字节，读取完就是 EOF。可直接发送多条 JSON Lines，也可用 `argv=["python","-"]` 或 `argv=["node","-"]` 运行多行脚本。输入随工具参数记入轨迹。
- 带路径的相对可执行文件按 `cwd` 解析。
- `report_interval_s`：周期报告间隔秒数。
- `soft_timeout_s`：软超时秒数。到点追加一条提醒，进程继续运行。
- `wait_for_exit`：启动成功后，省去仅为读启动回执而发出的下一次模型请求，进程退出通知照常唤醒。操作员的新输入仍可提前唤醒。

输出：

```text
process python started (pid 1234, output .praxis2/process/python/2026-11-18 08-41-00.123456.txt)
```

后续：

```text
process python still running (pid 1234)
...
process python exited with code 0
```

### 5.19 `kill_process`

```text
kill_process(pid)
```

`retain_process(pid)` 标记本 Agent 已验证的预览或服务。它保持 `wait`、继续显示在进程列表，退出仍有通知，且不拦住工单交付。标记随进程登记恢复。显式停止或解任仍会终止这类进程。

直接执行，返回结果。

输出：

```text
done
```

错误：

```text
error: no process with pid 1234 was started by this agent
```

### 5.20 `tasks`、`message`、`memory`

```text
tasks(compact, tasks=[{path, task, reason?}], wait_for_event=false)
message(message, path=null, reason="", attachments=[])
memory(name, content, timer_period_s=0, timer_count=0, reason="")
```

普通 `task` 追加给直接子路径，允许同一路径收到多条，`compact` 同步父级记忆。工具参数要求显式提供 `compact`，只含控制指令的批次填 `null`。精确的 `/compact` 只保存目标的工作记忆，原工单继续。`/idle` 与 `/decommission` 取消子树的活动计时器、结束受管进程并收取已有输出，然后从叶到根强制保存并交回旧工单。后者在子树收尾后释放整个子树的归属。收尾期间追加的新任务等旧批次结束。

派工回执列出实际工单编号。只等交付时可传 `wait_for_event: true`。本轮所有工具成功后让出执行，等新事件唤醒；任一工具失败则照常开启回合处理错误。

正常任务首次无工具输出时，引擎提示仍有的依赖，或进入回报确认。确认轮可以调用工具继续，也可以只写正文作为最终工作记忆。父级收到包含路径、任务原文和最终记忆的一条交付消息。其他可见的上下级照常收到记忆更新。`message` 用于收件方要在正式交付前采取行动的情况。空闲子级用追加工单唤醒。

通信工具使用相对当前 Agent 目录的路径或本工作区内的文件系统绝对路径。`message` 省略 `path`、传 `null` 或空字符串时，目标为组织上的直接父级。显式 `..` 按文件系统目录解析。新事件的正文从接收方视角标注来源，自身为 `.`，父级可能是 `..`、`../..` 或更远。旧轨迹的关联键继续用于读取历史。

需要传验收原件时，`attachments` 接受最多四个发送方拥有的文件，每个最多 2 MB。引擎保存只读快照并在消息里给收件方列出 `read` 路径。发送后的编辑不改变该快照。附件正文只在收件方主动读取时进入上下文。

命名便签用于压缩后仍需常驻的一条短信息或定时提醒。按主题使用稳定名称，同名更新，内容过时就用空内容删除。每次重建上下文都会带上所有有效便签。自己的进展用 `compact` 保存，过往回合可用 `history` 回查。周期为 0 时只存便签，正周期按秒提醒，次数为 0 时无限重复。重启后补发一次已逾期提醒。通用 `reason` 随工具记录，用于需要保留的操作理由。

### 5.21 `compact`

```text
compact(summary, wait_for_event=false)
```

提交简短、非空且可独立使用的完整工作记忆。引擎写入 `compact` 记录，并按 §3.1 同步同一份摘要。轨迹中用这条记录表示提交，无需单独的工具结果。

下一步需要等交付、进程退出或用户答复时，可以通过 `compact(wait_for_event=true)` 保存后等待事件。工具失败时照常开启下一轮处理错误。

## 6. 存储与恢复

每个规范化目录持有一份轨迹，运行时以独立写锁保护。独立启动和被上级委派共用该轨迹。解任完成后释放该目录的写锁，目录仍在时可查看历史，重新委派先取得写锁。保存组织关系时跳过已移除目录。重新接入不同层级时追加一条当前上下级视图，继续沿用本目录的工作记忆。需要隔离试验时使用独立工作目录。

每个 Agent 的 `.praxis2/children.json` 记录自己的直接子 Agent，用相对目录保存。从项目目录单独启动时按这些记录接回子树，重新由主管接管时也能看到独立运行期间新增的子 Agent。旧实例的 `agents.json` 可作为初次读取来源，之后仍保留根视图便于诊断。

每个目录的 `.praxis2/memory.json` 保存本 Agent 的便签、计时器和已触发待投递的提醒。到期时，次数更新与新提醒一次写入。换根后识别已进入轨迹的提醒，避免重复投递。首次加载旧版根时会将便签和计时器迁入各自目录，空的本地记录也可保留取消状态。

根目录的 `.praxis2/work.json` 保存活跃工单、收尾状态和其他待送达事件。工单编号用于展示及其生命周期排序，新投递事件用独立标识去重，旧数字回执仍可恢复。未接入收件方的事件留在待送达队列。控制指令和交付仍进入追加轨迹。此前的 `ring` 记录继续可读，HTTP 派工使用 `tasks`。

各 Agent 用 `.praxis2/work-root.json` 的相对路径记录同一组织的工单日志位置。主管退出后，从其项目目录独立启动会接回原编号的工单和收尾状态。新写入沿用同一个日志，组织范围外的工单继续保留，完成后的交付可等原发单方重新接入。两个共享同一日志的 Harness 实例需依次运行，写锁防止重复消费。在另一个日志下仍有在途工单的独立目录暂不自动合并。

旧版命名轨迹需离线接回。退出负责写入的旧实例后，为每个目录选定续接的轨迹，保留原字节到 `.praxis2/trajectory.jsonl`。根目录一并续接同一实例的 `agents.json` 和 `processes.json`。有多份轨迹时，把仍影响后续工作的决定和证据位置补进续接的记忆。历史轨迹可在原目录下改名为 `archived-trajectory.jsonl` 并留存，原进程输出的位置可继续从历史回执访问。发现未迁移的命名轨迹时，启动或委派会报出目录，避免默默开启空白记忆。

`python -m praxis2 adopt-history --root D:/vibe --from-session portfolio-20261119` 可预检所选旧实例及其登记子路径。离线后加 `--apply` 接入主轨迹。程序检查写锁并保留各份旧轨迹的字节；目标已有不同历史时退出，留给操作者先决定要续接哪份记忆。

新版服务可用 `python -m praxis2 --port 8801 stop --root D:/vibe` 正常退出。命令校验目录，正在执行回合时返回拒绝。到空闲边界时关闭接收入口并释放锁，已落盘的工单和后台进程登记可供下一实例接续。

```text
<path>/.praxis2/
  trajectory.jsonl
  process/<executable_name>/<timestamp>.txt
  processes.json
```

- 轨迹是会话与工作记忆的事实来源。收到的摘要更新保存来源路径和版本，允许接收方从自己的轨迹读取并恢复当前上下文。路径索引与各来源的最新版可在启动时重建。压缩前的原始内容仍可查。
- 重启时从最近一次回合的输入位置恢复尚未处理的已落盘唤醒。完整保存了工具回执的回合可以继续推理。会改变状态的工具在执行前追加一条简短记录；如果宿主在回执提交前退出，Agent 暂停并提示核对实际效果。只读工具沿用原有写入次数。生成过程中尚在内存缓冲的输入仍遵循 §2 的落盘边界。
- Agent 暂停时，直接上级会收到一条可处理的提醒。模型请求失败导致暂停时，直接上级的新工单可以恢复执行；并发收到的新工单保持有效，重启也接回已落盘的回铃。需要核对中断工具效果时，普通回铃返回暂停原因，由操作者核对并恢复。
- 进程身份和输出路径保存在所有者目录。启动记录提交后返回 PID。项目重新被委派或改为独立运行时，继续追踪 PID 与创建时间都吻合的进程，显示的 Agent 路径更新。Windows 上，重接仍在运行的进程时保留句柄，之后退出可读取实际退出码。已离线退出的进程，以及无法取回退出码的情况，按未知报告。旧根目录进程清单中匹配当前子级的记录会先写到各所有者目录。命令不重跑，工具与进程通知以调用 ID 关联。

## 7. Web 界面

延续 Praxis 的路径卡片和紧凑轨迹行。参考旧版的 [界面行为](../../agent.my/docs/architecture/ui/observation-and-interaction.md)、[卡片样式](../../agent.my/praxis/web/style.css)与[轨迹交互](../../agent.my/praxis/web/app.js)。旧版卡片可独立滚动，查历史时用新活动提示保留阅读位置，这两点继续保留。

- **布局**。侧栏按父子关系缩进，默认 310 像素，桌面可拖动分隔线调整并记住宽度。长名称和命令末尾用省略号，悬停显示全文。Agent 行显示名称、状态、最近请求的上下文占用率、子树缓存命中率、子树费用、Work 和 Non-Idle。缓存与两个时间列以最近一次压缩切分，主列显示压缩前累计，悬停显示压缩后累计。非 idle 含子级和进程等待，重叠时段只算一次。受管进程缩进显示在所有者下面，保留命令与 Work 列的运行时长。小三角切换折叠，选择新节点展开一层，idle 与非 idle 的切换更新默认开合。
- **轨迹**。右侧为一套轨迹视图。正文用 Markdown 渲染，代码块高亮，Mermaid 按需用本地渲染器生成图表。思考和工具结果默认折叠，工具参数在一行预览，已知文件类型按扩展名高亮，进程日志显示为纯文本，轨迹中的图像直接显示。滚到顶部自动加载更早记录，跟随最新时只拉取新记录。截断或校验失败的模型回复留在错误记录中供复盘。精确的 ChatML 仍可通过命令行查看。
- **输入**。底部输入框发送给左侧选中的 Agent，单行输入随内容增高。Enter 发送，Ctrl + Enter 换行，中文输入法确认候选词时保留输入法原有行为。
- **顶栏**。显示所选 Agent 的绝对目录和本地时间。Sys 悬停展示完整英文系统提示，Tools 按每参数一行展示定义，技能说明逐条显示。侧栏根节点显示绝对目录，子节点显示相对其父级的目录。CLI 和 HTTP 用工作区相对目录定位 Agent，也接受工作区内的绝对目录。侧栏刷新会剔除磁盘上已不存在的 Agent 目录，仍存在的解任目录继续以解任状态显示。进程行显示为 `run`，退出后从侧栏移除，退出记录留在轨迹。
- **费用**。按 DeepSeek 官方人民币单价核算。模型输入命中、输入未命中和输出按 token 及请求时段计费。独立 `search` 与 `fetch` 每次有结果的成功调用计 0.005 元，费项记录在对应工具结果。界面显示压缩后整棵子树费用，悬停显示各项占比。轨迹中缺少核算条件的旧记录标为缺测。费率与日历见 [DeepSeek 中文定价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) 和 [2026 年节假日安排](https://www.gov.cn/gongbao/2025/issue_12406/material/gwygb202532.pdf)。
- **轨迹与统计索引**。轨迹是唯一持久来源。启动时顺序读取 JSONL，建立行偏移和统计索引。压缩前更早的全文按页从磁盘读取，当前提示窗口和最近一段轨迹留在内存。追加记录时更新本路径的诊断计数和祖先的子树索引。用量按时间维护累加值，运行时间维护合并后的区间。界面直接读取压缩切点两侧的索引。上下文占用来自服务端 token 用量，组成比例按投影后各来源的文本长度计，来源标记不进入 ChatML。历史思考和计费字段照常留在轨迹中。
- **请求取证**。`usage.input_through` 是本地轨迹的输入水位线。`usage.projected_user_rows` 记录自上次请求边界起实际进入该请求的直接用户消息，以从 1 开始的轨迹行号表示。压缩快照中间接引用的内容留在快照；是否采用信息，需要结合后续决定或工具证据判断。

## 8. 最小闭环与验收

先验证两条路径。第一条由根 Agent 独立修复文件并验证。第二条由根 Agent 一次 `tasks` 同步约束并向两个子路径追加工单。其中一个完成后交付最终记忆，另一个用 `message` 传递需要上级决定的具体阻塞。

- 普通修复只由根 Agent 发起推理。委派路径记录父子的请求数、token 用量、耗时和交付结果。
- 第一次派工让子 Agent 看到新父摘要，后续工单追加在同一轨迹。父级收到子 Agent 保存的同一份最终记忆。
- 在途状态和计时器由引擎从代持记录恢复。重启继续送达尚未进入接收方轨迹的工单与交付。控制指令和回执有独立版本。
- 首条 `user` 包含可见范围内各 Agent 的状态和记忆，以及当前工单、便签、提醒与进程。孙级活动会使祖先显示 `wait`，默认的向下记忆视图只列直接子级。
- 压缩轮其他工具的调用和结果出现在第一条 `user` 的内容里。请求中没有 `compact` 角色、成功压缩的调用和结果，或脱离调用的 `tool` 消息。
- 生成期间到达的新输入排在整个回合之后。失败时先写入队列，再重试。重启可以读取已写入的轨迹，内存队列中的输入可能丢失。
- `start_process` 返回 PID 后，Agent 可以继续工作。进程例行通知与最终结果以对应优先级进入 `user`。重启识别已有进程或显示结果未知，并沿用输出路径。
- 用 Web 卡片浏览根 Agent 和两个分支，能看到状态、最新记忆和进程。展开查看工具输出时保留阅读位置，窄屏下可用单列卡片和统一输入框。
