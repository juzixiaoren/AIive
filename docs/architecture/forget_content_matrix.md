# Forget 内容承载矩阵（V62.2）

本文件是 Forget 宽范围 Scrub / Purge / Verify 的审计基线。所有清理与验证实现必须
与本矩阵一致；新增内容字段时同步更新本文件与 `forget/content_scope.py`。

## 普通遗忘

默认的 `memory_only` 在一个事务中清除命中的长期记忆正文、直接证据、向量、图谱、检索项和核心记忆缓存。开启文件投影时另行刷新。状态直接返回 `verified`，数量仅计算实际变更的记忆，重复提交返回零。保留最小的记忆删除标记及其来源 ID，阻止从同一旧事件重抽，后续新事件可以形成新记忆。

历史原文、摘要、任务、经验及其可见性保持不变。升级前普通遗忘产生的事件标记不再屏蔽历史，已经被旧流程清空的正文不会自动恢复。下文的级联、屏蔽和清理仅适用于明确指定的 `history_only` 或 `everywhere`。调用方以前若依赖省略 mode 删除历史，需改为显式传入对应模式。

## 0. 边界与命名

- **tasks** 是提醒任务（`tasks` 表）；**agent_tasks** 是 Task Runtime 持久化任务，
  二者是不同模型，不能互相当作对方清理。
- **artifacts** 是普通工具产物（`artifacts.content` 文本）；**task_artifacts** 是
  Task Runtime 产物（对象存储 bucket/key + summary），二者独立。
- 单用户本地优先：`all_user_data` 覆盖用户导入的 Knowledge 与对象存储原文。
- **范围冻结**：所有直接内容记录（Event/Turn/Memory/Task/Knowledge/子记录）以 Phase A
  写入 `ForgetSelectorManifest.cutoff_created_at` 为界，只清理 cutoff 之前已存在的数据；
  cutoff 之后独立产生的数据必须保留。派生记录（Summary/Checkpoint/Proposal/Retrieval/
  派生 Memory）不看自身创建时间，只要 Provenance 指向被遗忘来源，即使创建于 cutoff 之后
  也必须清理。
- 各表使用真实时间列：Event/Turn/Segment/Epoch/AgentTask/Task/Document 用 `created_at`；
  WorkingState 用 `updated_at`；RetrievalIndexEntry 用 `created_source_at`；Task 子记录
  用各自 `created_at`。
- 外部文件系统中 `documents.source_path` 指向的用户原始文件**永不删除**。
- 对象删除在数据库事务提交之后执行，并记录 `forget_actions.action_type='delete_object'`
  以便重试；数据库引用清空不等于对象已删除，Verify 必须检查对象存储实际状态。

## 1. 直接内容承载表

| 表 | 内容字段 | 关联 / 命中方式 | Selector | Mode | Scrub | Verify |
|---|---|---|---|---|---|---|
| `events` | `payload` | `thread_id` / `turn_id` / `id` / `created_at` | thread/time/all/event/turn/memory 来源 | memory_only 保留；其余清空 | `payload='{}'` | 范围内非空 payload 数=0 |
| `turn_records` | `response_payload` | `id` / `turn_id` / `thread_id` / `created_at` | 同上 | memory_only 保留；其余置 NULL | `response_payload=NULL` | 范围内非空=0 |
| `turn_event_inbox` | `payload` | `thread_id` / `created_at` | thread/time/all | memory_only 保留；其余清空 | `payload='{}'` | 非空=0 |
| `llm_calls` | `input_preview`, `output_preview` | `thread_id` / `created_at` | thread/time/all | 全部清空 | `=''` | 非空=0 |
| `context_snapshots` | `context_items`, `meta` | `thread_id` / `created_at` / `segment_id` | thread/time/all/segment | 全部清空 | `'[]'` / `'{}'` | 非空=0 |
| `working_states` | `current_objective` + 8 个语义 JSON | `thread_id` / `updated_at` | thread/time/all | 全部清空 | NULL / `'[]'` | 非空=0 |
| `tasks`（提醒） | `title`, `description`, `condition` | `thread_id` / `created_at` | thread/time/all | 全部脱敏 | `'[redacted]'` / `''` | 非空正文=0 |
| `artifacts`（普通） | `content` | `thread_id` / `created_at` / `turn_record_id` | thread/time/all/turn | 全部脱敏 | `'[redacted]'` | 非空正文=0 |
| `attention_states` | `focus_topic`, `recent_topics` | `thread_id` / `created_at` | thread/time/all | 全部清空 | NULL / `'[]'` | 非空=0 |
| `threads` | `title` | `id` / `created_at` | thread/time/all | 脱敏 | title='[redacted]' | 非空=0 |
| `agent_task_watches` | `config`, `cursor` | `task_id`（目标 Task） | 随 Task | '{}' | 非空=0 |
| `desktop_action_receipts` | `result_payload`, `error_message` | `action_id`（目标 Action） | 随 Task | NULL | 非空=0 |
| `tool_operations` | `params`, `result_payload`, `effect_receipt`, `error_message` | `thread_id` / `turn_record_id` / `created_at` | thread/time/all/turn | `'{}'` / NULL | 非空=0 |
| `approval_requests` | `tool_args`, `preconditions`, `effects`, `execution_result`, `risk_snapshot`, `error_message` | `thread_id` / `turn_record_id` / `created_at` | thread/time/all/turn | `'{}'` / `'[]'` / NULL | 非空=0 |

