# 持久任务 Agent

普通任务、长期目标、事件或时间唤醒和代码维护共用一个持久执行入口。聊天前台负责理解请求、交接授权和呈现结果。Agent 可以直接完成简单目标，也可以创建、修订或清空工作计划。

```text
REST / delegate_task / 已接受的改进建议
  → TaskRepository.create_task → Outbox agent_task_run
  → handle_agent_task_run → PersistentTaskRuntime.run
  → TaskContextAssembler → TaskAgentExecutor.decide → 原生函数调用
      → 搜索和读取上下文 / 更新计划 / 等待 / 提问 / 提交结果
      → CapabilityBroker → Action / 审批 / 工具 / Evidence
  → 继续决策、暂停当前 Run 或记录任务结论
```

## 目标、Run 和 Action

| 对象 | 职责 |
| --- | --- |
| AgentTask | 用户目标、约束、权威工作状态和长期任务身份 |
| AgentRun | 一次唤醒后的有界执行过程，记录租约、模型、用量和结果 |
| AgentAction | 冻结的工具参数、定义指纹、授权、执行标识和回执 |
| TaskState | Agent 计划、工作笔记、草稿和 Harness 的恢复游标 |
| Checkpoint | 状态与证据的历史快照，用于审计和恢复定位 |
| TaskEvent / Evidence / Artifact | 已观察到的状态变化、执行证据与交付物 |

Task Context 读取当前 TaskState、近期可见回执、事件和所选能力定义。计划通过 `task_update_plan` 写入同一个工作状态。模型可用 `task_read_history`、`read_task_evidence`、`read_task_artifact`、技能和能力查阅工具按需补全材料。Checkpoint 快照留在持久层。Forget 来源链对历史读取、模型输入、工具使用和派生能力继续生效。

## 唤醒、预算和结果

- `task_watch` 支持指定时间、授权文件、桌面节点和真实运行事件。事件可以按同线程任务 ID 和终态筛选。Watcher 保存触发结果并提交通用 Run。周期工作可由 Agent 在每次唤醒后安排下次等待。
- Run 使用有界批次和执行时间。新任务默认使用 UTC 日配额并累计记录总用量。配额用尽时保留计划、草稿和已准备的 Action，在下一周期恢复。全程费用或绝对截止时间达到限制时保留状态，用户可以通过恢复 API 更新预算。美元限制覆盖 Worker 模型决策。设有美元上限时，直接采用 Agent 的结果摘要交付。
- `task_finish` 提交成功、部分完成或失败。Harness 核实显式验收标准、工具回执、附件游标和交付状态。验证缺项返回 Agent 继续处理。普通报告生成可从已提交的结果继续。失败或部分完成的任务可由用户按当前版本恢复。
- Broker 校验 Scope、工具定义、审批、路径和前置条件。Action 批次保留冻结顺序，互不冲突的本地文件读取可并发。未知副作用由资源锁、桌面日志或人工确认对账。重启恢复根据持久状态和租约继续处理。

## 能力获取、代码修改和经验

Agent 可以用 `task_search_capabilities` 和 `task_describe_capability` 发现当前可用工具。经授权的网页搜索和读取可查 GitHub、官方文档、PyPI 和 npm。目录检索、安装、验证、启用的 MCP 通过现有能力服务接入。工具目录每次决策时更新，已启用版本从数据库恢复。CLI、第三方库和浏览器操作使用当前工作区、Shell 和可用的桌面或 MCP 能力。包安装与外部调用受当前环境配置和授权约束。

Agent 可以用 `register_json_transform` 定义一个 JMESPath 转换并提供输入、预期输出示例。通过实际执行示例的版本写入 Capability 和 CapabilityVersion。后续决策读取已提交的版本并生成原生函数定义，实际调用经 Broker 产生 Action 和 Evidence。数据库保存的定义可供新进程和后续任务发现。需运行代码的新能力可通过 MCP 或受保护源码交付路径实现。

AIive 源码编辑使用用户授权的隔离 Git worktree。Agent 用普通文件工具修改代码，用工作区交付工具运行候选测试并记录快照 Hash。有发布或部署授权时，持同一验证 Hash 提交。Supervisor 负责确认运行版本、观察健康和执行回滚。候选测试与发布回执可以通过工具查询和 Watcher 等待。

长期事实由 Memory 保存。Experience 从真实任务结果、失败行动、能力搜索、验证证据和用户反馈中积累记录，并在后续目标中按相关性召回。重复证据支持的程序性经验可以生成版本化 Skill。接受能力缺口建议会创建通用任务，Agent 可以选择使用现有能力、开发转换、接入 MCP 或在已有授权下修改源码。

## 历史数据迁移

升级前停止旧 Worker 并备份数据库。Alembic 修订 `b76f4315e210` 导入未完成 GoalPlan 的步骤、时间和证据引用作为工作计划。活跃旧目标恢复时有新的 UTC 日配额。原先暂停、待确认、待审批或等待输入的事项保留为显式确认项。旧步骤 Watch 退役，Agent 读取迁入的计划并按实际需要登记新的 Watch。正在运行的 Action 继续遵守原租约和未知副作用恢复规则。

原确定性任务的调用参数留在初始任务输入，已有 Action 沿原账本继续。历史 Goal API 和已结算的 GoalPlan 保留读取兼容。旧触发作业按既有来源和幂等标识消费。升级后的恢复入口为 `POST /api/agent-tasks/{task_id}/resume`，接收当前版本、迁移确认项以及可选预算调整。升级前的执行语义可从升级前备份恢复。
