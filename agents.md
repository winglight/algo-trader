# Agent 运行说明

- 后台运行环境：`conda activate py311`
- 主程序默认运行方式：本地docker容器运行（代码挂载在容器中，所以不需要重新build镜像）
  - 运行环境是：后端、基础服务、主程序前端在 docker 容器中运行。
  - 后台重启/启动方法：`docker compose -f docker/docker-compose.yml restart`
  - 主程序前端启动/重启方法：`docker compose -f docker/docker-compose.yml up -d frontend` 或 `docker compose -f docker/docker-compose.yml restart frontend`
  - 容器启停统一由 `service-watchdog` 负责；主 backend、业务服务、前端或其他容器不得直接调用 Docker API / docker CLI 启停业务容器。需要恢复、启动、停止或重启服务时，必须通过 `SERVICE_WATCHDOG_URL` 的 watchdog HTTP action 委托执行。
- Cloud Studio / Agents 运行方式：
  - Strategy Studio 前端、Strategy Studio 后端和 Agents 服务已迁移到 `cloud/` 项目；容器启动、停止、重启必须使用 `cloud/docker/docker-compose.cloud-platform.yml`，不要再使用 `docker/docker-compose.yml` 中的旧 Studio 容器。
  - 代码位置容易混淆：Cloud Studio 前端源码在`cloud/frontend-studio/`；Strategy Studio 后端和 Agents 业务服务源码在`cloud/backend/src/strategy_studio_service/`、`cloud/backend/src/agents_service/`。所有 Studio/Agents 排查与运行均在 `cloud/` 仓库内完成。
  - Cloud Studio 前端、外部支付/Google/本地主程序等外部入口必须统一访问 Cloud Gateway，再由 Gateway 转发到 Platform、Strategy Studio、Agents；禁止浏览器或外部系统直接访问 `8112/8113/8212/8213` 等独立业务服务端口。独立端口仅用于服务健康检查、服务内部调用或人工排查。
  - 本地调试 Studio 时默认使用命令行启动 Cloud Platform / Gateway 以及真实 Studio / Agents 服务：在 `cloud/` 运行 `./scripts/run/platform.sh dev`、`./scripts/run/gateway.sh dev`，在 `cloud/` 运行 `./scripts/run/strategy_studio.sh dev`、`./scripts/run/agents.sh dev`；前端使用 `cloud/scripts/run/frontend_studio.sh dev`（默认 `http://127.0.0.1:5174`，API 请求仍必须经 `http://127.0.0.1:8200` Cloud Gateway 转发）。
  - 容器方式仅作为 Studio/Agents 的次选运行方式：`cd cloud && docker compose -f docker/docker-compose.cloud-platform.yml up -d cloud-strategy-studio-service cloud-agents-service cloud-frontend-studio`；重启使用同一 compose 文件的 `restart cloud-strategy-studio-service cloud-agents-service cloud-frontend-studio`。
- 主程序直接运行方式：本地命令行运行
  - 后台启动方法：`./scripts/run/backend.sh restart`
  - 主程序前端仍默认使用 docker 容器运行：`docker compose -f docker/docker-compose.yml up -d frontend`
  - Studio 前端/后端和 Agents 本地调试默认使用上面的命令行方式；需要容器时使用 `cloud/docker/docker-compose.cloud-platform.yml`。
- Redis 连接：请从 `.env` 的 `REDIS_URL` 提取 `host`、`port`、`password`，再执行：`redis-cli -h <host> -p <port> -a <password>`
- 日志目录：`logs`
- 环境变量文件：`.env`

## 代码目录与依赖约定

