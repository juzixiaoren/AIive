# 自主修复闭环

> 范围：从"明确的修复目标"到"候选版本通过测试与安全门"的完整闭环。
> 晋升后的进程切换、健康检查、观察窗与失败回滚仍由现有 Supervisor / ReleaseManager 负责。
> 不涉及 Model Router、Reranker、Temporal Graph。

## 当前 Worker 工作流

一般开发使用 `delegate_task(task_type="coding")`，并通过 `allowed_roots` 指定项目根。AIive 自身改动使用 `self_improvement` 或 `selfdev`。管理端 `POST /api/selfdev/repair` 返回 HTTP 202 和任务 ID。接受改进候选也会创建 Worker 任务并传入验收标准与证据。

Task Runtime 优先创建 Git worktree，缺少 Git 元数据时创建文件系统副本。Worker 在同一目录调用 `run_shell`、`read_file`、`edit_file`、`write_file` 和 `apply_patch`。任务目录内的这些调用无需人工审批。后台 Bash 会话通过 `shell_session` 查询、续读或取消。终态工作区默认保留七天，清理前将变更文件和删除清单归档为任务 Artifact。

SelfDev 保存创建工作区时的活跃版本信息。Worker 用当前代码和测试错误迭代，`run_selfdev_repair` 冻结工作区并验证非活跃槽位。定向测试和 SafetyGate 通过后才登记可晋升的候选指纹。发布和回滚仍使用现有发布流程。

- `AIIVE_SOURCE_ROOT` 指向真实源码目录。未设置时从启动目录查找项目标记。
- `AIIVE_SLOTS_ROOT` 指向 A/B 槽位目录。 `AIIVE_RUNTIME_DIR` 指向活跃指针和发布状态目录。
- Supervisor 启动新 Python 进程并核实加载路径和 Prompt 审计引用。外部托管使用 `python -m aiive.supervisor.standalone` 启动，晋升后由服务管理器重启。容器已使用该入口。
- `GET /api/selfdev/runtime` 与 `get_runtime_identity` 返回实际 Python 模块路径、Prompt 资源、审计引用和组装顺序。

以下章节记录旧版管理端 Planner、补丁操作列表和修复日志格式。

## 1. Worker 入口

Main Agent 将 AIive 自身代码改动委派为 `self_improvement`。`selfdev`、`lifecycle` 任务也自动
将活跃槽位根加入 Task Scope，并绑定 `create_selfdev_plan`、`apply_patch_to_inactive_slot`、
`run_selfdev_repair`、`promote_slot`、`get_promotion_status`、`rollback_slot` 的函数定义。
Main Agent 可用 `search_worker_capabilities` 检索这些能力和当前 Worker 的其他工具。

Worker 用工作区文件工具读取和修改源码，再通过 `run_selfdev_repair` 冻结工作区、执行定向
测试和 SafetyGate，并登记通过验证的候选。失败的测试报告作为工具结果和 Evidence 返回，
Worker 可在同一工作区修复后提交新快照。

服务端只允许 SelfDev Shell 执行可分类的同步只读探索。测试、构建、安装依赖、命令解释器、
桌面 Shell 和通过 Shell 访问内部 API 的验证绕行会被拦截。迁移前遗留的后台会话在候选验证
前收到取消请求。管理已发布的 MCP 走独立的 Capability Lifecycle 任务。
补丁写入和普通候选修复免审批。正式晋升和回滚继续使用原有审批。
部署需要初始化 A/B 槽位并准备活跃代码树。未部署时 Worker 可读取开发仓库，PatchExecutor 要求已初始化的槽位目录。
从槽位启动的 Worker 会定位到同一部署根，读取当前 active_slot 状态。

## 2. 执行链

