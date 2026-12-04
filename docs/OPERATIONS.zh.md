# 运行手册

这里写当前版本怎么运行和排查。行为目标见 [Harness 设计](DESIGN.zh.md)，供应商设置见 [供应商配置](PROVIDERS.zh.md#本机配置)。命令参数和默认值以对应的 `--help` 与实际部署配置为准。

## 启动、暂停与恢复

在 Praxis2 仓库使用 Python 3.11+、Git 和 ripgrep。启动前按所需线路配置凭据。同一个 Harness 根目录由一个进程服务；多个 Harness 可以同时运行，但子树不能重叠，启动时会检查 `.praxis2/running`。同根或被已有实例覆盖时，打印并打开对方页面后退出；覆盖已有实例时，先停掉旧进程，再接管其子树和仍存活的受管命令。命令按原始 PID 与启动时间收养，不重跑；找不到就报告它已消失。

```sh
python -m pip install -r requirements.txt
python -m praxis2 serve --provider auto --root /path/to/workspace
python -m praxis2 stop --drain-seconds 60   # 在 Harness 根目录或其子目录运行
```

`stop` 停止接入新轮次，让在途动作写完。原主进程退出后确认监听端口关闭。仅保留界面时用原根目录和 `serve --hold`，继续时移除该开关。常规启动用前台命令。恢复使用原工作区，核对任务、调度范围、观察游标和仍存活的受管 PID。API 刚启动未应答时复查同一主进程。用 `wait --seconds 1` 返回预期工作区判定就绪。

工作区位于 Windows 盘时，启动的子树冲突检查可能受 WSL 挂载的逐目录读取拖慢。Vibe 在 `/mnt/d/vibe` 出现过这一情况，使用 Windows Python 从 `D:\vibe` 启动后恢复了工作台与保存的调度范围。换运行环境前先确认旧进程已退出。用与服务相同的运行环境执行 `status` 和 `watch`，使进程标识、本机端口和工作区路径与服务一致。供应商配置、Git 和 ripgrep 也要在该运行环境中核对。

Windows 进程通过 `\\wsl.localhost` 读取 ChatGPT 凭据时，文件可读也可能无法取得刷新所需的锁。遇到此故障，从 Windows 用户配置启动工作台，在设置页登录 ChatGPT。授权成功会立即复查处于线路等待的已调度工单。

### 读写边界

读取工具可以读 Harness 根之外的文件。默认和显式配置的供应商凭据文件受保护，`.praxis2` 和 `.git` 的内部记录沿用各自的访问规则。写入只能从当前 Agent 目录向下，遇到任何已登记 Agent 的目录即停止，不跨过别人的边界。多个 Harness 的子树不能重叠；同根或被覆盖时打开对方页面并退出，覆盖别人时停掉旧进程并接管其子树。

Windows 下文件工具及受管进程的工作目录可接续旧轨迹中的 `/mnt/<盘符>/...` 路径。先转成对应盘符的原生路径，再检查目录所有权和内部文件访问规则。

Windows 受管进程运行系统自带 WSL `bash.exe -c` 或 `-lc` 的内联脚本时，转由 `wsl.exe --exec bash` 启动，保留 Bash 变量和退出码表达式。

后台服务使用自己的 PATH。工具找不到时，从受管命令核对版本与路径。应用入口可用 `serve --entry-skill NAME`。绑定工作区根的 `SKILL.md` 时加 `--entry-skill-root`。有效入口和冲突来源见 `/api/overview`。轮次边界可用 `reload-instructions --root ROOT --drain-seconds 30` 重读常驻指令。它保留任务、观察与进程。技能描述、技能正文、工具说明和提示文件在每次使用时重新读取，修改后下一回合生效；插件工具在描述哈希变化后由普通 `importlib.reload` 更新。核心状态和需要重启才能安全替换的代码仍按蓝绿方式切换。

## 观察与调度

- `watch --follow-restarts ROOT` 等待调度范围内的顶层交付、相关顶层消息、任务和线路变化，用 `--cursor` 接续。失联和重新连上时各向标准错误写一条带时间的记录，JSON 回执仍输出到标准输出。要跟踪已移出调度范围的项目，或看某项目收到的子级事件，用 `--path PROJECT` 并沿用该路径的游标。HTTP `GET /api/watch` 平稳超时返回 `changed: false` 和空 `projects`，保持游标继续等。轮询超时或服务排空不代表任务结束。
- `watch --follow-restarts ROOT --state-file FILE` 持续输出组合变化，每行一条 JSON。交付、线路等待与恢复、全项目目标和调度范围变化写入日志，快照游标随事件保存。观察器重启时从该文件接续。
- `own_delivery_row` 是本目录交付，`delivery_row` 也含子级交付，`agent_message_row` 指最新同伴消息。有开放的全项目工单时，`goal_task_id` 指向它。切片交付时可从同一回执看到目标仍在。用 `/api/trajectory?path=PROJECT&before=N&limit=1` 查对应目录回执，`N` 为零基行号加一。观察事件本身无需发模型请求。
- `wait --path PROJECT --seconds 45` 等该目录及下级的空闲摘要，`--details` 查完整视图。因额度和冷却暂时不可用时，`available_at` 是已知最早候选时间，可能早于真正恢复。实际成功以新线路用量回执为准。
- `status`、`tail --path PROJECT`、`routes --path PROJECT`、`chatml --path PROJECT` 用于下钻。工作台侧栏可用 `/api/status?view=sidebar&notes=metadata`，需要时用 `/api/memory` 读单个便签。请求材料、原生附件、轨迹和工具数据默认留在本地。
- `set-projects --root ROOT --project FIRST --project SECOND --drain-seconds 30` 替换显式调度范围，保留移出项目的工作。调整范围只决定工单何时执行。负责人可先给范围外的项目登记完整目标，项目以 `pause` 持久保留工单，进入范围后才请求模型。带 `--resume-project-scope` 时修改会持久化。当前恢复的是已保存范围。四状态由[调度契约](DESIGN.zh.md#调度等待与恢复)定义。工作台、`/api/status` 和派工状态使用 `run/wait/pause/done`；`status_reason` 提供原因，`waiting_for` 列出子级路径或进程。旧轨迹保留历史标签。开放任务失去唤醒来源时暂显示 `unscheduled`。调度先接续最深的可推进任务，已排队的交付通知无需另唤醒。首次接续直接排队，同一工单反复失去事件来源时按 1 至 30 分钟退避。恢复安排记录在轨迹的 `work_resume`，重启沿用原时间。根目录可作为显式范围 `--project .` 单独启用。启用持久范围的工作区中，根同伴用 `schedule_projects()` 查各项目状态、整棵目录树的半小时计价，以及根目录的线路候选和共享套餐窗口，用 `schedule_projects(projects=[...], reason=...)` 调整，排空被移出的轮次后生效。根目录始终保留在工具写入的新范围内，子级不能调用此工具。写入回执的 `no_open_assignments` 列出选中但没有开放工单的项目。尚未完成的项目需要补齐工单才能继续。 子目录原接单回执缺失时，`pause / missing_records` 保留原工单，等待负责人从原轨迹恢复或撤回失效任务。若当前实例已加载一份替代轨迹，恢复原文件后有序重开，再核对原工单接续。

## 用量与调试

用 `stats --path PROJECT` 看指定目录本身，`--subtree PROJECT` 合计它和下级目录，`--scheduled` 与 `--workspace` 分别合计当前范围与整个工作区。HTTP 对应 `/api/stats?scope=subtree&path=PROJECT`。用 `--since`、`--until` 限定带时区的 ISO 8601 区间，包含起点，排除终点。比较钱和 token 前先核对 `paths`、线路、档位及已计价覆盖率。按范围相近的可验收结果比较总成本，同时看单位时间的实际付费消耗。时段统计的 `model_usage` 按回执的线路、模型和思考档位汇总请求、失败、输入、缓存、输出、推理和 compact。各字段的 `_samples` 给出实测覆盖，缺测项省略。`thinking_disabled_requests` 只统计回执明确记录已关闭思考的请求，空档位还可能是供应商未记录。它只含模型用量回执，工具计费见同一时段的 `billing`。`failed_routes` 按实际尝试的线路汇总失败次数、原因、耗时和已测 token。同一轮可能试过多条线路，切换成功前的失败也有记录。金额以同一时段的 `billing` 为准。

| 排查 | 首选证据 |
| --- | --- |
| 重试与线路 | `usage.route_attempts` 是实际尝试。仅有 `transport_retry_epoch` 的等待回执可由本地调度产生。分别看失败次数、原因、耗时和缺测。 |
| 输出与整理 | `completion_tokens` 已含供应商报告的推理。时段报表用 `compacted_completion_tokens` 和 `single_tool_completion_tokens` 看含 compact 的回合与单工具回合的完整输出。两组可以重叠。用对应的 `compacted_turns`、`single_tool_turns` 和样本覆盖看频率，另结合整理后冷缓存及失败用量判断。 |
| 输入与缓存 | `context_parts` 是分来源字符数，实际 token 以供应商为准。区分缓存命中、未命中和切线冷前缀。比较相同结果需要的模型往返。 |
| 重放与工具 | 定位提交的用量回执与输入截止位置，看原生项、回退和调用 ID。当前 `chatml` 预览用于排查投影，实际已发送请求以当次记录为准。 |

短读先定位再选行，已知内容只查变化时用 `read(fingerprint=true)`。局部读图用 `read(file="plate.png", image_region=[x,y,w,h,scale])`，回执给出原图和局部摘要。区分有效输出和长日志，日志指针可以替代全文进入上下文。若旧摘要占用过高，`PRAXIS2_MEMORY_INDEX_IDLE=1` 可让新检查点索引空闲后代的记忆版本，用 `history(agent_path=..., checkpoint_version=...)` 回读。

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

## Vibe 实跑

组合层方向改变时，可在根同伴轮次边界用 `send --supersede TASK_ID --file NEW.md` 替换已记录且明确被新方向覆盖的旧工单。每个 ID 单独给一次参数。原输入可用 `history(task_id=...)` 找回，替换回执连接新旧编号。子项目已接手的工单保持各自状态。

逐仓状态、有效交付和暂停原因以 Vibe 的 `PROJECTS.md` 为准。明确标为 deprecated 的项目只需确认替代项或结案原因并写清，按交付检查后归档。其余项目由同伴接管范围、分工、正常入口自验、复核、提交和推送。切片交付给可试入口、固定版本、关键结果及仍待完成的范围。复验命令核对每项预期结果，包括应当失败的对照。有意外结果或缺项时返回失败。复验入口给出同时包含产物和检查命令的可取回版本。若检查命令与被测输入来自不同版本，分别标明并写清如何组合。截图和回执标明采集版本，引用旧版证据时说明它支持当前结果的哪一部分。只有整个目标结案才写 `COMPLETION.md`，并让 README 和远端简介指明结案状态。

Vibe 用 `PRAXIS2_REQUIRE_PROJECT_COMPLETION_MARKER=1` 核对顶层项目的全项目工单。交付时在 `compact` 的 `completion_commit` 填公开交付的完整 Git 提交 ID。Harness 本地核对仓库根目录的完成标记和提交能否从远端跟踪分支到达，并把提交 ID 写入回执。若通过裸 URL 推送，交付前先获取对应分支的跟踪引用。项目只有普通工单时，阶段成果照常送达。无剩余工单且缺少全项目回执时，`pause` 的 `goal_required` 原因提醒上级登记完整目标。上级在归档前另行核对范围、实际交付和远端可恢复性。

操作者默认每 30 分钟读一次聚合摘要。观察器在后台长轮询，子级往来与例行额度变化留在项目内。操作者体验已自审的交付，顺手查看明显异常的文档或文件，用使用者的语言说明落差并交还项目。项目负责补修、脚本和技术证据。只有用户独有的权限、事实或确会改变方向的主观判断才升级。开发者把跨项目复现的根因修进 Praxis2；难解问题只记录能改变下一步的证据、代价和待决选择。

发布前用 `git var GIT_AUTHOR_IDENT` 核对本次提交身份。远端登录和提交身份分别配置。沿用该仓已确认的作者身份时，可用单次命令的 `-c user.name=… -c user.email=…` 指定。

GitHub 连接超时先从受管命令验证。同机交互终端的代理未必进入后台服务。需要代理时，在服务环境或 Git 的具体 HTTPS URL 范围配置已授权的代理，保留实际推送退出码，最后核对远端 SHA。

核对公开交付时，用 `git ls-remote --exit-code origin refs/heads/BRANCH` 取远端 SHA。相同 SHA 已在本地且对象齐全时，审阅可直接查提交内容；需要一份干净文件树时从该 SHA 用 `git archive` 导出到仓内 `.tmp`。记录证据时写明是本地导出或远端新检出。确认本地缺对象而 GitHub SSH 拉取超时后，可在仓库的 `.tmp/` 新建临时裸仓，配置同一公共仓库的 HTTPS remote，用有时限的 `git -c http.version=HTTP/1.1 fetch --no-tags --depth=1 --filter=blob:none origin refs/heads/BRANCH:refs/heads/snapshot` 取回。核对 SHA 和验收入口可读再清理临时仓。预期提交变化时先确认发布版本。

过滤拉取后如果要实际检出，用 `GIT_NO_LAZY_FETCH=1 git rev-list --objects --missing=print SHA` 列出以 `?` 开头的缺失对象。GitHub 可用同一条 HTTPS `git -c http.version=HTTP/1.1 fetch --no-tags --no-write-fetch-head URL OID...` 一批取回已确认的对象 ID，避免逐文件触发网络请求。取回后重查缺失对象，确认归零再使用该快照。若 Git 传输不稳定，可从 GitHub 的公开 Git Blob API 按 OID 取回内容，在临时仓用 `git hash-object -w --stdin` 核对每个对象，再用 `git pack-objects --stdout` 和目标仓的 `git index-pack --stdin --strict` 导入已核对的 blob。这个恢复只增补对象，原分支和工作树仍由项目负责人接续。

子模块更新公开验收版本时，在同一提交更新 `PROJECTS.md` 和 Gitlink，推送前用 `git show HEAD:PROJECTS.md`、`git ls-tree HEAD -- PROJECT` 确认两者指向同一个可从远端取回的提交。索引行写可取用的版本与成果、仍待范围和下一步。复验细节留在项目证据，索引给出引用。

完成标记写清交付范围、验收入口、证据、结案理由及依赖。操作者通过交付检查后，核对远端真实提交和可恢复证据，再更新索引和移除 gitlink。清理项目副本前，核对没有运行中的使用者。保留可从已验证提交复原的入口，清理可重建缓存。远端无法读回或本地归档未经核实时保留副本。历史记录入口见 [归档索引](archive/INDEX.zh.md)。

目录身份恢复由 Harness 操作者负责。归档所需 `.praxis2` 记录保存在项目的本地忽略目录。移除检出后，将仍有恢复价值的资料按项目保存在 Vibe 的本地忽略目录。记录原目录、基准提交和复原方式。用与运行实例同平台的 SQLite backup API 保存 `work.sqlite3`，以纳入 WAL 中已提交的工单。读回时核对数据库完整性、工单序号和轨迹末端，确认归档覆盖停稳后的源状态再移除原目录。
