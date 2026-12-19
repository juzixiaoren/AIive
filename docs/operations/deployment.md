# 部署与运维

## 服务与配置

从仓库根配置 `.env` 后执行 `./scripts/start.sh` 或 `docker compose up -d --build`。Compose 启动 PostgreSQL 16、FastAPI 和 nginx Web。PostgreSQL 与 Web 仅绑定宿主机回环地址，Web 监听 8080 并反代 API 和 WebSocket。远程访问使用 HTTPS 反向代理并转发 WebSocket Upgrade。核对 `.env.example` 中的数据库密码、模型参数、管理与 Desktop token，以及 CORS 设置。

本地向量召回用 `scripts/start.sh` 准备 TEI 模型并启用 `local-embedding` 配置。通过 `scripts/embedding_model.sh status` 检查模型缓存。远端 Embedding 使用 `AIIVE_EMBEDDING_PROVIDER=openai_compatible` 及对应端点、模型和密钥。更换向量模型或维度前，先确认当前数据库结构及投影重建策略。

## 部署时回收磁盘空间

在使用 systemd 的 AIive 专用 Linux 主机上，以下步骤只需安装一次。要求 Python 3.11+、本机 Docker 和支持 `--min-free-space` 的 Buildx。默认 Compose 项目名为 `aiive`。其他项目名在安装前给服务的 ExecStart 追加 `--project 项目名`。共享 Docker 主机请去掉服务中的 `--cache`，因为构建缓存由整个构建器共享。

~~~sh
# 在已审阅的仓库根执行。第一条只预览。
sudo python3 -I scripts/deploy/cleanup.py --cache
sudo install -D -m 0644 scripts/deploy/cleanup.py /usr/local/lib/aiive/deploy-cleanup.py
sudo install -m 0755 scripts/deploy/compose.sh /usr/local/sbin/aiive-compose
sudo install -m 0644 deploy/systemd/aiive-image-cleanup.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start aiive-image-cleanup.service
sudo systemctl enable --now aiive-image-cleanup.timer
~~~

升级清理程序时重复安装。宿主机服务执行独立安装的脚本，Worker 和后端均无需挂载 Docker 套接字。安装后，`scripts/start.sh` 和 `sudo aiive-compose up -d --build --wait` 在部署前后触发清理。使用后者时沿用原部署命令的项目名、全部 `-f` 文件、构建上下文与环境设置。调用者需要启动该 systemd 服务的权限。原生 `docker compose` 跳过同步清理，定时器在开机后及每次清理结束约 15 分钟后巡检。若清理失败，部署命令仍会执行。

- 仅处理指定 Compose 项目下的 backend 和 frontend。服务需有唯一运行实例，有健康检查时须通过。保留 `deploy-current`、`deploy-previous` 两个镜像标签。首次运行优先从最近构建的 rollback 标签初始化上一版。回滚数据库仍需使用独立备份。
- 保留所有容器引用的镜像（包括已停止的容器）、构建未满 24 小时的镜像和自定义标签。仅清理无标签镜像、短或完整提交号以及 rollback、staged、pending 前缀加提交号的旧镜像。额外保留某版可给它添加自定义标签，例如 `docker tag aiive-backend:deploy-previous aiive-backend:keep-manual`。
- 启用 `--cache` 时，Docker 分区可用空间低于 6 GiB 才尝试回收超过 24 小时未使用的构建缓存。空间目标不保证一定达到。不会删除容器、卷、部署备份、源码或用户数据。
- 使用 `sudo journalctl -u aiive-image-cleanup.service -n 50` 查看操作和空间变化。暂停巡检用 `sudo systemctl disable --now aiive-image-cleanup.timer`，部署钩子仍有效。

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
