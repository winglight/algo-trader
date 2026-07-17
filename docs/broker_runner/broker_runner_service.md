# Broker Runner Service

Broker Runner 是交易接入统一服务。Account、Orders、Market Data 不再直接创建 IB 客户端，而是通过 `BrokerRunnerClient` 访问本服务。

## 运行方式

- 服务入口：`src.broker_runner.application:create_app`
- 默认端口：`8115`
- 服务发现注册名：`broker-runner`
- 后端脚本启动：`./scripts/run/backend.sh broker_runner`
- Docker Compose 服务名：`broker-runner-service`
- Docker 容器名：`algo-trader-broker-runner`

本地脚本启动会自动生成 `config/broker_runner_service.env`。也可以手动生成：

```bash
conda run -n py311 python scripts/env/generate_broker_runner_env.py --overwrite
```

## Adapter 配置

默认 adapter 是 Sim：

```env
BROKER_RUNNER_ADAPTER_ENTRYPOINT="src.broker_adapters.sim:create_adapter"
```

Phase 2 增加可选的 Adapter Profile Registry。默认保持关闭，旧安装行为不变：

```env
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false
```

经人工审核后启用时，必须显式配置：

```env
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true
BROKER_RUNNER_ENABLED_ADAPTERS="sim,ibkr_paper"
BROKER_RUNNER_DEFAULT_ADAPTER_ID="sim"
BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY="broker_runner:active_adapter_id"
```

Runner 启动时只读取 active selection：Redis key 不存在才使用 default，本阶段不写 key；key 存在但目标无效、未启用、配置错误或 Redis 不可达时启动失败，不回退到 Sim。`GET /broker/profiles` 返回脱敏 profile 状态，不返回 entrypoint、secret 或配置值。Phase 2 不提供切换 API。

切换到 IBKR Paper 插件：

```env
BROKER_RUNNER_ADAPTER_ENTRYPOINT="src.broker_adapters.ibkr_paper:create_adapter"
BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway
BROKER_RUNNER_IB_GATEWAY_PORT=4004
BROKER_RUNNER_IB_CLIENT_ID=40
BROKER_RUNNER_IB_ACCOUNT=""
```

`broker_runner` 核心不直接 import IBKR adapter。只有当 entrypoint 指向 `src.broker_adapters.ibkr_paper:create_adapter` 时，插件内部才加载 `src.ib`。

### IB Paper / Live 切换

使用维护脚本切换 broker runner 连接端口：

```bash
./scripts/maintenance/switch_ib_account_mode.sh paper
./scripts/maintenance/switch_ib_account_mode.sh live
```

该脚本只更新 `config/broker_runner_service.env` 中的 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`、`BROKER_RUNNER_IB_GATEWAY_HOST`、`BROKER_RUNNER_IB_GATEWAY_PORT`、`BROKER_RUNNER_IB_CLIENT_ID`、`BROKER_RUNNER_IB_ACCOUNT`。它不再修改 Account、Orders、Market Data 的 env，也不再运行全量 env generator。

默认只重启 `broker-runner-service` 和 `market-data-service`，用于让进程内 adapter 状态、连接状态和本地内存缓存失效。脚本默认不会清理磁盘行情缓存，也不会清理 Redis 缓存。

如果人工确认需要清理 market_data 的 Redis 历史缓存，可以显式使用：

```bash
./scripts/maintenance/switch_ib_account_mode.sh paper --clear-redis-cache
```

该选项只删除 market_data 自有的 Redis 历史缓存键，例如 `market:history_cache:*`；不会删除 `data/market-data` 磁盘缓存、服务发现注册表、broker runner 事件流或订单相关数据。

默认端口：

- `paper`: `BROKER_RUNNER_IB_GATEWAY_PORT=4004`
- `live`: `BROKER_RUNNER_IB_GATEWAY_PORT=4003`

Sim adapter 生成的数据不得写入磁盘行情缓存；market_data 在检测到 broker manifest 为 `adapter_id=sim` 或 `environment=SIMULATED` 时会跳过 Parquet/history-cache 磁盘写入，因此切换脚本不需要、也不应该默认删除已有磁盘行情缓存。

Sim adapter 也不得写入正式订单库；orders 服务在提交订单前检测到 broker manifest 为 Sim 时会拒绝提交，避免模拟订单污染正式订单表。切换到 IB adapter 后订单按正常 live/paper 流程持久化。

## 下游服务配置

Account、Orders、Market Data 的 env 只保留 Broker Runner 访问配置：

```env
ACCOUNT_AUTO_CONFIGURE_BROKER_RUNNER=1
ACCOUNT_BROKER_RUNNER_URL="http://broker-runner-service:8115"

