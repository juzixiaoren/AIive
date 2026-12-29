const names: Record<string, string> = {
  read_file: "读取文件", read_text_file: "读取文本", search_files: "搜索文件", list_files: "查看目录",
  run_shell: "运行命令", shell_session: "查看终端", write_file: "写入文件", edit_file: "编辑文件",
  apply_patch: "修改代码", safe_delete: "删除文件", search_tools: "查找工具", search_mcp: "搜索 MCP",
  publish_task_pr: "提交拉取请求", get_task_pr_status: "查看 PR 和 CI", read_task_artifact: "查看产物",
  read_task_evidence: "读取执行结果", list_task_files: "查看任务文件", web_search: "搜索网页",
  fetch_web_page: "阅读网页", http_request: "发送请求", history_search: "搜索对话", forget: "整理记忆",
  create_task: "创建任务", get_task_status: "查看任务", read_document: "阅读文档",
};

export function toolLabel(name: string) {
  return names[name] || name;
}
