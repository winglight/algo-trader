# Universal Broker Runner Detailed Design

## Progress

| Phase | Status | Updated At (UTC) | Evidence |
| --- | --- | --- | --- |
| Phase 0 | completed | 2026-06-30T17:22:00Z | Branch `broker_adapter` created; `docs/broker_runner/broker_adapter_detailed_design.md` added. |
| Phase 1 | completed | 2026-06-30T17:22:00Z | Added `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/*`, `src/broker_runner/plugin_loader.py`; `conda run -n py311 python -m compileall -q packages/ati-shared-sdk/src/ati_shared_sdk/common/broker src/broker_runner src/broker_adapters/sim`. |
| Phase 2 | completed | 2026-06-30T17:22:00Z | Added `src/broker_runner/application.py`; TestClient verified `/broker/capabilities` and `/broker/streams/dom`; backend script recognizes `broker_runner status`. |
| Phase 3 | completed | 2026-06-30T17:22:00Z | Added fixed sim instrument universe, OHLCV generation, historical bars/ticks, realtime/tick streams; `pytest tests/broker_runner/test_sim_broker_runner.py -q` passed. |
| Phase 4 | completed | 2026-06-30T17:22:00Z | Added sim account summary, positions, stock/future orders, fills, cancels, executions, compatible `TradeUpdate` sources; focused test passed. |
| Phase 5 | completed | 2026-07-01T01:34:05Z | Added `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/client.py`; preserves remote `BrokerCapabilityError` codes; focused test `pytest tests/broker_runner/test_sim_broker_runner.py -q` passed. |
| Phase 6 | completed | 2026-07-01T01:48:56Z | Account/orders/market_data app factories create `BrokerRunnerClient`; old service env examples/generators no longer emit direct `IB_*`; services no longer directly import `src.ib`; DOM unsupported path returns 409 without placeholder/fake data; app factories import successfully. |
| Phase 7 | completed | 2026-07-01T01:48:56Z | Added optional `src/broker_adapters/ibkr_paper/` plugin and fake delegation tests; `pytest tests/broker_runner -q` passed. |
| Phase 8 | completed | 2026-07-01T01:48:56Z | Added broker runner env generator, compose service, backend script mapping, service docs, adapter docs, specification updates, DOM deprecation docs; `generate_all_envs.sh --output-dir /private/tmp/broker-env-check-2` passed; `docker compose -f docker/docker-compose.yml config --services` includes `broker-runner-service`. |

## 1. Architecture Boundaries

- Development branch: `broker_adapter`.
- New service: `broker_runner`, default port `8115`, service registry name `broker-runner`.
- `broker_runner` responsibilities:
  - Load exactly one broker adapter.
  - Expose a unified REST and Redis pub/sub interface.
  - Manage adapter lifecycle, stream subscriptions, event forwarding, service registration, and health checks.
- Adapter and runner are decoupled:
  - `broker_runner` defaults to `SimBrokerAdapter`.
  - IBKR/Alpaca/other real broker adapters are optional plugin-style modules.
  - `broker_runner` core must not directly import the IBKR adapter; it loads adapters through an env-configured entrypoint.
- Directory layout:
  - `src/broker_runner/`: service, REST API, settings, stream manager, plugin loader.
  - `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/`: shared DTOs, errors, adapter protocol, compatible client.
  - `src/broker_adapters/sim/`: default built-in Sim adapter.
  - `src/broker_adapters/ibkr_paper/`: optional IBKR Paper adapter.
- Dependency direction:
  - `account/orders/market_data -> BrokerRunnerClient -> broker_runner -> adapter`.
  - `account`, `orders`, and `market_data` must not create direct `IBAsyncClient` instances after migration.
  - `broker_runner` core must not depend on optional adapter implementation modules.

## 2. V1 Unsupported Capabilities

- Options trading is not supported in V1:
  - Protocol and endpoint extension points remain.
  - `place_option_order` raises `BrokerCapabilityError(code="options_trading_not_supported")`.