## 2. Memory / 维护 / 检索

| 表 | 内容字段 | 关联 | Scrub | Verify |
|---|---|---|---|---|
| `memory_records` | `content`, `structured_value`, `graph_facts` | Target memory / 来源 Event-Turn 派生 | content='[forgotten]', 其余 NULL | 目标记录正文已脱敏 |
| `memory_proposals` | `content`, `structured_value`, `evidence`, `raw_payload`, `normalized_payload` | final_memory_id；`source_event_ids` JSON 成员；`source_turn_id`/`source_turn_record_id` | content=NULL, structured='[]'/'{}'、evidence='[]'、raw/normalized=NULL | 五类字段均无正文 |
| `memory_evidence` | `content_span` | memory_id；来源 event 成员 | 目标 memory 行删除；其余命中来源的行 content_span='' | 目标 memory 无行；命中来源的 span 为空 |
| `memory_maintenance_inputs` | `snapshot_json` | `memory_record_id` | NULL | 非空=0 |
| `memory_maintenance_actions` | `details`, `preconditions` | `subject_memory_record_id`；`related_record_ids` JSON 成员 | NULL | 非空=0 |
| `core_memory_blocks` | `content`, `source_memory_ids` | `source_memory_ids` JSON 成员 | 命中即删除整块（派生缓存可重建） | 无块引用目标 memory |
| `retrieval_index_entries` | `title`, `search_text`, `snippet`, `metadata` | memory_id / segment_id / epoch_id / Summary / Checkpoint / thread / time / all | 清正文/元数据，`is_searchable=false`, `is_current=false` | 正文/meta 为空、Token=0、不可搜索/非当前 |
| `retrieval_index_tokens` | `token` posting | 受影响 entry_id | 物理删除 | Token 数=0 |
| `graph_relations` / `graph_entities` | `source_span` / 实体名 | `source_memory_id` | 关系删除；无引用实体删除 | 无目标关系/孤儿实体 |

## 3. 摘要 / 检查点 / 压缩

| 表 | 内容字段 | 命中 | Scrub（保留 ID/版本/哈希） |
|---|---|---|---|
| `segment_summaries` | goal, outcome, decisions, open_loops, entities, artifacts, important_tool_results, active_constraints, unresolved_failures, omitted_artifact_refs | `segment_id`；`source_event_ids` JSON 成员；`source_turn_ids` JSON 成员 | 文本='[redacted]'，数组='[]'；保留 source_* / source_hash / summary_version / model_id |
| `epoch_checkpoints` | current_goal, completed_milestones, open_loops, active_constraints, current_decisions, referenced_artifacts, relevant_entities, latest_verified_tool_states | `epoch_id`；`source_segment_ids` JSON 成员 | 文本='[redacted]'，数组='[]'；保留 source_segment_ids / source_hashes / version |
| `compaction_inputs` | `working_state_snapshot`（另清 `turn_manifest`/`event_manifest`） | `segment_id` | '{}' / '[]' |
| `epoch_compaction_inputs` | current_objective, open_loops, active_constraints, artifact_refs, verified_tool_states | `epoch_id` | NULL / '[]'；保留 source_segment_ids / source_hashes / snapshot_hash |

## 4. Task Runtime（`agent_*`）

