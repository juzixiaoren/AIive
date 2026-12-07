# AIive 提示词/工具同步与 Worker 确定性拒绝循环审查报告

| 项 | 内容 |
| --- | --- |
| 日期 | 2026-12-07 |
| 依据 | 对本地 `backend/aiive`、`docs`、`tests` 的只读审查；线上时序、次数与状态由用户提供 |
| 范围 | 主 Agent / Worker 常驻提示词、Skill 说明、Worker 控制调用、工作区申请、Run 续作、发布意图与发布拦截 |
| 代码基线 | 当前工作区 `6fecddf`，该提交已通过 PR #4 合并为 `main` 的 `c439d64` |
| 状态 | 只读审查；未连接生产、未读取生产日志、未修改业务代码 |
| 特殊约束 | 线上根因审查按用户要求**忽略部署配置问题**；Compose 漏配、专用 Git Checkout 未挂载、Publisher 地址/共享密钥未加载、bwrap 命名空间失败等只作为触发条件列出，不作为根因 |

本文中路径均相对项目根目录，行号为审查当日的位置，后续可能漂移。线上事实为审查输入，未在本地复现；代码结论均已逐段复核。

## 1. 摘要

1. **提示词主干已同步，但没有完全同步。** `d1e4deb`、`a391c11`、`c8d74d4` 已把主 Agent 委派参数、Worker 原生工具调用、容量/子任务等主干语义写进提示词；但 `document_processing` Skill 仍保留退役的 `delegate_task.attachment_ids`、预算语义和错误字段路径，`worker_system` 对附件工具、验收契约和部分控制调用的说明也落后于当前注册表。
2. **线上循环的根因不在配置，而在“确定性拒绝被当成普通一轮工具结果”。** `task_request_workspace` 返回 `workspace_root_outside_task_scope` 后，Runtime 既没有给出不可重试的 `instruction`，又把它计入 `accepted`，清零纠错计数；控制调用不生成 `AgentAction`，绕过已有的确定性失败去重；单 Run 8 轮上限只是换 Run 续作；用量统计明确不做上限。于是同一零副作用拒绝被反复回灌模型，直到人工取消。
3. **提示词/工具同步缺口放大了这次循环。** `worker_system.md` 与 `protected_source_delivery/SKILL.md` 把“首次访问源码路径即准备隔离候选”“直接用写工具修改”放在前面，而 `edit_file/write_file/apply_patch` 是常驻能力。这与代码里“必须先有受保护工作区回执”的条件式初始化不一致，促成线上观察到的“先写、后补计划和申请工作区”。
4. **发布阶段三层拦截本身是 fail-closed 设计，不是根因。** 它们解释了“无源码改动、无候选验证、无 PR”，但任务从未建立受保护工作区，根本没有进入这些阶段。恢复部署配置只能消除第一次拒绝的触发条件，不能修复循环。

## 2. 提示词与工具同步审查

### 2.1 已同步的部分

| 项 | 证据 |
| --- | --- |
| 主 Agent 委派参数精简 | `backend/aiive/prompts/agent/stable_contract.md:7` 已移除 `budgets`、`handoff_context`、`verification_contract`、`skill_ids`、`attachment_ids` 等旧要求；`docs/reviews/2026-12-05-agent-review.md:278-287` 明确要求同步精简该行 |
| 模型可见 `delegate_task` Schema | `backend/aiive/task_runtime/tools.py:391-415` 只剩 `goal / constraints / acceptance_criteria / read_only / publish_pr / promote / rollback / target_node_id / capability_gap_task_id` |
| 终态审查去掉预算 | `backend/aiive/prompts/agent/task_terminal_review.md:1` 已从“状态、预算和用量”改为“状态和用量” |
| Worker 旧协议清除 | 当前 `backend/aiive/prompts/task_runtime/worker_system.md` 已无 `propose_*`、`progress_draft`、`action_batch_limit`、`conversation_origin` |
| Worker 子任务/容量说明 | `a391c11` 把 `worker_system` 升到 `4.1.0` 并加入 runtime、temporal、文件工具、子任务段落；`c8d74d4` 又把“其余控制调用也单独发出”修正为“可与互不依赖的工具调用同批” |
| 主 Agent/终态提示词的工具名 | `stable_contract.md`、`task_terminal_review.md` 中 `get_task_status`、`details_page.next_cursor`、`capability_gap_task_id`、`repair_source_task_id`、`notify_user`、`[[EVENT_DECISION: defer/no_action]]` 等仍可在 `task_runtime/tools.py` 与 `runtime/turn_events.py` 找到 |
| 报告/上下文模板 | `backend/aiive/prompts/task_runtime/task_report.md:1-7` 与 `task_context.md:1` 为通用模板，无旧工具名；报告“系统附加终止说明”与 `backend/aiive/task_runtime/runtime.py:1097-1115` 的行为基本一致 |

