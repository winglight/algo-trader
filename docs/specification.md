# 项目开发规范与基线说明

本文档汇总《开发需求文档》《开发计划》中的约定以及补充指令，作为后续迭代的统一参考基线。

## 1. 总体目标与技术栈
- 平台需与 Interactive Brokers (IB) 网关集成，覆盖行情获取、策略执行、订单处理、风控与通知的闭环自动化交易能力。
- 后端整体基于 FastAPI 架构，采用微服务拆分：主程序网关、Broker Runner、Account、Orders、Market Data、Strategy、Risk 等服务通过 REST API 与消息总线协同。
- 前端采用 React.js 构建单页应用，侧重实时可视化（K 线、行情深度、账户与订单面板等）以及策略/风控配置交互。
- 微服务间使用 Redis 发布/订阅作为实时消息总线，同时配合 MariaDB 持久化结构化数据，必要时补充本地 Parquet/数据缓存。

## 2. 目录与代码组织
- 后端源代码统一位于 `src/` 目录，禁止再使用 `algo_trader` 作为包名或目录前缀。
- 前端代码统一位于 `frontend/` 目录，保持与后端完全分离的构建流程。
- 项目根目录需预置 `logs/` 与 `data/` 目录（或在部署脚本中自动创建），所有服务共享相同结构以存放日志与业务数据。
- 日志模块位于 `packages/ati-shared-sdk/src/ati_shared_sdk/app_logging`，作为各服务复用的统一日志入口。
- 通用模块位于 `packages/ati-shared-sdk/src/ati_shared_sdk/common`，主程序位于 `src/server`，服务模块位于 `src/<service>`（如 `src/market_data`、`src/orders`、`src/risk_service`、`src/strategy_service`）。
- 通用集成模块：`packages/ati-shared-sdk/src/ati_shared_sdk/app_logging`、`src/config`、`packages/ati-shared-sdk/src/ati_shared_sdk/data_layer`、`packages/ati-shared-sdk/src/ati_shared_sdk/database`、`packages/ati-shared-sdk/src/ati_shared_sdk/queue_manager`、`packages/ati-shared-sdk/src/ati_shared_sdk/redis_client`、`src/parquet_io`、`src/ib`。
- 依赖规则：主程序与各服务仅依赖通用模块；主程序与服务之间、服务之间禁止直接代码依赖。

## 3. 配置与环境变量
- 所有敏感配置与部署参数通过 `.env` 文件注入；版本库内仅提交 `.env.example` 作为示例，开发者需基于示例复制生成实际的 `.env`。
- 自 2024Q3 起，根目录 `.env.example` 作为所有服务与生成脚本的“单一事实来源”维护默认值。`scripts/env/_env_shared.py` 提供 `load_shared_env_values`、`apply_root_env_overrides`、`render_env_template` 等辅助函数，生成脚本与测试会先解析 `.env.example`，再叠加 `.env` 与当前进程的环境变量，确保本地运行、CI、部署脚本三者的默认值一致。【F:scripts/env/_env_shared.py†L99-L245】【F:tests/scripts/test_env_shared.py†L19-L120】
- 业务服务在 `src/*/config.py` 中提供 `load_*_example_defaults()`（如 `load_market_data_example_defaults`、`load_optimizer_example_defaults` 等），内部读取对应的 `config/*.env.example` 模板构造基线配置。FastAPI 应用工厂、pytest fixture 与环境生成脚本均复用这些加载器，避免硬编码默认值造成漂移。【F:src/market_data/config.py†L18-L204】【F:src/optimizer_service/config.py†L17-L177】
- 基础示例变量见根目录 `.env.example`，涵盖：
  - 应用环境：`APP_ENV`、`APP_NAME`、`APP_VERSION`、`APP_DEBUG`、`APP_DOCS_URL`、`APP_REDOC_URL`、`APP_OPENAPI_URL`、`APP_CORS_ENABLED`、`APP_CORS_ALLOW_ORIGINS`、`APP_CORS_ALLOW_METHODS`、`APP_CORS_ALLOW_HEADERS`、`LOG_LEVEL`、`LOG_DIR`、`DATA_DIR`。
  - 认证凭据：`ADMIN_USERNAME`、`ADMIN_PASSWORD`、`JWT_SECRET`、`TOKEN_EXPIRE_MINUTES`。
  - Broker Runner：legacy 模式使用 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`；Phase 2 可通过 `BROKER_RUNNER_PROFILE_REGISTRY_ENABLED`、`BROKER_RUNNER_ENABLED_ADAPTERS`、`BROKER_RUNNER_DEFAULT_ADAPTER_ID`、`BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY` 启用只读 profile registry；adapter 参数使用隔离的 `BROKER_RUNNER_SIM_*`、`BROKER_RUNNER_IB_*`、`BROKER_RUNNER_ALPACA_*` 命名空间。IBKR profile 可通过 `BROKER_RUNNER_IBKR_PAPER_PROVIDER=core|package` 显式选择实现，默认 `core`；选择 `package` 时必须存在 `algo_trader.broker_adapters:ibkr_paper` entry point，缺失或非法值必须启动失败，禁止自动 fallback。Alpaca Paper 仅允许审核过的 `alpaca_paper` entry point，支持美股/ETF，不支持期货、期权、crypto、零股、盘前盘后和改单；package 未安装、配置不完整、能力不匹配或连接失败时必须明确失败，不得切回 Sim/IB。
  - Redis 参数：`REDIS_URL`（示例：`redis://127.0.0.1:6379/0`，如需 TLS 使用 `rediss://`）。
  - MariaDB 访问：`MARIADB_URL`（示例：`mariadb://user:pass@127.0.0.1:3306/algo_trader`）、`MARIADB_POOL_SIZE`、`MARIADB_MAX_OVERFLOW`、`MARIADB_POOL_RECYCLE`、`MARIADB_RETRY_ATTEMPTS`、`MARIADB_RETRY_BASE_DELAY`。
  - 功能开关：`ENABLE_NOTIFICATIONS`、`ENABLE_WEBSOCKET_PUSH`。
  - 队列管理：`QUEUE_VISIBILITY_TIMEOUT`（秒）、`QUEUE_MAX_ATTEMPTS`、`QUEUE_BASE_DELAY`、`QUEUE_BACKOFF_MULTIPLIER`、`QUEUE_MAX_DELAY`，用于统一调整任务重试与可见性超时策略。
- 后续新增服务需同步在规范中登记新的环境变量含义与默认值建议。
- Broker Runner 服务提供 `src.broker_runner.application:create_app`，默认端口 `8115`，服务发现注册名为 `broker-runner`。Account、Orders、Market Data 不再直接创建 IB 客户端；默认通过服务发现访问 Broker Runner，并通过 `BrokerRunnerClient` 使用统一 broker 协议。Profile registry 默认关闭，旧安装继续使用 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`；显式启用后 Runner 只允许已登记且 enabled 的 profile，并在启动时读取唯一 active profile。Redis selection key 不存在才使用 default；key 无效、配置错误、插件/SDK 不可用或 selection store 故障时启动失败，不得回退到 Sim。Phase 2 的 `GET /broker/profiles` 仅返回脱敏只读投影，不提供切换或 Redis 写入。IBKR Paper 等真实 broker adapter 配置不得放回 Account、Orders、Market Data 的 env。
- Phase 5 受控 adapter switch 默认关闭。启用后主 API 是唯一 selection writer，使用 Redis lock、persistent gate、operation/idempotency 和 previous→target CAS；Runner 仍只在进程启动时读取 selection，不执行热切换。切换必须先 gate 再进行 current/target 双端无挂单、无 partial fill、无持仓、无运行策略检查，所有重启只委托 service-watchdog。Orders submit、Legacy Strategy start 和 Strategy Spec deployment start 在 gate 期间由后端拒绝；cancel/reconcile/stop 保持可用。目标失败仅回滚 previous adapter，rollback 失败保持 gate 并进入 `failed_manual_intervention`，不得自动 fallback 到 Sim。仅在 `BROKER_ADAPTER_SWITCH_POSITION_OVERRIDE_ENABLED=true`、请求明确携带 `allow_current_positions=true` 和非空审计原因时，允许人工批准忽略 previous/current broker 与 Account 的持仓 blocker；目标持仓、挂单、partial fill、运行策略和其余健康检查仍不可绕过，operation 必须持久化授权项与原因。该维护开关默认且常态为 false。状态通过 `broker.adapter.switch.*` 和 `broker.adapter.changed` WebSocket 事件主动推送，前端不得轮询。
- Phase 8 的正式 control-plane OpenAPI 包含 `GET /runtime/broker-adapters`、target `validate`、`activate`、operation 查询和 `recover` 的显式响应 schema。真实 E2E 必须使用单步、fail-closed 驱动与脱敏 evidence；Paper 操作固定 allowlist 和数量上限，unknown outcome 只能按 client order ID 对账，禁止盲目重发。Market Data 的 Broker Runner cooldown 升级恢复必须在释放 restart lock 后执行 Gateway→Runner→Market Data 有序链路，避免递归获取同一锁。
- Phase 6 主程序顶部栏 adapter selector 由 `VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED` 独立控制且默认关闭。关闭或控制面不可用时只显示当前 adapter 的只读 badge；开启后，profile 顺序、可选状态、blocker 与 operation 终态均以后端脱敏投影为准，前端不得自行计算交易安全条件。普通 UI 的 activate body 固定为 `{}`，不得映射或发送 credential、account、`authorized_overrides`、`override_reason` 或 position override。每次确认只生成一个稳定 `Idempotency-Key`；进度只消费主 WebSocket 的 `broker.adapter.switch.*` / `broker.adapter.changed`，首次连接与每次真实重连仅执行一次 REST reconciliation，禁止 operation polling。业务拒绝使用 warning/info toast，网络、5xx 与协议错误使用 error toast。frontend 容器只能由 service-watchdog 固定 allowlist 重启。
- Strategy Studio 服务提供 `cloud/scripts/env/generate_service_env.py strategy_studio` 与 `cloud/cloud/config/strategy_studio_service.env.example`，用于生成独立工作台服务环境；运行时不得加载根目录 `.env`，必须在 `cloud/config/strategy_studio_service.env` 或进程环境中显式提供 `REDIS_URL` 与 `MARIADB_URL`。工作区、workflow、binding 与 run 数据均存储在 MariaDB，不再读取 `STRATEGY_STUDIO_WORKSPACE_PATH` 或 `STRATEGY_STUDIO_TEMPLATE_PATH`。市场数据地址通过 Redis 服务发现解析，关键变量包括 `STRATEGY_STUDIO_MARKET_DATA_REQUEST_TIMEOUT`、`STRATEGY_STUDIO_SIGNAL_CHANNEL` 与服务注册/发现配置。
- ATI 公网域名职责必须严格分离：
  - `https://ati.broyustudio.com`：云平台会员、账户、订阅和管理页面入口，只提供浏览器页面，不作为 API 基地址。
  - `https://ati-studio.broyustudio.com`：Cloud Strategy Studio 浏览器页面及本地会员绑定弹窗入口，只提供页面，不作为 API 基地址。
  - `https://ati-gateway.broyustudio.com`：云平台、Strategy Studio、Agents 的公网 API 与 WebSocket 唯一入口；浏览器和本地交易系统服务端均必须直接访问该域名，禁止经 `ati.broyustudio.com` 或 `ati-studio.broyustudio.com` 的前端 Nginx 中转。
  - `https://ati-trading.broyustudio.com`：VPS 本地交易系统页面入口，只提供主程序页面；其云端 API 调用仍走 `ati-gateway.broyustudio.com`。
