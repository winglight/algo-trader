# Algo Trader

## 项目简介
Algo Trader 是一个围绕 Interactive Brokers 网关构建的自动化量化交易平台后端雏形。当前仓库聚焦于后端基础能力的搭建：使用 FastAPI 作为网关框架，整合日志、Redis 消息总线、内存队列、数据库访问层以及策略运行时配置等模块，为后续拆分服务与前端可视化奠定基础。

## 当前功能模块
- **FastAPI 主程序**：`src/server` 提供 `create_app()` 工厂、生命周期管理、认证中间件、WebSocket 集线器及健康检查、文档聚合等路由，能够在启动阶段统一初始化日志、Redis、数据库与内部队列资源。
- **配置管理**：通过 `AppSettings` 支持从环境变量加载应用元信息、CORS、JWT、托管子服务与 WebSocket 通道配置，便于在 `.env` 或部署环境中集中控制行为。
- **统一日志**：`src/app_logging` 实现结构化 JSON 日志、按天滚动、`request_id` 上下文绑定与控制台输出开关，可在任意服务中一致化记录关键事件。默认过滤 IB API 取消订阅错误（代码 300，消息 “Can't find EId”），避免噪声干扰定位真实问题。
- **Redis 客户端封装**：提供 `RedisSettings`、`RedisClientManager` 与 `PubSubChannel`，涵盖连接初始化、健康检查、JSON 序列化及发布/订阅封装，方便与消息总线集成。
- **内存任务队列**：`src/queue_manager` 包含可见性超时、指数退避重试与异步 Worker 封装，支持后续订单、风控等子服务调度任务。
- **数据库访问层**：`src/database` 提供基于异步引擎的会话工厂、仓储基类、初始化/迁移工具，当前默认以 SQLite 适配单元测试，未来可切换到 MariaDB。
- **Parquet I/O**：`src/parquet_io` 封装 PyArrow Schema 校验、分区写入与区间读取，支持将历史行情落盘至 `data/` 目录。
- **策略运行时配置**：`src/strategy` 定义策略时间窗与周末跳过逻辑，可序列化导出/更新，为策略服务提供统一的调度规则。
- **IB 连接封装**：`src/ib` 提供 Gateway 配置数据类、会话租约注册表、带重连/主备切换的异步连接管理器以及 `IBServiceClient` 模板，帮助订单、行情等服务便捷地获取并释放稳定的 IB API 会话，并通过模拟工作负载测试验证多租约并发与主备故障切换能力。

## 目录速览
```
├── src/              # 后端源码（服务网关、日志、Redis、队列、数据库、策略等）
├── tests/            # Pytest 用例，覆盖核心模块行为
├── demo/             # 示例数据库脚本、策略样例等开发素材
├── docs/             # 各模块设计文档与需求规范
├── frontend/         # React + Vite 主程序前端项目
├── data/             # 默认数据存储路径（Parquet、数据库文件等）
└── logs/             # 默认日志输出目录
```

## 环境要求
- Python 3.10+
- 可选：Redis（用于实际运行消息总线）、MariaDB（生产环境持久化），开发阶段默认可使用内建内存实现或 SQLite。
- 若使用 Parquet 读写功能需额外安装 `pyarrow`。
- GPU/深度学习环境建议运行 `python scripts/env/generate_ai_model_ops_env.py --check` 收集硬件、服务与依赖状态，并根据报告补齐缺失模块或驱动。

## OKX 配置

OKX 子项目在 `algo-okx/config/settings.py` 中提供了集中式的 `Settings` 读取入口，会先加载根目录 `_env_shared.py` 提供的共享变量，再合并 `.env`、`algo-okx/config/core.env`（如存在）以及当前进程环境，最终生成 REST、WebSocket、限频与沙盒配置段。快速接入方式如下：

1. 将 `algo-okx/config/core.env.example` 复制为 `algo-okx/config/core.env`，根据实际的 OKX API Key、WebSocket 入口与限频需求进行调整。
2. 如需自动化初始化，可在自定义的 `scripts/setup_env.sh` 中调用上述示例文件（或在该脚本可用时直接运行它），统一生成 `.env` 与 OKX 子项目配置。
3. 启动 OKX 相关服务或测试前调用 `Settings()`，即可在一个对象中获取 `api`、`websocket`、`rate_limit`、`sandbox` 等字段。

