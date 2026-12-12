# 主 Agent 与 Worker 执行流程审查

基线为 `main` 的 `f543fe379952`。本次检查从模型实际收到的消息和工具定义出发，沿任务、事件、动作、证据与报告追踪一次请求。以下列出影响任务能否继续执行的关键路径和对应回归入口。

## 每次模型请求能看到什么

| 阶段 | 输入与后续操作 | 检查点 |
| --- | --- | --- |
| 主 Agent 识别意图 | 会话消息、工作状态、待处理事件、经验和本轮工具定义。编程任务可只给 `delegate_task` 传 `goal`，把已查明的关键事实、用户指定的项目与交付要求写进目标。 | `turn_tool_surface.py` 生成工具注册表，`context_assembler.py` 计入预算，`agent_graph.py` 绑定。动态发现的工具只有出现在 `bound_tools` 中才能直接按别名调用。 |
| Worker 初次决策 | 系统说明、任务上下文、已加载 Skill、来源会话原文与任务指令。包含当前时间、时区、设备、实际工作目录、AIive 源码根、目标、约束、验收、交付意图和指定文件。 | `task_runtime/runtime.py` 的 `_bootstrap` 装入原文与附件引用。`context_engine.py` 单独投影允许进入模型的输入字段。主 Agent 的整段工具历史不会自动复制过去。 |
| Worker 后续决策 | 重新装入任务前缀、计划、项目说明、经验、最近有效的对话摘要和新增消息。Assistant 调用与对应 Tool 结果配对，待结算的调用先执行。 | 用 `task_read_input` 逐页读取被截断的任务字段，用 `task_read_handoff_message` 读取会话原文。两者使用字符偏移。 |
| 工具发现与纠错 | 常驻工具、近期加载的定义和控制工具。查询回执包含匹配 ID、函数名、可用范围及加载结果。参数错误回执给出字段路径、所需类型或可选字段名。 | 目录或范围改变后重新发现。重复查询仍可找回匹配项。已知 ID 可用 `task_describe_capability` 刷新定义。缺失 ID 进入能力缺口证据。 |
| 补充消息与监听 | 用户回答、监听结果、审批拒绝、恢复说明作为消息进入持久对话。主 Agent 可用 `find_tasks` 找到当前会话的任务，再核对 `get_task_status` 返回的等待原因。 | 任务事件的 ID 用 `source_task_event_id` 标识，来源可见性继承自该任务事件。旧实现把它当作聊天 Event ID，导致任务已唤醒但消息被过滤。 |
| 验收与报告 | 生成报告的模型单独接收任务目标、约束、验收条件、用户补充、提交的结论、动作和证据窗口。报告阶段没有执行工具。 | 结束前检查未读信号。报告生成期间有新补充时清除待提交报告并重新排队。回滚请求需要检查 Supervisor 最终回执。 |
| 主 Agent 回读 | 任务结束事件触发状态读取。较长报告通过 `details_page.next_cursor` 续读。优先列出交付文件，其余引用在详情的 `remaining_artifacts`。 | 前台大结果用 `read_tool_result` 和 `artifact_ref` 读取。Worker 证据和产物用 `get_task_status` 与 `evidence_id` 或 `artifact_id` 读取。分页结果保持正文和游标。 |

## 编程与自开发

- 默认容器只携带镜像构建时的源码副本。[自开发 Compose 配置](../../docker-compose.selfdev.yml) 把宿主机仓库挂到 `/source` 并将其设为源码根，运行槽位与当前版本指针保留在持久卷 `/app/.data`。
- 本机文件工具与 Bash 直接访问真实文件系统。相对路径从 `runtime.cwd` 解析，改动 AIive 自身时以 `runtime.canonical_source_root` 定位。长行命中返回匹配附近的预览，搜索依赖目录可用 `include_dependencies`。
- 目标为桌面电脑时，`desktop_system_info` 提供主目录，`desktop_exec` 可从主目录启动。后端已取消必填的工作区，旧桌面端仍把缺少 `allowed_roots` 当作拒绝全部路径。更新桌面端后可直接使用目标设备路径，显式指定的旧目录范围继续生效。桌面日志的 `committed` 只说明已记录执行结果，直接回执和断线对账均按命令退出码判定成功。
- 完全信任模式下，未显式限制的普通可写任务可使用桌面进程环境与 MCP 已配置的环境密钥。派发时重新读取信任模式。模型只看到任务环境变量名和是否允许使用的标志。显式关闭、受限范围和子任务的环境限制保留。本机 Shell 继承服务进程环境，命令自行输出的内容会进入结果。
- 修复测试失败后可以再次运行同一条命令。命令返回非零退出码时，目录自身的修改时间无法代表所有依赖文件的变化。结果未知的操作仍需先核实，避免重复提交或发布。
- 直接提交、推送通过目标仓库的 Git 完成。用户指定草稿 PR 时，发布工具按本地与远端的共同祖先收集提交与未提交修改，使用独立索引和 Git 合并树生成远端补丁。冲突返回路径，保留原索引与工作树。分叉历史合并需要支持 `git merge-tree --write-tree` 的 Git。

## 关联功能的检查点

