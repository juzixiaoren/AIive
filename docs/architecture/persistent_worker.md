# 持久任务 Agent

前台对话与持久任务共享模型调用、工具定义、能力发现和经验检索。前台按 Turn 流式输出。需要后台执行、审批或外部唤醒的工作可以创建 Task。

```text
TurnExecutionService → ContextAssembler → AgentGraph → 流式输出或确认
TaskRepository → Outbox → PersistentTaskRuntime
  → 先执行已就绪的 Action → 对齐调用与回执 → 接收补充指令
  → ContextEngine → 模型决策 → 校验并保存本批调用
  → 执行、等待外部事件或提交结果
```

用户可以在主动汇报（runtime_event）期间提交下一条消息。请求在连接内最多等待 35 秒，汇报释放会话后重新检查线程、请求 ID 和占用状态，取得租约才写入消息。超时返回忙，客户端恢复输入。其他用户对话和后台目标决策占用时仍立即返回忙。

主对话的执行图由 `agent_graph.py` 构建。Worker 以数据库里的 Task、Run 和 Action 为准。每次唤醒优先处理待执行操作，工具回执齐全后才再次调用模型。达到单次运行的轮次上限时保存检查点，下一次运行接着处理剩余操作。

`agent_core.py` 统一模型调用、能力发现和经验检索。Worker 在请求模型前保存本轮工具契约，在模型返回后重新获取目录。同一批搜索、描述和参数校验共用这份目录和任务授权视图。实际派发时再次核对工具定义和权限。

初次绑定按任务已有资源选择。子任务创建后才提供管理工具，选用 Skill 后才提供卸载工具，有可分页输入才提供 task_read_input。只读任务默认不预载写操作和通用 Shell。显式指定工具范围的委派沿用该清单。读文件优先提供 read_file，read_text_file 仍可按 ID 加载。搜索、显式加载与直接调用共用同一份已加载清单，容量计算为后续控制工具预留位置。绑定决定模型能看到哪些定义，实际权限由执行策略决定。

通用说明包含工具选择、验证和资源约束。进入源码开发时在历史后附加开发与发布说明。主对话调用 `delegate_task` 时须明确选择交接范围。本条用户原话和附件足以独立完成任务时传 `standalone=true`，只预载当前请求和本条附件，早先材料仍可按需查找。续做、澄清、引用旧材料或拿不准时传 `false`，保留近期对话。已有任务和省略该参数的旧版程序调用继续按原规则执行。已读内容继续按原规则保存，达到上下文预算时才压缩历史。

模型用量按请求累计，峰值取单次最大输入。摘要请求计入任务和当前运行。运行结束或中断时保留已写入的模型名和用量。

可执行工具来自同一个发现目录，前台可以按需绑定已验证的 JSON 转换。命令和写入操作由持久任务的资源边界记录；文件与 Shell 直接使用真实服务器环境。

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

