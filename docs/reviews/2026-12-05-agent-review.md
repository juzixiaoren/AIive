# AIive Worker Harness 重构审查报告

| 项 | 内容 |
| --- | --- |
| 日期 | 2026-12-05 |
| 依据 | 对 `backend/aiive` 的只读审查（五路并行，关键结论逐行复核），对照 Worker Coding Agent Harness 重构说明的四个阶段 |
| 范围 | `task_runtime`、`worker`、`control`、`tools`、`tool_discovery`、`mcp`、`prompts`、`runtime`、`memory`、`experience`，以及 `shared/work` 和前端的对话发送路径 |
| 状态 | 四个阶段均已实施，分支 `refactor/worker-harness`。委派路由的两项保留见 1.11 |

本文中路径均相对项目根目录，行号为审查当日的位置，后续可能漂移。"已复核"表示已逐行读代码确认，"并行审查"表示来自并行审查结论、动手前需再确认。"重构说明"指本次下发的重构要求，数字为其章节号。

## 1. 摘要

Worker 当前的工作方式是：每轮从数据库读出 Action、Evidence、Artifact 和信号，拼成一份快照交给模型，模型返回一批"提案"，Runtime 再执行。模型从未见过自己真实的工作历史。

四个阶段按顺序解决这条链：

| 阶段 | 解决的根本问题 | 问题数 |
| --- | --- | --- |
| 一、Conversation Store 与原生 Agent Loop | Worker 没有真实对话历史；模型通过提案协议间接调用工具；Run、审批和 UNKNOWN 造成上下文断裂；任务预算体系；委派接口过复杂、多轮澄清传不到后台；任务卡死、取消残留等六项执行可靠性缺陷 | 18 |
| 二、Context Engine 与自研 Compaction | 上下文溢出靠删数据；工具输出被统一截断；Worker 不了解自身运行环境 | 5 |
| 三、Coding Tool Surface | 基础编码工具不能直接使用；工具槽位过小；文件和 Shell 工具行为不一致；无项目指引；审批范围过宽；默认没有工作区；联网、MCP 和 Shell 权限误伤 | 17 |
| 四、Subagents | Worker 无法把独立探索交给独立上下文的子 Agent | 4 |

不纳入本次重构的内容见第 8 节：主 Agent 自身的问题，以及按设计接受的空转风险。

## 2. 新旧架构的根本差异

| 维度 | 现状 | 重构后 |
| --- | --- | --- |
| 模型看到的历史 | 每轮由 Action、Evidence、Progress Draft 重建的快照，不含工具事件 | 持久化的 Conversation，包含真实的 Assistant 消息、Tool Call 和 Tool Result |
| 调用工具 | `propose_<名称>_<哈希>` 包装，参数双层嵌套，附带 summary 和 progress_draft | 原生 Tool Calling，模型直接看到真实工具定义 |
| 连续性 | Progress Draft 自述，合计最多 8000 字符 | Conversation 本身 |
| Run 的含义 | 一次决策批次，8 个工作循环是上下文边界 | 一次有界的执行和恢复切片，不构成上下文边界 |
| 上下文溢出 | 按固定顺序对快照各删一半 | Context Engine 估算 Token，提前触发摘要 |
| 历史压缩 | 确定性删除，没有摘要 | 自研 Compaction，用普通 Chat Model 生成摘要 |
| 资源上限 | 任务预算，创建者预先填写 | 删除，Agent 自行决定何时结束 |

## 3. 问题总表

| 编号 | 问题 | 级别 | 来源 | 位置 |
| --- | --- | --- | --- | --- |
| 1.1 | Worker 没有真实对话历史 | 严重 | 已复核 | 4.1 |
| 1.2 | 提案包装协议 | 严重 | 已复核 | 4.1 |
| 1.3 | 控制调用与工具提案混用 | 中等 | 已复核 | 4.1 |
| 1.4 | Tool Call 与 Action 没有关联字段 | 严重 | 已复核 | 4.1 |
| 1.5 | 审批、UNKNOWN 和 Run 切片造成上下文断裂 | 严重 | 已复核 | 4.1 |
| 1.6 | 恢复依赖重新决策 | 严重 | 重构说明 | 4.1 |
| 1.7 | 多工具调用的保存与恢复 | 中等 | 重构说明 | 4.1 |
| 1.8 | 任务预算体系 | 严重 | 已复核 | 4.1 |
| 1.9 | 旧任务没有原生对话 | 中等 | 重构说明 | 4.1 |
| 1.10 | 参数校验错误不可操作 | 轻微 | 并行审查 | 4.1 |
| 1.11 | 委派接口过复杂 | 严重 | 已复核 | 4.1 |
| 1.12 | 多轮澄清内容没有完整传给 Worker | 中等 | 已复核 | 4.1 |
| 1.13 | 任务出错后永久卡在排队中 | 严重 | 已复核 | 4.1 |
| 1.14 | 取消后 Run 残留 | 中等 | 已复核 | 4.1 |
| 1.15 | 扫描器整体事务回滚 | 中等 | 并行审查 | 4.1 |
| 1.16 | UNKNOWN 动作的锁不释放 | 中等 | 并行审查 | 4.1 |
| 1.17 | Watcher 并发唤醒丢失 | 中等 | 并行审查 | 4.1 |
| 1.18 | 无读取方的取消字段 | 轻微 | 并行审查 | 4.1 |
| 2.1 | 上下文溢出靠删除数据 | 严重 | 已复核 | 5.1 |
| 2.2 | 上下文超限后任务暂停，需人工恢复 | 中等 | 已复核 | 5.1 |
| 2.3 | 工具输出被统一截断 | 中等 | 已复核 | 5.1 |
| 2.4 | Worker 不了解自身运行环境 | 严重 | 已复核 | 5.1 |
| 2.5 | 运行时环境信息不完整 | 中等 | 并行审查 | 5.1 |
| 3.1 | 基础编码工具不能直接使用 | 严重 | 已复核 | 6.1 |
| 3.2 | 工具槽位和检索上限过小 | 中等 | 已复核 | 6.1 |
| 3.3 | 缺少文件搜索和文件列表工具 | 中等 | 并行审查 | 6.1 |
| 3.4 | 文件工具行为不一致 | 中等 | 并行审查 | 6.1 |
| 3.5 | Shell 长任务能力不足 | 中等 | 并行审查 | 6.1 |
| 3.6 | 工具定义质量差 | 中等 | 已复核 | 6.1 |
| 3.7 | 大输出管理和截断后重复执行 | 中等 | 重构说明 | 6.1 |
| 3.8 | 不加载项目指引 | 中等 | 已复核 | 6.1 |
| 3.9 | Skill 正文的加载方式 | 轻微 | 重构说明 | 6.1 |
| 3.10 | Standard 模式审批范围过宽 | 严重 | 已复核 | 6.1 |
| 3.11 | 默认没有工作区，工作区范围靠主 Agent 判断 | 严重 | 已复核 | 6.1 |
| 3.12 | 默认联网搜索被拦截 | 严重 | 已复核 | 6.1 |
| 3.13 | MCP 只读工具被误判为写操作 | 中等 | 并行审查 | 6.1 |
| 3.14 | MCP 配置 API key 后全部工具被拦截 | 中等 | 并行审查 | 6.1 |
| 3.15 | Shell 只读白名单过窄 | 中等 | 并行审查 | 6.1 |
| 3.16 | 非 Linux 上自进化任务不可用 | 中等 | 并行审查 | 6.1 |
| 3.17 | 停用能力超过 50 个后失效 | 轻微 | 并行审查 | 6.1 |
| 4.1 | 无法委派独立子任务 | 中等 | 重构说明 | 7.1 |
| 4.2 | 父任务获取子任务结果 | 中等 | 重构说明 | 7.1 |
| 4.3 | 没有父子任务关系 | 中等 | 已复核 | 7.1 |
| 4.4 | 子任务会混入顶层工作列表 | 轻微 | 重构说明 | 7.1 |

