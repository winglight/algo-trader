# Market Data 服务主程序聚合与推送对接说明

## 1. 目标
- 在主程序中透出 Market Data 独立服务的历史查询能力，统一 `/api/market/*` 接口入口。
- 复用现有订阅通道，注册 `market.ticker`、`market.dom`、`market.depth` 等频道并与 WebSocket 网关打通。
- 在主程序 OpenAPI 聚合页展示 Market Data 服务文档，方便研发与前端团队联调。

## 2. 聚合客户端
- `server.market_data.MarketDataServiceClient` 基于 `httpx.AsyncClient` 封装：
  - `fetch_historical()`：代理 `/market/historical`，支持 `symbol/timeframe/start/end` 参数，返回 `MarketDataRangeResponse`。
  - `fetch_kline()`：代理 `/market/kline`，封装聚合区间、时长与可选 `end`。
  - `fetch_availability()`：代理 `/market/availability`，可通过 `refresh` 强制索引刷新，并在缺失数据时返回建议回补区间，结构详见《[接口设计说明](./market_data_service_availability.md)》。
  - `start_subscription()`/`stop_subscription()`/`list_subscriptions()`：代理 `/market/subscription/*` 控制订阅生命周期，统一返回新的 `snapshots` 块、简化的 `symbol_state` 以及订阅者列表。
  - `fetch_latest_bar()`/`fetch_latest_ticker()`/`fetch_latest_dom()`/`fetch_latest_price()`：代理实时快照接口，配合订阅响应中缓存的 `symbol_state` 与 `snapshots` 元数据提供最新视图。
- `snapshots` 块按流类型（`ticker`/`dom`/`bars`/`historical`）聚合最新响应，字段统一包含 `stream`、`status`、`payload`、`features` 等描述；历史段落下发时会落在 `snapshots.historical.bars` 数组中。`symbol_state` 将交易所、货币、`local_symbol` 与新的 `simplified` 字段收敛在同一对象中，避免多处重复解析。订阅列表中的 `subscribers` 数组使用统一的 `stream`/`owner_id`/`source`/`reference_count` schema，协调器和主程序都依赖该结构进行面板渲染与权限判断。
- 对下游响应统一做 JSON 校验并转换为 Pydantic 模型，异常时抛出 `MarketDataServiceResponseError`/`MarketDataServiceUnavailable`，便于路由层处理。

## 3. 主程序路由
- 新增 `src/server/routes/market.py`，挂载 `/api/market` 前缀，要求登录态：
  - `GET /api/market/historical` → `MarketDataRangeResponse`
  - `GET /api/market/kline` → `MarketDataKlineResponse`
  - `GET /api/market/availability` → `MarketDataAvailability`
  - `POST /api/market/subscription/start` → `MarketDataSubscriptionResponse`
  - `POST /api/market/subscription/stop` → `MarketDataSubscriptionStopResponse`
  - `GET /api/market/subscription` → `list[MarketDataSubscriptionConfig]`（`subscribers` 字段为扁平化的订阅者数组，包含 `stream`、`owner_id`、`source`、`reference_count`、`metadata` 等信息，服务端会自动聚合每个流的订阅者）
  - `GET /api/market/subscription/active` → 聚合协调器与下游服务的订阅概览（保留 `streams` 汇总以兼容旧面板）
  - `GET /api/market/bar/latest` → `MarketLatestBarResponse`
  - `GET /api/market/ticker/latest` → `MarketLatestTickerResponse`
  - `GET /api/market/dom/latest` → `MarketLatestDOMResponse`
  - `GET /api/market/price` → `MarketDataPriceResponse`
- 路由在 `src/server/routes/__init__.py` 中注册，确保与系统、订单等模块一致地出现在主程序 OpenAPI。

## 4. 配置与生命周期
- `AppSettings` 新增 `market_data_service_url` 与 `market_data_service_timeout`，提供自动化：
  - 将 Market Data OpenAPI 注册到 `/system/docs/aggregate`。
  - 在 `websocket_channels` 中补充 `market.ticker`、`market.dom`、`market.depth`，默认映射为同名事件。
- `create_app()` 根据配置或 `AppResources` 自动构建 `MarketDataServiceClient`，并在应用关闭时释放 HTTP 客户端。

## 5. WebSocket 转发
- 当 `APP_WS_CHANNELS` 未显式配置时，`AppSettings` 默认包含 `market.ticker`、`market.dom`、`market.depth` 与新增的 `market.bar` 行情频道。
- `forward_redis_events` 会读取 `websocket_channel_mappings`，将 Redis 消息透传到前端订阅的 `market.ticker`/`market.dom`/`market.depth`/`market.bar` 事件。

## 6. 测试覆盖
- `tests/server/test_routes.py` 新增端到端代理用例：
  - 验证历史、聚合、可用性接口会携带鉴权头并正确转发查询参数。
  - 覆盖订阅启停、订阅列表与实时快照代理路径，确保请求体/查询参数与响应模型符合预期，并断言响应包含 `snapshots`、`symbol_state.simplified` 与 `subscribers` 的新结构。
  - 校验当下游返回缺失状态时主程序能够透传 `status=missing`、`suggested_*` 字段，并在 `refresh=true` 时回传自动回补任务标识。
  - 检查默认 WebSocket 频道与文档聚合行为。

## 7. 价格归一化与元数据
- 行情服务返回的所有价格字段（`last`、`bid`、`ask`、`open`、`high`、`low`、`close` 等）均经过 `PriceNormalizer` 缩放，额外携带 `price_scale` 与 `normalized` 标识：
  - `price_scale` 表示从原始券商价格转换到终端展示价格所乘的系数（例如 MNQ 为 `0.5`）。
  - `normalized` 为 `true` 时表示该 payload 已经过归一化；未提供该字段时，主程序会在转发层补齐兼容。
- `MarketDataServiceClient` 会把 `price_scale` 写入 `MarketLatestTickerResponse`、`MarketLatestDOMResponse`、`MarketLatestBarResponse` 以及 `/market/price` 的 `MarketDataPriceResponse`，便于前端和风控使用一致的倍数。
- 当行情源缺失配置时，服务会退回原始价格并在日志中打印 `missing_price_scale` 警告；主程序与风险服务会将该倍数记录在指标 `price_normalizer_fallback_total`。
- WebSocket ACK 与 Redis 转发同样包含 `price_scale`，前端在读取时应优先展示服务端提供的值，不再本地除以 2。

## 8. 后续工作
- 后续可在主程序中根据策略或用户分组扩展订阅模板管理、批量启停等高级能力，并结合前端订阅配置面板提供可视化控制。