- `task_watch` 支持指定时间、真实文件路径监听、桌面节点和真实运行事件。事件可以按同线程任务 ID 和终态筛选。Watcher 保存触发结果并提交通用 Run。周期工作可由 Agent 在每次唤醒后安排下次等待。
- 每个 Run 最多执行 8 个工作周期，包含 Action 执行、工具发现、计划更新等。切片结束后保存 Checkpoint，并自动排队进入下一次 Run。Run 次数只供统计。
- `usage` 累计模型调用、Token、AgentAction、控制调用和控制拒绝，供任务详情和工作中心读取。校验拒绝也有回执，恢复时读取历史回执不会增加计数。
- 决策请求按稳定任务说明、原始任务、增量历史、技能与当前状态组装。原始任务独立于滚动摘要。摘要保留最近一次已覆盖补充的回读入口，恢复任务时通过事件带回上次报告。详见 [Worker 上下文与独立开发目录评估](../reviews/2026-12-30-worker-context-and-storage.md)。
- Context Engine 每轮用真实 OpenAI 载荷和工具定义估算输入容量，按 AIIVE_WORKER_COMPACTION_RATIO（默认 0.85）乘以扣除输出预留后的输入容量触发摘要，切点保留完整调用批次，未被已提交摘要覆盖的工具消息保持原文。摘要持久化在 `context_compacted` 事件中，原始事件不删除。
- Worker 决策和摘要使用同一输出预留，优先使用 AIIVE_WORKER_MAX_OUTPUT_TOKENS，未设置时继承 AIIVE_LLM_MAX_OUTPUT_TOKENS。压缩按实际序列化后的输入选择前缀，常规压缩至少保留 AIIVE_WORKER_RECENT_MESSAGES 条消息（默认 6）。短消息较多时，按压缩阈值与输入硬上限之差为近期原文留空间，同时预留固定输入和摘要输出。切点始终位于完整交互之间。硬上限下优先保留最近的完整交互。仅 DeepSeek 摘要请求关闭思考。输出截断时缩小待摘要前缀，空白、截断或未节省输入的摘要不会覆盖历史。
- 摘要参考原始委派和当前计划，记录关键工具回执的 sequence。Worker 可以用 `task_read_history(sequence=...)` 分页查看当时的工具返回内容。普通事件列表不包含内部会话，按序号也不能读取内部配置、推理或其他任务的消息。历史回执只能证明当时的状态。
- 重载时只使用最新有效摘要和覆盖范围之后的原始消息。较早摘要即使写入时间晚于本次覆盖范围，也不会再次进入对话。每轮检查待结算调用只读取最近一批决策和回应，模型决策继续读取完整的有效上下文。
- 模型返回上下文容量拒绝时归一化后强制压缩并重试一次；最终仍不可恢复时产生 `ContextCapacityError`，Runtime 以 `context_capacity_unrecoverable` 结束任务，保留 Conversation、Action、Evidence、Artifact 和最后有效摘要，用户可通过续作机制继续。
- 模型提供商的限流按恢复时间处理。会话与证据保留策略以任务终态为准。
- Worker 使用 `task_finish` 的 `summary` 直接提交最终正文，系统自动关联本任务可见证据。可以用 `artifact_refs` 选择交付产物。指定工具的成功回执由 Runtime 自动核验，其他自定义验收仍由 Worker 选择对应证据。工作中心继续分页展示报告。长篇或二进制交付可先写文件，再用 `save_task_artifact` 保存独立副本。升级前已提交的待生成报告从原有正文恢复。
- 自然语言验收条件留给 Worker 判断。显式客观条件通过 `verification_claims` 引用回执。命令退出码只能说明执行结果，不能单独证明测试内容或范围。发布、CI、晋升与回滚保留独立校验。
- 参数错误、权限拒绝和执行失败按次返回。Worker 自行决定调整方法、重试或以 `partial`、`failed` 收尾，可附 `stop_reason`。同一批次去重，用户已拒绝的相同审批请求不会重复提交。
- `AIIVE_WORKER_MAX_OUTPUT_TOKENS` 单独设置 Worker 输出上限，同时用于上下文预留和模型调用。未配置时沿用全局值。
- Broker 校验 Scope、工具定义、审批和前置条件；本机文件与网络访问由服务器环境决定。Action 批次保留冻结顺序，互不冲突的本地文件读取可并发。未知副作用由资源锁、桌面日志或人工确认对账。重启恢复根据持久状态和租约继续处理。

## 排查 Worker 实际收到的上下文

默认关闭请求归档。需要诊断时，在后端环境中设置 `AIIVE_WORKER_CONTEXT_TRACE_DIR` 为专用绝对路径，例如 Docker 的 `/app/.data/worker-context-traces`，重建后端使环境变量生效。可用 `AIIVE_WORKER_CONTEXT_TRACE_TASK_ID` 限定一个任务。未指定任务时，开启期间会记录所有 Worker 的请求。Linux 目录由后端账号持有，权限为 0700。

每次实际发送模型请求前，后端将 SDK 最终组装的 JSON 请求体保存为独立的 `worker-*.json.gz` 文件。按文件名排序可查看时间顺序。用 `gzip -dc 文件名 | jq '.request.tools[].function.name'` 查看绑定工具，用 `gzip -dc 文件名 | jq '.request.messages'` 查看各角色消息和工具回执。归档仅包含开启后的新请求，不能还原历史请求，也不能证明供应商成功接收了请求。

