# AIive Worker 与编程 Agent 的执行链比较

基线 ffb21e6。审查一条从委派到交付的执行路径，结合 12 月 14 日起、记忆修复上线前的六个历史任务。窗口覆盖多个代码版本。只看事件类型、工具定义与调用名、状态、时间、长度及错误类型，不在报告中记录用户正文、命令或凭据。没有重派任务。样本中五条人为取消，一条成功，不能把取消当成失败，也不能推断模型能力排名。

## 先看证据

| 优先级 | 可复核事实 | 可能影响及处理 |
|---|---|---|
| P1 | 七次搜索共声明加载 54 个定义次，按下一次助手决策前的最新 context_updated 核对，均存在。一次任务先加载 8 个，再加载 10 个，工具总数从 34 到 42 再到 50。get_task_pr_status 在第二次搜索后消失，之后仍被调用五次，全部进入执行器。 | 当前任务的能力随着无关搜索变化。支持严格工具列表的模型可能无法再调用，宽松模型则依赖记住参数。优先让加载声明、绑定和实际执行一致。 |
| P1 | 七次省略补丁根目录并使用绝对源码路径的调用全部失败。十二次明确指定开发目录并使用相对路径的调用中十次成功，另两次精确匹配失败。 | 最强的可操作信号。文件工具与 Shell 共用任务工作目录，传入绝对路径时统一解析为根目录加相对路径。匹配失败返回文件、锚点和相邻行，不直接猜测修改。 |
| P1 | 两条助手消息以 length 结束，下一事件均为调用格式错误，分别涉及补丁和 Shell。配置中 Worker 共用 4096 输出上限。 | 检查输出截断和参数解析两种原因。单独设置 Worker 输出预算，截断时让模型分步提交完整的小补丁，避免把未生成完的 JSON 解释成参数用错。样本无法证明原因是模型编码水平。 |
| P1 | Shell 经白名单构造环境，但 [补丁执行器](../../backend/aiive/tools/workspace_files.py) 两个 git apply 子进程仍复制服务环境。 | 接入已有最小环境并验证受管 Git 配置。只确认继承路径，无泄漏证据。 |
| P2 | 420 次 Shell 调用中 154 次回执标注截断，全样本只调用三次 read_task_artifact。两次含 head 管道的退出码为 141。 | 不能断言漏读。失败时优先显示首个具体报错、位置和可续读引用。按实际任务核对是否同一范围反复查询，区分无匹配、管道提前结束和执行失败。 |
| P2 | 这六条任务中没有 context_compacted 记录。样本中一条峰值估计超过 21 万，当前部署配置为 256000 窗口、4096 输出预留、85% 触发。 | 当前触发点约 21.4 万，旧任务不能套用新配置。无摘要事件不代表模型一定关注到早期内容，也不能用它证明压缩导致遗忘。 |
| P2 | 六个样本均没有结构化验收项。主对话 delegate_task 暴露文字标准，但不暴露底层 verification_contract。 | 仅在明确有客观交付物时绑定验证项。报告区分自报、局部通过和完整交付，沿用已有的 PR、附件和部署证据。 |

## 架构差异