| 表 | 内容字段 | 清理 |
|---|---|---|
| `agent_tasks` | title, goal, task_brief, task_state, report, last_error | 脱敏/清空；运行态任务转合法终态 `cancelled`，避免恢复逻辑继续执行；仅保留版本（`budgets` 列已删除） |
| `agent_runs` | input_snapshot, output_summary, error_message | 清空 |
| `agent_actions` | arguments, preconditions, effects, result_summary, evidence_refs, error_message | 清空 |
| `agent_task_events` | payload | '{}' |
| `agent_task_checkpoints` | state, plan, pending_action_refs, evidence_refs | '{}' / '[]' |
| `task_evidence` | summary, inline_payload, object_bucket/object_key | 脱敏；对象引用置空并登记删除 |
| `task_artifacts` | name, summary, object_bucket/object_key | 脱敏；对象引用置空字符串并登记删除 |

命中：`agent_tasks.thread_id`（thread，按父 Task `created_at <= cutoff`）、全部
（all_user_data）、turn/event 选择器经 `source_turn_record_id` 关联。time_range 额外按
`AgentRun/AgentAction/AgentTaskEvent/AgentTaskCheckpoint/TaskEvidence/TaskArtifact`
各自的 `created_at` 发现子记录并反向找父 Task；只清理命中子记录，不整体清空父 Task。
父 Task 的 `task_state/task_brief` 中对已清理 id 的引用替换为 `[forgotten]`；运行中
任务因此无法安全恢复时转合法终态 `cancelled`。

## 5. Knowledge / Object Store

| 对象 | 内容 | 命中 | 清理 |
|---|---|---|---|
| `documents` | title, object_bucket/object_key（原文对象） | all_user_data；everywhere+time_range | status='deleted', title 脱敏, 对象引用 NULL；**不删 source_path 文件** |
| `chunks` | content | 目标 document_id | 删除 |
| `knowledge_chunk_vectors` | embedding | 目标 chunk_id | 删除 |
| 对象存储 | bucket/key 内容 | 上述对象引用 | 提交后删除；仅当无任何其他行引用 |

对象删除流程：DB 事务内解除引用并插入 pending `forget_actions` → COMMIT → 逐条删除对象
→ 成功标记 done；失败标记 failed 并返回可重试。Verify 重新读取对象存储，pending/failed
或对象仍存在即失败，Shield 保持 active。

## 6. 辅助内容表（V62.3）

| 表 | 内容字段 | 命中 | 清理 |
|---|---|---|---|
| `memory_conflict_cases` | old_content, new_content, proposal_payload, evidence, graph_evidence, question, verdict_reason, decision_span, resolution_reason | old_memory_id / resolved_memory_id / proposal_id / question_event_id / thread / time / all | 文本脱敏、JSON 清空；pending/asking → stale |
| `memory_recall_runs` | request_query, scope_context, routes_executed | trace_id / RecallCandidate.memory_id / time / all | 查询与 scope 脱敏 |
| `retrieval_runs` | query | trace_id / time / all | query 脱敏 |
| `turn_event_inbox` | payload | thread / time / turn_record_id / turn_id / message_event_id | 清空（memory_only 保留） |
| `tasks`（提醒） | title, description, condition | thread / time / `source_event_id` | 脱敏，不取消仍有效提醒 |
| `approval_requests` | tool_args, preconditions, effects, execution_result, risk_snapshot, error_message | thread / turn / time / task_id / action_id | JSON/NULL 脱敏 |
| `llm_calls` | input_preview, output_preview | thread / time / trace_id | 清空 |
| `outbox_jobs` | payload 中的正文键, error_message | trace_id | 只替换 content/text/query/summary/prompt/result/output/input/message/body/preview/raw_text/raw_payload/arguments/params/tool_args 等正文键；保留 operation_id/status/幂等字段 |

## 7. Scrub ↔ Verify 字段对应

`forget/content_scrub.py` 的 `SCRUBBED_FIELDS` 与 `VERIFIED_FIELDS` 是一一对应的字段清单
（当前各 132 项）；集成测试断言 `SCRUBBED_FIELDS <= VERIFIED_FIELDS`。新增清理字段必须
同时加入两集合，并在 `verify_scope()` 中增加真实残留查询。测试
`test_every_scrubbed_field_residue_detected` 对每一个非物理删除字段逐项注入残留并断言
Verify 失败；物理删除行（Evidence/CoreBlock/Token/Chunk/Vector）单独注入验证。

