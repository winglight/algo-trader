* Algo Trader for IB

**总体方案**
- 构建并推送多平台镜像到 GHCR（公开），每个服务一个镜像。
- 提供一个专用 Compose 文件直接引用 GHCR 镜像。
- 提供一键脚本，用户只需设置用户名即可拉取并启动全部容器。

**已实现**
- 新增 `scripts/build_and_push_services.sh`：多平台构建并推送各服务镜像到 GHCR，支持 `linux/amd64,linux/arm64`。
- 新增 `docker/docker-compose.ghcr.yml`：使用 `image:` 引用 GHCR 公共镜像的 Compose 文件。
- 新增 `scripts/run_stack_from_ghcr.sh`：一键拉取 GHCR 镜像并启动所有服务，自动创建外部网络 `stack`。

**镜像命名**
- 后端：`ghcr.io/<username>/algo-trader/backend:latest`
- 账户：`ghcr.io/<username>/algo-trader/account-service:latest`
- 订单：`ghcr.io/<username>/algo-trader/orders-service:latest`
- 行情：`ghcr.io/<username>/algo-trader/market-data-service:latest`
- 风险：`ghcr.io/<username>/algo-trader/risk-service:latest`
- 策略：`ghcr.io/<username>/algo-trader/strategy-service:latest`
- 前端：`ghcr.io/<username>/algo-trader/frontend:latest`

**构建与发布**
- 多平台基础镜像（你已具备）：`scripts/build_and_push_base.sh` 已改为 Buildx 多平台推送。
- 多平台服务镜像：
  - `./scripts/build_and_push_services.sh --username <your-gh-username> --tag latest`
  - 可选 `--platforms "linux/amd64,linux/arm64"`
  - 前端镜像的构建参数可通过环境变量覆盖：`VITE_API_BASE_URL`、`VITE_WS_URL`（默认 `http://backend:8000` 和 `ws://backend:8000/ws`）
- 公开设置：
  - 在 GHCR Web 中将每个包（仓库）设置为 `Public`，否则外部用户无法拉取。

**用户端运行**
- 获取项目代码（用于挂载 `../data`、`../logs`、`../src/strategies` 以及持有 Compose 文件）。
- 一键启动：
  - `./scripts/run_stack_from_ghcr.sh --username <your-gh-username>`
  - 或先导出：`export GHCR_USERNAME=<your-gh-username>` 后执行 `./scripts/run_stack_from_ghcr.sh`
- 说明：
  - 脚本会自动创建 `stack` 外部网络并使用 `docker/docker-compose.ghcr.yml` 拉取并启动。
  - 端口映射与原 `docker/docker-compose.yml` 保持一致。
  - 前端的 API/WS 默认指向容器网络里的 `backend:8000`，可在构建阶段通过环境覆盖调整。

**关键文件位置**
- 一键运行 Compose：`docker/docker-compose.ghcr.yml:1`
- 构建推送服务脚本：`scripts/build_and_push_services.sh:1`
- 拉取并运行脚本：`scripts/run_stack_from_ghcr.sh:1`

**建议的发布流程**
- 本地或 CI：
  - 登录 GHCR（本地可用 GH CLI）：`gh auth login`；`echo $(gh auth token) | docker login ghcr.io -u <username> --password-stdin`
  - 构建并推送基础镜像：`./scripts/build_and_push_base.sh latest`
  - 更新服务 Dockerfile 基础镜像引用：`python3 scripts/update_dockerfiles.py`（输入你的 GH 用户名）
  - 构建并推送服务镜像：`./scripts/build_and_push_services.sh --username <username> --tag latest`
- 用户侧：
  - 克隆项目
  - `./scripts/run_stack_from_ghcr.sh --username <username>`
  - 访问 `http://localhost:3000` 或对应端口服务

**后续可优化**
- 增加 GitHub Actions Workflow 自动在 push/release 时构建并推送所有服务的 multi-arch 镜像。
- 在 `docker/docker-compose.ghcr.yml` 中提供可配置端口和卷路径的 `.env` 支持，以便用户无需修改文件即可变更参数。
- 如需摆脱固定 IP，可提供不带 `ipv4_address` 的版本，简化网络要求（目前脚本已自动创建 `stack` 网络，默认为 172.20.0.0/16）。

如果你希望我继续把 GitHub Actions 工作流也加上（自动多平台构建与推送），告诉我你的命名偏好，我可以直接把文件加好并配置好服务矩阵与缓存策略。