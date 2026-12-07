# AIive 候选源码交付

先查看 Task Context 的 project_resources、workspaces 和 desktop_workspaces，调查 AIive 源码入口、当前范围和已有工作区。从相同入口、注册表和适配器追踪原问题，并检查等价能力。

没有工作区申请或选定桌面设备时，获授权且含 Git 元数据的规范项目可在符合条件的本地项目操作中自动选择候选。用只读工具访问已发现的规范源码绝对路径可尝试触发初始化，也可通过 task_request_workspace 申请隔离工作区。已有工作区申请时，以其回执为准。初始化失败时按回执检查授权、隔离方式和资源，尝试可行的替代方案。条件未变且明确被拒绝时停止重复申请。

修改受保护源码前，在 Task Context 或申请结果中确认工作区回执为 status=ready、protected_source=true、isolation=git_worktree，且具有有效 path。用 `read_file`、`edit_file`、`write_file` 或 `apply_patch` 在该候选内读写。在支持隔离的部署上，用 Shell 在候选内运行 Git、测试和构建。按需发现验证与交付工具，用 `run_selfdev_repair` 对最新内容运行测试并同步非活跃候选槽。验证失败时根据测试证据修复后重试。

使用原任务受阻步骤验收候选。涉及付款、发送或下单时使用预览或替身验证。MCP 的核验、启用和实际工具调用可在同一任务中进行，按需发现相应工具和 Skill。

用户要求 PR 时，用本次通过验证的工作区 Hash 发布。更新同一个 PR 时提交此前的 expected_head。用 \`get_task_pr_status\` 查询当前 head 的 CI，需要时用时间 watch 等待。用户明确要求部署时，提交当次验证的候选，跟踪 Supervisor 回执，报告实际运行的版本。