- 上述生产域名必须固化在代码中，不得通过 env、请求参数、回调字段、Redis 历史状态或服务发现覆盖。仅当本地交易系统与 Cloud Gateway 同机部署时，Strategy Spec 服务允许用进程启动变量 `ATI_CLOUD_GATEWAY_INTERNAL_URL` 指向同一 Gateway 的内部服务地址；该地址不得绕过 Gateway 直连 Platform、Studio 或 Agents。
- 云会员绑定成功后的本地服务恢复必须串行执行并等待真实就绪：`broker-runner（Adapter connected） → market-data → account → orders → risk → 其他获授权后端服务`。恢复期间前端停留在 `/onboarding`，通过单次流式请求展示进度；禁止轮询，也不得在全部必要服务就绪前跳转主页面。
- Orders 服务提供 `scripts/env/generate_orders_env.py` 脚本与 `config/orders_service.env.example` 模板，涵盖 `ORDERS_*`、`REDIS_URL`、`ORDERS_DATABASE_DSN` 及 Broker Runner 地址/发现变量，部署前应基于模板复制并调整。旧 `IB_*` 变量不得作为 Orders 运行时 broker 连接配置。
- Risk 服务依赖以下环境变量：`RISK_APP_NAME`、`RISK_APP_VERSION`、`RISK_APP_DEBUG`、`RISK_DOCS_URL`、`RISK_REDOC_URL`、`RISK_OPENAPI_URL`、`RISK_CORS_ENABLED`、`RISK_CORS_ALLOW_ORIGINS`、`RISK_CORS_ALLOW_METHODS`、`RISK_CORS_ALLOW_HEADERS`、`RISK_REQUEST_ID_HEADER`、`RISK_ALERTS_CHANNEL`、`RISK_METRICS_CHANNEL`、`RISK_PUBLISH_METRICS`、`RISK_EVENT_HISTORY_LIMIT`、`RISK_PERFORMANCE_METRICS`；如需定制风控事件发布或统计维度，可在部署环境中覆盖这些变量。
- 风险引擎支持通过环境变量调整追踪止损与告警等级：`RISK_TRAILING_COOLDOWN`、`RISK_DEFAULT_REDUCE_FRACTION`、`RISK_VIOLATION_EVENT_LEVEL`、`RISK_WARNING_EVENT_LEVEL`、`RISK_INFO_EVENT_LEVEL`。
- Risk 服务提供 `scripts/env/generate_risk_env.py` 脚本与 `config/risk_service.env.example` 模板，统一生成 `.env.risk` 配置；脚本会保留 `IB_*` 字段以便与 Account/Orders/Market Data 服务共享同一组 IB 连接参数。生成流程复用 `load_shared_env_values()`、`load_risk_example_defaults()` 与相关助手函数，按照 `.env.example` → 服务模板 → 本地 `.env` → `os.environ` 的顺序合并，避免多环境默认值漂移。【F:scripts/env/generate_risk_env.py†L15-L156】
- Strategy 服务提供 `scripts/env/generate_strategy_env.py` 脚本与 `config/strategy_service.env.example` 模板，覆盖 `STRATEGY_APP_NAME`、`STRATEGY_APP_VERSION`、`STRATEGY_DOCS_URL`、`STRATEGY_CORS_ENABLED`、`STRATEGY_CORS_ALLOW_*`、`STRATEGY_REQUEST_ID_HEADER`、`STRATEGY_STATUS_CHANNEL`、`STRATEGY_METRICS_CHANNEL`、`STRATEGY_PUBLISH_STATUS_EVENTS`、`STRATEGY_PUBLISH_METRIC_EVENTS`、`STRATEGY_METRICS_REFRESH_INTERVAL` 与 `STRATEGY_PERFORMANCE_PERIODS` 等字段。策略服务不直接读取 broker 网关配置，交易与行情 broker 能力经 Orders / Market Data / Broker Runner 间接获得。生成脚本使用共享助手合并 `.env.example`、服务模板与运行环境，pytest 中的 `load_strategy_example_defaults()` fixture 复用了同一套默认值，确保本地开发、测试与部署一致。【F:scripts/env/generate_strategy_env.py†L16-L164】【F:tests/strategy/conftest.py†L10-L104】
- 新安装默认启用 `STRATEGY_AUTO_SEED_PUBLIC_TEMPLATES=true`。Strategy Service 启动时必须扫描配置的 `STRATEGY_PACKAGE`（默认 `src.strategies`），将尚未存在于 `strategies` 表的有效旧版策略模板幂等写入数据库，初始状态固定为 disabled；无效或无法安全导入的文件不得落库。本地 UI 必须引导用户从 Cloud SPECs 导入云端自动创建的 `SMC Generic State Machine`。
- 旧版策略首次落库以及 Cloud workflow 导入提示必须读取 active adapter manifest 的 `capabilities`，不得按 adapter ID 写死支持范围。`SIMULATED` 环境保持原 symbol；其他 adapter 若支持模板声明的资产类别则保持不变，若不支持则只能使用 manifest 的 `default_asset_class` 与 `symbol_examples` 生成替换或提示。adapter 未声明可用替代 symbol 时必须明确失败，不得猜测交易对象。
- 主程序通过服务发现解析 `risk` 实例并应用默认超时，启动时会自动聚合 Risk 服务 OpenAPI 并在 WebSocket 网关注册 `risk.alert`、`risk.metric` 推送频道。
- 主程序通过服务发现解析 `strategy` 实例并沿用默认超时，启动时自动聚合策略 OpenAPI 并注册 `strategy.status`、`strategy.metric` 推送频道。
- 主程序支持通过 `STRATEGY_STUDIO_SERVICE_URL` 与 `STRATEGY_STUDIO_SERVICE_TIMEOUT` 代理 `strategy_studio_service`；当显式地址为空或为本机地址时，可回退到服务发现中的 `strategy-studio` / `strategy_studio` 实例。
- 主程序通过服务发现解析 `optimizer` 实例并使用默认超时，启动时聚合 `/optimizer` OpenAPI，并在 WebSocket 网关注册 `optimizer.progress`、`optimizer.result` 频道以转发寻优进度与结果（详见《Optimizer 服务主程序聚合与推送对接说明》）。
- Account 服务的独立环境文件固定命名为 `config/.env.account`，通过 `python scripts/env/generate_account_env.py` 自动生成。
  - 生成脚本会读取主程序 `.env`（如不存在则回退至 `.env.example`）中的 `REDIS_URL`、`MARIADB_*` 与 Broker Runner 连接/发现配置，写入到 `config/.env.account`，确保 Account 只依赖统一 broker runner 接入层。
  - Account 服务在启动时会优先加载 `config/.env.account`（若存在则补全环境变量），再与主 `.env` 合并，使得 `.env.account` 中仅需维护账户服务专属的 `ACCOUNT_*` 配置。

## 4. 日志与监控约定
- 所有服务初始化时使用 `packages/ati-shared-sdk/src/ati_shared_sdk/app_logging` 中的 `LoggingConfig` 与 `setup_logging`；日志默认写入 `logs/{module_name}`，支持按天滚动与 JSON 格式。
- 通过 `bind_request_id`/`reset_request_id` 维护 `request_id` 上下文，以便跨协程追踪调用链。
- 日志系统必须保留模块、级别、时间戳、消息、`request_id` 等核心字段，并支持按模块/级别筛选以及统计分析。
- Redis 连接由 `packages/ati-shared-sdk/src/ati_shared_sdk/redis_client` 模块统一管理：
  - 使用 `RedisSettings` 描述连接参数，统一暴露 `client_kwargs()` 便于注入额外配置；
  - 通过 `RedisClientManager` 懒加载并缓存异步客户端，初始化时执行 `PING` 健康检查，`close()` 负责释放；
  - 发布订阅流程建议使用 `PubSubChannel`，其 `publish()` 自动 JSON 序列化消息，`listen()` 提供解码后的异步迭代器并封装清理逻辑；
  - `serialize_message`/`deserialize_message` 负责消息格式统一，确保消息在日志与网络中一致。
- MariaDB/MySQL 数据访问采用 `packages/ati-shared-sdk/src/ati_shared_sdk/database` 模块：
  - `DatabaseSettings`/`RetryPolicy` 统一描述 DSN、连接池与退避策略，可通过 `engine_options()` 生成引擎参数；
  - 使用 `create_async_engine()` 与 `create_session_factory()` 创建轻量级异步引擎与会话工厂，当前实现仅支持 `mariadb://`/`mysql://`；
  - 业务模型继承 `BaseModel`，共享 `id`、`created_at`、`updated_at` 字段与通用序列化方法；
  - `BaseRepository` 提供 `execute`、`fetch_all`、`fetch_one` 方法并支持重试机制；
- 初始化工具 `initialize_database(DatabaseBootstrapConfig)` 负责按顺序执行 `demo/db.sql`、写入缺省配置、应用迁移并准备 `data/db_backups` 目录；
  - `MigrationConfig`/`MigrationManager`/`generate_migration()` 规范迁移脚本目录结构并提供自动执行与脚本生成能力。
- FastAPI 主程序位于 `src/server`，通过 `create_app()` 构建应用并在生命周期内统一初始化/回收资源：
  - `AppSettings` 通过环境变量加载基础信息（名称、版本、调试模式、OpenAPI 地址、CORS 白名单等）。
  - `AppResources` 注入跨模块复用的依赖，例如 `LoggingConfig`、`RedisClientManager`、数据库工厂、内部队列等；应用启动时完成 `init_pool()`、数据库工厂初始化，并在停止时自动回收。
  - `routes.health` 提供统一的 `/healthz` 探针端点，同时返回运行状态以及 Redis、数据库与队列的初始化情况，便于容器编排进行存活/就绪检查。
  - 默认开启 CORS 中间件，允许通过环境变量定制允许的源、方法与请求头。
- 队列管理模块位于 `packages/ati-shared-sdk/src/ati_shared_sdk/queue_manager`，为后续 Orders/Risk/Strategy 等服务提供任务调度基础：
  - `QueueSettings`/`RetryPolicy` 统一配置队列容量、可见性超时与指数退避重试策略。
  - `TaskQueue` 支持 `enqueue`、`dequeue`、`ack`、`nack`、`requeue_expired` 与 `requeue_inflight`，并维护死信列表便于监控。
  - `QueueWorker` 封装异步消费循环，可配置并发度与轮询间隔，处理成功自动确认，异常时按照策略退避重试并写日志。
- 项目内所有业务定时任务必须统一使用 `service-watchdog` 容器内的 HTTP Scheduler（实现见 `tools/service_scheduler.py`，使用说明见 `docs/service_scheduler.md`）：
  - 调度配置统一通过 `SERVICE_WATCHDOG_SCHEDULED_JOBS` 管理，调度状态写入 `logs/service_watchdog.state.json`。
  - 调度器只负责按 cron 到点调用 HTTP 接口，不得直接导入业务服务模块，不得直接访问业务数据库。
  - 业务服务必须暴露专用的幂等 HTTP 触发接口，在接口内完成开关判断、业务校验、幂等保护、执行记录与审计日志。
  - 新增或调整调度任务时，必须同步更新 `docs/service_scheduler.md` 和部署配置。
  - 禁止在业务服务内新增常驻 cron loop、APScheduler、Celery beat、容器 crontab 或前端轮询来实现项目内业务定时任务；已有业务服务内置调度必须迁移到统一 HTTP Scheduler。
