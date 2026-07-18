# Broker Adapter Development Guide

Adapter 是 Broker Runner 的可插拔 broker 实现。Runner 只依赖 `ati_shared_sdk.common.broker.adapter.BrokerAdapter` 协议，不依赖具体 broker SDK。

## 目录约定

- 通用协议和 DTO：`packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/`
- Runner 服务：`src/broker_runner/`
- 内置 Sim adapter：`src/broker_adapters/sim/`
- 可选 IBKR Paper adapter：`src/broker_adapters/ibkr_paper/`
- 新 adapter 建议目录：`src/broker_adapters/<adapter_id>/`

## Entry Point

每个 adapter 模块必须暴露：

```python
def create_adapter(settings: Mapping[str, Any]) -> BrokerAdapter:
    ...
```

配置示例：

```env
BROKER_RUNNER_ADAPTER_ENTRYPOINT="src.broker_adapters.sim:create_adapter"
```

Phase 2 起，外部 package 必须注册标准 Python entry point，不允许由 API/UI 提交任意 `module:function`：

```toml
[project.entry-points."algo_trader.broker_adapters"]
example_paper = "algo_trader_adapter_example:create_adapter"
```

entry point name、profile ID、manifest `adapter_id` 和订单/事件 `adapter_id` 必须完全一致。插件只有同时位于 `BROKER_RUNNER_ENABLED_ADAPTERS` 且通过 SDK/manifest/config 校验时才能成为启动目标。Phase 2 仍只在进程启动时选择一个 active profile，不支持进程内热替换或切换 API。

Runner 通过 `src.broker_runner.plugin_loader.load_adapter()` 动态加载 entrypoint。核心服务不得直接 import 可选 broker adapter。

## 必须实现的接口

接口定义在 `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/adapter.py`：

- lifecycle：`start`、`close`、`connect`、`disconnect`、`reconnect`、`ensure_connected`
- metadata：`manifest`、`capabilities`、`connection_state_snapshot`
- events：`set_trade_update_handler`、`set_position_update_handler`、`add_connection_listener`、`remove_connection_listener`、`add_resub_task`
- account：`get_account_summary`、`get_account_pnl`、`get_positions`
- orders：`place_stock_order`、`place_future_order`、`place_option_order`、`cancel_order`、`request_open_orders`、`request_executions`、`request_completed_orders`
- contracts/scanner：`qualify_contract`、`request_contract_details`、`request_option_parameters`、`request_scanner_parameters`、`request_scanner_data`
- market data：`request_market_snapshot`、`request_option_snapshot`、`request_option_greeks`、`get_historical_data`、`get_historical_ticks`
- streams：`stream_historical_bars`、`stream_real_time_price`、`stream_tick_by_tick_data`、`stream_market_depth`

V1 要求：

- `place_option_order`、`request_option_*` 返回 `BrokerCapabilityError(code="options_trading_not_supported")`
- `stream_market_depth` 返回 `BrokerCapabilityError(code="dom_not_supported")`
- `capabilities().market_data_streams` 不包含 `dom`
- `capabilities().supports_options` 为 `False`

## DTO 约定

跨服务传输使用 `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/dto.py`：

- `AccountSummaryItem`
- `PositionItem`
- `StockOrderRequest`
- `FutureOrderRequest`
- `OptionOrderRequest`
- `OrderResult`
- `HistoricalBar`
- `HistoricalTickBidAsk`
- `HistoricalTickLast`
- `DOMLevel`
- `DOMSnapshot`
- `RealTimePrice`
- `TickByTickBidAsk`
- `TickByTickLast`
- `TickByTickMidPoint`

所有时间输出必须有 UTC 语义。内部涉及交易 session 的计算使用 `America/New_York`。

## 事件兼容

Adapter 需要通过 handler 发布兼容的 `TradeUpdate` 和 position snapshot：

- 下单后立即事件：`message["source"] == "trade.placeOrder"`
- 订单状态：`message["source"] == "orderStatusEvent"`
- 拒单：保留当前 IB error code `201` 的 message 结构
- 成交：`message["source"] == "execDetailsEvent"`
- 佣金：`message["source"] == "commissionReportEvent"`
- 持仓：通过 position update handler 发布 `list[PositionItem]`

`TradeUpdate.message["source"]` 字符串不能随意改名，否则 Orders 匹配逻辑会失效。

## Sim Adapter

Sim adapter 固定资产池：

- Stocks：`AAPL`、`MSFT`、`NVDA`、`AMZN`、`META`、`GOOGL`、`TSLA`、`AMD`、`JPM`、`SPY`
- Index futures：`ES`、`MES`、`NQ`、`MNQ`、`YM`、`MYM`、`RTY`、`M2K`

行情生成：

- 原生生成 `1m`
- `5m/15m/1h/1d` 在 adapter 内聚合
- OHLC 必须合法，volume 必须非负，并带 U-shaped intraday profile
- 允许 gap，但比例由资产类型配置控制
- 不支持任意 symbol
- 不支持 DOM，不生成模拟 DOM

交易支持：

- Stocks 和 index futures
- `MKT`、`LMT`、`STP`、`STP LMT`
- `DAY`、`GTC`

## IBKR Paper Adapter

IBKR Paper adapter 是可选插件：

```env
BROKER_RUNNER_ADAPTER_ENTRYPOINT="src.broker_adapters.ibkr_paper:create_adapter"
```

IBKR 配置只允许出现在 Broker Runner env：

```env
BROKER_RUNNER_IB_GATEWAY_HOST=ib-gateway
BROKER_RUNNER_IB_GATEWAY_PORT=4004
BROKER_RUNNER_IB_CLIENT_ID=40
BROKER_RUNNER_IB_ACCOUNT=""
```

Account、Orders、Market Data 不得配置或读取 `IB_GATEWAY_*` 作为 broker 连接参数。

## 测试要求

新增 adapter 至少覆盖：

- `manifest()` 和 `capabilities()`
- lifecycle start/close/connect/disconnect/reconnect
- account/order/market-data 方法 delegation
- trade/position/connection handler 注册
- options 返回 `options_trading_not_supported`
- DOM 返回 `dom_not_supported`，且不调用底层 broker SDK

运行：

```bash
conda run -n py311 pytest tests/broker_runner -q
```