- DOM is not supported in V1:
  - `stream_market_depth` raises `BrokerCapabilityError(code="dom_not_supported")`.
  - `BrokerCapabilities.market_data_streams` must not include `dom`.
  - `POST /broker/streams/dom` returns a clear capability error.
  - Existing DOM-based strategy paths are deprecated and incompatible with broker runner V1.
  - No hidden fallback and no simulated DOM data.
- Sim adapter uses a fixed supported instrument universe and rejects arbitrary symbols.
- Sim adapter is not a full backtest engine; it provides repeatable, realistic-enough paper-market behavior for local integration.

## 3. Shared Adapter Interface

Adapter plugins expose:

```python
def create_adapter(settings: Mapping[str, Any]) -> BrokerAdapter:
    ...
```

Default entrypoint:

```text
src.broker_adapters.sim:create_adapter
```

IBKR optional entrypoint:

```text
src.broker_adapters.ibkr_paper:create_adapter
```

The `BrokerAdapter` protocol includes lifecycle methods, account methods, order methods, contract/scanner methods, market-data request methods, and stream methods matching the current `IBAsyncClient` surface. DOM and options methods exist as extension points but return explicit capability errors in V1.

## 4. Broker Runner REST API

Lifecycle:

- `GET /healthz`
- `GET /readyz`
- `GET /broker/manifest`
- `GET /broker/capabilities`
- `GET /broker/connection`
- `POST /broker/connect`
- `POST /broker/disconnect`
- `POST /broker/reconnect`

Account:

- `GET /broker/account/summary?account=...`
- `GET /broker/account/pnl?account=...&model_code=...&timeout=...`
- `GET /broker/account/positions`

Orders:

- `POST /broker/orders/stock`
- `POST /broker/orders/future`
- `POST /broker/orders/option`
- `POST /broker/orders/{order_id}/cancel`
- `GET /broker/orders/open`
- `GET /broker/orders/executions?since=...`
- `GET /broker/orders/completed`

Contracts and scanner:

- `POST /broker/contracts/qualify`
- `POST /broker/contracts/details`
- `GET /broker/scanner/parameters`
- `POST /broker/scanner/data`

Market data:

- `POST /broker/market/snapshot`
- `POST /broker/market/historical-bars`
- `POST /broker/market/historical-ticks`
- `POST /broker/streams/historical-bars`
- `POST /broker/streams/realtime-price`
- `POST /broker/streams/tick-by-tick`
- `POST /broker/streams/dom`
- `DELETE /broker/streams/{stream_id}`

`POST /broker/streams/dom` returns `409` with `code="dom_not_supported"` and a message explaining DOM strategies are deprecated/incompatible with broker runner V1.

## 5. Redis Channels

- `broker_runner.trade_updates`
- `broker_runner.position_snapshots`
- `broker_runner.connection_state`
- `broker_runner.stream.{stream_id}`

Every stream event is wrapped in `BrokerStreamEnvelope`:

```python
BrokerStreamEnvelope(
    stream_id=str,
    stream_type=str,
    sequence=int,
    adapter_id=str,
    event_time=datetime,
    payload=dict[str, Any],
)
```

## 6. IB Compatibility Surface

The compatible client and adapter protocol preserve current service usage of `IBAsyncClient`:

- lifecycle: `start`, `close`, `connect`, `disconnect`, `reconnect`, `ensure_connected`, `connection_state_snapshot`
- events: `set_trade_update_handler`, `set_position_update_handler`, `add_connection_listener`, `remove_connection_listener`, `add_resub_task`
- account: `get_account_summary`, `get_account_pnl`, `get_positions`
- orders: `place_stock_order`, `place_future_order`, `place_option_order`, `cancel_order`, `request_open_orders`, `request_executions`, `request_completed_orders`
- contracts/scanner/market data: `qualify_contract`, `request_contract_details`, `request_option_parameters`, `request_scanner_parameters`, `request_scanner_data`, `request_market_snapshot`, `request_option_snapshot`, `request_option_greeks`, `get_historical_data`, `get_historical_ticks`, `stream_historical_bars`, `stream_real_time_price`, `stream_tick_by_tick_data`
- DOM: `stream_market_depth` exists but returns `dom_not_supported`

