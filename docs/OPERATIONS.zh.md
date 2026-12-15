# 运行手册

这里只写当前版本怎么运行和排查。[Harness 设计](DESIGN.zh.md)描述目标契约，不能当作当前 CLI、工作台或权限能力的说明。命令参数和默认值以 `--help` 与实际部署配置为准。

普通根对话按一个持续目标接续，后续消息保留原文、来源和顺序。在途更正使旧轮次无法把新要求一起交付。历史责任保留原记录，内部委派可独立交付。根层自然语言输入是给目标负责人的对话，不要求用户管理内部编号；后续输入应作为更正或约束与原目标一起审视。完整目标交付由实际成果及验收证据支撑，父级口头确认不结案。内部观察接口仍可能返回 `goal_task_id`、切片 ID 和轨迹行号，供维护者定位证据，不是用户操作要求。文件操作默认走既有入口。隔离验证时可用 `PRAXIS2_SUBMIT_FILE_OPS=1` 将文件增删改移切换到 [Submit](../praxis2/tools/submit/TOOL.md)；提出后在下一代 Agree。不要用这一开关临时绕过已留下的待定批次。Process 与委派不受这个原型约束，它不是完整的持久行动门禁。单 Task、显式 Stop、临时 Fork、Docs Timer 与强制 Process 隔离尚未接通。不要把受管进程当成沙箱。任务与待投递事件保存在各目录的 `.praxis2/work-state.json`；现有本地 SQLite 任务库在没有当前文件时只读导入，导入后不再更新。不要用旧版本直接打开已在新版中推进的工作区。供应商设置见[供应商配置](PROVIDERS.zh.md#本机配置)。

## 启动、暂停与恢复

在 Praxis2 仓库使用 Python 3.11+、Git 和 ripgrep。启动前按所需线路配置凭据。同一个 Harness 根目录由一个进程服务；多个 Harness 可以同时运行，但子树不能重叠，启动时会检查 `.praxis2/running`。同根或被已有实例覆盖时，打印已有地址后退出；覆盖已有实例时，向旧实例请求在轮次边界停止，确认原进程退出后接管其子树和仍存活的受管命令。旧实例拒绝或未退出时，启动失败，由原实例维持所有权。命令按原始 PID 与启动时间收养，不重跑；找不到就报告它已消失。

```sh
python -m pip install -r requirements.txt
python -m praxis2 serve --root /path/to/workspace
python -m praxis2 stop --drain-seconds 60   # 在 Harness 根目录或其子目录运行
```

`stop` 停止接入新轮次，让在途动作写完。原主进程退出后确认监听端口关闭。仅保留界面时用原根目录和 `serve --hold`，继续时移除该开关。常规启动在终端打印地址。需要自动打开页面时显式用 `serve --open`，`--noopen` 仍兼容。恢复使用原工作区，核对任务、调度范围、观察游标和仍存活的受管 PID。API 刚启动未应答时复查同一主进程。用 `wait --seconds 1` 返回预期工作区判定就绪。

工作区位于 Windows 盘时，启动的子树冲突检查可能受 WSL 挂载的逐目录读取拖慢。换运行环境前先确认旧进程已退出。用与服务相同的运行环境执行 `status` 和 `watch`，使进程标识、本机端口和工作区路径与服务一致。供应商配置、Git 和 ripgrep 也要在该运行环境中核对。

Windows 进程通过 `\\wsl.localhost` 读取 ChatGPT 凭据时，文件可读也可能无法取得刷新所需的锁。遇到此故障，从 Windows 用户配置启动工作台，在设置页登录 ChatGPT。授权成功会立即复查处于线路等待的已调度工作。

### 读写边界

读取工具可以读 Harness 根之外的文件。默认和显式配置的供应商凭据文件受保护，`.praxis2` 和 `.git` 的内部记录沿用各自的访问规则。写入只能从当前 Agent 目录向下，遇到任何已登记 Agent 的目录即停止，不跨过别人的边界。多个 Harness 的子树不能重叠；同根或被覆盖时打开对方页面并退出，覆盖别人时停掉旧进程并接管其子树。

Windows 下文件工具及受管进程的工作目录可接续旧轨迹中的 `/mnt/<盘符>/...` 路径。先转成对应盘符的原生路径，再检查目录所有权和内部文件访问规则。

Windows 受管进程运行系统自带 WSL `bash.exe -c` 或 `-lc` 的内联脚本时，转由 `wsl.exe --exec bash` 启动，保留 Bash 变量和退出码表达式。

后台服务使用自己的 PATH。工具找不到时，从受管命令核对版本与路径。应用入口可用 `serve --entry-skill NAME`。绑定工作区根的 `SKILL.md` 时加 `--entry-skill-root`。有效入口和冲突来源见 `/api/overview`。轮次边界可用 `reload-instructions --root ROOT --drain-seconds 30` 重读常驻指令。它保留任务、观察与进程。技能描述、技能正文、工具说明和提示文件在每次使用时重新读取，修改后下一回合生效；插件工具在描述哈希变化后由普通 `importlib.reload` 更新。核心状态和需要重启才能安全替换的代码仍按蓝绿方式切换。

## 对话与验收

- 默认对话从 `/api/trajectory?view=conversation` 分页读取，游标只在该视图有效。原始轨迹仍可通过 Show activity 查看。旧版记录不会补造历史进展。用 `/api/feedback?limit=100&offset=0` 分页查看反馈及总数。
- 负责人用 `compact` 的 `progress` 说明可见变化、验证和限制，内部记忆单独保存。仅剩明确外部依赖时用 `blocked_on` 说明恢复条件，已有具体日期时用提醒。等待不是交付。新的输入、澄清或有效事件会唤醒工作。
- 完整项目目标通过验收后，单独用 `goal_achieved=true` 自动覆盖本轮可见的全部责任，无需枚举编号。若有迟到更正、仍在处理的依赖或未满足的发布条件，交付会被拒绝。仅部分成果交接仍可内部选择。要求发布的组合不能用本地验收替代远端恢复。上次目标提交只记录历史，不证明最新工作已完成。

## 观察与调度

- `watch --follow-restarts ROOT` 等待调度范围内的顶层交付、相关顶层消息、任务和线路变化，用 `--cursor` 接续。失联和重新连上时各向标准错误写一条带时间的记录，JSON 回执仍输出到标准输出。要跟踪已移出调度范围的项目，或看某项目收到的子级事件，用 `--path PROJECT` 并沿用该路径的游标。HTTP `GET /api/watch` 平稳超时返回 `changed: false` 和空 `projects`，保持游标继续等。轮询超时或服务排空不代表任务结束。
- `watch --follow-restarts ROOT --state-file FILE` 持续输出组合变化，每行一条 JSON。交付、线路等待与恢复、全项目目标和调度范围变化写入日志，快照游标随事件保存。新进入观察范围的项目带 `snapshot: true`，其中的交付行号只代表当前已知记录，需核对是否为新交付。观察器重启时从状态文件接续。
- `own_delivery_row` 是本目录交付，`delivery_row` 也含子级交付，`agent_message_row` 指最新同伴消息。有开放的完整目标时，`goal_task_id` 指向它。切片交付时可从同一回执看到目标仍在。用 `/api/trajectory?path=PROJECT&before=N&limit=1` 查对应目录回执，`N` 为零基行号加一。观察事件本身无需发模型请求。
- `wait --path PROJECT --seconds 45` 等该目录及下级的空闲摘要，`--details` 查完整视图。因额度和冷却暂时不可用时，`available_at` 是已知最早候选时间，可能早于真正恢复。实际成功以新线路用量回执为准。
- `status`、`tail --path PROJECT`、`routes --path PROJECT`、`chatml --path PROJECT` 用于下钻。工作台侧栏可用 `/api/status?view=sidebar&notes=metadata`，需要时用 `/api/memory` 读单个便签。请求材料、原生附件、轨迹和工具数据默认留在本地。
- `set-projects --root ROOT --project FIRST --project SECOND --drain-seconds 30` 替换显式调度范围，保留移出项目的工作。调整范围只决定任务何时执行。负责人可先给范围外的项目登记完整目标，项目以 `pause` 持久保留任务，进入范围后才请求模型。带 `--resume-project-scope` 时修改会持久化。当前恢复的是已保存范围。工作台、`/api/status` 和委派状态的 `status_reason` 提供原因，`waiting_for` 列出子级路径或进程。旧轨迹保留历史标签。开放任务失去唤醒来源时暂显示 `unscheduled`。调度先接续最深的可推进任务，已排队的交付通知无需另唤醒。意外失去事件来源时首次直接排队，同一任务反复失去事件来源时按 1 至 30 分钟退避。完整目标首次经两次无工具回复确认等待时，30 分钟后复查一次。没有新事件又确认受阻时转入 `external_wait`，保留目标直至外部事件到达。恢复安排记录在轨迹的 `work_resume`，重启沿用原时间。根目录可作为显式范围 `--project .` 单独启用。启用持久范围的工作区中，根同伴用 `schedule_projects()` 查各项目状态、整棵目录树的半小时计价，以及根目录的线路候选和共享套餐窗口，用 `schedule_projects(projects=[...], reason=...)` 调整，排空被移出的轮次后生效。根目录始终保留在工具写入的新范围内，子级不能调用此工具。写入回执的 `no_open_assignments` 列出选中但没有开放任务的项目。若项目尚未完成，负责人应核对原目标及剩余差距，避免重复委派。 子目录原接单回执缺失时，`pause / missing_records` 保留原任务，等待负责人从原轨迹恢复或撤回失效任务。若当前实例已加载一份替代轨迹，恢复原文件后有序重开，再核对原任务接续。

## 用量与调试

用 `stats --path PROJECT` 看指定目录本身，`--subtree PROJECT` 合计它和下级目录，`--scheduled` 与 `--workspace` 分别合计当前范围与整个工作区。HTTP 对应 `/api/stats?scope=subtree&path=PROJECT`。用 `--since`、`--until` 限定带时区的 ISO 8601 区间，包含起点，排除终点。比较钱和 token 前先核对 `paths`、线路、档位及已计价覆盖率。按范围相近的可验收结果比较总成本，同时看单位时间的实际付费消耗。时段统计的 `model_usage` 按回执的线路、模型和思考档位汇总请求、失败、输入、缓存、输出、推理和 compact。各字段的 `_samples` 给出实测覆盖，缺测项省略。`thinking_disabled_requests` 只统计回执明确记录已关闭思考的请求，空档位还可能是供应商未记录。它只含模型用量回执，工具计费见同一时段的 `billing`。`failed_routes` 按实际尝试的线路汇总失败次数、原因、耗时和已测 token。同一轮可能试过多条线路，切换成功前的失败也有记录。金额以同一时段的 `billing` 为准。

| 排查 | 首选证据 |
| --- | --- |
| 重试与线路 | `usage.route_attempts` 是实际尝试。仅有 `transport_retry_epoch` 的等待回执可由本地调度产生。分别看失败次数、原因、耗时和缺测。 |
| 输出与整理 | `completion_tokens` 已含供应商报告的推理。时段报表用 `compacted_completion_tokens` 和 `single_tool_completion_tokens` 看含 compact 的回合与单工具回合的完整输出。两组可以重叠。用对应的 `compacted_turns`、`single_tool_turns` 和样本覆盖看频率，另结合整理后冷缓存及失败用量判断。 |
| 输入与缓存 | `context_parts` 是分来源字符数，实际 token 以供应商为准。区分缓存命中、未命中和切线冷前缀。比较相同结果需要的模型往返。 |
| 重放与工具 | 定位提交的用量回执与输入截止位置，看原生项、回退和调用 ID。当前 `chatml` 预览用于排查投影，实际已发送请求以当次记录为准。 |

短读先定位再选行，已知内容只查变化时用 `read(fingerprint=true)`。局部读图用 `read(file="plate.png", image_region=[x,y,w,h,scale])`，回执给出原图和局部摘要。区分有效输出和长日志，日志指针可以替代全文进入上下文。若旧摘要占用过高，`PRAXIS2_MEMORY_INDEX_IDLE=1` 可让新检查点索引空闲后代及调度范围外未执行后代的记忆版本，用 `history(agent_path=..., checkpoint_version=...)` 回读。 `PRAXIS2_MEMORY_NOTE_INLINE_CHARS` 控制新检查点内联的普通私有笔记字符数，默认 32,000。设为 0 时普通笔记按名称用 `history(note_name=...)` 回读，定时提醒仍内联。

维护者从真实症状截取最小可重放事件，用所属仓库的忽略目录建隔离工作区、单独端口和替身线路。`serve --hold` 默认采用工作区自己的路由状态，显式 `PRAXIS2_ROUTING_STATE` 优先。涉及上下文、工具效果和恢复时，先检查旧轨迹，试过失败和重开，再部署。

## 受管进程与临时文件

受管命令的 `TMPDIR`、`TEMP` 和 `TMP` 各指向所属目录忽略的 `.tmp/praxis2/run-…`。WSL 通过 `WSLENV` 将同一目录转换成 Windows 路径传给 Windows 子程序。Linux 监督器确认后代退出后，会在写退出回执前清理这一目录，即使 Harness 当时离线。无法确认后代已退出、平台缺少进程树监督或清理失败时，回执会指出保留目录。手工复验也在所属仓的 `.tmp` 为本轮设置 `TMPDIR`、`TEMP`、`TMP`，命令退出后清理；工具若有自己的临时目录参数，一并指到那里。需要沿用到下一条命令的产物由项目在自己的目录内显式管理，不能留在默认的单轮临时目录。先确认本轮命令及其后代已退出，再清理临时产物。失败只留定位所需证据。项目产物和决定回到所属仓。根目录只承载组合层自身的索引、调度和证据。已登记的同伴目录和轨迹按身份保全，不能当成构建缓存清掉。

- 用命名的 `process(action="status", name=...)` 查进程和退出回执。有限验收设置调用时限和整轮截止时间。Linux 的 `hard_timeout_s` 由监督器执行，Harness 离线时仍有效。软提醒发出后，仍可等硬截止带来的退出回执。长期预览用独立的有界探活。对只需保持可用的进程设 `process(action="background", name=...)`，它仍可查看、交接和停止，退出也留回执。直接子级暂停时，父级用 `process(action="status", path=CHILD)` 查看受管命令，再用 `process(action="reclaim", path=CHILD, name=NAME)` 接管一个指定命令。接管后用新名称管理，退出回执送给新负责人。保留的跨系统子进程由启动脚本清场。
- 文件变更工具的普通通配符只匹配一层。例：`*.json` 只匹配当前同伴目录，`**/*.json` 才包含下级；递归删除目录仍需一个确切路径。 复制目录默认跳过 Git 忽略的内容。需要复查忽略产物时，用 `include_ignored=true` 明确带上，或只复制所需文件。
- POSIX 监督器原子记录退出，正常恢复会接回未读日志和退出码。历史进程、Windows 停机期间退出或无法写回执时，先查同次落盘证据。工作区工具会保护运行中的 cwd、日志和恢复文件。绕开工具清理会损失这层保护。会改文件的负对照在仓内 `.tmp/` 的独立导出或工作树运行，启动时核对实际工作目录。不要用广域恢复命令清理正在工作的检出。
- `/api/status` 的 `processes` 同时给出启动时间、软提醒与硬超时（秒）。软提醒到点后进程继续；硬超时为 0 表示没有固有截止。
- `output_chars=0` 只关预览，`capture_output=false` 才丢弃 stdout 和 stderr，退出回执保留。大下载应报告字节进度，日志、下载和结果分别有归属。
- `process(action="resources")` 查真实临时目录磁盘和任务数。Linux cgroup v2 的 `PRAXIS2_PROCESS_TASK_LIMIT` 控制单命令，`PRAXIS2_PROCESS_TASK_POOL_LIMIT` 控制共享池，系统服务的 `TasksMax` 仍生效。重新启用 pids 控制器会重置内核拒绝计数，需要跨更新比较时先保留旧读数。
- 多个项目需要轮用一份浏览器等稀缺资源时，由共用资源的负责人约定一个工作区内的锁路径。Linux 可把 `flock --timeout SECONDS LOCK_PATH COMMAND…` 作为受管命令，所有参与者用同一路径包住完整使用过程。等待会留在受管进程里，释放或超时通过退出回执接续。锁文件放在资源所属仓库的忽略目录，所有涉及它的命令退出后再清理。
- 同时使用 systemd 的 `Delegate=pids`、`DelegateSubgroup=supervisor` 和 `KillMode=process` 时，可用 `python -m praxis2.systemd_tasks park STATE` 作 `ExecStopPost`，用 `python -m praxis2.systemd_tasks start STATE COMMAND…` 启动。每个用户单元用自己的持久运行目录状态文件。钩子在保留旧受管命令的情况下接回控制器和上限。

## 历史研究

Vibe 已交由独立维护者接手。旧调度范围已撤下，不自动恢复、观察或接管。保留的[历史记录](archive/VIBE.zh.md)供研究复核。新实验请显式选择独立工作区。
