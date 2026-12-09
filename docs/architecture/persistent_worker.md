# 持久任务 Agent

前台对话、持久任务、长期目标和代码维护使用同一个认知图。对话延续单线程流式 Turn。需要后台执行、工作区隔离、审批或外部唤醒的工作可以创建 Task。

```text
TurnExecutionService → ContextAssembler → AgentGraph
TaskRepository → Outbox → PersistentTaskRuntime → TaskContextAssembler
  → compile_agent → 模型决策 → 原生工具参数校验 → 授权与工具执行
                     ↑                           ↓
                     └── 可见结果、发现的定义和相关经验 ─┘
  → 前台输出、审批、等待用户或事件、提交任务结果
```

`agent_core.py` 构建实际执行图，统一模型调用归一化、结果反馈后的重入和修复分支。Main 适配器负责 Turn、流式输出、中断和对话历史。Worker 适配器在节点边界校验租约和来源，读取已授权的 Action，再经 Capability Broker 产生真实回执。可执行工具来自同一个发现目录，前台可以按需绑定已验证的 JSON 转换。授权工作区、命令和写入操作使用持久任务的资源边界。

## Harness 与持久对象

Harness 管理上下文、资源、授权、Action、恢复与验收。Agent 按目标与反馈决定何时调用工具、等待或完成。

| 对象 | 职责 |
| --- | --- |
| AgentTask | 用户目标、约束、权威工作状态和长期任务身份 |
| AgentRun | 一次唤醒后的有界执行过程，记录租约、模型、用量和结果 |
| AgentAction | 冻结的工具参数、定义指纹、授权、执行标识和回执 |
| TaskState | Agent 计划、工作笔记、历史 `progress_draft` 兼容和 Harness 的恢复游标 |
| Checkpoint | 工作状态快照和稳定事件游标，用于审计和恢复定位 |
| TaskEvent / Evidence / Artifact | 已观察到的状态变化、执行证据与交付物 |
| Conversation / Compaction | 持久化 Assistant/Tool 消息、内部唯一 Tool Call ID、增量摘要与压缩事件 |
| ControlTools / Subagents / GoalEvents / ProjectGuidance | 原生控制调用、父子子任务、目标事件与按路径加载的项目指引 |

Task Context 读取当前 TaskState、近期可见回执、事件和所选能力定义。计划通过 `task_update_plan` 写入同一个工作状态。模型可用 `task_read_history`、`read_task_evidence`、`read_task_artifact`、技能和能力查阅工具按需补全材料。新 Checkpoint 记录状态、事件序号和待操作引用。TaskEvidence 初次经过 Checkpoint 边界时绑定版本，后续快照不再复制引用。模型从可见事件和权威 Action、Evidence、Artifact 表恢复。Forget 来源链对历史读取、模型输入、工具使用和派生能力继续生效。

## 唤醒、上下文与结果

- `task_watch` 支持指定时间、授权文件、桌面节点和真实运行事件。事件可以按同线程任务 ID 和终态筛选。Watcher 保存触发结果并提交通用 Run。周期工作可由 Agent 在每次唤醒后安排下次等待。
- 每个 Run 最多执行 8 个工作周期，包含 Action 执行、工具发现、计划更新等。切片结束后保存 Checkpoint，并自动排队进入下一次 Run。Run 次数只供统计。
- `usage` 累计模型调用、Token、AgentAction、控制调用和控制拒绝，供任务详情和工作中心读取。控制调用的校验拒绝和被拦截的重试也有回执，恢复时读取历史回执不会增加计数。
- Context Engine 每轮用真实 OpenAI 载荷和工具定义估算输入容量，在硬输入上限的 85% 处先清理旧工具结果，再按完整调用批次增量摘要。摘要持久化在 `context_compacted` 事件中，原始事件不删除。
- 模型返回上下文容量拒绝时归一化后强制压缩并重试一次；最终仍不可恢复时产生 `ContextCapacityError`，Runtime 以 `context_capacity_unrecoverable` 结束任务，保留 Conversation、Action、Evidence、Artifact 和最后有效摘要，用户可通过续作机制继续。
- 模型提供商的限流按恢复时间处理。Workspace 保留策略以任务终态为准。
- `task_finish` 提交成功、部分完成或失败。Worker 确认当前路径无法推进时可以通过 `partial` 或 `failed` 提交 `stop_reason`，并把已尝试的方法、阻塞原因和待解决事项写入报告。Harness 核实验收声明、工具回执、附件游标和交付状态。验证缺项返回 Agent 继续处理。报告生成可从已提交的结果继续，失败或部分完成的任务可由用户按当前版本恢复。
- 控制回执区分接口校验、操作结果和可观察进展。Runtime 在任务状态保留最近的确定性拒绝，按规范化参数和实际生效的 Scope、工作区及环境判断是否应拦截同一调用。环境可以重新评估的故障返回恢复指导。重复拒绝发生时先结算同批独立操作，再决定是否以 `deterministic_rejection` 结束当前执行路径。
- 同批外部写只在实际状态变化或获得新观察时算推进：工具优先用明确的 `changed` 回执表达文件写入、删除等实际操作；`run_shell` 的工作区 `changed=false` 不覆盖执行结果，Runtime 以退出码、错误、stdout/stderr 和日志产物 `content_hash` 与同参历史 Action 比较，忽略易变的产物 ID、执行 ID 和耗时；PR、晋升等按窄业务回执与同参历史比较。通用 `succeeded` 或任意 `id` / `url` 不能单独作为进展依据，重复相同结果不再掩盖确定性拒绝。
- Broker 校验 Scope、工具定义、审批、路径和前置条件。Action 批次保留冻结顺序，互不冲突的本地文件读取可并发。未知副作用由资源锁、桌面日志或人工确认对账。重启恢复根据持久状态和租约继续处理。