The following event-source strings must remain compatible where applicable:

- `trade.placeOrder`
- `trade.orderStatusEvent`
- `orderStatusEvent`
- `errorEvent`
- `execDetailsEvent`
- `commissionReportEvent`
- `positionEvent`
- `poll.open_orders`
- `poll.executions`
- `poll.completed_orders`

## 7. Sim Adapter Market Generation

Supported stocks:

- `AAPL`, `MSFT`, `NVDA`, `AMZN`, `META`, `GOOGL`, `TSLA`, `AMD`, `JPM`, `SPY`

Supported index futures:

- `ES`, `MES`, `NQ`, `MNQ`, `YM`, `MYM`, `RTY`, `M2K`

Each instrument has:

- `asset_class`
- `exchange`
- `currency`
- `tick_size`
- `point_value`
- `base_price`
- `daily_volatility`
- `regular_session`
- `gap_probability`
- `gap_sigma_multiplier`
- `spread_bps_range`
- `volume_range`

OHLCV generation rules:

- UTC timestamps; session calculations use `America/New_York`.
- Native generated resolution is `1m`; `5m`, `15m`, `1h`, and `1d` are aggregated inside the adapter.
- OHLC invariant: `low <= min(open, close) <= max(open, close) <= high`.
- Open gaps:
  - `open_t = prev_close * exp(gap_return)`
  - stocks default gap probability `0.18`
  - futures default gap probability `0.08`
- Intraday return model:
  - geometric Brownian motion plus mean-reversion noise
  - U-shaped intraday volatility multiplier
- Wick model:
  - lognormal wick noise
  - randomized upper/lower wick allocation
- Volume:
  - U-shaped profile
  - lognormal noise
  - open/close/gap volume boost
- Spread:
  - mid-derived bid/ask spread
  - spread widens during volatility and lower-liquidity periods

Sim market methods:

- `get_historical_data`
- `get_historical_ticks`
- `stream_historical_bars`
- `stream_real_time_price`
- `stream_tick_by_tick_data`
- `request_market_snapshot`
- `stream_market_depth`: explicit `dom_not_supported`

## 8. Sim Adapter Trading

Supported:

- stocks and index futures
- `MKT`, `LMT`, `STP`, `STP LMT`
- `DAY`, `GTC`

Unsupported:

- options
- DOM
- fractional futures
- bracket/native algo orders
- real exchange routing

Lifecycle:

- `PendingSubmit`
- `Submitted`
- `Filled`
- `Cancelled`
- `Rejected`

Fill rules:

- market order fills at `last +/- slippage`
- buy limit fills when `last <= limit_price`
- sell limit fills when `last >= limit_price`
- buy stop triggers when `last >= stop_price`
- sell stop triggers when `last <= stop_price`
- stop-limit triggers first, then applies limit rules

Events:

- submit snapshot: `trade.placeOrder`
- status: `orderStatusEvent`
- fill: `execDetailsEvent`
- commission/PnL: `commissionReportEvent`
- position change: `positionEvent`

## 9. Existing Service Migration

### Account

Files:

- `src/account/application.py`
- `src/account/resources.py`
- `src/account/service.py`
- `src/account/config.py`
- `config/account_service.env.example`
- env generator
- related tests

Replace direct IB factory/config with broker runner discovery. Preserve current method usage for account summary, positions, PnL, and position-push handlers.

### Orders

Files:

- `src/orders/application.py`
- `src/orders/resources.py`
- `src/orders/service.py`
- `src/orders/config.py`
- `config/orders_service.env.example`
- `docker/docker-compose.yml`
- related tests

Replace direct IB factory/config with broker runner discovery. Preserve order submission/cancel/sync behavior and `TradeUpdate` matching semantics.

### Market Data

Files:

- `src/market_data/application.py`
- `src/market_data/resources.py`
- `src/market_data/service.py`
- `src/market_data/routes/market.py`
- `src/market_data/config.py`
- `config/market_data_service.env.example`
- `docker/docker-compose.yml`
- related tests

