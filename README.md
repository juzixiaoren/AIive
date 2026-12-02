# AIive

> 普通聊天机器人每次都像第一次见你。AIive 是一个运行在本地、会持续记住你并与能力一起成长的个人 Agent。

## 它怎么"记得你"：一个完整场景

普通的对话机器人，聊完就忘。AIive 不一样——它会把你说过的目标、偏好、决策**长期保留**，并在合适的时机自动召回；当信息冲突时，它会**用新结论替代旧结论**，而不是把矛盾的两条都留着；你随时可以**查看记忆的来源**，也可以**要求遗忘**，而且遗忘是真正生效的。

下面用一条连续的时间线演示（对话为示意，括号内的工具调用对应系统真实能力）：

**第 1 天 · 提取长期目标**

```
你：我最近在准备 Go 后端开发的面试，重点复习高并发和网络编程。
AIive（remember_or_update）：已记住你的长期目标
  [user_profile] 求职方向 = Go 后端开发
  [user_profile] 近期重点 = 高并发 / 网络编程（面试准备中）
```

**第 7 天 · 自动召回，无需你重提**

```
你：帮我看看今天的安排。
AIive（自动召回，无需你重提）：结合你正在准备 Go 后端面试，
       建议把"刷 LeetCode 并发题"加进今日计划，并复习 epoll 与 goroutine 调度。
```

**第 8 天 · 改变方向，旧记忆被替代而非并存**

```
你：其实我不面 Go 了，转去面前端 React。
AIive（冲突解析 → supersede，而非并存）：
  ✅ 原记忆「求职方向 = Go 后端」已标记为 替代（superseded）
  ✅ 新记忆「求职方向 = 前端 React」生效
  ⚠️ 不会同时保留两条相互冲突的结论。
```

**第 9 天 · 查看来源，并要求遗忘**

```
你：这条"求职方向"记忆是哪来的？把来源给我看。
AIive（memory_timeline）：
  版本历史：
    v1（7/1）「准备 Go 面试」来源：你的原话"我最近在准备 Go 后端开发的面试…"
    v2（7/8）「前端 React」替代 v1
  证据：thread#xxx turn#yyy 原文「我最近在准备 Go 后端开发的面试…」

你：忘了它吧。
AIive（forget_memory）：已遗忘「求职方向」相关记忆。

你：现在还记不记得我的求职方向？
AIive（再次召回，fail-closed 校验）：
  检索结果：无 —— 该记忆已被遗忘，不会经任何检索路径重新出现。
```

这就是 AIive 的核心价值：**持续记忆、智能替代、来源可溯、遗忘可控**——而不是一个每次都从零开始的聊天框。

## 它凭什么不一样（差异化）

- **本地优先**：整套系统跑在你自己的机器上，数据不出本机（PostgreSQL + 可选本地模型），不是把对话转交给第三方托管服务。
- **持续长期记忆**：跨会话保留你的目标、偏好与决策，而不是每次打开都从零开始。
- **智能替代而非冲突并存**：信息更新时旧结论被 `supersede`（标记替代），不会同时保留两条互相矛盾的结论。
- **来源可溯**：每条记忆都有版本历史与原始证据（出自哪一轮、哪条消息），可随时用 `memory_timeline` 查看。
- **遗忘可控且真实生效**：`forget_memory` 经 fail-closed 校验，遗忘后不会经任何检索或召回路径重新泄露。
- **与能力一起成长（自进化）**：通过 `plan_capability` / 自进化槽位管理，Agent 能规划并接入新能力（含 MCP），而非固定工具集。
- **上下文不会爆**：对话历史按 token 预算逐级压缩（摘要 → 检查点 → 按需召回），无限长对话也不撑爆上下文窗口。

## 技术架构

### 技术栈