- 业务容器启停必须统一收敛到 `service-watchdog`：
  - `service-watchdog` 是唯一允许直接调用 Docker API / docker CLI 对业务容器执行 start、stop、restart 的组件。
  - 主 backend、各业务服务、前端和其他容器不得直接操作 Docker 容器；需要恢复或重启服务时必须通过 `SERVICE_WATCHDOG_URL` 调用 watchdog HTTP action。
  - 主 backend 的 `APP_MANAGED_SERVICES` 可以声明 `restart_mode=watchdog`，但不得要求 backend 持有 `docker_container` / `docker_host` 元数据；容器元数据和 Docker 访问权限集中配置在 watchdog 的 `SERVICE_WATCHDOG_SERVICES`。
- Public 本地交易系统的 ATI 自有业务镜像必须全部由发布流程构建并发布到 `ghcr.io/winglight/algo-trader/*`：
  - Public installer 只允许拉取 GHCR 发布镜像，不得在用户机器上执行 `docker build` 或生成 `ati-local/*` 业务镜像。
  - `public/docker-compose.yml` 中的每个 ATI 自有镜像都必须出现在 `scripts/deploy/build_and_push_public_images.sh` 的发布清单中；动态镜像变量必须校验官方 GHCR repository 边界。
  - Broker Runner 的 Public GHCR 镜像默认只提供 Sim Adapter。其他 Adapter 必须由 installer 根据用户选择，从锁定来源下载并校验后安装到持久化插件目录；不得修改官方镜像或为插件构建 `ati-local/*` 派生镜像。
  - Redis、MariaDB、IB Gateway 属于第三方基础设施镜像，必须通过 `public/middle/docker-compose.yml` 的显式 allowlist 管理，不得与 ATI 自有业务镜像规则混淆。
- 服务间 HTTP 调用约定统一复用 `src/server/service_client_retry.py`：
  - 所有下游客户端必须在请求前执行就绪探测（`await_service_readiness` + `GET /healthz`），仅在服务状态可用后发起业务请求。
  - 请求重试必须走 `request_with_retry`，并使用指数退避（`retry_backoff * 2**attempt`，受 `retry_max_backoff` 上限约束）。
  - 就绪探测与请求重试均需支持 base URL 动态刷新，以兼容服务发现与容器重建后的地址漂移。
  - 客户端应提供统一的公开 `is_ready()` 探测接口，供上层调用方在“调用前判定”场景下复用；当前 `AccountServiceClient`、`OrderServiceClient`、`RiskServiceClient`、`MarketDataServiceClient`、`SimulationServiceClient` 已按该约定对齐。
  - 对 5xx / 网络异常应按“可重试故障”处理并记录结构化日志；对 4xx 等确定性错误应快速失败并透传语义化错误。
- 服务间客户端初始化必须统一复用 `packages/ati-shared-sdk/src/ati_shared_sdk/common/service_clients.py`：
  - 各服务启动时只能声明所需依赖的逻辑服务名（如 `orders`、`risk`、`market-data`、`account`、`simulation`）和 client factory，不得在业务服务内手写 Redis service discovery、`get_service()` resolver 或容器主机名兜底。
  - 依赖服务地址必须来自 Redis `services:registry` 自动注册/发现；业务服务不得通过 env 下游 URL 兜底生成交易链路客户端。显式 URL 仅允许用于非交易链路、本地诊断或人工明确批准的迁移兼容场景，并必须在代码注释和测试中标明。
  - Redis 初始化失败时不得把 `RedisClientManager` 丢弃；公共 bootstrapper 必须在后台持续 `ensure_connected()`，Redis 恢复后创建/恢复 discovery 对象，再把 resolver 与 client 绑定到应用状态和业务服务实例。
  - 新增后端服务或新增服务间调用时，必须通过 `DiscoveredServiceClientSpec` 声明依赖，并在测试中覆盖 Redis 初始不可用、后台恢复后 client 被绑定的场景。

## 5. 微服务职责与交互
- **主程序**：统一对前端暴露 API、聚合下游服务数据、承担 WebSocket 推送、配置管理与文档汇总。
- **Broker Runner 服务**：统一加载 broker adapter，默认使用 `SimBrokerAdapter`，对 Account、Orders、Market Data 暴露 REST 与 Redis pub/sub 接口。Runner 核心不得直接 import vendor adapter；内建 adapter 通过只读 descriptor allowlist 登记，外部 adapter 只能通过 `algo_trader.broker_adapters` Python entry point group 发现。任一时刻只实例化一个 active profile；profile ID 必须与 manifest/订单事件的 `adapter_id` 一致。`/healthz` 只表示 Runner 进程存活；`/readyz` 必须按 active adapter 的真实连接状态返回 200/503。能力门禁由 `BROKER_ASSET_CAPABILITY_GATE_ENABLED` 显式开启；开启时 Orders、Strategy 与 SPEC Runtime 必须依据 active manifest 的资产类别、订单类型与 TIF 能力，在产生交易副作用前拒绝未声明或不支持的请求，不得按 adapter ID 分支。V1 不支持 DOM 与期权交易时必须返回 `dom_not_supported` / `options_trading_not_supported` 明确错误。
- **Account 服务**：负责账户资产、持仓查询与订阅，按需将账户更新发布到消息总线；broker 能力通过 Broker Runner 获取。
- **Orders 服务**：处理下单、撤单、订单持久化，记录订单来源、成交信息与盈亏，并将结果事件推送到消息总线；下单与订单查询通过 Broker Runner 获取。
  - Broker 协议由独立包 `packages/broker-sdk` 定义，SDK package 版本为 `1.0.0`、protocol major 为 `1`。Runner 必须拒绝 protocol major 不兼容或 `adapter_id` 与 active adapter 不一致的结果/事件，不得改写或 fallback。
  - `orders` 使用不可变 `adapter_id` 命名空间以及不透明字符串 `adapter_order_id/adapter_order_ref`；`order_fills` 使用 `(adapter_id, adapter_execution_id)` 去重。所有 repository 查询、内存 cache、取消/修改定位都必须带 adapter namespace。
  - adapter 扩展数据只允许写入经过 SDK 校验的 `adapter_metadata` envelope；普通 API 不返回 `native` 内容，前端不得根据 adapter metadata 推导开仓/平仓等业务语义。
  - 通用开平语义仅由 `position_effect` 表达。Adapter 原生 open/close 字段只存在于 adapter 边界，不能成为共享 DTO、Orders API 或前端字段。
  - adapter manifest 不可达或 identity 无效时，新下单必须 fail-closed；Sim 不作为 live/paper 下单失败的 fallback。
- **Market Data 服务**：管理行情订阅、推送逐笔/实时价格至 Redis 通道，并提供历史 K 线查询接口（详见《Market Data 服务订阅与数据处理实现说明》《Market Data 服务本地索引与补数协作实现说明》《Market Data 服务 API 与历史查询实现说明》《Market Data 服务主程序聚合与推送对接说明》《Market Data 服务前端集成与回退策略说明》）。
  - `GET /healthz` 的 `status` 字段用于服务间就绪探测，当前仅反映服务本地依赖（如 provider/indexer）是否完成初始化；上游 IB 连接状态以诊断字段返回，不得直接改变 `status` 的就绪语义，避免主程序/Risk/Strategy 客户端将暂时性的上游波动误判为服务整体不可用。
  - DOM 深度行情在 Broker Runner V1 下明确废弃且不兼容。Market Data 可保留旧 endpoint/配置字段以兼容前端或旧调用方，但任何通过 Broker Runner 的 DOM 订阅或快照请求必须返回 `dom_not_supported` / `deprecated_incompatible` 语义，不得生成假 DOM、不得写入 DOM placeholder、不得进入后台重试循环。旧策略中依赖 DOM 的路径必须标记为 deprecated / incompatible with broker runner v1。
  - `POST /market/history-cache/sync` 由 Strategy 服务启动阶段与 Strategy Spec 服务 deployment 生命周期调用，用于同步 Spec 策略所需的历史 K 线缓存目标；Market Data 服务按 `symbol + timeframe` 仅在 Redis 维护最近 1000 根 bars，不再把 K 线或 DOM 写入 `data/` 下的 Parquet 文件。K 线 TTL 为 `max(7 天, 3 × timeframe)` 且最多 30 天；DOM 只保留最新 1 份、TTL 120 秒，DOM metrics 保留 100 份、TTL 1 小时。Redis 自身 RDB/AOF 持久化配置不受此约束。`GET /market/history-cache/status` 返回当前缓存目标、bar 数量与维护状态，主程序通过同名 `/market/history-cache/status` 代理给前端 LBT 弹窗展示。
  - 主程序不再暴露 `/data/market/backfill*` 接口，不启动 backfill queue/worker，也不在 LBT 弹窗展示缓存管理或脚本回补入口；`scripts/data/run_backfill.py` 仅作为仓库内维护脚本保留，不进入正式产品镜像能力。
  - Redis K 线 key 暂不增加 adapter 维度；缓存记录维护轻量 broker source marker。adapter 切换或重连后复用原 key，并以新 adapter 数据覆盖对应缓存，不执行全量缓存删除。
  - `GET /market/historical?source=cache` 是 Strategy Spec workflow 获取历史 K 线的热缓存接口，只读取 Redis history-cache，不触发本地 Parquet 查询、IB fallback 或 backfill 调度；当缓存为空时返回空 bars，由 workflow 节点按无数据输入继续执行或产出明确的节点结果。
  - `POST /market/subscription/start` 需保持幂等；当相同 `symbol + owner/source + stream` 的订阅已存在时，应优先复用并返回当前订阅状态，不得因重复“开始订阅”请求无条件强制重启已有流。
  - `POST /market/subscription/start` 中任何启用 `bars` 的请求都必须显式提供可规范化的 `bar_timeframe`（旧字段 `bar_interval` 可作为别名先归一到 `bar_timeframe`）。缺少 timeframe 的 bars 订阅必须在接口层以 422 拒绝，不得进入订阅 upsert、不得依赖 metadata 或后续 `list_active()` 推断来创建新订阅。`list_active()` 仅允许为已存在的旧内存状态做只读修复，避免旧脏状态导致快照接口 500。
  - Strategy Spec 对 Market Data 订阅的自动恢复必须使用统一状态机并暴露到 runtime log payload：`none`（无需恢复）、`queued`（已排队）、`in_progress`（恢复任务执行中）、`skipped_by_cooldown`（冷却窗口内跳过重复恢复）、`start_failed`（恢复调用失败）、`recovered`（恢复完成或确认订阅已恢复）。运行日志文案不得笼统声明“已触发自动恢复”，必须同时返回 `recoveryStatus` / `recoveryReason` / `recoveryUpdatedAt`，如适用还需返回 `recoveryNextAllowedAt` 和失败 `recoveryMessage`；部署详情接口内嵌的 `runtimeLogGroups` 与独立运行日志接口必须使用相同恢复状态机，缺失订阅场景不得因为入口不同显示 `recoveryStatus=none`。当当前 market-data 快照已确认订阅 active 时，runtime log 的当前状态行必须清除旧的 `queued` / `skipped_by_cooldown` / `start_failed` 展示状态，避免把历史恢复状态误报为当前状态。
  - 市场数据订阅列表前端必须同时支持新旧两种订阅快照形态：优先读取 `streams[].diagnostics`；当服务返回旧形态顶层 `stream_diagnostics.<stream>` 时，也必须用于展示 `active`、`lastPushedAt`、`restartCount`、`pendingRestartAttempts` 等状态，避免出现订阅已推送但“最近 push: —”的假状态。
  - Strategy Spec 的 `subscription.start_failed` 事件属于需要用户直接可见的恢复失败事件；runtime log 分组不得被 live subscription 状态行直接遮蔽。只有同一 `subscriptionId` 后续出现更新时间更晚的 `subscription.started`、`subscription.active` 或 `historical.bars.loaded` 成功事件时，才可以隐藏旧失败事件。
  - 新增期权相关接口：
    - `GET /market/options/capabilities`
    - `GET /market/options/chain`
    - `GET /market/options/snapshot`
  - `GET /market/options/capabilities` 返回 `contract_support / option_chain_support / greeks_snapshot_support / readiness / missing_capabilities[] / notes[]`。
  - `GET /market/options/chain` 负责基于 IB 的 `secdef opt params + contract qualification + option snapshot` 生成标准化期权链响应；当 IB 会话不可用、快照为空或合约校验失败时，接口直接返回明确错误，由上层页面展示。
  - `GET /market/options/snapshot` 负责返回单个期权合约的 quote / greeks 快照，用于联调与排错。
