# 功能验证

## 本地开发

~~~bash
python -m pip install -e ".[dev]"
pytest tests/unit tests/flow
pytest tests/integration --ignore=tests/integration/pg
~~~

单元测试验证独立契约，流程测试验证跨模块路径。离线集成使用真实的本地 SQLite、对象文件或 Git 仓库。用 `--durations=15` 定位耗时，使用 `bash scripts/check_single_file_tests.sh` 排查文件顺序依赖。CI 的手动运行也可选择逐文件隔离诊断。

## PostgreSQL 与迁移

~~~bash
AIIVE_PG_TESTS=1 pytest tests/integration/pg --durations=10
~~~

Docker 可用时夹具创建临时 PostgreSQL。`AIIVE_PG_TEST_URL` 仅可指向可清空的专用库。真实 BM25 需要 `aiive-pg-bm25:pg16` 镜像或装有 pg_search 的独立 `AIIVE_PG_BM25_URL`。专项验证包含事务、锁、Forget、Action 恢复和旧 Goal 迁入后唤醒。CI 同一 PostgreSQL 服务内另建空库执行 `alembic upgrade head` 和 `alembic check`。

## 客户端与部署

~~~bash
npm --prefix frontend ci
npm --prefix frontend run build
(cd frontend && node --test scripts/*.mjs)
npm --prefix apps/desktop run test:node-host
./scripts/build-app.sh android debug
~~~

CI 的 Android 候选验证包含 Capacitor 同步、TypeScript、Vite 和 Gradle APK 编译。Desktop Node 验证路径授权、互斥、持久日志和实际取消。Compose 冒烟验证启动、Web 和迁移，并重建后端容器检查对象和认证密钥持久化。自开发发布测试使用本地 Git 仓库、真实安全门与 Supervisor 候选进程。
