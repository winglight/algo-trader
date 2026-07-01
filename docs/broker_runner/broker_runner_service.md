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

切换到 IBKR Paper 插件：

```env
BROKER_RUNNER_ADAPTER_ENTRYPOINT="src.broker_adapters.ibkr_paper:create_adapter"
BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway
BROKER_RUNNER_IB_GATEWAY_PORT=4002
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

该脚本只更新 `config/broker_runner_service.env` 中的 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`、`BROKER_RUNNER_IB_GATEWAY_HOST`、`BROKER_RUNNER_IB_GATEWAY_PORT`、`BROKER_RUNNER_IB_CLIENT_ID`、`BROKER_RUNNER_IB_ACCOUNT`，然后只重启 `broker-runner-service`。它不再修改 Account、Orders、Market Data 的 env，也不再运行全量 env generator。

默认端口：

- `paper`: `BROKER_RUNNER_IB_GATEWAY_PORT=4002`
- `live`: `BROKER_RUNNER_IB_GATEWAY_PORT=4001`

## 下游服务配置

Account、Orders、Market Data 的 env 只保留 Broker Runner 访问配置：

```env
ACCOUNT_AUTO_CONFIGURE_BROKER_RUNNER=1
ACCOUNT_BROKER_RUNNER_URL="http://broker-runner-service:8115"

ORDERS_AUTO_CONFIGURE_BROKER_RUNNER=1
ORDERS_BROKER_RUNNER_URL="http://broker-runner-service:8115"

MARKET_DATA_BROKER_RUNNER_URL="http://broker-runner-service:8115"
BROKER_RUNNER_EVENT_CHANNEL_PREFIX="broker_runner"
```

这些服务不再配置 `IB_GATEWAY_*`、`IB_CLIENT_ID`、`IB_MARKET_DATA_*`。真实 broker 连接参数只属于 Broker Runner。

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