| 层 | 技术 |
|---|------|
| 后端 | Python 3.12+ / FastAPI / LangChain + LangGraph |
| LLM | DeepSeek（OpenAI 兼容 API） |
| 数据库 | PostgreSQL 16 / SQLAlchemy 2.0 / Alembic |
| 向量检索 | pgvector（PostgreSQL 向量扩展）：记忆向量 + 知识分块向量（结构感知递归切分：标题路径 / 块类型 / 页码定位），本地 TEI（bge-small-zh-v1.5）生成 512 维 |
| 前端 | React 19 / TypeScript / Vite 6 / TailwindCSS 3 |
| Android 应用 | React 19 / Capacitor 8 / Android SDK 36（独立 UI） |
| Desktop 应用 | Electron 37 / Electron Forge / 独立 Node Host |
| 实时通信 | WebSocket |
| 定时任务 | APScheduler 3.10 |
| 测试 | pytest 8.0（仓库根统一配置 `pyproject.toml`；三层结构 unit / integration / flow，全部离线，SQLite + 关闭向量） / basedpyright（CI 类型检查入口，`pyproject.toml` 已配置；本轮已安装并实跑，重构核心模块 0 error） |

### 核心架构

```
用户输入 → AgentGraph (LangGraph)
              ├── _assistant     (LLM + bind_tools)
              ├── _policy_check  (ToolRegistry 校验)
              └── _tools_node    (ToolNode 执行)
              ↓
         回复 + 事件持久化 + 记忆提取
```

- **AgentGraph**：基于 LangGraph StateGraph，assistant → policy_check → tools 循环
- **ToolRegistry**：统一工具注册与发现，含 schema / risk_level / permission 元数据
- **MemoryWriteService**：统一事务化记忆写入入口，含冲突解析、证据追踪、核心记忆与统一检索投影
- **AutomaticRecallEngine**：生产可用的多路记忆召回（精确键 / 词汇匹配 / pgvector 语义向量 / 近期情节）；时序图能力尚未接入

## 快速开始

### Linux / macOS（Bash）

```bash
# 1. 配置环境变量
cp .env.example .env
# 编辑 .env 填入 LLM API Key 等信息
# 按需设置各功能的向量开关（记忆、知识库、Worker 工具发现）
# 记忆 BM25 稀疏召回（AIIVE_MEMORY_BM25_ENABLED）默认开启，依赖 postgres 服务自带的
# pg_search 扩展（deploy/pg/Dockerfile）；扩展缺失时召回自动降级为词法并标记 degraded
# 旧数据卷（已有 PGDATA）升级时，镜像入口脚本会自动补齐 shared_preload_libraries，不需删卷
# 若仍提示 degraded，执行：docker compose exec backend python -m aiive.memory.bm25_maintenance status

# 2. 启动 Docker 服务
# 开启本地向量召回时，会先检测本地模型缓存，缺失则自动下载，再拉起 TEI
./scripts/start.sh

# 3. 查看服务状态
docker compose --profile local-embedding ps
```

**本地向量服务的内存口径**：Embedding 模型只在 TEI 容器里加载一次（后端进程不加载模型），
模型为 `BAAI/bge-small-zh-v1.5`（512 维，固定 revision）。实测整套服务（PostgreSQL +
TEI + Backend）在单 cgroup 2 GiB、关闭 swap 的限制下峰值 486 MiB（基准负载）/ 526 MiB
（112 篇文档 + 120 条记忆 + 8 并发），无 OOM、无 swap。复现方式见
`scripts/memtest/run_memtest.sh`，结论见 `docs/reports/2026-10-26_V46_embedding_hybrid_rag_report.md`。

本地开发若希望后端和前端直接运行在宿主机：

```bash
docker compose up -d postgres
pip install -e .
uvicorn aiive.main:app --reload --port 8000
cd frontend && npm install && npm run dev
curl http://localhost:8000/health
```

### Android APK

Android 客户端位于 `apps/android/`，使用完全独立的组件与 CSS，不复用 Web
页面样式。底部「对话 / 工作」连接同一长期 Thread：聊天委派后可查看进展、审批、
回答问题、修改目标，以及保存和分享成果；切换页面保留聊天 SSE。

首次构建前，在 `apps/android/src/config.ts` 中填写部署后的后端根地址；默认值
有意保持为空：

```ts
const DEFAULT_BACKEND_BASE_URL = "http://192.168.1.10:8000";
```

然后通过统一入口构建：

```bash
# 已注册的客户端形态
./scripts/build-app.sh list

# 可直接安装的 debug APK
./scripts/build-app.sh android debug

# 未签名 release APK（发布前需使用自己的密钥签名）
./scripts/build-app.sh android release
```

