# Praxis2 多实例与本地所有权处理计划（SSOT）

状态：主体已完成。Task 本地化、读写边界、接管、迁移与文档已落地；路由/配额仍保留原有工作区级实现。本文记录实际完成范围与保留项。
最后更新：2026-12-02

## 1. 目标

把 Praxis2 从「一个工作区一个写入进程、根共享任务账本」改成下面这个模型：

- 一个 Harness 根对应一棵递归 Agent 树；每个 Agent 是一个目录，目录内 `.praxis2/` 是它自己的状态。
- 每个 Agent 的轨迹、记忆、进程、子 Agent 列表、任务与回执都归它自己；父 Agent 只保存对子 Agent 任务的引用，不保存副本。
- Task 交给子 Agent 后归接收方；父级撤回、查看、续做都通过引用和接收方状态完成。
- 同一 Harness 树内可以有任意多层；子树之间不重叠是启动限制，不是数据模型限制。
- 允许同时运行多个互不重叠的 Harness；同一个或重叠子树启动时按「覆盖/被覆盖」处理，不需要 IPC。
- 读：任何已启动 Agent 都可读文件系统任意位置；写：只能向下写，且在遇到另一个 Agent 目录时停止。
- 工作区状态不使用文件锁；不做跨进程原子性保证；登录凭据等真正全局的状态集中存放在用户配置目录。
- Harness 级偏好（UI、Provider、Provider 路由、账号）不按 Agent 存；任务、记忆、轨迹、进程按 Agent 存。

## 2. 非目标

- 不做多个 Harness 同时操作同一子树的实时协作；重叠时用接管解决。
- 不做跨 Harness 的共享统计、共享任务库、共享端口注册表。
- 不恢复应用层沙箱；process 的外部写入边界仍是「约定 + 工具层检查」。
- 不为磁盘上尚未加载的 Agent 做完整权限系统；写入边界以当前 Harness 已加载的 Agent 为准，遇到带 `.praxis2/children.json` 的目录也停止。
- 不做兼容旧版本回滚；迁移前做备份，迁移后旧布局不再读取。
- 不做 code golf，也不为未来多用户提前抽象。

## 3. 不变式

1. `trajectory.jsonl`、`memory.json`、`processes.json`、`children.json`、`work.sqlite3` 只出现在对应 Agent 的 `.praxis2/`。
2. Harness 根额外有 `.praxis2/running`；`running` 只记录 `{pid, started_at, port}`，不记录任务或 UI 状态。
3. 没有 `work-root.json`、没有根 `agents.json`、没有根共享 `work.sqlite3`。
4. Task 的 `tasks`/`commands`/`stop` 只写接收方；父级的 `tasks` 里只有 `id`、`agent`、`summary` 等引用字段，不复制状态。
5. 任务 id 在整棵树内唯一；新 id = 当前树内最大 task id + 1，重启后可从各本地 store 重新计算。
6. 任何写操作不能跨越另一个已加载 Agent 的目录；`.praxis2`、`.git` 仍不可写。
7. 读操作不受 Harness 根限制；凭据路径使用显式拒绝清单，而不是靠根限制。
8. 工作区文件没有 `fcntl`/`msvcrt` 文件锁；SQLite 的内部页锁除外。
9. 启动/停止/状态命令从当前目录向上找最近的 `.praxis2/running`，自动得到 root 与 port。
10. 同一路径启动：被已有 Harness 覆盖时打印其 URL 并退出；覆盖已有 Harness 时先停旧的，再接管。

## 4. 目标状态布局

```text
<harness-root>/
  .praxis2/
    running                 # 仅 Harness 根
    routing.json            # 账号级路由（全局，不在 Agent 内）
    project-scope.json      # 仅 --resume-project-scope 时
    review.json             # UI 审查队列（Harness 根）
  trajectory.jsonl?         # 根 Agent 自己的，在 .praxis2 下
  <agent-a>/
    .praxis2/
      trajectory.jsonl
      children.json
      memory.json
      processes.json
      work.sqlite3
      process/...
      inbox/...
  <agent-a>/<agent-b>/
    .praxis2/...
```