- `task_id` 和 `run_id` 对应任务与运行片段。`phase` 区分决策和压缩，决策的 `call` 为任务累计模型调用序号，`attempt` 区分首次请求与超限重试。
- `input_budget_used` 是计入余量的估算值。`compression_trigger` 是触发增量摘要的阈值。用 `phase=compaction` 定位摘要请求，用 `context_compacted` 的 `through_sequence` 确认成功替换的范围。`truncated`、`continuation` 只描述本次工具返回的范围。服务商实际用量以响应事件为准。
- 不保存 HTTP 请求头。归档会遮蔽私有推理正文和常见凭据，但仍可能包含用户原文、私有代码和未匹配的敏感数据。只在可信环境短时启用，勿提交或公开。每次写入时清理超过 24 小时和总计超过 256 MiB 的旧归档。遗忘任务时清理当前目录下该任务的归档。关闭诊断前清理剩余文件，停写后不会定时清理。

委派时应传入可分享的参数或来源引用。查询更早的会话资料时使用 `task_find_sources`，关键词按空白或逗号分隔，先在本会话内匹配，再按命中词数及时间分页。按 `next_offset` 续查，按消息 ID 用 `task_read_handoff_message` 读取原文。查询旧任务可用 `source_kind=task` 和任务 ID。

## 工具限制和长任务

普通委派的 read_only 表达意图。主对话委派时明确选择 `tool_access`。通常填 `"default"`，指定操作方式或材料仍保留默认工具范围。用户明确排除其他业务工具时用 `{"only":["run_shell"]}` 这样的非空清单，明确禁用全部业务工具时填 `"none"`。后两种情况下 Broker 和执行视图使用同一集合，禁止子委派。旧程序调用仍可省略此项或用空列表禁用全部业务工具。任务控制、工具搜索和状态查询仍可用。主 Agent 按 execution_scope 回执说明边界。工具限制无法约束已获授权 Shell 里的网络行为。旧 restricted 任务继续沿用原本的本机工具例外。

run_shell 前后台默认开启 Bash 的 set -eo pipefail。探测命令应显式处理预期的非零退出。需要保持普通 Bash 行为时可指定 strict=false。复合命令的退出码不能证明业务目标已经达成。Shell 首次返回受输出预算限制，完整日志可通过产物续读。已进入历史的回执不会再缩成短预览。任务上下文展示累计用量，不据此自动停止任务。

已取消的 Worker 任务保留独立的 cancelled 结果和可见操作轨迹。主动上报的运行问题在经验采集时就生成待审候选，定时反思会补查，按信号 ID 去重。候选需要用户审阅，遗忘仍按来源生效。

## 能力获取、代码修改和经验

Agent 可以用 `task_search_capabilities` 发现当前可用工具。query 接受准确 ID 或目标描述。准确 ID 命中时直接检查权限并加载，其他输入按目标搜索。经授权的网页搜索和读取可查 GitHub、官方文档、PyPI 和 npm。目录检索、安装、验证、启用的 MCP 通过现有能力服务接入。工具目录每次决策时更新，已启用版本从数据库恢复。CLI、第三方库和浏览器操作使用真实文件系统、Shell 和可用的桌面或 MCP 能力。包安装与外部调用受当前服务器环境配置与网络条件约束。

Agent 可以用 `register_json_transform` 定义一个 JMESPath 转换并提供输入、预期输出示例。通过实际执行示例的版本写入 Capability 和 CapabilityVersion。后续决策读取已提交的版本并生成原生函数定义，实际调用经 Broker 产生 Action 和 Evidence。数据库保存的定义可供新进程和后续任务发现。需运行代码的新能力可通过 MCP 或真实源码交付流程实现。