未知引用结构（非数组、数组元素为对象/嵌套数组/数字等）只在本次影响范围内统计
（`count_unknown_references`），fail-closed；无关历史数据不会阻断 Forget。

## 8. Selector × Mode 矩阵

| Selector | memory_only | history_only | everywhere |
|---|---|---|---|
| memory_ids | 仅长期记忆及直接投影 | 不支持 | 清目标 memory、派生及其来源历史 |
| turn_ids / event_ids | 不支持 | 清历史与派生 | 清历史与派生 |
| thread | 不支持 | 清 Thread 全部内容（含 Task Runtime） | 同 history_only |
| time_range | 不支持 | 清范围内 Event、Turn 及派生 | 同 history_only 加范围内 Document |
| all_user_data | 不支持 | 不支持 | 清全部内容、Knowledge 及对象 |
| canonical_key / scope | 仅长期记忆及直接投影 | 不支持 | 清目标记忆、派生及独占来源历史 |

**Cutoff 列（适用于所有行）**：直接记录只命中 `created_at/updated_at <= cutoff` 的行；
派生记录（Summary/Checkpoint/Proposal/Retrieval/派生 Memory）按 Provenance 命中，
不受自身创建时间限制。all_user_data 同样冻结在 Phase A cutoff。

## 8. 非内容表审计结论

以下表已审计但不属于用户正文承载位置，不纳入 Scrub（不标记为“已清理内容”）：

- `memory_recall_candidates` / `retrieval_candidates`：仅 id/分数/路由/排除原因。
- `retrieval_index_generations` / `retrieval_index_runs` / `compaction_runs` /
  `checkpoint_runs`：状态、游标、计数、错误摘要；不含用户正文。
- `auth_owner`、`desktop_nodes`、`capabilities`、`selfdev_*`、`thread_execution_lease`、
  `turn_recall_*` 等运行/配置表：无用户内容字段。
- `memory_vector_projection`：仅向量与版本；Memory 被遗忘时由 `_scratch_batch` 的
  `memory_vector_projection` 删除逻辑处理（Phase A 对显式 ID 已删除）。

## 9. Outbox Payload 契约与异步阻断（V62.4 / V62.5）

契约模块：`backend/aiive/worker/outbox_payload_contract.py`，Scrub / Verify / Worker 共用。

| job_type | 正文/需清理字段 | 保留的引用/状态/幂等字段 |
|---|---|---|
| `memory_extraction` | user_message, reply | source_event_ids, source_turn_record_id, source_turn_id, thread_id, assistant_event_id, message_source, extraction_mode, operation_id |
| `goal_event_dispatch` | event_payload | event_id, event_type, source, thread_id, occurred_at |
| `goal_trigger_decision` | trigger_event_payload, reason, trigger_event_type | task_id, step_id, trigger_key, trigger_event_id, fired_at, trace_id, pending_event_dedupe_key |
| `reminder_delivery` | title, content | task_id, thread_id, task_type, scheduled_at, operation_id, schema_version |
| `agent_task_run` | goal, reason, failure_reason, task_title, summary, query | task_id, trigger, trace_id, schema_version |
| `memory_conflict_question/reply/cleanup` | question, message, content, title, reason | conflict_case_id, thread_id, status |
| `tool_operation` | name, params, result, error, tool_args, arguments | tool_call_id, idempotency_key, operation_id |
| `improvement_discovery` | title, content, message, goal, content_preview | operation_id, schema_version |
| `segment_sealing / epoch_checkpoint / epoch_rollover / memory_maintenance` | summary, content, goal, reason | segment_id, epoch_id, source_id, operation_id |

- 清理：`redact_job_payload()` 递归支持 dict / list / 嵌套 list / scalar（顶层为 List 时同样清理）；
  正文键替换为 `[redacted]` / `{}` / `[]` / NULL，写入 `forget_content_redacted=True`；保留定位、引用、状态与幂等字段。
  `payload_has_content()` 使用同一递归结构判定，Scrub 与 Verify 不会出现「清得掉但检不出 / 检得出却清不掉」。
- 异步阻断：`handle_memory_extraction` 在 LLM 调用前（Phase A 之后）与持久化写入前（Phase C）双重调用
  `_extraction_blocked_reason()`；命中 Shield/Tombstone 或已 Scrub 载荷时收敛 IngestionRun 为 succeeded 并直接
  COMPLETED，不调用模型、不写回记忆。`goal_event_dispatch` / `goal_trigger_decision` / `reminder_delivery`
  Handler 遇到 `forget_content_redacted` 直接完成。
