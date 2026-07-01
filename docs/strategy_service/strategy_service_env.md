# Strategy 服务环境生成说明

## 1. 背景
- Strategy 服务在运行时需要一组环境变量来驱动 FastAPI 元数据、Redis 推送频道以及策略指标调度参数。
- 为与 Account / Orders / Market Data / Risk 服务保持一致，仓库提供自动化脚本生成 `.env.strategy` 模板，避免重复维护 Redis 与市场数据集成配置。
- 模板与 `config/strategy_service.env.example` 内容保持同步，可通过脚本快速生成后根据部署环境调整。

## 2. 生成脚本
- 执行 `python scripts/env/generate_strategy_env.py`，默认写入 `config/strategy_service.env`。
- 常用参数：
  - `--output PATH`：指定输出路径（例如 `--output ./deploy/.env.strategy`）。
  - `--overwrite`：目标文件已存在时需显式添加该参数才会覆盖，避免误删人工调优后的配置。
- 生成脚本会优先读取根目录 `.env.example` 与 `config/strategy_service.env.example` 的模板值，再叠加本地 `.env` 与进程环境变量，通过 `load_shared_env_values()`、`load_strategy_example_defaults()` 等助手函数统一解析，确保生成的 `.env.strategy` 与服务运行时加载的基线完全一致。【F:scripts/env/generate_strategy_env.py†L16-L164】

## 3. 模板字段说明
- **FastAPI 元数据**：`STRATEGY_APP_NAME`、`STRATEGY_APP_VERSION`、`STRATEGY_DOCS_URL` 等控制服务标题、版本与 OpenAPI 地址；对应默认值来自 `config/strategy_service.env.example` 与 `.env.example`，`load_strategy_example_defaults()` 会在服务启动与 pytest fixture 中重用这套模板。【F:src/strategy_service/config.py†L16-L207】【F:tests/strategy/conftest.py†L10-L104】
- **跨域设置**：`STRATEGY_CORS_ENABLED` 及 `STRATEGY_CORS_ALLOW_*` 控制 Web 管理端访问策略，默认关闭，可根据部署域名开放。
- **Redis 推送**：`STRATEGY_STATUS_CHANNEL`、`STRATEGY_METRICS_CHANNEL`、`STRATEGY_PUBLISH_STATUS_EVENTS`、`STRATEGY_PUBLISH_METRIC_EVENTS` 指定状态/指标推送频道与是否启用推送，需与主程序和前端约定保持一致。默认频道名称取自 `config/strategy_service.env.example`，执行生成脚本后可直接对照产出的 `.env.strategy` 确认是否与部署约定一致。
- **Market Data 订阅**：脚本会额外写入 `MARKET_DATA_REDIS_CHANNEL_PREFIX`、`MARKET_DATA_REDIS_DOM_CHANNEL`、`MARKET_DATA_REDIS_TICKER_CHANNEL`、`MARKET_DATA_REDIS_BAR_CHANNEL`，这些变量与 Market Data / Risk 服务共享，确保三方监听同一行情推送频道，可直接传入策略执行器或 WebSocket 客户端。新增 `STRATEGY_MARKET_DATA_RETRY_INTERVAL` 用于控制订阅同步的重试间隔，支持在行情服务抖动时放缓重试节奏。
- **运行告警**：策略服务在订阅失败时会输出结构化日志事件 `strategy.market_data.subscription_failure`（包含 `stage`、`symbol`、`reason` 等字段），并通过 `StrategyServiceResources.subscription_health_metrics()` 暴露失败与重试计数；实例化后的 FastAPI 应用也会在 `app.state.strategy_subscription_metrics` 中保留同一份数据，方便运维侧直接采集。
- **Market Data REST 超时**：`STRATEGY_MARKET_DATA_TIMEOUT` 用于配置与行情 REST 服务交互时的请求超时，默认值已从 5 秒提升至 20 秒。该字段既可以填写浮点值，也可以使用 `httpx.Timeout(...)` 的细粒度设置以满足延迟较高或需要分离连接/读取超时的部署场景。
- **指标调度**：`STRATEGY_METRICS_REFRESH_INTERVAL` 与 `STRATEGY_PERFORMANCE_PERIODS` 决定实时指标刷新频率与聚合周期列表，可按部署需求调低或扩展。
- **服务注册与发现**：`STRATEGY_SERVICE_REGISTRY_*` 字段决定 Strategy 服务在 Redis 注册表中的呈现方式，默认会以 `strategy` 名称写入 `services:registry` 哈希，并每 30 秒刷新一次心跳；当部署环境提供外部路由或反向代理时可改写 `HOST`/`PORT` 或直接提供 `URL`。若其他组件需要通过注册表解析依赖，可开启 `STRATEGY_SERVICE_DISCOVERY_ENABLED` 并指定 `STRATEGY_SERVICE_DISCOVERY_REGISTRY_KEY`，同时保留 `STRATEGY_ORDERS_SERVICE_NAME`、`STRATEGY_RISK_SERVICE_NAME` 与 `STRATEGY_MARKET_DATA_SERVICE_NAME` 便于下游以约定名称查询 REST 入口。【F:config/strategy_service.env.example†L47-L60】
- **共享配置**：`REDIS_URL` 指向消息总线；生成脚本会复用根目录 `.env` 中的日志、数据库等默认值，确保多服务之间保持一致的基础连接信息。

