# Risk 服务 IB 配置与环境生成说明

## 1. 背景
- Risk 服务在运行时需要两类配置：FastAPI 元数据/推送通道参数以及风险引擎的告警等级、追踪止损等调优选项。
- 与 Account / Orders / Market Data 服务一致，仓库提供自动化脚本生成 `.env.risk` 模板，避免手动维护 Redis、IB 连接等公共配置。
- 模板默认与 `config/risk_service.env.example` 保持同步，可在生成后按部署环境修改。

## 2. 生成脚本
- 执行 `python scripts/generate_risk_env.py`，默认写入 `config/risk_service.env`。
- 常用参数：
  - `--output PATH`：指定输出路径（如 `--output ./deploy/.env.risk`）。
  - `--overwrite`：若目标文件已存在需显式添加以覆盖，避免误删人工调整的内容。
- 生成脚本会先读取根目录 `.env.example` 与 `config/risk_service.env.example` 的模板，再叠加本地 `.env` 与进程环境变量，通过 `load_shared_env_values()`、`load_risk_example_defaults()` 等助手函数统一解析默认值，确保 CLI 输出、测试与运行时加载到的基线一致。【F:scripts/generate_risk_env.py†L15-L156】

## 3. 模板字段说明
- **FastAPI 元数据**：`RISK_APP_NAME`、`RISK_APP_VERSION`、`RISK_DOCS_URL` 等控制服务标题、版本与 OpenAPI 地址；这些缺省值来自 `config/risk_service.env.example` 和 `.env.example`，`load_risk_example_defaults()` 会在服务启动及 pytest fixture 中重用同样的模板，避免出现漂移。【F:src/risk_service/config.py†L18-L206】【F:tests/risk/conftest.py†L14-L182】
- **跨域设置**：`RISK_CORS_ENABLED` 与 `RISK_CORS_ALLOW_*` 控制 Web 管理端访问策略，默认关闭，可根据部署域名开放。
- **Redis 通道**：`RISK_ALERTS_CHANNEL`、`RISK_METRICS_CHANNEL`、`RISK_PUBLISH_METRICS`、`RISK_EVENT_HISTORY_LIMIT`、`RISK_PERFORMANCE_METRICS` 决定告警与指标推送的频道、频次及保留指标，默认值与 `config/risk_service.env.example` 中的 `risk.alert`、`risk.metric` 等字段同步，可通过运行上文命令生成的配置文件核对。
- **订单服务集成**：`RISK_ORDERS_CHANNEL_PREFIX`、`RISK_ORDERS_STATUS_CHANNEL`、`RISK_ORDERS_FILL_CHANNEL` 与 Orders 服务的 Redis 频道保持一致，`RISK_ORDERS_BASE_URL`、`RISK_ORDERS_TIMEOUT` 控制风险事件自动触发的订单请求目标地址与超时，便于直接下发平仓/减仓指令。
- **行情与仓位订阅**：生成脚本会同步写入 `MARKET_DATA_REDIS_CHANNEL_PREFIX`、`MARKET_DATA_REDIS_DOM_CHANNEL`、`MARKET_DATA_REDIS_TICKER_CHANNEL`、`MARKET_DATA_REDIS_BAR_CHANNEL`，与 Market Data / Strategy 服务保持一致；同时输出 `ACCOUNT_REDIS_CHANNEL_PREFIX`、`ACCOUNT_REDIS_POSITIONS_CHANNEL`，便于风险服务直接监听账户仓位通道，与行情价格一起驱动实时风控。新增的 `RISK_MARKET_DATA_RETRY_INTERVAL` 控制后台重试刷新行情订阅的间隔（默认 5 秒），当下游行情服务持续不可用时可放大该值以减轻压力。
- **告警与指标**：订阅建立失败时会写入结构化日志事件 `risk.market_data.subscription_failure`，包含 `stage`、`reason`、`symbol` 等字段，方便监控系统直接检索。风险指标推送的 `risk.metric` 载荷现新增 `service_health.failures` 与 `service_health.retries` 计数，可用于看板持续跟踪行情可用性。
- **风险引擎调优**：`RISK_TRAILING_COOLDOWN`、`RISK_DEFAULT_REDUCE_FRACTION`、`RISK_VIOLATION_EVENT_LEVEL` 等控制追踪止损冷却、默认减仓比例与告警等级映射。
- **共享配置**：`REDIS_URL` 指向消息总线；脚本同时写入 `IB_*` 字段，便于在需要时复用 IB 客户端（如后续扩展到实时账户拉取）。若 `.env` 没有显式值，将使用 `.env.example` 的 `REDIS_URL=redis://127.0.0.1:6379/0` 与默认 `IB_GATEWAY_HOST=127.0.0.1` 等字段填充，确保示例命令可直接运行。

## 4. 部署建议
- 生成模板后，请根据实际风险指标需求调整 `RISK_PERFORMANCE_METRICS`，仅统计必要的指标可降低 Redis 流量。
- 若生产与测试共用 Redis，可结合 `RISK_ALERTS_CHANNEL` 加前缀（如 `prod.risk.alert`）区分环境。
- 建议将最终 `.env.risk` 纳入部署流程（systemd、Docker Compose、Kubernetes Secret 等），并与主程序共享的 `.env` 一并加载，确保 Redis 与 IB 连接参数一致。
