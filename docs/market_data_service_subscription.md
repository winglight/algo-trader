# Market Data 服务订阅与数据处理实现说明

## 1. 目标
- 将 Demo 中的 DOM/行情处理逻辑服务化，提供统一的订阅生命周期管理。
- 支持多品种细粒度配置（深度行数、推送频道、节流参数），并与 Redis 推送规范对齐。
- 提供可复用的异步接口，后续可在独立服务或主程序中集成。

## 2. 核心组件
### 2.1 `MarketDataService`
- 位于 `src/market_data/service.py`，负责：
  - 基于 `MarketDataSubscription` 创建或更新订阅，封装 DOM 与实时价格流的异步任务。
  - 统一 Redis 发布渠道，支持频道前缀、DOM 与 Ticker 分离的推送通道。
  - 提供最新快照缓存 (`get_latest_dom` / `get_latest_price`) 便于 REST 查询或健康检查。
  - 内建节流与自动重连控制，防止高频事件淹没消息通道。
- 与 `IBAsyncClient` 解耦，通过 `ib_client_factory`/`contract_resolver` 参数完成依赖注入，便于测试。

### 2.2 `MarketDataSubscription`
- 位于 `src/market_data/config.py`，描述单个标的的订阅需求：
  - 支持设置深度行数、是否启用 DOM/Ticker、频道名称、节流与重启策略。
  - `metadata` 字段允许在推送中附带额外上下文（如交易所、策略标签）。
  - `subscription_id` 依据 `symbol/sec_type/exchange/currency` 自动生成，确保多品种唯一性。

### 2.3 Redis 推送结构
- DOM 推送包含：`bids`/`asks` 级别列表、最佳价、价差、累计量、时间戳、元数据等字段。
- Ticker 推送包含：买/卖价、最新价、最新成交量、收盘价、价差与中间价等字段。
- 均附带 `subscription_id`，便于前端或下游服务进行订阅匹配。

## 3. 配置与环境变量
- `MarketDataServiceSettings` 提供默认通道名、节流参数、重启策略等基础配置。
- 支持以下环境变量（位于 `load_market_data_settings`）：
  - `MARKET_DATA_REDIS_DOM_CHANNEL`
  - `MARKET_DATA_REDIS_TICKER_CHANNEL`
  - `MARKET_DATA_REDIS_CHANNEL_PREFIX`
  - `MARKET_DATA_DEFAULT_DEPTH_ROWS`
  - `MARKET_DATA_DOM_THROTTLE_SECONDS`
  - `MARKET_DATA_PRICE_THROTTLE_SECONDS`
  - `MARKET_DATA_AUTO_RESTART`
  - `MARKET_DATA_RESTART_DELAY_SECONDS`

## 4. 测试
- `tests/market_data/test_service.py` 使用伪 IB 客户端与发布器覆盖：
  - DOM 与 Ticker 并行订阅的推送正确性。
  - 节流参数对高频快照的影响及最新快照缓存。
- 通过 `pytest`+`anyio` 异步测试框架执行，保障后续扩展时的行为稳定。

## 5. 后续工作
- 与 Redis Pub/Sub 实例对接，验证在真实环境下的吞吐表现。
- 扩展 `contract_resolver`，统一从合约工厂或合约缓存获取 IB 合约实例。
- 集成本地缓存（参考 Demo 中的 `DomCacheManager`）与指标计算 pipeline，完善数据持久化与补数能力。