- 无关 Job 不被取消，payload 保持不变。

### 9.1 发现规则（V62.5：精确关联，禁用 LIKE / 子串包含）

- **有界分批**：按 `id` keyset 每次读 500 行（`SELECT id, job_type, payload, trace_id, operation_id, created_at`），
  不把整表 Outbox 一次性载入内存；`job_type` 属于 `forget_*` / `retention_cleanup` 的内部 Saga Job 直接跳过。
- **结构化提取**：`outbox_payload_contract.job_reference_ids(job_type, payload)` 按 job_type 的真实 Payload Schema
  把引用拆成 event / turn / memory / task / child / thread / trace / operation 八类，只做精确集合交集。
  禁止 `CAST(payload AS Text) LIKE '%id%'` 与 `operation_id.contains()`：子串碰撞与 Thread/父 Task 过度关联一律不成立。
- **强关联（不受 cutoff 约束，命中即清理）**：
  `event_id` / `trigger_event_id` / `assistant_event_id` / `request_event_id` / `message_event_id` / `source_event_ids`
  与目标 Event 相交；`turn_id` / `source_turn_record_id` / `source_turn_id` 与目标 Turn 相交；
  `memory_id` / `old_memory_id` / `resolved_memory_id` 与目标 Memory 相交；
  `run_id` / `step_id` / `action_id` / `evidence_id` / `artifact_id` / `checkpoint_id` / `approval_id` /
  `conflict_case_id` / `case_id` / `tool_operation_id` 与目标子记录相交；`trace_id`（列或 payload 字段）与目标 trace 相交。
  明确引用旧 Event/Turn/Memory/子记录的派生 Job 即使在 cutoff 之后创建，仍然必须清理。
- **弱关联（必须同时满足 cutoff）**：仅引用 `thread_id` 的 Job 只在 thread 选择器且 `created_at <= cutoff` 时清理；
  仅引用父 `task_id` 的 Job 只在整 Task 命中且 cutoff 内时清理；`time_range` 选择器按 `created_at` 落在窗口内；
  `all_user_data` 覆盖 cutoff 内全部用户数据。cutoff 之后独立创建、只引用 Thread/父 Task 的新 Job 一律保留。
- **Task 父子**：`task_id` 永不作为强关联；部分命中（partial）只能靠子记录 ID 命中，
  因此范围外的新 Run/Action Job 不会因为引用了父 Task ID 被误清理。
- **operation_id**：`operation_id_tokens()` 按冒号拆成业务键 token，剔除业务前缀（`memory_extraction`、
  `agent_task_run`、`retrieval_refresh`、`core`、`memory_*` 等）与版本/批次 token（`v3`、`b0`），
  其余 token 与目标 ID 集合做**整段精确相等**交集。`<turn_id>EXTRA` 这类前缀相同但实际不同的
  token 不会命中；绝不用整串 `contains()` 或子串包含代替来源判断。
- **语义分级**：Event / Turn / Memory / 子记录 / trace 命中为强关联；`thread_id` 与父 `task_id` 只在
  cutoff + 选择器范围内作为弱关联。
- **不可解析 Job**：出现未登记语义的 `*_id` 键时标记 unparseable；已命中者仍执行 Scrub，
  并在 Verify 中以 `outbox_jobs.unparseable_refs` 显式记录（不静默丢弃，也不误判为失败）。

### 9.2 共享执行授权（V62.5：Forget COMMIT × Worker 外部调用的确定先后）

- 锁：沿用 `forget/concurrency.py` 的全局命名空间与 key（`FORGET_LOCK_NAMESPACE` / `FORGET_LOCK_KEY`）。
  Worker 侧在独立连接上取 session-level `pg_advisory_lock_shared`，Phase A 仍取 transaction-level
  `pg_advisory_xact_lock`（排他）；两者同属一个 advisory lock 空间，必然互斥。命名空间、锁顺序、
  MemoryWrite 共享锁均未改变。
- 覆盖范围：授权覆盖「重新读库 → 检查 Shield/Tombstone → LLM 调用 → 结果持久化提交」整段，直到 Handler
  返回才 unlock；不把 ORM 事务挂在网络调用期间（锁在独立连接上，ORM 事务各自短提交）。