debug 产物位于 `artifacts/apps/android/AIive-debug.apk`。服务器只部署
`backend/` 和 `frontend/`；APK 本身不随服务器部署，而是通过配置的服务器地址
调用 `/api/chat/stream` 等后端接口。详细说明见
[Android 应用构建指南](docs/guides/ANDROID_APP.md)。

### Electron Desktop

登录桌面端后，可以在聊天中说“在我的电脑 D:\Projects\demo 开发一个 Go 项目并运行测试”，或“在 D:\报表 中查找季度汇总，把指定文件发到工作中心”。桌面任务绑定目标电脑，修改直接保存在授权目录。可使用该电脑已安装的各语言工具链。设备离线时任务等待重连。

可以按文件名片段查找，也可以在各种语言的 UTF-8 源码中搜索文本，返回文件、行号和片段。结果会标记跳过的文件和是否截断。可复制文件到另一个授权目录，或将单个不超过 1 MiB 的文件交付为可下载的任务成果。发到第三方应用需要相应的发送能力和明确目的地。新增桌面能力需同步更新后端和 Electron 客户端，先更新后端。

Desktop 客户端既是 AIive 界面，也是只在桌面进程存活时上线的本地执行节点。
Web、Android 或 Electron 界面发出的自然语言指令都由后端 Agent 规划；若目标
线程可寻址到在线桌面节点，Agent 才会看到 `desktop_*` 文件和命令工具。

```bash
# 当前宿主平台的未签名调试包
./scripts/build-app.sh desktop debug

# 当前宿主平台的安装/分发包
./scripts/build-app.sh desktop release
```

默认连接 `http://127.0.0.1:8000`。远程部署时，在启动或打包环境中设置
`AIIVE_DESKTOP_BACKEND_URL=https://你的-aiive-服务`。桌面节点使用出站 WebSocket，
不需要在个人电脑上开放入站端口。

桌面能力覆盖任意绝对路径的读取、目录遍历、文本/二进制写入和修改、复制、
移动、建目录、安全删除与 Shell 命令。删除和 Shell 命令始终进入用户审批；
直接删除默认移入 `~/.aiive/trash`，系统目录、磁盘根、用户主目录及其父目录拒绝
删除。详细协议、节点绑定、权限与构建说明见
[Desktop 应用与本地执行节点指南](docs/guides/DESKTOP_APP.md)。

主对话的 `get_task_status` 直接返回结构化状态和报告。详情较大时用同一个工具按
`details_page.next_cursor` 续读，也可传 `evidence_id` 读取当前任务的证据。
创建后台任务时可省略 `budgets`，或传 `null` / `{}`，只启用显式设置的执行上限。
长任务生成报告时，优先装入进度草稿中按 ID 引用的可见证据和近期观察。输入预算有余量时，再分批补读更早的证据摘要。
任务触顶后从已持久化的进度生成 `partial` 报告，报告用量在 `report_usage` 单列。
主对话可通过 `budget_exhausted` 和 `stop_reason` 判断报告是否因执行预算而提前收尾。

后台任务的 Evidence 摘要使用 `tool_output_guard` 控制回填大小：文件读取超过 1000 字符只回填路径、总字符数、
总行数与分页提示；Shell 输出超过 1000 行只回填首尾各 50 行；其他工具（含 MCP）超过
1000 字符只回填结构化摘要。`run_shell` 的
stdout/stderr 由后台线程边读边写日志（`SHELL_MAX_LOG_BYTES`，默认 8 MiB），内存只留
`SHELL_OUTPUT_PREVIEW_CHARS`（默认 2000）字符预览、总字节数与续读位置；日志达到容量上限时
`capture_truncated=true`，不会声称已保存全部内容。完整原始结果落盘到 `TOOL_OUTPUT_DIR`（默认
`.data/tool_outputs`），具备 `read_text_file` 能力及路径授权的 Worker 可按 `offset`/`limit` 分页读取（流式逐行扫描，
不受文件总大小限制；单行超长时用 `char_offset` 行内续读）；
日志保留 `TOOL_OUTPUT_RETENTION_HOURS`（默认 10 小时），由后台调度器每
`TOOL_OUTPUT_CLEANUP_INTERVAL_HOURS`（默认 5 小时）清理一次，只删该目录内的日志。

