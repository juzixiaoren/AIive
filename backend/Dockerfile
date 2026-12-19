FROM node:22-bookworm-slim AS node_runtime
FROM python:3.12-slim

WORKDIR /app
ENV AIIVE_SOURCE_ROOT=/app AIIVE_SLOTS_ROOT=/app/.data/slots AIIVE_RUNTIME_DIR=/app/.data/runtime
COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node_runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm

# 构建期镜像源：默认国内镜像（本地与国内服务器），CI 用 build-arg 切到官方源。
# 境外 runner 访问国内镜像会因跨境网络超时导致 docker compose build 失败。
ARG APT_MIRROR=mirrors.aliyun.com
ARG PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple/

# 编译工具：部分 Python 包可能在本机构建；含 curl 便于排查
# 先将 apt 源切换到国内镜像（避免 deb.debian.org 在国内拉取超时）
RUN if [ "$APT_MIRROR" != "deb.debian.org" ]; then \
        sed -i "s#deb.debian.org/debian#$APT_MIRROR/debian#g" \
            /etc/apt/sources.list /etc/apt/sources.list.d/*.sources 2>/dev/null || true; \
    fi; \
    apt-get update && apt-get install -y --no-install-recommends \
    build-essential gcc curl bash git openssh-client ripgrep bubblewrap \
    && rm -rf /var/lib/apt/lists/*

# Keep the dependency layer shared across releases that only change source.
COPY pyproject.toml ./
RUN python -c 'import tomllib; p = tomllib.load(open("pyproject.toml", "rb"))["project"]; print(*p["dependencies"], *p["optional-dependencies"]["dev"], sep="\n")' > /tmp/aiive-requirements.txt \
    && pip install --no-cache-dir -i "$PIP_INDEX_URL" -r /tmp/aiive-requirements.txt \
    && rm /tmp/aiive-requirements.txt

COPY backend ./backend
COPY alembic.ini ./
COPY frontend ./frontend
COPY apps ./apps
COPY tests ./tests
COPY docs ./docs
COPY assets ./assets
COPY conftest.py ./
COPY scripts ./scripts
COPY deploy ./deploy
COPY shared ./shared
COPY .github ./.github
COPY .gitignore .gitattributes .dockerignore .env.example docker-compose.yml docker-compose.selfdev.yml LICENSE README.md AGENTS.md ./

# 安装依赖（默认腾讯云 PyPI 镜像加速，适配国内服务器）
RUN pip install --no-cache-dir --no-deps -i "$PIP_INDEX_URL" .

# pydantic-settings 默认会读取 .env；放一个空文件消除告警。
# 真实密钥由 compose 的 env_file 以环境变量形式注入，不会写进镜像层。
RUN : > /app/.env

EXPOSE 8000

CMD ["python", "-m", "aiive.supervisor.standalone", "--host", "0.0.0.0", "--port", "8000"]