- 拿到授权后必须重新读 `outbox_jobs`：校验存在性、终态、`claim_token` / `locked_by`、`lease_expires_at`、
  最新 payload 与 `forget_content_redacted`；任何一项不满足即终止，绝不继续使用领取时的旧 payload 副本。
- 会话归属（`session_is_ours`）：守卫/claim 校验打开的 Session 若由本模块新建（会话与其绑定连接
  都无外部事务）必须 `close()`，否则会把打开的事务连同连接留在池里，阻塞后续用例或 Worker 的
  `TRUNCATE`；调用方（单元测试共享会话）已有外层事务时绝不 close。
- 两种时序：Worker 先取共享授权 → Forget 在 Phase A 排他锁上等待，Purge 必定覆盖该次执行产生的记忆；
  Forget 先取排他锁并 COMMIT → Worker 获得授权后重新读到 Shield/Tombstone 或已脱敏 Job，直接终止，
  不调用 LLM、不写 Memory。
- 释放：成功 / 失败 / 异常 / 超时全部走 `finally` 显式 `pg_advisory_unlock_shared`；SQLite 为 no-op（仅逻辑测试），
  并发正确性只以 PostgreSQL 双连接真实并发用例为准。

### 9.3 Job 来源可见性守卫（V62.6）

`worker/job_source_guard.py::guard_job_sources_visible()` 是外部调用前的统一入口，
顺序固定：**共享执行授权 → 严格重读 OutboxJob 并校验 claim → 解析类型化来源 →
检查 active Shield / Tombstone → 放行**。`forget_content_redacted` 只在 Purge 时写入，
不能作为唯一判据，因此守卫直接查 Shield/Tombstone。

| Job 类型 | 来源解析 |
|---|---|
| `goal_event_dispatch` | `event_id` / `thread_id` / payload 内 Event |
| `goal_trigger_decision` | `trigger_event_id` / `task_id`（agent_task）/ `trigger_event_payload` 内 Event/Turn |
| `reminder_delivery` | `task_id`（`tasks` 提醒表，不是 agent_tasks）/ `source_event_id` / `thread_id` |
| `segment_sealing` | `compaction_input_id` → `CompactionInput.event_manifest` / `turn_manifest` |
| `epoch_checkpoint` | `epoch_compaction_input_id` → `EpochCompactionInput.source_segment_ids` → `SegmentSummary.source_event_ids` |
| `memory_conflict_question/reply` | `conflict_case_id` → `old_memory_id` / `resolved_memory_id` / proposal 来源 Event/Turn |
| `memory_vector_refresh` / `core_memory_refresh` / `memory_graph_refresh` / `memory_markdown_project` | `memory_id` |
| `retrieval_index_refresh` | `source_type` + `source_id`（`memory_record` / `segment_summary` / `epoch_checkpoint` …） |
| `agent_task_run` | `task_id` → thread / `source_event_id` |
| `tool_operation` | `tool_operation_id` → `turn_record_id` / `turn_id` / `thread_id` |
| `retrieval_index_rebuild` / `improvement_discovery` | 无单一来源：只做 claim fencing，逐条/逐证据过滤 |
| `forget_*` / `retention_cleanup` / `knowledge_maintenance` / `memory_conflict_cleanup` | 无用户正文，跳过来源检查 |

- 来源无法解析（如 `compaction_input` 缺失、未知 `source_type`、payload 无来源 ID）→ **fail-closed**：
  终止并写 `forget_source_blocked:<reason>`，不读正文、不调模型、不产生派生内容。
- 检查使用的目标类型限于 `ForgetVisibilityService` 支持元数据重载的
  `event` / `turn_record` / `memory_record` / `segment_summary` / `epoch_checkpoint`；
  Segment/Epoch 的屏蔽通过其 Summary/Checkpoint 与 Thread 选择器传递。
- 新 Job / 新 Event：Shield 的 cutoff 只覆盖旧数据，`is_shielded(target_time=…)` 对新数据不命中。

### 9.4 执行授权覆盖矩阵（V62.6）

`@with_execution_authorization` 覆盖「重读 Job → 来源守卫 → 内容读取 → 外部调用 → 结果提交」。