启用本地 Embedding 时应通过 `./scripts/start.sh` 启动模型服务。脚本读取 `.env` 中的
`AIIVE_MEMORY_VECTOR_ENABLED`、`AIIVE_KNOWLEDGE_VECTOR_ENABLED`、
`AIIVE_TOOL_DISCOVERY_VECTOR_ENABLED` 与
`AIIVE_EMBEDDING_PROVIDER`：任一向量检索开启且 provider 为 `local` 时，先检查
`.data/models/embeddings/` 下固定 revision 的模型是否完整，缺失则自动下载
（`BAAI/bge-small-zh-v1.5`，约 92MB），已有缓存直接复用，随后启动 TEI 并等待就绪。

Worker 工具发现默认使用 Exact 与 BM25。设置 `AIIVE_TOOL_DISCOVERY_VECTOR_ENABLED=true` 可启用语义召回，即使两个持久化向量开关均关闭。工具文档向量仅保存在进程内。仅启用工具向量时，TEI 启动失败后后端仍可启动并提供词汇检索。配置远端 Provider 时，工具文档和搜索查询会发往配置的 Embedding 端点。

- 下载源：`AIIVE_HF_ENDPOINT_CANDIDATES`（逗号分隔，按顺序尝试，默认官方源 + `hf-mirror`）；
  只用一个源时设置 `AIIVE_HF_ENDPOINT`。
- 缓存目录：`AIIVE_LOCAL_EMBEDDING_CACHE_DIR`（默认 `.data/models/embeddings/`），
  该目录不会进入 Git 或 Docker 构建上下文。
- 单独预下载 / 查看状态：`./scripts/embedding_model.sh ensure`、
  `./scripts/embedding_model.sh status`；不使用 `start.sh` 时也可
  `docker compose --profile local-embedding up -d embedding` 由 TEI 自行下载。

### Windows（命令提示符 cmd.exe）
> 推荐使用 **Miniconda** 管理 Python 环境（本仓库实测环境名 `aiive`，Python 3.12）；`curl` 在 Win10+ 自带，否则可用 PowerShell 的 `Invoke-WebRequest`。安装依赖**务必加 `--prefer-binary`**，否则 pip 会选到只有源码包（tar.gz）的 `litellm`，卡在源码构建十几分钟（详见下方注意事项）。

```cmd
REM 1. 启动 PostgreSQL（需先安装 Docker Desktop）
docker compose up -d
REM    如需本地向量召回：docker compose --profile local-embedding up -d postgres embedding
REM    首次启动会自动下载模型到 .data/models/embeddings（可用 Git Bash 运行
REM    ./scripts/embedding_model.sh ensure 预下载并查看进度）

REM 2. 配置环境变量
copy .env.example .env
REM    编辑 .env 填入 LLM API Key 等信息（可用 notepad .env 打开）

REM 3. 创建（如尚未创建）并激活 conda 环境，再安装依赖
conda create -n aiive python=3.12 -y
conda activate aiive
pip install --prefer-binary -e ".[dev]"

REM 4. 启动后端
uvicorn aiive.main:app --reload --port 8000

REM 5. 启动前端（新开一个 cmd 窗口）
cd /d frontend
npm install
npm run dev

REM 6. 健康检查
curl http://localhost:8000/health
REM    若系统无 curl，可用： powershell -Command "Invoke-WebRequest http://localhost:8000/health"
```

#### cmd 与 Bash 对照表

| 步骤 | Bash | Windows cmd |
|------|------|-------------|
| 复制文件 | `cp .env.example .env` | `copy .env.example .env` |
| 切换目录（跨盘符） | `cd frontend` | `cd /d frontend` |
| 创建虚拟环境 | `python -m venv venv` | `conda create -n aiive python=3.12 -y` |
| 激活虚拟环境 | `source venv/bin/activate` | `conda activate aiive` |
| 串行执行命令 | `a && b && c` | `a && b && c`（或分行写） |
| 编辑文件 | `nano .env` / `vim .env` | `notepad .env` |
| HTTP 健康检查 | `curl http://...` | `curl http://...`（或 PowerShell 的 `Invoke-WebRequest`） |

