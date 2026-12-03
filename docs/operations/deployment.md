# 部署与运维

## 服务与配置

从仓库根配置 `.env` 后执行 `./scripts/start.sh` 或 `docker compose up -d --build`。Compose 启动 PostgreSQL 16、FastAPI 和 nginx Web。PostgreSQL 与 Web 仅绑定宿主机回环地址，Web 监听 8080 并反代 API 和 WebSocket。远程访问使用 HTTPS 反向代理并转发 WebSocket Upgrade。核对 `.env.example` 中的数据库密码、模型参数、管理与 Desktop token，以及 CORS 设置。

本地向量召回用 `scripts/start.sh` 准备 TEI 模型并启用 `local-embedding` 配置。通过 `scripts/embedding_model.sh status` 检查模型缓存。远端 Embedding 使用 `AIIVE_EMBEDDING_PROVIDER=openai_compatible` 及对应端点、模型和密钥。更换向量模型或维度前，先确认当前数据库结构及投影重建策略。

## 数据、升级与恢复

Compose 用命名卷保存 PostgreSQL 与后端 `AIIVE_DATA_DIR`。后者包含对象、认证密钥、索引与运行状态。升级前备份并停止旧 Worker，启动新版本后由 lifespan 执行 Alembic。生产升级须保留数据卷。指定提交部署和回滚见 [SelfDev 发布](../architecture/selfdev-github.md)，数据库回退使用升级前备份，步骤见 [备份与恢复](local-backup.md)。

~~~bash
docker compose ps
docker compose logs --tail=100 backend
docker compose exec backend curl -fsS http://127.0.0.1:8000/health
docker compose exec backend alembic current
docker compose exec backend python -m aiive.memory.bm25_maintenance status
~~~

BM25 使用镜像中的 pg_search。扩展或索引缺失时检索可降级为词法并报告状态。升级旧卷时 PostgreSQL 入口会补齐预加载配置。任务显示对账时，先检查原执行节点和回执，再通过工作中心确认结果。