| Handler | 授权 | 来源守卫 | 嵌套 Forget 交接 |
|---|---|---|---|
| `handle_memory_extraction` | ✅ | ✅（A3 前，拦截时收敛 IngestionRun） | — |
| `handle_goal_event_dispatch` | ✅ | ✅ | — |
| `handle_goal_trigger_decision` | ✅ | ✅ | — |
| `handle_reminder_delivery` | ✅ | ✅ | Turn 内工具不嵌套 Forget |
| `handle_memory_conflict_question` | ✅ | ✅ | — |
| `handle_memory_conflict_reply` | ✅ | ✅ | ✅ 提交后 `resume_execution_authorization()` |
| `handle_agent_task_run` | ✅ | ✅ | ✅ 运行结束后 resume |
| `handle_tool_operation` | ✅ | ✅ | — |
| `handle_segment_sealing` | ✅ | ✅ | — |
| `handle_epoch_checkpoint` | ✅ | ✅ | — |
| `handle_epoch_rollover` | ✅ | ✅（thread 级） | — |
| `handle_memory_maintenance` | ✅ | ✅（快照驱动，允许空来源） | — |
| `handle_memory_vector_refresh` | ✅ | ✅ | — |
| `handle_core_memory_refresh` | ✅ | ✅ | — |
| `handle_memory_graph_refresh` | ✅ | ✅ | — |
| `handle_memory_markdown_project` | ✅ | ✅ | — |
| `handle_retrieval_index_refresh` | ✅ | ✅ | — |
| `handle_retrieval_index_rebuild` | ✅ | claim-only + 逐条可见性过滤 | — |
| `handle_improvement_discovery` | ✅ | claim-only + EvidenceCollector 过滤 | — |

**嵌套 Forget 的显式交接**：`execute_phase_a_shield()` 在取排他锁之前调用
`release_execution_authorization()`（同线程先持共享锁再排队等排他锁会永久自锁）；
Phase A 提交后由调用方 `resume_execution_authorization()` 重新获取（带 `lock_timeout`，
拿不到就保持未授权，绝不阻塞在自身事务上）。ConflictReply / Agent Task / Forget Tool
三条路径都经过该交接，`forget_old` 的原子性不变（仍在同一事务内取排他锁并提交）。
## 10. 范围边界与发现（V62.4）

- Turn→子 Event：显式 turn_ids 与间接 Turn 均按 `Event.created_at <= cutoff`；间接 Turn 在 time_range 下还须逐个 Event 落在时间窗口。`raw_event_ids` 只含实际命中原始 Event；派生 Summary/Memory 仍按 Provenance 清理。
- Task Runtime：`ContentScope` 独立维护命中的 AgentTask 与六类子记录 ID 集合；每条子记录按自身 `created_at` + cutoff/time_range 判断。父 Task 命中只清父正文，子记录命中只清子记录；未命中父任务仅脱敏 `task_state/task_brief` 引用，引用变化时运行态任务才转 `cancelled`。
- Outbox Job：发现按 §9.1 的强/弱关联分级；强关联不受 cutoff 约束，弱关联必须落在 cutoff 内。
  `time_range` 用 Job 自身 `created_at` 判窗口，`thread` / `all_user_data` 用 cutoff，
  `task` 只在整 Task 命中时才允许父 `task_id` 参与弱关联。
- 未知 JSON：`unknown_reference_details()` 先按本次范围确定候选（受影响集合 + 「目标 ID 在引用数组文本中出现」+ all_user_data 按 cutoff），再检查数组结构；对象/嵌套数组/数字/布尔等元素 fail-closed。无关 Thread 且不含目标 ID 的异常数组不阻断本次 Forget。

## 11. Verify 判定

- 逐表重新查询残留（不信 rowcount）。
- JSON 数组用成员查询（PG `jsonb_array_elements_text`；SQLite `json_each`），禁止 LIKE。
- Outbox：`payload_has_content()` 与 Scrub 使用同一递归判定；引用无法完整解析的 Job 记入
  `warnings`（`outbox_jobs.unparseable_refs`），属于「无法证明完整性」的显式记录，不阻塞终态。
- 对象：pending/failed 动作必须为 0，且对象不存在。
- 任一残留 → `failed_retryable`，Shield 保持 active。
- 全部通过 → 宽选择器仍以 `verified_with_coarse_purge` 结束，但该状态现在有逐表证明，
  不再是“粗粒度跳过”。
