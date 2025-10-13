# Market Data 服务订阅与数据处理实现说明

## 1. 目标
- 将 Demo 中的 DOM/行情处理逻辑服务化，提供统一的订阅生命周期管理。
- 支持多品种细粒度配置（深度行数、推送频道、节流参数），并与 Redis 推送规范对齐。
- 提供可复用的异步接口，后续可在独立服务或主程序中集成。

## 2. 核心组件
### 2.1 `MarketDataService`
- 位于 `src/market_data/service.py`，负责：
  - 基于 `MarketDataSubscription` 创建或更新订阅，封装 K 线、DOM 与实时价格流的异步任务。
  - 统一 Redis 发布渠道，支持频道前缀、K 线/DOM/Ticker 分离的推送通道，同时将最新快照缓存到内存 (`get_latest_bar` / `get_latest_dom` / `get_latest_price`) 以便 REST 查询或健康检查。
  - 在订阅启动阶段先拉取历史 K 线/DOM 快照，触发一次性落盘与首批 Redis 推送，再开启持续监听。
  - 内建节流与自动重连控制，防止高频事件淹没消息通道，并在订阅被动停止时自动按照策略重试。
- 与 `IBAsyncClient` 解耦，通过 `ib_client_factory`/`contract_resolver` 参数完成依赖注入，便于测试；同时通过注入的 `ParquetPersistenceWorker` 将流式数据写入本地目录。

### 2.2 `MarketDataSubscription`
- 位于 `src/market_data/config.py`，描述单个标的的订阅需求：
  - 支持设置深度行数、是否启用 DOM/Ticker、频道名称、节流与重启策略。
  - `metadata` 字段允许在推送中附带额外上下文（如交易所、策略标签）。
  - `subscription_id` 依据 `symbol/sec_type/exchange/currency` 自动生成，确保多品种唯一性。

### 2.3 Redis 推送结构
- DOM 推送包含：`bids`/`asks` 级别列表、最佳价、价差、累计量、交易所元数据、时间戳、元数据等字段，并带上由 `IB.reqMktDepthExchanges()` 获取的交易所附加信息。
- Ticker 推送包含：买/卖价及对应委托量、最新价、最新成交量、收盘价、当日开高低、总成交量、价差与中间价等字段；所有字段均来自 `pendingTickersEvent` 聚合后的最新值，保持与实时订阅一致。
- K 线推送包含：`open/high/low/close/volume/count/wap` 等字段，并附加订阅的 `timeframe` 和来自历史批次的首个时间戳。
- 三类推送均附带 `subscription_id` 与订阅元数据，便于前端或下游服务进行匹配与持久化。

### 2.4 `ParquetPersistenceWorker`
- 位于 `src/market_data/persistence.py`，在服务启动时作为后台任务运行：
  - `enqueue_bars()`/`enqueue_dom()` 接收实时或历史批次的数据，并根据 `symbol/timeframe/date`（K 线）或 `symbol/date`（DOM）进行分区写入，目录默认为 `data/market-data/{bars,dom}`。
  - 内部使用可配置的批量大小与 flush 周期（默认 200 条、5 秒）聚合写入，避免在订阅协程内阻塞。
  - 写入失败时记录日志并自动跳过当前批次，确保订阅推送不会被中断；服务关闭时会 flush 并关闭底层 Parquet Writer。

### 2.5 配置注入
- `MarketDataServiceSettings.persistence` 控制是否启用落盘、目录位置、批量/队列大小等参数，可通过环境变量 `MARKET_DATA_PERSISTENCE_*` 配置。
- 在 FastAPI 生命周期（`src/market_data/resources.py`）中实例化 `ParquetPersistenceWorker` 并传入 `MarketDataService`，服务关闭时自动调用 `shutdown()` 确保数据 flush 完成。

## 3. 配置与环境变量
- `MarketDataServiceSettings` 提供默认通道名、节流参数、重启策略与落盘配置等基础项。
- 支持以下环境变量（位于 `load_market_data_settings`）：
  - `MARKET_DATA_REDIS_DOM_CHANNEL`
  - `MARKET_DATA_REDIS_TICKER_CHANNEL`
  - `MARKET_DATA_REDIS_BAR_CHANNEL`
  - `MARKET_DATA_REDIS_CHANNEL_PREFIX`
  - `MARKET_DATA_DEFAULT_DEPTH_ROWS`
  - `MARKET_DATA_DOM_THROTTLE_SECONDS`
  - `MARKET_DATA_PRICE_THROTTLE_SECONDS`
  - `MARKET_DATA_BAR_THROTTLE_SECONDS`
  - `MARKET_DATA_AUTO_RESTART`
  - `MARKET_DATA_RESTART_DELAY_SECONDS`
  - `MARKET_DATA_DEFAULT_BAR_SIZE`
  - `MARKET_DATA_DEFAULT_BAR_DURATION`
  - `MARKET_DATA_DEFAULT_BAR_WHAT_TO_SHOW`
  - `MARKET_DATA_DEFAULT_BAR_USE_RTH`
  - `MARKET_DATA_PERSISTENCE_ENABLED`
  - `MARKET_DATA_PERSISTENCE_BASE_PATH`
  - `MARKET_DATA_PERSISTENCE_BARS_SUBDIR`
  - `MARKET_DATA_PERSISTENCE_DOM_SUBDIR`
  - `MARKET_DATA_PERSISTENCE_FLUSH_INTERVAL_SECONDS`
  - `MARKET_DATA_PERSISTENCE_MAX_BATCH_SIZE`
  - `MARKET_DATA_PERSISTENCE_MAX_QUEUE_SIZE`

## 4. 测试
- `tests/market_data/test_service.py` 使用伪 IB 客户端与发布器覆盖：
  - DOM、Ticker、K 线三类订阅的推送正确性。
  - 节流参数对高频快照的影响及最新快照缓存。
- `tests/market_data/test_service_persistence.py`、`tests/market_data/test_persistence_worker.py` 验证 `ParquetPersistenceWorker` 的落盘路径、批量写入与服务关闭 flush 行为。
- 通过 `pytest`+`anyio` 异步测试框架执行，保障后续扩展时的行为稳定。

## 5. 后续工作
- 与 Redis Pub/Sub 实例对接，验证在真实环境下的吞吐表现。
- 扩展 `contract_resolver`，统一从合约工厂或合约缓存获取 IB 合约实例。
- 集成本地缓存（参考 Demo 中的 `DomCacheManager`）与指标计算 pipeline，完善数据持久化与补数能力。