> **Windows 安装依赖的坑（litellm 源码构建）**
>
> 在本仓库的 Windows + Miniconda 环境下，直接 `pip install -e .` 时，pip 会解析到**只有源码分发版（`.tar.gz`）**的 `litellm-1.93.0`，卡在 *Preparing metadata / Building wheel from sdist* 长达十几分钟甚至假死。
>
> 解决办法：始终带上 `--prefer-binary` 参数，pip 会改用附带 **wheel（`.whl`）** 的 `litellm-1.91.4` 等版本，几十秒即可装完。
>
> ```cmd
> conda activate aiive
> pip install --prefer-binary -e ".[dev]"
> ```
>
> 同理，后续若单独升级/补装依赖（如 `pip install litellm`），也建议加上 `--prefer-binary`，避免重蹈覆辙。

## 项目结构

```
AIive/
├── apps/android/          # 独立 Android 对话 UI + Capacitor 原生工程
├── apps/desktop/          # Electron UI 外壳 + 隔离的本地执行 Node Host
├── assets/branding/       # Web / Android / Desktop 共用品牌源图与派生资源
├── backend/aiive/
│   ├── api/              # REST / WebSocket API 路由
│   ├── desktop/          # 桌面节点租约、连接调度与逐 Turn 工具叠加
│   ├── core/             # LLM 客户端、动作规划器
│   ├── runtime/          # Agent 图编排、注意力管理、策略引擎
│   ├── memory/           # 记忆系统（统一写入服务、冲突解析、自动召回）
│   ├── tools/            # 工具注册表（registry.py）、统一注册入口与共享机制（builtin_tools.py + _shared.py）、按领域拆分的 handler 模块（builtin_*.py）、安全删除
│   ├── mcp/              # MCP 工具集成（发现、安装、沙箱）
│   ├── selfdev/          # 自进化（补丁规划、槽位管理）
│   ├── db/               # SQLAlchemy 模型、数据库配置
│   ├── knowledge/        # 文档知识库（结构化解析 → 递归切分 → pgvector 向量 + 关键词混合召回）
│   ├── worker/           # 后台 Worker（出站处理、任务调度）
│   ├── supervisor/       # 守护进程（健康探针、槽位管理）
│   ├── context/          # 运行上下文
│   └── storage/          # 对象存储
├── frontend/src/
│   ├── pages/            # ChatPage、ToolsPage、NotificationsPage 等
│   └── api/              # 前端 API 客户端
├── docs/                 # 设计文档与阶段计划
├── tests/unit/backend/   # 单元测试（约 66 个测试文件）
├── tests/integration/backend/  # 本地集成测试（Worker/Handler/调度/检索等）
├── tests/flow/           # 关键流程测试（Turn 执行、提醒闭环）
├── docker-compose.yml    # PostgreSQL 16
├── scripts/build-app.sh  # 可扩展的统一客户端构建入口
└── alembic.ini           # 数据库迁移配置
```

## 内置工具（36 个，统一注册于 builtin_tools.py::register_builtin_tools）

处理函数按业务领域拆分到 backend/aiive/tools/builtin_*.py（基础 / 提醒任务 / 记忆写入 / 记忆召回 / 文件 / 知识库 / 联网研究 / MCP / 自进化 / 运行时状态），builtin_tools.py 仅负责统一注册组合与共享机制（db_handler DB 会话装饰器、require_ctx RunContext 校验、_build_safety 安全配置；三者定义在本模块，不下沉到独立叶子模块——SessionLocal 必须与 db_handler 同处该命名空间，否则 tests/support.py 的 monkeypatch 契约失效）。领域模块用公开名（handle_*）实现，builtin_tools 以私有别名（_handle_*）re-export，历史导入契约不变。工具名称、参数 Schema、描述、风险等级、权限与确认要求、注册行为及执行结果契约保持不变。

### 基础
- `echo` — 回显输入消息

