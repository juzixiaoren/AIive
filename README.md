# AIive

AIive 是单用户个人 Agent。它在持续对话中积累可管理的长期记忆，也能在后台执行需要等待、审批或调用外部工具的任务。Web 和 Android 提供聊天、提醒与工作中心。Electron 还可作为经授权的 Desktop Node 执行桌面工作区操作。

## 启动

安装 Docker Compose，从仓库根复制配置并编辑。

~~~bash
cp .env.example .env
~~~

设置数据库密码 AIIVE_POSTGRES_PASSWORD、主模型的 AIIVE_LLM_API_KEY、AIIVE_LLM_BASE_URL 和 AIIVE_LLM_MODEL。更换 AIIVE_DESKTOP_NODE_AUTH_TOKEN 与 AIIVE_TRUSTED_CORE_ADMIN_TOKEN 的开发默认值，保持登录开启。

~~~bash
./scripts/start.sh
~~~

不使用本地 Embedding 时也可运行 `docker compose up -d --build`。Windows PowerShell 可用 `Copy-Item .env.example .env` 创建配置，再运行 Compose。Web 地址为 [http://127.0.0.1:8080](http://127.0.0.1:8080)，首次访问按页面提示设置所有者。部署时自动回收旧镜像、升级、数据卷和备份见 [部署与运维](docs/operations/deployment.md)。

## 主要能力

- 对话支持流式消息、附件、工具审批、取消与重连。
- 持久任务可使用验收契约、执行证据与报告，并由外部事件唤醒。
- Memory 管理长期事实和用户偏好，知识库索引导入文档。普通遗忘只移除长期记忆及检索、图谱等投影，保留聊天、摘要和任务。删除历史和彻底清除需要明确指定范围。
- Agent 按需发现内置工具、Skill、已启用的 MCP 和 Desktop 能力。自进化中心展示经历、反馈与候选工作方法。
- 自开发任务可修改源码、运行验证、提交与推送 Git，也可按要求发起 GitHub PR。使用容器时按[自开发配置](docs/architecture/selfdev-github.md#在-docker-中使用真实仓库)挂载真实仓库。部署使用 PR 合并后的指定提交，经 Supervisor 晋升并支持回滚。

## 开发

~~~bash
python -m pip install -e ".[dev]"
pytest tests/unit tests/flow
pytest tests/integration --ignore=tests/integration/pg
~~~

客户端构建与 PostgreSQL 专项见 [验证指南](docs/guides/FEATURE_VERIFICATION_GUIDE.md)。实现入口见 [代码图谱](docs/CODE_MAP.md)，完整导航见 [文档索引](docs/README.md)。
