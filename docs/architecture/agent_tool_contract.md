# Agent Function Calling 与持久任务执行边界

Main Chat Agent 与 Persistent Task Worker 共用 LangChain Function Calling。`core/function_calling.py` 提供模型工厂、Function Schema 定义、调用归一化、参数验证、错误 ToolMessage、纠错策略和 Usage 归一化。共享组件不执行工具、不提交数据库事务、不在内部循环调用模型。

## DeepSeek Thinking 协议

`AIIVE_LLM_PROVIDER=auto` 按 API URL 的主机名识别 `api.deepseek.com`。反向代理可以设为 `deepseek`，`openai_compatible` 使用通用 ChatOpenAI。`AIIVE_LLM_DEEPSEEK_THINKING` 默认 `enabled`。

AIive 的 `AIiveChatDeepSeek` 继承 LangChain 官方 ChatDeepSeek。SDK 将非流式响应和 SSE 的推理片段读入 `AIMessage.additional_kwargs.reasoning_content`，流式片段按到达顺序合并。适配器为响应记录实际 `provider` 和 `thinking_mode`。启用 Thinking 且携带工具定义时，适配器在 Chat Completions 请求的每条历史 Assistant 消息上原样写回可用的 `reasoning_content`，也包括没有工具调用的最终答复。工具定义、选择、参数和用量仍由 LangChain 序列化或解析。

Main Agent 将每个模型工具批次的元数据写入首条 `tool_call` Event，同批调用全部写在结果之前。最终模型答复将元数据写入 `llm_response` Event。等待审批、策略拦截和已修正的校验失败保留模型协议记录。后续审批结果按原调用 ID 回填历史；审批执行和前端展示继续使用原有事实。中断时保存已确认的工具结果与对应批次元数据，重建时保留中断提示。Worker 的有界参数纠错在既有 `task_state.validation_messages` 保存修复消息和协议字段。

主对话按 AIIVE_SEGMENT_SEAL_TOKEN_THRESHOLD 和实际可用输入容量中较小的值触发分段封存，并保留轮数触发条件。摘要输出使用 AIIVE_LLM_MAX_OUTPUT_TOKENS。DeepSeek 的摘要请求关闭思考。输出被截断时请求更精简的结构化摘要，再次截断则使用抽取式回退。历史回放沿用原有工具回执和真实产物引用，无法容纳时按完整轮次取舍。

热历史先通过 Forget 可见性过滤，再按 Turn 和批次恢复 Assistant 及其工具结果，兼容升级前调用和结果交错的事件顺序。预算估算计入推理文本。推理字段仅用于 Assistant 协议回放，聊天历史、诊断接口、SSE、WebSocket、记忆抽取和压缩摘要使用公开正文或工具事实。

DeepSeek 在带工具的请求中遇到缺失推理字段的 Thinking 历史、或来源无法确认的旧 Assistant 历史时，当前 Turn 使用 `thinking.type=disabled`，响应元数据记为 `disabled_legacy_fallback`。已有 LLMCall 可确认来自其他供应商的历史，以及明确标记为关闭 Thinking 的历史可以直接回放。需要兼容的旧消息退出上下文后，新的 Turn 恢复配置的 Thinking 模式。

## 契约来源

ToolRegistry 是有效工具契约的唯一入口。显式 `input_schema`（包括 MCP/Desktop 原始定义）优先；否则从已有 Pydantic 参数模型、handler 类型注解和 parameters 元数据派生 Canonical JSON Schema。领域模型的 `model_json_schema()` 可作为嵌套字段来源，本地 `$defs` 引用随包装提升到根节点。

`delegate_task` 对主 Agent 只暴露用户意图类参数（目标、约束、验收、只读、PR/晋升/回滚）；目录、能力、网络、凭据、环境、Skill 和附件由 Runtime / Worker 侧处理，保留在内部接口。注册时保存有效契约并重新计算 `descriptor_hash`，覆盖完整 Schema、描述、安全属性、可信路径参数与执行节点。MCP 的第三方 Schema 仅提供参数校验契约。发现元数据独立生成 `discovery_hash`，用于检索文档和向量缓存。