```
目标 goal
  │
  ├─ 0. 取锁 + 恢复    RepairLock.acquire() → recover_interrupted()
  │                   同一项目同一时间只允许一个修复流程；
  │                   按 journal 回滚上次中断的运行（绝不标记为成功）
  │
  ├─ 1. 代码理解      ProjectReader.collect_context(goal)
  │                   只读检索 + 读取相关源码/相关测试
  │
  ├─ 2. 规划          SelfDevPlanner.plan(goal, context=...)
  │                   复用 selfdev.patch_plan 提示词；逐条校验操作
  │
  ├─ 3. 应用补丁      CandidateSlotGuard.mark_not_promotable() → PatchExecutor.apply_to_inactive(operations)
  │                   记录活跃槽位基线指纹 → 标记候选不可晋升 → 只写非活跃槽位
  │
  ├─ 4. 定向测试      TargetedTestRunner(candidate_root).run_for_changed_files(...)
  │                   从候选槽位导入代码，回传失败堆栈和断言
  │
  ├─ 5. 有限修复      测试失败 → 真实错误回灌 → 重新规划 → 重新应用 → 重新测试
  │                   最多 max_rounds 轮；补丁指纹相同即停止
  │
  ├─ 6. 安全门        evaluate_promotion_gate(slot_root)
  │                   内核契约 + Replay Eval + 候选子进程评测（fail-closed）
  │
  └─ 7. 受控晋升      ReleaseManager.promote()（可选）
                      健康检查 → 安全门 → Supervisor 切换 → 观察窗/回滚
```

实现入口：`backend/aiive/selfdev/repair_loop.py::SelfDevRepairLoop.run`。

除上述步骤外，`after_tests`、`after_gate`、`before_promote` 三处各做一次候选指纹复核
（`tree_fingerprint` 必须等于登记值），任一处不符即以 `candidate_changed` 阻断，不晋升。

## 3. 活跃槽位代码读取

Worker 可用 `read_text_file` 或只读 Shell 读取已授权的项目根。
自动规划复用 `ProjectReader`，从活跃代码树收集有界上下文：

- `search(keywords)` 按行检索 UTF-8 源文件，返回 `path:line:text`。检索按内容识别文本，可覆盖 Java、Gradle、PowerShell 和无扩展名的构建文件。目标中写出仓库相对路径（例如 `backend/Dockerfile`）即可优先读取该文件。
- `read(relative_path)`：单文件读取，默认上限 40KB；
- `collect_context(goal, explicit_files=...)`：提取目标中的文件路径/标识符 → 检索 → 取命中最多
  的若干文件 → 附带同名测试文件（`tests/**/test_<stem>.py`）；
- `format_context_for_prompt`：渲染成提示词片段，总量上限 120KB。

它**不提供写能力**。所有修改仍然只能走 `PatchExecutor`。

### 代码导航

在项目根运行 `python -m aiive.tools.code_navigation references src/main.go 12 5` 可查引用，将 `references` 换成 `definition` 可查定义。Windows 桌面端在 `desktop_exec` 中使用 `python "%AIIVE_CODE_NAVIGATOR%"` 作为命令前缀。需要目标设备上有 Python 3.10+。行号和 UTF-16 列号从 1 开始，每次最多返回 200 个位置。

`discover 文件` 会显示推断的语言、已安装服务的路径和来源，单独探测不会启动服务。自动识别覆盖 Python、JS/TS（含 JSX/TSX）、Go、Rust、Java 和 C/C++。从文件向上到当前项目根，优先查找最近的项目工具（Python 虚拟环境、npm 的 `node_modules/.bin`），再检查当前 Python 虚拟环境和系统 PATH。使用常规工具以外的服务时，在行列之后追加语言 ID 和启动命令，例如 `go -- gopls`。遇到 `unknown_language` 或 `server_not_found` 时，可用此方式指定任意已安装的 stdio 服务，也可继续按文本查找。

### ProjectReader 的读取边界

- 拒绝绝对路径、`..` 穿越、符号链接逃逸（`Path.resolve()` + `is_relative_to`）；
- 拒绝 `.env`（保留 `.env.example`）、后缀 `.pem/.key/.p12/.pfx/.sqlite/.sqlite3/.db/.log`、
  精确文件名 `id_rsa`/`id_ed25519`/`credentials.json`/`.netrc`/`.npmrc`/`.pypirc`（是精确匹配，不做 `id_rsa*` 通配）；
- 跳过 `.git/venv/.venv/node_modules/__pycache__/.pytest_cache/.mypy_cache/.ruff_cache/dist/build/.next/coverage/data/runtime/slots/.data/postgres/qdrant/object_store/logs`；
- 单文件 40KB、单次扫描 20k 文件 / 1MB 单文件、上下文总量 120KB。

## 4. 补丁生成与隔离

