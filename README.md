# Algo Trader

## 项目简介
Algo Trader 是一个围绕 Interactive Brokers 网关构建的自动化量化交易平台后端雏形。当前仓库聚焦于后端基础能力的搭建：使用 FastAPI 作为网关框架，整合日志、Redis 消息总线、内存队列、数据库访问层以及策略运行时配置等模块，为后续拆分服务与前端可视化奠定基础。

## 当前功能模块
- **FastAPI 主程序**：`src/server` 提供 `create_app()` 工厂、生命周期管理、认证中间件、WebSocket 集线器及健康检查、文档聚合等路由，能够在启动阶段统一初始化日志、Redis、数据库与内部队列资源。
- **配置管理**：通过 `AppSettings` 支持从环境变量加载应用元信息、CORS、JWT、托管子服务与 WebSocket 通道配置，便于在 `.env` 或部署环境中集中控制行为。
- **统一日志**：`src/app_logging` 实现结构化 JSON 日志、按天滚动、`request_id` 上下文绑定与控制台输出开关，可在任意服务中一致化记录关键事件。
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
4. 初始化配置：复制 `.env.example` 为 `.env`，按需修改管理员账号、JWT 密钥、Redis/MariaDB 等连接参数。
5.（可选）准备本地数据：可以直接使用 `demo/db.sql` 在 SQLite/MariaDB 中初始化基础表结构，并按需创建 `data/` 与 `logs/` 目录存放持久化文件。

### Account 服务配置

Account 服务会在启动时根据环境变量自动创建 IB 客户端工厂。若未显式注入 `AccountServiceResources.ib_client_factory`，应用会读取
`ACCOUNT_AUTO_CONFIGURE_IB`（默认为开启）并使用 `IB_` 前缀的变量构造 `IBAsyncClient`。推荐步骤如下：

1. 仓库已随附 `config/.env.account.example` 作为默认模板，可直接复制为 `.env.account` 后按需修改；如需重新生成或覆盖配置，可执行：
   ```bash
   python scripts/generate_account_env.py
   ```
   脚本会在 `config/.env.account`（或通过 `--output` 指定的路径）写入一份可编辑的模板，并自动读取主程序 `.env` 中的 `REDIS_URL`、`MARIADB_*` 与 `IB_*` 配置，确保各服务使用一致的连接参数，可按部署环境微调后
   导入到进程环境（或合并到主 `.env`）。
2. 确认 `IB_GATEWAY_HOST`、`IB_GATEWAY_PORT`、`IB_CLIENT_ID` 等值与实际 IB Gateway/TWS 一致；如需禁用自动注入，可将
   `ACCOUNT_AUTO_CONFIGURE_IB` 设置为 `0` 并通过自定义 `AccountServiceResources` 注入工厂。

### Orders 服务配置

Orders 服务与账户服务类似，会在启动时依据环境变量构建 Redis 发布通道、默认交易参数以及 IB 客户端。仓库新增 `config/orders.env.example` 模板，可通过以下命令重新生成：

```bash
python scripts/generate_orders_env.py
```

脚本默认写入 `config/orders.env`（可通过 `--output` 调整路径），模板涵盖 `ORDERS_*`、`IB_*` 与 `ORDERS_DATABASE_DSN`、`REDIS_URL` 等字段。部署时请根据实际的 IB 网关客户端 ID、Redis/MariaDB 地址与事件通道前缀进行修改；若需要禁用自动注入，可将 `ORDERS_AUTO_CONFIGURE_IB` 设为 `0` 并在应用工厂中显式注入 `OrdersServiceResources.ib_client_factory`。

### Market Data 服务配置

Market Data 服务需要共享主程序的 Redis/文件目录以及 IB 行情连接参数。仓库提供 `config/market_data.env.example` 模板，并支持通过脚本重新生成：

```bash
python scripts/generate_market_data_env.py
```

