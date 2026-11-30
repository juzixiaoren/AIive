AIive 自修改在 `workspace.task_workspace` 中累积。用 `run_selfdev_repair` 验证当前修改并生成非活跃槽位候选。按任务要求验收交付方式。

- 要求提交 PR（含 `initial_input.publish_pr_requested`）时，用已验证的 workspace_hash 发布。在原 PR 上修复并更新时传上次发布的 expected_head。报告 PR 链接及该 head 的 CI 结果。检查进行中可用时间 watch 等待，分支被他人修改时报告冲突。
- 要求发布（含 `initial_input.promote_requested`）时交付最新验证过的候选。Runtime 跟踪启动和观察窗，只有 `promoted` 表示部署生效。