### 2.2 未同步 / 缺口清单

| 级别 | 位置 | 问题 | 当前实现 |
| --- | --- | --- | --- |
| 高 | `backend/aiive/skills/builtin/document_processing/SKILL.md:4` | 仍写 `delegate_task.attachment_ids 表示须逐项处理的附件` | 该参数已移出模型可见 Schema；来源附件由 Runtime 自动继承，见 `docs/reviews/2026-12-05-agent-review.md:278-285`、`task_runtime/tools.py:388-390` |
| 高 | `document_processing/SKILL.md:4` | 写 `task.state.attachment_processing` | 当前是 Task Context 顶层 `attachment_processing` / `required_attachment_ids`，见 `backend/aiive/task_runtime/context_engine.py:105-106` |
| 高 | `document_processing/SKILL.md:10` | “预算不足返回 partial” | 任务预算体系已删除；`usage` 只作统计，见 `docs/reviews/2026-12-05-agent-review.md:186-204`、`docs/CODE_MAP.md:8` |
| 中 | `document_processing/SKILL.md:11` | “通过现有 TaskReport/Artifact 输出完整结果” | `TaskReport` 是内部 schema，不是模型工具；当前交付走 `task_finish` 的 `verification_claims` 与证据/产物 ID |
| 中 | `backend/aiive/prompts/task_runtime/worker_system.md:5,7` 与 `backend/aiive/task_runtime/runtime.py:421` | 把 `list_thread_attachments` / `read_attachment` 写成可直接按本轮 Schema 使用 | 二者不在 `backend/aiive/task_runtime/tool_injection.py:18-22` 的 13 个常驻能力中；需先 `task_search_capabilities` / `task_describe_capability` 加载定义 |
| 中 | `worker_system.md:15` | 未说明 `verification_claims` 每条必须带与 `verification_contract` 一致的 `criterion_id` | `backend/aiive/task_runtime/schemas.py:192-197` 要求该字段；`backend/aiive/task_runtime/verification.py:238-248` 会拒绝 `unknown_criterion:*` 或空 rationale |
| 中/低 | `worker_system.md:5-15` | 17 个控制调用只提到 14 个，缺 `task_unload_skill`、`task_read_history`、`task_list_subagents` | 控制调用清单见 `backend/aiive/task_runtime/control_tools.py:108-126`；`task_list_subagents` 在 `a391c11` 新增，但同提交只补了 `spawn_subagent` / `task_get_subagent` |
| 中/低 | `worker_system.md` | 未说明续作报告、经验召回、附件进度等取证路径 | `read_continuation_report`、`read_experience_episode` 是常驻能力；`record_attachment_progress` 仅在 `document_processing` Skill 中出现 |
| 低 | `backend/aiive/prompts/task_runtime/evidence_summary.md:1-3`、`backend/aiive/prompts/manifest.toml:85-89` | 孤儿模板：已登记但全仓无 `render` 调用 | 实际证据压缩走 `backend/aiive/task_runtime/evidence.py` 与 `compaction.py` |
| 低 | `backend/aiive/prompts/README.md:10` 与提交历史 | 语义变更未同步提升版本号 | `d1e4deb` 改了三份常驻模板正文但未动 `manifest.toml`；`c8d74d4` 改了 `worker_system.md` 正文也未提升版本；仅 `a391c11` 把 `worker_system` 从 `4.0.0` 升到 `4.1.0` |
| 低 | `backend/aiive/prompts/agent/stable_contract.md:9` | `bound_tools` 未明确“只有 `transform_*` 可在本轮绑定” | `backend/aiive/runtime/agent_graph.py:531-551` 只绑定 JSON 转换能力；其他发现结果应走 `delegate_task`。工具描述已限定，提示词可补边界 |
| 低 | `stable_contract.md:5` | 未说明主 Agent `web_search` 是 `QuickWebSearchTool`、每次最多 3 条来源 | 限额写在 `backend/aiive/task_runtime/tools.py:461-465` 的函数定义中；按 `prompts/README.md:18` 属于可接受的“限额由定义提供” |

