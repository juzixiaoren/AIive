# AIive 代码图谱（Code Map）

> **本文档是 AIive 项目的代码知识图谱**：按功能域描述"每块功能的核心实现代码、关键符号与模块间关联"，
> 目标是开发时先读本文档快速定位代码，避免通读无关文件。
>
> - **覆盖范围**：`backend/aiive/`（22 个包）、`frontend/src/`、`apps/`（android + desktop）、`tests/`、`scripts/`、`alembic/`
> - **路径约定**：均相对项目根（`AIive/`），如 `backend/aiive/main.py`、`frontend/src/pages/ChatPage.tsx`
> - **行号**：基于建图时的代码版本，仅供快速跳转，以实际代码为准
> - **维护规则**：见文末第 9 节。**新增/删除/移动文件、改 key 符号行号、改表结构后必须同步更新本文档**
> - 建图日期：2026-10-21；最近更新：2026-11-27（Experience-driven Self-Evolution V1，见 [经验驱动自进化](architecture/experience_self_evolution_v1.md)）；2026-11-17（Tool System V2 收尾：工具结果契约归一化与取消后 Worker 崩溃恢复；Tool System V2 类化执行与取消；提醒取消终态契约与投递竞态保护、安全描述统一、共享执行/审批 DTO、SSE 生产解析器回归）；2026-11-16 第二轮（退役旧任务分支、共享历史 DTO 与聊天错误契约、删除兼容包装）；同日第一轮（提醒投递单一入口、Main Agent 工具面单一来源、Web/Android 共享 SSE 与 WorkCenter Hook）；之前：2026-11-11（V64.1 全局上下文预算、来源感知溢出与历史 Token 密封；V63.2 WebSocket 重连历史恢复与聊天错误契约统一；V49 单用户认证、V50 目标步骤触发规则 + 主动消息、V51 工具结果回填预算、V52 后台回填统一 + Bash 流式日志、V53 通用计划事件源扩展、V54 安全边界事件注入 + 协作式主动消息、V55 决策标记全流式防泄漏、V56 收件箱溢出与决策串行化、V57 前后台 LLM 串行化 + 目标决策幂等、V58 主动提问与用户回复关联闭环、V59 待回答问题的状态一致性、V60 记忆检索 pg_search BM25、V61 知识库结构感知递归切分、V61.3 Chunker 兜底拆分正确性）

---

## 1. 全局架构图

```
┌──────────────────────────── 客户端层 ────────────────────────────┐
│ frontend/ (Web SPA)      apps/android/ (Capacitor)   apps/desktop/ (Electron)│
│ 9 个 Tab 页面             遥控聊天 + 审批放行           Web 壳 + Node Host    │
└───────┬───────────────────────┬───────────────────────────┬───────┘
        │ HTTP / SSE / WS       │                           │ WS /ws/desktop/{node_id}
        ▼                       ▼                           ▼
┌─────────────────────── FastAPI app ──────────────────────────────┐
│ backend/aiive/main.py::create_app()          ← 25 个 include_router│
│   lifespan: alembic upgrade head → MCP 恢复 → daemon → OutboxWorker│
│                                                                │
│  api/routes_*.py  (REST/WS 瘦路由：解析请求 → 调 service → 转错误契约)│
│    │                                                           │
│    ├─ /api/chat/* ──► runtime/turn_execution.py::TurnExecutionService│
│    │       ├─ context_assembler (预算装配 + 统一召回)            │
│    │       ├─ agent_graph (LangGraph: assistant→policy→validate │
│    │       │        →tools⇄assistant / confirm)                 │
│    │       │        ├─ core/llm_client.py                       │
│    │       │        ├─ tools/registry.py  (执行 + 策略门控)      │
│    │       │        └─ runtime/policy_engine.py                 │
│    │       └─ _finalize_turn: Event + LLMCall + memory / experience Outbox │
│    │                                                           │
│    ├─ /api/agent-tasks ──► task_runtime/ (PersistentTaskRuntime)│
│    ├─ /api/memories /forget ──► memory/ + worker/handlers_forget│
│    ├─ /api/knowledge ──► knowledge/ingestor.py                  │
│    ├─ /api/mcp* /capabilities ──► mcp/                          │
│    ├─ /api/selfdev ──► selfdev/                                 │
│    ├─ /api/experience ──► experience/ + six-hour discovery      │
│    ├─ /api/desktop + /ws/desktop/{id} ──► desktop/              │
│    └─ /ws/{thread_id} ──► api/ws_manager.py                     │
│                                                                │
│  worker/  Outbox 事务队列 (Postgres outbox_jobs)                │
│    ├─ scheduler_daemon.py (APScheduler 周期扫描入队 + poll)      │
│    ├─ outbox_handlers.py   (记忆提取/提醒/分段/epoch/维护/检索索引)│
│    ├─ handlers_forget.py   (遗忘 Saga 五阶段)                    │
│    ├─ handlers_retention.py / handlers_agent_tasks.py / task_worker.py│
│                                                                │
│  supervisor/  进程托管 (daemon / process_control / release_manager)│
└───────────────────────────┬────────────────────────────────────┘
                            ▼
        db/ (SQLAlchemy 73 表)  +  alembic/ (schema 唯一真相源)
        PostgreSQL 16 + pgvector
```

**核心不变量**：
- schema 唯一真相源 = Alembic 迁移；启动时 `main.py::_ensure_schema` 执行 `upgrade head`，失败阻断启动。
- 所有副作用（记忆写入/遗忘/提醒/工具外部效应）都走 `outbox_jobs` 事务队列可靠投递，不在请求线程内直接执行外部副作用。
- 记忆召回 fail-closed：已遗忘记忆不经任何检索路径复现。

---

## 2. 快速定位表（要改什么 → 去哪些文件）

> 用法：先在本表找到功能行，只读"核心文件"列；必要时再按"关联"列扩展。测试列给出对应测试文件位置。

### 2.1 聊天与 Agent 核心

