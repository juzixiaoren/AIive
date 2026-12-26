# 让 Worker 通过 GitHub 交付自修改

Worker 可以在真实仓库中直接执行 Git 命令。只需要提交或推送时，把仓库、目标分支和交付要求写入任务即可。启用 GitHub 发布端后，还可以使用 `aiive/selfdev` 分支和一个草稿 PR 聚合尚未合并的修改。PR 合并后，下一次发布以目标分支最新提交为新基线。部署时从该完整提交 SHA 准备备用槽，再通过 Supervisor 发布。

## 在 Docker 中使用真实仓库

为后端准备独立、可持久化的 Git checkout，避免将含有生产配置或凭证的部署目录直接挂到 Worker。设置 AIIVE_SELFDEV_CHECKOUT 为该 checkout 的绝对路径，使用 docker-compose.yml 与 docker-compose.selfdev.yml 两个文件启动。后续重建也需保留两个文件，可在部署目录的 .env 设置 COMPOSE_FILE=docker-compose.yml:docker-compose.selfdev.yml（Linux）。

### 运行版本、开发目录和待审 PR

独立克隆首次使用时，在该克隆中从干净的部署提交创建专用分支 `git switch -c aiive/local-development`。已有开发分支和未交付改动时保留现场，将 `AIIVE_MANAGED_SOURCE_BRANCH` 设为该分支名。Docker 自开发配置默认管理 `aiive/local-development`。显式设为空字符串可关闭自动管理，其他分支不会被自动改写。

- Standalone 首次启动从镜像 `/app` 初始化槽位。更新镜像会刷新仍处于初始状态且指纹未变的槽位。无指纹的旧引导槽位在首次替换时保留备份。已晋升的版本继续由发布流程切换。
- 正式进程启动时，先根据加载的槽位内容逐文件核对 Git 提交。槽位清单中的提交优先。镜像构建与启动之间主分支可能更新，推荐从干净的部署仓库运行下方带 `AIIVE_DEPLOY_COMMIT` 的命令。未提供提交时会核对目标分支、缓存版本和开发 HEAD，无法匹配则保留现场。
- 部署推进时，系统先将开发改动保存在本地 `refs/aiive/backups/`，再用 Git 三方合并。未合并的改动继续留在工作树，已随部署落地的相同改动会自然消失。已有本地提交的分支需要可验证的旧基线，迁移后原提交历史可从备份引用找回。遇到冲突、暂存区占用或无法确认基线时保留原目录，聚合发布工具会报告原因。处理后重启后端重新核对。
- 后续任务复用持久化的 `/source`，主 Agent 审查或修改 AIive 自身时用 delegate_task(selfdev=true)，只在进入开发上下文时刷新远端跟踪引用。该标记不授予发布或部署权限。普通任务临时转入开发时，首次访问源码后加载开发信息。任务 2 可直接接着任务 1 的改动工作。发布前用 `get_task_pr_status` 核对聚合 PR 和最新 head，确认待审改动仍在本地。多个写同一目录的任务应串行执行。不要在待审期间替换这份克隆。
- 进入开发上下文后，Worker 每轮的 `runtime.development` 和 `get_runtime_identity` 中，`deployed` 为运行提交，`checkout` 为开发分支、提交及工作树状态，`main` 为远端观测，`last_pr` 为最近一次查询或发布结果。`fetch_ok=false` 时只使用缓存信息。`main_only`、`deployment_only` 表示各自独有的提交数，浅克隆受可见历史限制。`aligned` 表示开发基线已核对，仍需检查本地提交和未提交的差异。PR 合并后还需部署才会更新运行版本。

基础镜像只含构建时的源码副本。需要让 Worker 直接改动宿主机仓库时，从包含 `.git` 的 AIive 仓库根运行以下命令。

```sh
AIIVE_DEPLOY_COMMIT="$(git rev-parse HEAD)" docker compose -f docker-compose.yml -f docker-compose.selfdev.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.selfdev.yml exec backend git -C /source status --short --branch
```

该配置把整个仓库以读写方式挂到后端的 `/source`，包括本地未提交的文件。可用 `AIIVE_SELFDEV_CHECKOUT` 指定另一份完整的 AIive 克隆。使用完全信任模式时留意同一目录中其他人的改动。运行槽位与工作目录分开，提交源码后仍需部署才能切换运行版本。以后重建服务也要带上两个配置文件。