`SelfDevPlanner.plan` 新增三个关键字参数，但仍复用**同一个** `selfdev.patch_plan` 提示词
（不新增提示词条目，避免破坏提示词目录契约）：

- `context`：ProjectReader 的只读代码上下文；
- `previous_plan`：上一轮已应用但测试失败的计划；
- `failure_feedback`：上一轮测试失败的真实输出。

三者被拼进 `goal` 变量，作为"待规划数据"。模型仍然必须输出完整最终文件内容；
`_validate` 继续阻断未知操作、缺失 content 和无效仓库相对路径。显式空字符串可创建空文件。

补丁应用保持原有隔离语义：

- 每次 apply 都从**活跃槽位**重新同步基线，结果确定且幂等；
- 只写非活跃槽位的 `app/`；
- 路径必须落在 `app/` 内；
- 删除只走 `safe_delete`（scope 限定在非活跃槽位 app）；
- 所有项目路径均可提交补丁，包括 `trusted_core.py`、Task Runtime、工具、数据库迁移和 CI 配置。

## 5. 有限修复循环

`SelfDevRepairLoop.run` 的停止条件全部显式：

| 条件 | 状态 | 说明 |
|---|---|---|
| 规划器异常 / 返回非法结构 | `planner_failed` | 不重试，不伪造计划 |
| 没有任何可执行操作 | `blocked` | 全部 `not_allowed_yet` 时不应用补丁 |
| 补丁应用失败（含部分失败） | `apply_failed` | 不测试半成品，记录失败 reason |
| 测试通过 + 安全门通过 + 未请求晋升 | `tests_passed` | 候选就绪，等待人工/后续晋升 |
| 测试通过 + 安全门通过 + 请求晋升 | `promote_requested` / `promoted` | 由 Supervisor 决定是否切换 |
| 测试通过 + 安全门失败 | `gate_failed` | 绝不晋升 |
| 测试持续失败且轮次耗尽 | `tests_failed` + `max_rounds_exhausted` | `ok=False` |
| 模型提交完全相同的补丁 | `tests_failed` + `repeated_patch_fingerprint` | 提前停止，避免空转 |
| 已有修复在跑（锁被占） | `repair_busy` | 不排队、不覆盖、不等待，附持有者信息 |
| 候选指纹与登记值不符 | `candidate_changed` | `after_tests` / `after_gate` / `before_promote` 任一处不符即阻断 |
| 未预期异常（本模块自身出错） | `failed` | 回滚候选槽位，`failure_reason` 带 `unexpected_error` |

`max_rounds` 默认 3，硬上限 5；总尝试次数 = `max_rounds + 1`（首次规划 + 修复轮）。

**补丁指纹** = `sha256(sorted(operation, target_file, sha256(content), not_allowed_yet))`。
指纹相同意味着继续重试必然得到相同结果，因此直接停止。

## 6. 并发控制、候选隔离与中断恢复

`selfdev/repair_guard.py` 只补三件缺失的事，不重复实现版本管理与晋升。

### 6.1 并发锁 `RepairLock`

- 锁文件 `runtime/selfdev/locks/repair-<key>.lock`，由 `O_CREAT|O_EXCL` 原子创建，内容带 owner token；
- 只有持有者能释放（token 不符时绝不删除别人的锁）；
- 持有进程仍存活时绝不抢占；持有进程已退出时可安全接管；
- 取锁失败返回 `repair_busy`，不排队、不重试。

### 6.2 候选隔离 `CandidateSlotGuard`

- 每次 run 开始时 `capture_baseline` **一次**：记录活跃槽位版本 + `tree_fingerprint`（修复轮内不重采，
  否则会把已改动的候选当成基线）；
- 改写候选代码**之前** `mark_not_promotable`，写 `slots/<X>/candidate_state.json`；
- 失败后 `restore` 整树回滚到基线并复核指纹；恢复不了就保持"不可晋升"标记，避免失败代码被误晋升；
- 晋升前 `ReleaseManager._candidate_block` 核对不可晋升标记与指纹，不符即阻断。

### 6.3 中断恢复 `RepairJournal`

