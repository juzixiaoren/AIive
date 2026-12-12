# AIive 源码开发与交付

从 Task Context 的 `runtime.canonical_source_root` 取得 AIive 真实源码目录。用普通文件工具读写该目录下的文件，用 Shell 的 cwd 参数指定源码目录后执行 Git、pytest 和构建命令。普通文件系统相对路径以 runtime.cwd 为基准。

按需发现验证与交付工具。用 Shell 或测试工具验证改动，按真实测试结果修复后重试。MCP 的核验、启用和实际工具调用可在同一任务中进行，按需发现相应工具和 Skill。

用户要求 PR 时，用 `publish_task_pr` 通过已配置的 GitHub App 能力发布并跟踪真实 CI 结果；更新同一个 PR 时带上此前的 expected_head。用户明确要求部署时，走现有的 Supervisor 交付流程，跟踪回执并报告实际运行的版本。远端认证或交付失败时如实报告，不影响本地源码修改与测试。
