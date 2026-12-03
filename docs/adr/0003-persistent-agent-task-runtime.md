# ADR 0003 · 持久 Agent Task Runtime

状态：已采纳。此处记录长期决策，运作细节见 [持久任务 Agent](../architecture/persistent_worker.md)。

对话与后台运行共用认知图，以不同 Harness 适配流式 Turn 与持久 Task。Task 保存用户目标和工作状态，Run 表示一次有界执行，Action 表示具有稳定身份的工具意图与回执。在新 Run 中按当前可见的 Checkpoint、事件、能力和证据重新组装上下文。

Broker 将授权绑定到冻结的 Action。审批相关字段和工具版本在分派时核对。每次外部副作用都关联唯一 Action，Desktop Journal 保存可用于重启对账的回执。未知执行保留原状态，等待独立确认。资源锁、租约和预算约束每次执行。

采用 TaskState、事件和 Evidence 作为恢复依据。历史 GoalPlan 通过迁移保留上下文、确认项和已发出的 Action。当前 Agent 可依据这些材料创建 Watch 和继续工作。迁移、恢复与取消均遵守 Forget 的可见性和来源约束。