- 每个阶段落 `runtime/selfdev/runs/<run_id>.json` 阶段快照（随槽位 runtime 目录；无基线时不写）；
- 终态记录保留 7 天后由 `prune()` 清理；
- `recover_interrupted`：跳过持有者仍存活的运行，按日志回滚候选槽位并隔离，状态只写
  `interrupted*`（`interrupted` / `interrupted_superseded` / `interrupted_promotion_pending` /
  `interrupted_recovered` / `interrupted_quarantined`），绝不把不完整结果标记为成功；
- 指纹一律由 `slot_manager.tree_fingerprint` 计算，`None` 表示"无法验证"，调用方必须按失败处理。

## 7. 安全门与受控晋升

Android Web 源码变更会运行 TypeScript 检查和 Vite 构建，修改 `shared/` 会同时验证浏览器端和 Android Web 客户端。修改原生工程、Android npm 依赖或 Capacitor 配置时，验证器会在临时副本同步 Capacitor，使用候选版本的 Gradle 源文件生成 Debug APK 并运行 JVM 单元测试。验证机需要 Node 22+、JDK 21 和 Android SDK（设置 `ANDROID_HOME` 或 `ANDROID_SDK_ROOT`）。缺少 SDK 时报告会标记为 `deferred`，候选不能晋升。

- 测试通过后，`run_gate=True`（默认）调用 `evaluate_promotion_gate(slot_root)`：
  内核契约 + Replay Eval + 候选子进程评测，任一失败/异常一律阻断；
- `promote=True` 时才调用 `ReleaseManager.promote()`。该入口**自己会再跑一次安全门**
  （生产路径的权威闸门），并负责健康检查、Supervisor 切换、观察窗与自动回滚；
- 若 Supervisor 返回 `switch_requested`，记录为 `promote_requested`，**不声称已晋升**；
- 回滚仍走 `ReleaseManager.rollback()`，是紧急逃生通道，刻意不设闸门。

自进化任务中的 Shell 用于只读检查。项目文件写入经 `PatchExecutor`，发布经 `ReleaseManager`。

## 8. 状态与可追溯性

Worker 修复复用持久 Task、Action 和 Outbox。工具同步等待各阶段结果，沿用 LLM、测试和安全门的阶段超时，
等待时续 AgentRun 和资源锁。Outbox Heartbeat 继续维持作业租约。修复日志以 Action ID 为索引，
Main Agent 可通过 `get_task_status` 查看阶段。Worker 的最终回执进入 Evidence。进程中断导致的未知 Action
进入现有对账，后续修复由 RepairJournal 恢复候选。REST 修复接口将同一格式落库到 `SelfDevRequest.plan["repair"]`：

```json
{
  "goal": "...",
  "trace_id": "...",
  "status": "tests_passed",
  "ok": true,
  "started_at": "...",
  "finished_at": "...",
  "max_rounds": 3,
  "context": {"files": ["backend/aiive/foo.py"], "keywords": ["foo"], "matches": 3, "truncated": false},
  "analysis": {"goal_summary": "fix foo", "test_plan": "pytest ...", "requires_schema_change": false},
  "final_patch_fingerprint": "…",
  "rounds": [
    {
      "round": 0,
      "patch_fingerprint": "…",
      "changed_files": ["backend/aiive/foo.py"],
      "applied": 1,
      "failed": 0,
      "test_ok": false,
      "test_summary": {"ok": false, "failed": 1, "results": [{"file": "...", "result": "failed", "output_tail": "..."}]},
      "failure_reason": "tests_failed"
    }
  ],
  "gate": {"ok": true, "..." : "..."},
  "promotion": null,
  "failure_reason": null,
  "final_operations": [{"operation": "modify_file", "target_file": "...", "content_sha256": "..."}]
}
```

（示例省略 `run_id`、`lock`、`recovery`、`phases`、`candidate` 等审计字段，完整结构见
`repair_loop.py::_new_record`。）

`PatchOperation` 只记录最终补丁的操作摘要（不含文件内容），避免数据库膨胀。
复用 `Trace`（trace_id）、`SelfDevRequest`（状态）、`PatchOperation`（操作），
不新增任务框架或事件表。

## 9. API 与工具

| 入口 | 说明 |
|---|---|
| `POST /api/selfdev/repair` | `{goal, max_rounds?, promote?, run_gate?, files?}`；需要 `X-AIive-Trusted-Core-Token` |
| `GET /api/selfdev/requests/{id}` | 读取落库记录（`plan.repair`） |
| 工具 `run_selfdev_repair` | Agent 单入口；`promote` 默认 false，`high` 风险 + 需确认 |

