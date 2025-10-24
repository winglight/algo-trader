# Strategy 服务 IB 配置与环境生成说明

## 1. 背景
- Strategy 服务在运行时需要一组环境变量来驱动 FastAPI 元数据、Redis 推送频道以及策略指标调度参数。
- 为与 Account / Orders / Market Data / Risk 服务保持一致，仓库提供自动化脚本生成 `.env.strategy` 模板，避免重复维护 Redis、IB 连接配置。
- 模板与 `config/strategy_service.env.example` 内容保持同步，可通过脚本快速生成后根据部署环境调整。

## 2. 生成脚本
- 执行 `python scripts/generate_strategy_env.py`，默认写入 `config/strategy_service.env`。
- 常用参数：
  - `--output PATH`：指定输出路径（例如 `--output ./deploy/.env.strategy`）。
  - `--overwrite`：目标文件已存在时需显式添加该参数才会覆盖，避免误删人工调优后的配置。
- 生成脚本会优先读取根目录 `.env.example` 与 `config/strategy_service.env.example` 的模板值，再叠加本地 `.env` 与进程环境变量，通过 `load_shared_env_values()`、`load_strategy_example_defaults()` 等助手函数统一解析，确保生成的 `.env.strategy` 与服务运行时加载的基线完全一致。【F:scripts/generate_strategy_env.py†L16-L164】

## 3. 模板字段说明
- **FastAPI 元数据**：`STRATEGY_APP_NAME`、`STRATEGY_APP_VERSION`、`STRATEGY_DOCS_URL` 等控制服务标题、版本与 OpenAPI 地址；对应默认值来自 `config/strategy_service.env.example` 与 `.env.example`，`load_strategy_example_defaults()` 会在服务启动与 pytest fixture 中重用这套模板。【F:src/strategy_service/config.py†L16-L207】【F:tests/strategy/conftest.py†L10-L104】
- **跨域设置**：`STRATEGY_CORS_ENABLED` 及 `STRATEGY_CORS_ALLOW_*` 控制 Web 管理端访问策略，默认关闭，可根据部署域名开放。
- **Redis 推送**：`STRATEGY_STATUS_CHANNEL`、`STRATEGY_METRICS_CHANNEL`、`STRATEGY_PUBLISH_STATUS_EVENTS`、`STRATEGY_PUBLISH_METRIC_EVENTS` 指定状态/指标推送频道与是否启用推送，需与主程序和前端约定保持一致。默认频道名称取自 `config/strategy_service.env.example`，执行生成脚本后可直接对照产出的 `.env.strategy` 确认是否与部署约定一致。
- **Market Data 订阅**：脚本会额外写入 `MARKET_DATA_REDIS_CHANNEL_PREFIX`、`MARKET_DATA_REDIS_DOM_CHANNEL`、`MARKET_DATA_REDIS_TICKER_CHANNEL`、`MARKET_DATA_REDIS_BAR_CHANNEL`，这些变量与 Market Data / Risk 服务共享，确保三方监听同一行情推送频道，可直接传入策略执行器或 WebSocket 客户端。新增 `STRATEGY_MARKET_DATA_RETRY_INTERVAL` 用于控制订阅同步的重试间隔，支持在行情服务抖动时放缓重试节奏。
- **运行告警**：策略服务在订阅失败时会输出结构化日志事件 `strategy.market_data.subscription_failure`（包含 `stage`、`symbol`、`reason` 等字段），并通过 `StrategyServiceResources.subscription_health_metrics()` 暴露失败与重试计数；实例化后的 FastAPI 应用也会在 `app.state.strategy_subscription_metrics` 中保留同一份数据，方便运维侧直接采集。
- **Market Data REST 超时**：`STRATEGY_MARKET_DATA_TIMEOUT` 用于配置与行情 REST 服务交互时的请求超时，默认值已从 5 秒提升至 20 秒。该字段既可以填写浮点值，也可以使用 `httpx.Timeout(...)` 的细粒度设置以满足延迟较高或需要分离连接/读取超时的部署场景。
- **指标调度**：`STRATEGY_METRICS_REFRESH_INTERVAL` 与 `STRATEGY_PERFORMANCE_PERIODS` 决定实时指标刷新频率与聚合周期列表，可按部署需求调低或扩展。
- **服务注册与发现**：`STRATEGY_SERVICE_REGISTRY_*` 字段决定 Strategy 服务在 Redis 注册表中的呈现方式，默认会以 `strategy` 名称写入 `services:registry` 哈希，并每 30 秒刷新一次心跳；当部署环境提供外部路由或反向代理时可改写 `HOST`/`PORT` 或直接提供 `URL`。若其他组件需要通过注册表解析依赖，可开启 `STRATEGY_SERVICE_DISCOVERY_ENABLED` 并指定 `STRATEGY_SERVICE_DISCOVERY_REGISTRY_KEY`，同时保留 `STRATEGY_ORDERS_SERVICE_NAME`、`STRATEGY_RISK_SERVICE_NAME` 与 `STRATEGY_MARKET_DATA_SERVICE_NAME` 便于下游以约定名称查询 REST 入口。【F:config/strategy_service.env.example†L47-L60】
- **共享配置**：`REDIS_URL` 指向消息总线；脚本同时写入 `IB_*` 字段，便于在策略需要直接访问 IB 网关时复用连接。详细含义参见《IB Connection Manager 指引》与《IB 服务客户端模板说明》。

