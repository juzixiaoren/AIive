"""AIive 测试套件根 conftest：隔离进程数据库并清理测试文件。

职责（必须在导入任何 aiive 模块之前完成）：

1. 统一数据库：所有测试一律使用进程级 SQLite 文件库，消除对本地 PostgreSQL
   的外部依赖，保证任何机器、任何 CI 环境下都能以相同方式运行同一套测试。
2. 统一开关：SQLite 不具备 pgvector，故强制关闭记忆向量能力；其余 AIIVE_*
   配置仍从仓库根 .env 读取，保持与生产默认值一致。
3. 结束时关闭会话并删除进程数据库，在清理失败时使测试失败。

本文件位于仓库根，对 tests/ 下全部层级（unit / integration / flow）生效。
"""
from __future__ import annotations

import atexit
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent

# ── 1. 环境变量：先于任何 aiive 导入 ──────────────────────────────────────


def _load_dotenv() -> None:
    """从仓库根 .env 加载 AIIVE_ 前缀配置，供依赖真实配置的测试使用。

    刻意不加载 DATABASE_URL：数据库由本文件统一指定为 SQLite，避免本机
    Postgres 实例的脏数据影响测试结果。
    """
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if key.startswith("AIIVE_") and key not in os.environ:
                os.environ[key] = value


_load_dotenv()

# 独占创建并加随机后缀：PID 会复用，不能重用异常退出进程留下的旧 schema。
# 同进程多会话仍共享同一文件，不同测试进程互不干扰。
_test_db_fd, _TEST_DB = tempfile.mkstemp(prefix=f"aiive_test_{os.getpid()}_", suffix=".db")
os.close(_test_db_fd)
_TEST_DB_NAME = Path(_TEST_DB).name
_CLEANUP_SUCCEEDED = False


@atexit.register
def _cleanup_test_db() -> None:
    """先释放本进程的 Session/连接池，再删除唯一的进程测试库。"""
    global _CLEANUP_SUCCEEDED
    if _CLEANUP_SUCCEEDED:
        return
    target = Path(_TEST_DB)
    resolved = target.resolve()
    if (resolved.parent != Path(tempfile.gettempdir()).resolve()
            or resolved.name != _TEST_DB_NAME):
        raise RuntimeError(f"Unexpected process test database: {target}")
    # 不导入尚未加载的应用模块，防止纯收集/配置失败时初始化其他数据库。
    database = sys.modules.get("aiive.db.base")
    if database is not None:
        from sqlalchemy.orm import close_all_sessions

        close_all_sessions()
        database.engine.dispose()
    target.unlink(missing_ok=True)
    _CLEANUP_SUCCEEDED = True


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus) -> None:
    """fixture teardown 后验证清理；失败必须使 pytest 非零退出并留下报告。"""
    report = {
        "pid": os.getpid(), "process_database": _TEST_DB,
        "test_exitstatus": int(exitstatus), "status": "failed",
    }
    try:
        _cleanup_test_db()
        report["exists_after_cleanup"] = Path(_TEST_DB).exists()
        if report["exists_after_cleanup"]:
            raise RuntimeError("Process test database still exists after cleanup")
        report["status"] = "cleaned"
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    configured = os.environ.get("AIIVE_TEST_CLEANUP_REPORT_ROOT")
    report_root = Path(configured) if configured else ROOT / "tests/artifacts/validation/cleanup"
    destination = report_root / str(os.getpid()) / "cleanup_report.json"
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as error:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print(f"ERROR: Cannot write cleanup report: {error}", file=sys.stderr)
    if report["status"] != "cleaned":
        print(f"ERROR: Process database cleanup failed: {report.get('error')}; report={destination}", file=sys.stderr)


os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB}"
# pgvector 为 PostgreSQL 专属能力，SQLite 下必须关闭，否则 Settings 校验直接失败
os.environ["AIIVE_MEMORY_VECTOR_ENABLED"] = "false"
# 认证默认开启，但既有用例都以匿名方式调用 API；测试层统一关闭，
# 认证行为由 tests/unit/backend/test_auth.py 显式打开 settings.aiive_auth_enabled 验证。
os.environ["AIIVE_AUTH_ENABLED"] = "false"

# ── 1.5 进程级测试库建表 ──────────────────────────────────────────────────


@pytest.fixture(scope="session", autouse=True)
def _prepare_process_test_db() -> None:
    """为进程级 SQLite 测试库建表（每个 pytest 进程只建一次）。

    单元/流程层中刻意不请求 db_session 的用例（例如需要让生产代码自开会话
    提交的场景）会经 SessionLocal 回落到本库，因此这里必须保证表结构存在；
    集成层夹具在每个用例前清空数据。
    """
    from aiive.db.base import create_all

    create_all()
