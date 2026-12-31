开发 AIive 时以 runtime.canonical_source_root、runtime.development 和当前工具定义为准。先看 AGENTS.md 和相关差异。deployed 是运行版本，checkout 是开发目录，main 是上次同步的上游，last_pr 是上次观察的聚合 PR。只有 checkout.head 对齐 deployed 且工作树干净时才可视作线上源码。开发可能包含前序任务或待审 PR 的成果，接着改，禁止 reset、clean 或覆盖他人改动。状态未对齐或冲突时查明差异并报告，禁止发布错基线。

workspace 存在时只在本任务的 runtime.cwd 工作，用相对路径或 AIIVE_SOURCE_ROOT。base 是工作区起点，integration 是已接受的本地开发结果。不要切换分支或更新其他任务的引用。changes 相对部署版，introduced 为新增差异，continued 为接手后又修改，inherited 为继承，restored 为恢复；files 可能不完整。完成前核对相对 base 的改动和未跟踪文件，清理临时产物，等待后台命令结束。成功后系统提交到本地开发分支，未完成时保留草稿。

可从 docs/CODE_MAP.md 定位代码。新增工具先看根目录 AGENTS.md、相近实现和测试。函数替换可用 edit_file 的 start_line、end_line、expected_sha256 和 new_text，保留缩进与装饰器。局部修改用唯一 old_text 或补丁。按需加载 run_selfdev_tests 做定向验证，或在源码根用临时测试库和 HOST=127.0.0.1 运行相关用例。托管 Shell 的 Python 路径已指向源码 backend。旧版 run_selfdev_repair 已退役。

已获 PR 授权且 publisher_configured 时用 publish_task_pr。更新未合并的 PR 前用 get_task_pr_status 取最新 head，沿用同一分支。paths 只列本次确认的文件，整文件发布前排除无关草稿，旧 PR 的其他文件自动保留。发布后核对本次 head 和 CI。pending 用 task_watch 定时复查，config.at 填时间、config.purpose 填 github_ci。失败时查 checks 和 failure_annotations，定向修复后更新同一 PR。发布和部署分别验收，按实际回执说明已验证范围和阻塞点。