统一 `validate_tool_params` 使用 Draft 2020-12；整数严格检查，不转换字符串，也不把 bool/float 当成整数。错误只返回路径、期望约束和实际值类型。default 是 Schema 注释，handler 与领域模型继续应用原有默认值。

## 两个适配器

Main 的 `build_langchain_tools` 从共享 `function_definition` 获取 Schema，生成 StructuredTool。模型返回的有效调用经过本地校验与策略处理后，继续由既有 ToolNode/Registry 执行。普通文本回答合法；批量参数无效时整批不执行。真实 ToolCall ID 与业务参数分离，执行结果保留 error_type、execution_status、operation_id、retryable 和 issues。

Worker 使用原生工具调用：本轮绑定控制工具、常驻能力和已加载定义（只保存 id 与定义指纹，Schema 每次按当前注册表重建）。模型直接看到原始工具 Schema，函数名就是 `capability_id`，参数就是工具参数，不再有 `propose_*` 包装层。调用是否受理由授权执行视图和 Broker 策略决定，不由模型可见性决定；越界或未知的调用返回带 `error_type` 与 `instruction` 的 Tool 消息。

Assistant 消息先与对应的 AgentAction 在同一事务落库，提交后才执行工具；每个调用的结果作为独立 Tool 消息按 `tool_call_id` 回到对话。`task_finish`、`task_ask_user`、`task_watch` 会结束当前执行，必须单独调用。

控制工具统一为 `task_*`：`task_finish`、`task_ask_user`、`task_watch`、`task_search_capabilities`，以及计划、Skill、笔记、来源查阅、Handoff 与 `spawn_subagent` / `task_get_subagent` 相关入口。控制参数由 `ControlRegistry` 用同一套 JSON Schema 校验，生成内部 `ControlDecision`，具体完成、提问、观察、发现与子任务处理仍由 Runtime 处理。

等待、工作笔记、来源查询、来源消息与历史回执的控制工具按需显示。`task_search_capabilities` 的说明列出这些工具的 ID 和用途。将准确 ID 传给 `query`，下一轮即可使用完整参数定义。加载记录跟随任务持久化，与执行器能力的搜索结果分开。旧对话直接调用控制工具时仍校验参数，参数有误时下一轮也可查看该工具的定义。查询来源会同时提供消息读取工具。已有子任务、需要跟踪 PR 或从旧计划恢复时，自动提供 `task_watch`。

普通任务在 summary 中回答自然语言要求，系统自动关联本任务可见的证据。主对话委派时用 tool_result 指定工具回执，Runtime 在完成时为它选择本任务最近一条符合要求的成功回执。没有合格回执时，反馈缺少的工具名。回执只证明调用成功，内容和质量要求仍须单独交付。

只有需要 Worker 选择证据、产物或提供判断的自定义验收项才会进入模型的 verification_contract 和 task_finish 的 verification_claims。服务端独立核验引用和验收结果。历史任务的显式证据选择继续按原规则校验。

内部 `ActionProposal` DTO 已移除。Worker 不使用 JSON mode、文本 JSON 解析或 JSON Repair，不保留旧 JSON 协议回退。模型必须支持 Function Calling；协议不合法时给出结构化纠错，耗尽后安全收敛。

## 联网工具执行与上下文

主 Agent 的 Turn 注册表使用 `QuickWebSearchTool`，安全属性继承全局 `web_search`。工具只接受查询词，用于直接回答简单时效性问题。Worker 通过 Task Scope 和 Broker 使用全局 `WebSearchTool` 与 `fetch_web_page` 完成深度调研，执行仍遵循默认网络超时和 Evidence 契约；网络访问由服务器环境决定。

两者共用腾讯元宝 SearchPro 的请求构造、响应大小限制和解析。主 Agent 的 HTTP 请求使用可取消的异步传输，从连接到读完响应共 15 秒。工具使用 18 秒整体截止时间，运行中的请求完成取消与连接清理后才返回。每个 Turn 的 `RunContext` 在请求前原子预留额度，跨推理轮次和并行工具调用最多发出两次。发出后即计入额度，适用于无命中、失败和超时。工具用独立状态报告额度耗尽，失败也通过结构化 ToolMessage 反馈。

