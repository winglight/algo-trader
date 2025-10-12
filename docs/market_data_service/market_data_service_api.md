# Market Data 服务 API 与历史查询实现说明

## 1. 目标
- 为独立的 Market Data 服务提供聚合与范围查询 API，支持主程序或下游组件通过 REST 获取历史行情。
- 封装 `HistoricalDataProvider` 与 `LocalDataIndexer`，在 API 层面提供统一的时间范围、聚合粒度与可用性查询能力。
- 为后续主程序聚合与前端页面改造提供稳定的接口基线。

## 2. 应用架构
- `src/market_data/application.py` 提供 `create_app`，封装 FastAPI 生命周期：
  - 自动初始化 `LocalDataIndexer` 与 `HistoricalDataProvider`，按需加载 `data/market_data` 目录。
  - 注入 `MarketDataQueryService` 到 `app.state.market_data_query`，供路由统一访问。
  - 支持配置化 CORS、请求 ID 中间件与日志初始化。
- `src/market_data/resources.py` 描述运行时依赖，可在测试或部署时注入自定义 Provider/Indexer。
- `src/market_data/query.py` 封装 `fetch_range`、`aggregate`、`availability` 三个查询接口，统一时间戳序列化与异常处理。

## 3. 路由与返回结构
- `GET /market/historical`：按 `symbol`、`timeframe`、`start`、`end` 查询秒级行情，返回字段包含 `items`、`count`、`start`、`end`。
- `GET /market/kline`：基于 `interval_seconds` 与 `duration_seconds` 聚合 K 线，支持指定 `end`（默认当前时间），返回聚合结果列表及参数回显。
- `GET /market/availability`：查询本地目录可用性（文件数量、起止时间、磁盘占用），若未找到返回 404。
- `GET /system/health`、`GET /system/ready`：基础健康检查与依赖状态。

所有时间字段以 ISO8601（UTC）字符串返回，便于前端和其他服务直接消费。

## 4. 配置项
- `MarketDataApiSettings` 支持以下环境变量覆盖：
  - `MARKET_DATA_APP_NAME`、`MARKET_DATA_APP_VERSION`、`MARKET_DATA_APP_DEBUG`
  - `MARKET_DATA_DOCS_URL`、`MARKET_DATA_REDOC_URL`、`MARKET_DATA_OPENAPI_URL`
  - `MARKET_DATA_REQUEST_ID_HEADER`
  - `MARKET_DATA_DEFAULT_TIMEFRAME`
  - `MARKET_DATA_CORS_ENABLED`、`MARKET_DATA_CORS_ALLOW_ORIGINS`、`MARKET_DATA_CORS_ALLOW_METHODS`、`MARKET_DATA_CORS_ALLOW_HEADERS`
- 默认数据目录为 `data/market_data`，可通过 `MarketDataApiResources.base_path` 覆盖。

## 5. 测试
- `tests/market_data/test_api.py` 通过 `TestClient` 启动应用并验证：
  - 秒级范围查询返回正确数量与时间戳。
  - 聚合接口按秒数聚合并保留 OHLC 精度。
  - 可用性接口能返回存在标的的范围，并对缺失标的返回 404。

运行 `pytest` 会自动跳过未安装 `pyarrow` 的环境，保持与存储模块一致的依赖策略。