- 在实现需求开发时，默认禁止fallback或者兜底的方案，只有人工明确审核通过，才可以这样做
- 业务逻辑应该放在后端实现，前端仅负责展示与交互，可以进行简单的格式处理等操作，但是带有业务含义的操作逻辑应该放在后端实现。
- 当前系统不需要前端排序；任何影响业务数据顺序的排序，特别是分页表格的列标题排序，必须由后端接口在全量数据集上完成排序后再分页返回，禁止在浏览器端对当前页或已加载片段做“假排序”。
- 前端不可以通过轮询接口的方式更新数据，必须通过后端推送来刷新数据——注意：不是前端通过websocket来轮询，而是由后端判断有新数据再进行主动推送
- 前端按钮点击、保存、更新、删除、校验等短暂操作结果提示必须使用页面可视区域右上角浮动 toast，默认停留 5 秒后自动消失；禁止把这类成功/失败提示以内嵌 banner、header meta、页面占位块等方式插入页面布局。表单字段校验、详情诊断、日志、空状态、加载失败等需要用户持续查看的内容状态可以保留在原上下文区域。
- 前端提示必须区分系统异常和普通业务失败：网络异常、5xx、未捕获异常、前后端程序错误等系统异常可以使用 `error` toast，并允许展示调试信息/提交 issue；workflow 校验失败、表单校验失败、配置不完整、业务规则拒绝、任务状态为 failed 但后端返回了可解释 `validationIssues` / 业务错误码的情况，必须使用普通消息 toast（`warning` 或 `info`），不得出现调试信息、复制错误、一键提交 issue 等系统异常操作。
- 通用模块：`packages/ati-shared-sdk/src/ati_shared_sdk/common`（跨服务共享的配置、协议、工具与基础实现）
- AI服务调用模块： `packages/ati-shared-sdk/src/ati_shared_sdk/llm` (通过流式调用AI服务，处理AI模型的响应，在主程序中提供接口调用)
- 主程序：`src/server`（API 网关、聚合与 WebSocket 推送）
- 服务目录：`src/<service>`（如 `src/market_data`、`src/orders`、`src/risk_service`、`src/strategy_service`）
- 通用集成模块：`packages/ati-shared-sdk/src/ati_shared_sdk/app_logging`、`src/config`、`packages/ati-shared-sdk/src/ati_shared_sdk/data_layer`、`packages/ati-shared-sdk/src/ati_shared_sdk/database`、`packages/ati-shared-sdk/src/ati_shared_sdk/queue_manager`、`packages/ati-shared-sdk/src/ati_shared_sdk/redis_client`、`src/parquet_io`、`src/ib`
- Cloud Studio / Agents 真实业务代码位于同级 `../cloud` 仓库：`../cloud/frontend-studio`（Studio 前端）、`../cloud/backend/src/strategy_studio_service`（Studio 后端）、`../cloud/backend/src/agents_service`（Agents 后端）。共享 SDK 位于同级 `../ati-shared-sdk`，本仓库通过 `packages/ati-shared-sdk` 软链接访问。
- 开源 Broker adapters 是位于本仓库 `adapters/` 的独立 Git 仓库，对应远端 `winglight/algo-trader-broker-adapters`；Adapter 包、模板及公开 Adapter 文档必须在 `adapters/` 内维护，不得把它当作主仓库普通目录或把同一份源码复制到其他仓库。
- 依赖规则：主程序与各服务仅依赖通用模块；主程序与服务之间、服务之间禁止直接代码依赖
- 其他重要约定，参考文档：docs/specification.md

## 时间与时区约定

- 存储时间时，不管是数据库还是文件，都必须使用 UTC 时间；接口返回时间也应保留明确 UTC 语义（例如 `Z` 或 `+00:00`）。
- 跟交易相关的时间，包括 PnL Calendar 中的订单统计、市场开市/闭市时间计算、回测任务执行窗口等，用户输入和系统计算都使用纽约时区（`America/New_York`）；保存和持久化仍然使用 UTC。
- 页面上展示时间时，除非功能明确指定交易时区或其他时区，否则必须使用浏览器当前时区展示。

## 后端服务与端口

- `api`：`8000`
- `account`：`8100`
- `orders`：`8101`
- `market_data`：`8102`
- `risk`：`8103`
- `strategy`：`8104`
- `optimizer`：`8105`
- `ai_model_ops`：`8106`
- `news`：`8107`
- `strategy_studio`：`8112`（Cloud Studio 业务服务；容器宿主机默认发布到 `8212`）
- `agents`：`8113`（Cloud Agents 业务服务；容器宿主机默认发布到 `8213`）
来源：端口默认值见 `scripts/run/backend.sh` 中的映射（例如 `scripts/run/backend.sh:138-151`）。

## 后台脚本用法