ORDERS_AUTO_CONFIGURE_BROKER_RUNNER=1
ORDERS_BROKER_RUNNER_URL="http://broker-runner-service:8115"

MARKET_DATA_BROKER_RUNNER_URL="http://broker-runner-service:8115"
MARKET_DATA_BROKER_RUNNER_REQUEST_TIMEOUT_SECONDS=20.0
MARKET_DATA_BROKER_RUNNER_MARKET_DATA_TIMEOUT_SECONDS=330.0
BROKER_RUNNER_EVENT_CHANNEL_PREFIX="broker_runner"
```

这些服务不再配置 `IB_GATEWAY_*`、`IB_CLIENT_ID`、`IB_MARKET_DATA_*`。真实 broker 连接参数只属于 Broker Runner。

使用 IBKR adapter 时，IB historical data / keep-up-to-date 订阅创建可能需要几十秒甚至更久。Market Data 到 Broker Runner 的普通 REST 超时仍应保持较短，但 historical bars/ticks 和远端 stream 创建必须使用 `MARKET_DATA_BROKER_RUNNER_MARKET_DATA_TIMEOUT_SECONDS`，并且该值应大于 `BROKER_RUNNER_IB_HISTORICAL_TIMEOUT`，建议至少多 30 秒。否则会出现 Broker Runner 仍在等待 IB 响应，但 Market Data 侧 HTTP 客户端已 20 秒超时并重建订阅的情况。

在 IB Gateway/TWS 中只看到一个 API client 连接是预期行为：只有 Broker Runner 连接 IB，Account、Orders、Market Data 都通过 Broker Runner 调用。若同时看到多个来自这些服务的 IB clientId，说明仍有服务绕过了 Broker Runner。

## REST 接口

核心接口：

- `GET /healthz`
- `GET /readyz`
- `GET /broker/manifest`
- `GET /broker/capabilities`
- `GET /broker/connection`
- `POST /broker/connect`
- `POST /broker/disconnect`
- `POST /broker/reconnect`
- `GET /broker/account/summary`
- `GET /broker/account/pnl`
- `GET /broker/account/positions`
- `POST /broker/orders/stock`
- `POST /broker/orders/future`
- `POST /broker/orders/option`
- `POST /broker/orders/{order_id}/cancel`
- `GET /broker/orders/open`
- `GET /broker/orders/executions`
- `GET /broker/orders/completed`
- `POST /broker/market/snapshot`
- `POST /broker/market/historical-bars`
- `POST /broker/market/historical-ticks`
- `POST /broker/streams/historical-bars`
- `POST /broker/streams/realtime-price`
- `POST /broker/streams/tick-by-tick`
- `POST /broker/streams/dom`
- `DELETE /broker/streams/{stream_id}`

## Redis 事件

默认 channel prefix 是 `broker_runner`：

- `broker_runner.trade_updates`
- `broker_runner.position_snapshots`
- `broker_runner.connection_state`
- `broker_runner.stream.{stream_id}`

## V1 不支持能力

- Options trading：返回 `options_trading_not_supported`
- DOM：返回 `dom_not_supported`

DOM 策略在 broker runner v1 下是 deprecated / incompatible。Market Data 不能生成模拟 DOM，也不能写入 DOM placeholder 或后台重试。

## 验证

```bash
./scripts/run/backend.sh broker_runner
curl -sS http://127.0.0.1:8115/healthz
curl -sS http://127.0.0.1:8115/readyz
curl -sS http://127.0.0.1:8115/broker/capabilities
curl -sS -X POST http://127.0.0.1:8115/broker/streams/dom \
  -H 'content-type: application/json' \
  -d '{"contract":{"symbol":"AAPL"}}'
```

最后一个请求应返回 `409` 和 `code=dom_not_supported`。

## 受控切换与 Phase 8 验收

主 API 是 active selection 的唯一 writer，公开 control plane 为：

- `GET /runtime/broker-adapters`；
- `POST /runtime/broker-adapters/{adapter_id}/validate`；
- `POST /runtime/broker-adapters/{adapter_id}/activate`；
- `GET /runtime/broker-adapter-switches/{operation_id}`；
- `POST /runtime/broker-adapter-switches/{operation_id}/recover`。

这些接口在 OpenAPI 中提供明确响应 schema。运行中的重启只通过 service-watchdog；失败恢复不得直接改
Redis selection/gate。Phase 8 的真实订单与切换使用
`docs/broker_runner/phase-8-deployment-runbook.md`，默认不授权 Live、IBKR 下单或 position override。
