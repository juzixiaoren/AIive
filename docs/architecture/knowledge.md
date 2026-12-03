# Knowledge 架构

Knowledge 将持久原文和派生索引分开管理。摄取、读原文和重索引可通过 HTTP 或对应工具调用，共用 [KnowledgeIngestor](../../backend/aiive/knowledge/ingestor.py)。

## 原文与版本

摄取读取文件字节并检查格式，以 SHA-256 写入对象存储的 `knowledge-documents` bucket。内容相同的对象复用同一地址，对象写入使用同目录临时文件和原子替换。`Document` 保存对象引用、原文哈希、大小、MIME 类型、来源路径和文档状态。来源路径供溯源及文件版本关联。`read_source()` 检查来源可见性并校验对象内容，`reindex()` 使用校验后的持久字节重建。

同一路径导入新内容时，旧活跃版本先标记 `superseded`，再登记新版本；内容回退时可复活对应哈希的历史记录。数据库以部分唯一索引约束同路径的活跃版本。数据库事务失败后可能留下未引用对象，由维护任务重新核查并清理。历史记录缺少持久对象时标为 `source_unavailable`，需要重新导入仍可用的原文。

## 从 Block 到 Chunk

[blocks.py](../../backend/aiive/knowledge/blocks.py) 把 Markdown、DOCX、HTML、PDF、表格和源码等输入统一解析为 Block。Block 包含正文、类型、标题路径、章节标识与行号或页码。标题栈用于展示和章节归属。同一路径的重复章节按文档内出现顺序生成不同 `section_id`，同一原文重建得到同一标识。PDF 保留页码。结构解析异常时可读正文回退到文本 Block，格式不支持或正文不可读时报告读取错误。

[chunker.py](../../backend/aiive/knowledge/chunker.py) 当前使用 `structure_recursive_v4`，解析器版本为 `structure_v2`。递归切分先按 Section 隔离，再按 Block 装箱。超长文本用句子、标点、字符窗口逐级拆分。默认 token 预算为目标 450、上限 700、短块下限 100、重叠 60。代码优先保留顶层定义，必要时按行或字符窗口拆分。超长表格按行、单元格拆分，可在预算内补上表头。文本重叠限于同 Section，复制表头或重叠前缀占上下文预算，来源行号和页码只覆盖保留的原文片段。

## 数据与向量投影

`Chunk` 保存原文展示文本、文档内序号、结构类型、标题路径、`section_id`、来源行页范围、token 估计、解析和切分版本及 Embedding 输入哈希。[embedding_input.py](../../backend/aiive/knowledge/embedding_input.py) 按 `title_context_v1` 将文档标题、章节路径和正文拼成 Embedding 输入，对完整输入计算哈希。展示、引用和词法检索使用 Chunk 正文。

[chunk_vectors.py](../../backend/aiive/knowledge/chunk_vectors.py) 从 Chunk 生成 `knowledge_chunk_vectors` 派生投影，检索命中后回表取正文。向量新鲜度检查包含当前模型、Embedding 输入哈希和模板版本。文档和 Chunk 另存解析与切分版本。原文相同但解析或切分规则改变时，重复导入或维护会从原文重建 Chunk。模板、标题或模型改变时，维护可刷新向量投影。删除或取代文档时清理旧分块与向量。向量刷新失败时保留可用的词法索引，由维护补齐。

## 检索、维护与 Forget

`GET /api/knowledge/search` 由 `search_chunks()` 执行。词法候选按分词匹配与命中覆盖度排序，向量可用时两路用 RRF 去重融合。向量关闭、模型不可用或投影无效时保留词法结果。有限的邻接扩展只在同一文档、同一 `section_id` 内读取 Chunk。取代、删除和来源被屏蔽的文档不进入结果。

`GET /api/knowledge/maintenance` 返回只读扫描报告。调度器或 `POST /api/knowledge/maintenance` 可入队 `knowledge_maintenance`。 [maintenance.py](../../backend/aiive/knowledge/maintenance.py) 检查缺失原文、过期切分、重复或孤儿分块、缺失与过期向量以及孤儿对象。 [Handler](../../backend/aiive/worker/handlers_knowledge.py) 分批提交修复，可重试或续跑，无进展时保留未修复项。手动 `POST /api/knowledge/{document_id}/reindex` 直接从持久原文重建。

原文访问和检索使用来源可见性检查。Forget 先屏蔽选中的来源及对应的派生知识，随后擦除命中范围的 Chunk、向量与对象引用，并核对残留。共享对象在失去最后一个有效引用后才可清理。细节见 [Forget 内容矩阵](forget_content_matrix.md)。