- 启动核心服务：`./scripts/run/backend.sh main --reload`
- 启动常用服务：`./scripts/run/backend.sh start --reload`
- 重启：`./scripts/run/backend.sh restart`
- 单服务重启：`./scripts/run/backend.sh restart strategy`（仅重启策略服务）
- 停止：`./scripts/run/backend.sh stop`
- 单服务前台运行：`./scripts/run/backend.sh orders`、`./scripts/run/backend.sh api`
- Studio/Agents 本地调试：进入 `cloud/` 后使用 `./scripts/run/strategy_studio.sh dev`、`./scripts/run/agents.sh dev`。
- 单服务状态检查：`./scripts/run/backend.sh orders status`
- 自动重载：默认启用；关闭用 `--no-reload`（见 `scripts/run/backend.sh:27-29`）。
- 服务对应模块：例如 `orders → src.orders.application:create_app`（见 `scripts/run/backend.sh:122-136`）。

环境文件加载策略：

- 基础环境文件优先级：`BACKEND_BASE_ENV` → `.env` → `.env.example`（见 `scripts/run/backend.sh:231-253`）。
- 各服务专属环境文件位置：`config/<service>.env`（如 `config/orders_service.env`；见 `scripts/run/backend.sh:170-183`）。
- 若缺失，会自动生成示例：`scripts/generate_<service>_env.py`（见 `scripts/run/backend.sh:559-585`）。

## 前端脚本用法

- 主程序前端开发运行：默认通过 docker compose 的 `frontend` 服务运行，访问 `http://127.0.0.1:5173`。
  - 启动：`docker compose -f docker/docker-compose.yml up -d frontend`
  - 重启：`docker compose -f docker/docker-compose.yml restart frontend`
  - 容器名：`algo-trader-frontend`
- 云端 Studio 前端开发运行：默认通过命令行启动，访问 `http://127.0.0.1:5174`。
  - 启动：`cd cloud && ./scripts/run/frontend_studio.sh dev`
  - Studio 前端 dev server 只托管前端资源；所有 API/WebSocket 请求必须代理到 Cloud Gateway，不允许配置到 Strategy Studio / Agents / Platform 独立服务端口。
  - Cloud Gateway 调试端口：`cd cloud && PORT=5274 ./scripts/run/frontend_studio.sh dev`
  - 容器次选启动：`cd cloud && docker compose -f docker/docker-compose.cloud-platform.yml up -d cloud-frontend-studio`
  - 容器次选重启：`cd cloud && docker compose -f docker/docker-compose.cloud-platform.yml restart cloud-frontend-studio`
  - 容器名：`cloud-frontend-studio`
- 主程序前端脚本仅用于必要的构建、检查或人工明确要求的本地调试；不要作为主程序前端默认开发启动方式。Studio 前端本地调试默认使用脚本启动。
  - 主程序前端检查：`./scripts/run/frontend.sh build`、`./scripts/run/frontend.sh lint`、`./scripts/run/frontend.sh check`。
  - 云端 Studio 前端检查：进入 `cloud/` 后运行 `./scripts/run/frontend_studio.sh build`、`lint` 或 `check`。

## 环境变量与安全

- 建议将 Redis/MariaDB 等敏感信息写入 `.env` 或 `config/*.env`，避免在文档中明文展示。
- LLM prompt 模板（包括 Agents / Strategy Studio workflow 相关模板）保存在数据库 `config` 表的 `llm.prompt.templates` 配置项中；排查或修改线上/本地实际生效模板时，应读取/更新 `config` 表，不要只查找仓库中的 JSON 文件。
- Workflow 明文定义（包括 `nodes`、`edges`、node config、workflow config、runtime specs、simulation/spec/schema、node registry/schema 等）不得通过普通前端页面或普通业务接口传输、展示或保存；普通 UI 只能使用 `workflowId`、后端生成的安全摘要/投影和专用动作接口。任何需要传输完整 workflow 明文定义的接口必须放在内部/管理员边界下，并校验平台管理员身份（如 `platform_admin` / `platform_super_admin` 或可信网关注入的管理员标记）。前端源码/导入编辑器不得预加载明文，只能收集用户主动粘贴的文本并提交后端，由后端完成 JSON/YAML 自动识别、schema 校验、业务校验和保存。
- MariaDB 初始化 SQL 文件边界：
  - `data/algo_trader.sql` 是本地交易系统唯一初始化 schema，包含本地运行主程序、交易服务、审计与本地 Runtime 所需表结构。
  - `cloud/data/cloud_platform.sql` 是云平台唯一初始化 schema，包含 cloud-platform、cloud-gateway、cloud-studio、cloud-agents、管理后台等云端服务使用的表结构。
  - 任何新增或调整 MariaDB 表结构时，必须按所属服务更新这两份文件中的对应一份；不得引用、创建或写入已废弃的 `data/mariadb_init.sql`、`public/mariadb_init.sql`、`cloud/data/mariadb_init.sql`。