## 4. 部署建议
- 生成模板后，可根据策略运行规模调整推送频道前缀（如 `prod.strategy.status`）以隔离多环境消息。
- 若 Strategy 服务需与主程序共用 Redis，可在执行脚本前通过 `.env` 预设 `REDIS_URL` 确保输出一致。
- 建议将最终 `.env.strategy` 纳入部署管道（systemd、Docker Compose、Kubernetes Secret 等），并与主程序共享的 `.env` 一并加载，确保 Redis 与 IB 连接参数一致。
- 当新增策略指标或自定义统计周期时，同步更新 `STRATEGY_PERFORMANCE_PERIODS`，减少前端/服务端字段不一致的风险。

## 5. IB 凭据注入与热更新
- IB Gateway 的登录凭据建议由 Kubernetes Secret、HashiCorp Vault 或云厂商的密钥管理服务统一托管，再以环境变量形式注入容器。例如在 Secret 中维护 `IB_GATEWAY_USERNAME` / `IB_GATEWAY_PASSWORD`，并通过启动脚本写入 Gateway 容器需要的配置文件。
- Strategy 服务自身仅依赖 `IB_GATEWAY_HOST`、`IB_GATEWAY_PORT`、`IB_CLIENT_ID` 等连接参数，不会持久化账号密码。更新凭据时的推荐流程为：
  1. 更新 Secret 或外部密钥；
  2. 重启 IB Gateway 容器或执行其支持的热加载命令；
  3. 调用平台管理接口 `POST /services/strategy/restart`（或执行 `systemctl restart strategy-service`）使 Strategy 服务重新建立到 Gateway 的会话。
- 若采用 systemd，请确保 `EnvironmentFile=` 指向的文件不包含明文密码，所有敏感字段通过 `Environment=` 或 `LoadCredential=` 引用 Secret，避免被意外写入日志。

## 6. 调度与回收监控指标
- Strategy 服务会在运行时构建 `StrategyServiceMonitor`，聚合以下指标并写入结构化日志：
  - `scanner.scheduler.tick`：记录调度触发原因、耗时与是否成功，可据此计算调度成功率；
  - `ib.api.call`：统计 `IBScannerClient.fetch_once` 与后续扩展操作的平均/最大延迟；
  - `scanner.child.reclaim`：跟踪子策略回收耗时及失败原因。
- 指标快照可以通过 `app.state.strategy_monitor.snapshot()` 直接在 FastAPI 应用内部获取，返回 `scheduler`、`ib_calls`、`child_reclaims` 三类数据的总次数、失败次数、平均值与最大值。
- 建议在日志采集或 APM 平台中订阅上述事件，配置告警规则：
  - 5 分钟内 `scanner.scheduler.tick` 失败率 > 5% 触发调度异常告警；
  - `ib.api.call` P95 超过 2 秒时提示 IB API 响应缓慢；
  - `scanner.child.reclaim` 单次耗时超过 30 秒或连续失败，提示回收线程卡死。