- **Strategy 服务**：运行策略实例，订阅所需行情流、调用风控校验并触发订单执行，维护策略运行状态与接口。策略运行配置需支持：
  - 每日可配置一个或多个生效时间段（`TimeWindow`），默认提供全天 (`00:00:00-23:59:59`) 的时间窗口。
  - `skip_weekends` 默认开启，周末（星期六、星期日）自动视为非交易日；如需周末运行可显式关闭。
  - 运行时可序列化导出时间窗口列表，便于前端展示与远程配置同步。
  - 相关主程序聚合流程详见《Strategy 服务主程序聚合与推送对接说明》，环境变量与模板生成指引参见《Strategy 服务环境生成说明》。
  - Candle/Spec 策略必须直接订阅其实际需要的 K 线周期；Strategy 服务不得再默认把 `5m/15m/4h` 等请求折叠为 `1m/1h` 后在策略内本地聚合。
  - Strategy 服务启动时必须从 `StrategySpec.dataSubscriptionSpec.subscriptions` 提取 `bars` 依赖并异步同步到 Market Data history-cache；无法从旧策略直接判定历史 K 线依赖时，不注册该缓存目标，不得阻塞策略启动。
  - Strategy Studio / Strategy Spec 的 workflow timeframe 唯一业务来源是 `dataSubscriptionSpec.subscriptions` 中的 `bars` 订阅，以及作为订阅编辑入口的 `source.market_bars` / `input.market_bars` 节点配置。`executionProfile.timeframe`、`universeSpec.primaryTimeframe`、`runtimeSpecs.riskSpec`、`runtimeSpecs.eeSpec`、`simulationSpec` 内的 `timeframe` / `monitorTimeframe` / `requiredTimeframe` 都是派生字段，必须随订阅周期同步；不得各自定义业务周期。
  - 修改 workflow 的 symbol/timeframe 时，必须同步 `executionProfile.timeframe`、`universeSpec.primaryTimeframe`、Risk/EE/Simulation 中所有主周期派生字段。workflow 可同时声明多个 `bars` 订阅或多个 market bars 节点；主周期必须取这些 bars 周期中的最小 timeframe，并且 `executionProfile.timeframe` / `universeSpec.primaryTimeframe` 必须与该最小周期一致。不得把 1h/1d 等更高周期订阅强制覆盖成主周期。
  - Strategy Service 必须消费 `studio.spec.deploy` 并将已部署 `StrategySpec` 挂载为运行中的策略实例；Strategy Studio workflow 不负责直接在工作台侧持续运行并产出实盘信号。
  - Strategy Spec 服务在 deployment start/resume/update/stop/delete 时必须按 deployment owner 同步或清理 Market Data history-cache targets，缓存目标来源为 `StrategySpec.dataSubscriptionSpec.subscriptions` 中的 `bars` 项；运行 workflow 的 `source.market_bars` / `input.market_bars` 节点必须通过 `source=cache&schedule_backfill=false` 读取 Market Data 热缓存，不得因缺少预填充 bars 阻塞 deployment runtime。
  - Spec 策略运行时的交易归因身份必须以 deployment 为唯一 owner：标准格式为 `spec-deployment:<deploymentId>`。`workflowId` 只表示工作流/版本链路上下文，不能作为订单 `strategy`、Risk/EE owner、绩效 owner 或持仓归因 owner 使用。
  - Strategy 服务向 Orders 提交 Spec 策略订单时，如存在 `metrics_owner_id`，必须同时将订单 `strategy` 设置为同一个 `metrics_owner_id`；`workflow_id`、`spec_hash`、`decision_trace_id`、`deployment_id` 作为独立追踪字段保存，不得与 `strategy` 混用。
- **Cloud Gateway 访问边界**：Cloud Studio 前端、云平台前端、支付平台 webhook、Google 登录验证、本地主程序云端绑定/授权等所有来自浏览器或外部系统的请求，必须先进入 Cloud Gateway，再由 Gateway 转发到 Cloud Platform、Strategy Studio、Agents 等上游服务。浏览器、外部系统、前端 dev proxy、公开回调 URL 不得直接指向 Platform、Strategy Studio、Agents 的独立服务端口；Gateway 不可用时应返回明确错误，不允许自动 fallback 到独立服务。
- **Strategy Studio 服务**：负责 AI 策略 setup 的前两段流程，即“选标的”和“生成 setup”，默认端口 `8112`；该端口仅作为服务内部转发目标、健康检查或人工排查入口。Cloud Studio 浏览器访问必须通过 Cloud Gateway 的 `/studio/*` 转发，主程序/外部系统访问云端 Studio 能力也必须通过 Gateway。
  - Strategy Studio 在 `stage run` 中优先走 `market_data + LLM`；若 `market_data`、历史行情或 LLM 调用失败，则直接返回错误，并继续持久化 `stageRuns / audit / llm log id` 供页面与审计查看。
  - Strategy Studio 的上线链路是“生成/部署 `StrategySpec` -> 发布 `studio.spec.deploy` -> Strategy Service 运行 Spec 策略”；不得再依赖工作台直接持续运行 workflow 并向 `strategy_studio.trade_signals` 推送实盘信号。
  - 系统层面的抽象是通用 workflow nodes，而不是“帖子页面”；当前首个策略只是预置了一组节点组合：`screener -> technical -> options -> signal`。
  - 交易信号、风控规则、退出规则、仓位 sizing、cooldown、时间窗与订单意图等交易语义必须由 workflow node 或明确的 node-backed spec 规则表达；runner/runtime 只负责调度、数据准备、持久化、外部服务调用和审计，不得新增独立的交易决策规则。详细硬约束见 `docs/strategy_studio/node_semantics_contract.md`。
  - `risk.trend_guardrails` 等 workflow 风控节点按节点类型、输入边和节点 `config` 独立执行，不依赖 Risk Guardrails 页面或 runner 的隐藏开关才能生效；如需要全局/资产级风控参与，必须通过显式节点输入或 node-backed spec 配置接入。
  - 期权相关能力必须优先由 `market_data` 提供，当前 readiness 接口为 `GET /market/options/capabilities`。
  - 每个 workflow 节点都必须遵循统一模式：先准备结构化 `dataContext`，再交给 `packages/ati-shared-sdk/src/ati_shared_sdk/llm` 做分析；不得把“无数据的纯 LLM 生成”当成正式节点执行模式。
  - 当前服务最小接口集合包括：`GET /strategy-studio/workflow context`、`PUT /strategy-studio/workflow context`、`GET /strategy-studio/blueprints/default`、`GET /strategy-studio/options/capability`、`POST /strategy-studio/strategies/draft`、`POST /strategy-studio/signals/publish`、`POST /strategy-studio/stages/run`。
- **Risk 服务**：执行仓位限制与止损/止盈策略（包含固定阈值与动态追踪），并将风险事件通知主程序。
  - 账户净值基线、日内峰值、回撤、连续亏损、暂停窗口和暂停快照必须按 `broker adapter + broker account` 隔离；adapter 之间以及同一 adapter 的不同账户之间不得直接比较资金量或继承暂停状态。账户标识只允许以不可逆 fingerprint 进入 Redis key。
  - Broker Runner 的账户摘要 HTTP 响应和账户摘要推送必须携带唯一 `BrokerAdapterId`；Risk 缺少 adapter/account 身份时不得更新资金基线。Orders 提交非减仓订单时只读取当前 manifest adapter 对应的风险作用域；作用域尚未由账户快照建立时必须以 `risk_global_scope_unavailable` fail-closed，禁止回退读取旧的无作用域全局 key。`close_position` / `reduce_only` 退出订单继续允许绕过暂停以完成风险收敛。
  - Risk/EE 处理 Spec deployment 时，必须从 runtime record 的 `deploymentId` 派生 canonical owner：`spec-deployment:<deploymentId>`。缺少 `deploymentId` 属于运行时规格错误，Risk/EE 不得生成占位 owner、不得回退到 `workflowId`、不得回退到旧 `strategyId` 继续下单。
  - Spec EE 产生的 `origin_strategy_id` 与 `origin_metrics_owner_id` 必须同时使用 canonical owner；`workflow_id` 只能写入链路追踪字段。
  - Risk 服务直接提交保护止损、止盈、平仓、减仓订单时，订单 payload 必须包含 `metrics_owner_id`，并将 `strategy` 设置为同一 canonical owner。
  - Risk 生成的退出订单 metadata 必须标记 `close_position=true` 与 `reduce_only=true`，并写入 `metrics_owner_id` 与 `strategy_id`。Orders/Risk 依赖这些字段识别 active exit order，防止 close guard 过期后重复提交退出单。
- 需要时可扩展其他服务（如通知中心、任务队列），但必须遵循 Redis 消息总线与统一日志规范。

### 5.1 Spec 策略身份与订单归因硬约定

- `spec-deployment:<deploymentId>` 是 Spec live/runtime 交易链路中唯一可用于绩效、订单归因、Risk/EE owner、持仓 owner 的策略身份。
- `workflowId`、`strategyId`、`specHash`、`decisionTraceId`、`eeRuleId`、`orderSpecId` 等字段只用于追踪、审计、版本定位和日志关联；不得覆盖或替代订单 `strategy` / `metrics_owner_id`。
- Orders 服务落库时必须以 `metrics_owner_id` 作为最终 `strategy` 值；如果提交 payload 同时携带 workflow id 形式的 `strategy` 与 canonical `metrics_owner_id`，持久化结果必须使用 canonical owner。
- 新代码不得为历史订单中的身份漂移增加兼容分支或自动修复逻辑。历史数据如需处理，必须通过单独、显式、可审计的数据修复任务完成，不能混入 live runtime 路径。
- 新增 Risk/EE/Orders/Strategy 链路时，必须在单元测试中覆盖：
  - Spec 策略订单 `strategy == metrics_owner_id == spec-deployment:<deploymentId>`。
  - Risk/EE close/reduce order metadata 包含 `close_position`、`reduce_only`、`metrics_owner_id`、`strategy_id`。
  - 已存在 active exit order 时，close guard 即使超过短期窗口也不得重复提交同方向退出单。
  - 缺少 `deploymentId` 的 Spec runtime record 不允许生成 Risk/EE 订单。