- 根 Agent 是 `<harness-root>`；它不再有 `work-root.json`。
- 子 Agent 的 `.praxis2/work.sqlite3` 只存自己的状态（key 固定 `/`）和自己的 outbox。
- `routing.json` 若最终确认「账号级全局」，放 `~/.local/state/praxis2/routing.json`；若确认「每个 Harness 一份」，放根 `.praxis2/routing.json`。本轮先按「账号级全局」实现，路径可通过 `PRAXIS2_ROUTING_STATE` 覆盖。
- `quota.json` 不再作为长期状态；配额每次从实时来源读，读不到就无窗口。

## 5. 迁移数据（/mnt/d/vibe）

盘点结果（只读扫描）：

- 289 个 `.praxis2`；287 个 `trajectory.jsonl`，合计约 3.8 GB。
- 280 个 `work-root.json`；1 个 `work.sqlite3`（根），1 个 legacy `work.json`。
- 14 个 `agents.json`；287 个空 `harness.lock`。
- 根 `work.sqlite3`：402 个 state；迁移时有 24 个非空 state。
- `/iba.py/review-blind` 有 2 个 task（3993、3997），该目录已不存在，迁入 `.praxis2/orphans.json`。
- 其余空 state 不建库；迁移后每个非空 Agent 的本地库各 1 条 `/` state。
- 绝大多数 `work-root.json` 指向 `..`，嵌套的指向 `../../..`，全部回到根 `.praxis2`。

迁移规则：

1. 迁移前备份：`work.sqlite3` + `-wal`、根 `work.json`、根 `agents.json`、所有 `work-root.json`、根 `children.json`、`routing.json`、`project-scope.json`；轨迹不复制。
2. 对每个有非空 state 的 Agent：把该 state 写到 `<agent>/.praxis2/work.sqlite3`，key 为 `/`，并写 `sequence = max(task id, 0)`。
3. 空 state 不创建 DB。
4. 9 个只有 `retired` 的孤儿：写入 `<harness-root>/.praxis2/orphans.json`（人工证据），不重建目录。
5. `/iba.py/review-blind` 的 2 个 task：同样写入 `orphans.json`，保留原始 id / issuer / 文本 / 状态。
6. 所有 `work-root.json` 删除；所有旧 `harness.lock` 删除；`agents.json` 在确认新拓扑能重建后删除。
7. 根 `work.sqlite3` 迁移成功后改名为 `work.sqlite3.pre-local`，保留但不再读取；`work.json` 同理。
8. 每个 Agent 的 `children.json` 保留；父级引用关系以它为准。
9. 迁移脚本先 `--dry-run` 输出清单，再 `--apply`；apply 前后做校验和。
10. 回滚：停止所有 Harness，恢复备份，删除新建的每 Agent `work.sqlite3`。

## 6. 实施阶段

> 下列复选框是初始执行清单；实际完成范围与保留项以第 10 节为准，未勾选项不再代表待办。

### 阶段 0：基线与备份

- [x] 记录当前 `git status` / `git diff --stat`。
- [x] 全量测试基线：411 tests OK。
- [ ] 生成 `/mnt/d/vibe` 迁移备份清单与校验和。
- [ ] 记录当前 running 进程与端口。

### 阶段 1：Task/outbox 本地化（最高优先）

