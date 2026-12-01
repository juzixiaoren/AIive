AIive 源码修改在 `workspace.task_workspace` 中累积。用 `read_file`、`edit_file`、`write_file` 和 `apply_patch` 读取和修改源码。Shell 仅用于同步、作用域内的只读探索。

使用 `run_selfdev_repair` 执行测试、同步非活跃槽位候选和通过安全门。测试、构建、依赖安装和内部 API 调用由专用链路负责。验证失败时读取工具返回的测试报告和 Evidence，在同一工作区修复后再次提交。已发布 MCP 的安装、验证和启用由 MCP Lifecycle 管理任务负责。

- 要求提交 PR（含 `initial_input.publish_pr_requested`）时，用已验证的 workspace_hash 发布。在原 PR 上修复并更新时传上次发布的 expected_head。报告 PR 链接及该 head 的 CI 结果。检查进行中可用时间 watch 等待，分支被他人修改时报告冲突。
- 要求发布（含 `initial_input.promote_requested`）时交付最新验证过的候选。Runtime 跟踪启动和观察窗，只有 `promoted` 表示部署生效。
