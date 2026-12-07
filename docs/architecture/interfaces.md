# 接口与数据契约

FastAPI 在 `/docs` 提供当前 HTTP Schema。认证、路由注册和 WebSocket 接入由 `backend/aiive/main.py` 配置。Web 与 Android 共享 [聊天协议](../../shared/chat) 和 [工作中心协议](../../shared/work)。

| 接口 | 数据与时序 |
| --- | --- |
| `/api/chat`、`/api/chat/stream`、`/ws/{thread_id}` | Thread 持有历史，Turn 拥有请求标识、事件和回复。重连通过对话状态与历史同步。附件按对话引用，知识导入有独立入口。 |
| `/api/agent-tasks` | Task 是持久目标，Run 是有界执行，Action 冻结工具定义、参数和执行身份。事件序号用于增量读取，Evidence 与 Artifact 通过引用连接。恢复使用当前版本及必要的用户确认。 |
| `/api/approval/respond` | 审批关联 Turn 或 Task/Action。批准后重新核对权限、工具版本、参数与前置条件。 |
| `/api/experience` | Experience 按可见来源派生。反馈有独立事件。审阅和启用版本时再次核对来源。 |
| `/api/forget` | 创建 Operation，先提交屏蔽，再异步定位、清除和核验。状态记录清理进度。 |
| Desktop Node | 认证 WebSocket 下发 Action。稳定 ID、幂等键、参数摘要和 fencing token 连接后端账本与本地回执。UNKNOWN 通过对账恢复。 |

工作中心只返回来源可见的内容及当前可执行操作。写入口独立校验权限与状态。字段以 `backend/aiive/api` 的 Schema 为准，持久模型见 `backend/aiive/db`。

任务用量中的 `actions` 统计 AgentAction。控制调用及其中被拒绝的调用分别由 `control_calls` 和 `control_rejections` 统计。工作详情接口在 `task.usage` 提供三个计数，在 `task.report.stop_reason` 提供任务停止原因。