## 能力获取、代码修改和经验

Agent 可以用 `task_search_capabilities` 和 `task_describe_capability` 发现当前可用工具。经授权的网页搜索和读取可查 GitHub、官方文档、PyPI 和 npm。目录检索、安装、验证、启用的 MCP 通过现有能力服务接入。工具目录每次决策时更新，已启用版本从数据库恢复。CLI、第三方库和浏览器操作使用当前工作区、Shell 和可用的桌面或 MCP 能力。包安装与外部调用受当前环境配置和授权约束。

Agent 可以用 `register_json_transform` 定义一个 JMESPath 转换并提供输入、预期输出示例。通过实际执行示例的版本写入 Capability 和 CapabilityVersion。后续决策读取已提交的版本并生成原生函数定义，实际调用经 Broker 产生 Action 和 Evidence。数据库保存的定义可供新进程和后续任务发现。需运行代码的新能力可通过 MCP 或受保护源码交付路径实现。

通用委派只需目标。由用户消息触发的任务保留原消息的来源绑定，并索引可见附件。Worker 可分页查找同会话消息及任务，用现有读取工具查阅附件、证据和产物。显式要求处理的附件继续逐项验收。工具读取会记录来源，遗忘后按现有可见性规则过滤。API 和定时任务沿用其输入和显式引用。

指定工作区优先。省略目录范围的新任务可用 `AIIVE_TASK_LOCAL_ROOTS` 中配置的绝对目录（JSON 数组）。桌面目录可按节点 ID 配置在 `AIIVE_TASK_DESKTOP_ROOTS`。没有显式工作区申请或选定桌面设备时，符合条件的本地项目操作可以为已授权且具 Git 元数据的规范项目选择候选。修改受保护源码前，Worker 须根据 Task Context 或申请回执确认 `status=ready`、`protected_source=true`、`isolation=git_worktree` 和实际路径。规范源码路径和项目相对路径映射到候选。已选候选也是省略 Shell cwd 时的根。候选 Shell 需要 Linux Bubblewrap 和可用的用户、挂载、进程及网络命名空间。进程树使用只读宿主挂载，候选目录可写，共享 Git 元数据只读，临时空间独立。部署不满足条件时 Shell 返回具体资源错误。

全局 Tool Trust 在 Action 派发意图处读取。Full Trust 免除 AIive 工具审批。切入时唤醒仍有效的待审批 Action，保留原审批并在派发时记录当前模式。切回 Standard 时，尚未派发的 Action 重新按规则判断。旧 TaskBrief 保留已存储的资源范围和网络限制。新任务单独记录资源省略与显式限制。

交付工具在独立的临时副本中运行候选检查并记录快照 Hash。候选检查同样需要可用的进程隔离。用户请求 PR 时，已配置的 GitHub Publisher 使用同一验证 Hash，通用工具保留原网络范围。Supervisor 负责确认运行版本、观察健康和执行回滚。候选测试与发布回执可以通过工具查询和 Watcher 等待。

长期事实由 Memory 保存。Experience 用 Outbox 捕获真实任务结果、失败行动、能力搜索和用户反馈。客观验收通过时记录 `verified_success`，主观判断保留为 Agent 报告，明确反馈保留独立信号。Main 与 Worker 自动召回有界轨迹，使用现有全文 posting 与可选 pgvector，任务族与验收结果参与排名。原始经历的可见性与 Skill 审批独立。Forget 屏蔽来源后立即阻止召回，清理阶段删除轨迹和向量，并清理各索引代际。重复证据支持的程序性经验可以生成版本化 Skill。接受能力缺口建议会创建通用任务，Agent 可以选择使用现有能力、开发转换、接入 MCP 或在已有授权下修改源码。

## 历史数据迁移

升级前停止旧 Worker 并备份数据库。Alembic 修订 `b76f4315e210` 导入未完成 GoalPlan 的步骤、时间和证据引用保存在 `task_state.imported_goal`。可编辑的 `task_state.plan` 始终为字符串列表。历史任务的 `budgets` 数据库列已随迁移删除；终态记录的 `task_state` 可能残留 `budget_pause`、`quota_window` 等旧 JSON 字段，仅作为历史数据保留，运行时不读取。原先暂停、待确认、待审批或等待输入的事项保留为显式确认项。迁移前的步骤 Watch 停用。显式 GoalPlan 触发规则仅保留历史，工作中心标为待迁移。旧 Goal API 拒绝新增或更改显式触发规则。Agent 从迁入计划确定所需唤醒条件，使用 task_watch 登记新的 Watch。正在运行的 Action 继续遵守原租约和未知副作用恢复规则。

原确定性任务的调用参数留在初始任务输入，已有 Action 沿原账本继续。历史 Goal API 和已结算的 GoalPlan 保留读取兼容。迁移前已入队的旧触发作业按原来源和幂等标识作为唤醒信号消费。新工作使用 Task Watch。升级后的恢复入口为 `POST /api/agent-tasks/{task_id}/resume`，接收当前版本和迁移确认项，不再接受预算参数。遗留的预算类 JSON 字段没有运行时含义，也不再提供读取兼容。升级前的执行语义可从升级前备份恢复。

修订 `c21ad63984b1` 为已运行过上一版迁移的数据库从历史 Checkpoint 恢复原始计划，并排队回填可见历史经历。历史原件无法恢复时保存显式确认项。