### 2.3 目录与测试约束

- `backend/aiive/prompts/README.md:9-10` 要求模板变量用 `${variable_name}`，语义变更同步提升 `version`。
- `backend/aiive/prompts/README.md:18` 规定常驻模板只写影响任务选择或验收的约定；工具参数和限额由函数定义提供。因此“未列全所有工具”不必然是缺陷，但影响权限边界、验收取证和确定性失败处理的内容应补齐。
- `tests/unit/backend/test_prompt_registry.py:33-76` 只校验目录加载、15 个 prompt ID、变量契约和 `$` 占位符；其中 `len(registry.prompt_ids) == 15` 是用户所有的契约断言。删除 `evidence_summary` 或新增 prompt 不能只改文件，必须同步处理计数断言。
- `tests/unit/backend/test_worker_harness_phases.py:350-355` 只断言 `worker_system` 的两句话，没有“提示词/Skill 正文 ↔ 工具/控制调用注册表”的一致性守卫。这是上述退役参数、孤儿模板和缺失说明长期未被自动发现的原因。

## 3. 线上问题根因（忽略配置问题）

### 3.1 线上事实输入

以下由用户提供，本次只读审查未连接生产核验：

- 任务约跑 8 分钟，于 19:05:13 进入 `cancelled`；无源码改动、无候选验证、无 PR。
- 19:01:52 尝试写 `/app/backend/aiive/web/http_request.py`，被源码保护规则拒绝。
- 19:02:02 尝试创建 SelfDev 计划，因没有受保护的 Git 工作区再次被拒。
- 随后 34 次 `task_request_workspace` 均返回 `workspace_root_outside_task_scope`。
- 这些申请不计入普通 Action，面板 60 次 Action 低估了循环；取消时累计 82 次模型调用、608 万输入 token。

### 3.2 审查边界：配置只列为触发条件，不列为根因

用户明确要求“忽视配置问题”。因此以下不进入根因判定：

- 新版 Compose 启动只用了基础配置；
- 专用 Git Checkout 未挂进容器、`/app` 无 `.git`；
- Publisher 地址和共享密钥未加载；
- bwrap 已安装但容器内无法创建命名空间。

这些条件可以解释“第一次 `task_request_workspace` 为什么被拒”，但不能解释“为什么同一拒绝重复 34 次、82 次模型调用、直到人工取消”。后者由下列代码/提示词路径决定。

### 3.3 因果链

#### A1 确定性拒绝被回灌成普通 Tool 结果，没有不可恢复语义

`backend/aiive/task_runtime/workspace.py:215-268` 的 `validate_requests` 在授权失败时抛 `ValueError("workspace_root_outside_task_scope")`。`backend/aiive/task_runtime/runtime.py:694-700` 捕获后只生成：

```json
{"ok": false, "error": "..."}
```