- 统一 Redis 连接示例：
  - `.env` 中设置：`REDIS_URL=redis://:<password>@<host>:<port>/0`（见 `.env.example:33-35`）。
  - CLI 使用：先解析 `REDIS_URL`，再执行：`redis-cli -h <host> -p <port> -a <password>`。
  - 若 `.env` 未配置，请参考 `.env.example` 复制为 `.env` 并按需修改。
- 其他关键变量参考根目录 `.env.example`（日志、认证、数据库、特性开关等）。
- 服务重启托管：在 `.env` 配置 `APP_MANAGED_SERVICES`（示例见 `.env.example`），启用 `POST /services/strategy/restart` 能重启策略服务。
- 容器控制边界：`APP_MANAGED_SERVICES` 可把服务声明为 `restart_mode=watchdog`；此时主 backend 只调用 watchdog，不读取或操作 `docker_container` / `docker_host`。所有 Docker 容器元数据和启停权限集中在 `service-watchdog` 的 `SERVICE_WATCHDOG_SERVICES` 中维护。

## 日志与运行信息

- 日志目录：`logs`（见 `.env.example:16-19`）。
- 所有程序日志都在 `logs/` 下，包括本地命令行进程和 Docker 容器内写入 `/app/logs` 的日志；排查运行问题时优先直接读取 `logs/` 中的文件，不要为了查看容器日志而提权执行 `docker logs`。
- 后台进程 PID 文件：`logs/backend.pids`（见 `scripts/run/backend.sh:81`）。

## 健康检查与接口文档

- 所有服务启动后通常提供 `docs/redoc/openapi`（例如 `http://localhost:8000/docs`）。
- 示例健康检查：`GET http://localhost:8102/healthz`（见 `src/market_data/routes/system.py:12-31`）。

## Orders 刷新异常排查

- 症状：点击订单页面“刷新”出现 `orders.sync.degraded`，但订单服务实际运行。
- 排查步骤：
  - 校验环境变量 `ORDERS_SERVICE_URL` 设置为 `http://localhost:8101`（可在 `.env` 或 `config/orders_service.env` 中设置）。
  - 若启用服务发现，确保 `REDIS_URL` 正确且注册键 `services:registry` 中存在 `orders` 服务，地址可达。
  - 如服务发现不可靠，可设置 `SERVICE_DISCOVERY_ENABLED=0` 强制使用环境变量地址。
  - 通过以下接口验证联通性：
    - `GET http://localhost:8101/healthz`
    - `GET http://localhost:8000/orders`
    - `POST http://localhost:8000/orders/sync`

## 测试与校验

- 后端测试：在根目录执行 `pytest`（依赖 `pytest.ini` 与 `pyproject.toml`）。
- 前端检查：`/scripts/run/frontend.sh check`（包含 `lint` 与构建）。

## 市场数据与Candle约定

- 市场数据服务按客户端请求的实际 `timeframe` 订阅、缓存、持久化并推送 K 线；策略端不得再假设只有基础周期可用。
- K线 pub/sub 主题格式：`market.bar-<SYMBOL>-<INTERVAL>`（例如 `market.bar-MNQ-1m`、`market.bar-MNQ-1h`、`market.bar-MNQ-1d`）。
- K线 payload 必须包含 `timeframe`/`interval` 字段；`bar` 或 `bars[]` 条目内也需要携带 `timeframe`/`interval`，确保策略端无需兜底即可判定周期。
- Candle 策略按自身真实需要直接声明并订阅 `interval` / `intervals`；例如需要 `5m`、`15m`、`1h` 时，必须直接向市场数据服务请求这些周期，而不是在策略内用 `1m` 再聚合。
- Candle 策略允许订阅多个目标周期（不超过 10 个），通过 `intervals` 参数声明；运行时展示的 `interval` / `intervals` 必须与真实订阅一致，不允许再出现“主周期是 5m，但订阅还是 1m”的漂移状态。
- 历史查询与回放/backfill 必须使用策略实际请求的 `timeframe`，不得自动映射到更小周期后再由策略侧聚合。