- [ ] `Work` 改为多 store facade：为每个已加载 Agent 打开 `<agent>/.praxis2` 的 `WorkStore`；`states` 仍以 Agent path 为 key，但每个 state 只写自己的 store。
- [ ] `save(paths)` 按 state 所属 Agent 分组写；outbox 按 `event["path"]` 分组写；target 不存在时回落到父 Agent（最终是根）。
- [ ] `sequence` 取所有本地 store 与 task id 的最大值；删除根共享 `sequence` 依赖。
- [ ] 删除 `Work.anchor`、`work-root.json`、`mount_record`、`from_journal`/`to_journal` 的相对路径映射。
- [ ] `Work.close()` 关闭所有 store；`Harness.close()` 调用它。
- [ ] 删除 `runtime.save_agents` 的 `agents.json` 写入与 `work.mount_record` 调用。
- [ ] 迁移脚本 `praxis2/migrate_work.py`：`--dry-run` / `--apply`，处理 `/mnt/d/vibe` 与任意根。
- [ ] 测试：单 Agent、父子两层、兄弟 Agent 的 tasks 各自落库；父级只留引用；重启恢复；迁移 dry-run/apply 幂等。

### 阶段 2：读写边界

- [ ] `check_path` 读作用域保持文件系统根；加显式凭据拒绝清单（见 §7）。
- [ ] 写循环：遇到任意已加载后代 Agent 停止；遇到 `<dir>/.praxis2/children.json` 也停止（磁盘注册）。
- [ ] `resolve_agent_path` 允许绝对路径指向已加载 Agent，不再强求在 root 内；`directory_key` 对树外路径返回绝对 POSIX 路径。
- [ ] `server.py` 的 `relative_to(root)` 改为绝对路径 fallback。
- [ ] `tree` 对不可读条目跳过并报告；`grep` 对不可读子树跳过；symlink loop 转 `ToolError`；跨盘 `relpath` 转绝对路径。
- [ ] `read` 外部 missing 统一 `ToolError`。
- [ ] 外部 git：默认拒绝，或至少清除 `core.fsmonitor` / `GIT_CONFIG_*`；在帮助文本说明。
- [ ] 测试：凭据拒绝、深层 Agent 阻挡、外部读、外部 git 拒绝、tree/grep 不可读、跨盘。

### 阶段 3：账号/路由/配额

- [ ] `routing.json` 移到账号级全局路径；key 不再带 Harness root hash，改用账号/项目名。
- [ ] 删除 `routing.py` 的 `threading.Lock` 与 `Router.status` 读文件锁；单进程内可变 dict 足够；多进程用「最后写入 + observed_at」。
- [x] 删除 `quota.json`、`RoutedModel.refresh_quota`、`routed_model.quota_revision`、`ark_quota_refresh.py`、`quota_import.py`。
- [ ] 配额每次从 provider/account 实时 API 读；读不到就返回无窗口，并允许一次探测。
- [ ] strict 无窗口不再死等：允许一次请求，失败后冷却。
- [ ] `settings.py` 的 `settings_path()` 不再从 `ChatGPTAuth.path` 推导；固定 `~/.config/praxis2/workbench.json` 或 `PRAXIS2_SETTINGS`。
- [ ] `save_settings` 改为读-改-写 + `write_atomic`；不做文件锁。
- [ ] 测试：routing 全局共享、重启恢复、strict 探测、quota 实时、settings 并发不丢字段。

### 阶段 4：接管与 running

- [x] `running.claim` 写 `{pid, started_at, port, created}`；启动时检查祖先/后代整棵子树。
- [x] 被已有 Harness 覆盖：打印其 URL，退出 0。
- [x] 覆盖已有 Harness：请求其 `/api/stop`，等待；超时 SIGTERM，再超时强杀；删除 stale marker；接管。
- [x] 同一进程内已有 Harness：直接打印 URL，不重复启动。
- [x] `running` 的 pid 复用风险：用进程创建时间二次校验；拿不到时只按 pid。
- [x] 测试：同根、祖先、后代、兄弟、多个后代、stale marker、pid 复用和 relation；接管后命令收养由 `test_live_process_survives_harness_restart` 覆盖。

### 阶段 5：清理与文档