## 4. 部署建议
- 生成模板后，可根据策略运行规模调整推送频道前缀（如 `prod.strategy.status`）以隔离多环境消息。
- 若 Strategy 服务需与主程序共用 Redis，可在执行脚本前通过 `.env` 预设 `REDIS_URL` 确保输出一致。
- 建议将最终 `.env.strategy` 纳入部署管道（systemd、Docker Compose、Kubernetes Secret 等），并与主程序共享的 `.env` 一并加载，确保 Redis 与服务发现配置一致。
- 当新增策略指标或自定义统计周期时，同步更新 `STRATEGY_PERFORMANCE_PERIODS`，减少前端/服务端字段不一致的风险。

## 5. 市场数据集成与凭据管理
- Strategy 服务不维护 broker 连接字段，改为依赖 Market Data / Orders，并由它们通过 Broker Runner 访问具体 broker adapter。`.env.strategy` 中只保留市场数据的 REST / Redis 入口以及调度参数，减少重复配置。
- 若部署使用 IBKR Paper 插件，请在 `config/broker_runner_service.env` 中维护 `BROKER_RUNNER_IB_*` 字段。不要在 Strategy、Market Data、Orders 或 Account 专用 env 中重复声明 `IB_GATEWAY_*`。
- 建议使用 Kubernetes Secret、HashiCorp Vault 或云密钥管理服务托管 IB 凭据，并由 Broker Runner 在启动时注入。Strategy 服务无需持有账号密码，只需保证能够发现 Market Data 与 Orders 服务即可。

## 6. 调度与回收监控指标
- Strategy 服务会在运行时构建 `StrategyServiceMonitor`，聚合以下指标并写入结构化日志：
  - `scanner.scheduler.tick`：记录调度触发原因、耗时与是否成功，可据此计算调度成功率；
  - `ib.api.call`：仅在启用了 `IBScannerClient` 时记录扫描调用的平均/最大延迟，用于兼容仍依赖 IB 的部署；
  - `scanner.child.reclaim`：跟踪子策略回收耗时及失败原因。
- 指标快照可以通过 `app.state.strategy_monitor.snapshot()` 直接在 FastAPI 应用内部获取，返回 `scheduler`、`ib_calls`、`child_reclaims` 三类数据的总次数、失败次数、平均值与最大值。
- 建议在日志采集或 APM 平台中订阅上述事件，配置告警规则：
  - 5 分钟内 `scanner.scheduler.tick` 失败率 > 5% 触发调度异常告警；
  - 如启用 IB 扫描器，`ib.api.call` P95 超过 2 秒时提示底层 API 响应缓慢；
  - `scanner.child.reclaim` 单次耗时超过 30 秒或连续失败，提示回收线程卡死。

## 7. 扫描器元数据缓存
- Strategy 服务启动后会在后台调用 `IBScannerClient.fetch_scanner_metadata()`，一旦 IB 连接可用就把最新的枚举写入 `config/scanner_metadata_fallback.json`。该文件正是 UI 与服务在 IB 不可达时使用的兜底缓存，运维侧只需备份或挂载该路径即可与多实例共享。 【F:src/strategy/scanner/metadata_fallback.py†L20-L35】【F:src/strategy/resources.py†L3470-L3499】
- FastAPI 提供 `POST /strategy/scanner/metadata/refresh` 与 `POST /strategy/scanner/metadata/refresh`（外部服务入口）两个管理端点用于手动触发刷新，后台任务与手动刷新都会更新同一份缓存文件。若 IB 持续不可用，可在完成刷新后重启 Strategy 服务以确保 `load_fallback_metadata()` 在启动阶段加载刚写入的快照。 【F:src/strategy/routes.py†L368-L418】【F:src/server/routes/strategy.py†L603-L650】
- 当 UI 显示 `source=cache` 且 `fetchedAt` 时间较早时，表示正从 `config/scanner_metadata_fallback.json` 读取旧数据，可通过上述刷新端点或直接替换该文件来恢复最新的过滤器定义。