### 5.2 Spec 策略交易对象硬约定

- Spec 策略输出的 `TradeSignal` / `OrderIntent` 必须明确描述实际交易对象；下游 Risk、Orders、Account、EE 不得根据 root symbol 或系统默认到期日规则自行推导交易合约。
- 期货交易对象必须至少携带可唯一定位合约的 `contractId/conId`、`localSymbol` 或 `lastTradeDate/lastTradeDateOrContractMonth` 之一；如可用，应同时携带 `secType=FUT`、`exchange`、`currency` 与标准化 root `symbol`。
- 期权交易对象必须携带 `contractId/conId` 或 `localSymbol`；如果没有 broker local symbol，则必须显式携带 `lastTradeDate/expiry`、`strike`、`right`、`underlyingSymbol`、`secType=OPT`、`exchange`、`currency`。不得用当前系统内默认到期日、默认 strike 或默认 right 补全。
- Strategy Spec runtime 可以在 workflow 执行前把 market-data 订阅已经确定的合约身份作为 `contractIdentity` 注入策略运行上下文；`decision.signal_rule_engine` 等 signal 生成节点必须把该身份写入产出的 `signals[]` / `latestSignal`。这属于策略生成信号时明确交易对象，不属于 Risk/Orders 下游补齐。
- 如果 signal 缺少衍生品合约身份，Strategy 服务必须拒绝提交订单并记录可审计的 `order.submit_skipped`，不得继续进入风控或订单服务；该类由策略生成不完整交易对象导致的下单前阻断也必须通过 `notifications` 与 `risk.alert` 推送可见告警。
- 如果 signal 已通过 Strategy/Risk 风控并生成 OrderIntent，但 Orders 服务在提交、校验或执行入口返回业务拒绝、拦截或调用失败，Strategy 服务必须记录 `order.submit_failed`，并通过 `notifications` 与 `risk.alert` 推送可见告警；告警 payload 必须包含 `deploymentId`、`strategyId/strategyName`、`symbol`、`side`、`quantity`、`intentId`、`decisionTraceId` 与拒绝原因。
- 如果订单已经提交到 broker adapter，随后 adapter order status / error callback 将订单置为 `Rejected`，或置为带明确 `rejection_reason` 的 `Inactive`，Orders 服务必须在发布 `orders.status` 的同时推送 `notifications` 与 `risk.alert` 告警；告警 payload 必须包含订单 ID、`adapterId/adapterOrderId/adapterOrderRef`、策略归因、`intentId/decisionTraceId`、交易对象字段与 adapter 拒绝原因。无拒绝原因的临时 `Inactive` 不得触发告警。
- 新增或修改 Spec 策略、signal node、Risk/Orders 链路时，必须在测试中覆盖：
  - signal 自带明确合约身份时，Risk 请求与 OrderIntent 原样携带该身份。
  - signal 缺少期货或期权合约身份时，不得由下游 market-data、Risk 或 Orders 补齐后继续下单。
  - `decision.signal_rule_engine` 从 runtime `contractIdentity` 生成信号时，输出 signal 必须包含同一交易对象字段。
  - 风控允许但 Orders 拒绝或提交失败时，必须产生订单失败事件与通知告警。

### 5.3 Strategy EE 退出触发时机约定

- `runtimeSpecs.eeSpec.strategyEESpec.layers.*[].params.triggerMode` 是退出规则触发时机的规范字段；缺省值为 `realtime_price`，用于保持旧策略兼容。
- 保护层退出默认实时触发：`hard_stop.*` 与 `take_profit.*` 使用 `triggerMode=realtime_price`。若 broker 支持 OCO 可通过 `orderLink=broker_side_oco_preferred` 表达偏好；当前 IB 链路仍只能由通用 Order Runner 转换为 MKT/LMT，不得生成 broker stop/take-profit/bracket 真实订单。
- 管理层退出默认分两段：`break_even.after_rr` 的激活与 `trailing_stop.atr` 的 stop level 更新使用 `triggerMode=bar_close_confirmed`；一旦 stop level 写入 `currentStopPrice`，stop 穿越执行仍必须实时触发。
- `trailing_stop.atr` 在自身激活条件满足时负责动态 SL/TP：`activateAtRR=0` 表示从开仓立即激活且不读取 `initialR`；大于 0 时才由独立 Hard Stop 建立的运行时 `initialR` 判断延迟激活。`params.atrMultiple` 定义追踪 SL 的 ATR 距离，`params.riskRatio` 独立定义 TP/SL 距离比例；`trailing SL distance = ATR × atrMultiple`，`trailing TP distance = ATR × atrMultiple × trailingStop.params.riskRatio`。各规则参数不得同步、互相覆盖或作为兄弟规则缺失值来源。
- 策略层退出默认基于确认 bar：`reverse_signal.reduce_then_close` 与 `trend_invalidation.close_confirmed` 使用 `triggerMode=bar_close_confirmed`；`time_stop.not_profitable` 使用 `triggerMode=bar_count` 或 `fixed_time`。
- 非实时触发规则必须允许设置 `monitorTimeframe`；未设置时，生成/迁移 workflow 必须默认使用 workflow primary timeframe（`executionProfile.timeframe` / `strategyEESpec.runtime.timeframe`）。
- Risk runtime、Cloud Studio backtest 和 Cloud Studio simulation 必须读取同一份 `runtimeSpecs.eeSpec`。backtest/simulation 每根 primary bar 评估时应作为该 timeframe 的 close confirmed；live runtime 只有收到明确的 confirmed timeframe 上下文时才执行非实时规则。
- 四类策略运行规格的顶层身份字段统一为 `riskSpecId`、`eeSpecId`、`orderSpecId`、`simulationSpecId`。这些值由系统生成、只读、唯一且不承载业务含义；应用或切换模板以及修改 `type`、`mode`、`params` 时必须保持不变，运行时代码不得根据这些 ID 分支。历史上带业务含义或不符合不透明 UUID 格式的四类顶层 ID（包括旧 Order Spec 的 `id`）仅允许在首次规范化时迁移一次，迁移后永久保持不变。
- Risk/EE 的 `ruleId` 与 Simulation 的 `profileId` 同样仅用于身份、引用、审计和状态关联。规则行为必须由显式 `type` 与 `params`（EE 包括 `mode` / `unit`）决定；仿真 profile 行为必须由 `simulationType`、`dataSource`、`executionModel`、`riskModel`、`exitModel`、`orderModel` 决定。`templateId` 是模板目录引用，不是 SPEC 或 rule 身份，落地后的运行行为不得只依赖 `templateId`。
  - Broker adapter 在下单后拒绝订单时，必须产生订单状态事件与通知告警；临时无原因 `Inactive` 不应误报。

### 5.4 Strategy Studio Derived Feature 表达式约定

- `feature.indicator_pack.config.derivedFeatures` 的每个 key 是一个输出特征名，value 是受限、可矢量化的表达式；表达式不得访问任意 Python 对象或执行任意代码。
- 当前 bar 的原始字段 `symbol`、`timestamp`、`time`、`timeframe`、`open`、`high`、`low`、`close`、`volume` 可直接按名称使用，也可写为 `bar.<field>`。自定义/已计算特征也以其已声明的输出名访问；原始 bar 字段不得被同名 derived feature 覆盖。
- `timestamp` 保留原始 UTC instant；`time` 是由该 timestamp 计算出的 `America/New_York` 交易时钟字符串 `HH:MM:SS`，用于如 `bar.time >= '09:30:00'` 的时段条件。
- 支持 `min`、`max`、`abs`、`clamp`、`highest(field, lookback)`、`lowest(field, lookback)`；`[-N]` 表示前 N 根 bar（例如 `bar.high[-1]`）。不得使用未来索引或未声明的函数/名称。
- `derivedFeatures` 允许特征之间互相引用，后端必须使用校验与运行共用的依赖编译器执行稳定拓扑排序；被引用特征先计算，无依赖关系的特征保持配置中的原始相对顺序。配置字段顺序不得影响计算结果；自引用或循环引用必须在校验阶段返回明确的依赖环错误。
- 节点、schema、Agent workflow generation 附件和 prompt 必须使用这一相同契约。表达式错误必须带输出 feature 名；Designer 必须将对应 `config.derivedFeatures.<featureName>` 以红框标出。

### 5.5 Strategy Studio 长任务执行约定

- backtest 与 simulation 提交前必须调用同一套 workflow 校验器；存在阻断级 issue 时不得创建 queued run。simulation 还必须要求 `simulationSpec.enabled=true`。
- 两类任务必须统一经过 per-user queue 与 worker pool。管理员身份不受账号并发配置限制；管理员并发值 `0` 表示不施加用户级上限，但仍受 worker pool 的实际容器容量约束。
- worker dispatch、active ownership 查询和 cancel 必须同时覆盖 backtest 与 simulation。取消或删除 running/queued run 时，必须先终止队列任务或实际 worker，再写入终态或删除持久化记录。
- 服务重启后，persisted `queued` run 应使用原 run id 重新入队；persisted `running` run 必须先查询 worker ownership。仍有 active worker 时不得重复执行；没有 active owner 时必须明确标记 failed，不得静默保持 running。
- batch API 不得接受无法执行的延迟启动语义；在没有显式 start API 前，`startImmediately=false` 必须返回业务错误。

## 6. 数据与存储策略
- MariaDB 存储订单、风险规则、策略配置、日志等结构化数据，初始化可基于 `demo/db.sql` 补全 schema，并通过 `initialize_database()` 在部署脚本中完成建表、缺省配置播种与迁移应用。
- MariaDB 初始化 SQL 文件必须按部署边界维护：
  - `data/algo_trader.sql` 是本地交易系统唯一 schema，只包含本地运行的主程序、交易服务、审计、仿真、回测与本地 Runtime 表结构。
  - `cloud/data/cloud_platform.sql` 是云平台唯一 schema，包含 cloud-platform、cloud-gateway、cloud-studio、cloud-agents、管理后台等云端部署服务使用的表结构。
  - 任何 schema 改动只能写入所属服务的这一份文件；不再维护或引用 `data/mariadb_init.sql`、`public/mariadb_init.sql`、`cloud/data/mariadb_init.sql`。
  - 新增、删除或调整 MariaDB 表结构时，必须同步更新对应初始化 SQL，确保 `data` 为全集、`public` 为本地子集、`cloud/data` 为云端子集。
- 高频行情与任务状态依赖 Redis 缓存与内部队列，在服务重启或网络抖动后需支持快速恢复。
- 历史或批量行情可落盘至 Parquet 文件，统一存放在 `data/` 下的分区目录，并提供读写工具类：
  - `parquet_io.ensure_schema()` 负责校验/生成 PyArrow Schema，允许使用基础类型和常用别名。
  - `ParquetWriter` 根据 `partition_columns` 生成 Hive 风格目录结构并写入批量数据。
  - `ParquetReader.read_range(symbol, start, end)` 支持按标的及时间窗口加载数据集，自动识别分区目录。
  - 模块依赖 `pyarrow`，未安装时需在部署环境中额外安装。

## 7. 前端交互规范
- 前端页面布局采用左右双侧边栏 + 中部主内容区域：
  - 左侧：账户概览、持仓信息、订单列表。
  - 右侧：风险规则列表、策略列表及相关操作。
  - 中部：TradingView（或等价）K 线组件，支持标的切换、技术指标及可选 DOM 深度视图。