`/repair` 与 `/{id}/apply-inactive`、`/{id}/promote`、`/{id}/rollback` 共用同一套 Trusted Core
管理边界（`X-AIive-Trusted-Core-Token`），不新增权限模型。

`/plan`、`/slots`、`/slots/health-check`、`/supervisor`、`GET /requests/{id}` **不带**该 Header 校验，
沿用既有行为：只读查询、健康探测或仅落库规划，都不直接改写槽位代码。

## 10. 测试

`tests/unit/backend/test_selfdev_repair.py`（28 例，全离线）：

- 补丁指纹：稳定、内容敏感、路径敏感；
- 修复循环：一轮修复成功、轮次耗尽失败、相同补丁提前停止、阻塞计划不应用、
  应用失败、规划器异常、安全门失败/异常阻断、晋升请求/失败/禁用；
- 真实 `PatchExecutor`：只改非活跃槽位，活跃槽位保持原样；
- ProjectReader：检索、相关测试、拒绝密钥/运行数据/路径穿越；
- Planner：上下文与真实错误注入提示词、`$5` 等字面量不被模板二次替换；
- 持久化：`SelfDevRequest` + `PatchOperation`；路由与工具已注册。

`tests/unit/backend/test_selfdev_repair_guard.py`（25 例，全离线）：

- 并发锁：锁被占用时第二次修复被拒（`repair_busy`）、上一次结束后重复请求可执行、
  死进程的陈旧锁可接管、越权释放不动别人的锁、运行结束必释放；
- 候选隔离：应用失败/测试失败/安全门失败后候选整树回滚到基线并清标记、
  回滚失败则隔离为不可晋升、安全门后候选被改动则阻断晋升、成功后基线+补丁+候选三方指纹绑定；
- 中断恢复：journal 记录阶段与终态、中断运行在下一次开始前回滚、无基线中断运行被隔离、
  持有者仍存活的运行被跳过、重复恢复幂等、中断中的晋升交回 Supervisor、
  已被晋升取代的运行跳过恢复；
- 晋升前核对：`ReleaseManager` 遇不可晋升标记/指纹不符即阻断，指纹一致才放行，
  无候选状态文件时保持原有行为；
- 手工 apply：锁被占用时拒绝、测试通过标记可晋升、测试失败阻断晋升。

LLM 使用脚本替身，测试运行器使用假报告，不访问网络、不需要 API Key。

## 11. 已知边界

- **不做语义级代码理解**：ProjectReader 是子串检索 + 文件读取，不构建调用图/AST；
  目标描述里的符号名越具体，检索命中越准。
- **LLM 生成的是完整文件内容，不是 diff**：大文件会显著增加 token 成本；
  `max_file_bytes` 与上下文总量上限用于兜底。
- **测试选择依赖 `TEST_MAPPING`**：新增目录若未登记映射，定向测试会 fail-closed
  （`No validation mapped`），需要人工补充映射。
- **晋升仍需显式请求**：默认 `promote=False`，闭环止于"候选通过测试与安全门"；
  自动晋升需要调用方显式开启，且仍受 ReleaseManager 闸门约束。
- **并发锁只在单机单 runtime 目录内有效**：`RepairLock` 是本地文件锁，多实例/跨机器
  并发不覆盖；跨进程边界仍由 SlotManager 的指针切换语义兜底，不做分布式锁。
- **中断恢复不重放规划**：只按 journal 回滚候选槽位并把运行标为 `interrupted*`，
  下次从零重新规划，不续跑中断时的计划。
- **隔离与恢复分别依赖两个目录**：不可晋升标记在 `slots/<X>/candidate_state.json`，运行日志在
  `runtime/selfdev/runs/`。清空 `slots/` 会同时丢掉基线、标记与候选代码；清空 `runtime/` 只丢 journal
  与锁，`slots/<X>/candidate_state.json` 里的不可晋升标记仍在，要等下一次修复结束（成功
  `mark_promotable`，或失败但回滚成功 `clear_candidate_state`）才会解除。
GitHub 协作、已有槽位迁移及按提交部署见 [Worker GitHub 交付](selfdev-github.md)。