脚本默认写入 `config/market_data.env`（可通过 `--output` 自定义路径），会读取当前环境中的 `REDIS_URL`、`MARKET_DATA_PATH` 与 `IB_*` 变量生成一份可编辑模板。部署时可根据目标环境补充频道前缀、节流参数或独立的 IB 客户端 ID，随后将 `.env.market_data` 注入服务进程即可。

### 同步服务专用配置

所有与 IB Gateway、MariaDB 与 Redis 相关的连接信息统一保存在项目根目录的 `.env`（若未提供则回退到 `.env.example`）。执行 `python scripts/sync_service_envs.py` 可自动将 `config/<service>.env.example` 模板复制为 `.env.<service>`，并将上述共享配置注入到各服务文件中，确保所有服务使用一致的连接参数。支持通过 `--overwrite` 覆盖已有文件，或在命令末尾附加服务名称仅同步部分服务：

```bash
python scripts/sync_service_envs.py orders market_data
```

### 启动 FastAPI 服务
开发模式下可使用 Uvicorn 启动主程序：
```bash
uvicorn src.server.application:create_app --factory --reload --host 0.0.0.0 --port 8000
```
应用启动后可访问：http://localhost:8000/docs 查看交互式接口文档，或使用 `/health/live`、`/health/ready` 检查运行状态。

### 使用 Docker Compose（一键启动 Redis/MariaDB）
仓库提供 `docker-compose.yml` 和基础 `Dockerfile`，用于在本地快速启动后端与依赖：
```bash
docker compose up -d --build
```
Compose 会自动构建后端镜像，并拉起 Redis、MariaDB 等服务（默认挂载 `data/`、`logs/` 目录）。停止服务可执行 `docker compose down`。

### 运行测试（可选）
安装测试依赖后执行：
```bash
pip install pytest pytest-asyncio
pytest
```
测试覆盖日志、数据库、Redis、队列、策略以及 FastAPI 路由等关键模块，有助于验证环境是否配置正确。

## 前端开发
前端采用 React + TypeScript + Vite 实现，代码位于 `frontend/` 目录，已完成基础框架与路由骨架：

```bash
cd frontend
npm install
npm run dev
```

也可以使用仓库根目录的自动化脚本（会在缺少依赖时自动执行 `npm install` 并绑定 `0.0.0.0`）：

```bash
./scripts/frontend.sh dev
```

开发服务器默认运行在 http://localhost:5173 ，后续将在此基础上接入主程序提供的 REST 与 WebSocket 接口，实现实时行情、订单、风险等模块的可视化。

生产部署可通过内置的多阶段 `frontend/Dockerfile` 构建镜像，或使用 `docker compose up -d frontend backend` 同时启动后端与前端容器。

### 后端服务启动脚本

仓库同样提供 `scripts/backend.sh` 用于统一管理 API 网关及多个微服务。常用方式如下：

```bash
# 启动所有后端服务，按 Ctrl+C 可统一退出
./scripts/backend.sh start

# 单独运行 API 网关或指定微服务
./scripts/backend.sh api --reload
./scripts/backend.sh market-data
```

脚本默认会读取仓库根目录 `.env` 以及各服务在 `config/` 目录下的环境文件（若不存在则自动回落到 `.example` 模板），也支持通过环境变量覆盖行为：

- `BACKEND_PYTHON`：指定 Python 解释器（默认 `python`）。
- `BACKEND_BASE_ENV`：自定义全局 `.env` 路径。
- `BACKEND_<SERVICE>_HOST` / `BACKEND_<SERVICE>_PORT`：覆盖服务监听地址与端口，例如 `BACKEND_ACCOUNT_PORT=8200`。
- `BACKEND_<SERVICE>_ENV`：覆盖单个服务的专属配置文件。

如需仅调整传递给 Uvicorn 的参数，可以在命令后追加，例如 `./scripts/backend.sh start --reload` 会为所有服务启用热重载。

## 后续规划
下一阶段将补充账户、订单、风控等微服务，以及前端界面与实时可视化能力，逐步构建完整的自动化交易闭环。