来源消息和可见附件按会话绑定。主对话在 `attachment_ids` 传本次所需的引用，由 Worker 读取原件，避免预读后复制到目标。指定引用时仅预载所选附件的元信息，即使原消息已超出近期对话窗口。未指定时沿用来源消息的附件。引用不改变工具授权。已授权的 `read_attachment` 在有明确引用时首轮可用。Worker 可分页查找消息、任务、证据和产物。`read_attachment` 支持按块号跳读、关键词检索和单次读取 1–8 块。仅当用户明确要求通读时，委派方才在 `full_read_attachment_ids` 指定附件。系统自动合并同一内容哈希下的读取范围，验收时核对完整覆盖或图片分析回执。遗忘后按来源可见性过滤。API 和定时任务沿用其输入和显式引用。

`read_file` 和 `read_text_file` 未指定范围时请求整文件。超过 8000 个解码字符时返回 `file_pagination_required`、路径、总字符数和首页参数，不返回正文。`read_file` 从 `start_line=1, limit=8000` 开始，`read_text_file` 从 `offset=0, limit=50` 开始。显式请求页面后按返回的游标续读，行内偏移也要传回。`read_file` 的二进制读取仍按字节分页。

`search_files(query=["load", "save"])` 一次查找任一字面词，按命中行去重、分页，`files` 和 `symbols` 也支持数组。需要正则时可在 Shell 使用 `rg`。按 Python 同名方法读取发生歧义时，回执提供候选限定名和行号。

同文件分散的片段可用 `read_file(path="service.py", ranges=[[1,8],[35,60]])` 一次读取。范围含两端，按源码顺序合并相邻或重叠部分。`sections` 共享同一个文件版本和字符预算。续读时在原路径上传回 `continuation`，其中包含余下范围和首行偏移。只在读完整段后才用版本号和行号替换。

`edit_file` 要求唯一匹配，包括重叠的同一文本。`apply_patch` 接受标准 Unified Diff，也可提交以 `*** Begin Patch` 和 `*** End Patch` 包裹的 Add File、Update File、Delete File。结构化补丁支持相对路径和补丁目录内的绝对路径。Update File 可连续写 `@@ class Handler:`、`@@ def run(self):` 等锚点，按顺序向后定位，再要求上下文唯一精确匹配。整批转换后交给 Git 应用。重命名请使用 Unified Diff。交付前按本次涉及的路径审查差异，单独核对未跟踪文件。

新建且不允许覆盖时传 write_file(create_only=true)。目标已存在返回 file_exists。正常写入仍支持 expected_sha256。文件读回已给出所需内容时可直接交付，状态变化或需要独立复核时再决定是否重读。

Worker 直接操作服务器进程的真实文件系统。文件、补丁和 Shell 的相对路径都从本轮 `current_state.runtime.cwd` 解析。受管部署的新普通任务按需使用数据卷中的 `task-scratch/<任务 ID>`，暂停和重启后沿用。非托管环境和已有任务保留原目录。临时交付物通过 `save_task_artifact` 保存。现有清理作业只回收已结束且超过 `AIIVE_CODING_WORKSPACE_RETENTION_DAYS`（默认 7 天）的任务临时目录，仍有后台会话的任务留待下次清理。

开发任务和普通任务进入源码后的目录规则见[自开发工作区](selfdev-github.md)。默认工作目录不限制绝对路径，实际访问权限由操作系统和容器决定。Desktop Node 是独立的远程设备能力，与本机文件执行解耦。

全局 Tool Trust 在 Action 派发意图处读取。Worker 本机文件读写、删除与 Shell 不进入人工审批；其他独立业务能力保留原有审批规则。Full Trust 免除其余 AIive 工具审批。切入时唤醒仍有效的待审批 Action，保留原审批并在派发时记录当前模式。切回 Standard 时，尚未派发的 Action 重新按规则判断。

Worker 可用 `run_selfdev_tests` 按改动文件运行关联测试。修改代码和发布分别走现有文件、Shell 和发布工具。旧版修复回执仍可读取。

前台和 Worker 可用 `report_harness_issue` 提交工具或运行时问题。即使任务成功，经验系统也会保留该信号，生成带来源的未核实改进候选。用户接受后才创建任务。报告本身不授予权限，遗忘来源后候选及其衍生内容按来源规则屏蔽。

