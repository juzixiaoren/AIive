# AIive 候选源码交付

从任务的相同入口、注册表和适配器追踪原问题。先检查等价能力。从 project_resources 发现 AIive 项目。首次访问规范源码绝对路径或调用 SelfDev 能力时，Runtime 准备同一个隔离候选。工作区的保护标记和候选回执见 Task Context。用 \`read_file\`、\`edit_file\`、\`write_file\` 或 \`apply_patch\` 修改隔离副本。在支持隔离的部署上，用 Shell 在候选内运行 Git、测试和构建。用 \`run_selfdev_repair\` 对最新内容运行测试并同步非活跃候选槽。验证失败时根据测试证据修复后重试。

使用原任务受阻步骤验收候选。涉及付款、发送或下单时使用预览或替身验证。MCP 的核验、启用和实际工具调用可在同一任务中进行，按需发现相应工具和 Skill。

用户要求 PR 时，用本次通过验证的工作区 Hash 发布。更新同一个 PR 时提交此前的 expected_head。用 \`get_task_pr_status\` 查询当前 head 的 CI，需要时用时间 watch 等待。用户明确要求部署时，提交当次验证的候选，跟踪 Supervisor 回执，报告实际运行的版本。