该 payload 没有 `error_type`、没有 `retryable: false`、没有 `instruction`，且 `_control_call` 无条件返回 `None`。而 `worker_system.md:3` 要求模型“按其中的 instruction 修正”、`:15` 只说“被拒绝的调用会在结果中说明原因；可重试失败按 retry_after 或环境变化处理”。模型拿到的是一串逐字相同的裸错误，无法区分“环境暂时不满足”与“策略确定性拒绝”。

#### A2 失败的控制调用仍计入 `accepted`，清零纠错计数

`runtime.py:523-539` 对控制调用只判断 `_control_call` 是否返回终态 `outcome`；由于控制失败也返回 `None`，第 538 行仍执行 `accepted += 1`。随后 `runtime.py:569-579` 只要 `accepted > 0` 就把 `correction_failures` 清零并删除 `validation_failures/validation_feedback`。

唯一的确定性校验终止在 `runtime.py:586-587`：要求 `accepted == 0` 且 `correction_failures` 超过 `tool_argument_max_retries` 才调用 `_validation_failed`。因此 34 次失败申请每次都把计数器归零，这条终止条件永远不可达。

#### A3 控制调用绕过已有的确定性失败去重

`runtime.py:751-774` 的 `previous_failure` → `action_replay_blocked` / `duplicate_action_in_batch`，配合 `backend/aiive/task_runtime/action_failures.py:149-151,174-175` 的 `_action_key` / `_known_deterministic`，本可拦截 `scope_` / `protected_` / `invalid_` 等确定性失败。但它们全部基于 `AgentAction`。

`backend/aiive/task_runtime/control_tools.py:1` 明确控制调用“由 Runtime 直接处理，不生成 AgentAction”；`runtime.py:523-539` 的控制分支也没有 `create_action`，只有 `:558` 的普通能力调用才走 `_plan_action`。因此 `task_request_workspace` 恰好落在防重放机制的盲区。

#### A4 单 Run 8 轮上限是“换 Run 续作”，不是任务终止

`runtime.py:74-75` 定义 `MAX_RUN_WORK_CYCLES = 8`；`runtime.py:203-204` 到上限后只是退出当前图。`runtime.py:291` 把图 `recursion_limit` 设为 `2**31 - 1`；`runtime.py:295-308` 随后无条件 `finish_run(continued=True)` → `transition_task(QUEUED)` → `checkpoint("run_work_cycle_limit")` → `enqueue_run(trigger="continue")`，注释明确“对话原样延续”。

真正让任务停下的内部条件只剩 `cancelled()` / `source_lost()`，且都在 cycle 边界检查（`runtime.py:182-196,205-208,244-247`）。这解释了 82 次模型调用约为 10 个 Run × 8 轮，以及为什么 19:05:13 的取消才生效。`tests/unit/backend/test_persistent_task_runtime.py:1216-1228` 还把“8 轮后换 Run、`model_calls` 累加到 10”固化为预期行为。

#### A5 用量只统计，不做上限或暂停

`backend/aiive/task_runtime/usage.py:1-18` 的模块说明即“只累计事实，不做任何上限判定或暂停”。`runtime.py:239`、`agent_executor.py:128,156` 只累计 `model_calls` / tokens；`docs/CODE_MAP.md:8` 也明确任务已没有预算体系。没有任务级 token、模型调用数、墙钟、连续无进展 Run 的上限。`backend/aiive/task_runtime/repository.py:856` 只剩历史 `budget_pause` 字段清理，不是限制。

#### A6 面板 Action 数系统性低估控制循环

`backend/aiive/task_runtime/repository.py:663-666` 只在 `create_action` 时增加 `usage.actions`；`repository.py:892` 的 `action_count` 直接取该值。控制调用不创建 Action，所以 34 次工作区申请不会进入 `action_count`。`backend/aiive/task_runtime/work_read_model.py:297-312` 还只投影最近 32 个 Action，进一步说明面板不是完整循环计数。用户观察到的“60 次 Action 低估实际循环”与代码语义一致。