## 容器化运行

- 组合启动：`./scripts/run/run_local_compose.sh` 或使用 `docker/docker-compose.yml`。

## Simulation Service Onboarding

## 运行方式
- 本地运行环境采用 Docker 容器挂载项目目录到 `/app` 的方式。
- 新增服务必须保持与现有服务一致的约定：容器内运行、代码来自宿主机挂载、日志写入 `/app/logs`。

## Simulation Service
- 服务入口：`src.sim_service.application:create_app`
- 默认端口：`8111`
- 后端脚本启动：`./scripts/run/backend.sh sim`
- Docker Compose 服务名：`simulation-service`
- Docker 容器名：`algo-trader-sim`

## 环境文件
- 模板文件：`config/sim_service.env.example`
- 生成脚本：`scripts/env/generate_sim_env.py`
- 默认输出：`config/sim_service.env`
- 若容器启动时发现缺少服务专属 env，必须先执行生成脚本。
- 生成时必须将 Redis / 服务地址替换为容器网络中的可达主机名，不能直接保留宿主机 `127.0.0.1`。

## 服务发现与主程序接入
- Simulation Service 必须注册到 Redis 服务发现，注册键沿用 `services:registry`。
- 默认服务名：`simulation`
- Risk 服务可通过服务发现或显式 `RISK_SIM_BASE_URL` 调用 Simulation Service。
- 主程序侧的跨模块规格变更，必须同步更新 `docs/specification.md`。

## 日志与审计
- Simulation Service 日志目录：`logs/sim_service`
- 日志需包含至少以下链路字段（如可用）：`correlation_id`、`decision_trace_id`、`sim_run_id`
- dry-run 模式下，Risk 服务必须产出审计事件，但不得改变真实订单流。

## Phase 0 / 1 验证
- Phase 0：
  - `./scripts/run/backend.sh sim`
  - `GET http://127.0.0.1:8111/healthz`
  - `GET http://127.0.0.1:8111/readyz`
- Phase 1：
  - 打开 `SIM_SERVICE_DRY_RUN=true`
  - 通过 Risk Exit Intent 入口触发一次退出意图
  - 验证返回的 exit intent 记录中包含 `decision_trace_id`，并在有仿真服务可达时包含 `simulation` 摘要
  - 验证真实订单流未被改变，仅新增审计/日志事件

## 前端使用说明（当前工作台）
- 前端入口：`http://127.0.0.1:5173/exit-engine`
- `Order Flow Studio`：
  - 可编辑并保存订单流节点参数
  - 支持按“选中节点”编辑该节点全量 JSON 参数并回写配置
  - 可编辑 `symbol / strategy` 覆盖规则（JSON）
  - 可点击流程节点查看节点级输入/输出/状态
  - 可执行“校验当前配置”与“场景试跑”
  - 场景试跑支持预设：`sim_timeout / p_loss_breach / cooldown_hit / orders_reject`
  - 配置保存后可在 `Feature Flags` 查看最近配置快照
- `概率仿真`：
  - 支持从持仓/最近交易中选择 `symbol`
  - 优先读取市场服务最新价格，拿不到时回退到账户持仓的 `markPrice`
  - 展示行情来源与更新时间，支持手动刷新行情快照
  - 可将 Simulation 模板应用到当前仿真参数
- `Templates`：
  - 支持安装默认 Simulation 模板
  - 支持 Simulation 模板的创建、修改、删除、克隆
- `Sim Runs`：
  - 用于查看最近仿真运行记录、状态、`sim_run_id / exec_plan_id / EV / P(loss)`
  - 支持按 `sim_run_id / decision_trace_id / status / symbol / strategy / time range` 后端筛选，并查看当前选中运行详情