上一版报告的编号（A1 至 E20、L1 至 L7）与新位置的对应关系见[附录](#附录原编号对照)。重构说明中要求、但审查未发现对应缺陷的条目，单独列在各阶段的"说明要求"小节，不计入问题数。

## 4. 阶段一：Conversation Store 与原生 Agent Loop

> **状态：已收尾（2026-12-06）。** Worker 在执行前持久化 Assistant 消息和 Action，并通过 `tool_call_id` 保存回执。审批、对账、用户补充和 Run 切片沿用同一条对话，完成提交与待生成报告状态一起保存。旧任务首次进入新循环时生成状态摘要，原有迁移确认继续生效。
>
> 任务级预算已删除，`usage` 用于统计。委派自动带入来源会话的用户原文、对应澄清和可见附件引用。`target_node_id` 与 `capability_gap_task_id` 按 1.11 保留至系统入口可用。第 9 节记录了继续适用的设计取舍。

### 4.1 问题与解决方案

**1.1 Worker 没有真实对话历史（严重，已复核）**

位置：`backend/aiive/task_runtime/context_assembler.py:1,24,119-135`、`backend/aiive/task_runtime/agent_executor.py:367-385`

- 上下文组装器的文件头写明"从不加载 Conversation raw history 或 Tool Event"。
- 每轮决策从 Action、Evidence、Artifact 和信号重建快照，只取最近若干条。
- 成功的工具结果只以证据摘要出现，最多 1600 字符。文件内容和命令输出的细节不进入模型上下文。
- 跨轮连续性靠 Progress Draft，即模型的自我转述。

解决方案（重构说明 2.1 至 2.3，原则 1）：

- 以 `AgentTaskEvent` 作为持久化基础。它已具备 Task 内递增序列、追加式写入、内部可见性、Run 和 Action 关联、来源继承，以及按任务的 `dedupe_key` 唯一约束（`db/models.py:1892-1922`）。
- 新增 `user_message`、`assistant_message`、`tool_message`、`context_compacted`、`context_updated` 五类事件。
- 消息使用标准 LangChain 类型，用 `message_to_dict` 和 `messages_from_dict` 序列化，并带 `schema_version`。
- Assistant 消息保存 tool_calls、additional_kwargs、response_metadata、usage_metadata；Tool 消息保存 tool_call_id、返回内容、Action ID 和证据引用。
- 不新增消息表。只有确认事件表存在无法解决的存储或并发问题时才考虑，并需说明收益。

解决了什么：模型每次决策都基于同一条持续演进的对话，能看到自己读过的文件和跑过的命令的原始结果。

**1.2 提案包装协议（严重，已复核）**

位置：`backend/aiive/task_runtime/function_decisions.py:34-38,99-123`

```text
106:123:backend/aiive/task_runtime/function_decisions.py
            name = proposal_function_name(capability_id)
            ...
            properties = {"arguments": arguments, **{
                key: deepcopy(fields[key]) for key in ("effects", "summary", "progress_draft", "workspace_id")
            }}
            ...
            self._register(name, f"Propose {capability_id}: {definition.get('description', '')}. Does not execute the tool.", schema)
```

- 模型看到的是 `propose_<名称>_<12 位哈希>`，参数嵌在 `arguments` 下，还要附带 summary、progress_draft 等字段。
- 工具描述被改写为"Propose xxx. Does not execute the tool."

解决方案（重构说明 2.4）：模型直接看到真实工具定义，用标准 Tool Calling 调用。Tool Call 经 Tool Router、CapabilityBroker、ToolTrustPolicy、审批后转为 AgentAction 执行，结果写回 ToolMessage。删除 `WorkerFunctions`、`propose_*` 和 `ActionProposal` 的模型协议部分。

解决了什么：去掉一层无意义的间接，模型不必为每次调用额外撰写摘要和进度草稿。

**1.3 控制调用与工具提案混用（中等，已复核）**

位置：`backend/aiive/task_runtime/function_decisions.py:16-31,61-63`、`backend/aiive/prompts/task_runtime/worker_system.md:3,9`

- 控制调用的描述是统一模板"Task control: xxx. Produce a decision only."
- 提示词用大量规则约束提案批次：批次上限、控制调用必须单独发出、progress_draft 拼接规则。
- 完成验证被驳回时任务只是重新排队，模型得不到针对那次调用的反馈。

解决方案（重构说明 2.5）：控制能力以原生工具暴露，由 Runtime 直接处理，不生成普通 AgentAction。finish 被验证拒绝时，把拒绝原因作为该 Tool Call 的 Tool Result 返回。继续使用 `VerificationContract` 和 `verify_finish()`，是否完成由 Agent 判断。

解决了什么：模型按标准方式调用控制能力，并在被拒绝时得到明确反馈继续决策。

**1.4 Tool Call 与 Action 没有关联字段（严重，已复核）**

位置：`backend/aiive/db/models.py:1838-1889`

`AgentAction` 有 `idempotency_key` 和 `sequence`，没有 `tool_call_id`，也没有与消息的关联字段。

解决方案（重构说明 2.6）：为 `AgentAction` 增加 `tool_call_id`，建立 Task 内唯一约束。同一事务持久化 Assistant 消息和对应 Action，提交后才开始执行。不通过重新调用模型来恢复已持久化的 Tool Call。

解决了什么：模型的每次调用都能稳定追溯到执行记录，恢复时不重复生成调用。

**1.5 审批、UNKNOWN 和 Run 切片造成上下文断裂（严重，已复核）**

位置：`backend/aiive/task_runtime/runtime.py:73,429-443,868-892`

- 单 Run 8 个工作循环耗尽后开新 Run，新 Run 重新组装快照。
- 审批让任务进入 `BLOCKED_APPROVAL`，本次 Run 结束；批准后新 Run 里模型看不到当初发出该调用的上下文。
- UNKNOWN 进入对账，新 Run 同样从快照开始。

解决方案（重构说明 2.6、2.7，原则 3）：

- AgentRun 只是执行切片。Run 结束、进程退出、审批等待、服务器重启都不中断对话。
- 审批：保留 Assistant Tool Call，批准后执行，拒绝后生成明确的 Tool Result，继续原对话。
- UNKNOWN：结果确定前不向模型伪造成功或失败，对账后恢复对应 Tool Result，不重新执行。
- `MAX_RUN_WORK_CYCLES` 保留为调度公平性和检查点机制，不再作为上下文边界。

解决了什么：审批和对账成为对话中的正常停顿，恢复后模型接着原来的思路工作。

**1.6 恢复依赖重新决策（严重，重构说明）**

解决方案（重构说明 2.7）：对话是唯一的模型历史来源。已完成但未写入 ToolMessage 的 Action，从已有 Action 和 Evidence 恢复结果；已有结果不重复写入；已成功的 Action 不重复执行。需覆盖 Run 结束、进程重启、服务器重启、审批恢复、对账完成、用户补充六种时点。

**1.7 多工具调用的保存与恢复（中等，重构说明）**

解决方案（重构说明 2.6）：每个 Tool Call 独立保存状态；独立的安全只读调用复用现有有界并发；结果按 `tool_call_id` 配对，持久化顺序稳定；部分成功、部分审批、部分失败时能恢复整批。

**1.8 任务预算体系（严重，已复核）**

位置：

- `backend/aiive/task_runtime/schemas.py:70-95`（`TaskBudget`）、`backend/aiive/task_runtime/budget.py`
- `backend/aiive/task_runtime/runtime.py:163-165,182-190,544-573`（预算检查、预算暂停）
- `backend/aiive/task_runtime/agent_executor.py:388-394`（按费用上限压缩输出）
- `backend/aiive/task_runtime/watchers.py`、`backend/aiive/task_runtime/work_read_model.py`
- `backend/aiive/task_runtime/tools.py:48,104,424`（`delegate_task` 的 budgets 参数）、`backend/aiive/task_runtime/function_decisions.py`
- `backend/aiive/db/models.py:1777`（`AgentTask.budgets` 列）
- 前端：`shared/work/WorkResume.tsx`、`shared/work/types.ts`
- 测试与脚本：`tests/unit/backend/test_agent_working_state.py`、`test_agent_runtime_review.py`、`test_persistent_task_runtime.py`、`test_github_selfdev.py`、`test_coding_workspace.py`、`tests/integration/backend/test_agent_contract_recovery.py`、`scripts/smoke/smoke_persistent_worker.py`
- 文档：`docs/architecture/agent_tool_contract.md`

问题：要求任务创建者预先判断资源需求，而主 Agent 和用户都无法准确预判；预算耗尽会让任务暂停并等待人工恢复。

解决方案（重构说明第一部分第 5 节）：彻底删除 TaskBudget 及全部调用链，包括模型调用、累计 Token、Action 数量、工具失败次数、费用、截止时间、周期、默认预算配置、`budget_pause`、前后端展示、专用测试和文档。新增 Alembic 迁移删除 `AgentTask.budgets` 列，并处理旧预算暂停任务。`usage` 保留为使用量统计，不再作为终止依据。上下文窗口管理、输入 Token 估算、压缩触发判断、单次输出限制、工具超时、Worker 租约、Run 切片都保留。

解决了什么：创建者不必预判资源；预算暂停这类非终态消失；费用预留泄漏导致的误判和"预算暂停事件不发布"两项问题随之消失。

**1.9 旧任务没有原生对话（中等，重构说明）**

解决方案（重构说明 6.2）：终态任务只保留原数据。仍在运行或阻塞的任务做一次性 Bootstrap，把原始目标、当前有效状态、必要的 Action 和 Evidence 摘要转成初始上下文，并明确标记为旧任务状态摘要。READY 和 UNKNOWN 的 Action、审批状态正常延续，不重复执行已成功的 Action。Bootstrap 后只走新架构。

**1.10 参数校验错误不可操作（轻微，并行审查）**

位置：`backend/aiive/control/capability_broker.py:156-157`

参数校验失败只返回 `invalid_tool_arguments`，不说明哪个字段有问题。

解决方案（审查补充，与 1.3 的反馈方式一致）：校验错误作为对应 Tool Call 的 Tool Result 返回，带字段级说明。

**1.11 委派接口过复杂（严重，已复核，用户已决策纳入本次重构）**

位置：`backend/aiive/task_runtime/tools.py:376-426`、`backend/aiive/prompts/agent/stable_contract.md:7`、`backend/aiive/task_runtime/router.py:20`

- `delegate_task` 向主 Agent 暴露约 24 个参数。
- 系统提示要求主 Agent 设计验证契约（每条验收要求对应一项并指定证据类型）、判断目录、设备、能力和网络限制、选择初始 Skill、填写交接上下文。
- 这些是 Worker 调查后才能确定的事，主 Agent 在委派时无从判断。
- 服务端本来就会按验收条件补全验证契约（`router.py:20` 的 `cover`），不需要主 Agent 自己设计。

解决方案（用户已确定，重构说明未列出，归入本阶段）。职责链如下：

```text
用户目标、用户明确约束、交付要求
        ↓
delegate_task
        ↓
Worker 自主执行
```

原则：不一刀切地删除参数，而是区分 Agent 接口和 Runtime 内部接口。

Agent 接口，即模型可见的参数：

| 参数 | 说明 |
| --- | --- |
| `goal` | 用户目标 |
| `constraints` | 用户明确说过的约束 |
| `acceptance_criteria` | 可选，按下表处理 |
| `read_only`、`publish_pr`、`promote`、`rollback` | 交付要求，用户明确提出时才传 |

验收条件的处理规则：

| 场景 | 处理 |
| --- | --- |
| 用户明确提出验收标准 | 主 Agent 传入 |
| 用户没有提出 | 留空，不强迫主 Agent 编造 |
| Worker 调查后发现必要的验证条件 | Worker 自主决定 |
| Runtime 构造验证契约 | 自动完成，不让主 Agent 设计证据类型和验证结构 |

Runtime 内部接口，模型不可见：

| 参数 | 去向 |
| --- | --- |
| `title`、`verification_contract`、`handoff_context` | Runtime 生成，交接上下文见 1.12 |
| `allowed_roots`、`workspace_requests` | 用户在前端选择工作区后由系统传入，见 3.11 |
| `skill_id`、`skill_ids` | Worker 自行发现，见 3.9 |
| `allow_network` | 网络权限管理 |
| `allowed_hosts` | 网络访问范围 |
| `allow_secrets` | 凭据访问权限 |
| `allowed_capabilities`、`required_capabilities` | 能力授权与能力需求 |
| `env` | 执行环境配置 |
| `target_node_id` | Desktop Node 路由 |
| `capability_gap_task_id` | 自进化、能力缺口任务关联 |
| `budgets` | 已删除，见 1.8 |

关于这张表有两点必须说明：

- 后八项的"去向"是按参数语义划分的责任域，不是已核实的调用链。本报告没有给出这些参数的完整实际调用方名单。
- 这些参数不因为 Agent 不再使用就从系统里删除，它们保留在内部接口中。

`attachment_ids` 从模型可见参数中移除，流程改为：

1. Runtime 从来源会话中找到用户消息。
2. 自动继承这些消息关联的附件引用。
3. Worker 在自己的 Conversation 中获得附件及其来源。
4. Worker 自主判断哪些附件需要读取。

用户明确要求只使用某几个附件时，这种选择信息作为约束保留，不要求主 Agent 手动操作底层 ID。这与 1.12 的多轮消息自动继承一致。

同步精简 `stable_contract.md` 第 7 行的委派说明，只保留"什么情况该委派"和"写清用户意图"。

解决了什么：主 Agent 的委派职责收敛为表达用户意图。参数漏填或填错导致的失败（如 3.12 的联网拦截、3.11 的工作区缺失）从源头消失。

**动手前的前置工作：调用链盘点**

在改动 `delegate_task` 之前必须完成：

1. 搜索 `delegate_task` 的所有直接调用和间接封装。
2. 检查服务层、Goal、SelfDev、自进化流程。
3. 检查 API Schema、内部 DTO、测试和任务创建入口。
4. 逐一确认上述每个参数是否仍被调用，以及是否存在默认值依赖。
5. 将 Agent 可见 Schema 与内部服务接口分离。

盘点结果（2026-12-05，实施前完成）：

| 参数 | 实际调用方 | 实施结果 |
| --- | --- | --- |
| `title`、`verification_contract`、`handoff_context` | 仅 `DelegateTaskTool._run` → `TaskRepository.create_task`；`router.cover`、`verify_finish`、`ContextEngine.task_context` 读取 | 移出模型可见 Schema，保留内部接口 |
| `allowed_roots`、`workspace_requests` | `DelegateTaskTool._run` → `task_brief.scope` / `workspace_requests`；`WorkspaceManager.ensure`、`effective_scope`、`TaskScope` 读取；前端任务创建入口目前不传 | 移出模型可见 Schema；前端系统传入仍需 3.11 落地 |
| `skill_id`、`skill_ids` | `DelegateTaskTool._run` → `task_brief.skill_ids`；`selected_skill_ids`、`ContextEngine.skill_messages`、Experience 召回读取 | 移出模型可见 Schema，Worker 用 `task_search_skills` / `task_load_skill` |
| `allow_network`、`allowed_hosts`、`allow_secrets`、`allowed_capabilities`、`required_capabilities`、`env` | `DelegateTaskTool._run` → `task_brief.scope`；`TaskScope`、`CapabilityBroker`、执行器读取 | 移出模型可见 Schema，由服务端策略解析 |
| `target_node_id` | 没有模型之外的入口：`DelegateTaskTool._run` 是唯一写入方；`CapabilityBroker`、`ContextEngine`、`resolve_task_node` 读取 | 暂留在模型可见 Schema（多设备选择）；需在系统侧提供设备选择入口后移除 |
| `capability_gap_task_id` | 没有模型之外的入口：主 Agent 读 `get_task_status.capability_gap.source_task_id` 后经 `delegate_task` 传回；`capability_gap.py` 读取 | 暂留在模型可见 Schema（自进化修复环）；需新增系统侧触发后移除 |
| `attachment_ids` | `DelegateTaskTool._run` → `initial_input.attachment_ids` → `required_attachment_ids` → `_complete` 完整性检查 | 移出模型可见 Schema，来源附件由 Bootstrap 继承 |
| `budgets` | 旧 `CreateAgentTaskRequest`、`DelegateTaskTool`、`resume`、前端 Work 模型 | 已删除（见 1.8） |

调用链还核实到：`delegate_task` 的模型侧注册只在 `task_runtime/tools.py`；`runtime/tool_executor.py` 与 `experience/retrieval.py` 仅按名字识别该工具；`create_task` 的其他入口是 `router.py`（SelfDev）、`continuation.py`（续作）、`experience/routing.py` 和 `routes_agent_tasks.py`（REST）。上表中标注“暂留”的两项沿用已确认的兼容安排，待系统入口可用后收敛。

**1.12 多轮澄清内容没有完整传给 Worker（中等，已复核，用户已决策纳入本次重构）**

位置：`backend/aiive/task_runtime/handoff.py:87-106`、`backend/aiive/task_runtime/tools.py:65`

- 只自动带触发消息的前 2000 字。
- 此前几轮的澄清要靠主 Agent 自愿填写 `handoff_context`，或者 Worker 主动调 `task_find_sources`，每条摘要只有 400 字。
- 多轮澄清后说"就按刚才说的做"，Worker 很可能只拿到一句话目标。

解决方案（用户已确定：Main 不应只传最后一条用户消息，重构说明未列出，归入本阶段）：

- 委派时由 Runtime 自动把来源会话中的用户消息原文写入 Worker 的初始 Conversation，带消息 ID，走现有的 `persist_sources` 和 `inherit_sources`，受 Forget 可见性约束。
- 用户回复所针对的主 Agent 提问一并带上，否则"第二种可以"这类回复无法理解。
- 设可配置的长度上限。超限时保留最近的原文，更早的内容通过现有的 `task_read_history` 和 `task_find_sources` 按需读取。

解决了什么：Worker 从第一轮就能看到完整的用户要求，包括被否决的方案和澄清后的约束。

**1.13 至 1.18：随本阶段一并修复的独立缺陷（用户已确定全部纳入）**

这些缺陷位于本阶段会重写的代码路径上，不留到重构之后再做第二轮修复。原审查中有四个不同缺陷共用编号 A5，这里已拆成唯一编号，便于建立 Issue 和测试。

| 编号 | 优先级 | 问题 | 位置 | 处理 |
| --- | --- | --- | --- | --- |
| 1.13 | 高 | 任务出错后永久卡在排队中：`enqueue_run` 按幂等键查到已有 Job 就返回，不看状态，死信 Job 挡住补发；重试约 30 秒耗尽；补发每 10 秒追加一条事件但不产生新 Job | `task_runtime/repository.py:500-504,1098-1116`、`worker/handlers_agent_tasks.py:84-149` | 死信 Job 使用新幂等键重新入队；补发事件去重；重试耗尽转 `FAILED` 并通知 |
| 1.14 | 高 | 取消后 Run 残留"运行中"最长 15 分钟 | `task_runtime/runtime.py:969,978-980` | `cancel_task` 同步完成 Run 收尾；派发时遇到已取消的路径同样收尾 |
| 1.15 | 高 | 扫描器把恢复、补发、锁清理、watcher 轮询放在同一事务，一处异常整体回滚 | `worker/scheduler_daemon.py:271-295` | 恢复、补发、锁清理、Watcher 分离事务 |
| 1.16 | 中 | Worker 中途崩溃后，未知状态动作的资源锁要等用户对账才释放，且无提醒 | `task_runtime/resource_locks.py:93-100` | 超时发通知；确认执行租约已失效或动作已完成对账后再安全释放 |
| 1.17 | 高 | watcher 事件要求任务恰好处于等待用户状态，并发 `send_input` 时丢失唤醒 | `task_runtime/watchers.py:161-162` | 投递失败自动重试 |
| 1.18 | 低 | `AgentAction.cancel_requested_at` 写入后无读取方 | `task_runtime/repository.py:731-735` | 删除该字段或接入执行器 |

1.16 的约束：不能仅因超时就释放锁。原动作可能仍在执行，直接释放会造成重复写入或并发冲突。

### 4.2 说明要求（审查未发现对应缺陷）

- Provider Metadata 原样保存并传回，不同供应商的差异由统一适配层处理，不在 Runtime 里判断模型名称。
- 内部模型消息使用内部可见性，不作为工作时间线展示，隐藏推理内容不作为用户可见文本。
- 原始用户输入来源保留，消息追加有幂等机制。
- Main Agent 的 Thread Conversation 不受影响。

### 4.3 清理与测试

清理：`WorkerFunctions`、`propose_*`、仅服务 `ActionProposal` 的 Schema 和转换、将 Action 与 Evidence 摘要拼成历史的代码、`action_batch_limit` 相关逻辑。Handoff、Plan、Task State 逐项判断是否仍有独立价值。

测试：按重构说明 2.8 的 12 项，覆盖消息序列化、多 Tool Call、ID 配对、六个恢复时点、审批、UNKNOWN、Provider Metadata。另补充两项：委派后 Worker 的初始对话包含来源会话的多轮用户消息；`delegate_task` 对主 Agent 可见的参数只含用户意图类。

## 5. 阶段二：Context Engine 与自研 Compaction

> **状态：已实施（2026-12-06）。** Context Engine 统计完整模型请求，在输入容量的 85% 处先清理可续读的旧工具结果，再按完整调用批次增量摘要。摘要事件保存覆盖范围和用量，原始事件保留。遇到供应商容量拒绝时会尝试压缩后重发。系统目录、工作区和工具配置随有效运行配置更新。

### 5.1 问题与解决方案

**2.1 上下文溢出靠删除数据（严重，已复核）**

位置：`backend/aiive/task_runtime/agent_executor.py:291,367-385`

```text
367:385:backend/aiive/task_runtime/agent_executor.py
def _compact_history(snapshot: dict[str, Any]) -> bool:
    if snapshot.get("experience"):
        snapshot["experience"].pop()
        return True
    for key, minimum in (("artifacts", 0), ("evidence", 1), ("actions", 1), ("signals", 1)):
        ...
        if removable:
            removed = {item["id"] for item in removable[:max(1, len(removable) // 2)]}
```

快照放不下时，按经验、产物、证据、动作、信号的顺序，每次删掉一类的一半。没有任何摘要，被删的信息永久退出模型上下文。

解决方案（重构说明 3.1、3.4，6.1）：建立独立的 Context Engine，输入系统提示、任务目标和约束、项目指引、对话记录、最近工具结果、压缩摘要、工具定义、Skills 和运行环境，输出可直接传给模型的消息列表、Token 估算、可用输出空间和是否需要压缩。删除 `_compact_history()`。压缩只用普通 Chat Model 调用，不使用任何供应商专有的压缩接口。

解决了什么：旧历史转为摘要而不是被丢弃，早期决策和失败原因仍可追溯。

**2.2 上下文超限后任务暂停，需人工恢复（中等，已复核）**

位置：`backend/aiive/task_runtime/runtime.py:182-183`

```text
182:183:backend/aiive/task_runtime/runtime.py
                if str(error) == "worker_context_budget_exceeded":
                    return {"next_node": "end", "outcome": self._pause(task, run, str(error))}
```

解决方案（重构说明 3.3、3.6）：按真实上下文窗口减去输出预留计算可用输入容量，在接近上限前触发压缩，不等模型报超限。摘要调用失败时不删除原始历史、不伪造摘要、保留上一个有效检查点，可分块重试；仍无法构造合法上下文时返回明确的容量错误，不自动终止任务。

解决了什么：长任务不再因为上下文满而停下来等人。

**2.3 工具输出被统一截断（中等，已复核）**

位置：`backend/aiive/task_runtime/evidence.py:17`、`backend/aiive/task_runtime/context_assembler.py:24`

- 证据摘要上限 1200 字符。
- 快照中，非分页类工具的证据摘要再截到 1600 字符。

解决方案（重构说明 3.5）：Tool Result Clearing。小型结果完整保留；大型结果完整存入 Evidence 或 Artifact，ToolMessage 中返回摘要、关键片段和引用；旧的、已完成的、可重新读取的结果在后续构建上下文时替换为简短引用，并保留配对关系。清理与否取决于剩余窗口、结果重要性和是否已有完整 Artifact。

解决了什么：模型在当前决策需要时能看到足够的输出，也能按需回读完整内容。

**2.4 Worker 不了解自身运行环境（严重，已复核）**

位置：`backend/aiive/prompts/task_runtime/worker_system.md`

全文 9 行，没有说明用户不会即时响应、工具结果会被截断、单次输出有上限。

解决方案（重构说明 3.2）：在稳定前缀的 System Prompt 中写入这些事实性说明。只陈述运行环境，不规定工作流程，与重构说明原则 4 一致。工具输出回执带截断状态（见 3.7）。"每个 Run 只有 8 个工作循环"不再需要告知，因为 Run 不再是上下文边界。

**2.5 运行时环境信息不完整（中等，并行审查）**

位置：`backend/aiive/task_runtime/tools.py:81`、`backend/aiive/task_runtime/context_assembler.py:172-179`

Worker 的时区取自委派时的主 Agent 请求，未带时回退为 UTC。

解决方案（重构说明 3.1）：Context Engine 汇总必要的运行环境信息，包括操作系统、shell、工作区、时间与时区，放入稳定前缀或作为上下文更新。

### 5.2 说明要求（审查未发现对应缺陷）

- 稳定前缀与动态内容分离，工具定义确定性排序，保持 Prompt Cache 有效。
- 权限、工具定义或运行环境变化时追加 `context_updated`，用当前有效配置构建请求。
- Token 统计覆盖系统提示、项目指引、历史、工具定义、工具结果、Skills、摘要和输出预留。
- 压缩范围排除未返回结果的 Tool Call、执行中动作、待审批调用、UNKNOWN 动作和未完成批次，并保留最近一段原始对话。
- 压缩提示词覆盖 14 类信息，区分用户要求、系统事实、已验证观察、未验证推测和工具输出。
- 分块压缩，按时间顺序增量更新，原始对话永久保留。
- `context_compacted` 事件保存摘要版本、覆盖的序列范围、生成时间、模型标识和 Token 用量。

### 5.3 清理与测试

清理：`_compact_history()`、快照驱动的上下文组装、按预算压缩输出的逻辑。

测试：按重构说明 3.7 的 14 项。

## 6. 阶段三：Coding Tool Surface 与工具发现

> **状态：已实施（2026-12-06）。** 编码工具常驻，前端可随消息选择后端目录。Standard 放行任务作用域内的文件修改、单文件安全删除和普通测试构建，作用域外的文件写入走审批。后端按平台提供可配置的系统目录保护。受保护源码的候选 Shell 执行仍要求 Linux Bubblewrap。旧 `read_text_file` 入口继续供已有调用方使用。

### 6.1 问题与解决方案

**3.1 基础编码工具不能直接使用（严重，已复核）**

位置：`backend/aiive/task_runtime/tool_injection.py:11-14`

```text
11:14:backend/aiive/task_runtime/tool_injection.py
WORKER_RESIDENT_CAPABILITIES: tuple[str, ...] = (
    "read_task_evidence", "read_task_artifact", "list_task_files", "read_continuation_report",
    "read_experience_episode",
)
```

常驻工具只有 5 个证据读取类工具。`read_file`、`run_shell`、`edit_file` 等都要先调用 `task_search_capabilities` 发现后才能使用。

解决方案（重构说明 4.1）：Shell、文件读取、搜索、列表、编辑、写入、Patch、Evidence 读取、Artifact 读取成为常驻核心工具，首次决策即可使用。Shell 用于 Git、测试、构建、包管理和长进程，不作为读源码的主要方式。

**3.2 工具槽位和检索上限过小（中等，已复核）**

位置：`backend/aiive/task_runtime/tool_injection.py:16`、`backend/aiive/tool_discovery/__init__.py:3-4`

常驻上限 6，检索默认 5 条、最多 8 条。编码六件套已占满，再加载一个就挤掉最早的。

解决方案（重构说明 4.4）：重新划分 `tool_injection.py` 的职责。常驻核心工具直接暴露；按需工具通过搜索加载 Schema；Skills 只提供名称和描述；MCP 可发现、按需加载、调用走 CapabilityBroker。工具定义名称稳定、顺序稳定、描述完整，定义变化时才更新工具集合。

解决了什么：Agent 不必为基本操作反复搜索工具。

**3.3 缺少文件搜索和文件列表工具（中等，并行审查）**

解决方案（重构说明 4.2）：补齐文件搜索和文件列表。动手前先确认现有工具，避免重复。

**3.4 文件工具行为不一致（中等，并行审查）**

| 问题 | 位置 |
| --- | --- |
| `read_file` 整文件读入内存，无大小上限 | `task_runtime/workspace_files.py:48-49` |
| `read_file` 与 `read_text_file` 并存，行号基准不同（1 基和 0 基） | `tools/builtin_tools.py:219,369` |
| `read_text_file` 默认每页 1000 字符 | `tools/builtin_files.py:62` |
| `edit_file` 的 `expected_sha256` 不校验，`write_file` 强制校验 | `task_runtime/workspace_files.py:148,159` |
| 路径被拒时只返回 "Access denied" | `tools/builtin_files.py:143` |

解决方案（重构说明 4.2）：统一为按行读取、按需分页、完整读取、写入、编辑、Patch、搜索、列表，变更后返回实际结果。保留现有路径授权和 SelfDev 候选环境映射。Agent 不需要自己处理 Workspace ID。

**3.5 Shell 长任务能力不足（中等，并行审查）**

位置：`backend/aiive/tools/builtin_shell.py:51`、`backend/aiive/tools/shell_sessions.py:25,107`

后台会话受 300 秒硬上限，单次等待不超过 20 秒，长任务靠轮询消耗模型轮次。

解决方案（重构说明 4.3）：清晰定义 cwd 语义，返回 stdout、stderr、退出码、执行时间；长时间命令可持续运行，通过 Session ID 查询状态、获取新增输出、按需终止。优先复用现有 Shell Session。继续经过现有权限和审批。

**3.6 工具定义质量差（中等，已复核）**

位置：`backend/aiive/task_runtime/function_decisions.py:34-38,63`

工具名带 12 位哈希后缀，控制工具描述是统一模板，个别参数无说明（如 `echo` 的 message、`read_file` 的 encoding 和 limit）。

解决方案（重构说明 4.4）：原生工具名称、准确 Schema、完整描述，不重复注册。随 1.2 一并解决。

**3.7 大输出管理和截断后重复执行（中等，重构说明）**

解决方案（重构说明 4.6）：统一管理所有工具输出。大结果存入 Evidence 或 Artifact，并提供摘要、关键内容、完整引用、分页方式和截断状态。结果已存在 Artifact 时优先续读，不重复执行原命令。

**3.8 不加载项目指引（中等，已复核）**

后端未检索到任何 `AGENTS.md` 的加载实现。

解决方案（重构说明 4.5）：自动识别项目根目录的 `AGENTS.md`，按工作路径涉及的目录层级加载子目录指引。指引内容进入 Context Engine，不被当作系统级权限。

**3.9 Skill 正文的加载方式（轻微，重构说明）**

解决方案（重构说明 4.5）：初始只暴露名称、描述和适用范围，正文按需加载，加载后保持稳定，不每轮重新搜索。保留现有 Skill 来源和可信度机制。

**3.10 Standard 模式审批范围过宽（严重，已复核，用户已决策）**

位置：`backend/aiive/control/tool_trust.py:19-24,55,98-106`、`backend/aiive/tools/shell_policy.py:18-24`

- 默认模式为 `standard`，所有文件写入和全部非只读 shell 命令都要审批，按参数逐条进行。
- 无人值守任务在第一次写文件处停下，改多个文件就是多次审批。

解决方案（用户已确定的标准，重构说明未列出，归入本阶段）：

| 操作 | Standard 模式 | 现状 | 改动 |
| --- | --- | --- | --- |
| 读取授权工作区 | 自动允许 | 已是 | 无 |
| 创建、修改授权工作区内文件 | 自动允许 | 一律审批 | `tool_trust.py:98-99` 改为按路径判断：在任务作用域内放行，作用域外审批 |
| 执行普通测试和构建 | 自动允许 | 一律审批 | `shell_policy.py` 增加测试与构建类别，cwd 在作用域内时放行 |
| 删除大量文件 | 视风险审批 | `safe_delete` 一律审批 | 工作区内单文件删除放行；递归删除、通配删除、`git clean` 等批量删除审批 |
| 修改工作区外文件 | 审批 | 同上 | 用户显式选择工作区时生效，见 3.11 |
| 访问密钥、凭据 | 遵循专门权限规则 | `allow_secrets` 等 | 不变 |
| 外部网络写操作 | 审批 | 远程 MCP 写操作已审批 | 不变。联网读取默认放行，见 3.12 |
| 发布 PR | 审批 | `publish_task_pr` 未列入审批 | `tool_trust.py:24,94-97` 加入 |

两处按以下解读落地，如有偏差请指出："删除大量文件"拆为单文件放行、批量审批；"普通测试和构建"按命令类别判定，不按固定命令名。

解决了什么：无人值守任务可以完成读取、修改、测试的闭环，审批集中在批量删除、工作区外、凭据、外部写操作和发布。

**3.11 默认没有工作区，工作区范围靠主 Agent 判断（严重，已复核，用户已决策）**

位置：`backend/aiive/config.py:174`、`backend/aiive/task_runtime/router.py:16`、`backend/aiive/task_runtime/workspace.py:106-107`、`backend/aiive/control/task_policy.py:59-60`、`backend/aiive/task_runtime/tools.py:390-412`

- 工作区根默认为空，读文件报 `task_workspace_required`，shell 报 `shell_requires_scoped_cwd`。
- 前端发送消息时不能选择工作区，目录范围靠主 Agent 在 `delegate_task` 里传 `allowed_roots` 和 `workspace_requests`。

解决方案（用户已确定，重构说明未列出，归入本阶段）：

- 前端发送消息时可以选择工作区。选了，该工作区就是任务作用域，由系统传入。
- 没选，工作区不设限制，可读写任意路径。
- 默认把 AIive 自身项目的路径告知 Agent。现有的 `discover_project_resources` 已能发现项目资源，改为默认注入。
- `delegate_task` 的 `allowed_roots` 和 `workspace_requests` 不再暴露给主 Agent，见 1.11。

解决了什么：默认任务不再因没有工作区失败；主 Agent 少两个参数和一条判断职责。

边界规则（用户已确定）：

1. AIive 自身源码：继续采用候选隔离（`backend/aiive/control/capability_broker.py:514-520`），Agent 不直接修改运行中的代码。非 Linux 上的降级方案见 3.16。
2. 其他路径不设限。
3. 仅对关键系统路径限制。建议的默认清单是操作系统的系统目录，例如 Linux 的 `/bin`、`/sbin`、`/usr`、`/etc`、`/boot`、`/dev`、`/proc`、`/sys`，以及 Windows 的系统目录，读写都拒绝，清单可配置。
4. 凭据文件不另设文件规则。结果是 Agent 可以读到 `.env` 中的模型 Key，这是已接受的结果。3.10 表中"访问密钥、凭据遵循专门权限规则"只约束工具级的凭据访问。

**3.12 至 3.17：随本阶段一并修复的独立缺陷（用户已确定全部纳入）**

| 编号 | 优先级 | 问题 | 位置 | 处理 |
| --- | --- | --- | --- | --- |
| 3.12 | 高 | 默认联网搜索被拦截：自动放行只覆盖 MCP 和 PR 工具，不含 `web_search` 和 `fetch_web_page`，与工具描述矛盾 | `tools/builtin_tools.py:496`、`control/task_policy.py:49-54` | 默认放行 `web_search`、`fetch_web_page` 等内置只读联网工具 |
| 3.13 | 中 | MCP 副作用判定用子串匹配，只读工具被判为写操作而要审批 | `mcp/bootstrap.py:40-44` | 优先使用 `readOnlyHint`，否则采用词边界匹配 |
| 3.14 | 高 | 配置了 API key 的 MCP server，其全部工具被 `secret_access_not_in_task_scope` 拦截 | `mcp/bootstrap.py:299` | 改为工具级凭据权限判断 |
| 3.15 | 中 | 只读 shell 白名单过窄；含通配符的命令一律审批 | `tools/shell_policy.py:18-24,109`、`control/task_policy.py:81` | 扩展安全命令识别；保留 `$` 和反引号的审批保护 |
| 3.16 | 高 | 非 Linux 上自进化任务强制 shell 隔离，直接不可用 | `control/capability_broker.py:514-520`、`shell_isolation.py:13-15` | 提供跨平台隔离降级方案，否则明确禁用自修改 |
| 3.17 | 低 | 停用项超过 50 个时退化为 `unknown_capability` | `control/capability_broker.py:399-407` | 移除硬编码数量上限 |

3.12 与新工作区设计（3.11）一起落地，与 3.10 共同构成一致的工具权限体系：

- 默认允许联网搜索和网页读取。
- 外部网络写操作仍然需要审批。
- MCP 的读取和写入权限按工具区分（3.13）。
- 不因为某个 MCP server 配置了 API key，就把它的所有工具都视为需要 Secret 权限（3.14）。

### 6.2 说明要求（审查未发现对应缺陷）

- 并发安全按工具的实际安全元数据判断，不使用固定名称白名单。
- 独立只读调用有界并发，写操作走资源锁，外部副作用走审批。
- MCP 调用继续走 CapabilityBroker。

### 6.3 测试

按重构说明 4.8 的 13 项，重点确认工具层重构没有绕过审批、资源锁和 Scope。

## 7. 阶段四：Subagents

> **状态：已实施（2026-12-06）。** 父任务可发起、列出和读取独立子任务。子任务有自己的运行记录和对话，继承或收窄父任务权限。结果以结论和证据引用返回，工作中心从父任务详情进入子任务。

### 7.1 问题与解决方案

设计原则（用户已确认，子 Agent 不是固定工作流）：

- Parent 自主决定是否委派。Runtime 不自动把大型任务拆成多个子任务，也不强制所有任务先经过子 Agent 分析。
- Child 拥有独立的 Conversation，与 Parent 的对话完全隔离。
- Child 可以持续工作，不受 Parent 当前 Run 的影响。
- Parent 不必等 Child 完成才能继续其它工作。
- Child 返回的是结论和证据引用，不是完整的工具历史。
- Parent 决定如何使用结果。

以下各项均受这组原则约束。

**4.1 无法委派独立子任务（中等，重构说明）**

Worker 的所有探索都占用同一个上下文，没有把独立研究交给独立上下文的途径。

解决方案（重构说明 5.1、5.3）：提供 `spawn_subagent`。Parent 提供子任务目标、要解决的问题、预期结果和必要的上下文引用。Runtime 自动建立子任务，子 Agent 使用相同的 Agent Loop、Context Engine 和 Tool Router，权限继承或收窄，不复制 Parent 的历史。

**4.2 父任务获取子任务结果（中等，重构说明）**

解决方案（重构说明 5.4）：Parent 可查询状态、获取已完成结果、继续其它工作。返回内容包括任务目标、已确认结论、关键文件位置、已验证事实、未确定事项和证据引用，不注入子 Agent 的完整工具历史。

**4.3 没有父子任务关系（中等，已复核）**

位置：`backend/aiive/db/models.py:1753-1777`

`AgentTask` 没有 `parent_task_id` 一类字段。

解决方案（重构说明 5.2）：增加最小的 Parent/Child 关系字段（如 `parent_task_id`、`delegation_id`、子任务目标和状态），不新增 `task_type`。子 Agent 是独立的 Conversation 和 Task，通过新的 Alembic 迁移加列。

**4.4 子任务会混入顶层工作列表（轻微，重构说明）**

解决方案（重构说明 5.2）：内部子任务不作为独立的顶层工作出现，在父任务详情中查看。

### 7.2 测试

按重构说明 5.6 的 12 项。

## 8. 不纳入本次重构的问题

### 8.1 范围划分（用户已确定）

- 审批范围（3.10）、工作区默认值与边界（3.11）、委派接口（1.11）、多轮澄清传递（1.12）、Subagents 原则（7.1）均已确定。
- Worker 侧的独立缺陷全部并入对应阶段，不留到重构之后再做第二轮修复，见 1.13 至 1.18 和 3.12 至 3.17。
- 8.2 的 Main Agent 问题不纳入本次 Worker 重构。
- 第 9 节的 A1 暂时接受。
- 不借这次修复扩大到未经审查的 SelfDev、Memory、Desktop Node 等模块。

### 8.2 Main Agent 的问题

与本次 Worker 重构无关，解决方案不变。

| 编号 | 级别 | 问题 | 位置 | 解决方案 |
| --- | --- | --- | --- | --- |
| E18 | 严重 | 前台工具循环上限是隐式的，约 6 至 8 轮后抛异常，不总结且报错误导 | `runtime/agent_graph.py:1389,1504` | 显式设置上限；到顶后让模型基于已有信息作答 |
| E19 | 中等 | `temperature=0`、`max_retries=0` 写死，未传 `max_tokens` | `core/function_calling.py:29-38` | 改为配置项并下发 |
| E20 | 中等 | 中断时已输出内容不落库；断线不写取消信号；抢占失败未释放租约 | `runtime/agent_graph.py:1686`、`runtime/turn_execution.py:464-467,667-706` | 持久化部分回复；宽限后写取消；`finally` 释放租约 |
| C10 | 中等 | 上下文超限后返回 413，不触发密封，会话无法自愈 | `runtime/context_assembler.py:403-407` | 超限时同步执行密封 |
| C11 | 中等 | 密封阈值只统计 `completed` 和 `interrupted_unknown` 的 Turn | `runtime/thread_state.py:116-121` | 统计所有已结束状态 |
| C12 | 中等 | 历史工具结果二次截断丢失 `log_path`；落盘日志 10 小时后删除；记忆召回预算未生效 | `runtime/tool_normalizer.py:160-167`、`config.py:190`、`runtime/context_assembler.py:616` | 截断时保留引用元数据；延长保留期；使用配置值 |
| D14 | 中等 | 前台 Agent 没有操作系统、shell、当前目录等环境信息 | `prompts/agent/stable_contract.md` | Runtime Settings 注入环境信息 |
| D16 | 轻微 | 默认语言偏好永不注入 | `memory/memory_read_model.py:96-101` | `RuntimeIdentity` 增加语言字段 |
| D17 | 中等 | 前台内部入口时区回退 UTC；经验召回不带时间；请求不带客户端类型 | `api/routes_chat.py:97-106,151`、`experience/retrieval.py:30-34` | 时区持久化为账户设置；召回带时间；请求携带客户端类型 |
| L7 | 轻微 | 每次构建注册表都全表同步候选 | `desktop/registry_overlay.py:69-71` | 改为按变更同步 |

## 9. 设计取舍：重构后仍保留、按重构说明不处理

**A1 模型空转循环无法被发现。** 不设预算和 Run 上限是刻意设计，重构说明原则 4 明确不增加无进展检测器、默认调用次数限制和默认运行时长限制。重构后的变化是：模型能看到自己完整的真实历史，"忘记已经试过"造成的重复会减少，但模型自身的循环仍然只能靠用户察觉。这是按设计接受的风险，不在本次处理范围内。

## 10. 动手前的前置工作与剩余细节

范围划分已全部确定，见 8.1。动手之前还有两件事：

1. **调用链盘点**：已于阶段一实施前完成并回填 1.11。
2. **关键系统路径清单**：已在阶段三实施。后端按操作系统提供默认保护清单，并允许在部署时配置，见 3.11。

## 11. 未覆盖范围

本次审查以 Agent 执行链路为主，以下模块只做了定位级阅读，未做深入审查：`selfdev`、`supervisor` 的发布与晋升流程、`memory` 的写入与冲突合并、`knowledge` 的导入与索引、`desktop` 的 Node Host 协议细节、`apps/android`，以及前端除对话发送路径以外的页面。重构说明中 Skills、MCP、并发安全、Provider Metadata 的部分要求，审查也未发现对应的现有缺陷，动手时需以实现为准核对现状。

## 附录：原编号对照

| 原编号 | 原问题 | 现位置 |
| --- | --- | --- |
| A1 | 空转循环无法被发现 | 第 9 节 |
| A2 | 出错后任务永久卡在排队中 | 1.13 |
| A3 | 默认审批下首次写文件即停摆 | 3.10 |
| A4 | 取消后 Run 残留 | 1.14 |
| A5 | 费用预留泄漏、预算暂停事件不发布 | 随 1.8 删除预算消失 |
| A5 | 扫描器整体回滚 | 1.15 |
| A5 | 锁不释放 | 1.16 |
| A5 | 唤醒丢失 | 1.17 |
| A5 | 死字段 | 1.18 |
| B6 | 默认不允许联网搜索 | 3.12 |
| B7 | 默认没有工作区根 | 3.11 |
| B8 | 工具槽位过小 | 3.1、3.2 |
| B9 | 缺原生工具 | 3.3 |
| B9 | 文件工具问题 | 3.4 |
| B9 | Shell 会话上限 | 3.5 |
| B9 | MCP 误判 | 3.13、3.14 |
| B9 | shell 白名单过窄 | 3.15 |
| B9 | 非 Linux 隔离不可用 | 3.16 |
| C10、C11 | Main Agent 密封问题 | 8.2 |
| C12 | 截断丢引用、日志过期、召回预算 | 8.2 |
| D13 | Worker 不了解运行环境 | 2.4 |
| D14 | 前台无环境信息 | 8.2 |
| D15 | 多轮澄清传不到后台 | 1.12 |
| D16 | 语言偏好不注入 | 8.2 |
| D17 | 时区、经验时间、客户端类型 | 2.5（Worker 部分）、8.2（Main 部分） |
| D18 | 委派参数过多 | 1.11、1.8（预算）、3.11（目录） |
| E18 至 E20 | Main Agent 执行流 | 8.2 |
| L1 | 参数校验错误不可操作 | 1.10 |
| L2 至 L5 | 文件工具细节 | 3.4、3.6 |
| L6 | 停用项数量上限 | 3.17 |
| L7 | 注册表全表同步 | 8.2 |
