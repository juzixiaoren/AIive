# ADR 0001 · 技术栈

状态：已采纳，按当前实现更新。

AIive 的前台与 Worker 共用 Python Runtime。FastAPI 提供 HTTP、SSE 和 WebSocket，Pydantic 校验边界输入，LangGraph 编排共享执行图。SQLAlchemy、psycopg 和 Alembic 管理 PostgreSQL 主库及迁移。PostgreSQL Outbox 用于持久后台工作。

原始对象保存在本地文件对象存储。pgvector 和 pg_search 提供可选向量和 BM25 索引，索引可按来源重建。SQLite 用于隔离的本地测试和候选评估。主运行库使用 PostgreSQL 的事务及锁。

Web 使用 React、TypeScript、Vite 与 Tailwind CSS。Android 通过 Capacitor 共享前端协议，Electron 的独立角色见 [ADR 0002](0002-electron-desktop-node.md)。