- 需要支持通知弹窗、日志查看弹窗等交互，保证风险事件、策略消息可及时提醒。
- 短暂操作反馈必须使用页面可视区域右上角 toast，默认 5 秒自动消失，不得把按钮点击、保存、更新、删除、校验等短暂成功/失败提示插入页面布局。
- 前端提示必须区分系统异常和普通业务失败：网络异常、5xx、未捕获异常、前后端程序错误等系统异常使用 `error` toast，可提供调试信息和提交 issue 入口；workflow 校验失败、表单校验失败、配置不完整、业务规则拒绝、任务状态为 failed 但后端返回可解释 `validationIssues` 或业务错误码的情况，属于普通业务反馈，必须使用 `warning` / `info` toast，不得显示调试信息、复制错误、一键提交 issue 等系统异常操作。
- 本地交易系统与云端 Strategy Studio 的系统异常 issue 统一提交到 Cloud Platform `POST /cloud/issues`。服务端仅允许已绑定有效云平台会员的用户提交；按稳定错误身份生成全局幂等指纹，相同错误只保留一份；同一用户当日每次成功提交后依次等待 `1、2、4、8…` 分钟才能提交下一个不同错误，并在 UTC 日期切换时重置。重复提交返回 `409 duplicate_issue`，未绑定会员返回 `403 cloud_membership_required`，等待期内返回 `429 issue_rate_limited`（响应同时包含 `Retry-After`、`retryAfterSeconds` 和 `retryAt`）。
- 所有页面级“状态刷新 / 作业进度 / 运行结果更新”一律经由 WebSocket 或流式推送完成，前端需处理断线重连与节流；不得通过 HTTP 轮询方式持续查询后端状态。
- 行情、风险、仿真、Strategy Studio 等实时页面在需要刷新数据时，必须优先复用主程序 `/ws/events` 网关与 Redis 推送频道；如需回放或补历史数据，应通过显式接口拉取快照，而不是前端定时轮询。
- 前端新增 `Strategy Studio` 一级入口页 `/strategy-studio`，页面结构为“左侧策略列表 + 右侧详情标签页”，用于 workflow context 配置、workflow node CRUD、每步 Prompt 模板选择与结果生成、节点输入输出查看、options readiness 检查、策略草稿生成、绑定上线与测试信号发布；真实执行页面仍保留在现有策略中心。

## 8. 认证与安全
- 使用 JWT 机制完成认证，主程序提供登录接口并签发 Token。
- 管理账户凭据存储在 `.env`，至少包含一个管理员账号，必要时可补充访客只读账号。
- 敏感操作（如下单、修改配置）必须在服务端校验 JWT，内部服务通信保持在受控网络，不直接暴露。

## 8.1 云端订阅授权与本地运行控制
- ATI 云端授权平台负责账号、订阅、试用、环境绑定、EULA 记录、通知与管理员授权；本地运行时不直接依赖 Stripe，而是依赖云端签发的短期运行租约（runtime lease）。
- 本地授权状态、安装密钥、环境绑定、Cloud session/runtime token 与 runtime lease 只能持久化到 Redis 的固定协议 key `license:local-runtime:state:local`；该 key 与 365 天 TTL 必须由共享 SDK 的代码常量定义，禁止通过环境变量或部署配置改写，也禁止写入 `data/`、`logs/`、源码目录或其他磁盘文件或从历史文件恢复。TTL 在 Redis 读取（`GETEX`）、心跳和任何状态更新（带 `EX` 的 `SET`）时滑动续期；Redis 不可用或状态缺少 `install_secret` 时必须 fail closed，不得启用文件或其他缓存兜底。
- 云端平台代码必须保持独立项目结构：`cloud/backend` 为 Cloudflare Workers 后端，`cloud/frontend` 为 Cloudflare Pages 前端；不得继续与本地 `src/server` 或本地 `frontend` 混部部署。
- 授权控制必须同时落在三个位置：
  - 服务注册发现前：服务写入 `services:registry` 前必须通过本地 `license-agent` 授权检查；未授权服务不得注册。
  - 下游客户端创建前：主程序及其他服务在创建 `simulation`、`audit`、`agents`、`strategy_studio` 等客户端实例前必须检查 entitlement；未授权时不得创建客户端实例。
  - watchdog 执行层：`service-watchdog` 内置 `license-agent`，负责续租、离线倒计时、越权容器停止和整套系统下线。
- 本地 `license-agent` 默认并入 `service-watchdog`，而不是新增独立容器；后续如需隔离，可再拆分。
- 顶部导航中的 `audit`、`studio`、`agents` 按钮必须由 entitlement 驱动显隐；未授权时不显示入口，同时后端仍需返回 `403 feature_not_licensed` 作为硬校验。
- 本地前端必须提供“初始安装后授权引导页”：当环境处于 `unbound` 或无有效租约时，页面应引导用户登录云端平台、选择试用或订阅、完成支付，并在支付/确认后回到本地继续激活当前环境。
- 本地授权进入 `expired_hard`、`revoked` 或绑定宽限/试用结束状态时，`service-watchdog` 必须继续保留 `api`、`frontend` 与 `service-watchdog` 三个 bootstrap 服务，确保本地登录和授权恢复入口可用；Broker Runner、Orders、Market Data、Risk、Strategy 等业务与交易服务继续停用。未登录用户必须先进入本地登录页，登录成功后再根据后端 `onboarding_reason`（`membership_expired`、`cloud_membership_unbound`、`trial_ended`）进入 onboarding；前端不得自行推断会员状态。onboarding 必须同时提供前往云平台重新订阅和重新绑定其他云平台会员两种操作。
- 首装授权引导流程必须串联：本地环境检测 -> 云端登录 -> 云端试用/订阅 -> Checkout（如需要）-> 回跳本地 -> 本地 `license-agent` 获取首个 runtime lease。
- 计划配置必须支持月付与年付两个计费周期；年付需支持优惠价展示。
- 新用户默认试用期为 7 天，试用结束后默认自动转为月付订阅；管理员可在后台修改默认试用时长并为单用户延长试用。
- 本地离线时，`license-agent` 必须基于缓存租约中的 `expires_at` 与 `offline_hard_deadline_at` 本地决策：
  - 租约到期前允许继续运行。
  - 租约到期后最多允许 24 小时离线宽限。
  - 超过 24 小时必须下线整个 ATI 系统。
- 云端通知必须支持邮件与 Telegram；Waiting List、试用、到期、离线和强制下线提醒需由云端自动发送。
- Waiting List 邮件发送设计基于 Cloudflare Email Service；异步通知任务建议通过 Cloudflare Queues 分发。
- 用户注册时必须同意版本化 EULA，并持久化 `eula_version`、`agreed_at` 等记录。EULA 必须明确：
  - ATI 仅允许运行于 IB Paper 账号。
  - 严禁连接或用于 IB Live 账号。
  - 用户若违反该限制，全部后果由用户自行承担。
  - 系统中的策略、交易、分析与输出仅用于教育和研究，不构成投资建议。
- `ai_model_ops`、`news`、`backtest` 及其对应前后端已废弃，不纳入云端授权计划、管理员后台或 entitlement 范围。

## 9. 文档与计划维护
- 完成任一开发里程碑后必须更新《开发计划》首部的进度表，记录状态变更与关键备注。
- 相关模块的详细说明（如日志模块）需在 `docs/` 下维护专题文档，并在本规范中保留引用。
- 如规范有新增或调整，需同步更新本文件并在提交说明中强调。
- Exit & Simulation Workflows 的阶段任务跟踪见 `docs/exit_sim_workflow context_12_tasks.md`。

## 9.1 Simulation Service（Phase 0 / 1）补充约定
- 新增 `Simulation Service` 作为独立后端服务，默认端口 `8111`，应用工厂入口为 `src.sim_service.application:create_app`。
- `Simulation Service` 首期必须支持：
  - `GET /healthz`
  - `GET /readyz`
  - `POST /sim/estimate`
  - `GET /sim/runs`（支持 `limit/sim_run_id/decision_trace_id/status/symbol/strategy_id/created_from/created_to`）
  - `GET /sim/runs/detailed`（支持 `limit/sim_run_id/decision_trace_id/status/symbol/strategy_id/created_from/created_to`）
  - `GET /sim/analytics/counterfactual`
  - `GET /sim/analytics/dry-run`
  - `GET /sim/analytics/audit`
  - `POST /audit/counterfactual/jobs`
  - `GET /audit/counterfactual/jobs/{job_id}`
  - `GET /audit/counterfactual/jobs/{job_id}/result`
  - `POST /sim/runs`
  - `GET /sim/runs/{sim_run_id}`
  - `GET /sim/runs/{sim_run_id}/result`
  - `POST /sim/runs/{sim_run_id}/cancel`
- Phase 1 采用 dry-run 集成：
  - Risk 服务在记录 Exit Intent 时可以调用 `Simulation Service`。
  - 默认仅产出建议执行计划与审计事件，不得直接改变真实订单流。
  - 是否真正影响订单流必须继续受 `SIM_SERVICE_ENABLED` 与 `SIM_SERVICE_DRY_RUN` 双开关控制。
- 多模块联动约定：
  - `risk_service`、`sim_service`、主程序网关、`public/docker-compose.yml`、环境生成脚本的修改，均属于跨模块规格变更。
  - 发生此类变更时，必须同步更新本文件与对应运行文档。
- 本地 Docker 挂载运行约定：
  - 新增服务必须支持“容器内运行 + 项目目录挂载”模式。
  - 启动阶段要自动生成 `config/sim_service.env`，并将容器内 Redis/服务地址替换为容器网络可达地址。
  - 日志仍统一落到 `logs/` 目录，服务注册发现继续使用 `services:registry`。

### Order Flow Studio（当前实现补充）
- 主程序配置中心当前已提供以下接口：
  - `GET /config/order-flow`
  - `PUT /config/order-flow`
  - `GET /config/order-flow/snapshots`
  - `POST /config/order-flow/validate`
  - `POST /config/order-flow/dry-run`
- `POST /config/order-flow/validate` 用于校验当前 Redis 中的订单流配置，返回：
  - `ok`
  - `errors[]`
  - `warnings[]`
  - `validated_at`
- `POST /config/order-flow/dry-run` 用于基于当前配置做一次前端可视化试跑，输入至少包含：
  - `symbol`
  - `side`
  - `quantity`
  - `strategy_id`
  - `reason`
  - 可选 `scenario_preset`（`sim_timeout/p_loss_breach/cooldown_hit/orders_reject`）
  - 可选 `mark_price`、`entry_price`
- `POST /config/order-flow/dry-run` 返回：
  - `highlighted_stage`
  - `path_replay[]`
  - `scenario_matrix[]`
  - `execution_plan_preview`
  - `evaluated_at`
- `Order Flow Studio` 当前还支持两组可持久化覆盖规则：
  - `symbol_overrides.rules`
  - `strategy_overrides.rules`
  - 两者均以 JSON object 形式存储在配置中心中，用于按标的/策略覆盖全局参数。
- `Feature Flags` 当前还支持灰度范围配置：
  - `feature_flags.symbol_allowlist`
  - `feature_flags.strategy_allowlist`
  - `feature_flags.template_allowlist`
  - `feature_flags.rollout_percent`
- `GET /config/order-flow/snapshots` 返回最近的配置快照列表，用于查看版本变更历史。
- 前端统一工作台当前包含以下与仿真相关的一级标签页：
  - `Overview`
  - `Order Flow Studio`
  - `概率仿真`
  - `Templates`
  - `Feature Flags`
  - `Sim Runs`
  - `Counterfactual`
  - `Dry-Run 对比`
