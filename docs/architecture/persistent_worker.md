# 持久任务 Worker

Main Agent 或 REST API 通过 TaskRepository 创建任务。服务端统一规范化 TaskBrief，验证授权根、初始 Skill、附件与交接来源，再提交 Outbox。常规任务由同一个 Worker 运行。参数已完全确定的单个操作可显式使用 deterministic_action，执行仍经相同的 Broker、审批、Evidence 和对账路径。

## 执行闭环

| 组件 | 职责 |
| --- | --- |
| Worker | 规划、发现能力、加载 Skill、根据回执调整方案，主动提交结果或等待条件 |
| Runtime | 持久化 Run、Action、Checkpoint、Evidence，计量预算，处理取消、恢复和未知副作用 |
| Capability Broker | 按注册定义、实际资源、Scope 和 Trust Policy 校验 Action，执行审批、租约和资源锁 |
| Workspace Manager | 验证资源请求，创建或恢复 Backend Workspace，推导每个位置的有效访问范围，终态归档与清理 |
| Goal Service | 使用持久化 GoalPlan 选择当前步骤并消费事件，通过同一个 Worker 执行步骤 |

Worker 起始能力只有任务 Evidence、Artifact 等读取入口。task_search_capabilities 返回当前目录的摘要与授权状态，并加载预算内的 Schema。task_describe_capability 单独加载或刷新定义。能力注册、停用和 Descriptor Hash 变化在后续决策中生效。搜索由模型和分段预算计量，近期结果有界，重复查询可被识别。

通过 task_search_skills 查阅摘要，用 task_load_skill 和 task_unload_skill 改变上下文。Task Context 按当前版本读取选中 Skill。Skill 的工具列表和联网需求用于推荐。Scope 的能力白名单、网络、密钥、路径和环境变量按独立请求验证。

已知失败由工具、参数、定义版本、前置条件、位置及可观察资源状态标识。重复提案返回失败回执供 Worker 调整。模型输出的协议错误有纠错限制。任务可由 task_finish、task_ask_user 或 task_watch 结束当前工作段。Run 分段可再次入队；成功观察和失败次数不用于推断是否完成。已明确设置的 max_tool_failures 作为硬预算。未知副作用保留独立 Action 和资源锁，先按收据或人工确认对账。

## Workspace 和交接

workspace_requests 描述获授权的目录、Git 仓库或桌面目录。支持共享目录、Git worktree 和 Backend 目录快照。每个任务有一个 Backend 工作区和可选桌面目录。Backend 的实际路径、来源、隔离方式和初始版本由 Workspace Manager 写入持久化状态。Scope 保存授权根并对当前 Action 推导有效路径，隔离副本的实际路径无需写回 Scope。桌面操作与文件观察使用已选节点与桌面授权根。只读桌面观察轮询通过节点校验后的 stat 请求获取状态。

受保护仓库由官方源码路径和 Git 仓库身份确定。对该仓库的修改使用隔离副本。run_selfdev_repair 创建候选并保存实际验证回执。工作区 Hash 变化会使旧回执失效。发布和晋升还校验工作区、候选和提交之间的身份。GitHub PR 验收检查已发布 head 的 CI。后台部署继续由 Supervisor 观察确认。

handoff_context 含简短决定、事实、限制、排除方案、已尝试路径和来源 ID。Worker 可独立更新自己的笔记，按声明的来源读取单条消息或同线程任务产物。对话全文不进入 Task Context。来源绑定沿用 Forget 的可见性与持久化依赖。

## 验收

TaskBrief.verification_contract.criteria 支持 evidence、artifact、tool_result 和 test。Worker 用 task_finish.verification_claims 提交每项的证据或产物 ID。Runtime 校验当前任务归属、可见性、可读性、Action 成功记录及测试回执。必需条件未通过时写入 verification_rejected，Worker 可以补充后再次提交。文本验收标准由 Worker 判断。工具可验证部分可以进一步用 capability_id 约束。

## 迁移与运行验证

Alembic 修订 4f638a2c19de 将历史工作区、已选 Skill 和目标节点迁到其资源字段，保留状态、GoalPlan、授权及历史事件，再删除 AgentTask.task_type。独立提醒及 Experience 历史分类保留。旧预算无法区分隐式默认和恰好等于旧默认的显式失败上限；迁移移除旧默认值，保留其余已存上限。回滚按实际资源重建旧字段需要的最小信息，无法恢复旧分类原文。

手动 Smoke 从正常聊天入口调用实际配置的模型。先在一次性实例的授权目录中放入 worker-smoke.txt，再执行：

    python scripts/smoke/smoke_persistent_worker.py --workspace /absolute/smoke

可加 --mcp 测试官方目录检索、npm 隔离安装和实际调用。审批继续通过实例的审批入口处理。--protected-repository 需要一次性 AIive 源码实例。先将 worker-smoke.txt 提交到该仓库的基线。Smoke 会在隔离副本中写入报告，并在已有测试映射的源码文件末尾加入标记注释，再运行候选测试和安全门。

当前 Action 协议保留每轮一个决策。Action 创建、审批、外部执行与收据持久化依赖 Run 的顺序检查点，通用工具声明也未表达操作间独立性与读写集合。未来可先定义显式只读批量协议，再逐项使用现有 Action 和资源锁。Backend Shell 依赖命令策略及服务进程权限，解释器和构建脚本的系统级隔离仍需部署环境提供。