### 提醒/任务
- `schedule_reminder` — 在当前会话创建定时提醒。通过 `POST /api/tasks` 创建的独立提醒投递到系统线程，也可在通知页查看。
- `remind_alert` / `confirm_reminder` / `snooze_reminder` — 激活、确认和延期提醒。已移除的提醒无法再次确认或延期，重复延期返回原有的后续提醒。
- `list_tasks` / `cancel_task` — 任务管理
- `show_notifications` / `dismiss_notifications` — Agent 可查看最近 20 条未移除的通知，或清除通知。Web 通知页和 Android 提醒页都可以查看“投递失败”。在提醒卡片或收件箱中，可一键延后 5 分钟，也可按分钟、小时或天自定义时长，最长 365 天。重新安排后，原投递任务保留原有记录。

### 记忆管理（写入）
Web 记忆页可按内容、类型、生命周期状态和固定标记查找历史记忆，按最近更新时间显示最多 100 条匹配项。在「休眠」筛选下，点击仍然有效的记忆旁的「唤醒」，即可让它恢复活跃，重新参与日常对话的记忆召回。

- `remember_or_update` — 记住或更新长期记忆
- `forget_memory` — 遗忘/删除记忆（4 种范围）
- `run_memory_maintenance` — 扫描记忆库健康状态

### 记忆召回（只读）
- `memory_search` — 语义搜索长期记忆
- `memory_timeline` — 获取记忆详情 + 版本历史 + 证据链
- `memory_event_log` — 关键词搜索原始 episodic 事件

### 文件操作
- `safe_delete` — 安全删除（scope 保护、符号链接拒绝）
- `read_text_file` — 读取 ~/Documents 下文本文件
- `read_document` — 提取 TXT/Markdown/HTML/JSON/CSV/TSV/DOCX/PDF 纯文本

### 知识库
- `ingest_document` — 导入文档到知识库
- `search_knowledge` — 搜索已导入文档
- `read_knowledge_chunk` — 从命中处向前或向后读同一文档，返回正文、章节、行号以及可用的页码
- `reindex_document` — 从内容寻址原文重建索引

### 联网研究
- `web_search` — 腾讯云元宝搜索。在后端 `.env` 中填入 `AIIVE_YUANBAO_SEARCH_API_KEY`（API Key，不是 KeyName）；未配置时仅搜索不可用，不影响网页抓取。
- `fetch_web_page` — 带 SSRF、重定向、响应大小限制的网页正文抓取

### 内置 Skills
- `document_processing` — 文档读取、导入、检索与重建
- `web_research` — 多来源网页搜索与正文取证
- `knowledge_base` — 本地持久知识库管理
- `mcp_management` — MCP 搜索、风险规划与沙箱安装

### MCP 集成

Worker 的 `search_mcp` 同时返回官方 Registry 和内置候选。远端检索需要任务网络权限。第一阶段可安装有确定 npm 包版本、stdio 传输且启动配置受支持的候选；其他候选携带不可安装原因。安装前再次核验 Registry 身份，并在隔离目录运行禁用生命周期脚本的 npm 安装。验证和启用分别由 `manage_mcp_capability` 的 verify / enable 操作完成，审批沿用 Capability Broker。启用后通过任务工具检索加载真实 schema，disable 撤下工具，启动时从活动记录恢复注册。动态候选的工具使用仍取决于任务的能力、网络和凭据授权。第三方 npm 进程以服务用户身份运行。

Shell 的默认 cwd 为任务工作区，也可选择明确授权的其他目录。路径策略检查显式参数和重定向目标，识别空设备；这层静态检查不提供操作系统级沙箱。需要隔离不可信命令时应使用独立服务用户或容器。

持久 Worker 按目标动态加载工具和 Skill。任务通过资源请求声明 Workspace，通过 Scope 授权操作，通过验收契约提交可追溯的 Evidence。失败回执支持调整方案，重复失败只阻挡同一 Action 的重放。未知副作用进入对账。详见 [持久任务 Worker](docs/architecture/persistent_worker.md)。
- `search_mcp` — 搜索 MCP 候选服务器
- `install_mcp_sandbox` — 安装到沙箱
- `plan_capability` — 分析目标 → 搜索 → 评估风险 → 生成计划
- `aiive-essentials` — 随应用启用的零下载 stdio MCP（文档提取、网页搜索、网页抓取）