| 功能 | 核心文件 | 关联文件 | 测试 |
|---|---|---|---|
| 聊天入口（同步/SSE/错误契约） | `api/routes_chat.py`（V63.2：同步 detail 与 SSE error 仅 turn_in_progress 为 202 / retryable=true，其余 TurnConflictError 为 409 / false；SSE HTTP 保持 200） | `runtime/turn_execution.py`、`api/ws_manager.py` | `tests/unit/backend/test_chat_*.py` |
| 经验采集、反馈与父子经历 | `experience/capture.py`、`experience/feedback.py` | `runtime/turn_execution.py::_finalize_turn`、`task_runtime/runtime.py::_complete`、`worker/handlers_experience.py` | `tests/flow/test_experience_end_to_end.py` |
| 经验学习与版本审阅（读取与审阅均复核来源） | `experience/reflector.py`、`experience/insights.py`、`experience/routing.py` | `worker/handlers_improvement.py`、`selfdev/improvement_discovery.py::accept`、`experience/forget.py` | `tests/flow/test_experience_end_to_end.py` |
| Main / Worker 经验注入（指定同族 Skill 优先）与搜索提示 | `experience/retrieval.py`、`skills/catalog.py::SkillService`、`tool_discovery/service.py` | 两套 `context_assembler.py`、`control/capability_broker.py` | `tests/flow/test_experience_end_to_end.py` |
| 自进化中心与效果 | `api/routes_experience.py`、`experience/history.py`（经历游标、标题和答复预览，前端交互回归见 `frontend/scripts/test-experience.mjs`）、`experience/effects.py`、`frontend/src/pages/SelfEvolutionPage.tsx` | `db/models.py`、迁移 `6d9e20b18c4a` | `tests/flow/test_experience_end_to_end.py`、`tests/unit/backend/test_schema_migrations.py` |
| 回合生命周期（抢占/租约/心跳/收尾） | `runtime/turn_execution.py` | `db/models.py::turn_records`、`runtime/event_logger.py` | `test_turn_execution*.py` |
| 唯一长期对话 / 三端互斥执行 / 远程中断（V63 闭环 / V63.2 重连恢复） | `runtime/conversation_state.py`（ConversationState 单例 + 执行状态视图）、`api/routes_conversation.py`（current/status/interrupt）、`runtime/turn_execution.py`（USER 强制唯一 Thread：`stale_thread_id` 在任何写入前拒绝；先抢锁后落库；流式 Busy 202/409 结构化 SSE；`_finalize_cancelled_turn`） | `runtime/agent_graph.py`（`TurnCancelled` + 流式/节点级 cancel_check）、`runtime/thread_lease.py`、`worker/handlers_conflict.py`（解析前后双查取消）、`worker/handlers_goal_triggers.py`（占用 busy / 释放 idle 广播）、`api/routes_chat.py`、`frontend/src/pages/ChatPage.tsx`（conversationReady / remoteTurnActive / 首个 execution_status 快照同步历史 / historyRefreshPendingRef 本地 Turn finally 延迟刷新）、`apps/android/src/App.tsx`、`apps/android/src/api/chat.ts`（ChatApiError / onStatus initialSnapshot 每次连接重置） | `tests/unit/backend/test_single_thread_conversation.py`、`test_goal_decision_serialization.py`、`tests/integration/backend/test_memory_conflict_confirmation.py` |
| Agent 图节点 / 工具循环 / 流式 | `runtime/agent_graph.py` | `tools/langchain_adapter.py`、`core/llm_client.py` | `test_agent_graph*.py` |
| 上下文组装与 token 预算 | `runtime/context_assembler.py`、`runtime/context_budget.py` | `memory/automatic_recall.py`、`runtime/thread_state.py` | `test_context_assembler*.py` |
| 主 Agent 即时联网搜索 | `task_runtime/tools.py::build_main_agent_registry`、`tools/quick_web_search.py`、`web/client.py` | `context/run_context.py` 原子限制每轮两次请求。SearchPro 请求 15 秒，工具 18 秒。模型历史仅回放状态、条数和主域名。详见 [联网工具执行与上下文](architecture/agent_tool_contract.md#联网工具执行与上下文) | `test_quick_web_search.py`、`test_main_agent_web_search.py` |
| LLM 客户端（json_mode 降级/错误归一） | `core/llm_client.py` | `config.py`（LLM 配置项） | `test_llm_client*.py` |
| DeepSeek Thinking / Function Calling | `core/deepseek_chat.py`、`core/function_calling.py` | `core/assistant_protocol.py`、`runtime/turn_execution.py`、`runtime/thread_state.py`、`runtime/context_assembler.py`、`task_runtime/agent_executor.py`、[协议说明](architecture/agent_tool_contract.md#deepseek-thinking-协议) | `test_deepseek_thinking.py` |
| 上下文压缩（segment/epoch/checkpoint） | `runtime/compaction.py`、`runtime/epoch_manager.py` | `worker/outbox_handlers.py`（`handle_segment_sealing` 等） | `test_compaction*.py`、`test_epoch*.py` |
| 注意力 / 节奏 | `runtime/attention_manager.py`、`runtime/rhythm_manager.py` | `api/routes_attention.py` | `test_attention*.py` |
| WorkingState（运行中状态） | `runtime/working_state.py` | `runtime/agent_graph.py::_tools_node` | `test_working_state*.py` |
| 主动消息写入时间线（V50） | `runtime/proactive_message.py`（`ProactiveMessageService.post`） | `runtime/epoch_manager.py::peek_next_turn_sequence`、`worker/handlers_goal_triggers.py`、`api/ws_manager.py` | `test_goal_triggers.py` |

任务上下文、目标决策和回合事件通过 `TaskReadRepository.recent_evidence` 读取最近可见证据。动作、产物和信号共用分批可见性检查，检查点与报告的 `inherit_sources` 按父对象类型与 ID 成对批量继承来源。

### 2.1.1 共享运行时与聊天展示边界（2026-11-11）

| 职责 | 唯一实现 | 消费方 / 兼容入口 |
|---|---|---|
| 稳定系统契约与身份文本 | `runtime/system_contract.py::build_stable_contract / build_runtime_identity` | `context_assembler`、`agent_graph` 与测试均直接导入；旧私有方法与别名已删除 |
| 聊天启动和重新同步 | `shared/chat/useConversationBootstrap.ts` | Web 与 Android 共用启动和重试状态。握手读取当前 Thread、历史和执行状态，完成后才开放输入与线程订阅。失败后可手动重试，联网和 Android 回到前台也会触发恢复。Web 入口回归见 `frontend/scripts/test-chat-recovery.mjs`。 |
| Web 聊天历史恢复 | `frontend/src/pages/ChatPage.tsx`、`frontend/src/features/chat/messageModel.ts` | 手动展开后，重连按当前 Turn 范围重取历史。分页 API 接受 `from_sequence` 并返回 Forget 版本，跨版本时重试。历史读取串行排队，后台读取不覆盖正在生成的回复。 |
| 工具流事件配对与回执解析 | `runtime/tool_events.py::StreamToolCallMatcher / ToolExecutionReceipt / parse_tool_execution_receipt` | `agent_graph` 消费并兼容旧导入路径；该模块不加载数据库或 LangGraph |
| 知识文档生命周期状态 | `knowledge/document_status.py` | 摄取、向量、维护、调度与 API 共用；`ingestor` 的旧常量再导出已删除 |
| 聊天消息类型 | `frontend/src/features/chat/types.ts` | 页面、存储与工具卡片共享类型 |
| 缓存恢复与限额 | `frontend/src/features/chat/messageStorage.ts::loadStored / saveStored` | `ChatPage` 负责触发持久化；存储模块负责最多 200 条、工具结果 4000 字符的缓存限制 |
| 工具状态映射、消息 ID | `frontend/src/features/chat/messageModel.ts` | 未识别状态仍为 `execution_unknown` |
| 工具结果卡片 | `frontend/src/features/chat/ToolCallCard.tsx` | 独立管理展开状态；页面负责数据与事件编排 |
| 聊天历史传输 DTO | `shared/chat/history.ts` | Web 与 Android 的 API 层直接引用；Web Message/ToolCallItem 与 Android ChatMessage/ApprovalItem 仍各自映射 |
| 线程执行 / 审批 DTO | `shared/chat/session.ts::ExecutionStatus`、`shared/chat/approval.ts::ApprovalResponse` | Web / Android API 直接 import 并沿用原路径 re-export；覆盖 Turn 与 Persistent Task 审批，可空错误在 UI 赋值时归一 |
| 聊天错误契约 | `shared/chat/errors.ts`（`ChatApiError` / `chatApiErrorFromResponse` / `chatApiErrorFromPayload`） | Web 以 `ApiError` 别名导出；Android 使用同一类；HTTP 非 2xx 与 SSE error 同一载荷 |
| 历史消息转换职责 | `ThreadState._dicts_to_token_count_messages`（事件粒度、无回填守卫）与 `ContextAssembler._dicts_to_prompt_messages`（合批 tool_calls、配对修复、输出守卫） | 两者职责不同，不合并；测试显式验证差异 |

新增回归入口：`tests/unit/backend/test_runtime_module_boundaries.py`（新进程验证共享模块不导入执行栈）；`cd frontend && npm run test:chat`（状态、缓存兼容、限额与不可用存储）。

### 2.2 工具与策略

| 功能 | 核心文件 | 关联文件 | 测试 |
|---|---|---|---|
| 工具注册表 / 安全元数据 / 三态执行入口 | `tools/registry.py` | `tools/builtin_tools.py`、`tools/tool_validation.py` | `test_tool_registry*.py` |
| Worker Tool Discovery V2 | `tool_discovery/documents.py`、`tool_discovery/index.py`、`tool_discovery/service.py`、`tool_discovery/dense.py` | `tool_discovery/builtins.py`、`mcp/bootstrap.py`、`desktop/registry_overlay.py`、`task_runtime/tool_injection.py` | `test_tool_discovery.py`、`test_worker_tool_injection.py`、`test_agent_contract_recovery.py` |
| 工具执行结果契约（唯一归一化入口） | `tools/base.py`（`ToolError` / `ToolResult` / `coerce_tool_result` / `outcome_is_unknown`：顶层 `ok=false`、`allowed=false`、`execution_unknown`、`cancelled` 四类语义，不递归扫描嵌套业务数据；`ToolError`、`ToolResult(error=…)`、`ToolResult(value={ok:false})` 同样归一化为失败；`outcome_known` 与 `side_effect_started` 独立保留） | `tools/executor.py::execute_direct`（唯一转换点；DatabaseTool **先归一化再 commit/rollback**）、`tools/operation_executor.py`（handler 业务失败整事务回滚；失败/未知在 `effect_receipt` 持久化两个标志）、`control/capability_broker.py`（未知结果保留资源锁）、`tools/langchain_adapter.py`（失败时把 details 平铺回内容）、`task_runtime/runtime.py::action_outcome`（失败事件保留两个标志）、`api/routes_approval.py`、`mcp/runtime_client.py`（MCP 请求发出后的异常为 outcome_known=False）、`tools/local_shell.py`（超时：终止已确认 → `outcome_known=True`+`side_effect_started=True`；终止未确认 → `outcome_known=False`（归一化为 UNKNOWN）；启动前失败显式 False） | `test_tool_result_contract.py`（25 例）、`test_tool_result_consumers.py`（7 例）、`test_task_action_result_contract.py`（5 例）、`test_tool_operation_execution.py`、`tests/integration/pg/test_tool_and_cancel_recovery_pg.py` |
| Desktop 派发执行阶段（发送边界 + pending 生命周期） | `desktop/protocol.py::DesktopDispatchPhase`、`desktop/connection_manager.py::DesktopDispatchError(phase)`（NOT_SUBMITTED / SUBMITTED / TERMINAL；信封校验先于登记，写 socket 失败按 SUBMITTED）；pending 的创建、协程提交、发送与等待在同一 try/finally 内，`_discard_pending` 按对象身份清理 | `tools/executor.py::desktop_dispatch_result`（Task 与聊天两条路径共用）、`tools/executor.py::DesktopAdapter` | `test_desktop_dispatch_phase.py`（16 例，真实连接管理器 + 模拟 WebSocket，含未提交不残留 pending 与同 id 重派）、`test_desktop_nodes.py` |
| 新增/修改内置工具 | `tools/base.py` 的 BaseTool / DatabaseTool 与 `builtin_*.py` 的工具类 | `builtin_tools.py` 注册定义；`executor.py` 统一生命周期 | `test_tool_registry.py`、`test_tool_execution_cancellation.py` |
| 工具参数校验（Pydantic 动态模型） | `tools/tool_validation.py` | `tools/registry.py::execute` | `test_tool_validation*.py` |
| 工具策略门控（ALLOW/BLOCK/CONFIRM） | `runtime/policy_engine.py` | `runtime/agent_graph.py::_policy_check`、`control/approval_service.py` | `test_policy*.py` |
| 审批流（人工确认） | `control/approval_service.py` | `api/routes_approval.py`、`runtime/agent_graph.py::_confirm_node` | `test_approval*.py` |
| 副作用工具 Outbox 化执行 | `tools/operation_executor.py` | `worker/scheduler_daemon.py::_poll_tool_operations` | `test_tool_operation*.py` |
| 安全删除 | `tools/safe_delete.py` | `tools/builtin_files.py::handle_safe_delete` | `test_safe_delete*.py` |
| 工具结果引用化（大结果→Artifact） | `runtime/tool_normalizer.py`、`runtime/tool_executor.py` | `storage/object_store.py`、`runtime/action_cards.py` | — |
| 工具结果回填预算 | `runtime/tool_normalizer.py`（主对话 Token 预算）、`task_runtime/tools.py::GetTaskStatusTool`（任务详情分页）、`runtime/tool_output_guard.py`（Worker Evidence 摘要） | `runtime/agent_graph.py::_tools_node`、`runtime/message_normalizer.py::tool_result_content`（聊天历史回放）、`task_runtime/evidence.py::_summary`、`runtime/tool_output_store.py`（落盘和清理） | `test_persistent_task_runtime.py`、`test_context_assembler.py`、`test_tool_output_guard.py`、`test_worker_tool_result_backfill.py` |
| 工具注入方案（分层/tool_plan/检索选型分析） | `docs/architecture/工具注入方案分析.md` | 下述注入面实证 | — |

Main Agent 通过 `runtime/turn_tool_surface.py::build_turn_tool_registry` 绑定任务元工具、附件、提醒、记忆、遗忘和 `notify_user`。有未关闭问题时追加 `answer_goal_question`。Schema 与 Token 预算同源。

持久任务 Worker 使用 **Tool Discovery V2**。所有目录先绑定统一的常驻读取能力，`task_search_capabilities` 对当前快照执行 Exact + BM25 + 可选 Dense 的 RRF 排序，返回 Namespace 与工具摘要，同时自动保存最多五个可绑定的定义引用。`task_describe_capability` 用于单独加载与刷新。`task_runtime/tool_injection.py` 从当前执行视图重建 Schema，经 `WorkerFunctions` 的 `in_scope` 检查后生成 `propose_*`。Broker 继续执行 Scope、Policy、审批、资源锁和契约指纹校验。详见 [持久任务 Worker](architecture/persistent_worker.md) 和 [工具注入方案分析](architecture/工具注入方案分析.md)。

### 2.3 记忆系统

| 功能 | 核心文件 | 关联文件 | 测试 |
|---|---|---|---|
| 主 Agent 记忆读写与状态查询 | `task_runtime/tools.py::build_main_agent_registry`、`tools/builtin_memory_write.py`、`tools/operation_executor.py` | `tools/builtin_memory_recall.py`（搜索、版本和证据）、`prompts/agent/stable_contract.md`、`context/run_context.py`（校验真实用户请求 Event） | `test_tool_operation_execution.py`、`test_deepseek_thinking.py` |
| Memory State 与显式写入后的提取抑制 | `runtime/context_assembler.py`（打包后的实际注入）、`runtime/agent_graph.py::_memory_signal_for_turn` | `runtime/turn_execution.py`（无显式写入时按原策略入队）、`core/action_planner.py` | `test_context_assembler_input_snapshot.py`、`test_deepseek_thinking.py` |
| 记忆来源诊断及修复 | `memory/integrity_audit.py` | `forget/visibility_service.py`、`db/forget_models.py::ContentProvenanceRef` | `test_memory_audit_access.py` |
| 记忆写入 Saga / supersede | `memory/memory_write_service.py` | `memory/conflict_resolver.py`、`memory/memory_gate.py`、`memory/memory_mutation.py` | `test_memory_write*.py`、`test_conflict*.py` |
| 冲突消解策略 | `memory/conflict_resolver.py` | `memory/memory_key_registry.py` | `test_conflict_resolver*.py` |
| 记忆冲突待确认闭环（召回+图谱候选 → 语义裁决 → 用户确认 → 正式写入） | `memory/conflict_confirmation.py` | `memory/conflict_candidates.py`、`memory/conflict_adjudication.py`、`worker/handlers_conflict.py`、`memory/memory_write_service.py`（`conflict_plan` / `decision`）、`runtime/turn_execution.py`（回复入队）、`api/routes_memories.py`（`GET /memories/conflicts`） | `test_memory_conflict_confirmation.py`、`test_memory_conflict_adjudication.py` |
| 图谱实体绑定（同一次裁决复用既有实体锚点，避免同实体多节点；同名/同别名多实体保留歧义，绑定可定位到具体事实位置） | `memory/conflict_adjudication.py`（`validate_entity_bindings` / `apply_entity_bindings`） | `memory/conflict_candidates.py`（`EntityCandidate` 收集）、`memory/graph_types.py`（`GraphFact.subject_entity_id` / `object_entity_id`）、`memory/graph_projection.py`（`_resolve_entity` 投影前复核）、`memory/conflict_confirmation.py`（`decide` 回填） | `test_memory_entity_binding.py`（unit + integration） |
| 记忆 key 注册表（唯一真相源） | `memory/memory_key_registry.py` | `prompts/`（MEMORY_KEY_GUIDE） | `test_memory_key*.py` |
| 记忆召回（Exact + Dense + BM25 + 统一排序） | `memory/automatic_recall.py`、`memory/recall_fusion.py`、`memory/recall_ranking.py` | `memory/bm25_search.py`（SAVEPOINT 隔离 + 幂等索引自愈）、`memory/bm25_maintenance.py`（status/ensure 维护命令）、`memory/recall_config.py`、`memory/vector_projection.py`、`forget/visibility_service.py`、`retrieval/` | `test_v2_recall.py`、`test_recall_ranking.py`、`test_bm25_index_maintenance.py`、`test_pg_bm25_recall.py` |
| 时序知识图谱（关系事实 → 投影 → 读侧扩展） | `memory/graph_projection.py`、`memory/graph_expansion.py`、`memory/graph_rebuild.py`、`memory/graph_predicates.py`（关系基数/谓词族） | `memory/graph_types.py`、`memory/memory_extractor.py::_verified_graph_facts`、`memory/memory_mutation.py::enqueue_projection`、`runtime/context_assembler.py::_expand_relations`、`worker/outbox_handlers.py::handle_memory_graph_refresh` | `test_memory_graph.py`、`test_context_assembler_graph_expansion.py` |
| 记忆提取（LLM） | `memory/memory_extractor.py`、`memory/proposal_normalizer.py` | `core/action_planner.py`、`worker/outbox_handlers.py::handle_memory_extraction` | `test_memory_extract*.py` |
| 记忆生命周期（wake/promote/sleep/archive） | `memory/memory_lifecycle_service.py` | `api/routes_memories.py` | `test_memory_lifecycle*.py` |
| 记忆维护扫描 | `memory/memory_maintenance.py`、`memory/memory_maintenance_planner.py` | `worker/outbox_handlers.py::handle_memory_maintenance` | `test_maintenance*.py` |
| 遗忘（工具入口） | `tools/forget_tool.py` | `memory/memory_write_service.py::forget` | `test_forget*.py` |
| 遗忘 Saga（级联/重建/清除/校验/对账） | `worker/handlers_forget.py` | `forget/`（fingerprint/shield/selector/visibility/reconcile/content_scope/content_scrub）、`db/forget_models.py`、`storage/object_store.py`、`knowledge/ingestor.py` | `test_forget_saga*.py`、`test_forget_content_coverage.py`、`test_pg_forget_json_membership.py` |
| 保留治理（retention 清理） | `retention/engine.py` | `worker/handlers_retention.py`、`db/retention_models.py` | `test_retention*.py` |
| 向量召回（pgvector 投影） | `memory/vector_projection.py`、`memory/vector_bootstrap.py` | `memory/embedding_provider.py`、`db/models.py::memory_vector_projections` | `test_vector*.py` |
| 检索索引代次（lexical 索引） | `retrieval/` | `worker/outbox_handlers.py::handle_retrieval_index_refresh` | `test_retrieval*.py` |
| Core Memory Block | `memory/core_memory_projection.py` | `worker/outbox_handlers.py::handle_core_memory_refresh` | `test_core_memory*.py` |
| Forget 来源闭包 / 跨线程授权 / 安全边界快照（V62.6.1） | `forget/visibility_service.py`、`worker/outbox_execution_auth.py`、`worker/job_source_guard.py` | `runtime/working_state.py::safe_boundary_snapshot`、`runtime/epoch_manager.py` | `test_forget_v6261.py`、`test_pg_forget_v6261.py`；`docs/audit/v6261_acceptance.md` |


### 2.4 能力扩展（MCP / Skills / 自进化）

| 功能 | 核心文件 | 关联文件 | 测试 |
|---|---|---|---|
| MCP 搜索 / 目录 | `mcp/discovery.py` | `api/routes_mcp.py`、`tools/builtin_mcp.py::handle_search_mcp` | `test_mcp*.py` |
| MCP 风险评估与计划 | `mcp/capability_planner.py` | `api/routes_capabilities.py` | `test_capability_planner*.py` |
| MCP 沙箱安装 / 冒烟 | `mcp/installer.py` | `api/routes_mcp_install.py`、`.data/mcp_sandbox/` | `test_mcp_install*.py` |
| MCP 运行时桥接（stdio） | `mcp/runtime_client.py`、`mcp/bootstrap.py` | `tools/registry.py::register` | `test_mcp_bootstrap*.py` |
| 能力生命周期（验证/启用/停用/升级/回滚/卸载） | `capability/lifecycle.py::CapabilityLifecycleService` L143、`capability/states.py::CapabilityState` L22 | `mcp/bootstrap.py::registered_tool_ids` L208 / `unregister_capability_tools` L227、`mcp/installer.py::install_to_dir` L169、`api/routes_capabilities.py::/lifecycle/*` L255-329 | `test_capability_lifecycle.py` |
| 内置 MCP（aiive-essentials） | `mcp/builtin.py`、`mcp/builtin_server.py` | `main.py` lifespan | `test_mcp_builtin*.py` |
| 内置 Skill catalog | `skills/catalog.py` + `skills/builtin/*/SKILL.md` | `api/routes_skills.py`、`task_runtime/tools.py` | `test_skills*.py` |
| 自进化：补丁计划 | `selfdev/planner.py`、`selfdev/trusted_core.py` | `api/routes_selfdev.py` | `test_selfdev*.py` |
| 自进化：自主修复闭环（读码→补丁→测试→有限修复→安全门） | `selfdev/repair_loop.py::SelfDevRepairLoop`、`selfdev/project_reader.py::ProjectReader` | `api/routes_selfdev.py::/repair`、`tools/builtin_selfdev.py::handle_run_selfdev_repair`、`eval/gate.py::evaluate_promotion_gate`、`supervisor/release_manager.py::promote` | `test_selfdev_repair.py` |
| 自进化：修复并发锁 / 候选隔离 / 中断恢复 | `selfdev/repair_guard.py`（`RepairLock` owner-token 锁、`CandidateSlotGuard` 基线+指纹+恢复+不可晋升标记、`RepairJournal` 阶段日志、`recover_interrupted`）、`supervisor/slot_manager.py`（`tree_fingerprint`/`sync_app_tree`/`candidate_state.json` 读写） | `selfdev/repair_loop.py::run`（取锁→恢复→闭环，失败回滚）、`supervisor/release_manager.py::_candidate_block`（晋升前核对不可晋升标记与指纹） | `test_selfdev_repair_guard.py` |
| 自进化：槽位 promote/rollback | `supervisor/release_manager.py`（生产晋升入口）、`selfdev/promote_rollback.py`、`selfdev/patch_executor.py` | `supervisor/slot_manager.py` | `test_release_manager.py`、`test_selfdev_slot*.py` |
| 自进化：进程托管（真实启停/健康/回滚） | `supervisor/daemon.py`（`Supervisor` 守护循环）、`supervisor/process_control.py`（`ProcessController` 启停与所有权）、`supervisor/health_http.py`（HTTP 探针）、`supervisor/control.py`（请求/事件/锁）、`supervisor/client.py`（应用侧客户端） | `api/routes_selfdev.py::supervisor_status`、`release_manager.py::promote`（`client` 注入）、`worker/scheduler_daemon.py::_release_monitor_job` | `test_supervisor_lifecycle.py` |
| 自进化：运行证据驱动的改进候选发现（调度器→Outbox→候选→用户接受） | `selfdev/improvement_evidence.py`（`EvidenceCollector.collect`：任务/Action/死信/修复失败/Eval 失败 → 按能力+错误签名聚合，一次性故障丢弃）、`selfdev/improvement_discovery.py`（`ImprovementDiscovery.run`：水位游标→单次 LLM→服务端校验→`uuid5` 去重落 `selfdev_requests`；`accept`/`reject`） | `worker/handlers_improvement.py::handle_improvement_discovery`、`worker/scheduler_daemon.py::_improvement_discovery_scanner_job`（6h 窗口幂等入队）、`api/routes_selfdev.py::/candidates*`（accept 需 trusted core token） | `tests/unit/backend/test_improvement_{evidence,discovery}.py`、`tests/integration/backend/test_improvement_discovery_flow.py` |
| 自进化：安全闸门（Replay Eval + Kernel Contract Checks） | `eval/`（`contracts.py`/`replay.py`/`gate.py`/`scenarios.py`/`persistence.py`/`cli.py`/`models.py`） | `supervisor/release_manager.py::promote` 与 `selfdev/promote_rollback.py::promote`（共用 `eval/gate.py::evaluate_promotion_gate`，fail-closed）、`api/routes_eval.py`（只读查询 `/api/eval/runs`、`/runs/latest`） | `tests/unit/backend/test_eval_*.py`、`test_release_manager.py` |

### 2.5 任务 / 桌面 / 知识库 / 通知

| 功能 | 核心文件 | 关联文件 | 测试 |
|---|---|---|---|
| 持久 Agent 任务主循环 | `task_runtime/runtime.py` | `task_runtime/repository.py`、`worker/handlers_agent_tasks.py` | `tests/unit/backend/test_agent_task*.py` |
| 任务 API + WS 事件 | `api/routes_agent_tasks.py` | `task_runtime/repository.py`（commit 后广播） | 同上 |
| 任务能力边界（Broker） | `control/capability_broker.py`、`control/scope.py`、`control/task_policy.py` | `tools/registry.py::execute_brokered`、`task_runtime/resource_locks.py` | `test_capability_broker*.py` |
| 任务 Watcher / 资源锁 / 证据 | `task_runtime/watchers.py`、`task_runtime/resource_locks.py`、`task_runtime/evidence.py` | `worker/scheduler_daemon.py::_agent_task_scanner_job` | `test_task_watch*.py` |
| 取消后的 Worker 崩溃恢复（Run/Lease 过期） | `task_runtime/repository.py::recover_cancelled_execution`（Task=cancelled、Run=running 且租约过期 → Run=interrupted、dispatched/running Action → unknown，Task 保持 cancelled，不重放不重新入队） | `task_runtime/repository.py::recover_stale_tasks`（统一入口）、`worker/handlers_agent_tasks.py`（异常分支保持取消终态，收敛提交成功返回 COMPLETED，事务失败仍 RETRYABLE_ERROR）、`worker/scheduler_daemon.py::_agent_task_scanner_job`、`desktop/reconciliation.py`（后续 Journal 只更新 Action，不重新激活 Task） | `test_task_cancelled_execution_recovery.py`（5 例）、`tests/integration/backend/test_agent_contract_recovery.py`（Outbox 返回值）、`tests/integration/pg/test_tool_and_cancel_recovery_pg.py`（含 SKIP LOCKED 并发语义） |
| 长期目标（Goal） | `task_runtime/goal_plan.py`、`task_runtime/goal_service.py` | `task_runtime/runtime.py`（执行钩子）、`task_runtime/watchers.py`（`goal_step_id`）、`api/routes_agent_tasks.py`（`/goal/*`）、`worker/scheduler_daemon.py`（`scan_due_reminders`） | `tests/unit/backend/test_long_term_goal.py` |
| 目标步骤触发规则 + 决策闭环（V50） | `task_runtime/goal_triggers.py`（纯规则求值：once_at/recurring/window_once/event_condition/opportunistic）、`task_runtime/goal_trigger_service.py`（确定性扫描 → Outbox 入队）、`task_runtime/goal_decision.py`（上下文/LLM 结构化决策/服务端校验/执行/Trace） | `task_runtime/goal_plan.py`（`TriggerRule`/`trigger_of`）、`worker/handlers_goal_triggers.py`（`goal_trigger_decision`）、`runtime/proactive_message.py`（真实时间线消息）、`worker/scheduler_daemon.py::_agent_task_scanner_job`、`worker/job_types.py` | `tests/unit/backend/test_goal_triggers.py`（19 例） |
| 通用计划事件源（V53） | `task_runtime/goal_events.py`（`GoalEvent`/`publish_goal_event`：真实运行事件 → Outbox `goal_event_dispatch`）、`worker/handlers_goal_events.py`（事件 → 活动计划确定性匹配） | `task_runtime/goal_trigger_service.py::dispatch_event`、`task_runtime/repository.py::transition_task`（任务终态）、`worker/handlers_knowledge.py`（知识维护完成/失败）、`selfdev/repair_loop.py::persist_repair_run`（修复结果）、`worker/job_types.py` | `tests/unit/backend/test_goal_event_sources.py`（13 例） |
| 安全边界事件注入（V54） | runtime/turn_events.py（TurnEventInbox 收件箱/领取/收口）、runtime/proactive_tool.py（notify_user 工具） | runtime/agent_graph.py::_assistant（工具批次后、下次 LLM 前注入 SystemMessage）、runtime/turn_execution.py::_finalize_turn（事件收口 + 事件序号接续）、runtime/proactive_message.py::post_in_turn、worker/handlers_goal_triggers.py（前台 Turn 活跃时让出）、db/models.py::TurnEventInbox、backend/alembic/versions/f7a1c3d5e9b2_add_turn_event_inbox.py | tests/unit/backend/test_turn_event_injection.py（9 例） |
| 决策标记全流式防泄漏（V55） | runtime/turn_events.py（`DecisionMarkerStreamFilter`/`scan_decision_marker`/`remove_decision_markers`：标记协议唯一事实源，有界前缀状态机 + 与最终清洗一致的 lstrip 规则） | runtime/agent_graph.py::_execute_graph_stream（token 级过滤，仅注入事件协议生效时启用）、runtime/agent_graph.py::_assistant（最终文本清洗） | tests/unit/backend/test_decision_marker_stream.py（24 例） |
| 主动提问与用户回复关联闭环（V58） | `task_runtime/goal_questions.py`（待回答问题生命周期：稳定 question_id、asked/resolved/expired 事件、72h 有效期、状态推导）、`runtime/question_tool.py`（`answer_goal_question` 工具：多候选必须显式绑定、审批步骤拒绝、幂等关闭） | `task_runtime/goal_decision.py::apply`（ask_user/wait_user 登记问题）、`task_runtime/goal_service.py::answer_step_question`（解除等待/修改计划/记录拒绝）、`runtime/context_assembler.py`（只注入 open 问题块 + `agent_ctx[open_questions]`）、`runtime/agent_graph.py`（按轮次条件绑定工具） | `tests/unit/backend/test_goal_question_answer.py`（11 例） |
| 待回答问题的状态一致性（V59） | `task_runtime/goal_questions.py`（`_plan_snapshot` 读目标/步骤状态、`_invalid_reason` 派生失效原因、`_superseded_ids` 收敛同步骤旧提问） | `task_runtime/goal_service.py::answer_step_question`（旧 question_id 服务端复核）、`runtime/question_tool.py`（`question_stale` + reason）、`runtime/context_assembler.py`（只注入仍可回答的问题）、`runtime/agent_graph.py`（按 open 列表绑定工具） | `tests/unit/backend/test_goal_question_state_consistency.py`（10 例） |
| 提醒（Task 唯一职责） | `runtime/reminder_outbox.py`（operation_id / payload / 幂等 / 终态收敛 / 到期查询唯一实现）、`runtime/task_manager.py`（CRUD、取消、手动单条入队；create 只接受 reminder，check_now 对历史旧类型返回 unsupported_task_type 且不改状态，get_due 已删除） | `worker/task_worker.py`（SKIP LOCKED 批量认领）、`tools/builtin_reminders.py`（取消委托 TaskManager，保留 ok / task_cancelled / changed / status / events_cancelled）、`worker/outbox_handlers.py::handle_reminder_delivery`（收尾锁定原始 Event，保留确认/延期/取消状态并抑制终态兜底通知）；`handle_remind_alert` 在 Task→Event 锁内复查，仅 pending→alerting，alerting 幂等；routine / condition_watch 已退役，由 `task_runtime/watchers.py` 与 Goal Trigger 承担 | `test_tasks.py`、`test_retired_task_types.py`、`test_notification*.py`、`test_reminder*.py` |
| 通知 | `api/routes_notifications.py` | `worker/outbox_handlers.py`、`frontend/src/pages/NotificationsPage.tsx` | `test_notification*.py` |
| 桌面节点服务端 | `desktop/node_service.py`、`desktop/connection_manager.py`、`desktop/protocol.py` | `api/routes_desktop.py`、`desktop/registry_overlay.py` | `test_desktop*.py` |
| 桌面节点客户端（Electron） | `apps/desktop/src/node-host/client.mjs` | `apps/desktop/src/node-host/locks.mjs`、`journal.mjs` | `apps/desktop/src/node-host/journal.test.mjs` |
| 知识库摄入 / 分块 / 检索（V61 结构感知） | `knowledge/ingestor.py`（`search_chunks` 词法+向量 RRF 融合 + 邻居扩展）、`knowledge/chunker.py`（递归切分）、`knowledge/blocks.py`（结构化 Block） | `knowledge/tokenization.py`（确定性 token 计数）、`knowledge/embedding_input.py`（标题上下文）、`knowledge/document_reader.py`、`api/routes_knowledge.py`、`tools/builtin_knowledge.py` | `test_ingestor.py`、`test_structure_chunking.py`、`test_chunker_correctness.py`、`test_chunker_boundaries.py`、`test_chunker_fallback.py`、`test_knowledge*.py` |
| 知识分块向量（派生投影 + 混合召回） | `knowledge/chunk_vectors.py`（`ChunkVectorService.refresh_document/delete_document/search/backfill_missing`；新鲜度 = 输入哈希 + `input_version` + 模型身份） | `knowledge/ingestor.py::_refresh_chunk_vectors`（摄取/重建后刷新、删除后清理）、`knowledge/maintenance.py::_repair_chunk_vectors`（缺失回填 + 孤儿清理）、`memory/embedding_provider.py::embed_batch`、`db/models.py::KnowledgeChunkVector` | `tests/integration/pg/test_pg_vector_rag.py`（真实 PG+TEI）、`tests/integration/pg/test_pg_structure_chunking.py` |
| 知识库维护闭环（版本/删除/孤儿清理/向量回填/切分版本重建） | `knowledge/maintenance.py`（含 `stale_chunking` 问题码）、`knowledge/ingestor.py` | `worker/handlers_knowledge.py`、`worker/scheduler_daemon.py::_knowledge_maintenance_scanner_job`、`api/routes_knowledge.py`、`knowledge/chunk_vectors.py`（`missing_chunk_vectors`/`orphan_chunk_vectors`） | `test_knowledge_maintenance.py`、`test_structure_chunking.py` |
| 文档读取（多格式） | `knowledge/document_reader.py` | `tools/builtin_knowledge.py::handle_read_document` | `test_document*.py` |

### 2.6 前端 / 客户端 / 基础设施

| 功能 | 核心文件 | 关联文件 | 测试 |
|---|---|---|---|
| 聊天页（SSE 状态机，最复杂 57KB） | `frontend/src/pages/ChatPage.tsx` | `frontend/src/api/chat.ts`、`frontend/src/components/Markdown.tsx` | — |
| 前端导航 / 主题 / 角标 | `frontend/src/App.tsx`（登录历史项保存原站内地址，登录后由同一目标恢复 Tab 与 URL） | `frontend/src/hooks/useNotificationSocket.ts`、`frontend/src/lib/base.ts` | `frontend/scripts/test-experience.mjs` |
| 工作中心 | `frontend/src/pages/TaskCenterPage.tsx` | `shared/work/`、`frontend/src/hooks/useWorkCenter.ts`、`frontend/src/components/WorkDetail.tsx` | — |
| 新增一个前端页面 | `frontend/src/pages/XxxPage.tsx` + `App.tsx`（lazy + Tab） | `frontend/src/api/` 加客户端函数 | — |
| 登录 / 认证（V49） | `frontend/src/hooks/useAuth.tsx`、`frontend/src/pages/LoginPage.tsx` | `frontend/src/api/auth.ts`、`frontend/src/api/client.ts`（统一注入 Bearer、401 触发过期事件）、`backend/aiive/auth/` | `test_auth.py`、`test_auth_frontend_contract.py` |
| 新增受保护接口 | 后端无需额外代码：`auth/guard.py` 默认拦截白名单外全部路径 | 前端一律经 `api/client.ts`，页面与业务模块不得直接 `fetch` | `test_auth_frontend_contract.py` |
| Android 客户端 | `apps/android/src/App.tsx`、`apps/android/src/api/chat.ts` | `apps/android/src/config.ts`（后端地址） | — |
| 新增 DB 表 / 改表 | `backend/aiive/db/models.py` + `backend/alembic/versions/` 新建迁移 | `db/forget_models.py`、`db/retention_models.py`、`alembic/env.py`（需显式导入新模型模块） | `test_db_models*.py` |
| 新增配置项 | `backend/aiive/config.py::Settings` | `.env` / `.env.example` | `test_config*.py` |
| 启动装配 / 生命周期 | `backend/aiive/main.py` | `worker/scheduler_daemon.py::start_daemon`、`mcp/bootstrap.py::restore_active_capabilities` | `test_main*.py` |
| 部署 | `docker-compose.yml`、`backend/Dockerfile`、`frontend/Dockerfile` | `frontend/nginx.conf`、`scripts/start.sh`、`scripts/embedding_model.sh` | — |

---

## 3. 后端模块地图（`backend/aiive/`）

> 每个包给出：职责、核心文件表、关键符号（文件:行）、与其他包的关联。

### 3.1 入口与配置

| 文件 | 职责 |
|---|---|
| `main.py` | FastAPI 装配：`create_app()` L131；`lifespan` L142（启动序列：事件循环绑定→prompt catalog 校验→`_ensure_schema` L87 Alembic upgrade→HMAC 密钥→`_ensure_system_thread` L51→检索 generation→backfill→ContextBudget 校验→向量运行时→MCP 恢复 `restore_active_capabilities`→工具发现向量后台预热→`start_daemon`→OutboxWorker+Heartbeat+APScheduler）；26 个 `include_router` L322-347；全局认证中间件 `auth_guard` 在 CORS 之前注册（后注册者位于外层，OPTIONS 预检先被 CORS 处理） |
| 前后台 LLM 串行化 + 目标决策幂等（V57） | `runtime/thread_lease.py`（线程级占用：条件抢占/续租/释放/`lease_holder`，owner + fencing_token + 租约，不跨模型调用持有事务）、`task_runtime/goal_decision.py`（`decision_id_for`/`load_persisted_decision`/`persist_decision`/`mark_decision_applied`：稳定决策标识 + 决策持久化 + 已应用标记） | `runtime/turn_execution.py::_resolve_and_preempt`（置 running 前抢占，失败返回 turn_in_progress 且用户消息已落库）、`TurnHeartbeat`（同步续租，丢失即 lease_lost）、`_finalize_turn`/`_mark_interrupted`（同一事务释放）、`worker/handlers_goal_triggers.py`（先抢占再调模型，持有到 apply + 主动消息落库）、`runtime/proactive_message.py::post(dedupe_key)`（消息 ID 由决策标识派生）、`db/models.py::ThreadExecutionLease` + 迁移 a9d3e5f7b1c4 | `tests/unit/backend/test_goal_decision_serialization.py`（8 例） |
| `config.py` | `Settings` L13（pydantic-settings，`.env` 加载）；`validate_memory_features()` L126 启动校验；单例 `settings` L186；V50 新增 `aiive_goal_trigger_max_decisions_per_day`（默认 12，>0 校验）作为主动决策的每日硬上限；V51 新增 `tool_output_dir`（默认 `.data/tool_outputs`）、`tool_output_retention_hours`（10）、`tool_output_cleanup_interval_hours`（5）；V52 新增 `shell_max_log_bytes`（默认 8 MiB，单路 Bash 日志磁盘上限）与 `shell_output_preview_chars`（默认 2000），均 >0 校验。**几乎所有模块 `from aiive.config import settings`** |
| `auth/` | 单用户登录（V49）：`guard.py` 全局 HTTP 中间件 + WS 首帧认证；`security.py` Argon2id / HS256 / 持久签名密钥；`service.py` 初始化、注册、登录、限流。`aiive_auth_enabled` 默认开，非 loopback 禁止关闭 |

### 3.2 `api/` — REST/WS 路由层

公共基建：`ws_manager.py`（`ConnectionManager` L18，按 thread_id 分组，单例 `ws_manager` L100，`broadcast_to_thread_sync` 供后台线程推送）；`developer_security.py`（`require_local_developer` L61 loopback 守卫、`redact_diagnostic_payload` L87 脱敏）。

| 路由文件 | 前缀 / 端点 |
|---|---|
| `routes_chat.py` | `/api/chat` L116、`/chat/system` L136、`/chat/stream` L163（SSE 核心入口） |
| `routes_memories.py` | `/api/memories` CRUD + `/{id}/forget|sleep|archive` + `/{id}/relations`（时序图谱关系，只读）+ `GET /memories/conflicts`（待确认冲突案例，只读）+ `/maintenance/*`（含 `POST /maintenance/graph-rebuild`） |
| `routes_tools.py` | `/api/tools`、`/tool-operations/{id}`、`POST /tools/safe-delete` |
| `routes_agent_tasks.py` | `/api/agent-tasks` 增删查改 + `WS /ws/{task_id}` |
| `routes_approval.py` | `POST /api/approval/respond` |
| `routes_capabilities.py` | `/api/capabilities/plan-from-goal`、`/{plan_id}/activate`；生命周期 `/lifecycle/audit`、`/lifecycle/audit/reconcile`、`/lifecycle/{id}`（status）、`/{id}/verify|enable|disable|upgrade|rollback`、`DELETE /lifecycle/{id}` |
| `routes_mcp.py` / `routes_mcp_install.py` | `/api/mcp/search`、`/capabilities`；`/{name}/install-sandbox`、`/{id}/smoke` |
| `routes_skills.py` | `/api/skills`、`/{skill_id}`（catalog + ready/degraded 对照） |
| `routes_selfdev.py` | `/api/selfdev/slots`、`/slots/health-check`、`/supervisor`、`/plan`、`/repair`、`GET /requests/{id}`、`/{id}/apply-inactive|promote|rollback`（仅 `/repair` 与三个 `/{id}/...` 需 Trusted Core Token） |
| `routes_forget.py` | `/api/forget` + `/{operation_key}/status` |
| `routes_knowledge.py` | `/api/knowledge/ingest`、`/knowledge`、`/knowledge/maintenance`（GET 报告 / POST 清理）、`DELETE /knowledge/{id}`、`/{id}/source`、`/{id}/reindex`、`/search` |
| `routes_epochs.py` | `/api/epochs/{thread_id}`、`/{id}/seal-segment|rollover` |
| `routes_inspector.py` | `/api/context-runs/{trace_id}`、`/api/context-runs/{trace_id}/items/{item_id}?snapshot_id=…`、检索运行查询 |
| `routes_tasks.py` | `/api/tasks` 提醒 CRUD + `/{id}/cancel|check-now`（create 仅 reminder；历史旧类型只可查询/取消，check-now 返回 unsupported_task_type） |
| `routes_notifications.py` | `/api/notifications` |
| `routes_attention.py` | `/api/attention/current`、`/rhythm/daily|weekly` |
| `routes_threads.py` | `POST /api/thread/reset`、`GET /threads/{id}/messages` |
| `routes_conversation.py` | `GET /api/conversation/current`、`GET /api/conversation/status`、`POST /api/conversation/interrupt` |
| `routes_desktop.py` | `GET /api/desktop/nodes`、`POST /api/desktop/bind`、`WS /ws/desktop/{node_id}` |
| `routes_ws.py` | `WS /ws/{thread_id}` |
| `routes_debug.py` | `/api/debug/events`、`/llm_calls`、`/traces/{id}`（`require_local_developer`） |
| `routes_outbox.py` | `GET /api/outbox/jobs`（开发者守卫） |
| `routes_eval.py` | `GET /api/eval/runs`、`/runs/latest`（只读安全门结果，`require_local_developer`） |
| `routes_personal.py` | `GET /api/personal-signals` |
| `routes_health.py` | `GET /health` |
| `routes_auth.py` | `GET /api/auth/status`、`POST /api/auth/register`、`POST /api/auth/login`、`GET /api/auth/me`（前三个匿名，其余接口全部要求 Bearer） |

设计约定：路由函数只做"解析请求→调用 runtime/service→转 HTTP/SSE 错误契约"，业务逻辑不下沉到路由。

#### 3.2.1 `auth/` — 单用户登录（V49）

| 文件 | 职责 / 关键符号 |
|---|---|
| `guard.py` | `EXEMPT_PATHS`（仅 `/health`、`/api/auth/{status,register,login}` 匿名）；`auth_guard` 作为 HTTP 中间件在 CORS **之前**注册（后注册者在外层，OPTIONS 预检先被 CORS 处理）；`authenticate_websocket` 在 accept 后 10s 内等首帧 `{"type":"auth","access_token":...}`，失败 `close(1008)`，成功回 `auth_ok` |
| `security.py` | `hash_password`/`verify_password`（Argon2id）、`create_access_token`/`decode_access_token`（HS256，issuer=aiive，强制校验 sub/iat/exp）、`signing_secret`（配置优先，留空则生成一次并落盘 `.data/auth_secret`，重启后旧 Token 仍有效）、`AuthError`（code + status_code） |
| `service.py` | `status`/`register`/`login`/`me`；`auth_owners.singleton` 唯一约束是"只允许一个账号"的最终裁决（并发注册 409）；登录失败按 `(client, username)` 进程内滑动窗口限流（默认 5 次 / 900s，429）；账号不存在时用固定 dummy hash 做等价耗时校验 |
| `routes_auth.py` | `/api/auth/status|register|login|me`；错误统一 `{"detail": code}`，登录失败不区分"密码错"与"账号不存在" |

**边界**：认证只回答"是不是本人"，不替代授权——操作权限与审批仍由 `TaskPolicyEngine` / 工具审批决定（403 由业务层返回）。前端所有请求必须经 `api/client.ts`，页面不得直接 `fetch` 或自行拼 Authorization。

### 3.3 `core/` — LLM 与规划原语

| 文件 | 关键符号 |
|---|---|
| `llm_client.py` | `LLMResponse` L20、`LLMClientError` L41、`normalize_llm_error()` L61、`LLMClient` L112（`chat()` L153，json_mode 自动降级 L210）、`default_llm_client()` L353、`FakeLLMClient` L370（测试替身） |
| `action_planner.py` | `MemorySignalDecision` L25、`ActionPlanner` L43、`classify_memory_signal()` L52（一次廉价分类调用，2 次重试，失败回退 extract_async）；依赖 `memory/extraction_policy` + `prompts/` |
| `text_utils.py` | `strip_code_fence()` L17 |

### 3.4 `runtime/` — Agent 图编排与上下文引擎（最重）

| 文件 | 职责 / 关键符号 |
|---|---|
| `turn_execution.py` | **回合统一入口**：`TurnExecutionService` L195（`execute_turn` L222 / `execute_turn_stream` L228 / `_execute_turn_impl` L977）；`TurnHeartbeat` L100（30s 续租）；`_resolve_and_preempt` L451（Thread 行锁+epoch 归属+幂等）；`_load_context` L1090；`_finalize_turn` L705（Event+ApprovalRequest+memory_extraction Outbox 入队+LLMCall）；`_rotate_snapshot` L907。V57：`_resolve_and_preempt` 在把 Turn 置 running 前抢占 `thread_execution_leases`（后台决策持有时前台等待 `FOREGROUND_WAIT_SECONDS=35s`，仍失败返回 `turn_in_progress`——用户消息已在上一个短事务落库，前端按既有 202 契约重试同一 turn_id 续跑）；`TurnHeartbeat` 同步续租线程占用，续租失败即 `lease_lost`；`_finalize_turn` / `_mark_interrupted` / `_persist_interrupted_tool_facts` 在各自事务内释放占用 |
| `agent_graph.py` | LangGraph `AgentGraph` L324；`_build_graph` L521 六节点：`_assistant` L546（bind_tools）→`_policy_check` L569→`_validate_tools` L619→`_tools_node` L766⇄assistant / `_confirm_node` L733；编译 L911；同步 `_execute_graph` L1110 / 流式 `_execute_graph_stream` L1178（`astream_events(v2)`）。第一轮重构后，同步与流式共享四个提取方法：上下文与图装配 `_prepare_execution` L919、`_extract_reply` L995（最终回复提取）、`_classify_memory_signal` L1012（记忆信号分类，流式经 `asyncio.to_thread` 包裹）、`_assemble_agent_result` L1036（统一 ToolRecord 转换 + blocked 合并 + approval 卡片 + 上下文快照）；纯数据 DTO `AgentGraphResult` L304、`ToolRecord` L262 契约不变。 |
| `context_assembler.py` | `ContextAssembler.assemble`：一次收集可见候选 → ContextOverflowPacker → 完整输入真实 Token 门禁 → 最终 Memory touch / Snapshot；无分区配额或 Prompt 软阈值密封 |
| `context_overflow.py` | `ContextCandidates` / `HistoryTurn` / `ContextOverflowPacker.pack`：纯逻辑，完整 Turn→统一 RetrievalHit→Graph→旧摘要→WorkingState 可选项→Core Block；每次淘汰重计数 |
| `context_budget.py` | `ContextBudget`：model_context_window / reserved_output_tokens；hard_input_limit 为两者之差；default 为唯一入口，启动期一次性提示废弃的 AIIVE_CONTEXT_BUDGET_JSON |
| `attention_manager.py` | `AttentionManager` L28；`resolve_for_turn` L46；空闲切换阈值 4h/12h |
| `policy_engine.py` | `check_tool_calls`；`PolicyAction` L17（ALLOW/BLOCK/CONFIRM），基于 ToolRegistry 元数据 |
| `working_state.py` | `WorkingStateService`：有界结构化工作状态（运行中工具/未提交副作用/待审批） |
| `epoch_manager.py` / `compaction.py` | Epoch/Segment 生命周期+密封冻结；Segment 压缩（source_hash+LLM 输出校验） |
| `thread_state.py` | `ThreadState`：历史消息有界读取分页 |
| `tool_normalizer.py` / `tool_executor.py` / `action_cards.py` | 大工具结果→`Artifact` 引用化；`build_action_cards`/`build_pending_operations`；`ActionCard`/`PendingOperation`/`ChatResponse` 契约 |
| `tool_output_guard.py` | Worker Evidence 的字符预算和日志落盘。`run_shell` 复用已写入的流式日志，或按行数和字符数生成预览；分页文件结果可直接回填；其他超长结果写入日志并回填摘要。`_is_guarded_payload` 避免对摘要重复落盘，`_fit_budget` 按调用方预算保留可解析的 JSON。 |
| `tool_output_store.py` | V51 落盘与生命周期：`tool_output_root`/`ensure_tool_output_root`（`settings.tool_output_dir`，默认 `.data/tool_outputs`）、`is_managed_path`（目录包含关系校验，供读取授权）、`StreamingLog`（流式写入：`.tmp-*` → `os.replace` 原子收尾、`max_bytes` 容量上限 + `capture_truncated`、`write()` 不缓存完整内容）、`save_tool_output`（同一实现的字符串入口：时间戳 + uuid 唯一名）、`cleanup_expired_tool_outputs`（只删本目录一层 `.log`/残留 `.tmp-*`，超 `tool_output_retention_hours` 默认 10h）。 |
| `token_counter.py` / `token_models.py` | LiteLLM token 计数；`TokenCount`/`ModelProfile` |
| `task_manager.py` / `reminder_outbox.py` | `TaskManager`：提醒 CRUD、取消（仅 pending/dispatching 修改 Task、pending Outbox 与关联 Event；cancelled 幂等；completed/failed 不变；调用方提交；Task→Outbox→Event 锁序，刷新并锁定关联事件）、手动单条入队（create 仅 reminder；check_now 拒绝历史旧类型）；`reminder_outbox`：投递 operation_id、payload、幂等、终态收敛与到期查询的唯一实现 |
| `rhythm_manager.py` / `thread_bootstrap.py` / `context_inspector.py` / `turn_tool_surface.py` | 节奏摘要；Thread 行独立短事务；离线上下文导出（展示 Main Agent 实际工具面）；Main Agent 单 Turn 工具面唯一注册入口（notify_user 常驻、answer_goal_question 仅在有未关闭问题时注册） |
| `event_logger.py` / `trace.py` / `execution_context.py` / `message_normalizer.py` | Event 写入；trace_id；`TurnExecutionContext`（单一事实源）；工具消息字段规范化 |

### 3.5 `memory/` + `retrieval/` + `forget/` + `retention/` — 记忆系统

**memory/（29 文件，写路径心脏）**

| 文件 | 职责 / 关键符号 |
|---|---|
| `memory_types.py` | 全部枚举 + `MemoryProposal`/`EvidenceItem` 契约 |
| `memory_key_registry.py` | 记忆 key 唯一真相源（cardinality/conflict_policy/core_memory_role） |
| `memory_store.py` | 纯持久化 CRUD 仓库 `MemoryStore` |
| `memory_write_service.py` | **写服务 Saga**：`MemoryWriteService` L137；`write_batch` L178、`write` L478、`forget` L685、`promote` L784、`execute_maintenance` L620；**Forget×写入并发协议**：锁实现在 `forget/concurrency.py`（`acquire_forget_shared_lock` L84 / `acquire_forget_exclusive_lock` L100 / `ensure_read_committed` L66），`write`/`write_batch` 经 `_acquire_shared_write_lock` L1316 取共享锁；排他锁唯一入口为 `forget/phase_a_shield.py::execute_phase_a_shield` L88（API / Tool / 本服务 forget / 内部调用全覆盖），独立双 int4 命名空间，锁序「全局 → Memory Key」，READ COMMITTED 前置校验；**统一防重抽入口** `_collect_forget_sources` L271 / `_is_reingestion_blocked` L301（Event ID + 纯 Turn 来源，先于 Gate Reject 持久化与强制决策/Reinforce/Merge/Supersede）；`_execute_supersede_or_revise` L1012（旧记录 SUPERSEDED+superseded_by 双向链接+lineage+双投影入队）；`_execute_reinforce` L923、`_execute_merge` L1101；`_write_evidence_batch` 同事务写 `MemoryEvidence` 与 `ContentProvenanceRef(owner_type=memory_record, source_type=event)`（Memory→Event 来源持久化，去重幂等，Evidence 在 Forget purge 被删后仍存活） |
| `conflict_resolver.py` | `ConflictResolver.resolve` L41；`latest_value_wins`→supersede；`_is_minor_change` L160（长度相近+词重叠>60%→revise） |
| `memory_gate.py` | 写入准入（authority/confirmation/candidate 降级） |
| `memory_mutation.py` | `MemoryMutationExecutor` L64：锁/前置校验/lineage/事件/投影入队 |
| `memory_maintenance.py` / `memory_maintenance_planner.py` / `maintenance_hashes.py` | 维护扫描（sleep/archive/consolidate 候选）；`plan_batch` L424；state_hash/decision_hash 乐观并发 |
| `memory_lifecycle_service.py` | wake/promote/sleep/archive |
| `automatic_recall.py` | `AutomaticRecallEngine.recall` L136；三路由：`_route_exact` L232 / `_route_bm25` L268（pg_search，不可用时 `_route_lexical` L332 降级）/ `_route_vector` L368；`_filter_forgotten` L400 统一 Forget 过滤 |
| `recall_fusion.py` / `recall_config.py` / `recall_models.py` | `fuse_and_pack` L33（RRF k=60 + relevance/recency/importance/trust/scope 加权 + 阈值 0.08 + top_k 8）；`recall_ranking.py` 提供 RRF/Recency/归一化纯函数；全部预算权重阈值；Pydantic 契约 |
| `bm25_search.py` / `bm25_maintenance.py` | `Bm25SearchService.search`（查询跑在独立 SAVEPOINT：失败只回滚本段并返回 None 触发词法降级，不污染上层事务）、`detect_bm25_status`（扩展/索引/结构探测）、`ensure_memory_bm25_index`（扩展后装、索引缺失、结构不兼容的幂等修复）、`bm25_diagnostics`；CLI `python -m aiive.memory.bm25_maintenance status|ensure` |
| `core_memory_projection.py` / `memory_read_model.py` | L1 Core Memory Block 构建；L0 精确 key 读取 |
| `scope_resolver.py` / `context_assembly.py` | Scope Chain（thread→global）；`render_core_memory`/`assemble_system_content` |
| `memory_extractor.py` / `proposal_normalizer.py` / `extraction_policy.py` | `UnifiedMemoryExtractor`（同一次调用产出 `graph_facts`，`_verified_graph_facts` 做原文证据校验）；提案规范化；提取信号枚举 |
| `graph_types.py` | 图谱契约：`GraphFact`/`GraphFactPayload`/`GraphRelationView`/`GraphConfig`；实体与 predicate 规范化、`make_relation_key`、事实时间解析（未知保持 None） |
| `graph_predicates.py` | 谓词基数配置：单值谓词表 + 别名族 + settings 扩展；`is_single_valued`/`predicate_family`/`conflicted_group_keys`（未知谓词默认多值） |
| `graph_projection.py` | `GraphProjectionService.refresh`：按 `(memory_id, record_version)` 幂等投影；candidate 不投影、失效关闭、遗忘物理删除；仅单值谓词 + 记忆层权威取代（`has_authoritative_supersede`）才结束旧关系，版本删事实记为 `retracted`；`_resolve_entity` 优先复用 `graph_facts` 的实体绑定，投影前复核实体存在且 Scope 与记录一致，失败退回按名称解析并把新写法记入 `aliases` |
| `graph_expansion.py` | `GraphExpansionService.expand`：召回种子 + 查询实体匹配 → 有界 BFS（visited/max_hops/batch）→ 来源校验/打分/历史对照/单值多客体冲突标记（`mark_single_valued_conflicts`）；`render_expansion_block` 预算内整条装配（当前/冲突/历史/低置信分组） |
| `graph_rebuild.py` | `GraphRebuildService.rebuild/verify/repair_overclosed`：从 `memory_records.graph_facts` 重建、清理孤儿行、修复旧规则误关（只恢复来源仍有效且仍主张的事实）；CLI `[--verify-only\|--repair-only] [--dry-run]` |
| `conflict_candidates.py` | `ConflictCandidateFinder.discover`：三路候选发现（精确 key+Scope、`UnifiedRetriever` 语义召回、`graph_facts` 反查同主体同谓词族同 Scope 的关系），合并去重 + 回源校验（lifecycle/validity/遗忘屏蔽）+ 剔除 content_hash 相同项；图谱关系只作证据；`_collect_entities` 复用同一批关系证据收集同 Scope 的实体候选（`EntityCandidate`，按精确名/别名/词重叠/包含/关系端点标注依据），别名命中直接产确定性绑定；同名/同别名命中多个实体时（`_find_entities` 返回 >1）不按顺序挑一个，改为保留待绑定并记 `entity_name_ambiguous` 交给模型判断 |
| `conflict_adjudication.py` | `SemanticConflictAdjudicator`（LLM 六类结论：compatible/complementary/conditional/temporal_change/contradiction/uncertain）、`adjudication_to_plan`（确定性自动处理 vs 转确认）、`ConflictQuestionGenerator`、`ConflictReplyParser`（9 类决策）；同一次调用附带 `entity_bindings`（reuse/create_new/unresolved），`validate_entity_bindings` 校验 ID 必须来自本次候选集合、名称必须在待绑定集合、证据 ID 必须来自本次证据，`apply_entity_bindings` 只回填已通过的 reuse；绑定目标支持名称级（作用于该名称全部出现）与事实级（`fact_index` + `role` 只作用于某条事实的某个位置），同一目标出现矛盾结论时整条作废（`conflicting_bindings`），与数组顺序无关；提示词内联构造 |
| `conflict_confirmation.py` | `MemoryConflictService`：`collect_candidates`/`decide`（两阶段，LLM 在事务外）、`park`（建案例+入队问题任务，幂等）、`publish_question`（通知）、`enqueue_reply_jobs`（回合入口入队）、`apply_decision`（版本/过期复核后经 `MemoryWriteService`/`Forget` 落库） |
| `memory_policy.py` / `memory_access_tracker.py` | 敏感度/读取/authority 策略；访问 touch（recency 去抖） |
| `projection.py` / `vector_projection.py` / `vector_bootstrap.py` / `embedding_provider.py` | markdown/json 落盘投影（可丢失）；pgvector 投影+fail-closed 校验；provider 工厂与运行时校验；`embed_batch` 批量推理（`aiive_embedding_batch_size` 控制并发/内存，单条 `embed` 载荷保持字符串不变） |

**其他记忆相关包**：`retrieval/`（lexical 检索索引代次：`retrieval_index_generations/_entries/_tokens/_runs` 表）；`forget/`（`concurrency.py` Forget×MemoryWrite 共享/排他锁协议、`content_scope.py` Selector→内容范围解析、`content_scrub.py` 逐表 Scrub/对象删除/Verify、`fingerprint.py` 内容指纹、`phase_a_shield.py` 防再摄取盾牌、`selector_normalizer.py`、`visibility_service.py`、`reconcile_service.py`）；`retention/`（`engine.py` RetentionEngine、`config.py`、`maintenance_lease.py`、`safety_predicates.py`、`vacuum.py`）。

**Forget 来源 Event 隔离（隐私闭环）**：`MemoryEvidence.source_event_id` 在 `_write_evidence_batch()` 写入时同步持久化到 `ContentProvenanceRef`（迁移 `f1a2c3d4e5b6` 回填历史数据、幂等、无 DDL）；`ForgetVisibilityService` 对 Event 追加「所属 TurnRecord 被遗忘」「作为被遗忘 MemoryRecord 来源」两类屏蔽，`is_tombstone_blocked_reingestion()` 沿 Provenance 拦截再提取，`can_audit_read()` 多 Tombstone 冲突 fail-closed；`phase_a_shield.py` 为有界显式 memory_ids 立即写来源 Event 实体 Shield（宽选择器不枚举、读取侧校验），Cascade 持久化来源 Event Tombstone；`handlers_forget.py::_try_generate_summary()` 用统一可见性规则在 50 条上限**之前**过滤，新 Summary 的 `source_event_ids`/`source_turn_ids`/`source_hash` 仅取自允许来源；`_scrub_batch()`/`_scrub_wide()` 对 `memory_only` 保留来源 Event 原文；`_verify_source_event_integrity()` 校验屏蔽覆盖/mode 内容语义/新 Summary 不引用被屏蔽 Event，无法证明则不落严格 `verified`。测试：`tests/integration/backend/test_phase6a_forget.py`。

**Forget × MemoryWrite 并发与拒绝路径隐私（2026-11-05）**：`write()` / `write_batch()` 在事务内先取 `pg_advisory_xact_lock_shared(FORGET_LOCK_NAMESPACE, FORGET_LOCK_KEY)`，排他锁的唯一入口是 `execute_phase_a_shield()`（API / Agent Tool / `forget()` / 内部调用全覆盖，实现在 `forget/concurrency.py`），取 `pg_advisory_xact_lock`（独立双 int4 命名空间，与 `_compute_lock_id` 的 bigint 键不冲突；锁序「全局 → Memory Key」；READ COMMITTED 前置校验，非 READ COMMITTED fail-closed）。统一防重抽入口 `_is_reingestion_blocked()` 覆盖 evidence/source_event_ids/source_turn_record_id/source_turn_id/RunContext 来源，**先于 Gate Reject 的 `_persist_proposal` 与强制决策/Reinforce/Merge/Supersede** 执行，命中即整条 Proposal 拒绝且不落 `memory_proposals` 原文。测试：`tests/integration/backend/test_forget_write_privacy.py`（15 用例）、`tests/integration/pg/test_pg_forget_write_concurrency.py`（11 用例，含 `handle_forget` / REST / 直接调用 / `forget_old` 同事务）。

**Forget 防重抽闭环 / Mode-Selector 契约 / Turn ID 一致性（2026-11-05）**：`is_tombstone_blocked_reingestion()` 同时检查 active Shield（实体 Event/Memory/Turn + thread/time_range/scope/canonical_key/all_user_data，应用 cutoff）与 `Tombstone.block_reingestion`，`blocked_target_ids(..., include_tombstones=False)` 将 Shield 与可见性 Tombstone 解耦；`MemoryWriteService.write()` / `_write_single_in_transaction()` 对混合 Evidence 改为 fail-closed（任一来源被屏蔽即拒绝整个 Proposal，不写 Evidence/Provenance）；`selector_normalizer.validate_selector_combination()` 作为 API/Tool/Phase A 共用矩阵（memory_only 仅 memory_ids/canonical_key/scope，history_only 仅 thread/turn_ids/event_ids/time_range，且只允许一种选择器）；`handlers_forget._normalize_turn_tokens()` 统一 TurnRecord.id/turn_id 语义，`_scrub_event_turn_targets()` 清理全部子 Event 并仅在真实清理后置 `content_purged`；`_verify_source_event_integrity()` / `handle_forget_verify()` 要求持久化 Tombstone 同时具备 block_visibility/block_reingestion，并校验 Turn 子 Event 的长期 Tombstone。

**记忆数据流**：
- 写入：`tools/remember_or_update` / chat 收尾入队 `memory_extraction` → `worker/outbox_handlers.handle_memory_extraction` → `MemoryWriteService.write_batch` → conflict_resolver → memory_store + lineage + 投影入队（vector/markdown/core_memory refresh 均为独立 outbox job）
- 召回：每轮 `ContextAssembler._unified_recall` → `AutomaticRecallEngine`（Exact + Dense + BM25，Recent Episode 已并入统一排序）→ `recall_fusion` → `MemoryRecallPack` 注入上下文
- 图谱写入：`memory_records.graph_facts` → `MemoryMutationExecutor.enqueue_projection` 入队 `memory_graph_refresh` → `handle_memory_graph_refresh` → `GraphProjectionService.refresh` → `graph_entities`/`graph_relations`
- 图谱读取：`ContextAssembler._load_agent_context` 在 `UnifiedRetriever` 之后调用 `_expand_relations` → `GraphExpansionService.expand` → 与召回共享 `retrieved_memory` 动态预算，注入“时序关系（图谱检索证据）”块
**Forget Outbox/Turn/Event/Task 一致性（V62.4，2026-11-05）**：新增 `worker/outbox_payload_contract.py`（job_type 正文/引用/幂等字段契约），Scrub/Verify/Handler 共用；`outbox_handlers.py::handle_memory_extraction` 在 LLM 前与写入前双重检查 `_extraction_blocked_reason()` 并收敛 IngestionRun；goal/reminder Handler 识别 `forget_content_redacted`。`content_scope.py::build_scope` 对 Turn 子 Event 应用 cutoff/time_range、独立维护六类 Task 子记录 ID；`content_scrub.py::unknown_reference_details` 先按目标 ID 文本命中和范围确定候选再 fail-closed 检查异常数组元素。
**Forget Outbox 精确关联与执行授权（V62.5，2026-11-06）**：`content_scope.py::_discover_outbox_jobs` 按 `id` keyset 分批（500 行）扫描 Outbox，改用 `outbox_payload_contract.job_reference_ids()` 的结构化引用做精确集合交集：Event/Turn/Memory/子记录/trace 为强关联（即使 Job 创建于 cutoff 之后仍清理），仅 Thread/父 Task 的弱关联必须落在 cutoff 与选择器范围内；删除 `operation_id.contains()` 与 `CAST(payload AS Text).like()`，`operation_id_tokens()` 按冒号拆 token 做整段精确相等。新增 `worker/outbox_execution_auth.py`：独立连接取 session-level `pg_advisory_lock_shared`，与 Phase A 的 `pg_advisory_xact_lock` 排他锁互斥，覆盖 LLM 调用与结果提交，`refresh_claimed_job()` 重新校验 status/claim_token/locked_by/lease/最新 payload/`forget_content_redacted`；`handle_memory_extraction`（要求 Job 行必须存在）、`handle_goal_event_dispatch`、`handle_goal_trigger_decision`、`handle_reminder_delivery` 全部接入。`redact_job_payload()` / `payload_has_content()` 递归支持 dict / list / 嵌套 list / scalar，顶层 List 同样清理；无法完整解析引用的 Job 写入 Verify `warnings`。
**Forget Outbox 来源守卫与执行授权全覆盖（V62.6，2026-11-06）**：新增 `worker/job_source_guard.py`（`guard_job_sources_visible`：严格 claim → 类型化来源解析 → Shield/Tombstone 检查，失败 `forget_source_blocked`），13 个内容/派生 Handler 接入 `@with_execution_authorization`；`execute_phase_a_shield` 取排他锁前 `release_execution_authorization()`、提交后 `resume_execution_authorization()`（ConflictReply/AgentTask/ForgetTool 嵌套不死锁）；`refresh_claimed_job` 收紧为 running + token + owner + lease 严格匹配，unlock 失败或返回 false 时 invalidate 连接。`ContentScope` 增加 `tool_operation_ids` 并把 `conflict_case_ids` / `tool_operation_ids` 纳入 Outbox 精确关联；`retrieval_index_refresh` 按 `source_type` 映射 `source_id`；`_add_ids` 异常结构标记 unparseable；`COMMON_CONTENT_FIELDS` 移除 `trigger` 并按 job_type 重分类 `state/plan/progress/details`；`EvidenceCollector` 采集证据时过滤被 Shield 覆盖的 Task/Action/Job。

**Forget 范围冻结与全承载 Verify（V62.3，2026-11-05）**：`build_scope` 对直接记录应用 Phase A cutoff（Event/Turn/Memory/Task/Document/WorkingState 等），派生记录按 Provenance/JSON 成员清理；`ContentScope` 新增 Task 子记录集（time_range 按子表时间命中并局部清理父 Task）、conflict/recall/retrieval/outbox/trace 范围；`retrieval_entry_ids` 纳入 segment/epoch/Summary/Checkpoint，Scrub 删除 `retrieval_index_tokens` 并置 `is_current=false`，`RetrievalIndexManager.fetch_entries_by_ids` 过滤 `is_searchable`；`SCRUBBED_FIELDS ⊆ VERIFIED_FIELDS`（各 132 项）由测试约束，并对每个非删除字段逐项注入残留验证；PostgreSQL 另有 6 用例覆盖 cutoff/派生/Task 子记录/辅助表/未知结构/真实检索召回/字段残留，未知引用结构只统计本次范围并 fail-closed。新增 threads.title、agent_task_watches、desktop_action_receipts、conflict/recall/retrieval/outbox（含无 trace 的 operation_id 关联）。

**Forget 宽范围内容矩阵与完整性证明（V62.2，2026-11-05）**：矩阵见 `docs/architecture/forget_content_matrix.md`。`forget/content_scope.py::build_scope` 把 Selector 解析为 thread/time/all/canonical/scope/turn/event/memory 的真实范围；`select_json_array_members`（PG jsonb_array_elements_text / SQLite json_each，批量分片）替换 Summary/Checkpoint 的标量 IN。`forget/content_scrub.py` 逐表 redact Memory/Proposal 五字段/Evidence span/Maintenance/CoreBlock/Retrieval、Summary 10 字段、Checkpoint 8 字段、Compaction、Working/Context/LLMCall/Task/Artifact/Attention/Inbox、Task Runtime 全表、Knowledge Document/Chunk/Vector；对象引用在 DB 事务内解除并登记 `forget_actions(action_type='delete_object')`，COMMIT 后删除，共享对象跳过，失败可重试。`verify_scope` 重新读库与对象存储，逐表残留/未知 JSON/对象动作任一失败 → `failed_retryable` 且 Shield 保持 active；全部通过才 `verified_with_coarse_purge`（宽）/`verified`（窄）。

- 遗忘：`forget` 工具 → `MemoryWriteService.forget` 起 Saga → `worker/handlers_forget` 五阶段（cascade→rebuild→purge→verify→reconcile），tombstone+shield 保证 fail-closed
- 冲突待确认：`handle_memory_extraction` Phase B2 → `collect_candidates`（短只读会话）+ `decide`（无会话 LLM 裁决）→ 需确认时 `write_batch` 只写 `memory_conflict_cases` + `memory_conflict_question` job（不写记忆/图谱）→ 用户回复 → `memory_conflict_reply` → `apply_decision` → `MemoryWriteService.write(decision=...)` / `forget`

### 3.6 `tools/` — 工具注册表与执行层（核心枢纽）

V2 新增：`base.py`（统一类/Context/取消/结果）、`executor.py`（协调与环境适配器）、`core/function_spec.py`（非执行控制契约）。数据库迁移 `e6f90123b405`；Node 取消实现 `apps/desktop/src/node-host/cancellation.mjs`。

| 文件 | 职责 / 关键符号 |
|---|---|
| `registry.py` | ToolDefinition、CapabilitySafetySchema；仅注册 BaseTool；catalog/search/definition/snapshot/scoped；execute/execute_approved/execute_brokered 仅转交 ToolExecutor；完整定义指纹包含取消能力、幂等/对账与有效超时 |
| `builtin_tools.py` | register_builtin_tools 组合全部领域工具类；_build_safety/require_ctx；DatabaseTool 通过执行适配器获得实际执行线程内事务；无 db_handler 或函数 Handler 注册 |
| `builtin_shell.py` / `local_shell.py` | 本机 Bash（`run_shell`，常驻核心）：`RunShellTool._run` → `run_bash`（真实 bash 子进程，`resolve_bash` 按 配置→PATH→Git Bash 路径 探测，找不到返回 `shell_unavailable` 且不回退 cmd/powershell）；stdout/stderr 由 `_pump` 线程边读边写 `StreamingLog`（容量 `shell_max_log_bytes`，默认 8 MiB），内存只留 `shell_output_preview_chars` 预览（输出未超过预览长度时不保留日志文件），结果含 `stdout_bytes`/`capture_truncated`/`stdout_log`/`next_offset`/`next_char_offset`，日志不可用时退化为有界内存并标 `log_error`；超时 `_terminate_tree`（POSIX 进程组 / Windows `taskkill /T`）；`isolated_env` 仅透传白名单变量 |
| `shell_policy.py` | `classify_shell_command`（只读白名单 + 复合操作符拦截 + git 子命令细分 + 网络命令识别）→ `ShellVerdict(read_only, uses_network, reason)`；`shell_path_violations`（命令内路径须落在 `allowed_roots`，越界 block；`$VAR` 等动态路径降级审批）；供 `control/task_policy.py` 与 `runtime/policy_engine.py` 决定放行/审批/联网拒绝 |
| `tool_validation.py` | `build_tool_args_model` L150（`create_model(strict=True, extra="forbid")`）；`validate_tool_params` L340 返回可重试 `error_payload()` |
| `operation_executor.py` | `enqueue_tool_operation` L89（幂等键=sha256(turn_record_id\|tool_call_id\|capability_id\|params_hash)）；`handle_tool_operation` L219（`with_for_update` fencing+execution_token） |
| `safe_delete.py` | 全仓唯一合法删除入口：`SafeDeleteScopeRegistry` L16、`safe_delete` L126（scope 白名单+符号链接+危险路径；trash/quarantine/hard_delete_for_test_only） |
| `forget_tool.py` | `ForgetTool` / `ForgetStatusTool`（Phase 6A） |
| `langchain_adapter.py` | ToolRegistry → LangChain `StructuredTool` 桥（闭包注入 RunContext）；description 与 parameters 均消费 `core/function_calling.py::function_definition`，安全描述在该函数统一生成 |

**内置工具类的领域拆分（`builtin_*.py` 维护业务方法，`register_builtin_tools` 统一构造工具实例与有效定义）：**

| 领域模块 | 类工具对应的 capability_id |
|---|---|
| `builtin_basic.py` | `echo` |
| `builtin_reminders.py` | `schedule_reminder`、`remind_alert`、`confirm_reminder`、`snooze_reminder`、`list_tasks`、`cancel_task`、`dismiss_notifications`、`show_notifications` |
| `builtin_memory_write.py` | `remember_or_update`、`run_memory_maintenance` |
| `builtin_memory_recall.py` | `memory_search`、`memory_timeline`、`memory_event_log`、`history_search` |
| `builtin_files.py` | `safe_delete`、`read_text_file`（V51 分页：`offset`/`limit`/`max_chars`/`char_offset`，返回 `total_lines`/`total_chars`/`lines_read`/`line_range`/`char_range`（行内续读窗口，左闭右开）/`next_offset`/`next_char_offset`/`has_more`/`hint`；**流式逐行扫描，无整文件大小上限**，超长行按 1M 字符切为续行；允许根目录为 `~/Documents` + 工具输出目录，`realpath` 后做包含判断，符号链接与 `..` 逃逸一律拒绝） |
| `builtin_knowledge.py` | `read_document`、`ingest_document`、`reindex_document`、`search_knowledge` |
| `builtin_web.py` | `web_search`、`fetch_web_page` |
| `builtin_mcp.py` | `search_mcp`、`install_mcp_sandbox`、`plan_capability` |
| `builtin_selfdev.py` | `get_runtime_identity`、`create_selfdev_plan`、`apply_patch_to_inactive_slot`、`promote_slot`、`rollback_slot` |
| `builtin_runtime_state.py` | `query_rhythm`、`query_attention`、`update_working_state` |
| `forget_tool.py`（同属内置工具实现，非 `builtin_*` 命名） | `forget`、`forget_status` |

**统一执行**：三个入口共享 ToolExecutor 校验与执行。DirectAdapter、TurnOperationAdapter、DesktopAdapter 保留实际环境边界；Task 仍先经 CapabilityBroker / Scope / Approval / Resource Lock。取消与迁移见 [Tool System V2](architecture/tool-system-v2.md)。

**38 个内置工具清单**（由 `builtin_tools.py::register_builtin_tools` 注册，业务实现位于上表领域工具类）：
基础：`echo`；本机 Shell：`run_shell`；提醒/任务：`schedule_reminder`、`remind_alert`、`confirm_reminder`、`snooze_reminder`、`list_tasks`、`cancel_task`、`show_notifications`、`dismiss_notifications`；记忆写入：`remember_or_update`、`forget`、`forget_status`、`run_memory_maintenance`；记忆召回：`memory_search`、`memory_timeline`、`memory_event_log`、`history_search`；文件：`safe_delete`、`read_text_file`、`read_document`；知识库：`ingest_document`、`reindex_document`、`search_knowledge`；联网：`web_search`、`fetch_web_page`；MCP：`search_mcp`、`install_mcp_sandbox`、`plan_capability`；自进化：`create_selfdev_plan`、`apply_patch_to_inactive_slot`、`promote_slot`、`rollback_slot`、`run_selfdev_repair`；节奏/注意力：`query_rhythm`、`query_attention`；WorkingState：`update_working_state`。
动态补充：桌面节点 14 个 `desktop_*` 能力（`desktop/protocol.py::DESKTOP_CAPABILITIES`）+ MCP 桥接工具（`mcp/bootstrap.py`）。

Main Agent 可直接调用 `get_runtime_identity` 核对已加载的代码和 Prompt、活动槽位指针、版本和重启状态。`fetch_web_page` 可接收 `url`、`offset`、`max_chars` 和 `expected_content_hash`，用返回的 `next_offset` 和 `content_hash` 续读。正文经过工具结果预算限制，搜索预算由 `web_search` 单独维护。Worker 在任务授权范围内发现并使用同一实现。

消息时间来自持久化事件。模型输入及 ContextSnapshot 使用带偏移的 ISO 8601 和已验证的时区名，缺少可信时区时使用 UTC。Worker 的 Task Context 使用 `temporal`、Action 和 Signal 时间描述执行过程。

### 3.7 `skills/` 与 `mcp/` 与 `selfdev/`

- `skills/catalog.py`：`SkillDefinition` L10（`as_dict(include_instructions=False)` L23）；`_DEFINITIONS` L35-92（4 个：document_processing/web_research/knowledge_base/mcp_management）；`list_skills()` L100、`get_skill()` L108；指令文本在 `skills/builtin/<id>/SKILL.md`。被 `task_runtime/tools.py:43`、`task_runtime/context_assembler.py:111`、`api/routes_skills.py` 使用。
- `mcp/`：`discovery.py`（`_BUILTIN_CATALOG` L61-110、`search_mcp_candidates` L113、`allowed_npm_packages` L193）；`capability_planner.py`（`plan_from_goal` L118、`_compute_risk` L170）；`installer.py`（`SANDBOX_ROOT` L39=`<repo>/.data/mcp_sandbox`、`install_to_dir` L169（装到指定/版本化目录，供升级）、`install_sandbox` L253、`run_smoke` L375（`auto_activate=False` 只到 verified））；`runtime_client.py`（`MCPRuntimeClient` L361、每能力长驻 `_SessionWorker`、`get_runtime_client` L534）；`bootstrap.py`（`register_capability_tools` L121 untrusted 包装、`capability_tool_ids` L195、`registered_tool_ids` L208、`unregister_capability_tools` L227、`activate_capability_tools` L243、`restore_active_capabilities` L283 启动恢复）；`builtin.py`（`ensure_builtin_mcp_capability` L83、`BUILTIN_MCP_TOOLS` L17-57）；`builtin_server.py`（FastMCP stdio server，3 工具）。
- `capability/`：`states.py`（`CapabilityState` L22、`LIFECYCLE_TRANSITIONS`、`ensure_transition`——非法转换抛 `InvalidCapabilityTransition`）；`lifecycle.py`（`CapabilityLifecycleService` L143：`status/verify/probe/enable/disable/upgrade/rollback/uninstall/audit/reconcile`，进程内 `_capability_lock` L75 + DB `FOR UPDATE`，生命周期元数据写 `definition["lifecycle"]`，历史有界 20 条）。
- `selfdev/`：`trusted_core.py`（`TRUSTED_CORE_PREFIXES` L9-23，13 条受保护路径，fail-closed）；`planner.py`（LLM 生成 patch plan+逐条校验；`plan(..., context=, previous_plan=, failure_feedback=)` 复用同一提示词注入只读代码与真实测试错误）；`project_reader.py`（`ProjectReader`：仓库范围内只读、有界检索/读取，拒绝密钥与 `.data/runtime/slots`；`format_context_for_prompt`）；`patch_executor.py`（`apply_to_inactive`：复制活跃槽位基线→应用）；`targeted_test_runner.py`（按变更文件前缀匹配测试，frontend 变更跑 `npm run build`）；`repair_loop.py`（`SelfDevRepairLoop`：读码→规划→应用→定向测试→有限修复→安全门→可选晋升；`patch_fingerprint` 去重、`persist_repair_run` 落库；`run` 先取 `RepairLock`（占用时返回 `repair_busy`）→ `recover_interrupted` 恢复上次中断 → 闭环，失败走 `_abort` 回滚候选槽位）；`repair_guard.py`（`RepairLock`：`O_EXCL` + owner token，只有持有者能释放、持有进程存活时绝不抢占、进程死亡后可接管；`CandidateSlotGuard`：`capture_baseline` 记活跃槽位版本+指纹、`mark_not_promotable`/`mark_promotable` 写 `slots/<X>/candidate_state.json`、`restore` 整树回滚并复核指纹；`RepairJournal`：`runtime/selfdev/runs/<run_id>.json` 阶段快照（随槽位 runtime 目录，无基线时不写）+ 7 天终态清理；`recover_interrupted`：跳过存活持有者，按日志回滚/隔离，状态只写 `interrupted*`）；`promote_rollback.py`（health check + 安全门后切活跃槽位指针；与 `release_manager.promote` 共用 `evaluate_promotion_gate`，无生产调用方）；`improvement_evidence.py`（`EvidenceCollector`：只读采集任务/Action/死信/修复失败/Eval 失败，`normalize_signature` 归一错误签名后聚合；单次出现、单次瞬态故障与超量组被确定性丢弃，`is_transient` 识别超时/连接重置/限流等）；`improvement_discovery.py`（`ImprovementDiscovery.run`：事件游标→无新证据不调模型→一次调用产出候选→`validate` 校验证据 ID/次数/验收标准→`uuid5(dedupe_key)` 幂等落 `selfdev_requests`（`candidate_pending/accepted/rejected`）；`accept` 复用 `SelfDevRepairLoop` 且固定 `promote=False`；`_ensure_system_thread` 保证进度事件可落）。**复用 `selfdev_requests`，不新增表。**

### 3.8 `worker/` — Outbox 事务队列 + 调度守护

| 文件 | 职责 / 关键符号 |
|---|---|
| `outbox_worker.py` | `OutboxWorker` L47：`claim_one` L69（skip_locked+双重 lease+claim_token）、`enqueue` L152（allowlist 强校验）、`poll` L182、`_dispatch_one` L218；终态 `_finalize_job` L366 / 重试 `_retry_later` L405 / 死信 L519 / forget 阶段死信 L677 |
| `handler_registry.py` | `HandlerRegistry` L10：job_type→handler + schema_version 白名单 |
| `outbox_dto.py` | `HandlerOutcome` 枚举 L16（COMPLETED/RETRY_LATER/NON_RETRYABLE/RETRYABLE_ERROR/CLAIM_LOST/CONTINUE）；`ClaimedJob`/`HandlerResult`/`ActiveClaim`；`FencingViolationError` L102 |
| `outbox_handlers.py`（100KB） | 装配 `register_all` L1398（27 类 job_type，schema_version=1；含 `memory_conflict_question` / `memory_conflict_reply` / `memory_conflict_cleanup` / `improvement_discovery` / `goal_trigger_decision`→`worker/handlers_goal_triggers.py` / `goal_event_dispatch`→`worker/handlers_goal_events.py`）；`handle_memory_extraction` L106、`handle_reminder_delivery` L350、`handle_core_memory_refresh` L617、`handle_memory_vector_refresh` L639、`handle_memory_markdown_project` L664、`handle_retrieval_index_refresh` L697、`handle_memory_maintenance` L1165、`handle_segment_sealing` L1622、`handle_epoch_rollover` L1961、`handle_epoch_checkpoint` L2055 |
| `handlers_forget.py`（91KB） | 遗忘 Saga：`handle_forget_cascade` L160、`handle_forget_rebuild` L880、`handle_forget_purge` L1433（`_scrub_wide` L1745 委托 `forget/content_scrub.py`）、`handle_forget_verify` L1977、`handle_forget_reconcile` L2169；`_try_generate_summary`（统一可见性规则、先过滤后 50 上限）、`_verify_source_event_integrity` L1863（来源 Event 屏蔽覆盖/mode 内容语义/新 Summary 引用校验）、`_scrub_batch` L1603 / `_scrub_wide` L1745（逐表矩阵；对象删除在 COMMIT 后执行）；`BATCH_SIZE=200` |
| `handlers_retention.py` / `handlers_agent_tasks.py` | `handle_retention_cleanup` L27 分批驱动 RetentionEngine；`handle_agent_task_run` L16 驱动 PersistentTaskRuntime |
| `handlers_task_terminal.py` | 领取 `main_agent_task_terminal`，批量暂存同线程事件，等待前台收口或调用 `TurnExecutionService` 唤醒 Main Agent |
| `handlers_knowledge.py` | `handle_knowledge_maintenance` L29：扫描→分批清理→commit，无进展时 COMPLETED(partial) 而非空转；`MAX_MAINTENANCE_BATCHES=5` |
| `handlers_improvement.py` | `handle_improvement_discovery`：改进候选发现的 Outbox 入口（`discovery` 参数仅供测试注入）；模型调用在事务外，`llm_failed` 返回 RETRYABLE_ERROR 且不推进水位，非法输出记 COMPLETED 不重试 |
| `handlers_conflict.py` | 冲突闭环两个 Handler，均按"短事务读快照 → 事务外 LLM → 短事务落库"：`handle_memory_conflict_question`（生成澄清问题并写 `notification_created`，状态 pending→asking）、`handle_memory_conflict_reply`（解析回复后调 `MemoryConflictService.apply_decision`） |
| `scheduler_daemon.py`（27KB） | 模块级 `scheduler` L33；`start_daemon` L90（11 个周期 job；含 `improvement_discovery_scanner` 6h 窗口、V51 `tool_output_cleanup` 每 5h 清理过期工具日志）；`schedule_outbox_poll` L149；`_poll_tool_operations` L193（独立线程防饿死）；`_agent_task_scanner_job` L216（stale run 恢复/锁过期/watcher/审批过期；V50 追加 `GoalService.scan_due_reminders()` + `GoalTriggerService(db).scan()` 确定性触发扫描）；`_idle_scanner_job` L263；`_forget_reconcile_scanner_job` L423；`_conflict_expiry_scanner_job`（冲突案例 TTL 清扫，`enqueue_conflict_cleanup_job` 按小时窗口幂等入队）；`enqueue_maintenance_job` L453、`enqueue_retention_job` L509、`enqueue_knowledge_maintenance_job`、`knowledge_needs_maintenance`、`_knowledge_maintenance_scanner_job`（在途判定只认 pending/running；DB 侧不一致即时入队 + 每日对象对账；终态任务不阻塞，补跑分配 `#n` 后缀 operation_id） |
| `outbox_heartbeat.py` / `job_types.py` / `task_worker.py` | 租约续期线程 + `ActiveClaimRegistry`；`ENABLED_OUTBOX_JOB_TYPES` allowlist（`GOAL_TRIGGER_JOB_TYPES` = `goal_trigger_decision` + `goal_event_dispatch`）；到期提醒原子入队 `reminder_delivery`（SKIP LOCKED 选行；投递构造、幂等与状态推进统一走 `runtime/reminder_outbox`） |

### 3.9 `task_runtime/` + `control/` — 持久任务与执行边界

- `task_runtime/runtime.py`：`PersistentTaskRuntime.run` L43、`_dispatch_ready` L262、`_complete` L346、`_budget_issue` L425（LLM 只提案不执行，Broker 统一派发）
- `task_runtime/repository.py`：`TaskRepository` 唯一写入口：`create_task` L121、`transition_task` L185、`append_event` L217、`checkpoint` L265、`enqueue_run` L310、`start_run` L329、`create_action` L400、`ready_action` L481、`cancel_task` L487、`send_input` L526、`detail` L570；`recover_stale_tasks` L660 / `reconcile_queued_tasks` L704（scheduler 调用）；commit 后 WS 广播 L46（SAVEPOINT 水位防幽灵消息）
- `task_runtime/tool_injection.py`：`WORKER_RESIDENT_CAPABILITIES`（L0 常驻清单）、`FULL_INJECTION_MAX_TOOLS=12`、`discovery_state/record_search/record_definition/merge_state`（只存 id + 指纹）、`build_tool_view`（执行视图与发现视图分离，`in_scope` 标注；loaded 按当前注册表重建，`definition_changed`/`unavailable` 不返回旧 Schema）
- `task_runtime/agent_executor.py`（`decide` L31，JSON 修复解析）、`context_assembler.py`（L20，绝不加载会话 raw history；`_bounded_value` 超限降级 sha256+preview；`snapshot` 输出 `tools.*` 而非全量 capabilities）、`tools.py`（`build_main_agent_registry`：主 Agent 固定面为 delegate/status/cancel/input/list_skills、Thread 附件读取，以及 get_runtime_identity、web_search、fetch_web_page、提醒的创建/查询/取消/确认/延期、memory/history 检索与 forget）、`router.py`、`state_machine.py`、`resource_locks.py`（`ResourceLockService` L30，固定顺序获取防死锁）、`evidence.py`（`EvidenceStore` L30 内容寻址）、`watchers.py`（time/file/node 三类，`wake_node_tasks` L95）、`worktree.py`（Git 隔离）、`schemas.py`
- `task_runtime/goal_plan.py`：`GoalPlan`（status/summary/deadline/timezone/acceptance/steps/current_step_id/revision/reminder/missed_streak）、
  `GoalStep`（id/kind/status/depends_on/acceptance/schedule/requires_evidence/evidence_refs/attempts/missed_count/next_trigger_at/approved_at，
  以及 V50 触发字段 trigger/trigger_count/last_trigger_key/last_trigger_at/armed_at/expired_at/cooldown_until/opportunistic_hits/last_message_key）、
  `GoalStepKind`（autonomous/interactive/approval_required）、`GoalStepStatus`（pending/ready/running/waiting_user/waiting_time/done/failed/skipped/missed）、
  `TriggerKind`（once_at/recurring/window_once/event_condition/opportunistic）、`TriggerRule`（at/start/end/frequency/weekday/time/timezone/until/event_types/match/cooldown_hours/max_per_day/max_per_week/evaluate_on_step_done，`validate_shape` 逐 kind 校验）、
  `timezone_for`、`next_occurrence`、`trigger_from_schedule`/`trigger_of`（旧 `schedule` 归一化为 TriggerRule，向后兼容）、`next_time_trigger`（唯一的日历排期实现，旧 `next_occurrence` 委托给它）、`dependencies_met`、`next_runnable_step`（READY 优先；interactive 与显式 trigger 步骤都不按时间自动起跑，后者只由触发扫描器置 READY）、`upcoming_steps`、`plan_complete`、`summarize`。
- `task_runtime/goal_service.py`：`GoalService` 唯一目标写入口：`attach_plan`（提案，落 task_state["goal"]+checkpoint）、
  `confirm/reject/pause/resume/end/modify`、`start_step`（交互步骤用户开始）、`approve_step`（approval_required 审批）、
  `on_run_started`（无步骤返回 False，运行时不调 LLM）、`on_step_finished`（证据校验/推进/完成）、`on_step_awaiting_user`、
  `on_watch_due`（到期结算 + 下一场排期）、`schedule_pending_watches`/`cancel_watches`、`scan_due_reminders`（沉默提醒，确定性扫描）、
  V50 触发入口：`save_plan`（决策改计划后回写）、`begin_step_from_trigger`（规则触发起跑：校验 ACTIVE/依赖/审批 → ready → queued + `enqueue_run` + checkpoint `goal_step_triggered`）、
  `mark_step_waiting_user`（LLM 判定需用户输入时只阻塞该步，要求目标 ACTIVE）、`complete_goal`（校验 `plan_complete` + 证据，且任务必须处于 BLOCKED_*/QUEUED，再走完状态机到 SUCCEEDED）、
  V58 `answer_step_question`（用户回复关联入口：审批步骤直接 `step_requires_approval` 拒绝；`answer` 走 `send_input` 记录回答 + `waiting_user→ready` + 入队；`modify_plan` 复用 `modify`；`reject` 标记 skipped 并写 `goal_step_answered`）。
  `modify` 的 `_copy_step_state` 会保留全部 V50 触发状态（trigger_count/last_trigger_key/armed_at/cooldown_until/opportunistic_hits 等），避免改计划后重复触发。
  `modify` 区分执行内容（title/kind/acceptance/depends_on/requires_evidence）与调度时间：内容变化清空状态/证据/审批并递归失效下游（`dependency_changed:<dep>`），仅改时间保留已完成步骤；运行中拒绝（`goal_running`）。
  `approve_step`/`start_step`/`on_run_started` 均校验依赖（`step_dependencies_unmet`），审批不绕过计划顺序；`approve_step` 写 `goal_step_approved` checkpoint。
- `task_runtime/goal_triggers.py`（V50，纯函数、无 DB）：`TriggerEvent`（thread 事件 / 步骤完成事件）、`TriggerFiring`（`key`/`reason`/`fired_at`/`next_trigger_at`）、`arm_rule`（首次装载 armed_at）、
  `match_event`（事件类型 + payload 子集匹配）、`_within_caps`（日/周频率上限）、`_latest_occurrence`（时区感知的最近一次日历落点）、`evaluate_rule`（返回**稳定幂等键**：`once_at:<iso>`、`recurring:<iso>`、`window_once:<start>:<event_id>`、`event_condition:<event_id>`、`opportunistic:<event_id>`）、`expiry_of`（window_once 到期未满足 → `window_once_expired:<start>` 稳定键）、`TriggerExpiry.key`（过期也要一次决策）。
  所有触发都要求「有真实事件或已定义评估时机」，绝不做无条件周期 LLM 调用。
- `task_runtime/goal_trigger_service.py`（V50）：`GoalTriggerService.scan(now, limit)` 在 scheduler 里确定性扫描 ACTIVE 目标（QUEUED/BLOCKED_*，跳过运行中）；逐步骤 `trigger_of` → 已完成/运行中/依赖未满足跳过 → `arm_rule` → `expiry_of`（MISSED + `expired_at`）→ `evaluate_rule` → `_fire`：写 `goal_trigger_fired` AgentTaskEvent（`dedupe_key=trigger:<operation_id>`）+ 入队 `OutboxJob(job_type=goal_trigger_decision, operation_id=goal_trigger:<task>:<step>:<sha1(key)[:16]>, trace_id=uuid5(operation_id))`。事件来源：线程 `Event`（排除自触发类型）与 `goal_step_completed` 任务事件；V53 新增 `dispatch_event(event)`：由 `goal_event_dispatch` 作业驱动，按事件类型 + 目标关联（线程级/全局）+ 规则条件确定性匹配活动计划，逐目标提交，无匹配时不产生决策。
- `task_runtime/goal_events.py`（V53）：`GoalEvent`（event_id/event_type/source/payload/occurred_at/thread_id）、`publish_goal_event`（事件 → `OutboxJob(goal_event_dispatch, operation_id=goal_event:<source>:<event_id>)`，重复发布返回 None，载荷裁剪到 2000 字符）、`has_active_goal_subscribers`（无活跃目标直接丢弃，不制造 Outbox 噪声）、`event_from_job_payload`（消费者还原事件视图）、`publish_task_terminal_event`（任务终态；目标自身任务不发布，避免自激）。事件类型：`task_completed` / `task_cancelled` / `knowledge_maintenance_completed|failed` / `selfdev_repair_completed|failed`（未知类型直接拒绝）。
- `worker/handlers_goal_events.py`（V53）：`handle_goal_event_dispatch` 从载荷还原事件 → `GoalTriggerService.dispatch_event` 确定性匹配 → COMPLETED（`goal_event_matched:<n>`）；载荷不合法 → NON_RETRYABLE；异常 → RETRYABLE_ERROR 交给 Outbox 重试。
- `task_runtime/goal_decision.py`（V50）：`GoalDecisionEngine.context`（目标/步骤/依赖/触发原因/证据/相关记忆/近期对话/当前时间）→ `messages`（system + user，system 只进 Trace 不进聊天）→ `decide`（复用 `default_llm_client`，json_mode）→ `parse`（json_repair 兜底）→ `validate`（服务端复核 action/步骤状态/依赖/审批/证据，LLM 不能绕过）→ `apply`（先校验 `step.last_trigger_key`，过期决策返回 `stale_trigger`，再分发到 `GoalService`；主动消息在同一事务内写入，被拒不发消息、写失败整体回滚）。`_record` 写 `goal_decision` 事件（dedupe_key 幂等），`write_trace` 写 `ContextSnapshot`（含完整 system/历史/触发事件）+ `LLMCall` + `goal_trigger_decision` 事件。`decisions_today` 供每日硬上限。V57 幂等层：`decision_id_for(task_id, step_id, trigger_key)` 给出稳定决策标识（uuid5），`persist_decision` 把结构化决策写进 `AgentTaskEvent(goal_trigger_decision_recorded, dedupe_key=goal_decision:<id>)`，`load_persisted_decision` 读回决策 + 是否已应用，`mark_decision_applied` 写 `goal_trigger_decision_applied`（与计划变更、主动消息同一事务）；`apply(decision_id=...)` 让主动消息 ID 由决策标识派生而不是生成文案。
- `task_runtime/goal_questions.py`（V58）：待回答问题的唯一读写入口，复用 `agent_task_events` 表达生命周期——`record_question`（`goal_question_asked`，dedupe_key `goal_question:<id>`，payload 含 task/step/decision/trigger/message_event_id/expires_at）、`list_open_questions(thread_id)`（按线程取仍可回答的问题：状态由「是否有 resolved 事件 / 是否超 expires_at / 任务是否终态 / 目标是否 active / 步骤是否仍 waiting_user / 是否被同步骤新提问取代」推导；V59 新增 `_plan_snapshot`、`_invalid_reason`、`_superseded_ids`，失效原因写入 `PendingQuestion.invalid_reason`，恢复目标后仍有效的问题自动重新 open）、`load_question`（含已关闭状态，供幂等判定）、`resolve_question`（`goal_question_resolved`，带 user_event_id/answer/intent/outcome，一个问题只解析一次）、`mark_expired`（`goal_question_expired` 审计标记）、`render_questions_block`（有界上下文块，≤1200 字符）。question_id = `uuid5(task_id+step_id+trigger_key)`，与决策标识同源；有效期常量 72h，过期不需要调度器。
- `runtime/question_tool.py`（V58）：`answer_goal_question` 工具——只在当前线程存在未关闭问题时注册到单 Turn registry 快照（普通聊天不出现该工具），判定由本轮对话模型完成（不额外调用 LLM）。服务端守卫：无待回答问题 → `no_pending_question`；多候选且未给 question_id → `clarification_required`（绝不猜测绑定）；已关闭 → `already_answered`/`question_expired`；已失效（目标暂停/结束、步骤被修改或重置、被同步骤新提问取代）→ `question_stale` + reason，一律不改目标（hint 按 reason 分支：暂停说明恢复后原问题重新有效、步骤变化说明等新提问、被取代说明回答最新）；审批步骤 → `step_requires_approval`；成功则同事务写计划变更 + 解析事件，重复调用不改计划。`_user_event_id` 从 `ctx.source_event_ids` 或当前 turn 的 `user_message` 事件取幂等键。
- `runtime/proactive_message.py`（V50）：`ProactiveMessageService.post` 把主动消息写成 `TurnRecord(source=runtime_event, status=completed, turn_sequence=peek_next_turn_sequence)` + `Event(llm_response)`，与用户消息共用唯一时间线；检测到同线程有活跃租约的 running Turn 时抛 `ProactiveBlocked`，由 Outbox 重试，避免并发乱序。V57：`post(dedupe_key=...)` 时 turn_id 与 `Event.id` 都由 `uuid5(thread_id + dedupe_key)` 派生，先按 `Event.id` 幂等返回（`created=False`），因此同一决策重放不会插入第二条时间线消息，也不依赖生成文案。
- runtime/thread_lease.py（V57）：线程级 LLM 执行占用的唯一入口——`acquire_thread_lease(thread_id, owner_kind, owner_id, ttl, wait_seconds)`（条件更新抢占：租约过期或同 owner 重入才成功；每次尝试都是独立短事务，返回后不持有事务）、`renew_thread_lease`（fencing_token 必须匹配，否则返回 False 表示执行权已被接管）、`release_thread_lease`（使用调用方事务，与 Turn 收尾/决策应用同一提交；只把租约置为过期而不删行，保证 fencing 单调）、`lease_holder`（排障/测试）。owner_kind：`turn`（owner_id=turn_records.id）/ `goal_decision`（owner_id=稳定决策标识）。
- `runtime/turn_events.py`：`enqueue_turn_event` 默认向活跃 Turn 入箱，任务终态也支持空闲入箱。`dedupe_key` 唯一，线程积压上限 50，已有任务终态行受保护，满载时由 Outbox 保留待投递作业。`claim_pending_events` 每次最多领取 5 条。`record_task_status_reads` 记录本 Turn 对应任务的成功状态回执，`finish_task_terminal_events` 随最终答复收口，`expire_orphaned_task_events` 恢复过期领取。旧 Goal 事件继续使用 `mark_turn_handled` 及原 Outbox 决策兜底。
- runtime/proactive_tool.py（V54）：notify_user 只注册到单 Turn 的 registry 快照（不改 build_main_agent_registry 固定工具面），服务端按 turn_event_inbox.turn_record_id 授权——本 Turn 没有已领取事件时直接拒绝；消息由 ProactiveMessageService.post_in_turn 写入同一 Turn 的 Event(llm_response, payload.proactive=True)（稳定 uuid5(dedupe_key) 幂等），并通过既有 ws_manager 推送 new_message，工具返回后 Agent 继续原工具循环。
- runtime/agent_graph.py::_assistant（V54）：仅当最后一条消息不是未回填的 AIMessage tool_calls（_tool_calls_paired）时领取事件；把内部上下文作为 SystemMessage 追加到本次 llm_with_tools.invoke 的输入（不新增 LLM 请求，也不写入聊天时间线），从回复中剥离 [[EVENT_DECISION: ...]] 标记并写 turn_event_injection Trace Event（完整内部上下文 + 决策 + 工具名）；流式路径用 turn_events.DecisionMarkerStreamFilter 在 token 级剥离标记（V55 起改为全流式增量扫描）。
- `runtime/turn_execution.py::_finalize_turn` 在已有主动消息后续写工具和最终答复，任务终态收口与最终答复在同一事务提交。Goal 事件通过 `mark_turn_handled` 收口，未收口时由原 Outbox 作业接手。纯运行时唤醒在无需答复或读取未完成时省略助手消息。
- runtime/turn_events.py::DecisionMarkerStreamFilter（V55）：决策标记协议的流式实现，与 remove_decision_markers 共用 DECISION_MARKER_RE / DECISION_MARKER_WS_MAX / DECISION_MARKER_MAX_LEN 边界。scan_decision_marker 用前缀状态机判定 match/partial/none：命中整段剥离，partial 只在长度 ≤ DECISION_MARKER_MAX_LEN 时继续等待（缓冲有界），非法与未闭合片段原样输出；前导空白仅在标记先于首个非空白字符时才丢弃，因此 SSE token 累计文本与最终持久化助手消息逐字一致。agent_graph._execute_graph_stream 仍只在本次 chat model 输入含内部事件上下文（INTERNAL_CONTEXT_HEADER）时启用过滤器，普通聊天文本不受影响。
- worker/handlers_goal_triggers.py（V54/V56）：决策作业携带 pending_event_dedupe_key；**只有 handled** 才直接 COMPLETED（不二次调用模型、不重复发消息）。其余任何状态（pending/injected/deferred/expired/行已被溢出淘汰/行不存在）都先查 active_turn_for_thread：只要前台 Turn 仍持有有效租约就 RETRY_LATER（V56 修复：溢出淘汰把行置 expired 后，旧逻辑会跳过前台检查直接调模型，形成并发决策）；无活跃 Turn 时 open 状态标记 expired 后走原 GoalDecisionEngine 兜底一次。等待前台 Turn 的重试点对齐租约到期时间，并以 FOREGROUND_WAIT_MAX_SECONDS=60 封顶（不 15s 级空转）。V57：守卫通过后**先抢占线程级占用**才允许调用模型（抢占失败 `RETRY_LATER(thread_lease_busy)`），占用持有到 apply 与主动消息落库完成；已持久化决策直接复用（不再调用模型），已应用决策直接 `COMPLETED(decision_already_applied)` 只做收尾；拿到占用后再用 `active_turn_for_thread` 兜底识别升级前启动、没有占用行的旧 Turn。
- db/models.py::ThreadExecutionLease + 迁移 a9d3e5f7b1c4（V57）：thread_id 主键 + owner_kind/owner_id/fencing_token/lease_expires_at/acquired_at/updated_at，(lease_expires_at) 索引；只表达“谁有权在该线程调用 LLM 并写时间线”，业务状态仍在 TurnRecord/AgentTaskEvent。
- `db/models.py::TurnEventInbox` 及迁移 `f7a1c3d5e9b2`、`a4d7c9e2b681` 保存事件状态、领取 Turn 和 `task_status_read_at` 回执。`(thread_id,status)` 索引支撑领取与恢复扫描。
- `task_runtime/schemas.py::TaskBudget` 与 `config.py` 定义新任务预算、Schema 约束及旧预算读取语义。`task_runtime/tools.py::GetTaskStatusTool` 返回目标、验收标准、执行用量和分页报告。端到端契约见 [ADR-0003](adr/0003-persistent-agent-task-runtime.md) 和 `tests/integration/backend/test_main_agent_task_terminal.py`。
- `control/`：`capability_broker.py`（`CapabilityBroker`：TaskScope 校验→TaskPolicyEngine→ResourceLock→`registry.execute_brokered`）；`scope.py`（`TaskScope.from_brief` L47/`validate_arguments` L62/`as_envelope` L97）；`task_policy.py`（allow/approval/block）；`approval_service.py`（审批生命周期）

### 3.10 `desktop/` — 桌面执行节点通道

| 文件 | 关键符号 |
|---|---|
| `protocol.py` | `DESKTOP_CAPABILITIES` L43（14 个能力，服务端独裁安全属性）、`definition_for` L142、`DesktopActionEnvelope` L146（fencing_token/idempotency_key/arguments_hash） |
| `schemas.py` | hello/能力/绑定/结果消息 Pydantic 校验（能力名必须 `desktop_` 前缀） |
| `node_service.py` | 节点持久化唯一入口：`register_online` L20、`heartbeat` L44、`expire_stale` L64、`resolve_task_node` L112 |
| `connection_manager.py` | node_id→唯一 WS 映射；`dispatch_sync` L80、`dispatch_action_sync` L122、`resolve_ack` L198、`resolve_result` L206、`detach` L54 |
| `registry_overlay.py` | `build_registry_for_thread()` L66：基础注册表+在线节点能力快照 |
| `reconciliation.py` | Node Journal 服务端投影：`apply_entry` L58、`apply_missing` L149、`outstanding_action_ids` L26 |

### 3.11 其余包

- `knowledge/`：
  - `ingestor.py`：`KnowledgeIngestor`（`ingest` 版本感知去重 + 切分版本落后自动重建、`delete` 软删除、`reindex`、`read_source`）、`search_chunks`（词法 ILIKE 多词覆盖度 + 向量 RRF 融合，命中附 `heading_path`/`section_id`/页码等结构定位，并按 `_expand_neighbor_hits` 在同 Section 内扩展相邻分块；**只检索活跃状态文档**）、状态常量 `ACTIVE_STATUSES`/`RECOVERABLE_STATUSES`/`INACTIVE_STATUSES`。写序固定"先置失效旧版本并 flush，再写入/激活新版本"，配合 `documents` 的部分唯一索引 `ix_documents_active_source_path`（活跃三态，根治并发导入同路径竞态；迁移 `d1e2f3a4b5c6`）。
  - `maintenance.py`：`scan_knowledge_base`（8 类一致性问题，V61 新增 `stale_chunking`）、`apply_report`（幂等清理：失效分块/孤儿分块/重复分块/缺失或切分版本落后分块重建/对象丢失标记/过期 superseded 对象/孤儿对象/向量回填）；`SUPERSEDED_OBJECT_RETENTION_DAYS=30`。
  - `blocks.py`（V61 / V61.1）：`Block(content/block_type/heading_path/block_index/line/page/section_id)`、`PARSER_VERSION="structure_v2"`、`parse_document_blocks(data, filename)`、`section_id_for(heading_path, occurrence)`（标题路径 + 本文档内出现序号，同名章节互不冲突且确定性）、`_table_extent`/`_columnar_extent`/`_column_starts`（GFM 表格含省略首尾竖线，及空格对齐列式文本）；Markdown（H1-H6/段落/列表/表格/引用/围栏代码）、DOCX（`w:pStyle` 与 `w:outlineLvl` 推标题、`w:tbl` → 表格）、PDF（按页，`page_start/page_end`，不伪造标题）、HTML/CSV/JSON/源码；解析失败退回通用文本 Block。
  - `chunker.py`（V61 / V61.1 / V61.2 / V61.3）：`CHUNKER_VERSION="structure_recursive_v4"`、`ChunkConfig(target 450/max 700/min 100/overlap 60)`、`chunk_blocks(blocks)` → `ChunkDraft`（含 `parts: tuple[ChunkPart, ...]` 来源片段）；Section → Block → 句子 → 标点 → 字符窗口逐级降级；代码块按顶层定义边界拆（`_split_code_by_lines` 只返回局部偏移，由 `_split_code` 统一 rebase 一次）、表格拆分复制表头（单行超限按单元格边界拆、空单元格保留、单元格超限递归、表头超限退化为文本拆）、Overlap 只在同 Section 文本块之间；内部 `_Segment(text/start/end)` 携带入参文本内字符区间用于精确行号，`_Piece.context`/`context_tokens` 标记 Overlap 与重复表头不参与来源汇总，`_enforce_budget` 按 `ChunkPart`（正文 / 行号 / 页码 / context）兜底拆分并保留来源与 `context_tokens`，V61.3 起 `ChunkPart` 携带 `page_start/page_end`，`_pack_parts` 只输出含真实正文的组（上下文放不进预算时优先舍弃，不产生纯 Overlap Chunk），`_draft_from_parts` 只按真实正文片段汇总行号与页码，保证 `<= max_chunk_tokens`；`chunk_text` 保留为遗留接口。
  - `tokenization.py`（V61）：`count_tokens`/`truncate_to_tokens`（CJK 1 字 1 token，非 CJK 每 4 字符 1 token），禁止 `len//4`。
  - `embedding_input.py`（V61）：`build_embedding_input`（文档/章节/正文三段）+ `embedding_input_hash`；`EMBEDDING_INPUT_VERSION="title_context_v1"` 参与投影新鲜度。
  - `chunk_vectors.py`：投影新鲜度 = 输入哈希 + `input_version` + 模型身份；`missing_vector_document_ids` 把版本/哈希不一致一并视为待回填。
  - `document_reader.py`（TXT/MD/HTML/JSON/CSV/TSV/DOCX/PDF）、`access.py`（访问控制）。
  - 设计说明见 `docs/architecture/knowledge_维护.md`、`docs/architecture/knowledge_structure_chunking.md`。
- `supervisor/`：
  - `slot_manager.py`：A/B 槽位与 `runtime/active_slot` 原子写（manifest excludes 含 data/postgres/object_store/logs/.env/slots/runtime）；另有 `tree_fingerprint(app)`（相对路径+内容 SHA-256，忽略 `__pycache__`/构建产物，返回 None 表示"无法验证"）、`sync_app_tree`（整树同步，apply 与回滚共用）、`read/write/clear_candidate_state`（`slots/<X>/candidate_state.json`：`promotable`/`fingerprint`/`run_id`/`reason`）。
  - `health_probe.py`：槽位静态健康（manifest、app 目录、槽位内 `import aiive.main`）；`launcher.py`：槽位状态概览。
  - `release_manager.py`：**生产晋升入口**，先静态健康 + 安全门 `evaluate_promotion_gate`，再决定"自己切指针"还是"交给 Supervisor"（`client` 注入；未启用时保持指针切换 + 观察窗回滚）。
  - `daemon.py`：`Supervisor` 守护循环（recover/tick/run_forever），负责暂存端口验证、主端口切换、观察窗监测、异常退出重启预算、中断切换恢复；`python -m aiive.supervisor.daemon` 为独立进程入口。
  - `process_control.py`：`ProcessController` 启动/停止/存活判定，`processes.json` 是唯一所有权凭据（未登记 pid 拒绝操作）。
  - `health_http.py`：运行中进程的 HTTP 健康探测（不走代理）。
  - `control.py`：控制面文件协议（原子写、事件 JSONL、`supervisor.lock`/`switch.lock`、幂等结果查询）。
  - `client.py`：应用侧客户端（提交请求即返回；切换会重启当前进程，不能同步等待）。
  - 设计说明见 `docs/architecture/supervisor_进程托管.md`。
- `context/run_context.py`：运行上下文；`storage/object_store.py`：对象/工件存储；`web/client.py`：Web 检索 HTTP 客户端（SSRF/重定向/大小限制）
- `prompts/`：LLM prompt 模板（`manifest.toml` + 16 个 md），`main.py::validate_prompt_catalog` 启动校验

### 3.12 `db/` 与 `alembic/`

- `db/base.py`：`engine` L18、`SessionLocal` L27、`get_db()` L30（FastAPI 依赖）、`create_all()` L43
- `db/models.py`（63 表，`Base` L17）、`db/forget_models.py`（10 表）、`db/retention_models.py`（2 表）—— 表清单见第 6 节
- `alembic/env.py`：`target_metadata = Base.metadata` L29，**显式导入 forget/retention 模型** L12-13 防漏表；URL 取自 `settings.database_url`
- 迁移链：baseline `69da20d1e47c`（全量 schema）→ … → `a7c4e9f1b8d2`（auth_owners）→ `f7a1c3d5e9b2` → `a9d3e5f7b1c4` → `c3f7b2a9d1e4` → `b8d2e6f4a1c7` → HEAD `f1a2c3d4e5b6`（Memory→Event ProvenanceRef 回填，纯数据迁移、无 DDL）；现行链以 `alembic history` 为准；`versions/_archive_migrations_20260717/` 为历史归档（已被 baseline squash）
- **新增表流程**：`db/models.py` 加模型 → `alembic/env.py` 确认导入 → `alembic revision --autogenerate` → 检查生成的迁移（尤其索引/约束）→ 应用

---

## 4. 前端地图（`frontend/`）

技术栈：React 19 + TS + Vite 6 + Tailwind 3。**无 react-router**：App 内 Tab state + `history.pushState`；部署 base `/aiive/`（`vite.config.ts`，`AIIVE_BASE_PATH=/` 可覆盖）；`src/lib/base.ts` 导出 `BASE_PATH` 供 API/WS/静态资源拼接。

| 层 | 文件 | 说明 |
|---|---|---|
| 入口 | `src/main.tsx` | createRoot + StrictMode |
| 根组件 | `src/App.tsx`（`AppGate` + `AuthenticatedApp`） | 登录后回跳经 `safeInternalPath` 校验的原地址。各页由 URL 定位，`work?task=…` 定位任务，`context?trace=…` 定位上下文。浏览器前进后退同步页面和详情，聊天在切页时保持挂载。 |
| 认证门禁 | `src/hooks/useAuth.tsx`（`AuthProvider`/`useAuth`） | `phase: loading|anonymous|authenticated`、登录/注册/登出、启动时 `GET api/auth/me` 恢复会话、监听 `AUTH_EXPIRED_EVENT` 被动登出 |
| 登录页 | `src/pages/LoginPage.tsx` | 首次使用走注册（`GET api/auth/status` 判 `initialized`），之后走登录；错误码文案映射，密码最短 8 位 |
| API 统一客户端 | `src/api/client.ts` | 唯一允许调用 `fetch` 的地方：注入 `Authorization: Bearer`、JSON 编解码、`status === 401` 时清 Token 并派发 `AUTH_EXPIRED_EVENT` |
| API 客户端 | `src/api/auth.ts` | `getAuthStatus`、`register`、`login`、`getMe`；Token 只经 `client.ts` 存取 |
| 样式 | `src/index.css` | Tailwind + 语义色 CSS 变量（`:root`/`[data-theme=dark]`）+ hljs 代码高亮 token |
| API 客户端 | `src/api/chat.ts` | `getThreadMessages` L64、`sendMessageStream` L124（SSE）、`resetThread` L272、`respondApproval` L303；`ApiError` L89/`StreamIncompleteError` L104 |
| 工作 API/契约 | `shared/work/client.ts`、`types.ts` | Inbox、WorkView、Timeline 与现有写接口；安全字段类型 |
| Hooks | `src/hooks/useNotificationSocket.ts` | `useNotificationCount` L70 / `useNotificationListener` L77（单例 WS `/ws/__global__`，3s 重连） |
| 工作同步 | `shared/work/useWorkCenter.ts`（唯一 Hook 实现）、`src/hooks/useWorkCenter.ts`（仅传输层包装）、`shared/work/controller.ts`、`connection.ts` | Thread work_changed 失效、串行刷新、版本/序列去重、前台和重连快照 |
| 组件 | `src/components/Markdown.tsx` | react-markdown + remark-gfm + rehype-highlight（surface/colored 两变体） |

**页面清单**（均 lazy 加载于 `App.tsx`）：

| 页面 | Tab | 后端 API |
|---|---|---|
| `pages/LoginPage.tsx` | —（`/aiive/login`，匿名可访问） | `GET api/auth/status`、`POST api/auth/register`、`POST api/auth/login` |
| `pages/ChatPage.tsx`（57KB，最复杂） | chat | `POST api/chat/stream`(SSE)、`GET api/threads/{id}/messages`、`POST api/thread/reset`、`POST api/approval/respond`、`POST api/chat/system`；WS `/ws/{threadId}`。含：SSE 打字机、流式纯文本/完成 Markdown 切换、断流恢复、工具状态机与工具卡片委托 `features/chat/messageModel.ts`、`features/chat/ToolCallCard.tsx`、reminder/approval/maintenance_report 卡片、`inFlightRef` 防重发、AbortController、离底未读计数、历史分页 |
| `pages/TaskCenterPage.tsx` | tasks（工作） | Inbox cursor 分页、WorkView、Timeline；Attention 全部操作；Thread `/ws/{id}`；成果分段校验，无业务轮询 |
| `pages/MemoriesPage.tsx` | memories | `api/memories` + `/{id}/{sleep|archive|forget}` |
| `pages/CapabilitiesPage.tsx` | capabilities | `api/mcp/capabilities`、`api/tools`、`api/skills`、`api/capabilities?state=candidate`、`api/knowledge` |
| `pages/EventTimeline.tsx` | events | `GET api/inspector/events?trace_id=&limit=50` |
| `pages/ContextInspector.tsx` | context | `GET api/context-runs/{traceId}` 加载摘要，点击「查看更多」后请求 `/items/{itemId}?snapshot_id=…` |
| `pages/RetrievalInspector.tsx` | retrieval | `api/retrieval-runs`、`api/memory-recall-runs`（+`/{id}`） |
| `pages/NotificationsPage.tsx` | notifs | `GET api/notifications?category=`、`DELETE api/notifications/{id}` |
| `pages/DeveloperPage.tsx` | developer（独立路径 `/aiive/developer`，需 `VITE_AIIVE_DEVELOPER_UI_ENABLED=true`） | `api/debug/events`、`api/debug/llm_calls`、`api/epochs/{threadId}`、`api/outbox/jobs` |

**新增前端功能套路**：`src/api/xxx.ts` 加客户端函数 → `src/pages/XxxPage.tsx` → `App.tsx` 注册 lazy + Tab。

---

## 5. 客户端地图（`apps/`）

### 5.1 `apps/android/` — Capacitor 遥控端
纯遥控：HTTP/SSE 对话 + 远程放行桌面高危操作审批。不承载 Agent 逻辑、不本地执行工具。
`src/main.tsx` → `src/App.tsx`（登录门禁 + 消息列表/输入/主题/流式/审批卡，localStorage 最近 200 条）；`src/api/chat.ts`（`streamMessage` SSE 事件 started/token/done/error、`resetConversation`、`respondApproval`）；`src/api/auth.ts`（status/register/login/me + 统一 `authFetch` 注入 Bearer，401 清 Token 回登录页）；`src/LoginScreen.tsx`（首次注册 / 日常登录）；`src/config.ts`（后端地址 `VITE_AIIVE_API_BASE_URL`，默认空防误连）；`capacitor.config.ts`（appId `com.aiive.companion`，cleartext 允许 http）；`android/app/src/main/java/com/aiive/companion/MainActivity.java`（Capacitor 壳）。Token 存 Capacitor Preferences（键 `aiive_access_token`），不再匿名访问。

### 5.2 `apps/desktop/` — Electron + 本地执行节点
双重身份：(a) BrowserWindow 壳（`webUrl = {backend}/aiive/`）；(b) utilityProcess 子进程 Node Host，把本机 14 个能力以 WS 长连接注册给后端。
`src/main/index.mjs`（窗口/托盘/开机自启 + fork node-host，崩溃指数退避 1s→30s；`aiive-desktop:set-auth-token` IPC 把用户 Token 经 `postMessage` 下发给 Node Host，只驻留内存）；`src/preload/index.cjs`（contextBridge `getRuntimeInfo` + `setAuthToken`）；`src/node-host/client.mjs`（27KB 核心：声明能力、连 `ws://{backend}/ws/desktop/{nodeId}` protocol v2、hello 里带 `access_token`、收 `operation` 指令本地执行、回 ack/result；无 Token 时不连接、登出即停连；hello/heartbeat/operation.ack/operation.result/journal.snapshot）；`src/node-host/journal.mjs`（`~/.aiive/action-journal.json` + InFlightActionCoordinator 合并同 Action）；`src/node-host/locks.mjs`（`assertTaskScope`/`assertResolvedPathScope` realpath 防逃逸/租约）；`src/node-host/journal.test.mjs`（`node --test`）。双重凭据：节点令牌 `AIIVE_DESKTOP_NODE_AUTH_TOKEN`（证明节点）+ 用户 `access_token`（证明本人）。

---

## 6. 数据库表地图（76 表）

> 模型定义：`db/models.py`（64）+ `db/forget_models.py`（10）+ `db/retention_models.py`（2）。迁移：baseline `69da20d1e47c`，HEAD `b3e6f9c2d7a4`。

| 域 | 表 | 说明 |
|---|---|---|
| 会话基础 | `threads`、`events`、`llm_calls`、`context_snapshots` | 线程/事件日志/LLM 调用/上下文快照 |
| 唯一当前对话 | `conversation_state` | 单用户单例（主键 `default`）：唯一 `current_thread_id`；后端是 Thread ID 唯一事实源，启动时幂等初始化，存量库确定性选择 Turn 最多的既有线程（不合并/不删除其他线程） |
| 回合执行 | `turn_records` | 单回合状态机（租约/指纹/响应/`cancel_requested_at` 持久化取消信号；新增 `cancelled` 终态） |
| 上下文压缩 | `epochs`、`segments`、`segment_summaries`、`epoch_checkpoints`、`working_states`、`compaction_inputs`、`compaction_runs`、`epoch_compaction_inputs`、`checkpoint_runs` | Epoch/Segment/摘要/检查点/工作状态/压缩流水线 |
| 记忆 V2 | `memory_records`、`memory_proposals`、`memory_ingestion_runs`、`memory_evidence`、`memory_lineage` | 记忆主档/提案/摄取运行/证据/血缘 |
| 记忆向量 | `memory_vector_projections` | pgvector 512 维投影 |
| 记忆图谱 | `graph_entities`、`graph_relations` | 时序知识图谱派生投影（实体规范化 / 三元组 + 有效期 + 来源记忆版本）；真相源是 `memory_records.graph_facts` |
| 记忆冲突待确认 | `memory_conflict_cases` | 待确认案例：冲突双方 id/版本、提案快照、裁决结论与证据、澄清问题、决策与结果；pending 期间不写记忆、不写关系（状态机 pending/asking/resolved/rejected/stale/expired，`idempotency_key` 唯一） |
| 记忆召回 | `memory_recall_runs`、`memory_recall_candidates`、`core_memory_blocks` | 召回运行/候选/核心记忆块 |
| 记忆维护 | `memory_maintenance_runs`、`_batches`、`_inputs`、`_actions` | 维护 run/batch/input/action |
| 检索索引 | `retrieval_index_generations`、`_entries`、`_tokens`、`_runs` | 索引代次/条目/倒排 token/运行 |
| 知识库 | `documents`、`chunks`、`retrieval_runs`、`retrieval_candidates` | 文档/分块/检索运行/候选 |
| 知识分块向量 | `knowledge_chunk_vectors` | pgvector 512 维派生投影（主键 chunk_id，随分块级联删除；HNSW + vector_cosine_ops；可 TRUNCATE 后由维护任务回填） |
| 遗忘 Saga | `forget_operations`、`forget_selector_manifests`、`forget_shields`、`forget_targets`、`forget_dependencies`、`forget_batches`、`forget_actions`、`forget_tombstones`、`forget_stage_runs`、`content_provenance_refs` | Phase 6A 遗忘全家桶；`content_provenance_refs` 复用承载 `owner_type=memory_record / source_type=event` 的 Memory→Event 来源关系（迁移 `f1a2c3d4e5b6` 回填历史数据） |
| 保留治理 | `retention_cleanup_runs`、`retention_cleanup_batches` | Phase 6B |
| 能力/MCP | `capabilities`、`capability_versions`（含 `source`/`state`/`sandbox_path`/`definition_snapshot` 生命周期列）、`mcp_install_records`、`capability_plans` | |
| 自进化 | `selfdev_requests`、`patch_operations` | |
| 桌面节点 | `desktop_nodes`、`thread_desktop_bindings`、`desktop_action_receipts` | |
| 审批 | `approval_requests` | 工具调用人工审批 |
| Outbox/工具 | `outbox_jobs`、`tool_operations` | 事务发件箱/工具操作（幂等） |
| 任务/Agent | `tasks`、`attention_states`、`agent_tasks`、`agent_runs`、`agent_actions`、`agent_task_events`、`agent_task_checkpoints`、`task_evidence`、`task_artifacts`、`task_resource_locks`、`agent_task_watches` | 条件任务/注意力/持久 Agent 任务全家桶 |
| 工件 | `artifacts` | 通用工件存储 |
| 认证 | `auth_owners` | 单用户所有者账号（V49）：`singleton` 恒 1 且唯一（整库最多一行）、`username` 唯一、Argon2id `password_hash`、`last_login_at` |

---

## 7. 关键链路追踪（一次请求的完整路径）

### 7.1 一次聊天回合（`POST /api/chat/stream`）

```
routes_chat.py (L163)
  → runtime/turn_execution.py::TurnExecutionService.execute_turn_stream (L228)
      → _resolve_and_preempt (L451)  Thread 行锁 + epoch/segment 归属 + 幂等
      → TurnHeartbeat (L100)  30s 续租
      → _load_context (L1090)
          → context_assembler.py::ContextAssembler (L185)
              → context_budget.py 全局预算 + context_overflow.py 整项裁剪
              → _unified_recall (L518) → memory/automatic_recall.py::recall (L136)
                    → recall_fusion.py::fuse_and_pack (L32) → MemoryRecallPack
              → _expand_relations（召回之后）→ memory/graph_expansion.py::expand
                    → 关系 + 历史对照，与召回共享 retrieved_memory 动态预算
                    → 注入「时序关系（图谱检索证据）」system 消息
      → agent_graph.py::AgentGraph._execute_graph_stream (L1084)
          → _assistant (L546, llm_client.chat + bind_tools)
          → _policy_check (L569, policy_engine.check_tool_calls)
          → _validate_tools (L619, tool_validation) → _tools_node (L766, registry.execute)
                ↳ 读操作: _execute_direct 线程池
                ↳ 写外部: operation_executor.enqueue_tool_operation → outbox_jobs
                ↳ desktop_node: DesktopConnectionManager.dispatch_sync → Electron
                ↳ high risk: _confirm_node (L733) → ApprovalRequest → 前端/Android 放行
      → _finalize_turn (L705)
          → Event 写入 + LLMCall + memory_extraction Outbox 入队
          → action_planner.classify_memory_signal (是否提取记忆)
      → _rotate_snapshot (L907)  上下文快照轮转
  ← SSE token/工具事件流 (api/ws_manager 同步推送通知)
```

### 7.2 记忆写入（异步）

```
turn 收尾入队 memory_extraction
  → worker/outbox_worker.py::poll (L182) → _dispatch_one (L218)
  → worker/outbox_handlers.py::handle_memory_extraction (L106)
  → memory/memory_extractor.py (LLM 提取提案) → proposal_normalizer
  → memory/memory_write_service.py::MemoryWriteService.write_batch (L153)
  → memory/conflict_resolver.py::resolve (L41)  → supersede/revise/reinforce/merge/create
  → memory/memory_store.py 持久化 + memory_lineage + 事件
  → 入队三个投影 job: core_memory_refresh / vector_refresh / markdown_project
```

### 7.3 遗忘 Saga（五阶段，全部 Outbox 驱动）

```
forget 工具 (tools/forget_tool.py) → MemoryWriteService.forget (L534)
  → forget_operations 行 + 5 个 stage job 入队
  → worker/handlers_forget.py:
      handle_forget_cascade (L133)   目标物化+选择器解析+墓碑+依赖发现
      handle_forget_rebuild (L807)   摘要/检查点重建
      handle_forget_purge  (L1356)   宽表擦除 (_scrub_wide L1535)
      handle_forget_verify  (L1677)  校验无残留
      handle_forget_reconcile (L1801) 对账 + shield 防再摄取
  → scheduler_daemon._forget_reconcile_scanner_job (L423) 周期对账兜底
```

### 7.4 持久 Agent 任务

```
api/routes_agent_tasks.py 创建任务 → task_runtime/repository.py::create_task (L121)
  → 入队 agent_task_run → worker/handlers_agent_tasks.py::handle_agent_task_run (L16)
  → task_runtime/runtime.py::PersistentTaskRuntime.run (L43)
      → context_assembler (独立 Task Context，不加载会话 raw history)
      → agent_executor.decide (L31, LLM 只提案 JSON)
      → _dispatch_ready (L262) → control/capability_broker.py
            → TaskScope 校验 → TaskPolicyEngine → ResourceLockService
            → tools/registry.py::execute_brokered (L436)
      → evidence.py 落 Evidence/Artifact → repository.append_event → commit 后 WS 广播 (L46)
      → watchers.py 到期唤醒 / scheduler._agent_task_scanner_job (L216) 恢复 stale run
```

长期目标（task_type=long_term_goal，无新表）：
```
delegate_task(goal_plan) → goal_service.attach_plan → blocked_user(goal_proposed)
  → POST /api/agent-tasks/{id}/goal/confirm → _advance
      ├ 可执行步骤 → ready → outbox agent_task_run(trigger=goal_confirmed)
      └ 仅未来/交互/待审批 → blocked_user + 通知（不调用 LLM）
AgentTaskWatch(goal_step_id, occurrence) 到期 → WatcherService.poll_due
  → GoalService.on_watch_due → autonomous=ready / interactive=waiting_user(仅通知)
  → 下一场 next_occurrence 建新 watch（幂等键含 occurrence）
POST /goal/modify → 内容变化则清证据+清审批+递归失效下游；仅改时间保留已完成步骤
PersistentTaskRuntime.run → on_run_started / on_step_finished / on_step_awaiting_user
  → _advance：下一步 ready 入队；等待写 wake_at；全部完成且证据齐 → completed
scheduler _agent_task_scanner_job → GoalService.scan_due_reminders（wake_at<=now，确定性）
```

目标步骤触发 → LLM 决策 → 主动消息（V50，全部复用既有 Outbox/Trace/时间线）：
```
scheduler _agent_task_scanner_job (10s) → GoalTriggerService.scan()
  → 逐步骤 trigger_of → 已完成/运行中/依赖未满足 跳过
  → arm_rule（armed_at）/ expiry_of（window_once 到期 → MISSED）
  → evaluate_rule（once_at / recurring 时区 / window_once / event_condition / opportunistic：事件+冷却+日周上限）
  → 命中：AgentTaskEvent(goal_trigger_fired, dedupe_key) + OutboxJob(goal_trigger_decision, operation_id=goal_trigger:<task>:<step>:<sha1(key)>)
worker/handlers_goal_triggers.py::handle_goal_trigger_decision
  → 短事务：读目标/步骤/触发事件；复核 ACTIVE、步骤未完成、last_trigger_key 未过期、任务不忙、当日决策上限
            读已持久化决策（decision_id=uuid5(task+step+trigger_key)）：已应用 → COMPLETED 只收尾；已决策 → 复用
  → 抢占线程级占用（thread_execution_leases，owner=goal_decision）：失败 → RETRY_LATER(thread_lease_busy)
            拿到占用后再查 active_turn_for_thread 兜底（升级前启动、无占用行的旧 Turn）
  → 无已持久化决策：GoalDecisionEngine.context/messages → LLM（事务外，持占用）→ 结构化 JSON
            → persist_decision（goal_trigger_decision_recorded，dedupe_key 幂等）
  → 主动消息：ProactiveMessageService.post(dedupe_key=goal_decision:<id>)（TurnRecord source=runtime_event + Event(llm_response)，ID 由决策标识派生）
  → GoalDecisionEngine.apply（再次校验 last_trigger_key → stale_trigger）+ mark_decision_applied + write_trace（ContextSnapshot 含完整 system 提示词、LLMCall、goal_trigger_decision）——同一事务提交
  → 释放线程级占用 → ws_manager.broadcast_to_thread_sync(new_message)
```

主动提问 → 用户回复 → 关联 → 推进（V58，不新增消息系统、不新增调度器、不为每条消息多调一次模型）：
```
GoalDecisionEngine.apply(action=ask_user|wait_user)
  → ProactiveMessageService.post(dedupe_key=goal_decision:<id>)（ask_user 才发消息）
  → goal_questions.record_question（goal_question_asked，question_id=uuid5(task+step+trigger_key)，expires_at=+72h）
聊天 Turn（ContextAssembler.assemble）
  → list_open_questions(thread_id) → render_questions_block → 作为 system 消息紧邻当前消息注入
  → agent_ctx["open_questions"] → AgentGraph 条件注册 answer_goal_question（无问题不绑定）
本轮对话模型（同一次调用）判断：回答 / 修改计划 / 拒绝 / 普通聊天
  → 工具 answer_goal_question(answer, question_id?, intent, plan_changes?)
      → 多候选未指明 → clarification_required（不改计划）
      → 过期 → question_expired + goal_question_expired（不改计划）
      → 已失效（目标暂停/结束、步骤变化、被新提问取代）→ question_stale + reason（不改计划）
      → 审批步骤 → step_requires_approval（走原审批）
      → GoalService.answer_step_question：send_input + waiting_user→ready + enqueue_run / modify / skipped
      → resolve_question（goal_question_resolved：user_event_id + answer + intent + outcome）
      → 同一事务提交；重投按 question_id 幂等，只回报 already_answered
```

真实运行事件 → 目标匹配 → 决策（V53，复用同一 Outbox/决策闭环，不新建事件总线）：
```
生产者（同事务投递）：repository.transition_task 终态 → publish_task_terminal_event（非目标任务）
                     worker/handlers_knowledge.py（healthy/partial → completed，最后一次失败尝试 → failed）
                     selfdev/repair_loop.py::persist_repair_run（ok → completed，否则 failed）
  → goal_events.publish_goal_event：无活跃目标直接丢弃；否则 OutboxJob(goal_event_dispatch,
    operation_id=goal_event:<source>:<event_id>, payload={event_id,event_type,source,thread_id,occurred_at,event_payload})
worker/handlers_goal_events.py::handle_goal_event_dispatch
  → GoalTriggerService.dispatch_event：按线程（或全局）取活动目标 → trigger_of → 仅事件型规则
    （event_condition / window_once / opportunistic）→ arm_rule → match_event → evaluate_rule → _fire
  → 命中：AgentTaskEvent(goal_trigger_fired) + OutboxJob(goal_trigger_decision, 带 trigger_event_type/payload)
  → 无匹配：COMPLETED(goal_event_matched:0)，不调用 LLM
```

### 7.5 记忆冲突待确认闭环（自动写入 ↔ 用户确认）

```
handle_memory_extraction (worker/outbox_handlers.py L106)
  Phase B  UnifiedMemoryExtractor.extract → proposals（含 graph_facts）
  Phase B2 MemoryConflictService.collect_candidates   （短只读会话：精确键 + UnifiedRetriever + graph_relations
                                                       + 同 Scope 实体候选 EntityCandidate / pending_entity_names）
           MemoryConflictService.decide              （无会话：SemanticConflictAdjudicator → adjudication_to_plan
                                                       同一次调用还产出 entity_bindings：reuse / create_new / unresolved
                                                       → validate_entity_bindings → 回填 graph_facts 的
                                                         subject_entity_id / object_entity_id）
  Phase C  MemoryWriteService.write_batch(conflict_plan=...)
             ├ plan=proceed → 原有 Gate/ConflictResolver/写入/投影
             └ plan=defer   → MemoryConflictService.park
                               ├ memory_conflict_cases(pending) + memory_proposals(conflict_pending)
                               └ outbox memory_conflict_question（不写 memory_records / graph_relations）

memory_conflict_question (worker/handlers_conflict.py)
  短事务读快照 → ConflictQuestionGenerator（事务外 LLM）→ publish_question
  → Event(notification_created, status=pending) + 角标广播 → case.status=asking

用户回复（会话入口）
  TurnExecutionService._resolve_and_preempt
  → MemoryConflictService.enqueue_reply_jobs（同 Turn 幂等）→ outbox memory_conflict_reply

memory_conflict_reply (worker/handlers_conflict.py)
  短事务读快照 → ConflictReplyParser（事务外 LLM，9 类决策）
  → MemoryConflictService.apply_decision（复核 status / expires_at / old_record_version）
      ├ keep_old | reject_new   → 只关案例，不写记忆、不改关系
      ├ accept_new | revise | merge → MemoryWriteService.write(decision=..., decision_target_id=old)
      │      → 旧记录 validity=superseded + superseded_by=新记录
      │      → Outbox memory_graph_refresh → GraphProjectionService.refresh
      │        （仅单值谓词 + has_authoritative_supersede 才关闭旧关系并记 valid_to）
      ├ keep_both               → 单值键/单值谓词且无明确条件时继续询问；否则 create
      ├ forget_old              → MemoryWriteService.forget（Phase A shield → 五阶段 Saga，图谱关系清空）
      └ clarify                 → 轮次+1 再入队问题任务（超上限则保留旧记忆并结束）

过期清扫（后台，不依赖用户在场）
  scheduler_daemon._conflict_expiry_scanner_job（15min 轮询，按小时窗口幂等入队）
  → outbox memory_conflict_cleanup → handlers_conflict.handle_memory_conflict_cleanup
      → MemoryConflictService.expire_open_cases（行锁 + 批量 200，超出则 CONTINUE 分页）
        → status=expired / resolution_reason=ttl_expired + 该案例通知置 cancelled
        → 只改案例与通知：不写 memory_records、不写 graph_relations、不触发投影
```

### 7.6 启动装配（`main.py::lifespan`）

```
绑定事件循环 → validate_prompt_catalog → _ensure_schema (Alembic upgrade head)
  → HMAC 密钥 → _ensure_system_thread → _ensure_retrieval_generation
  → ContextBudget 校验 → 向量运行时 (vector_bootstrap)
  → mcp/bootstrap.py::restore_active_capabilities (L235) + ensure_builtin_mcp_capability
  → supervisor start_daemon (scheduler_daemon.py L90, 11 个周期 job)
  → OutboxWorker + OutboxHeartbeat + ws_manager + desktop_connection_manager
```

---

### 7.7 改进候选发现闭环（运行证据 → 候选 → 用户接受）

```
scheduler(_improvement_discovery_scanner_job, 6h)
  → enqueue_improvement_discovery_job: operation_id=improvement_discovery:{policy}:{bucket} 幂等
  → OutboxWorker claim → handle_improvement_discovery
      Phase A 短事务: Event(improvement_discovery_run) 取水位 → EvidenceCollector.collect
                      （任务终态/Action 失败/Outbox 死信/修复失败/Eval 失败 → 按能力+签名聚合）
      Phase B 事务外: 无新证据 → 不调用模型；有证据 → 一次 chat(json_mode) 生成候选
      Phase C 短事务: 服务端校验（证据 ID 属于本次输入、occurrences 不超过证据支撑、验收标准非空）
                      → uuid5(dedupe_key) 写 selfdev_requests(candidate_pending)
                      → notification_created(category=selfdev_improvement) + 运行事件推进水位
  → 用户 GET /api/selfdev/candidates → POST /candidates/{id}/reject（直接拒绝）
                                     → POST /candidates/{id}/accept（需 trusted core token）
                                         → SelfDevRepairLoop(promote=False, run_gate=True)
                                         → persist_repair_run 写修复记录，候选转 candidate_accepted
```

不变量：候选只描述目标、不产生补丁；接受前不触碰候选槽位；任何路径都不自动晋升；
不变量：候选只描述目标、不产生补丁；接受前不触碰候选槽位；任何路径都不自动晋升；
同一批证据重复处理由 uuid5 主键与"待处理候选同组去重"共同保证不新增行。

---

### 7.8 工具结果回填预算（V51/V52，大结果不撑爆上下文）

```
LLM 决定调用工具
  → ToolNode.invoke → langchain_adapter → ToolRegistry.execute → handler
      → run_shell: local_shell.run_bash
          stdout/stderr 由 _pump 线程边读边写 StreamingLog（.tmp-* → os.replace 原子收尾）
          容量 shell_max_log_bytes（默认 8 MiB），超出停写并置 capture_truncated
          内存只留 shell_output_preview_chars 字符预览 + 总字节数 + (next_offset, next_char_offset)
      → read_text_file: 按 offset/limit/max_chars 分页，返回 total_lines/total_chars/next_offset
      → MCP: mcp/runtime_client → 远端结果 JSON
  → Worker EvidenceStore.capture_result → _summary(capability_id, result, max_chars=1200)
      → guard_tool_output(tool_name, raw_content)
          ├ 已是守卫产物（truncated + note）→ 原样返回（already_guarded，幂等，不二次落盘）
          ├ run_shell 带 stdout_log/stderr_log → 只回填预览 + *_meta（total_bytes / capture_truncated /
          │            next_offset / next_char_offset / log_path），不再二次落盘（bash_streamed_log）
          ├ run_shell 无日志字段（日志写失败）→ >1000 行首 50 + 尾 50 行；≤1000 行但 >4000 字符 →
          │            char_budget 前缀预算；两种模式都落盘 + total_lines / omitted_lines / log_path
          ├ read_text_file/read_document：>1000 字符 → path/total_chars/total_lines/hint（分页由 read_text_file 流式承担）
          └ 其他（含 MCP）：>1000 字符 → 完整结果落盘 + 摘要/类型/长度/log_path
      → 已授权的 Worker 可按需 read_text_file(path=log_path, offset=..., char_offset=...)
  → 主对话 agent_graph._tools_node
      → get_task_status 直接返回结构化状态，超长详情按 details_page.next_cursor 续读
      → 其余工具使用 ToolResultNormalizer 的 Token 预算
  → 主对话历史回放使用 message_normalizer.tool_result_content 恢复模型可见结果
  → scheduler(_tool_output_cleanup_job, 5h) → cleanup_expired_tool_outputs（>10h 的 .log）
```

Worker Evidence 摘要中，短结果（<=1000 字符）原样回填。超长输出按工具类型落盘；ok/error/error_type/
exit_code/operation_id 等结构化字段始终保留；落盘失败降级为有界预览并标 offload_error；
清理只作用于 settings.tool_output_dir 一层内的日志，不触碰其他临时文件与项目文件。

---

### 7.8 认证链路（V49）

HTTP：

```
前端 api/client.ts 注入 Authorization: Bearer <access_token>
  → auth_guard（白名单外全部路径）
      无/坏 Token → 401 {"detail": "not_authenticated" | "token_expired" | "invalid_token"} + WWW-Authenticate: Bearer
      有效       → request.state.username = sub → 业务路由（权限/审批仍由 TaskPolicyEngine 决定）
  → 前端收到 401：清 Token + 派发 AUTH_EXPIRED_EVENT → useAuth 置 anonymous → 渲染登录页
```

WebSocket（3 个入口：`/ws/{thread_id}`、`/ws/__global__`、`/ws/{task_id}`）：

```
accept → 服务端 10s 内等首帧 {"type":"auth","access_token":...}
  成功 → 回 {"type":"auth_ok","data":{"username"}} → 之后才接受业务消息
  失败/超时/非 auth 首帧 → close(1008)，不发送任何业务数据
```

桌面节点 `/ws/desktop/{node_id}`：hello 帧同时带节点令牌与用户 `access_token`（节点身份 + 用户身份双凭据）；
无用户 Token 时 Node Host 不连接，登出后停止重连。

首次使用与登录：

```
GET  /api/auth/status → {"initialized": false} → 注册页
POST /api/auth/register（仅未初始化时可用；singleton 唯一约束兜住并发，后到者 409）
POST /api/auth/login（失败统一 invalid_credentials；同 (client, username) 超 5 次/15min → 429 too_many_attempts）
```

---

## 8. 测试与脚本地图

### 8.1 测试

三层结构（全部离线，无真实外部 API 调用）：

| 位置 | 层级 | 说明 |
|---|---|---|
| `tests/unit/backend/` | 单元 | 后端单元测试（87 个 `test_*.py`），命名 `test_<被测试模块>.py`；`tests/unit/conftest.py` 经"分发式 SessionLocal"把模块级 DB 绑定重定向到按用例隔离的测试库 |
| `tests/integration/backend/` | 本地集成 | 多组件组合测试（Worker/Handler/调度/检索/生命周期），共享进程级 SQLite + 每用例重建表；`_util.py` 为共享夹具辅助 |
| `tests/flow/` | 关键流程 | 跨模块高价值链路（Turn 执行、提醒闭环），外部边界离线模拟 |
| `tests/conftest.py` | 公共 | 从 `.env` 仅加载 `AIIVE_` 前缀变量；`db_session` 夹具；按目录自动标注层级 marker |
| `tests/support.py` | 公共 | SessionLocal 分发器安装（先于 aiive 模块导入） |
| `apps/desktop/src/node-host/journal.test.mjs` | Node | Node 内置 `node --test`（`npm run test:node-host`） |
| `tests/unit/backend/test_auth.py` | 单元（认证验收） | 23 例：初始化状态、唯一注册、Argon2id 哈希、登录失败不可区分、限流、Token 过期/签名错误、重启后仍有效、全部路由匿名访问矩阵、WS 首帧认证、桌面节点用户级认证 |
| `tests/unit/backend/test_tool_output_guard.py` | 单元（V51 回填预算验收） | 26 例：短结果原样回填、Bash >1000 行首尾+省略区间+日志、Bash 长行字符预算、超长 MCP 结果摘要、非 JSON 文本落盘、read_document 超限只回填路径/总数、短文件保持原行为、offset/limit 分页与 next_offset、超长行 char_offset 续读、路径安全拒绝、落盘失败降级有界预览、重复调用稳定且日志唯一、错误字段与退出码保留、过期清理只删本目录、重启后日志仍可读、清理不越界、原子写入无残留、>5MB 大文件翻页到末尾、逐页范围与 next_offset 一致、符号链接逃逸拒绝、`..` 穿越拒绝、MCP 信封结果摘要、Bash 超长行下仍回填 50+50 行且省略区间正确、行内续读 `line_range`/`char_range` 语义、多行页不返回 `char_range` |
| `tests/unit/backend/test_shell_output_capture.py` | 单元（V52 Bash 流式日志验收，真实 bash） | 9 例：大输出完整落盘且内存只有前缀预览、预览位置可用 read_text_file 续读（尾段+本页=日志连续片段）、日志容量上限置 `capture_truncated` 且仍报真实总字节数、日志不可用退化为有界内存 + `log_error`、stdout/stderr 同时 2000 行两路都完整、超时保留已产生日志、守卫复用流式日志不二次落盘、后台预算 1200 字符收口后仍是合法 JSON、小输出保持原行为 |
| `tests/unit/backend/test_worker_tool_result_backfill.py` | 单元（V52 后台回填验收） | 6 例：大结果 Evidence 摘要走守卫且可在预算内、小结果摘要原样且不落盘、失败结果保留 `error_type`/`error`/`exit_code`、完整结果仍进对象存储可按范围读取、摘要不被装配层二次截断（≤1600 且等于 `action.result_summary`）、分页读取结果不被预算收口 |
| `tests/unit/backend/test_goal_triggers.py` | 单元（V50 触发验收） | 19 例：once_at 幂等/重启、recurring 时区落点与下一场、window_once 首次命中与过期、event_condition、opportunistic 冷却/日上限/无事件不调 LLM、运行中任务跳过、no_action+完整 Trace、run_step 只入队一次、modify_plan 版本递增、complete_goal 证据门槛、ask_user 真实助手消息、聊天不泄露 system 提示词而 Trace 保留、前台 Turn 占用 → RETRY_LATER 后按序补发、用户沉默只阻塞依赖步骤、旧 schedule 归一化、window_once 同窗口不重复触发、显式规则不被时间路径起跑、modify 保留触发状态 |
| `tests/unit/backend/test_goal_event_sources.py` | 单元（V53 事件源验收） | 13 例：任务成功事件→匹配→决策→主动消息、条件不匹配零决策零 LLM、无订阅者丢弃事件、重复事件/重投幂等、消费失败交 Outbox 重试后只产生一条决策、进程重启后待处理作业可恢复且不重复、用户结束目标不被唤醒、窗口过期决策只送达一次、知识维护完成事件（全局匹配）、知识维护失败只在最后一次尝试发布、自进化修复成功/失败事件、未知事件类型拒绝 |
| `tests/unit/backend/test_turn_event_overflow.py` | 单元（V56 溢出与串行化验收） | 8 例：50 条 pending 溢出淘汰最老事件并写 evicted_overflow、无可淘汰时拒绝新事件且不动既有行、被淘汰事件的决策作业在前台 Turn 活跃期间 RETRY_LATER 且零 LLM 调用、重试点对齐租约并受 60s 封顶、Turn 结束后只决策一次、被拒事件 Turn 结束后仍能恢复、handled 不重复决策、收件箱行缺失同样让出、租约过期但状态仍 running（进程重启）能接手且只决策一次 |
| `tests/unit/backend/test_decision_marker_stream.py` | 单元（V55 决策标记防泄漏验收） | 24 例：标记在开头/中间/结尾、任意二分与逐字符分片、多标记、普通文本、非法与未完成标记、前导空白语义、缓冲有界（未闭合标记不无限吞字、超长类标记立即放行）、scan 三态、SSE token 流与最终回复逐字一致且无标记泄漏、无注入时不过滤 |
| `tests/unit/backend/test_goal_question_answer.py` | 单元（V58 提问—回复闭环验收） | 11 例：单问题回答解除等待并记录 user_event_id、多候选未指明必须澄清（显式绑定才生效）、普通聊天不误关联（无问题/模型不调用）、modify_plan 复用 GoalService、reject 记录拒绝并 skipped、审批步骤拒绝（问题保持打开）、过期问题只标记不改目标、同 user_event_id 重投只应用一次、决策重放不产生第二个问题、重启后仍可关联且不可重复应用、上下文只注入 open 问题 |
| `tests/unit/backend/test_goal_decision_serialization.py` | 单元（V57 串行化与幂等验收） | 8 例：线程级占用互斥/fencing/按 owner 释放、崩溃后租约过期被接管且旧 token 续租失败、后台决策让路前台占用（零 LLM 调用）、前台等待后台决策时用户输入已落库且重试续跑同一 Turn、决策持久化后崩溃重投复用决策（模型只调用一次）、应用提交后重复投递只收尾（计划版本只涨一次）、主动消息 ID 由决策标识派生且换文案不产生第二条、前台 Turn 正常收尾释放占用后台可立即接手 |
| `tests/unit/backend/test_auth_frontend_contract.py` | 静态守卫 | 11 例源码扫描：页面禁止裸 `fetch`、WS 必须发认证帧、页面/API 模块不得自管 Token、App 登录门禁与安全回跳、桌面 IPC 只传 Token 不落盘 |

跑测试：
- 默认快速（单元+流程，无需任何外部服务）：`python -m pytest tests/unit tests/flow`
- 本地集成：`python -m pytest tests/integration`
- 完整：`python -m pytest`
- 按层级筛选：`-m unit` / `-m integration` / `-m flow`；按模块 `-k "memory"`

### 8.2 脚本与构建

| 文件 | 用途 |
|---|---|
| `scripts/verify_chat_reconnect.cjs` | V63.2 离线回放：提取实际 TypeScript 回调，模拟两端 A/B/C、busy 快照、interrupting→idle、认证、重连重置、清理与 Web event_id 去重；`node scripts/verify_chat_reconnect.cjs`（需 frontend npm 依赖） |
| `scripts/start.sh` | 本地一键启动：按 `.env` 向量开关 + provider 决定是否拉起 local-embedding profile，模型缺失时先自动下载 |
| `scripts/embedding_model.sh` | 本地 Embedding 模型缓存管理：`status`/`path`/`image-tag`/`ensure`；按 HF 缓存布局检测快照完整性，缺失时用 TEI 容器下载并支持多下载源回退 |
| `scripts/build-app.sh` | 统一客户端构建入口（`list`/`android debug|release`/`desktop debug|release`），分发到 `scripts/app-builders/` |
| `scripts/dump_agent_context.py` | 导出 Agent 上下文（调试） |
| `scripts/prepare_brand_assets.py` | 品牌资源派生 |
| `scripts/smoke/` | 冒烟脚本 |
| `scripts/rag_eval/` | 检索效果评测：`corpus.json` + `queries.json`（27 条人工标注）+ `run_eval.py`（纯关键词/纯向量/混合三模式 Recall@5、MRR@5、延迟） |
| `scripts/memtest/` | 单容器 2 GiB cgroup 实测：`Dockerfile`（postgres+pgvector + TEI + backend 同 cgroup）、`supervisord.conf`、`load_test.py`（真实负载 + cgroup 采样）、`run_memtest.sh` |
| `scripts/check_single_file_tests.sh` | 单文件隔离运行防线：每个测试文件单独进程跑一遍，捕获跨文件顺序依赖（CI 与本地共用） |
| `docker-compose.yml` | postgres(pgvector:pg16, 127.0.0.1:5432) + backend(8000, env_file .env) + frontend(127.0.0.1:8080) + 可选 embedding(TEI, profile local-embedding) |
| `backend/Dockerfile` | python:3.12-slim；apt/pip 源由 build-arg 控制（`APT_MIRROR` 默认阿里云、`PIP_INDEX_URL` 默认腾讯云，CI 传官方源）；uvicorn `aiive.main:app` |
| `frontend/Dockerfile` | node 多阶段构建（`NPM_REGISTRY` build-arg，默认腾讯云）→ nginx:alpine:8080；`nginx.conf`：SPA 回退 + `/api/` 反代 backend:8000（SSE 关缓冲）+ `/ws/` WebSocket 反代 |
| `pyproject.toml` | 依赖：fastapi/langgraph/langchain/mcp<2/apscheduler/litellm/pgvector；dev=pytest；package-data 含 prompts 与 skills SKILL.md |

---

## 9. 图谱维护规则（强制）

**开发前（必做）**：
1. 先读本文档第 2 节快速定位表，确定要改的功能涉及的核心文件与关联文件；
2. 只读定位到的文件，不通读无关模块；
3. 若第 2 节找不到对应功能，按第 3 节模块地图逐包定位，定位后**把新功能补进第 2 节**。

**开发后（必做）**：完成后对照实际改动更新本文档——
- 新增/删除/重命名文件 → 更新对应模块文件表；
- 新增类/函数且属于"核心符号"→ 更新关键符号表（行号允许近似，标注即可）；
- 新增工具/API 端点/页面/表 → 更新第 2 节定位表、第 3.2 节路由表、第 4/6 节相应清单；
- 修改模块间依赖或数据流 → 更新第 1 节架构图与第 7 节链路；
- 删除功能 → 移除对应条目，不留死链。

**一致性要求**：文档中的路径必须真实存在；行号漂移可容忍但每季度（或大重构后）应校正一次。修改 `docs/CODE_MAP.md` 本身应随功能改动在同一提交内完成。


---



---

---

## 10. 模块依赖图与循环依赖核查（2026-10-21，第一轮重构）

> 依据目标阶段一(1.4)与阶段六(6.3)：梳理 backend/aiive 的 import 依赖、调用链与潜在循环依赖，先确认现状再记录。

### 10.1 方法
- 对 backend/aiive 全量 .py 做 AST 静态 import 扫描，构建模块依赖图，Tarjan 求强连通分量（SCC）。
- 扫描规模：约 212 个模块（含 10 个 builtin_*.py 领域模块与 eval/ 安全门 9 个模块）。
- 同时实跑 import + register_builtin_tools：成功注册 36 个工具，无 ImportError，证明所有静态环均为惰性（lazy）延迟导入，加载期可安全解析。

### 10.2 依赖方向（允许方向）
- 工具业务实现在 BaseTool / DatabaseTool 类方法中；_build_safety / require_ctx 仅提供注册与上下文辅助。
- 领域模块按需引用 require_ctx；数据库 Session 由执行适配器在实际线程创建。
- builtin_tools.py → 领域模块（末尾 re-export）+ 共享机制（本模块定义）。
- SessionLocal 的测试重定向保持在 builtin_tools；生产工具不再通过隐式装饰器属性转交事务。
- tools/registry.py 仅在 get_tool_registry() 内部延迟 import builtin_tools，不构成加载期环。
- eval/ 安全门包是纯消费方：eval.replay → tools.registry（仅模块导入）、eval.gate → eval.contracts/replay/models；
  selfdev/promote_rollback 与 supervisor/release_manager → eval.gate（顶层导入，已实测无加载期环）。

### 10.3 检测到的环（SCC>1）
共 3 个 SCC，全部为延迟/惰性导入，加载期可正常导入：
1. tools 集群（最大 SCC）：control.approval_service、control.capability_broker、control.task_policy、desktop.registry_overlay、tools.builtin_*（10 个领域模块）、tools.builtin_tools、tools.operation_executor、tools.registry、worker.scheduler_daemon。
   - 主因：既有 registry ↔ builtin_tools 延迟依赖 + control/desktop/worker 既有耦合；领域模块 ↔ builtin_tools 为惰性环（共享符号在 re-export 之前定义，import 期安全）。
2. runtime.agent_graph ↔ runtime.context_assembler —— 既有（本轮未改变其相互引用语义），惰性安全。
3. worker.handlers_forget ↔ worker.outbox_handlers —— 既有（遗忘 Saga 与 Outbox 处理器互引），惰性安全。

### 10.4 结论与处置
- 本轮重构未引入加载期循环依赖；工具注册、导入均正常（37 工具，含本机 `run_shell`，无 ImportError）。
- 残留 3 个 SCC 均为既有惰性环，加载与运行正常；修复需侵入式改动（涉及 control/worker/registry 核心契约），超出本轮「不改变业务行为」边界，列为下一轮治理项（见审计报告 §8.5）。

### 10.5 静态检查基线（2026-10-21）

> 本轮已把两类静态检查实际跑通并固化为基线，后续改动应以此为对照，不得通过关闭规则或放宽配置制造通过。

| 工具 | 版本 | 安装方式 | 全仓结果 | 本轮处理 |
| --- | --- | --- | --- | --- |
| ruff | 0.17.1 | pip（本机全局 Scripts） | 59 issues | 修 2×F821 真实缺陷、15×I001、1×UP035、6×F841；余为既有风格项 |
| basedpyright | 1.40.2 | pip | 5 errors / 67 warnings | 修 1 个由本轮引入的 reportMissingTypeArgument；余 4 error 在未触碰文件 |

命令（仓库根）：

- `ruff check backend/aiive`（按需 `--select F821,F841,I001` 定位真实缺陷）
- `basedpyright`（读取 pyproject.toml 的 [tool.basedpyright]；重构核心 `basedpyright backend/aiive/tools backend/aiive/runtime/agent_graph.py` 应为 0 errors）

已知遗留（非本轮引入，勿重复排查）：

- basedpyright error（第一轮已全部修复，第二轮复查全仓 0 error）：`forget/visibility_service.py:189/214/257`（setdefault / update 的 str | None）、`worker/handlers_forget.py:1502`（list[str | None] → list[str]）。
- ruff 既有风格项：UP037（本文件族沿用引号注解风格）、UP017、B023、BLE001、B010、C408、agent_graph.py 第三方导入块 I001。
- basedpyright warning 主体（第一轮遗留 66 条）：域模块 re-export 私有 `_handle_*` 触发的 reportPrivateUsage / reportUnusedFunction。
  第二轮已消除：领域模块 handler 改为公开名 `handle_*`，`builtin_tools` 以私有别名 `_handle_*` re-export（tests 引用不变），
  共享机制同步改为 `db_handler` / `require_ctx`；并移除 8 条多余 `# pyright: ignore`、修正 1 处 `func.max` 空表判断的类型收窄。

**第二轮复跑基线（2026-10-22）**

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| ruff | `ruff check backend/aiive --select F,E9` | 0 error（已纳入 CI 门禁） |
| basedpyright | `basedpyright`（全仓） | 0 errors / 0 warnings（第一轮遗留 66 warnings 清零） |
| 全量测试 | `python -m pytest` | 857 passed / 0 failed（改名与类型收窄后复跑） |
| 单文件隔离 | `bash scripts/check_single_file_tests.sh` | 91/91 个测试文件单独运行通过（已纳入 CI） |

**第三轮复跑基线（2026-10-22，安全门接入 ReleaseManager + 契约口径修正后）**

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| ruff | `ruff check backend/aiive --select F,E9` | 0 error |
| ruff（改动文件全规则） | `ruff check <改动文件>` | 新增/改写文件 0 issue；`builtin_tools.py` 维持 4 项 HEAD 存量（C408、B010×2、re-export 块 I001，均非本轮引入） |
| basedpyright | `basedpyright`（全仓） | **0 errors / 0 warnings / 0 notes** |
| 全量测试 | `python -m pytest` | **884 passed / 0 failed / 153.79s**（876 + 本轮新增 8） |
| 单文件隔离（本轮改动的 7 个测试文件） | 逐文件单独进程 | 7/7 通过 |

第三轮修复记录（勿重复排查）：

- `eval/replay.py` 访问 `bt.SessionLocal` 曾触发 3 条 `reportPrivateLocalImportUsage`——**仅全仓跑法可见，局部文件跑法不触发**；静态检查声明必须以全仓入口（CI 的 `basedpyright`）为准。已在 `builtin_tools.py` 用同名别名显式再导出修复（`# noqa: PLC0414`，monkeypatch 契约不变）。
- 闸门契约口径：`check_memory_single_source` 改为按 `memory_key_registry` 的 cardinality 判定（multi/未注册键的多条 active 合法），与 `MemoryStore._infer_cardinality`、`memory_maintenance_planner` 的既有口径一致。
- gate severity 语义落地：仅 critical 失败阻断；warning 失败（`check_context_snapshot_persisted`）记入 `GateResult.notes` 不阻断。
- 晋升双入口共用 `evaluate_promotion_gate`；`ReleaseManager.promote(run_gate=True)` 为生产路径（REST 与 `promote_slot` 工具），回滚刻意不设闸门。
- 晋升前另有一道**候选状态核对**（`ReleaseManager._candidate_block`，fail-closed）：槽位 `candidate_state.json` 为 `promotable=false`（修复失败/中断/恢复失败）或当前 `app/` 指纹与登记指纹不一致（验证后代码被改动）时直接阻断；无状态文件的槽位保持原有行为。

### 10.6 测试分层入口与耗时基线（2026-10-21）

> 全仓唯一入口是仓库根 pyproject.toml 的 [tool.pytest.ini_options]，testpaths = ["tests"]。
> 层级筛选必须用目录路径（pytest 9 的 -m 过滤先于 conftest 打标记，`-m unit` 不生效）。

| 入口 | 用例数 | 实测耗时（2026-10-22 安全门修复轮复测） |
| --- | --- | --- |
| `python -m pytest tests/unit` | 559 | 126.78s（夹具改造后 78.47s→安全门用例加入后回升；eval 四文件合计约 50s） |
| `python -m pytest tests/integration` | 315 | 31.48s |
| `python -m pytest tests/flow` | 10 | 9.13s |
| `python -m pytest`（全量） | 884 | **153.79s** |
| `python -m pytest tests/unit tests/flow`（默认快速集） | 569 | 约 136s（unit+flow 之和） |
| `PYTHON_BIN=.venv/Scripts/python.exe JOBS=4 bash scripts/check_single_file_tests.sh` | 91 个文件 | 约 3 分钟（91/91 通过；本轮另对 7 个改动测试文件单独复跑 7/7 通过） |

测试基础设施要点（改动前先读）：

- 根 `conftest.py`：注入 SQLite 地址与向量开关、为进程级库建表一次、统一结果输出。
- `tests/support.py`：SessionLocal 分发器（先于业务模块导入安装），`db_session` 会把隔离会话注册进来。
- `tests/conftest.py`：`db_session` 夹具（会话级模板库 `_db_template` 只建一次表，逐用例 `copyfile` 出独立库 + 外层事务回滚）；单元/流程层用 `db_session`。
  不要把模板库改回逐用例 `create_all`：实测建表 1.226s/次、拷贝 0.008s/次，改回去会让 unit 层从 78s 回到 330s。
- `tests/integration/conftest.py`：`db` 夹具（进程级共享库，会话级建表 + 用例级清空数据）；集成层用 `db`，不要用 `db_session`。
- 不请求 `db_session` 的用例会落到进程级库（已建表），适合需要生产代码自开会话提交的场景。
- Experience 流程使用每个用例独立的多会话数据库。HTTP 侧覆写 `get_db`，后台侧替换实际执行模块的会话工厂，避免惰性导入的 Handler 把临时工厂留给后续测试。

### 3.x `eval/` — 自进化安全闸门（Offline Replay Eval + Kernel Contract Checks）

> 最小可用的自进化安全门：promote 前必须离线跑通“内核契约检查 + 重放评测”，任一失败/异常/结果不完整一律 fail-closed 阻断晋升。无 LLM、无网络、无 API key，全部复用真实执行链（ToolRegistry.execute / MemoryStore / ORM 模型）。

| 文件 | 职责 / 关键符号 |
|---|---|
| `models.py` | 纯数据契约：`ContractResult`、`StepResult`、`EvalCaseResult`、`EvalRunResult`（`.ok`=无异常且 failed==0）、`GateResult`（`.to_summary()`）；无外部依赖，可 JSON 序列化 |
| `contracts.py` | 5 项内核契约检查（fail-closed，单检查异常记为 critical 失败）：`check_memory_single_source`（**按注册表 cardinality 判定**：single 基数键唯一；multi/未注册键多条 active 合法，见 memory_key_registry）、`check_key_events_persisted`（completed turn 必须有 chat_ended Event）、`check_outbox_idempotent`（operation_id 唯一 + 重复入队被唯一约束拒绝）、`check_safe_delete_guard`（危险/越界拒绝、域内允许）、`check_context_snapshot_persisted`（warning 级，不阻断）；`KERNEL_CONTRACTS` 列表 + `run_contract_checks(session, only=None)` |
| `scenarios.py` | 24 个离线确定性场景（eval.s01–eval.s24）：工具调用（echo/current_time/list_tasks/.../memory_search）、失败处理（未知工具/未授权来源/非法参数/safe_delete 拦截/域内允许）、记忆读写、Event/Outbox/Snapshot 写入与断言、组合流。`SCENARIOS` 列表；每场景用唯一 key/id 互不干扰 |
| `replay.py` | `isolated_eval_session()`（一次性 SQLite + 重定向 `aiive.tools.builtin_tools.SessionLocal` 给 db 工具用）；`ReplayRunner.run(session)` 把每个 step 派发到 `_exec_*` 走真实执行链；`run_replay_isolated()`（崩溃即 fail-closed 返回 `EvalRunResult(error=...)`） |
| `gate.py` | `SafetyGate.evaluate(live_session=None, candidate_app_dir=None, persist=False)`：先跑契约（有 live_session 用现场，否则隔离库），必跑 `run_replay_isolated()`，可选跑候选子进程（候选 backend 前置 PYTHONPATH 阴影当前 aiive，fail-closed 于非零/不可解析/缺 eval 包）；**severity 语义：仅 critical 失败阻断，warning 失败记入 notes 不阻断**；`ok = 关键契约 and 重放 and 候选`；`persist=True` 落盘 `runtime/eval_runs/*.json`。`evaluate_promotion_gate(candidate_slot_root, persist=True, gate=None)`：晋升统一入口（PromoteRollback / ReleaseManager 共用），异常一律转换为 ok=False |
| `persistence.py` | 结果落盘/读取：`save_gate_result` / `load_runs` / `latest`。目录解析优先级：`AIIVE_EVAL_RUNS_DIR` 环境变量 → 从 `__file__`/cwd 向上探测仓库根（含 `alembic.ini` 或 `pyproject.toml`+`backend/`）→ 历史 `parents[3]` 回退；源码与 wheel/site-packages（Docker）布局下均落在 `<repo>/runtime/eval_runs/` |
| `cli.py` | `python -m aiive.eval run [--json] [--out PATH]`：跑 `run_replay_isolated()` 并打印摘要或 JSON |
| `__init__.py` | 公共表面再导出 contracts/replay/gate/persistence/scenarios + 模型类 |

**接入点**：两个晋升入口在健康检查后、切换活动槽位前共用 `eval/gate.py::evaluate_promotion_gate(inactive_slot.root)`（fail-closed，异常也阻断）：
- `supervisor/release_manager.py::promote(run_gate=True)` —— **生产入口**（REST `POST /api/selfdev/{id}/promote` 与 `promote_slot` 工具共用；`ReleaseManager(manager=, probe=, state_file=, gate=)` 支持注入闸门替身）；
- `selfdev/promote_rollback.py::promote(run_gate=True)` —— 同语义保留入口（无生产调用方）。
回滚（rollback）是紧急逃生通道，刻意不设闸门。只读查询路由见 `api/routes_eval.py`（`GET /api/eval/runs`、`GET /api/eval/runs/latest`，`require_local_developer` 守卫）。

**测试**：`tests/unit/backend/test_eval_contracts.py`（5 契约正负例 + multi 基数合法重复）、`test_eval_replay.py`（24 场景全过 + 隔离稳定 + 损坏场景 fail-closed + 未授权工具拒绝）、`test_eval_gate.py`（干净系统通过 / 契约违规阻断 / warning 级不阻断 / 候选子进程失败阻断 / 候选缺 eval 包阻断 / promote 被阻断 / 通过后 proceed）、`test_eval_persistence.py`（落盘读取往返 + 目录解析）、`test_release_manager.py`（观察窗回滚 + 生产入口闸门阻断/放行/显式跳过）。

### 3.y PostgreSQL 核心契约测试（`tests/integration/pg/`）

> 在真实 PostgreSQL 上验证 SQLite 无法覆盖的事务/锁/并发语义。默认快速测试跳过（`pg` marker），
> 设置 `AIIVE_PG_TESTS=1` 后运行；CI 有独立 Job `postgres-contract`。

| 文件 | 职责 / 关键符号 |
|---|---|
| `tests/integration/pg/conftest.py` | `pg_url`（Docker `pgvector/pgvector:pg16` 一次性容器或 `AIIVE_PG_TEST_URL`）、`pg_engine`（`CREATE EXTENSION vector` + `create_all`）、`pg_sessionmaker`、`_route_sessionlocal`（把生产 `SessionLocal()` 重定向到 PG，复用 `tests/support.py` 分发器）、`_clean_pg`（每用例全表 TRUNCATE） |
| `tests/integration/pg/test_pg_contracts.py` | 8 个契约用例：PG 自检、advisory lock 真实持有、同键并发写只留 1 条 active、并发 claim 不重复、SKIP LOCKED 跳过锁定行不阻塞、forget cascade 异常回滚无半状态、forget deadletter 三表原子一致、写入回滚无记忆/投影残留 |
| `tests/integration/pg/test_pg_forget_write_concurrency.py` | 11 个 Forget×MemoryWrite 并发用例（两个独立连接 + 真实事务）：情况 A（写入持共享锁 → Forget 排他锁等待 → 提交后 cutoff 覆盖等待期间写入）、情况 B（Forget 持排他锁 → 写入等待 → 提交后读 active Shield 拒绝）、共享锁不串行化、回滚/异常释放锁、多写入+Forget 无死锁；真实入口覆盖 `handle_forget()`、REST `forget_endpoint`、直接 `execute_phase_a_shield` 不可绕过、`forget_old` 同事务先排他后共享；同时断言 `pg_locks` 授予状态与实际数据结果（MemoryRecord/MemoryEvidence/MemoryProposal/ForgetShield） |

**被测实现**：`memory/memory_write_service.py::_acquire_lock`（`pg_advisory_xact_lock`）、`forget/concurrency.py::acquire_forget_shared_lock` / `acquire_forget_exclusive_lock`（Forget 并发控制共享/排他事务锁，经 `MemoryWriteService._acquire_shared_write_lock` 与 `execute_phase_a_shield` 调用）、`worker/outbox_worker.py::claim_one`（`with_for_update(skip_locked=True)`）、`worker/handlers_forget.py`（cascade 事务边界）、`worker/outbox_worker.py::_deadletter_forget_stage`（deadletter 原子更新）。

**迁移一致性**：ORM 与 Alembic 迁移后的库结构由 `alembic check` 守护（CI `alembic` Job 在 `upgrade head` 后执行）。
`memory_vector_projections` 的 HNSW 索引 `ix_memory_vector_embedding_hnsw` 由迁移以裸 DDL 创建，
模型侧在 `MemoryVectorProjection.__table_args__` 同步声明（`postgresql_using="hnsw"` +
`postgresql_ops={"embedding": "vector_cosine_ops"}`，`.ddl_if(dialect="postgresql")` 抑制 SQLite），
因此 `create_all` 与迁移建库的索引定义一致。


## V62.6.1 当前执行链补记

`handle_agent_task_run → PersistentTaskRuntime.run → _dispatch_ready → CapabilityBroker.dispatch
→ ToolRegistry.execute_brokered → _execute_direct → execute_in_tool_thread → ThreadPoolExecutor
→ handle_forget → execute_phase_a_shield` 是 PostgreSQL 验收使用的实际调用链。

父、子线程各自持有和释放自己的授权连接；ThreadPool 启动前父线程释放，子线程新连接检查来源，
Phase A 使用原业务事务，父线程恢复后才继续。Runtime 每轮与 Broker 派发都会重新验证。
WorkingState 的语义项保存 source_turn_id；objective 的来源复用 ContentProvenanceRef，
`safe_boundary_snapshot` 将 Event/Turn/Artifact/ToolOperation/Approval 追溯后逐项过滤，
由 EpochManager 与 compaction 冻结路径使用。具体函数变更见验收报告的 AST 清单。
新增测试：`tests/integration/backend/test_forget_v6261.py`、
`tests/integration/pg/test_pg_forget_v6261.py`；已有正常记忆夹具通过
`tests/support.py::attach_memory_event_source` 显式创建真实 Event 来源，孤儿测试不使用此助手。

V62.6.1 测试清理：根 `conftest.py::_cleanup_test_db` / `pytest_sessionfinish` 在 fixture teardown 后关闭本进程 Session 和 engine，校验并移除本进程测试库，失败写 `tests/artifacts/validation/cleanup/<pid>/cleanup_report.json` 并置非零退出码；跨进程回归在 `tests/unit/backend/test_process_database_cleanup.py`。


## V63.2 版本索引（2026-11-10）

- WebSocket 首帧认证及现有 `routes_ws.py` 首个 `execution_status` 协议保持不变。Web `ChatPage.connect()` 和 Android `subscribeThreadEvents.connect()` 每次连接重置 `receivedInitialStatus`；首次状态无论 idle/running/busy 均同步服务器历史。
- 首快照或远端 Turn 从 running/interrupting 进入 idle 合并为一个刷新判断；复用 `loadRemoteMessages` / `refreshHistory` 覆盖本地历史，不按数量或正文去重。Web 推送消息仍按 event_id 去重。
- 本地 `inFlightRef` / `streamingRef` 为 true 时仅置 `historyRefreshPendingRef`，本地 Turn finally 先退出流式状态，再消费标记并刷新一次；Web 系统指令 finally 同样收口。
- `_raise_turn_conflict_error` 及 SSE 路由 TurnConflictError 兜底统一 retryable 规则：仅 `turn_in_progress` 为 true；`stale_thread_id`、`turn_cancelled`、`turn_interrupted`、`idempotency_key_mismatch` 及其他冲突为 false，保留已有状态码和字段。
- 回归入口：`tests/unit/backend/test_chat_api.py::TestChatAPI::test_post_chat_turn_conflict_contract`（6 类同步 HTTP / SSE 对照）；`scripts/verify_chat_reconnect.cjs`（实际回调离线回放）。验收结果及真机人工步骤见 `docs/plans/current_phase.md` V63.2。


## V64.1 版本索引（2026-11-10）

`model_context_window = AIIVE_LLM_CONTEXT_WINDOW`，`reserved_output_tokens = AIIVE_LLM_MAX_OUTPUT_TOKENS`，`hard_input_limit = model_context_window - reserved_output_tokens`。`TokenCount.safe_tokens` 已包含现有安全余量，最终检查 **safe_tokens + requested_output_tokens <= model_context_window**。不再存在分区 hard/soft 配额、Recent 弹性额度、Graph 35% 预留或分区总额校验；旧 `AIIVE_CONTEXT_BUDGET_JSON` 仅输出弃用警告并被忽略。`ModelProfile`、`TokenCounter` 安全余量和 TurnExecution 共享缓存保持不变。

一次收集可见候选后构建完整 messages + tools，并调用真实 TokenCounter。超限时按顺序逐项移除，每次重新渲染并重新计数：最旧完整历史 Turn → 统一 RetrievalHit 中 final_score 最低的 Memory/历史摘要 → score 较低、hop 较远的完整 Graph 关系 → 较旧完整 SegmentSummary → WorkingState Artifact 引用及低优先级 open_loop → 按原角色优先级反向移除完整 Core Block（优先保留 human_identity）。Stable Contract、安全约束、当前消息、目标、关键约束、P0/P1 循环、待审批、未确认副作用及运行中工具状态保留；interrupted_unknown 工具事实整组保护。保留工具调用与结果成对。必要内容仍超限则 ContextBudgetExceededError，不调用模型；不做字符比例截断或即时 LLM 压缩。

`_finalize_turn()` 完成 Turn 并 flush 当前 Event 后，通过 `ThreadState.load_recent_messages_bounded(token_budget=None, segment_id=...)`、现有 TokenCounter 和 ToolResultNormalizer 统计当前 Segment 的实际历史 Token（`BoundedReadStats.estimated_tokens`）。有效阈值为 `min(AIIVE_SEGMENT_SEAL_TOKEN_THRESHOLD=64000, hard_input_limit * 0.5)`；达到该阈值或 `max_segment_turn_records=32` 时设置现有 pending_seal_at/sealed_by_turn，与当前 Turn 同事务提交。Memory/Graph/工具定义等 Prompt 内容不计入历史密封触发。保留 15 分钟 Idle Sealing、Scheduler、EpochManager、Outbox 和原有非终态/副作用阻塞条件。

`compaction.validate_compaction_prompt()` 使用 LiteLLMTokenCounter、ModelProfile、TokenSafetyConfig 检查完整摘要 Prompt 的 safe_tokens + 配置最大输出 <= 配置模型窗口。`handle_segment_sealing()` 每次 llm.chat 前计数，包括追加错误回复后的 JSON retry Prompt；确定性超限立即走 `_build_extract_fallback_summary()`，记录 compaction_prompt_overflow 与 deterministic-extractive-fallback，继续 merge_summary、Cover Check、source_hash/fencing 和事务提交，不消耗 Worker 重试。Forget `_try_generate_summary()` 同样门禁，超限返回 None，沿用 redacted 降级；不改变来源过滤与重建语义。Epoch Checkpoint 仍为确定性聚合，无新增模型调用。

- 完整调用链：TurnExecution._load_context → ContextAssembler（Forget 可见候选 / AUTO 全局候选上限 / 全量工具定义）→ ContextOverflowPacker → TokenCounter → final MemoryAccessTracker / ContextSnapshot → AgentGraph；finalize Event flush → 当前 Segment 统计 → pending_seal → Scheduler → EpochManager freeze → segment_sealing Outbox → Prompt gate → merge / Cover Check / fenced commit。
- 数据访问上限保留：历史分页/Turn/Event/原始字节；Memory top_k/路由上限；Graph hops/batch/relations；近期摘要数；Core 3 Block；工具结果 Artifact 和 SINGLE_TOOL_RESULT_INLINE_LIMIT；显式 SEARCH/DEEP 独立预算。WorkingState 在收集时复用 safe_boundary_snapshot 的逐项来源可见性检查。
- 测试导航：`tests/unit/backend/test_context_overflow.py`；`tests/integration/backend/test_context_v641.py`；`tests/integration/pg/test_pg_context_v641.py`；旧 ContextAssembler / Recall / ThreadState 测试已迁移到全局预算契约。结果见 current_phase V64.1。


## V64.2 版本索引（2026-11-11）

- `runtime/context_policy.py`：ContextCandidateDecision、POLICY_VERSION、rank_source、eviction_key；无 IO 的字典序规则。
- `runtime/context_overflow.py`：ContextCandidates.prepare 固定来源排名、T0–T3、Graph 冲突原子组；remove_next 全局淘汰并生成元数据 selection_trace/eviction_order；pack 保留完整 render/recount Hard Gate。
- `runtime/context_assembler.py`：可见候选收集后提供单项 TokenCounter 估计，最终候选重建 recall_pack/touch，ContextSnapshotData.selection_trace。
- `runtime/agent_graph.py`：输入/输出 Snapshot 合并传递 trace；`runtime/turn_execution.py::_rotate_snapshot` 写现有 meta.selection_trace。
- 测试：`test_context_policy.py`、`test_context_overflow.py`；集成 `test_context_v641.py` 的最终 touch / Forget / trace 断言、`test_context_assembler_input_snapshot.py` 的 JSON 持久化断言；PG `test_pg_context_v642.py`。
- 具体策略和示例见 `docs/architecture/Phase_1.md` V64.2；真实验收结果见 `docs/reports/2026-11-11_V642_context_policy.md`。V64.1 固定来源淘汰顺序被此策略替代，其余预算/密封契约保持。


### 2026-11-11 测试问题修复补充

- `tools/local_shell.py::resolve_bash`：按显式配置、PATH、PATH 中 Git 的安装目录、常见 Git Bash 路径查找；每个存在的候选必须通过 `bash_version` 探测。失效 Windows/WSL 启动器不阻断后续候选。
- `bash_version`：3 秒超时、隔离环境、要求成功退出且 stdout 首行为 GNU Bash；只缓存成功结果。找不到有效 Bash 时继续返回 `shell_unavailable`，不替换执行后端。
- 根 `conftest.py`：`tempfile.mkstemp` 独占创建 `aiive_test_<pid>_<随机后缀>.db`，防止 PID 复用时继承旧库 schema；清理仍校验临时目录与本进程拥有的精确文件名。
- `test_local_shell.py` 新增无效候选回退、非默认 Git 安装、非 Bash/失败输出、超时后恢复、成功缓存和探测环境隔离回归；`test_process_database_cleanup.py` 新增 PID 残留库回归。
- `test_builtin_mcp.py` 用实际加载的 `runtime_client` 定位固定 Python 服务入口，保持生产可信路径校验不变；激活失败断言显示结构化错误。


## P1 跨端工作中心代码定位（2026-11-12）

| 范围 | 文件 | 职责 |
|---|---|---|
| 安全后端 | `task_runtime/work_read_model.py`、`api/routes_agent_tasks.py` | 可见性过滤的 Action 摘要、静态 Timeline 投影；部分步骤编辑保留省略字段 |
| 委派卡片 | `runtime/action_cards.py`、`runtime/tool_executor.py` | delegate_task → agent_task_created；区别提醒 task_created |
| 公共逻辑 | `shared/work/types.ts`、`client.ts`、`operations.ts` | 安全契约、现有 REST 写接口、Attention 按 kind 分流、计划编辑与依赖校验 |
| 公共同步 | `shared/work/controller.ts`、`connection.ts` | 失效信号去重、串行快照、选择版本保护、原始 sequence 补齐、重连/前台/网络恢复 |
| 公共文件 | `shared/work/files.ts` | 1 MiB 有界读取、offset 校验、SHA256、文件名安全、MIME 白名单 |
| 工作报告阅读 | `shared/work/WorkReport.tsx`、`task_runtime/report_pages.py`、`WorkReadModel.report_page` | 双端共享分页展示，游标绑定任务和报告版本，每次读取重验可见性。 |
| 长任务报告取证 | `TaskReadRepository.report_evidence_windows`、`TaskAgentExecutor.generate_report` | 先扫任务证据 ID，按草稿引用和时间分批投影可见摘要。报告按输入预算决定是否扩展。成本与覆盖率回归见 `tests/integration/backend/test_report_evidence_budget.py`。 |
| 成果续作 | `shared/work/ContinuationForm.tsx`、`api/routes_agent_tasks.py::continue_work`、`task_runtime/continuation.py` | 请求 ID 幂等创建关联任务。任务输入引用选中的文件并继承 Forget 来源证明。Worker 通过 `read_continuation_report` 续读原报告，现有文件工具仅能访问显式选择的源文件。报告生成阶段复用近期已读报告页与文件页的有界正文。 |
| Web | `frontend/src/pages/TaskCenterPage.tsx`、`components/WorkDetail.tsx`、`WorkFile.tsx`、`WorkPlanEditor.tsx` | 工作列表/详情/操作/编辑/校验保存；WorkCenter.css |
| Android | `apps/android/src/App.tsx`、`src/work/WorkCenter.tsx`、`useWorkCenter.ts`、`PlanEditor.tsx`、`WorkFile.tsx` | 保持 ChatApp 挂载、Thread 订阅互斥、独立单列卡片和详情 |
| 原生适配 | `apps/android/src/work/nativeFiles.ts` | Filesystem Cache 逐段追加、Documents 复制、Share URI、失败清理 |
| 测试 | `frontend/scripts/test-work-model.mjs`、`tests/integration/backend/test_p1_work_contract.py` | 生产逻辑 Node 测试与真实后端投影/编辑/历史恢复契约 |

旧 Web `api/agentTasks.ts` 和 `hooks/useTaskEvents.ts` 在调用方检查及验证后清理。
最终契约、选型优劣和验收结果见 [P1 报告](reports/2026-11-12_P1_work_center.md)。


## P2 聊天附件链路

- `api/routes_attachments.py`：认证中间件保护的有界 raw-body 上传、元数据、下载、未发送删除。
- `runtime/attachments.py`：MIME/签名/像素/解压限制、复用 document_reader、可见性、关联与 GC。
- `db/models.py::Attachment` / `c4d7e9f1a203`：只保存安全元数据、SHA256、对象键及 Thread/Turn/Event 关联。
- `runtime/turn_execution.py`：同事务附件关联，指纹包含附件 ID 集合，按视觉配置选择模型。
- `runtime/context_assembler.py`：临时资料注入，原有全局打包与预算；快照仅附件元数据。
- `forget/visibility_service.py`：attachment_context 来源依赖关闭原件与派生轮次；ThreadState 历史读过滤。
- `shared/chat/composer.ts`、`shared/randomId.ts`：两端共用输入法回车判定和请求 UUID。重复发送相同文本会启动新轮次，未确认的草稿重试沿用同一轮次 ID。
- `shared/chat/attachments.tsx`：两端共用文件选择和消息框粘贴上传、进度、失败重试、预览、完整性检查及卡片。
- `apps/android/src/work/chatFiles.ts`：官方 Filesystem / Share 桥接。
- `tests/unit/backend/test_chat_attachments.py`：格式、安全、真实 SSE 路由、上下文、预算、取消与 Forget。


## P1/P2 收尾链路

- shared/work/connection.ts：首帧与执行结束转换共用刷新；controller.ts 独立处理快照分区失败。
- runtime/attachments.py::LoadedAttachments：统一 Prompt/元数据/来源集合；check_quota 在读取前限制累计资源。
- forget/content_scrub.py::attachment_ids/scrub_attachments：中央 Scrub/Verify/对象共享引用；不清 memory_only 原件。
- runtime/attachments.py::retire/reconcile/process_cleanup_actions：事务内解除引用与历史修复，提交后安全删除/失败重试。
- shared/chat/draft.ts：已知未执行错误保留 File、作废旧上传 ID；两端共用恢复行为。
- shared/chat/stream.ts：Web 与 Android 共用的 SSE 帧解析（CRLF 归一、event/data 行、JSON 容错），两端只保留各自事件语义映射；按完整行处理跨 Chunk CRLF、结束时 flush UTF-8 decoder，`frontend/scripts/test-chat-model.mjs` 直接测试真实解析器的九项边界。
- shared/chat/history.ts：后端历史消息 DTO 的唯一声明（ActionCard / PendingOperation / ToolExecution / ThreadHistoryMessage / Page），两端 API 层直接引用。
- shared/chat/errors.ts：ChatApiError 与 HTTP/SSE 统一错误载荷解析；Web 以 ApiError 别名导出。
- d5e8f102b304：附件 Event 查找索引；历史分页只查询当前页 Event，并批量校验可见性。
- tests/integration/backend/test_chat_attachment_forget.py 与 pg/test_pg_chat_attachments.py：中央事务与历史补偿契约。

最终收尾：ForgetVisibilityService.blocked_attachment_ids 批量检查上传时间 Shield；
process_cleanup_actions 经 VerifyReport/共享引用复查后设置 GC verified_at，交回正常 Retention。


## V1 聊天附件按需读取（2026-11-13）

- `runtime/attachments.py::event_attachment_refs/render_attachment_refs`：批量可见元信息，跟随原始消息参与 Token 统计与 Turn 裁剪。
- `tools/attachment_tools.py`：Main/Worker 共享 list/read 注册；Thread 来自 RunContext，原件只在 read 时校验 SHA256 并解析。
- `task_runtime`：Worker 专用 record_attachment_progress、JSON task_state、Checkpoint 恢复与全文完成门禁；结构化有界读取结果保留在 Evidence 摘要和下一次 Worker Context。
- 详细调用链、权限、来源与验证见 `docs/reports/2026-11-13_V1_attachment_on_demand.md`。


## V1 附件授权与读取性能收尾（2026-11-13）

- `runtime/attachment_access.py`：真实 user Event/Turn 绑定校验、结构化 Task 授权名单和 Skill 门禁；Repository 创建时验证，Worker 三工具逐次核对。
- `runtime/attachment_cache.py`：16 MiB / 16 条目进程内 LRU，单条目最多 4 MiB；SHA、PARSER_VERSION、CHUNKER_VERSION 等组成键，权限检查在缓存之前。
- `tools/attachment_tools.py`：Vision 的短事务预检与提交、事务外模型请求、短事务 revision/来源/Task 复检；query 零命中与顺序 EOF 明确处理。
- 新验收：`tests/unit/backend/test_attachment_isolation.py`；真实 advisory lock 竞态：`tests/integration/pg/test_pg_chat_attachments.py::test_pg_vision_releases_forget_lock_and_rejects_race`。


## V1 运行数据持久化

Backend 统一通过 `storage/data_paths.py` 读取 `AIIVE_DATA_DIR`，不依赖包安装位置。
源码默认 `.data` 相对进程 CWD；`scripts/start.sh` 进入仓库根目录，因此已有数据继续可用。
Docker Compose 明确设为 `/app/.data`，由命名卷 `aiive_data:/app/.data` 持久化。
绝对路径保持用户指定位置；历史 `.data/foo` 映射到数据根下 `foo`；其他相对配置仍相对 CWD。
启动在迁移和 Worker 前执行目录创建及临时文件写入、读取、删除校验，失败阻断启动。

```text
/app/.data/
├── object_store/
├── mcp_sandbox/
├── knowledge/
├── tool_outputs/
├── memory_projection/
├── auth_secret
├── task-worktrees/
└── runtime/
    └── supervisor/
```

| 状态 | 旧默认路径 | 新默认路径（相对数据根） |
| --- | --- | --- |
| 原始附件和其他对象 | 包位置推导的 `.data/object_store` | `object_store/` |
| MCP npm 安装产物 | 包位置推导的 `.data/mcp_sandbox` | `mcp_sandbox/` |
| 知识导入目录 | 包位置推导的 `.data/knowledge` | `knowledge/` |
| 工具输出 | CWD `.data/tool_outputs` | `tool_outputs/` |
| 记忆投影 | CWD `.data/memory_projection` | `memory_projection/` |
| JWT 密钥 | CWD `.data/auth_secret` | `auth_secret` |
| Task 工作树 | 用户仓库 `.data/task-worktrees/<task-id>` | `task-worktrees/<task-id>` |
| Supervisor | 应用仓库 `runtime/supervisor` | `runtime/supervisor/` |

PostgreSQL 继续使用独立的 `pgdata` Volume。Object Store 保存原始附件及其他对象。
Auth Secret 丢失会导致已有 JWT 失效；Memory Projection 是可重建派生数据；Tool Output 保留独立 Retention。
MCP Sandbox 及数据库记录的 sandbox_path 必须跨容器重建保留。`~/Documents` 和用户显式配置的知识目录继续受原有权限边界约束，外部知识目录需要自行挂载持久卷。
可选 TEI 的 `AIIVE_LOCAL_EMBEDDING_CACHE_DIR`（默认宿主机 `.data/models/embeddings`）是宿主机 bind mount 到 TEI `/data` 的缓存，不是 Backend 容器内部路径；不随 Backend 数据根重定位。

升级前请备份旧容器和卷。在删除旧 Backend 容器前检查 `/usr/local/lib/python3.12/.data` 是否有遗留数据：
用 `docker cp <旧容器>:/usr/local/lib/python3.12/.data ./aiive-legacy-backup` 导出，再将内容合并到挂载 `aiive_data` 的 `/app/.data`。
合并前停止写入并备份目标卷，遇到同名文件应人工比对，禁止覆盖密钥或清空卷。
旧数据库 MCP launch / sandbox_path 可能仍引用旧绝对路径，需在备份后人工修正为 `/app/.data/mcp_sandbox/...` 并核验启动入口。
源码的旧 Supervisor 状态和用户仓库 Task 工作树也不自动移动：活动任务结束后再切换，保留旧目录备份。
本实现不扫描、不删除、不自动迁移旧数据。

CI `scripts/smoke/compose_persistence.py` 写入确定性对象并记录 ObjectRef、SHA256 和密钥摘要，
执行 `docker compose up -d --force-recreate backend`，等待健康后用原引用读取并核对摘要。
只有 CI 的一次性测试栈最终执行 `docker compose down -v`；生产升级不要删除卷。

## V1 本地备份（2026-11-13）

- `scripts/backup/`：backup / restore / verify、完整性审计、隔离恢复测试。
- `deploy/systemd/aiive-backup.*`：root oneshot 与每日 03:00 timer。
- [恢复手册](operations/local-backup.md)：密码、容量、保留、故障与验收边界。

- `scripts/backup/fixture.py`：真实业务模型夹具、恢复后认证/消息/附件 HTTP 校验；[2026-11-14 验收证据](reports/2026-11-14_local_backup_restore.md)。
