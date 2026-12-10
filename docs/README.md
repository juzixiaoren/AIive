# AIive 文档

| 主题 | 入口 |
| --- | --- |
| 产品与启动 | [项目 README](../README.md) |
| 入口和调用链 | [代码图谱](CODE_MAP.md) |
| 审查与改进 | [Worker Harness 重构审查报告（2026-12-05）](reviews/2026-12-05-agent-review.md) · [提示词/工具同步与 Worker 循环审查（2026-12-07）](reviews/2026-12-07-prompt-tool-sync-and-worker-loop-review.md) |
| 统一 Agent Runtime、Harness、任务与历史恢复 | [持久任务 Agent](architecture/persistent_worker.md) |
| HTTP 与持久对象 | [接口与数据契约](architecture/interfaces.md) |
| 工具协议和能力生命周期 | [Agent 工具契约](architecture/agent_tool_contract.md) · [能力生命周期](architecture/capability_生命周期.md) |
| 经历、反馈、工作方法和恢复轨迹 | [Experience](architecture/experience_self_evolution_v1.md) |
| Memory、知识库、Forget 与保留 | [记忆与 Forget](architecture/memory_and_forget.md) · [Knowledge 架构](architecture/knowledge.md) · [Forget 内容矩阵](architecture/forget_content_matrix.md) · [BM25 召回](architecture/memory_retrieval_bm25.md) |
| 定向验证、PR 与提交部署 | [SelfDev GitHub 发布](architecture/selfdev-github.md) |
| 运行与恢复 | [部署与运维](operations/deployment.md) · [备份与恢复](operations/local-backup.md) |
| 客户端 | [Android](guides/ANDROID_APP.md) · [Desktop](guides/DESKTOP_APP.md) |
| 工程实践 | [编码规范](guides/编码规范.md) · [验证指南](guides/FEATURE_VERIFICATION_GUIDE.md) |
| 决策和证据 | [技术栈](adr/0001-tech-stack.md) · [Desktop Node](adr/0002-electron-desktop-node.md) · [持久 Task](adr/0003-persistent-agent-task-runtime.md) · [历史档案](archive/README.md) |