### 自进化
当任务以部分完成或失败结束时，主 Agent 可通过 `get_task_status` 查看仍然存在的能力目录缺口；在用户委托自进化后，将返回的来源 ID 作为 `delegate_task(task_type="self_improvement", capability_gap_task_id=...)` 的参数。修复任务继承原目标、验收条件和缺口证据，重复委派复用同一任务，验证与发布沿用现有槽位流程。

- `create_selfdev_plan` — 生成自进化补丁计划
- `apply_patch_to_inactive_slot` / `promote_slot` / `rollback_slot` — 槽位管理
- `publish_task_pr` / `get_task_pr_status` — 把已验证的自修改提交到 GitHub 草稿 PR，跟进 CI 并在同一分支修复。[发布端配置、旧槽位迁移与按提交部署](docs/architecture/selfdev-github.md)

### 节奏/注意力
- `query_rhythm` / `query_attention` — 节奏摘要与注意力状态

## API 端点（部分）

| 前缀 | 功能 |
|------|------|
| `/api/chat` | 主聊天交互入口（同步 + 流式） |
| `/api/memories` | 记忆 CRUD |
| `/api/tools` | 工具列表与调用 |
| `/api/capabilities` | 能力管理 |
| `/api/mcp` | MCP 安装与冒烟测试 |
| `/api/notifications` | 通知管理 |
| `/api/attention` | 注意力状态 |
| `/api/selfdev` | 自进化操作 |
| `/api/knowledge` | 知识库操作 |
| `/api/skills` | 内置 Skill catalog 与指令详情 |
| `/api/threads` | 线程管理 |
| `/api/agent-tasks/inbox` | 工作四分类收件箱与 cursor 分页 |
| `/api/agent-tasks/{id}/work-view` | 统一安全工作详情 |
| `/api/agent-tasks/{id}/timeline` | 按原始 sequence 增量读取可见事件 |
| `/api/ws` | WebSocket 实时通信 |

## 测试

测试分三层，**全部离线**：不调用真实 LLM / Embedding / MCP 等外部服务，
不需要任何 API Key，也不消耗第三方额度。数据库统一使用 SQLite（由根
`conftest.py` 注入），无需本地 PostgreSQL。

| 目录 | 层级 | 说明 |
|---|---|---|
| `tests/unit/` | 单元 | 独立函数/类/模块的业务逻辑；纯逻辑测试不建库，需要数据库时请求 `db_session` |
| `tests/integration/` | 本地集成 | 多个真实本地组件组合（Worker/Handler/调度/检索/生命周期），共享进程级 SQLite |
| `tests/flow/` | 关键流程 | 跨模块高价值链路（Turn 执行、提醒闭环），外部边界离线模拟 |

```bash
# 默认快速测试（单元 + 关键流程，日常开发用）
python -m pytest tests/unit tests/flow

# 本地集成测试
python -m pytest tests/integration

# 完整测试（全部离线用例）
python -m pytest

# 按模块筛选
python -m pytest tests/unit -k "memory"
python -m pytest tests/unit -k "tool"
```

外部 HTTP 边界（LLM / Embedding）的验证方式为**可控响应替换**：
保留真实的请求构造、响应解析与错误归一化代码，仅替换传输层，
见 `tests/unit/backend/test_llm_client.py` 与 `test_embedding_provider.py`。

### 代码维护记录

2026-11-11：提取共享系统契约与工具事件协议，解除上下文组装器对 AgentGraph 的反向依赖；拆分聊天消息存储、状态映射与工具卡片。详见 [审查与验证报告](docs/audit/2026-11-11_decoupling_review.md)，模块定位见 [代码图谱](docs/CODE_MAP.md)。前端聊天数据回归可运行 `cd frontend && npm run test:chat`。

同日测试修复：Bash 候选增加有效性探测及非默认 Git 安装发现；测试数据库独占创建，避免复用同 PID 残留库。验证结果见上述审查报告的跟进记录。


### P1 统一工作中心（2026-11-12）

