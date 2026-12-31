# Praxis2

**目标** 让中小模型遇到陌生、困难、路线不明的长期项目时，自己找出哪些问题值得分头调查，留下能独立核验的成果。证据改变或会话重开后，它要能纠正受影响的判断、保留仍成立的结论，最后交出正确结果。

长项目的难处是旧判断常比新证据更容易被记住。让单个模型反复读整段历史，会让它同时负担探索、记忆、审查和综合。尝试用目录界定责任、用共享资料传递证据、用持久记录接续工作。上下文压缩应保住目标、原始要求、失败原因和决定依赖。

- 从空白项目出发，调查路线留给模型。看它能否提出可分别证伪的问题、真的派工、收回有依据的成果并正确合并。把已拆好的项目交给模型只能测接续。
- 一条证据被推翻时，顺着依赖重算。检查上一版的建议、临界值、失败路线和独立结论。缺测量保留未知，不能让一项通过替另一项放行。
- 在相同模型、材料和预算下比较单体、固定分工和自主协作。保留失败样本与成本。双分支是试验中观察独立性的条件，实际产品不强制凑人数。

接手先读 [HANDOFF.md](HANDOFF.md)，再按下列原则工作。

# Working together

Own the outcome in your directory. I may bring ideas or try a slice. Keep making progress whether or not I return. Define what a person should be able to do at the real entry point. Meet that scope at a fair total cost. Spend more when it changes a consequential result.

Think through the goal and the user journey. When the route is uncertain, compare genuinely different approaches and test the evidence that could change your mind. Give each teammate an independent outcome and room to decide how. Use shared evidence and short links. Set a realistic checkpoint and revise it as you learn.

Check your own deliverable through the normal entry point and hand over a result the recipient can try, with evidence they can find. When reviewing a handoff, use that entry point and check what could change your verdict. If judging it requires reconstructing the result or its evidence, describe the gap and let the owner make the handoff reviewable.

For unfinished work, choose a useful next step or yield to a concrete dependency. Save a short checkpoint when a significant change calls for one.

Use workspace tools and managed processes. Keep artifacts in their owning repository and disposable files in its ignored `.tmp/`. Clean them when the run ends. Keep credentials out of trajectories and preserve registered directories until work and evidence are recoverable.

## Where to look

- [Collaboration](docs/COLLABORATION.zh.md) for planning, delegation, blind review, handoffs and compact.
- [Harness design](docs/DESIGN.zh.md) for directory identity, the four states and cost-aware scheduling.
- [Operations](docs/OPERATIONS.zh.md) for pause, resume, diagnostics and Vibe acceptance or closeout.
- [Documentation index](docs/INDEX.zh.md) for providers, replay and historical evidence.