当前 Turn 的搜索证据内联到 ToolMessage，最多三条，保留完整 URL。序列化内容最多 900 字符，命中时带 `untrusted` 和 `trust_notice`。后续模型上下文在历史预算判断前投影为 `status`、`result_count` 和 `primary_domain`，查询词随原调用参数回放。已编号 Turn、旧版无 Turn ID 的事件、中断记录和 Segment 密封桥接均使用此投影。前端展示从原始 Event 读取结果，Segment 密封判断继续基于原有历史统计。

## 校验与有界纠错

共享 `normalize_calls` 处理 LangChain tool_calls 和 invalid_tool_calls。损坏的参数字符串转为不可执行诊断，原始损坏文本不复制到错误或修复记录。缺失/重复调用 ID 归一化为可配对 ID，同时标记错误，不能进入执行。

共享 `validate_calls` 校验函数、参数和调用数量。Main 允许文本及批量调用；Worker 允许一次响应包含多个互不依赖的原生工具调用，`task_finish`、`task_ask_user`、`task_watch` 仍单独发出。Worker 的纯文本、空调用、未知函数、损坏参数和 DTO 结构错误均归一化为 AgentOutputValidationError。有效的参数错误反馈仍保留 argument_validation_error 的详细路径与约束。

修复使用原生 AIMessage + 对应 ToolMessage；无函数调用时使用结构化 HumanMessage 说明缺失调用。多调用错误为每个调用返回一个匹配 ID 的 ToolMessage，整批不执行。Worker 只保存最近一次修复交换到既有 task_state，并保留现有 Forget 派生来源边界；TaskContext 不重复注入这些消息。

纠错上限共用 `tool_argument_max_retries`（默认 2，即初次 + 两次修正）。Graph 与 Runtime 分别驱动下一次调用，持久化由宿主负责。Worker 的失败计数跨 Outbox 重试保存；任务预算体系已删除，`usage` 只记录实际用量，只有上下文容量预检、单次输出预留和网络时限约束。LangChain 模型工厂显式 `max_retries=0`，网络重试由现有宿主/Outbox 负责，不叠加隐藏 SDK 重试。

每次响应（包括最终失败的响应）记录模型与 Token Usage；网络异常无响应时不伪造 Token。纠错只针对尚未执行的调用，不自动重放已执行或结果未知的副作用。

## Runtime 与恢复

Worker 执行链：Function Calling → 共享参数校验 → 控制调用生成 `ControlDecision` / 能力调用直接落地 → Runtime 参数复核 → Broker Scope/Policy → AgentAction → Approval/READY → Dispatch → 执行前指纹/参数复核 → handler → Evidence/Checkpoint。

提案生成不等于 Action 已接受或工具已成功。Runtime 继续管理授权、Approval、资源锁、Trusted Core、Forget、Lease、Action 审计、Evidence、Checkpoint、Outbox、UNKNOWN 与 Reconciliation。纠错耗尽时，无成功 Action 的 Task FAILED，有进度的 Task PARTIAL，当前 Run FAILED。

异常回收只处理本次拥有的 current_run：Run FAILED；无待核对的 Action 时 Task QUEUED，并提交 run_failed 事件与 Checkpoint。未知副作用转 UNKNOWN/RECONCILING，不自动重放。有效 Lease 的重复投递安全去重；过期运行复用既有恢复机制。旧 Worker 不回收新 owner 的 Run。TaskContentUnavailable 继续走 Forget 安全分支。

## 上下文与发现

Worker 的工具发现只向模型提供 query。准确 ID 命中当前目录时，直接检查任务授权并加载定义。没有授权时返回权限错误。其余查询走关键词检索。Discovery Service 融合 Exact、BM25 和可用的 Dense 排名。Broker 返回目录匹配与授权标识。每次搜索只尝试自动加载排名第一的可用工具。再次搜索时，首项已经可见就复用它，后面的候选不会逐个进入上下文。查询缓存只保留检索结果。回执的 loaded 列出本次匹配中可见的定义，matched_tools 提供其余候选的 ID、简述和授权状态。deferred 只表示因容量未能加载的定义。已知 ID 时用它作为 query。同一批可发出多次加载请求。