Web 与 Android 均支持「聊天委派 → 工作卡片 → 四分类收件箱 → 工作详情 →
审批/回答/修改 → 实时同步 → 获取成果」。Desktop 继续使用 Web UI。两端共享
`shared/work/` 的数据契约、操作分流、同步控制器和文件校验逻辑，各自维护界面。
工作通过 Thread WebSocket 的 `work_changed` 通知失效，再以 REST 快照对齐；普通
执行事件不再生成聊天消息。Android 下载每段最多 1 MiB，完整 SHA256 校验后才允许
Documents 保存或系统分享。运行 `cd frontend && npm run test:work` 验证公共逻辑。

Web 可收藏工作详情地址 `/work?task=<任务 ID>`。从对话打开委派任务、从目标通知点击“打开任务”或在工作列表选择任务时，
地址会更新。重新登录、刷新和浏览器前进或后退都会恢复对应详情。地址以实际部署前缀为准。
Web 与 Android 在切换工作详情时保留列表中已加载的分页结果。

工作详情刷新时会保留能与最新一页接上的已展开文件。若期间新增了整页成果或证据，可以从最新一页继续向前翻阅。

在「成果与证据」中，长报告先显示前 2,000 个字符，点击「继续阅读报告」可分段读到末尾。

成功或部分完成的工作可以从「成果与证据」发起续作。填写修改要求，可选最多五份文本
产物或证据。Agent 可分段读取原报告，参考原工作的风险、待处理事项和选中的材料，把修订内容交付为新的工作报告。续作详情
可返回原工作。第一版使用独立的只读任务范围，支持纯文本、Markdown 和 JSON。

实现契约、选型和具体结果见 [P1 验收报告](docs/reports/2026-11-12_P1_work_center.md)。


## P2 聊天附件（2026-11-12）

Web、Desktop 和 Android 使用同一 `/api/attachments` 与聊天 `attachment_ids` 契约。
支持 PDF、DOCX、TXT、Markdown、HTML、JSON、CSV/TSV，以及 PNG/JPEG/WebP。
可用文件选择器上传，也可在消息框中直接粘贴截图或文件。上传后可预览图片，点击发送才会交给 Agent。单文件默认 20 MiB，单条消息最多 5 个。
上传失败保留输入并可重试，附件卡片随用户消息恢复；原件下载需登录并校验 SHA256。
Android 使用官方 Capacitor Filesystem/Share 保存与分享，Desktop 复用 Web。

配置（`.env`）：

```dotenv
AIIVE_ATTACHMENT_MAX_BYTES=20971520
AIIVE_ATTACHMENT_MAX_COUNT=5
# 仅当主模型确实支持视觉输入时开启
AIIVE_LLM_VISION_ENABLED=false
# 主模型无视觉能力时配置支持图像和 tool calling 的 OpenAI-compatible 模型
AIIVE_VISION_MODEL=
AIIVE_VISION_BASE_URL=
AIIVE_VISION_API_KEY=
AIIVE_VISION_CONTEXT_WINDOW=32768
```

未配置视觉能力时图片上传明确拒绝。独立视觉模型接管包含图片的整轮 Agent 请求，
直接接收多模态输入，避免把不完整图片描述当作原图；需要支持现有工具调用协议。
附件使用现有文档解析器和内容寻址 Object Store，不自动导入知识库。
所有可见聊天附件在后续对话中按原件完整重载，作为不可静默截断的输入进入现有
全局 ContextOverflowPacker；总量超窗会明确报错，请拆分文件或 Forget 不再需要的来源。
这保留完整阅读语义，代价是长对话中反复读取大附件会增加延迟和 Token 成本。

附件记录关联原始 Turn/Event；Forget 立即阻断原件、历史、上下文及读过附件的派生轮次。
被取消的 Turn 附件不再可见。未发送上传 24 小时后、取消附件由每小时任务及上传入口回收，
共享 SHA256 对象按引用计数回收并遵循现有 safe_delete 回收站策略。
原始字节仅在 Object Store 与临时模型请求中存在，不写普通事件/快照/Prompt 日志。
数据库升级使用新增 Alembic head `c4d7e9f1a203`。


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

## 本地备份与恢复

V1 Restic 本机加密备份、每天 03:00 systemd 调度、独立项目恢复演练，见 [操作手册](docs/operations/local-backup.md)。已通过 Ubuntu 容器真实删卷恢复演练，见 [验收报告](docs/reports/2026-11-14_local_backup_restore.md)；systemd 需在服务器部署。