- PostgreSQL 实测：`tests/integration/pg/test_pg_forget_scope_integrity.py` 覆盖 cutoff
  新数据保留/派生清理、Task 子记录 time_range、Conflict/Recall/Retrieval/Outbox、
  未知 JSON fail-closed、真实 UnifiedRetriever 前后召回、跨表字段残留注入；
  SQLite 另有 132 字段逐项注入。


## V62.6.1 Forget 来源闭包与跨线程授权（2026-11-06）

- Memory 可见性现在沿 `ContentProvenanceRef(memory_record → event)` 检查全部真实 Event/Turn 元数据；任一来源被 Shield/Tombstone 屏蔽即关闭。`filter_memory_ids`、Worker、Core/Graph/Vector/Markdown、单条索引与全量重建共用该入口。
- 用户确认的规则 1：无 Event 来源仅允许持久化 `manual_memory_api + user_required + create` 提案证明为独立人工创建的记忆；未知来源、悬空引用、非法数组、查询异常全部 fail-closed。Memory-only 的来源历史隔离不会反射扩大到共享 Event 的其他 Memory。
- Maintenance 在 Seed/Neighbor 筛选、冻结前、历史 Action 执行前复查。被屏蔽候选只生成不含正文的 `skipped_stale / forget_source_blocked` 终态 Action（负序号保留给可见性跳过），纳入 Batch/Run 计数并推进实际扫描游标；原 planner 的非负序号、版本检查、hash、claim fencing 不变。
- 授权连接严格归创建线程：父线程释放自己的连接，线程池子线程新建授权连接、重读 claim/来源并执行工具，父线程返回前重取共享授权。`_ToolGate` 仅同步取消/启动状态，不携带 Connection，不复制 Context。恢复失败停止任务；Runtime 每轮和 Broker 派发前再次检查授权与来源。
- 超时与 Phase A 的开始由同一 gate 锁串行决定：尚未开始时撤销 Forget 启动许可；已经开始时等待真实提交/回滚后返回确定结果，避免“报告失败后后台成功”。该路径可超过通用工具等待时长，不提供强杀数据库事务的硬截止承诺。`forget_old` 仍由同一个业务 Session 原子提交。
- AgentTask/Reminder 使用自身 `created_at`；多来源同 Thread 使用最早真实时间。Turn 同时检查子 Event。Goal 的领域事件 ID 不是聊天 Event ID，按真实 Task/原始 Job/Request 追溯。
- Improvement Evidence 的 Task/Action/Job 使用同一引用契约和来源解析器；来源未知时不进入 LLM。Epoch rollover 遍历 active Epoch、Segment、CI manifests、Summary 来源，并逐项过滤 WorkingState；无来源证明的非空状态拒绝生成快照。新的语义项与 objective 记录 Turn 来源，复用现有 Provenance 表，无 Schema 变更。
- 测试、调用时序、具体函数清单与验收限制见 [V62.6.1 验收报告](../archive/audit/v6261_acceptance.md)。旧版本补记是当时实现记录，以本节为准。

验收结果：默认全量 1716 passed / 118 skipped；PG 全目录 105 passed / 13 skipped（均为既有 live Embedding 用例）；Ruff、basedpyright、前端构建、Alembic upgrade/check 通过。Merge 与维护复制继承真实 Event 来源；来源被遗忘后新派生记录即时关闭。


## ToolOperation 与 WorkingState 的事务顺序

Purge 的宽层事务按 ToolOperation ID 顺序锁定并清理操作行，再清理 WorkingState 和其他来源行。持久化工具也先锁操作行，已知终态、终态 Event 和三个工具状态字段在同一事务提交。取消尚未执行的操作复用同一投影。未知结果移除运行中标记，未提交副作用保留到结果可确认。

`_notify` 在提交后唤醒等待者并广播。Agent 等待结束后只清理自身运行标记与已确定的待提交条目，直接执行的工具由 Agent 写入 verified 状态。WorkingState 的读改写先锁行，清理已移除的标记是空操作。Agent 的 WorkingState 写入与 Worker 的终态投影复查 Forget 来源可见性，过期等待结果不会补回被清理的内容。

使用 `AIIVE_PG_TESTS=1` 运行 `tests/integration/pg/test_pg_forget_tool_working_state.py`。测试通过 `pg_blocking_pids` 确认 Purge 已在等待另一个事务持有的操作行，在这个时点放行工具写入，随后验证两个事务均能提交、提交后的三个工作状态字段以及清理后迟到的通知与 Graph 收尾。
