# MCP 能力管理

1. 用 `search_mcp` 搜索 Official MCP Registry、npm Registry、GitHub 和 Builtin。知道 npm 发布版本时，传 `npm_package="name@exact-version"`，例如 `@scope/package@1.2.3`。
2. 逐个查看 `sources` 的 `status`、`error` 和 `truncated`。`partial` 表示仍有未检索内容或有查询失败，`failed` 表示查询失败且无有效结果。只有 `no_matches` 表示该来源完整搜索后无候选。`ok` 表示完整搜索且有可安装候选，`unsupported` 表示有候选但均不可安装，`not_requested` 表示未查询。出现 `omitted_candidates` 或缺少启动参数时，用 `read_task_evidence` 查看完整结果。
3. 选择 `installable=true` 的候选，并查看 `install_reason` 和 `required_env`。`required_env` 列出候选声明的环境变量名。仅将其中已获授权的变量名传入 `env_keys`。确认服务本身无需凭据时可传空列表。
4. 调用 `install_mcp_sandbox`，从同一个候选复制 `name` 到 `candidate_name`，并传其 `version`。`registry:`、`npm:` 和 `github:` 候选必须将 `descriptor_hash` 传为 `candidate_descriptor_hash`。`registry:` 还必须传候选的 `registry_version`。这是服务器发布版本，`version` 则是 npm 包版本。身份校验失败时重新搜索并复制最新字段。
5. 获得所需审批后，用安装返回的 `capability_id` 依次调用 `manage_mcp_capability` 的 `verify` 和 `enable`。`verify` 确认协议启动和工具发现。再用 `task_search_capabilities` 发现真实注册的工具，按 Task Scope 调用并核对结果。需要停用时执行 `disable`。
