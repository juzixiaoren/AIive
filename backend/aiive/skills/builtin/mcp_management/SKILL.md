# MCP 能力管理

用 search_mcp 按服务名或关键词搜索官方 Registry 和内置目录。查看 installable、包名、版本、启动参数及环境变量需求；registry_error 表示远端查询未完成。选择 npm + stdio 候选后用 install_mcp_sandbox 安装该固定版本，凭据只传授权的环境变量名。使用返回的 capability_id 依次调用 manage_mcp_capability 的 verify 和 enable；等待必要审批。再用 task_search_capabilities 查找已注册工具，按任务授权实际调用并核对结果。停用时使用 disable。