- [ ] 删除 `agents.json` 兼容读取（迁移完成后）。
- [ ] 删除 `harness.lock` 相关死代码、`.gitignore` 里的旧条目。
- [ ] 修复 reviewer 指出的 P2：`save_agents` KeyError、review.json 归属、instruction 继承边界、相对路径显示、process 日志路径。
- [ ] 更新 DESIGN/COLLAB/OPERATIONS/PROVIDERS/README/INDEX（本文件为入口）。
- [ ] 删除 archive 中与本计划冲突的旧说法，或在 archive 顶部标注「历史」。
- [ ] 清理 `.tmp`、`.tmp/venv`、测试日志、临时运行目录。

## 7. 凭据与外部路径

默认拒绝读：

- `~/.ssh`、`~/.aws`、`~/.config/praxis2`、`~/.pi`、`~/.agents`、`~/.netrc`、`~/.git-credentials`、`~/.docker`、`~/.kube`、`~/.gnupg`
- `/proc/*/mem`、`/sys`、`/dev/mem`、`/dev/kmem`
- 命中时返回 `ToolError("This path is protected.")`，不进入轨迹。

外部 git：

- 只允许 `git` 在 Harness 树内运行；树外需显式 `--allow-external-git` 或直接拒绝。
- 若保留，设置 `GIT_CONFIG_GLOBAL=/dev/null`、`GIT_CONFIG_SYSTEM=/dev/null`、`-c core.fsmonitor=false`。

## 8. 验收场景

1. 单 Agent：启动、发任务、重启、任务/轨迹/记忆/进程都在原地恢复。
2. 父子：父发任务给子；`tasks` 在子 DB；父只留引用；父撤回后子状态正确；子独立启动后仍看到自己的任务。
3. 兄弟：A、B 各发任务；各自 DB；父视图能看到两个引用；没有根共享 DB。
4. 迁移：`/mnt/d/vibe` apply 后 24 个非空 Agent 本地 DB 可读；根旧 DB 改名为 `work.sqlite3.pre-local`；1 个孤儿目录的 2 个 task 写入 `orphans.json`；重复 apply 由 sentinel 拒绝。
5. 多实例：两个不重叠 root 同时启动，端口 8788/8789；子目录 `status` 自动发现；祖先冲突报错；覆盖时旧进程退出、新进程接管。
6. 读写：外部 `/etc/hosts` 可读；`~/.ssh/id_ed25519` 拒绝；写父目录被拒；写子 Agent 目录被拒；写 `.praxis2` 被拒。
7. 测试：`python -m unittest discover -s tests` 全绿；新增迁移/接管/凭据测试。

## 9. 风险与决策

- 任务 id：采用「树内最大 id + 1」，不引入中央序列文件；迁移保留原 id。
- 孤儿任务：不重建已删除目录；写 `orphans.json` 归档，父级可见。
- 覆盖/接管：先 graceful stop，再强制；不杀命令进程组，命令由新 Harness 收养。
- routing 全局：若最终改为 per-Harness，只改路径与 key，不动调用方。
- 读放开：默认拒绝清单先覆盖常见凭据；用户可通过 `PRAXIS2_READ_ALLOW` 显式放行。
- 旧 `agents.json`：迁移完成后只读一次用于建树，之后不写；不长期双写。

## 10. 进度表

| 阶段 | 状态 | 证据 |
| --- | --- | --- |
| 0 基线 | 完成 | 迁移前 411 tests OK；备份位于 `/mnt/d/vibe/.praxis2/work-backup-20261202T042853Z` |
| 1 Task 本地化 | 完成 | 每 Agent `work.sqlite3`；父级只存 delegation 引用；`/mnt/d/vibe` 已 apply |
| 2 读写边界 | 完成 | 可读 Harness root 外；凭据拒绝清单；写入遇已加载 Agent 即停止 |
| 3 路由/配额 | 保留现状 | `routing.json` 仍为工作区级；本轮未改账号级路由 |
| 4 接管 | 完成 | `running.relation`/`stop`；同根退出、覆盖者停旧实例后接管；`tests/test_running.py` |
| 5 清理/文档 | 完成 | ruff/pyright 清零；README、DESIGN、OPERATIONS、COLLABORATION、INDEX 已同步 |
