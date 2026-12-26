# Worker 执行链审查 · 暂停记录

基线 ffb21e6。按用户要求暂时转入记忆故障。历史任务早于当前部署，不能据此计算当前版本失败率，也不能把人为取消视为执行失败。

- 本地文件工具按进程工作目录解析路径，托管 Shell 省略 cwd 时使用开发目录。结构化补丁要求目录和相对路径分开填写。历史样本中使用绝对源码路径的 7 次补丁全部失败，独立指定源码目录并使用相对路径的 12 次有 10 次成功。另两次未满足唯一精确匹配条件。优先统一工作目录和路径契约。见 [路径解析](../../backend/aiive/control/capability_broker.py)、[补丁](../../backend/aiive/tools/structured_patch.py)。
- [常驻工具](../../backend/aiive/task_runtime/tool_injection.py)已有文件和 Shell 操作。动态加载按数量和字符预算筛选。尚未证明历史失败由工具消失引起。对照 [Claude 工具发现](https://code.claude.com/docs/en/agent-sdk/tool-search)，需进一步检查搜索结果与下一轮实际绑定的差异。
- 每八轮会续跑，检查点与摘要分开。近期样本没有 context_compacted 事件，不能直接归因于摘要丢失。任务时间、累计用量等每轮变化的内容位于系统前缀，值得结合 [Codex 循环与缓存](https://openai.com/index/unrolling-the-codex-agent-loop/) 排查成本。后续继续检查输出续读、编辑失败恢复和交付验证。
- [补丁执行器](../../backend/aiive/tools/workspace_files.py) 仍复制整个服务环境给 git apply 子进程，未沿用 worker_subprocess_env。已确认继承路径，未发现泄漏证据。
