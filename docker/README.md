# Docker 构建、推送与运行指南

## 本地 ML 策略研究入口

ML 研究前后端和 Worker 位于同级 `cloud/` 仓库。在 `cloud/` 下执行
`bash scripts/run/ml_research_local.sh up`，自动启动 ML 及必要的 Cloud/Studio 依赖。
只复用已运行共享服务时加 `--reuse`。
详见 [ML 本地启动说明](../../cloud/docker/README.ml-research-local.md)。

本目录的 `docker-compose.strategy-spec-ml-compat-local.yml` 只为本地交易
`strategy-spec-service` 补充兼容依赖，必须与 Runtime 基础 Compose 叠加使用，
不能单独用作 ML 启动入口。基础镜像默认使用完整 GHCR 地址，可通过
`ML_CORE_SPEC_BASE_IMAGE` 覆盖。
原 `docker-compose.ml-shared-core-local.yml` 已重命名，避免与 Cloud 的研究入口混淆。

Compose 报某个随机字符串“variable is not set”时，应检查 `.env` 中含 `$`
的字面凭据，用单引号包裹值，避免被当成插值变量；不要创建同名空变量来消除警告。

## 本地构建与运行（基于当前项目目录）
- 启动基础设施（IB Gateway、Redis、MariaDB）：
  - 推荐执行：`cd public && bash ./setup_and_run.sh`
  - 或仅启动中间件：`cd public/middle && docker compose up -d`
- 启动服务并在容器内修补配置（无需挂载额外文件）：
  - `./scripts/run/run_local_compose.sh`
  - 脚本流程：先 `docker compose -f docker/docker-compose.yml up -d` 创建容器 → 生成容器专用 `.env` 与各服务 `config/*.env` → 通过 `docker cp` 注入到容器 → 自动重启容器应用新配置
- 查看日志或停止：
  - `docker compose -f docker/docker-compose.yml logs -f`
  - `docker compose -f docker/docker-compose.yml down`
- 开发模式（直接运行 Python 服务）：
  - `./scripts/run/backend.sh start --no-reload`
  - 单服务运行示例：`./scripts/run/backend.sh account --no-reload`

## 推送基础镜像（支持版本号）
- 先用 GitHub CLI 登录并确保具有 `write:packages` 权限：
  - `gh auth login`
  - `gh auth refresh -h github.com -s delete:packages,write:packages,read:org,repo`
- 构建并推送基础镜像到 GHCR：
  - 指定下一个版本：`./scripts/deploy/build_and_push_base.sh --version 0.0.1`
  - 根据当前最新版本自动递增补丁位：`./scripts/deploy/build_and_push_base.sh --current-version 0.0.1`
- 说明：
  - 不传参默认版本为 `0.0.1`
  - `--current-version 0.0.9` 会递增为 `0.1.0`
  - 脚本会同时推送 `:<version>` 与 `:latest` 两个标签

## 推送服务镜像（支持版本号）
- 登录 GHCR（可复用 `gh auth token`）：
  - `gh auth login`
- 构建并推送各服务镜像到 GHCR：
  - 指定版本：`./scripts/deploy/build_and_push_services.sh --username <你的GitHub用户名> --version 0.0.1`
  - 递增补丁位：`./scripts/deploy/build_and_push_services.sh --username <你的GitHub用户名> --current-version 0.0.1`
- 说明：
  - 不传参默认版本为 `0.0.1`
  - `--current-version 0.0.9` 会递增为 `0.1.0`
  - 每个服务都会推送两种标签：`:<version>` 与 `:latest`

## 推送公开本地安装镜像
- 仅构建 `public/docker-compose.yml` 需要的本地运行镜像，不包含 cloud、Agents、AI Model Ops 或 News：
  - `scripts/deploy/build_and_push_public_images.sh --owner winglight --current-version 0.0.9`
  - 或指定版本：`scripts/deploy/build_and_push_public_images.sh --owner winglight --version 0.1.0`
- 若只做本机验证，不推送：
  - `scripts/deploy/build_and_push_public_images.sh --owner winglight --version dev --load`
- 说明：
  - `--current-version 0.0.9` 会递增为 `0.1.0`，并同时推送 `:0.1.0` 与 `:latest`。
  - 基础镜像不跟随服务版本递增；当前 public 服务镜像默认使用 `ghcr.io/winglight/algo-trader/algo-trader-base:latest`。
  - 如需临时指定基础镜像，可传入 `--base-image ghcr.io/winglight/algo-trader/algo-trader-base:<tag>`。
  - 发布前需要确认 GHCR 中这些服务镜像的可见性为 public。

## 仅用公共镜像运行（基于 public 目录）
- 进入 `public` 目录并执行一键脚本：
  - `bash ./setup_and_run.sh`
- 脚本会交互采集并配置：
  - `REDIS_PASSWORD`、`MARIADB_PASSWORD`、Web 登录密码、broker adapter 模式
  - 选择 IB 模式时采集 `TWS_USERID`、`TWS_PASSWORD`、`VNC_SERVER_PASSWORD`
  - 启动基础设施：`redis`、`mariadb`，以及可选的 `ib-gateway`
  - 创建数据库与用户并导入 `public/algo_trader.sql`
  - 更新 `public/.env` 中的 `REDIS_URL`、`MARIADB_URL`
  - 使用 GHCR 镜像启动所有服务容器：`docker compose -f public/docker-compose.yml up -d`
- 提示：
  - 如果你将镜像推送到自己的命名空间，请将 `public/docker-compose.yml` 中的镜像前缀替换为你的 `ghcr.io/<用户名>`
  - 使用 `docker/docker-compose.ghcr.yml` 也可按需在当前项目目录中运行 GHCR 镜像（会挂载项目 `.env` 与 `config`）
