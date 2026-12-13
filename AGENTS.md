# AIive 交付规则

- 完成并验证代码修改后，提交当前任务的改动，并将其合入远端 `main`，无需再次确认。
- 合并前同步远端 `main`，使用普通推送或仓库允许的 PR 合并流程，遵守分支保护和必需检查。
- 当次用户指令指定其他目标分支或交付方式时，以当次指令为准。

## 新增内置工具的最短路径

普通函数型工具可以先写实现和一个离线测试，再按下面的入口接入。只需定位对应符号，遇到具体契约问题时再追踪执行器。

1. 在 `backend/aiive/tools/` 下参考 `builtin_basic.py` 的 `EchoTool`。继承 `aiive.tools.base.BaseTool`，用 `@override` 实现 `_run(self, ...)`，参数名和注册表保持一致。
2. 在 `tools/builtin_tools.py` 导入类，参照 `"echo"` 在 `register_builtin_tools` 的列表中添加 `(能力 ID, 类, 描述, 参数字典, 风险等级, 是否写外部世界, 能否删除)`。无参用 `{}`。网络工具还需填入 `network_capabilities`，有外部副作用的工具检查 `external_effect_modes`。
3. 将同一 ID 加到 `backend/aiive/tool_discovery/builtins.py` 的 `_GROUPS` 对应分组，例如网页读取属于 `web`。仅添加搜索别名不能完成注册。
4. 在 `tests/unit/backend/` 通过 `aiive.tools.registry.get_tool_registry().get(能力 ID)` 取到实际工具，断言非空并验证行为。网络请求用 mock。仓库根运行 `PYTHONPATH=backend python -m pytest -q tests/unit/backend/test_具体工具.py`（Linux），提交前用 `git diff --check` 和 `git status --short` 检查范围。