#### A7 提示词与常驻写工具促成“先写、后补工作区”

- `worker_system.md:9` 写“访问 AIive 时首次使用已发现的规范源码绝对路径，系统会初始化任务候选”，暗示首次访问即自动备好候选；实际候选由 `workspace.py:277-316` / `:386-429` 条件式建立，且受 `:220-231` 的 `resolve_roots` / `git_repository` 约束。
- `worker_system.md:11` 把“用文件工具查找和读写源码，用 Shell 执行 Git、测试和构建”列为常规动作；`:5` 又说常驻核心工具已绑定。
- `backend/aiive/task_runtime/tool_injection.py:18-22` 确实常驻注入 `edit_file / write_file / apply_patch`。
- `backend/aiive/skills/builtin/protected_source_delivery/SKILL.md:3` 第一句动作即“用 read_file、edit_file、write_file 或 apply_patch 修改隔离副本”，并把 PR/部署放在 `:7` 后段。
- `backend/aiive/skills/catalog.py:93-100` 给该 Skill 直接登记写工具与发布工具。

这与线上时序吻合：先写 `/app/.../http_request.py` 撞 `protected_source_requires_candidate_tools`（`backend/aiive/control/capability_broker.py:362-396`），再创建 SelfDev 计划撞 `protected_source_workspace_required`（`capability_broker.py:229-239`），最后才反复申请工作区。也就是说提示词/工具注入把“先确认受保护候选回执，再改源码”的顺序写反了。

### 3.4 配置只触发首次拒绝，代码放大损害

`workspace.py:386-429` 的 `register_request` 在 `:415` 调用 `validate_requests` 后才在 `:427` 写回 `task.task_brief`。`workspace_root_outside_task_scope` 在 `:267-268` 抛出，因此 34 次调用都没有改变任务环境指纹：同样的入参、同样的策略、同样的错误。

部署配置问题只决定“第一次为什么被拒”。A1（无 instruction）、A2（清零纠错计数）、A3（绕过去重）、A4（换 Run 无限续作）、A5（无上限）、A6（观测低估）、A7（提示词诱导重试）共同决定“被拒 34 次、82 次模型调用、608 万 token、8 分钟直到取消”。恢复部署配置不能替代这些代码修复。

### 3.5 为什么没有源码改动、候选验证或 PR

写源码先在 `capability_broker.py:362-396` 被 `protected_source_requires_candidate_tools` 拒绝；受保护工作区申请又全部失败。因此：

- 没有成功的 `run_selfdev_repair` Action，`runtime.py:1343-1349` 不会写入 `workspace_delivery`；
- `backend/aiive/task_runtime/verification.py:153-186` 的 `verified_delivery` 恒为 False；
- `capability_broker.py:397-421` 的发布层 `_lifecycle_block` 会返回 `candidate_requires_passing_isolated_evaluation` / `publication_requires_current_verified_workspace_hash`；
- `verification.py:189-212` 的验收复核还会要求 `protected_workspace_required` / `workspace_publication_missing:*`。

这三层拦截彼此独立、fail-closed，解释了“无候选验证/无 PR”，但本身不是根因，不建议为了这次循环改动它们。

### 3.6 发布意图不是运行时可补写的状态

创建任务时，`backend/aiive/task_runtime/tools.py:79-85` 会在 `delegate_task` 传入 `publish_pr/promote/rollback` 时把标志写入 `initial_input`；`backend/aiive/task_runtime/router.py:31-48` 的 `enqueue_selfdev_task` 也会在建任务时写入。运行时没有控制调用可以补写或确认这些标志。

因此用户观察到的“任务记录没有保留 Git 发布意图”，在当前架构下更准确地说是：**发布意图只能在建任务时一次性写入；若创建时未带该标志，运行时没有补写入口**。而 `capability_broker.py:401-414` 又要求 `initial_input.promote_requested` / `publish_pr_requested` 与已验证 `workspace_delivery` 同时成立。这是发布流程的状态模型缺口，不是发布拦截本身出错。

