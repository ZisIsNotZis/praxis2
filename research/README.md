# 研究组件

这些是 0.1.2 的实验附件，不改变正式安装包。合成任务只供验证方法，不能用于真实业务决策。

- [frontier](frontier/README.md) 包含两道分阶段任务和独立工作区运行器。每臂上限 60,000 输出 token，每次请求上限 8,192。六臂可能合计消耗 360,000 输出 token。
- [双分支原生入口](two_slot_native/native_entry.py)提供受限目录和任务适配。模型自行选择调查内容。工作区需有 goal.md、evidence.md 与两个空子目录 slot1、slot2。只对合成数据或有权提供的材料使用。
- [接续插件](continuity/continuity_plugin.py)沿用原生参数，限定 resume，新增 --owner-requests 指向工作区外的 JSON 字符串列表。保留已有笔记，相同输入幂等，不同的已嵌入请求块会拒绝覆盖。退出码 3 时检查 JSON 中的 delivery_status，区分新增证据待复核与缺失来源。
- [结构检查](gate/gate_audit.py)用操作者的[要求清单](gate/operator_manifest.example.json)检查结构、来源与缺项。运行 --help 查看参数。模型自己的复核字段不能替代独立判断，检查通过也不能证明语义正确。

研究运行器使用可信 0.1.2 发行 wheel，放在本目录，文件名为 praxis2-0.1.2-py3-none-any.whl，SHA-256 为 1df881d049794a3561d1efc89cc0e890c61fff124425ad3fadc5038aa3d72990。运行环境需安装该发行版依赖。仅在获准使用模型后，通过运行环境提供 PRAXIS2_RESEARCH_URL 和 VIBE_PRAXIS2_BEARER。URL 指向兼容的 API 根地址，不含密钥，模型别名 default。公开版本改用环境配置和相对路径，旧实验档案使用当时的本机配置。

先看[交接说明](../HANDOFF.md)。verify 不请求模型。prepare 为新实验创建工作区，start 会触发真实模型调用。已有实验不要从头启动。resume 会重新进入未完成的阶段，运行中断可能已提交提示，必须先核对回执和原生轨迹，隔离副本后再决定如何恢复。