- `Counterfactual / Dry-Run / Audit`：
  - 优先读取主程序聚合接口 `/sim/analytics/*`
  - 支持 Counterfactual 作业接口：`/audit/counterfactual/jobs*`
  - 不再只依赖前端临时聚合
- `Feature Flags`：
  - 支持编辑灰度范围（symbol / strategy / template allowlist 与 rollout percent）

## 当前建议验证步骤
- 后端：
  - `GET http://127.0.0.1:8000/config/order-flow`
  - `GET http://127.0.0.1:8000/config/order-flow/snapshots`
  - `POST http://127.0.0.1:8000/config/order-flow/validate`
  - `POST http://127.0.0.1:8000/config/order-flow/dry-run`
  - `GET http://127.0.0.1:8000/sim/templates`
  - `GET http://127.0.0.1:8000/sim/runs`
  - `GET http://127.0.0.1:8000/sim/runs/detailed`
  - `GET http://127.0.0.1:8000/sim/runs?status=completed&symbol=MNQ&strategy_id=order-flow&created_from=2026-03-05%2000:00:00`
  - `GET http://127.0.0.1:8000/sim/analytics/counterfactual`
  - `GET http://127.0.0.1:8000/sim/analytics/dry-run`
  - `GET http://127.0.0.1:8000/sim/analytics/audit`
  - `POST http://127.0.0.1:8000/audit/counterfactual/jobs`
  - `GET http://127.0.0.1:8000/audit/counterfactual/jobs/{job_id}`
  - `GET http://127.0.0.1:8000/audit/counterfactual/jobs/{job_id}/result`
  - `GET http://127.0.0.1:8101/orders?decision_trace_id=...&sim_run_id=...&exec_plan_id=...`
- 前端：
  - 打开 `/exit-engine`
  - 在 `Templates` 中安装默认模板并编辑保存一套模板
  - 在 `Order Flow Studio` 中点击节点、执行校验、执行场景试跑
  - 在 `概率仿真` 中确认 `Market Price` 有值，并触发一次仿真
  - 在 `Sim Runs` 中确认出现最近仿真记录

## 当前多仓库工作区

所有相关仓库固定为同级目录，禁止重新复制或嵌套 Cloud、SDK、IB/public、官网仓库：

```text
algo-trader-intelligence/
  algo-trader/          # 当前仓库，本地 Runtime
  cloud/                # Cloud Platform / Gateway / Studio / Agents / 产品网站
  ati-shared-sdk/       # 共享 SDK，必须保持 main
  algo-trader-ib/       # public/ 的真实仓库
  winglight.github.io/  # broyustudio.com 官网，发布分支 V2
```

本仓库的链接：

- `packages/ati-shared-sdk -> ../../ati-shared-sdk`
- `public -> ../algo-trader-ib`

Cloud 的链接：

- `../cloud/packages/ati-shared-sdk -> ../../ati-shared-sdk`

网站边界：

- ATI 产品网站：`../cloud/frontend`，生产域名 `ati.broyustudio.com`
- Cloud Studio：`../cloud/frontend-studio`，生产域名 `ati-studio.broyustudio.com`
- BroYu Studio 官网：`../winglight.github.io`，生产域名 `broyustudio.com`
- `../cloud/official-site` 是旧单页，不再是官网真实源码

## VPS 代码修改与部署纪律

- 严禁直接在 VPS 工作区内修改任何受 Git 管理的代码、脚本或配置文件，也不得在 VPS 上实施临时热修后继续保留未提交改动。
- 所有代码变更必须先在本地对应仓库完成，经过必要测试后提交到 Git，并推送到远程仓库。
- 远程仓库推送成功后，才可登录 VPS 执行更新脚本获取并部署最新代码；Cloud 更新使用 `scripts/deploy/deploy_update_cloud.sh`（VPS 入口为 `~/deploy_update.sh`）。
- VPS 仅用于部署、运行、日志查看和只读排查。若排查发现 VPS 工作区存在代码改动，必须先停止更新，确认改动来源并将需要保留的内容迁回本地走正常提交、推送流程；不得直接覆盖或绕过工作区检查。