Replace direct IB factory/config with broker runner discovery. Preserve non-DOM historical, snapshot, real-time, and tick streams. DOM subscription paths must return clear deprecated/incompatible errors and must not enter retry loops.

## 10. Phased Development Plan

### Phase 0: Branch and Design Document

Tasks:

- Create/switch to `broker_adapter`.
- Write this document.
- Keep this progress table updated.

Validation:

- `git branch --show-current`
- `test -f docs/broker_runner/broker_adapter_detailed_design.md`

### Phase 1: Shared Broker Types and Plugin Loader

Tasks:

- Add `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/`.
- Add DTOs, errors, adapter protocol, serialization.
- Add `src/broker_runner/plugin_loader.py`.
- Standardize DOM/options capability errors.

Validation:

- DTO round-trip tests.
- Plugin loader loads sim adapter.
- DOM/options unsupported operations raise correct errors.

### Phase 2: Broker Runner Service Skeleton

Tasks:

- Add `src/broker_runner/application.py`.
- Add settings/resources/routes/stream manager.
- Implement health/ready/manifest/capabilities/connection.
- Register service discovery.
- Add backend script service mapping.

Validation:

- `./scripts/run/backend.sh broker_runner`
- `GET http://127.0.0.1:8115/healthz`
- `GET http://127.0.0.1:8115/readyz`
- `GET http://127.0.0.1:8115/broker/capabilities`
- `POST /broker/streams/dom` returns `dom_not_supported`

### Phase 3: Sim Market Data

Tasks:

- Fixed instrument universe.
- 1m OHLCV generation and timeframe aggregation.
- Snapshot, historical bars, historical ticks.
- Real-time price, tick-by-tick, bar stream.
- No DOM generation.

Validation:

- OHLC invariant tests.
- Volume profile tests.
- Gap ratio tests.
- Unsupported symbol tests.
- DOM unsupported tests.
- Stream close tests.

### Phase 4: Sim Trading, Account, Events

Tasks:

- Account summary, positions, PnL.
- Stock/future order submit/cancel/open/completed/executions.
- Lifecycle and position events.

Validation:

- Market order fills and updates cash/position.
- Limit/stop/stop-limit fill conditions.
- Cancel open order.
- Filled cancel fails.
- `TradeUpdate.message.source` compatibility.

### Phase 5: BrokerRunnerClient

Tasks:

- Add compatible client in `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/client.py`.
- Implement REST request methods.
- Implement Redis event handlers.
- Implement stream iterators with `req_id` and `aclose`.
- DOM returns explicit capability error.

Validation:

- Fake broker runner REST tests.
- Pub/sub handler tests.
- Stream iterator tests.
- DOM no-retry capability error test.

### Phase 6: Migrate Account, Orders, Market Data

Tasks:

- Switch services to broker client factory.
- Remove direct IB env from the three services.
- Mark DOM subscription/strategy paths deprecated/incompatible.
- Update tests.

Validation:

- Focused account/orders/market_data tests.
- DOM subscription returns deprecated/incompatible without retry.
- Manual sim smoke tests.

### Phase 7: IBKR Paper Adapter Plugin

Tasks:

- Add `src/broker_adapters/ibkr_paper/`.
- Wrap current `IBAsyncClient`.
- Move IB env to broker runner.
- Preserve event conversion.
- DOM returns `dom_not_supported`.

Validation:

- Fake `IBAsyncClient` delegation tests.
- Event forwarding tests.
- Historical/ticker stream delegation tests.
- Adapter entrypoint switch manifest test.

### Phase 8: Docker, Env, Docs, E2E

Tasks:

- Add `docker/Dockerfile.broker_runner`.
- Update docker compose.
- Update env examples/generators.
- Update `docs/specification.md`.
- Update `docs/broker_runner/broker_adapter_plan.md`.

Validation:

- Docker compose starts broker runner.
- `services:registry` contains `broker-runner`.
- Services discover broker runner.
- Sim E2E account/order/market-data flow.
- DOM E2E returns deprecated/incompatible without fake data.