发布工具只接收从真实源码冻结的 Git 补丁；本地验证仍在真实源码目录进行。用户请求 PR 时，已配置的 GitHub App / Publisher 复用现有服务器端认证；远端失败如实报告，不影响本地修改与测试。Supervisor 负责确认运行版本、观察健康和执行回滚。发布回执可以通过工具查询和 Watcher 等待。

长期事实由 Memory 保存。Experience 用 Outbox 捕获真实任务结果、失败行动、能力搜索和用户反馈。客观验收通过时记录 `verified_success`，主观判断保留为 Agent 报告，明确反馈保留独立信号。Main 与 Worker 自动召回有界轨迹，使用现有全文 posting 与可选 pgvector，任务族与验收结果参与排名。原始经历的可见性与 Skill 审批独立。Forget 屏蔽来源后立即阻止召回，清理阶段删除轨迹和向量，并清理各索引代际。重复证据支持的程序性经验可以生成版本化 Skill。接受能力缺口建议会创建通用任务，Agent 可以选择使用现有能力、开发转换、接入 MCP 或在已有授权下修改源码。

## 历史数据迁移

升级前应先处理仍在等待旧工具的任务。新版取消 `record_attachment_progress` 和 `run_selfdev_repair`，历史回执仍可查阅。若外部调用方或任务显式指定这些能力，需更新相应调用和验收条件。仅要求定向测试的调用可使用 `run_selfdev_tests(files=[...])`。旧任务中的 `agent_judgment` 项无需补交声明。

升级前停止旧 Worker 并备份数据库。Alembic 修订 `b76f4315e210` 导入未完成 GoalPlan 的步骤、时间和证据引用保存在 `task_state.imported_goal`。可编辑的 `task_state.plan` 始终为字符串列表。历史任务的 `budgets` 数据库列已随迁移删除；终态记录的 `task_state` 可能残留 `budget_pause`、`quota_window` 等旧 JSON 字段，仅作为历史数据保留，运行时不读取。原先暂停、待确认、待审批或等待输入的事项保留为显式确认项。迁移前的步骤 Watch 停用。显式 GoalPlan 触发规则仅保留历史，工作中心标为待迁移。旧 Goal API 拒绝新增或更改显式触发规则。Agent 从迁入计划确定所需唤醒条件，使用 task_watch 登记新的 Watch。正在运行的 Action 继续遵守原租约和未知副作用恢复规则。

原确定性任务的调用参数留在初始任务输入，已有 Action 沿原账本继续。历史 Goal API 和已结算的 GoalPlan 保留读取兼容。迁移前已入队的旧触发作业按原来源和幂等标识作为唤醒信号消费。新工作使用 Task Watch。升级后的恢复入口为 `POST /api/agent-tasks/{task_id}/resume`，接收当前版本和迁移确认项，不再接受预算参数。遗留的预算类 JSON 字段没有运行时含义，也不再提供读取兼容。升级前的执行语义可从升级前备份恢复。

修订 `c21ad63984b1` 为已运行过上一版迁移的数据库从历史 Checkpoint 恢复原始计划，并排队回填可见历史经历。历史原件无法恢复时保存显式确认项。

## 委派、澄清与收尾

- 主对话委派时，本次用户原话与任务目标一起保留。较早的可见对话作为可压缩背景。原话超过交接预算时按消息 ID 和偏移续读。系统唤醒和内部命令不进入用户发言列表。历史可见性按批次查询。
- 子任务只接收目标、预期产物、约束和显式来源引用。父任务的只读要求继续生效。父任务可用 `task_get_subagent` 按需取回报告、证据与产物，交付文件仍需显式选取。
- 有直接子任务未结束时，成功提交会转为现有的 `subagent_update` 事件等待。遇到已提出的问题直接回到父任务处理。被唤醒后父任务需要重新汇总，不会直接发送先前的草稿。失败和部分完成仍允许明确报告。子任务需要向上澄清时用 `task_ask_user`，避免双方互等完成事件。
- 设计参考 [Codex 子任务的上下文隔离](https://developers.openai.com/codex/subagents/) 和 [Claude Code 嵌套子任务的等待与结果交接](https://code.claude.com/docs/en/sub-agents)。AIive 继续使用自己的持久化任务、事件和监听，不额外复制子任务的过程日志。