## 分钟级模型流水线
- [分钟级趋势模型 Playbook](docs/minute_model_playbook.md)：涵盖 `minute_models` 管线步骤、样例数据生成、Runbook 索引与质量检查清单。
- [分钟级模型 Runbook 集合](docs/runbooks/minute_models)：按模型拆分的运行手册，覆盖环境准备、训练命令、调优与回滚步骤。
- [分钟级模型故障排查](docs/troubleshooting_minute_models.md)：列举环境、数据、训练与注册表常见问题的定位步骤。

## 快速开始
1. 克隆仓库并切换目录：
   ```bash
   git clone <repo-url>
   cd algo-trader
   ```
2. （推荐）创建虚拟环境：
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Windows 使用 .venv\Scripts\activate
   ```
3. 安装依赖：
   ```bash
   pip install -r requirements.txt
   ```
4. （可选）安装模型依赖与环境检查：
   ```bash
   ./scripts/ai/bootstrap_models.sh --models tft,patchtst
   python scripts/env/generate_ai_model_ops_env.py --check --overwrite
   ```
   `bootstrap_models.sh` 会按模型读取 `requirements/models/*.txt` 执行安装，并结合 `config/env_check_report.json` 提示缺失组件；`--check` 会在生成 `.env` 的同时输出 `env_check_report.json`。
5. 初始化配置：复制 `.env.example` 为 `.env`，按需修改管理员账号、JWT 密钥、Redis/MariaDB 等连接参数。
6.（可选）准备本地数据：可以直接使用 `demo/db.sql` 在 SQLite/MariaDB 中初始化基础表结构，并按需创建 `data/` 与 `logs/` 目录存放持久化文件。

### Account 服务配置

Account 服务会在启动时根据环境变量自动创建 IB 客户端工厂。若未显式注入 `AccountServiceResources.ib_client_factory`，应用会读取
`ACCOUNT_AUTO_CONFIGURE_BROKER_RUNNER`（默认为开启）并通过 Broker Runner 统一接入真实 broker。推荐步骤如下：

1. 仓库已随附 `config/.env.account.example` 作为默认模板，可直接复制为 `.env.account` 后按需修改；如需重新生成或覆盖配置，可执行：
   ```bash
   python scripts/env/generate_account_env.py
   ```
   脚本会在 `config/.env.account`（或通过 `--output` 指定的路径）写入一份可编辑的模板，并自动读取主程序 `.env` 中的 `REDIS_URL`、`MARIADB_*` 与 Broker Runner 相关配置，确保各服务使用一致的连接参数，可按部署环境微调后
   导入到进程环境（或合并到主 `.env`）。
2. 如需接入真实 IB Gateway/TWS，请在 `config/broker_runner_service.env` 中确认 `BROKER_RUNNER_IB_*` 配置；如需禁用自动注入，可将
   `ACCOUNT_AUTO_CONFIGURE_BROKER_RUNNER` 设置为 `0` 并通过自定义 `AccountServiceResources` 注入工厂。

### Orders 服务配置

Orders 服务与账户服务类似，会在启动时依据环境变量构建 Redis 发布通道、默认交易参数以及 IB 客户端。仓库新增 `config/orders_service.env.example` 模板，可通过以下命令重新生成：

```bash
python scripts/env/generate_orders_env.py
```

脚本默认写入 `config/orders_service.env`（可通过 `--output` 调整路径），模板涵盖 `ORDERS_*`、`IB_*` 与 `ORDERS_DATABASE_DSN`、`REDIS_URL` 等字段。部署时请根据实际的 IB 网关客户端 ID、Redis/MariaDB 地址与事件通道前缀进行修改；若需要禁用自动注入，可将 `ORDERS_AUTO_CONFIGURE_IB` 设为 `0` 并在应用工厂中显式注入 `OrdersServiceResources.ib_client_factory`。

### Market Data 服务配置

Market Data 服务需要共享主程序的 Redis/文件目录以及 IB 行情连接参数。仓库提供 `config/market_data_service.env.example` 模板，并支持通过脚本重新生成：

```bash
python scripts/env/generate_market_data_env.py
```

脚本默认写入 `config/market_data_service.env`（可通过 `--output` 自定义路径），会读取当前环境中的 `REDIS_URL`、`MARKET_DATA_PATH` 与 `IB_*` 变量生成一份可编辑模板。部署时可根据目标环境补充频道前缀、节流参数或独立的 IB 客户端 ID，随后将 `.env.market_data` 注入服务进程即可。

#### DOM 流断线重连与不支持检测

- 服务仅在“从未接收到任何 DOM 数据”且出现 IB 错误（如 `10089`、`10092`、`309` 或文案包含“deep market data is not supported”）时，判定为不支持并禁用该订阅的 DOM 能力，同时发布占位快照。
- 一旦已经成功接收过 DOM 数据，后续的 IB 错误会被视为瞬时问题，服务会按照 `restart_delay` 与 `should_auto_restart` 配置自动重启流，不会禁用订阅。这可避免“订阅成功后数秒即自断”的误判。

### Backfill 队列与历史数据落盘

1. `.env.example` 已包含 `BACKFILL_QUEUE_NAME=backfill`，复制为 `.env` 后无需手动添加即可启用回补队列。主程序会在启动时使用 `QUEUE_*` 公共参数（可选）创建同名 `TaskQueue`。
2. 确认 Market Data 服务已在注册中心中注册为 `market-data`，并为该服务生成 `.env.market_data`，保证双方共享相同的 `MARKET_DATA_PATH`。
3. 安装依赖时会拉取 `pyarrow`，该库用于将回补结果写入 `data/market-data` 下的 Parquet 文件；若使用自定义环境，请确保执行 `pip install -r requirements.txt` 后再启动服务。
4. 启动主程序后，若配置了 `BACKFILL_QUEUE_NAME` 且可访问 Market Data 服务，后台会自动运行回补 Worker：
   - 新的 `/data/market/backfill` 任务入队后会被 Worker 消费，调用 Market Data 服务补齐指定时间段的 1m K 线。
   - 补数成功会在 `data/market-data/<timeframe>/<symbol>/<YYYY>/<MM>/<DD>/` 生成新的 Parquet 文件，并自动刷新目录索引，前端可立即读取。
   - 如果 Market Data 服务暂不可达或缺少 `pyarrow`，Worker 会在日志中给出提示并重新排队任务。

### 使用本地脚本实时执行补录

若希望在不启动 FastAPI 后端的情况下直接触发补录，可使用 `scripts/data/run_backfill.py`：

1. 安装依赖（确保包含 `pyarrow`、`httpx` 等库）：
   ```bash
   pip install -r requirements.txt
   ```
2. 执行脚本并指定行情服务地址、标的、时间范围等参数：
   ```bash
   python scripts/data/run_backfill.py \
     --service-url http://127.0.0.1:8102 \
     --symbol MNQ \
     --timeframe bar_1m \
     --start 2025-01-01T00:00:00Z \
     --end 2025-11-01T00:15:00Z \
     --output-dir data/market-data
   ```

脚本会复用后端的 `BackfillManager`、`MarketDataServiceClient` 和 `HistoricalDataProvider`，在本地立即执行补录并将进度实时打印到终端，生成的 Parquet 文件会写入 `--output-dir` 指定的目录。

### 启动 FastAPI 服务
开发模式下可使用 Uvicorn 启动主程序：
```bash
uvicorn src.server.application:create_app --factory --reload --host 0.0.0.0 --port 8000
```
应用启动后可访问：http://localhost:8000/docs 查看交互式接口文档，或使用 `/healthz` 检查运行状态。

#### OpenAPI 聚合与服务自检

主程序提供 `/system/docs/aggregate` 聚合端点，会返回自身与所有已注册下游服务的 OpenAPI 文档摘要：

- `core`：主程序自身的完整 OpenAPI（含账户、订单、市场数据、日志等路由），包含路径/标签数量、生成时间与原始 JSON 文档。
- `services`：每个子服务的抓取结果，携带状态（`online`/`offline`/`stale`）、最后同步时间以及聚合统计信息。
- `summary`：聚合生成时间、全局路径数、标签数与失败服务列表，便于前端一次性展示健康状态。

当某个服务暂时不可达时，端点会返回缓存中的上一次成功抓取结果，并将状态标记为 `stale`。前端文档页面与后端单测均依赖该接口，建议在部署环境中为每个子服务设置正确的 `OPENAPI_URL`。
如需访问带鉴权的 OpenAPI 文档，可在 `.env` 中设置 `APP_SERVICE_OPENAPI_AUTH_HEADER_NAME` 与
`APP_SERVICE_OPENAPI_AUTH_HEADER_VALUE`，系统会为所有文档抓取请求附加统一的 Header（例如
`Authorization: Bearer <token>`），`/system/services` 与 `/system/docs/aggregate` 均会复用该配置。

#### 系统日志 API

为支撑前端日志页面，主程序暴露以下接口：

- `GET /system/logs`：分页返回最新日志条目，可通过 `level`（INFO/WARN/ERROR 等）、`search`、`since`/`until` 时间戳过滤，默认按生成时间倒序排列。
- `GET /system/logs/stream`：长轮询接口，接受上一条日志的 `last_sequence` 并返回增量更新，同时回传缓存窗口信息（`window_start`、`window_end`、`has_more`）。

若部署环境使用自定义日志目录，请在 `.env` 中设置 `LOG_DIRECTORY`。接口会自动识别 JSON 与纯文本日志并统一格式化输出。

### 使用 Docker Compose（一键启动 Redis/MariaDB）
仓库提供 `docker-compose.yml` 和基础 `Dockerfile`，用于在本地快速启动后端与依赖：
```bash
docker compose up -d --build
```
Compose 会自动构建后端镜像，并拉起 Redis、MariaDB 等服务（默认挂载 `data/`、`logs/` 目录）。停止服务可执行 `docker compose down`。

### 运行测试（可选）
安装测试依赖后执行：
```bash
pip install -r requirements.txt
pytest
```
如需运行可选的市场数据单测，请额外安装 `pyarrow`：
```bash
pip install pyarrow
pytest tests/market_data
```

后端新增的服务发现与容器重启测试使用 `pytest-asyncio` 配合 `AsyncMock` 模拟 Redis 与 Docker API，因此在本地或 CI 环境中无需启动真实的 Redis/Docker 服务。确保按照根目录 `requirements.txt` 安装依赖后即可运行：
```bash
pytest tests/server/test_discovery_async.py tests/server/test_service_controller.py
```

前端可使用以下命令进行质量检查：
```bash
cd frontend
npm run lint
```
运行前端单测需先通过 `npm install` 安装 `@testing-library/react`、`@testing-library/user-event`、`jsdom` 等开发依赖；测试会在 Node + JSDOM 环境中模拟服务状态面板的渲染、自动刷新与重启交互：
```bash
cd frontend
npm run test
```
测试覆盖日志、数据库、Redis、队列、策略以及 FastAPI 路由等关键模块，前端则通过 Redux store 与真实接口交互，建议在提交前全部运行。

## 前端开发
前端采用 React + TypeScript + Vite 实现，代码位于 `frontend/` 目录，已完成仪表盘、订单、通知、日志、系统设置、文档等业务页面，并与后端 REST/WebSocket 接口打通：

```bash
cd frontend
npm install
npm run dev
```

也可以使用仓库根目录的自动化脚本（会在缺少依赖时自动执行 `npm install` 并绑定 `0.0.0.0`）：

```bash
./scripts/run/frontend.sh dev
```

开发服务器默认运行在 http://localhost:5173 。前端会在启动时请求以下核心接口：

- `/system/info`、`/services`：展示主程序与下游微服务状态。
- `/system/docs/aggregate`：渲染文档页面摘要及下载链接。
- `/orders/*`、`/notifications/*`：驱动订单列表、批量撤单、通知中心。
- `/system/logs`、`/system/logs/stream`：提供日志分页浏览与增量刷新。

若后端暂未运行，上述页面会显示离线/错误状态，并在后台定期重试。生产部署可通过内置的多阶段 `frontend/Dockerfile` 构建镜像，或使用 `docker compose up -d frontend backend` 同时启动后端与前端容器。

### AI Model Ops 前端工作台

`frontend-model-ops/` 目录提供了模型运维工作台的独立前端。运行该项目时请注意：

- 开发服务器会尝试读取 `VITE_MODEL_OPS_API_BASE_URL`，指向 FastAPI 暴露的 `/ai-model-ops` 根路径（示例：`http://localhost:8000/ai-model-ops`）。未显式配置时，前端会基于 `window.location` 回退到 `http://localhost:8000/ai-model-ops` 等绝对地址，避免请求落在 Vite 自身的 5173/5181 端口。
- Vite 的 `dev` 服务器已经内置 `/ai-model-ops` 代理到 `http://localhost:8000`，因此在本地同时启动后端（默认 8000 端口）即可直接访问，无需额外配置反向代理。
- 部署到其他环境时务必显式设置 `VITE_MODEL_OPS_API_BASE_URL`（或生成对应的 `.env.local`），确保请求能够路由到正确的后端域名与端口。

### 仪表盘 QA 与文档

- [Dashboard 前端 QA 记录](docs/frontend/dashboard_qa_report.md)：列出了自动化检查与手动验证用例，可用于回归测试与交接培训。

### 前端调试与监控

- 使用 `npm run lint` 保持 TypeScript/React 代码风格一致；CI 同样依赖该命令。
- 仪表盘会在初始化阶段串联账户、订单、通知等接口，并持续通过 WebSocket/轮询刷新。
- 日志页面支持按级别、关键字筛选，并在收到增量数据时高亮“实时跟踪”状态。
- 文档页面根据 `online`/`stale`/`offline` 状态展示不同颜色的标签，帮助快速识别服务健康度。

### 后端服务启动脚本

仓库同样提供 `scripts/run/backend.sh` 用于统一管理 API 网关及多个微服务。常用方式如下：

```bash
# 启动所有后端服务，按 Ctrl+C 可统一退出
./scripts/run/backend.sh start

# 单独运行 API 网关或指定微服务
./scripts/run/backend.sh api --reload
./scripts/run/backend.sh market-data
```

脚本默认会读取仓库根目录 `.env` 以及各服务在 `config/` 目录下的环境文件（若不存在则自动回落到 `.example` 模板），也支持通过环境变量覆盖行为：

- `BACKEND_PYTHON`：指定 Python 解释器（默认 `python`）。
- `BACKEND_BASE_ENV`：自定义全局 `.env` 路径。
- `BACKEND_<SERVICE>_HOST` / `BACKEND_<SERVICE>_PORT`：覆盖服务监听地址与端口，例如 `BACKEND_ACCOUNT_PORT=8200`。
- `BACKEND_<SERVICE>_ENV`：覆盖单个服务的专属配置文件。

如需仅调整传递给 Uvicorn 的参数，可以在命令后追加，例如 `./scripts/run/backend.sh start --reload` 会为所有服务启用热重载。

#### 策略看门狗（watchdog）

- `./scripts/run/backend.sh main` 会在启动核心服务后自动拉起 `tools/strategy_watchdog.py`（见 `start_watchdog`）。
- `./scripts/run/backend.sh start` 与 `./scripts/run/backend.sh restart` **不会**自动启动看门狗；如需启用请单独运行：

```bash
python3 tools/strategy_watchdog.py --interval 60 --startup-delay 15
```

- Docker/compose 模式下默认也**不会**启动看门狗。需要额外添加一个容器/宿主机任务来运行 `tools/strategy_watchdog.py`，或自行编排为 sidecar 服务。

## 后续规划
下一阶段将补充账户、订单、风控等微服务，以及前端界面与实时可视化能力，逐步构建完整的自动化交易闭环。