## 4. 建议修复顺序（只列方案，本轮不实施）

### 4.1 先止血：让确定性拒绝能停下

1. `runtime.py:694-700`：为控制调用的 `ValueError` 确定性拒绝补 `error_type: deterministic_control_rejected`、`retryable: false` 与明确 `instruction`；至少覆盖 `workspace_root_outside_task_scope`、`protected_source_*`、`execution_resource_missing`。
2. `runtime.py:535-538` 与 `:569-579`：区分 `accepted_ok` 与 `accepted_any`。控制调用 `ok=false` 时不得增加 `accepted`、不得清零 `correction_failures`；可单独累计 `usage.control_rejections`。
3. 扩展 `runtime.py:751` 的 `previous_failure` 或新增控制调用专用去重：以 `(control_name, args, error)` 为 key，让 `action_failures.py` 的确定性失败能力覆盖控制调用。
4. `runtime.py:295-308`：换 Run 前判断本 Run 是否有成功 Action / 新 evidence / 状态变化；连续 N 个无进展 Run 改为 `_finish_report(partial, stop_reason="no_progress")`，不再无条件 `enqueue_run`。
5. 在 `prepare` 增加任务级无进展/模型调用/墙钟/token 上限；`usage.py` 的“只统计不限制”职责需要明确补上终止判定，而不是恢复旧预算体系。
6. 给控制调用增加 `usage.control_calls` 与连续拒绝计数，供面板和终止条件使用；`action_count` 可保持原语义，但不应再被当作完整循环指标。

### 4.2 再补同步：让提示词与工具链一致

1. 更新 `document_processing/SKILL.md`：删除 `delegate_task.attachment_ids` 与“预算不足”；把 `task.state.attachment_processing` 改为 Task Context 顶层字段；把交付改为 `task_finish` + `verification_claims` + 证据/产物 ID。
2. 更新 `worker_system.md:7` 与 `runtime.py:421`：附件工具需先 `task_search_capabilities` / `task_describe_capability` 加载定义。
3. 更新 `worker_system.md:15`：明确每条 `VerificationClaim` 必须带 `criterion_id` 且与 `verification_contract` 对应。
4. 补一段确定性失败规则：同一调用返回相同 `execution_resource_missing` / `*_outside_task_scope` / `protected_source_*` 时不得重试，应 `task_ask_user` 或 `task_finish(partial)` 并在 `unresolved` 写明阻塞。
5. 把 `worker_system.md:9,11` 与 `protected_source_delivery/SKILL.md:3` 改为“先确认受保护工作区回执，再改源码”；可选把 `edit_file/write_file/apply_patch` 从常驻改为按需发现。
6. 酌情补 `task_read_history`、`task_unload_skill`、`task_list_subagents`、`read_continuation_report`、`read_experience_episode` 的使用场景。
7. 处理 `evidence_summary` 孤儿模板：删除或重新接入；若删除，必须同步用户所有的 `test_prompt_registry.py` 15 条目录断言。
8. 按 `prompts/README.md:10` 补齐语义变更对应的 `manifest.toml` 版本；新增/删除 prompt 前先确认目录计数约束。

### 4.3 发布状态模型

提供最小的运行时发布意图持久化通道，例如 `task_set_release_intent` 控制调用写入 `initial_input`，或允许 `task_finish` 的 `verification_claims` 承载。保持 `capability_broker.py`、`verification.py`、`workspace_delivery.py` / `git_release.py` 的三层 fail-closed 拦截不变。

## 5. 测试覆盖与缺口

现有测试已覆盖：控制调用成功路径不创建 Action、普通参数校验错误可触发 `agent_validation_exhausted`、8 轮后换 Run 续作、`promote_slot` 的 `protected_source_workspace_required`、`publish_task_pr` 的 `workspace_publication_missing` 等。

缺口：