主对话与 Worker 共用 [动态绑定规则](../../backend/aiive/runtime/tool_bindings.py)。主对话只在当前回合绑定已通过校验的 JSON 转换工具，按 capability_id 选择其他转换。加载成功后直接使用原生定义，回执提供调用名。其他类型仍走委派。Worker 只绑定执行视图内的工具。动态定义预算按 AIIVE_TOOL_BUDGET_RATIO（默认 10%）乘以可输入窗口计算，按发送的函数定义估算 token。AIIVE_LLM_MAX_TOOLS 默认为 128，含控制和常驻。普通搜索不换出已有工具。用准确 ID 加载 在必要时先换出未使用的候选，再换出最久未使用的定义，并报告 released。单个大定义可超出自动预算，不裁剪 Schema。历史名称直接调用沿用授权策略，有空间时补入清单。记录使用顺序不改变模型端声明顺序。查询历史滚动、上下文压缩与续跑均不清空清单。

Conversation 以 `AgentTaskEvent` 持久化 Assistant/Tool 消息并按内部唯一 `tool_call_id` 配对。`compaction.py` 按 AIIVE_WORKER_COMPACTION_RATIO（默认 85%）触发完整调用批次的增量摘要，未被已提交摘要覆盖的工具消息保持原文；`conversation.py` 每轮只读最新可见摘要与之后的增量。模型返回上下文容量拒绝时归一化后强制压缩并重试一次；最终无法恢复时产生 `ContextCapacityError`，Runtime 用现有完成机制以 `context_capacity_unrecoverable` 结束任务，保留 Conversation、Action、Evidence、Artifact 和最后有效摘要，用户可通过续作机制继续。

执行视图是完整 Schema 的唯一来源。TaskContext 与 Function Calling 使用同一份选择快照。System/User Prompt 传递摘要、状态和指纹，参数 Schema 通过 Function Calling 传递。`task_state.tool_discovery` 保存查询、Namespace ID、能力 ID 和执行契约指纹。恢复时以当前执行视图重建定义，范围变化、卸载和指纹变化使旧引用失效。Worker 在绑定记录中保存已加载定义的指纹。若定义在模型调用期间发生变化，Runtime 以 `descriptor_changed` 拒绝旧调用，Broker 在分派时继续复核执行指纹。

## 工具结果与源码导航

主对话和 Worker 复用[原生分页工具清单](../../backend/aiive/runtime/tool_output_guard.py)。分页内容和游标一起进入上下文。Worker 的普通回执在单次观察预算内完整保留，超限时从现有 evidence_id 续读。证据的数据库内联阈值只决定存储位置。旧 Shell 回执和 MCP 搜索也遵循同一预算。后台进程运行时使用临时文件支持按字节轮询，已结束进程从头一页读完的流无需再生成日志产物。多页日志仍可按 artifact_id 续读。

在 Python 文件中用 search_files 的 symbols 模式和 ClassName. 查询方法签名。签名从语法树生成，省略装饰器和函数体，过长时以省略号标记。按限定名调用 read_file 可取原始定义，同名重载按返回的行号读取。

## 中断与纠错

- 派发前拒绝、审批失效和前置条件变化的原因随 Action 保存。模型在配对的工具回执中看到错误类型、已知的具体条件和是否产生副作用，重启后沿用同一份回执。
- 派发时复用并行文件读取的判定条件，在现有 effects 中记录 local_read。Worker 异常或租约过期时，这类在途操作以读取失败结算，下一轮可按需重读。系统不会自动重新执行整批工具。已经进入 unknown 的操作、旧版未标记的在途操作及其他未确认副作用仍需核对。取消任务不重新入队。
- 模型返回限流或服务不可用且指定了有效的 Retry-After 时，沿用已有时间监听，到期唤醒。没有指定时间的临时错误沿用 Outbox 退避。明确的余额不足或鉴权失败等待人工恢复。工作界面按最近一次等待原因显示，避免把之前答过的问题当成本次阻塞。