| 功能 | 如何确认流程走通 |
| --- | --- |
| 搜索、网页与附件 | 主 Agent 通过本轮工具读取正文，历史压缩后可按实际引用补读。附件的元信息不代表已处理全文。Worker 需要逐段读取并记录处理进度，验收时检查未完成的附件。 |
| 记忆、知识库、经验与遗忘 | 区分召回摘要、原文和已被隐藏的来源。查看大结果和派生任务的读取路径是否仍检查来源可见性。PostgreSQL 专项分别覆盖向量服务、BM25、降级检索与来源清理。 |
| 工具、MCP 和 Skill | 核对声明、实际绑定、参数校验与执行函数四处的字段。对动态工具，搜索命中后还要确认模型收到可调用名称和当前定义。新装的 MCP 服务通过验证并启用后才能出现在可用目录。 |
| 定时、提醒、监听和任务中心 | 调度入队后检查实际投递事件。到时提醒由后台处理器更新收件箱，等待中的 Worker 由事件唤醒。工作中心的状态、模型收到的消息和用户最终看到的报告分别检查。 |
| 多端与部署 | Web 和 Android 共享信任设置，桌面端另有本地执行进程。升级时需同步更新桌面端。构建新镜像不会替换持久卷里已经初始化的运行槽位，实际加载的代码用 `get_runtime_identity` 核实。 |

## 第二轮复查

本轮从 `b7dddb1` 继续追踪长任务在多次模型请求间的交接。

- 父 Worker 等待指定子任务的 `task_completed` 时，子任务提问、取消或完成都会触发唤醒。若提问早于监听，父任务在登记监听时直接收到提示。用 `task_get_subagent` 查询当前问题和 `question_sequence`，再通过 `task_answer_subagent` 答复。旧问题的答复不能唤醒新的等待。子任务在后续上下文里看到标明来源的父任务答复。
- 子任务报告使用 `result.next_cursor` 分页。主 Agent 通过 `get_task_status` 查看分工与状态。Worker 可用 `task_read_history(inputs_only=true)` 找回补充要求，按事件序号和字符偏移读取原文。多个 Skill 的说明按可用空间分配，长说明给出续读位置。
- 桌面目录、搜索和 UTF-8 文本用 `next_offset` 续页。文本偏移按字节计算，目录按条目计算，搜索按匹配项计算。搜索遇到扫描上限时应缩小目录。编辑存在多处匹配时需要提供唯一上下文，或显式替换全部。目标电脑已指定时，文件监听默认跟随该电脑，服务器路径可指定 `location=backend`。
- 桌面客户端和服务端需要一起升级。旧版客户端不支持新增的目录和搜索偏移参数。

## 回归与边界

| 功能 | 回归入口 |
| --- | --- |
| 只传目标、参数纠正、真实读写、检查、提交和推送 | [test_worker_filesystem_access.py](../../tests/integration/backend/test_worker_filesystem_access.py) 使用脚本模型和临时本地裸仓库，比对提交 ID 和远端文件。 |
| 消息恢复、报告竞态、超长输入、文件监听、产物分页和回滚 | [test_persistent_task_runtime.py](../../tests/unit/backend/test_persistent_task_runtime.py) 检查下一次模型请求与最终任务状态。 |
| 桌面工作目录和命令回执 | [cancellation-host.test.mjs](../../apps/desktop/src/node-host/cancellation-host.test.mjs) 启动真实 Node Host，替换 WebSocket 传输，在没有工作区列表的情况下执行文件改写与 Shell 验证。 |
| 父子任务与上下文续读 | [test_worker_harness_phases.py](../../tests/unit/backend/test_worker_harness_phases.py) 覆盖监听前后提问、重复投递、答复恢复、长报告、历史输入和 Skill 分页。 |
| 工具定义、嵌套校验、发现和能力修复 | [test_function_calling.py](../../tests/unit/backend/test_function_calling.py)、[test_worker_tool_injection.py](../../tests/unit/backend/test_worker_tool_injection.py) 与 [test_agent_contract_recovery.py](../../tests/integration/backend/test_agent_contract_recovery.py)。 |
| 前台大结果、来源失效、任务回传 | [test_tool_normalizer.py](../../tests/unit/backend/test_tool_normalizer.py)、[test_memory_audit_followup.py](../../tests/integration/backend/test_memory_audit_followup.py) 与 [test_main_agent_task_terminal.py](../../tests/integration/backend/test_main_agent_task_terminal.py)。 |
| 分叉历史、补丁冲突与 PR 状态 | [test_github_selfdev.py](../../tests/unit/backend/test_github_selfdev.py) 使用临时 Git 仓库和模拟的发布服务。 |

额外实测使用本机 WebSocket 接收 Python 的 `DesktopActionEnvelope`，让 Node Host 在中文目录写入脚本，执行失败后修改并重试，核对两次退出码和结果哈希。Linux 容器使用临时挂载的 Git 仓库初始化运行槽位，再提交、推送至临时裸仓库，从宿主机核对提交，并检查活动槽位没有被工作目录的后续编辑覆盖。

这些测试能验证模型输入、调用协议、持久化和实际文件与 Git 结果。真实聊天模型的意图判断、第三方账号权限和运行实例切换仍需单独的在线验收。本次没有重写历史任务事件，升级前已经被过滤且标为已投递的旧消息不会自动重放。