Git 提交需要有效的作者名和邮箱，推送还需要容器内能访问 `origin` 并通过认证。宿主机的登录会话不会随源码挂载。直接 Git 推送遵循目标分支规则。使用草稿 PR 交付时按下节配置独立发布端。

## 一次性设置

1. 创建 GitHub App，只安装到目标仓库。仓库权限选择 Contents 读写、Pull requests 读写和 Checks 只读。保存 App ID、installation ID 和 PEM 私钥。给目标分支开启 PR 和必需的 CI 检查，App 不加入绕过名单。
2. 在独立系统用户或容器下安装可信的 AIive 发布端，执行 `python -m pip install ".[publisher]"`。环境需要 Git。发布端接收后端提交的 Git 补丁，不需要挂载 AIive 的槽位目录。GitHub App 私钥只挂载到独立发布端，Worker 无需持有个人 GitHub Token。发布端的程序目录也应由独立用户维护。
3. 按下表设置**进程环境变量**，然后启动发布端。默认可用 `python -m uvicorn aiive.selfdev.github_publisher:app --host 127.0.0.1 --port 8417`。跨主机部署使用受访问控制的 HTTPS 地址。Worker 侧的发布端地址和共享密钥由运维设置。

| 环境变量 | 设置位置 | 值 |
| --- | --- | --- |
| `AIIVE_GITHUB_REPOSITORY` | 发布端 | 目标仓库，例如 `juzixiaoren/AIive` |
| `AIIVE_GITHUB_BASE_BRANCH` | 发布端、Worker、部署命令 | 默认 `main`；Worker 用它读取目标分支最新 Commit 作为补丁基线 |
| `AIIVE_GITHUB_APP_ID`、`AIIVE_GITHUB_INSTALLATION_ID` | 发布端 | App 和安装 ID |
| `AIIVE_GITHUB_APP_PRIVATE_KEY_FILE` | 发布端 | PEM 文件绝对路径 |
| `AIIVE_SLOTS_ROOT` | 发布端、AIive 和部署命令 | 同一套槽位，可用不同挂载路径 |
| `AIIVE_GITHUB_PUBLISHER_SECRET` | 发布端和 AIive | 同一个随机密钥，用于两端认证 |
| `AIIVE_GITHUB_PUBLISHER_URL` | AIive API、Worker 和 Supervisor | 例如 `http://127.0.0.1:8417` |

设置发布端地址会启用 GitHub 交付模式，PR 内容从真实源码冻结的 Git 补丁生成。直接晋升这类候选会返回 `github_release_requires_merged_commit`。未配置发布端的安装沿用原有槽位流程。用于自开发的源目录需要是目标仓库的 Git checkout。发布端只向配置的仓库创建统一的 `aiive/selfdev` 分支，工作流文件变更由维护者提交。

### Docker 中的候选隔离

后端镜像包含 Bubblewrap。在启用 AppArmor 的 Linux Docker 主机上，先加载 `deploy/worker/apparmor`，并用 `deploy/worker/seccomp.py` 扩展可信的 Docker 默认 seccomp 配置。只在后端服务上应用以下设置。`systempaths=unconfined` 允许 Bubblewrap 挂载独立的 `/proc`，相应的宿主路径访问仍由 AppArmor 限制。

```yaml
security_opt:
  - apparmor=aiive-worker
  - seccomp=/etc/aiive/worker-seccomp.json
  - systempaths=unconfined
```

配置 Publisher 密钥后，第三方 stdio MCP 必须从安装目录进入 Bubblewrap。它能访问自身的软件包和系统工具，使用独立的进程视图和临时目录。启用 Publisher 前应在相同容器策略下验证候选 Shell，并试用已安装的 MCP。

## 提交和跟进 PR

托管开发模式下，前台与后台 Shell 默认从开发仓库根启动，PYTHONPATH 指向该仓库的 backend。运行进程和后台会话管理进程继续加载运行槽位。任务和单次命令仍可显式覆盖环境。本机文件、补丁和前后台 Shell 共用 runtime.cwd。托管时该目录是开发仓库，非托管时沿用进程目录。省略目录和传入 . 含义相同，绝对路径仍指向指定位置。结构化补丁的文件名可以是补丁目录下的绝对路径，转成相对路径后统一交给 Git。