- 当前前端支持：
  - 在 `Templates` 中对 Simulation 模板进行安装默认模板、编辑、保存、删除
  - 在 `Templates` 中支持“克隆当前模板后再编辑”
  - 在 `Order Flow Studio` 中执行配置校验与场景试跑
  - 在 `Order Flow Studio` 中点击节点并编辑该节点“全量参数 JSON”，可直接回写配置中心
  - 在 `Sim Runs` 中查看最近运行的 `sim_run_id / exec_plan_id / EV / P(loss)`
  - 在 `Sim Runs` 中按 `status / symbol / strategy / time range` 进行后端筛选，并查看当前选中运行的详情
  - 在 `概率仿真` 中显示 `Market Price` 数据来源（`market_data.ticker` / `account.position_mark_price`）及更新时间
  - 在 `Counterfactual` 中创建作业并读取 `/audit/counterfactual/jobs*` 结果
  - 在 `Dry-Run` 中展示 `would_accelerate_exit` 与解释文案
  - `Counterfactual / Dry-Run / Audit` 优先使用主程序 `/sim/analytics/*` 的后端聚合结果，而不是只在前端临时拼装

### Orders（Phase 2 显式字段）
- `GET /orders` 支持按 `decision_trace_id`、`sim_run_id`、`exec_plan_id` 过滤。
- 以上字段在 orders 表中为独立列，不依赖 `raw_payload` 解析。

## 9.2 Strategy Studio（当前实现补充）
- Strategy Studio 已迁入 Cloud 仓库，应用工厂入口为 `cloud/backend/src/strategy_studio_service.application:create_app`，默认端口 `8112`。
- 启动与部署方式需对齐 Audit Service：
  - 本地脚本：`cd cloud && ./scripts/run/strategy_studio.sh dev`
  - Docker 启动脚本：`cloud/docker/start_strategy_studio_service.sh`
  - Docker Compose 服务名：`cloud-strategy-studio-service`
  - 容器名：`cloud-strategy-studio-service`
- 服务必须复用现有公共模块：
  - 公共能力统一通过私有 `ati-shared-sdk` 引用，不直接依赖主仓库源码。
- Workflow 运行时数据必须写入 `studio_workflow_definitions`、`studio_workflow_versions`、`studio_workflow_runs` 等 workflow 专用表；`studio_workflow_definitions` 已废弃，运行时不得创建、读取或写入该表。
- Strategy Studio 不再提供 preset 数据模型、preset API 或 preset -> workflow 生成链路；复用与变体维护统一通过 workflow version 管理。
- 当前未实现多用户和授权时，Strategy Studio 运行在单用户模式：系统固定使用 `guest` 用户与 `workflow-context`，该 workflow context 是用户级容器，内部可包含多个 `workflow` 和多个已发布 `package/version` 产物。
- 为未来 SaaS 化预留的数据模型必须保留 `ownerUserId / tenantId` 维度；后续扩展为多用户时，应切换为“一用户一个 workflow context”，而不是重新引入“一个 workflow 一个 workflow context”的模型。
- Strategy Studio 的异步阶段任务必须通过 Redis -> 主程序 WebSocket 网关 -> 前端订阅链路推送状态，禁止前端对 `stages/jobs/{job_id}` 做轮询刷新；当前推送主题为 `strategy_studio.job`。
- 当前首个 workflow 的阶段拆分为：
  - `screener`：异常期权活跃度 + 近 1 月价格变化
  - `technical`：1m/1h/1d/1w K 线与技术面 thesis
  - `options`：近端期权链 / Greeks / gamma / risk-reward
  - `signal`：生成可部署的 `StrategySpec` / StageGraph 节点定义，由 Strategy Service 在运行时执行
- `screener` 与 `options` 阶段应优先调用 `market_data` 的真实期权接口；当 IB 原生缺少完全等价字段时，允许使用基于期权链 snapshot 的派生指标，但必须在结果或 notes 中显式说明该字段为代理值。
- `screener` 阶段允许在 scanner 返回候选后，为每个 symbol 拉取日线历史 K 线以计算 `月涨跌幅 / relative volume`；若单个 symbol 缺少历史数据或期权链快照，应将该 symbol 标记为 skipped 并在结果中展示原因，不得让整个阶段因此失败。
- 阶段执行必须分为：
  - `data collection / indicator calculation`
  - `llm analysis`
  - `stageRuns persistence + audit event`
- 工作台配置中需持久化 `workflowNodes[]`，每个节点至少包含：
  - `nodeId`
  - `stageId`
  - `title`
  - `enabled`
  - `promptTemplateId`
  - `config`
- 每个 workflow context 还需持久化：
  - `binding`
  - `stageRuns`
- `binding` 用于记录绑定到 `strategy_service` 的执行策略与是否已上线。
- `stageRuns` 用于记录每一步最近一次 `dataContext`、输出、`logId`、`auditEventId`、错误信息和耗时。
- 前端允许通过 CRUD 与排序组合这些节点，以支持不同策略 setup workflow 的复用。
- 前端信息架构必须遵循逐级导航原则：`workflow context -> workflow list -> workflow detail -> node detail / package detail`；不同层级对象不得长期以同层平铺面板方式展示。
- 当前默认周期约束为：
  - `primary_interval=1d`
  - `execution_interval=1h`
  - `holding_period_days=5`
  - `target_dte_days=7`
- 若 LLM 改动上述周期，输出中必须显式说明原因，且审计链路应记录该决策。

## 9.3 Strategy Studio 统一退出场景协议

- 回测和模拟中的 `fixed`、`atr`、`trail_atr` 只是用户选择的场景参数，不是独立退出算法；任务创建后必须由 Strategy Studio 后端编译为完整 `ee.v2`，再交给共享 Exit Engine 执行。
- 客户端不得提交 `inline overrideSpec`。回测请求使用 `exitEngine.source=scenario`、`scenarioType` 和严格校验的 `scenarioParams`；服务端在任务入队前保存 `compiledSpec`，用于执行、审计和结果复现。
- 三个正式模板为：
  - `ee_template.fixed_rr`：`R = fixedStopPoints`，`TP distance = R × riskRatio`。
  - `ee_template.atr_rr`：默认 `atrMultiple=1`；`R = ATR(atrPeriod) × atrMultiple`，`TP distance = R × riskRatio`。
  - `ee_template.trail_atr_rr`：只启用一条 `trailing_stop.atr` 规则，默认 `activateAtRR=0`、`atrMultiple=1`、`riskRatio=2`，从开仓起立即负责 SL/TP。SL 从有利价格水位按 `ATR × atrMultiple` 单调收紧；TP 以最新价格为基准按 `ATR × atrMultiple × riskRatio` 计算并随最新价格上下更新。该模板不生成 Hard Stop 或 Take Profit RR 规则。
- `fixed`、`atr`、`trail_atr` 场景统一使用场景参数 `riskRatio`；它只写入当前场景实际生成的 RR 规则。`trail_atr` 中该值只写入 `trailingStop.params.riskRatio`。不得使用 `profitLossRatio`、隐含常量或前端推导。
- EE 参数采用规则局部作用域：每个 `layers.*[]` 规则只能读取自己的 `params`。跨规则依赖必须由规范明确声明；其中 `trailingStop.activateAtRR=0` 不读取 `initialR`，只有 `activateAtRR>0` 时才读取独立 Hard Stop 建立的运行时 `initialR`。其他允许读取 `initialR` 的 RR 规则包括 `take_profit.rr`、`break_even.activateAtRR`、partial TP `atRR` 和 profit-giveback 激活条件。任何未声明的跨规则复制、回退、同名字段推导或前端合并显示均属于无效实现。
- `next_bar_open` 成交必须使用入场前最后一根已完成 K 线的 ATR；不得使用入场 K 线尚未完成的 High/Low 计算初始 SL/TP。
- 模板编辑器中每个启用的 EE rule 必须展示后端生成的激活条件和价格计算摘要；前端仅展示该摘要，不复制 EE 业务公式。

## 9.4 Prop Firm 模板、费用与 ProjectX dry-run 协议

- Shared SDK 统一提供版本化 `SpecTemplate`、`TaskTemplate`、`FeeProfile`；Cloud 与本地主程序必须使用同一份协议和内容 hash。
- 首版模板 ID：
  - `run_template.default`
  - `run_template.topstep_50k_combine`
  - `run_template.alpaca_us_equity_paper`
  - `fee_profile.topstepx.2026_07_20`
  - `fee_profile.alpaca_us_equity_paper.2026_06`
- Risk/EE 模板 materialize 后只能包含通用 `risk.v2` / `ee.v2` rule type；provider 名称只能出现在模板元数据或普通参数值中。
- `ee_template.topstep_50k_combine@2026.07.21` 必须物化为可独立执行的完整 EE：通用 `hardStop`、`takeProfit` 与 `emergencyExit(trigger=account_risk_exit_intent)` 各一条。`10 points / 2R` 是可编辑产品基线，不是 Prop Firm 官方阈值；账户级限制仍由 Risk Spec 定义。
- EE 计算预览必须按当前选中的 `workflowId` 从权威持久化仓库读取工作流上下文；不得依赖单进程草稿缓存，否则多 worker / MariaDB 工作流会错误返回 `Workflow not found`。
- Backtest/Simulation 创建任务时由 Strategy Studio 后端原子 materialize task template。任务模板的 Risk 在存在时强制应用；EE 默认保持工作流策略设置，只有用户显式选择模板 EE 时才覆盖。execution、instrument policy、fee、Monte Carlo、report 与 optimization 默认值仍来自任务模板，前端不得复制模板业务逻辑。
- fee profile 或 product rate 未知时必须拒绝任务/订单；禁止按 0 费用执行。Backtest、Simulation 和本地 dry-run 使用同一个 shared Fee Engine。
- Prop Firm 报告必须包含 deterministic firm requirement 结论、hard/session/objective 状态、MC outcome 概率、分位数和月度目标成功率优化方向。缺少 intraday equity path 时报告为 `blocked`，不得虚构 MLL 概率。
- Broker Runner 内建 profile `projectx_topstep`，其配置使用 `BROKER_RUNNER_PROJECTX_` namespace。`execution_mode` 只能取：
  - `dry_run`：本地 account/order/fill/fee/risk state；不调用 provider Order/Position/Account API。
  - `read_only`：只读取 provider snapshot/stream；拒绝下单；不得生成本地模拟成交。
  - `provider_api`：真实 provider 订单；必须经过后续人工 activation gate。
- 三种模式均已实现，但使用不同安全入口：普通设置开关只能在 `dry_run` 与 `read_only` 之间切换；`provider_api` 必须使用独立的管理员模式激活 operation，启动后仍保持 disarmed + kill-switch engaged，再由人工精确确认 scope 后 arm。任一模式初始化失败都必须 fail closed，不得回退到 dry-run。
- Topstep 50K dry-run 首版只允许 `FUT:MNQ`，最大 `5 mini equivalent`；手续费按 MNQ `$1.22` round-turn/contract；MLL 实时使用包含未实现 PnL 和费用的 equity，日终 balance 才抬升 floor。
- Topstep session 使用 `America/Chicago`：15:05 起阻断增加风险的订单，15:08 起本地 emergency flatten，17:00 重新开市；事件与状态仍以 UTC 持久化。
- dry-run 状态采用带 schema/adapter/mode/account/fee identity 的原子本地快照。损坏或身份不匹配必须 halt；reset 需要显式 `confirm=true`。
- Broker Runner 新增：
  - `GET /broker/dry-run/report`
  - `POST /broker/dry-run/reset`，body 为 `{ "confirm": true }`
  - `GET /broker/read-only/report`
  - `POST /broker/profiles/{profile_id}/execution-mode/validate`（只探测，不持久化；`provider_api` 需要独立精确 scope confirmation）
  - `GET /broker/provider/status`
  - `POST /broker/provider/arm`
  - `POST /broker/provider/kill-switch`
  - `POST /broker/provider/flatten`
  - `POST /broker/provider/partial-close`
  - `POST /broker/orders/{order_id}/modify`
  - `/broker/profiles` 安全投影增加 `execution_mode` 与 `dry_run`，不得暴露 provider credential 或 capability native secret。