1. **工作目录与编辑。** [Codex 的项目说明](https://developers.openai.com/codex/guides/agents-md/) 会在开始前沿目录层次收集。AIive 首轮显式自开发已能加载根说明，普通任务和子任务仍依赖路径触发。[工具参数解析](../../backend/aiive/control/capability_broker.py) 使用进程目录，线上是 /app。[Shell 默认路径](../../backend/aiive/project_paths.py) 是 /source。相同相对路径可能读写不同副本。子任务还会重新构造 initial_input，开发标记没有自然继承。建议用同一任务目录管理文件、Shell、补丁、项目说明和符号导航，子任务只继承工作根及相关说明，权限继续单独判断。
2. **失败恢复。** [Codex 开源补丁匹配](https://github.com/openai/codex/blob/main/codex-rs/apply-patch/src/seek_sequence.rs) 逐步处理空白差异。[Claude Code 编辑](https://code.claude.com/docs/en/tools-reference) 强调读过目标和字符串匹配。AIive [结构化补丁](../../backend/aiive/tools/structured_patch.py) 只接受唯一精确匹配，错误把多种路径问题混在一起。先提供具体差异，仅在唯一且语义明确时放宽尾空格匹配，保留缩进敏感语言的语义。
3. **工具。** [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/tool-search) 将发现的工具保留至发现消息被压缩。[OpenAI 工具搜索](https://developers.openai.com/api/docs/guides/tools-tool-search) 支持常用函数与按命名空间延迟加载的函数共存。这是公开接口的行为，不能据此推定 Codex 内部全部细节。AIive 原策略同时按 16 个动态定义和 36000 字符筛选，搜索与绑定分开计算。任务应独立持有已加载集合，新增搜索使用剩余空间，执行权限与定义可见性分开管理。
4. **长上下文。** [Codex 执行循环](https://openai.com/index/unrolling-the-codex-agent-loop/) 重视稳定前缀和模型支持的压缩。[Claude Code](https://code.claude.com/docs/en/how-claude-code-works) 在窗口趋满时保留关键请求和代码片段。[AIive](../../backend/aiive/task_runtime/compaction.py) 使用增量文本摘要，保护未完成工具批次。每八轮续跑并不自动删消息。系统前缀中的时间、调用数和经验会变化，可能降低缓存命中，不等同于信息丢失。建议把易变状态移到尾部增量，并区分输入压缩、输出截断与首次结果分页。[DeepSeek 工具调用协议](https://api-docs.deepseek.com/guides/thinking_mode/) 还要求保留历史推理字段，现有适配和计数已有对应代码，不宜为了省 token 擅自移除。
5. **任务交接与验证。** [Claude 子代理](https://code.claude.com/docs/en/sub-agents) 和 [Codex 子代理](https://developers.openai.com/codex/subagents/) 可分担独立阅读。AIive 已有独立任务、父子提问、等待与来源引用。继续补充工作目录、当前交付状态和精确文件引用，比增加代理层级更有价值。符号导航已有命令入口，线上 PATH 找到 Python 语言服务器，未找到 TypeScript 语言服务器，项目还可提供本地可执行文件。
6. **状态解释。** [验证器](../../backend/aiive/task_runtime/verification.py) 会检查已声明的证据和明确发布请求。操作执行成功仅表示工具返回了可用结果，PR 查询成功也可能返回 CI 失败。应按交付物是否真的存在、最后提交是否通过来判断任务结果。

## 已实施的工具生命周期

- [任务清单](../../backend/aiive/task_runtime/tool_injection.py) 只保存 ID、定义指纹和使用顺序。搜索只追加，保留前缀。首次发现和重复查询同走一次选择，缓存只复用排名。模型实际接收的定义由清单直接生成，不再做第二轮筛选。每轮按最新授权、可用性和指纹重建，旧 Schema 不会复用。升级前已被挤出的 ID 不会凭空找回。
- 普通搜索用剩余动态工具 token 预算，默认取 Worker 可输入窗口的 10%。可配置的接口函数总数默认 128，包含控制和常驻工具。参考 [Chat Completions 接口](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)，这是兼容默认值，未假设所有模型都限制为 128。原来的单次搜索上限只影响结果数量。
- 已加载、暂未装入和显式换出分别通过 loaded、deferred 和 released 告知模型。仅按 ID 主动加载时允许换出，未使用的候选优先，再按最近使用顺序。定义本身过大可单独超过自动预算，完整请求仍受模型窗口约束。任务清单跨 Run、上下文压缩保留，不要求从摘要推测函数参数。
- 当前 [执行路径](../../backend/aiive/task_runtime/runtime.py) 仍接受已授权的历史名称，允许模型复用已有知识，空间允许时自动补入下一轮。严格接口依赖稳定的函数列表。两者都经过原有策略、参数、指纹、审批和资源检查。没有为 PR 工具添加特例。
- [回归用例](../../tests/unit/backend/test_worker_tool_injection.py) 覆盖两次 8 + 10 个定义、续跑、旧状态、满额后缓存重查、显式换出、指纹失效及权限收窄。覆盖工具机制，不能代替实际模型任务成功率评估。其他各项为独立审查结论。

### 主对话核查

主对话也有独立的同类问题。原代码在同一回合绑定第六个 JSON 转换工具时先注销第一个。线上核查时没有启用的 JSON 转换，无法据此解释历史任务。现在两端共用 [容量和换出逻辑](../../backend/aiive/runtime/tool_bindings.py)，各自管理授权与生命周期。主对话只保留本回合的转换别名，仍然无法通过搜索直接获取 Worker 的 Shell、文件和设备权限。重复搜索未改变清单时无需重新构造工具。[跨两次搜索的主对话用例](../../tests/integration/backend/test_main_agent_acquired_tools.py) 验证先装入一个、再装入五个，然后实际执行第一个。

## 已实施的路径与环境修正

1. 旧版 run_shell() 和 run_shell(cwd=".") 在托管模式下甚至可能落到两个不同的目录。现在 [路径解析](../../backend/aiive/control/capability_broker.py) 在策略、资源锁和执行前使用同一个工作根，省略目录从已注册的参数默认值取得。托管部署从开发仓库开始，其他部署沿用进程目录。绝对路径和桌面节点含义不变。符号导航随 Shell 从同一目录启动。
2. [结构化补丁](../../backend/aiive/tools/structured_patch.py) 允许目录内绝对路径，转换为相对路径后检查重复目标、链接与上级目录。目录外的文件需指定对应目录。精确匹配失败时给出文件名和查询位置，多个匹配时列出候选行号，不自动放宽缩进或写入错误位置。
3. git apply 的预检和写入均使用 Shell 的基础执行环境，不再复制服务端的整个环境。保留安全目录和代理设置。这不构成进程沙箱，仍需用操作系统的权限和文件挂载保护凭据。
4. [覆盖用例](../../tests/unit/backend/test_coding_workspace.py) 在同名部署文件与开发文件之间做区分，并验证子进程收到的环境。没有在生产用户文件上试写，也未重派历史任务。

## 输出截断与输入压缩分开处理

再次核对 268 条助手事件，266 条结束原因为 tool_calls。两条 length 都只有一个调用，分别是 run_shell（输入 78057）和 apply_patch（输入 90688），两条的实际输出都是 4096，均有调用错误。这个样本能解释输出触顶，无法解释全部任务取消。

[公共调用解析](../../backend/aiive/core/function_calling.py) 把 length 或 max_tokens 下的残缺参数标为 output_truncated。流式解析器即使补齐了 JSON 也不执行末尾未确认的调用，保持错误回执与调用 ID 配对，不把半段参数写回上下文。Worker 提示拆成更小的完整步骤。没有产生工具调用的截断回复也获得针对性提示。不增加新的重试循环或无进展判定。

建议线上使用已有的 AIIVE_WORKER_MAX_OUTPUT_TOKENS=16384，沿用仓库示例值和已有配置回归。只调整 Worker，主对话继续使用独立上限。按 256000 的本地窗口计算，输入上限变为 239616，压缩触发点约为 203674。实际发送仍经当前模型服务，参见 [DeepSeek 模型规格](https://api-docs.deepseek.com/quick_start/pricing/)。更高上限可能增加单次最长响应时间与费用，需关注实际用量和耗时。

## 建议验证顺序

优先复现“先查 PR，搜索大量无关工具，再查同一 PR”，跨 Run、压缩和权限变化重复。其次用同一相对路径串联文件读取、补丁、Shell 与 Git diff。最后在相同源码和模型下对照长输出截断与长上下文任务。看目标改动、可消费结果和验收证据，不以读取次数为停止条件。后续如果只有最终模型输入缺少证据，再对单个任务短期开启已有的脱敏请求跟踪。不要长期保存完整上下文。

记忆整理故障属于主对话的历史版本误判，已单独记录在 [记忆生命周期审查](2026-12-26-memory-lifecycle.md)。