服务器只执行与改动相关的定向验证。全仓 basedpyright、完整 pytest 和全量构建由 GitHub Actions 执行。这项分工由提示词约定，Shell 不拦截命令。根据当前 head 的检查结论、失败注释和链接定位，再在服务器定向复现。CI 未执行时不要把定向验证表述为全量通过。

采用人工合并时，Worker 负责更新草稿 PR 并跟踪当前提交的 CI。检查尚未完成时，用 task_watch 等待后再查询。CI 通过后交给维护者审阅，Worker 不合并、不部署。

在聊天中要求“修改 AIive、提交草稿 PR，并跟进 CI”。支持管理 API 的部署也可向 `POST /api/selfdev/repair` 提交：

```json
{"goal":"修复工作中心的报告分页，并增加回归测试","publish_pr":true}
```

该管理接口沿用 `X-AIive-Trusted-Core-Token`。Worker 通过本地验证后调用 `publish_task_pr`；工具以远端目标分支最新 Commit 为基线，从真实源码冻结 Git 补丁并校验 sha256，已合并的修改不会重复进入补丁，也不再需要 `workspace_hash`。标准信任模式下这一步进入审批。工作中心展示 PR 链接、提交和最近查询到的 CI 状态。Worker 用 `get_task_pr_status` 获取检查名称、失败注释及链接，在真实源码中修复后重新验证并带原 `expected_head` 更新分支。CI 仍在运行时可用时间监听恢复任务。GitHub 未提供失败注释的检查仍可从作业链接查看完整日志。

发布时从真实源码生成含新增、删除和二进制变更的 Git 补丁，并在发布回执中记录 PR 链接与提交。发布中断时先查询统一 PR，再从当前源码以最新远端基线重新生成补丁并带原 `expected_head` 重试。相同树会复用已推送提交。统一 PR 被人为关闭、或补丁与预期 head 不一致时，会返回明确错误；已合并的 PR 视为上一轮完成，下一次发布自动开启新一轮统一 PR。一次发布支持最大 16 MiB 的 Git 二进制补丁。

发布端按提交 SHA 分页收集 GitHub Checks。回执中的 `checks_total` 表示总数，`checks` 最多展示 100 项，失败和运行中的检查排在前面。全部检查完成且结果可接受后，CI 状态才会变为 `passed`。

## 对齐已有槽位

如果出现 `github_slot_baseline_diverged`，先确认旧槽位所基于的 Git 提交。在部署机器的 AIive 仓库导出差异：

```sh
python -m aiive.selfdev.git_release export-baseline <原提交的完整SHA> legacy-slot.patch
```

命令打印有差异的路径，在有差异时新建补丁文件。核对清单，在从该 SHA 创建的迁移分支上用 `git apply --index --binary legacy-slot.patch` 导入并检查暂存区，单独提交迁移 PR。基线未知时先人工核对历史版本。完成迁移部署后，后续发布自动以远端目标分支最新 Commit 为新基线继续聚合。无 Git 历史的安装可使用已克隆的仓库作为 `AIIVE_SOURCE_ROOT`，同时继续指向原槽位目录。

## 部署合并后的代码

在正常的部署账户、可信 checkout 下运行下列命令。该 checkout 的 `origin` 应指向发布端配置的同一仓库。Git 使用部署账户自己的只读仓库访问权限。

```sh
python -m aiive.selfdev.git_release stage <目标分支最新完整SHA> --promote
```

命令核对远端分支、导出指定提交的源码、对活动槽和新版本的差异运行定向检查与 Safety Gate，再将本次验证的候选交给发布流程。省略 `--promote` 可仅准备和验证备用槽。若目标分支已前进，会返回最新 SHA。部署动作可由维护者执行，也可由已有的受信任部署系统在目标分支 CI 通过后执行。未托管的安装仍需由其进程管理器重启。

使用 `GET /api/selfdev/runtime` 查看实际加载的 `loaded_source_commit`。回滚后如果要长期撤回这次修改，在仓库中另外提交 revert。发布端不执行候选代码；测试和部署由 AIive 和部署账号承担。