- `projectx_topstep` 的 OrderResult/TradeUpdate 必须保持 `adapter_id=projectx_topstep`，并在安全 metadata 中记录 `executionMode=dry_run` 与 fee profile；provider order ID 在 dry-run 中不得伪造。
- ProjectX `read_only` 必须使用显式 account selector、API base URL、username/API key 和 `market_data_mode=provider_read_only`。认证 token 不得进入 manifest、report、日志或前端投影。
- `read_only` 启动顺序为 authenticate → exact account selection → exact active MNQ resolution → REST reconciliation → user/market SignalR subscribe。SignalR 重连后必须先重新拉取 REST snapshot，再恢复订阅。
- active MNQ 解析必须同时校验 `symbolId=F.US.MNQ`、`activeContract=true`、name root、tick size `0.25` 和 tick value `0.5`；换月时有多个 active match 必须要求显式 contract ID，禁止本地猜测。
- `read_only` 的 place/cancel/modify/close 等 mutation 必须返回稳定的 `read_only_mode`，不得创建本地模拟订单，也不得调用 provider mutation endpoint。
- Phase 3 的完整配置与运行步骤以 `docs/prop_firm/projectx_topstep_read_only_configuration_runbook.md` 为准。真实环境验收使用 `scripts/validation/projectx_read_only_soak.py`。工具只能访问 loopback Broker Runner，不能接收 provider credential 或调用 mutation；必须持续校验 active profile/mode/connection、active MNQ 元数据、初始 reconciliation 新鲜度、未解释差异为零、本地模拟订单为零以及 provider mutation count 为零。证据只能保存账户/合约加盐指纹和统计值。需要验证重启恢复时必须显式使用正数 `--restart-grace-seconds` 与 `--require-restart`；只有观察到新 `connected_since`/reconciliation 代际且更新后的 REST snapshot 时间更晚才算成功。TopstepX UI 对照仍是独立人工证据，不能由同源 REST snapshot 替代。
- ProjectX execution mode 使用 Redis key `broker_runner:execution_mode:{profile_id}` 持久化，并在 Broker Runner 构造 profile registry 之前应用；非法或不支持的持久化值必须阻止启动。
- 主 API 的安全模式入口为 `POST /runtime/broker-adapters/{adapter_id}/execution-mode`。请求只能指定 `dry_run|read_only` 且必须 `confirm=true`；流程顺序为：获取全局 broker switch lock、建立 side-effect gate、验证当前/目标均为空仓无挂单、目标只读探测、CAS 持久化、watchdog 重启、manifest mode 校验、刷新依赖服务。失败时回滚原模式。
- `provider_api` 模式只能通过 `POST /runtime/broker-adapters/{adapter_id}/provider-api/activate` 进入，并精确确认 account、active MNQ contract、template hash、quantity=1 和 local device id。退出使用 `.../provider-api/deactivate`，且必须先 disarm 并保持 kill switch engaged。普通 dry-run UI switch 永远不能进入或退出 `provider_api`。
- execution-mode 回滚自身失败时必须保留 side-effect gate；管理员使用 `POST /runtime/broker-execution-mode-changes/{operation_id}/recover` 恢复 previous mode、重启并验证后，系统才可清除 gate。
- `provider_api` 首版只允许单账户、已确认 active MNQ、DAY、单笔/最大净仓位 1 micro。所有新订单必须有 1–64 字符唯一 `client_order_id`；下单前先按 `customTag` 对账，mutation 只发送一次，连接不确定结果只允许查询恢复、禁止自动重发。已知 provider rejection 必须返回 `provider_operation_rejected`，不能错误归类为断线重试。
- provider adapter 启动必须验证并归档 flat dry-run state，校验 provider account/contract/template/equity floor，并保持 disarmed。人工 arm 前还必须确认 provider 无持仓/挂单且存在当前 quote。
- `GET /broker/provider/status` 在 `provider_api` 模式下可投影当前 MNQ bid/ask/last/timestamp，用于本机 canary 防止提交 marketable/stale 限价；不得包含 token、API key 或 provider credential。
- Phase 4 真实 mutation 验收使用 `scripts/validation/projectx_provider_canary.py`。默认 `preflight` 只允许 loopback GET 且不得接收 mutation scope。`execute-limit-canary` 必须读取权限为 `0400/0600` 的 exact-scope JSON，并同时校验 account、active contract、template hash、local device、quantity=1、唯一 client ID、明确真实风险确认、quote age≤5 秒、MNQ tick 对齐、距盘口 20–99 ticks 和 `09:30–14:29 America/Chicago` 窗口。固定流程为 exact arm → 单次 bracket limit → 向远离盘口方向 modify 1 tick → cancel → fill check → finally kill switch → flat/no-open-order verification；mutation 禁止自动重发，任意本地异常也不能跳过 kill-switch cleanup。证据只能保存 scope/order 加盐指纹和安全统计。该工具的实现和伪 provider 测试不构成真实 mutation 授权或真实账户验收通过。
- provider 实时风险使用 provider account + position + ProjectX quote 计算 equity；进入 MLL `$150` liquidation buffer、触发 hard breach 或到 15:08 CT 时自动 engage kill switch、撤单并强平。15:05 CT 后禁止增加风险；stale quote、非 MNQ、quantity>1、非 DAY、未知合约或无法计算风险均拒绝新开仓。
- 通用 EE runtime 支持 `emergency_exit.account_risk_intent`，由 `EEContext.accountRiskExitIntent` 显式触发；它仍是通用 EE rule，不包含 provider 专用判断。
- `emergency_exit.account_risk_intent` 与 `emergency_exit.engine_or_order_error` 必须按通用 `params.trigger` 区分；普通引擎错误 emergency rule 不得因账户风险 intent 被误触发。

## 9.5 外部 Python 策略代码加载边界

- 宿主机 `strategies/` 覆盖挂载到容器 `/app/src/strategies` 后，该目录必须按外部代码边界处理；主 API 与 Strategy Service 的启动模块不得顶层导入 `src.strategies.*`，单个策略文件损坏不能阻止登录和健康检查。
- 策略模板发现、策略文件列表以及用户上传发布必须共用后端校验器。校验顺序为 UTF-8 解码、Python AST 语法检查、独立子进程导入探测、`BaseStrategy` 子类构造和最小接口契约检查；禁止由前端自行判断代码是否有效。
- 独立探测必须有硬超时，并隔离捕获语法错误、缺失依赖、导入异常、构造异常和卡死。失败文件只记录 `strategy.source.rejected` 结构化事件并从模板/文件结果中排除，不得在主进程中继续导入或注册。
- 探测通过后必须核对源文件 SHA-256 未变化再加载，避免校验与加载之间文件被替换。运行中相同内容可按 digest 缓存探测结果；内容变化必须重新校验。
- 用户上传的 Python 策略必须先写入同目录隐藏临时文件，通过同一校验器后再原子替换目标文件；校验失败不得覆盖现有可用策略，也不得留下可被目录扫描加载的临时文件。
- 该校验用于故障隔离与契约检查，不等同于恶意代码安全沙箱；策略目录的写权限仍只能授予受信任的本机管理员。

## 10. PnL Calendar 验收口径
以下验收点用于 PnL Calendar 页面与 Trade Log 模块的交付验收，验收时需注明使用的环境、策略 ID、日期区间与用户/账户身份，确保可复现。

| 验收点 | 关键口径 | 验证方式与查询 |
| --- | --- | --- |
| 日历盈亏准确 | 日历日盈亏按成交 `fill.pnl` 逐日累加，返回 `months[]`、`start`、`end` 范围需覆盖实际成交日期。 | 调用策略服务 `GET /strategies/{strategy_id}/performance/calendar?period=day`，对返回 `calendar.months[].days[].pnl` 求和并对照成交数据源的逐日累计结果；确认日历 `start/end` 与成交范围一致。 |
| 周/月统计正确 | 周汇总与月汇总来自日粒度聚合：净盈亏=日净盈亏求和；胜率=正收益笔数/交易笔数；ROI=净盈亏/绝对盈亏。 | 在页面选择目标月份/周，使用前端汇总卡与周汇总列的数值，对照同一区间内 `dayMap`/成交列表的自算结果；确保符号数量统计与去重规则一致。 |
| Symbol/策略筛选有效 | Symbol 过滤按基础标的（支持前缀 `*`），策略过滤按策略标签精确匹配，日期范围同时生效。 | 在 PnL Calendar 页面输入 Symbol/策略筛选条件与日期范围，确认交易列表、日历、汇总卡与图表均随筛选联动更新，且仅包含匹配条目。 |
| Trade Detail 合并逻辑正确 | Trade Detail 合并组按 `TradeDate + Symbol` 归并，组内统计包括笔数、净盈亏、胜率与 ROI；明细表需能回溯到原始成交。 | 选择某日进入 Trade Detail，确认合并列表与明细列表均匹配当日成交记录，合并笔数/净盈亏与明细逐笔汇总一致。 |
| 所有图表渲染与数据正确 | 图表数据来自筛选后的成交：日净盈亏/累计盈亏/回撤、持仓时长分布、时段分布、标的盈亏排行、周统计。 | 校验图表序列与同口径的聚合结果一致（可在调试模式或导出数据中逐项对比）。 |
| 日志增删改查可用 | Trade Log 支持按日期与身份过滤查询，支持创建、更新、删除；周日志只读字段需由服务端自动写入。 | 使用 Orders 服务 `GET /trade_logs`、`POST /trade_logs`、`PATCH /trade_logs/{id}`、`DELETE /trade_logs/{id}` 验证 CRUD；创建/更新周日志时确认 `weekly_*` 字段自动刷新。 |
| weekly 自动字段正确 | 周日志字段由订单填充统计自动生成：`weekly_total_trades`、`weekly_pnl_result`、`weekly_max_win/loss`、`weekly_win_rate`、`follows_daily_limit`。 | 创建或更新周日志后，校验返回体中 `weekly_*` 字段与该周成交数据一致，且在更新时不可被客户端覆盖。 |
| 性能在上千笔交易可接受 | 千笔以上成交加载后，筛选、月份切换与图表重绘保持可用；避免明显卡顿或长时间白屏。 | 载入 ≥1000 笔成交数据，记录筛选切换与月份导航交互耗时；前端主线程应保持可响应（建议单次重算在秒级内完成）。 |
| UI 在移动端可用（周汇总列隐藏） | 768px 及以下宽度下日历布局需单列显示，周汇总列不显示以保证可读性。 | 使用浏览器响应式模式切换到手机宽度，确认周汇总列与表头隐藏，日历、日志侧栏和详情弹窗仍可正常交互。 |