1. 控制调用 `ok=false` 时是否算 `accepted`、是否清零 `correction_failures`，没有负面用例。
2. `workspace_root_outside_task_scope` 连续出现时是否应终止，没有测试；全库未见该错误的断言。
3. 控制调用与 `action_failures.previous_failure` 的关系没有测试。
4. 无任务级 token / 模型调用 / 墙钟 / 无进展 Run 上限；现有测试反而把换 Run 续作当预期行为。
5. 提示词、Skill 正文与 `CONTROLS` / `WORKER_RESIDENT_CAPABILITIES` 的一致性没有守卫。
6. `_control_call` 异常分支的 payload 结构没有断言。
7. 取消只在 cycle 边界生效，没有“取消后本 Run 剩余轮次”覆盖。
8. 非 `enqueue_selfdev_task` 创建且未带发布标志的任务，运行时无法补写发布意图，没有测试覆盖。

建议新增的最小用例：`test_control_rejection_does_not_reset_correction_failures`、`test_repeated_deterministic_control_rejection_terminates_task`、`test_no_progress_runs_stop_enqueueing`、`test_task_level_loop_budget_stops_loop`，并补一条控制调用失败路径断言 `usage.control_calls` 增长且任务以 `partial`/`blocked_user` 收口。

## 6. 证据索引

| 主题 | 主要路径 |
| --- | --- |
| 提示词目录与规则 | `backend/aiive/prompts/README.md`、`manifest.toml`、`registry.py`、`agent/stable_contract.md`、`agent/task_terminal_review.md`、`task_runtime/worker_system.md`、`task_runtime/task_report.md`、`task_runtime/task_context.md`、`task_runtime/evidence_summary.md` |
| 主 Agent 工具面 | `backend/aiive/runtime/turn_tool_surface.py`、`backend/aiive/task_runtime/tools.py`、`backend/aiive/runtime/agent_graph.py` |
| Worker 控制与常驻工具 | `backend/aiive/task_runtime/control_tools.py`、`tool_injection.py`、`runtime.py` |
| 工作区与源码保护 | `backend/aiive/task_runtime/workspace.py`、`backend/aiive/control/capability_broker.py`、`backend/aiive/control/task_policy.py`、`backend/aiive/control/scope.py` |
| 用量、Action 与面板 | `backend/aiive/task_runtime/usage.py`、`repository.py`、`work_read_model.py`、`action_failures.py` |
| 发布意图与拦截 | `backend/aiive/task_runtime/router.py`、`backend/aiive/task_runtime/verification.py`、`backend/aiive/selfdev/workspace_delivery.py`、`backend/aiive/selfdev/git_release.py` |
| Skill 说明 | `backend/aiive/skills/builtin/document_processing/SKILL.md`、`backend/aiive/skills/builtin/protected_source_delivery/SKILL.md`、`backend/aiive/skills/catalog.py` |
| 测试 | `tests/unit/backend/test_prompt_registry.py`、`tests/unit/backend/test_worker_harness_phases.py`、`tests/unit/backend/test_persistent_task_runtime.py`、`tests/integration/backend/test_agent_contract_recovery.py` |

## 7. 结论

提示词主干已经随 Worker harness 重构更新，但 Skill 文档、附件/验收细节、孤儿模板和版本流程没有完全跟上；`worker_system` 与常驻写工具还把“先写后补工作区”的时序写反了。

按“忽略配置问题”的约束，线上 8 分钟空转的根因是：**Runtime 把一次零副作用的确定性权限拒绝实现为“无 instruction、计入 accepted、不生成 Action、绕过确定性失败去重、换 Run 无限续作、用量只统计不封顶”的普通一轮工具结果**；提示词和常驻写工具又诱导模型在环境未变化时反复申请同一工作区。部署配置只让第一次申请失败，代码决定它被放大成 34 次相同拒绝、82 次模型调用和 608 万输入 token。发布层三层拦截正确但未触发，不是根因。

本轮只新增本报告并登记文档索引，未修改业务代码、提示词或测试。
