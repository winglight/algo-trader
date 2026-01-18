# `/market/kline` 无数据排查指南

当访问 `/market/kline`（例如：`/market/kline?symbol=MNQ&interval_seconds=300&duration_seconds=40000`）返回 `count: 0` 且 `items: []` 时，通常意味着聚合阶段在本地缓存中没有找到可用的 1 秒级别原始数据。可以按以下步骤排查：

## 0. 检查 Market Data 服务与数据目录

在排查任何前端症状之前，先确认后台的 Market Data 服务已经成功启动，并且正在写入配置的本地目录：

- 通过 `docker compose ps market-data-service` 或 `scripts/run/backend.sh market-data status` 查看进程是否在运行，并关注日志里是否包含
  `Started Market Data Service` 或订阅成功的提示。
- 核对 `.env.market_data`（或部署所用的环境文件）中的 `MARKET_DATA_PATH`，默认值为 `data/market-data`。如果目录不存在，说明服务
  尚未落盘任何行情；可检查 IB 连接、Redis 推送或启动参数是否正确。
- 手动 `ls data/market-data` 或 `ls $MARKET_DATA_PATH`，确认目录已被创建。若目录缺失，请先修复数据服务，再重新加载仪表盘。
- 若目录长期为空且存在大量待处理的回补任务，确认主程序 `.env` 配置了 `BACKFILL_QUEUE_NAME`，并在 `/system/services` 页面或注册中心
  中核对 `market-data` 服务是否在线；启动后端时日志中应出现 `MarketDataBackfillWorker` 的启动提示。如未出现，可通过 `uvicorn` 日志或
  `/system/logs` 接口确认队列是否正在消费。

## 1. 确认聚合依赖的时间范围
`src/market_data/routes/market.py` 中的接口会把 `interval_seconds`、`duration_seconds` 转换成 `timedelta` 并传递给 `MarketDataQueryService.aggregate()`【F:src/market_data/routes/market.py†L34-L75】。在服务端，`HistoricalDataProvider.aggregate_bars()` 会以 `duration_seconds` 决定回溯的时间窗口，默认以当前时间或显式传入的 `end` 为止向前取数据【F:src/market_data/storage.py†L123-L172】。

- 如果没有传 `end`，服务会以上次请求瞬间的 UTC 时间为窗口终点。
- 请确认你的数据文件覆盖了 `end - duration_seconds` 到 `end` 之间的时间段。

## 2. 检查是否存在原始 1 秒 K 线数据
聚合依赖 `HistoricalDataProvider.fetch_bars()` 从本地目录读取 `bar_1s` 数据【F:src/market_data/storage.py†L96-L122】。默认的时间框架是 `bar_1s`，定义在 `MarketDataQueryService` 和路由依赖中【F:src/market_data/query.py†L17-L76】【F:src/market_data/routes/market.py†L19-L33】。

- 检查 `data/market-data/bar_1s/<SYMBOL>/<YYYY>/<MM>/<DD>` 目录下是否存在 `.parquet` 文件。
- 如果目录为空，说明还没有缓存 1 秒数据，需要先运行采集或回填流程（例如通过 `HistoricalDataProvider.cache_bars()` 写入数据）。

## 3. 核对文件时间范围索引
如果确实有数据文件，但返回仍为空，可能是文件时间范围的索引信息不匹配。

- 使用 `LocalDataIndexer` 的 `scan_directory()` 或 `get_ranges()` 来确认系统识别到的时间范围【F:src/market_data/storage.py†L181-L260】。
- 确认 `start` / `end` 元数据覆盖聚合所需的时间段，并且文件的时间戳是 UTC。

## 4. 验证请求参数
错误的参数也会导致空结果：

- `interval_seconds` 与 `duration_seconds` 必须大于 0，且 duration 应至少覆盖一个完整的 interval；否则虽然通过参数校验，但实际计算时可能因为窗口里没有任何记录而返回空集合。
- 如果传入了 `timeframe`，请确认本地确实有该时间框架的数据目录。

## 5. 日志与单元测试
项目自带的单元测试演示了正确的聚合流程（`tests/market_data/test_api.py::test_fetch_kline_aggregation`），可用来对比期望行为并在本地复现【F:tests/market_data/test_api.py†L40-L74】。

- 在本地执行 `pytest tests/market_data/test_api.py::test_fetch_kline_aggregation`，确认测试是否通过。如果测试通过而你的环境失败，通常是数据缺失或时间范围不覆盖导致。
- 配置 FastAPI 应用时，可在 `MarketDataApiSettings` 中开启 `debug=True` 以获得更多日志输出。

通过以上步骤逐项确认，通常可以定位到是数据缺失、时间窗口不匹配，还是参数传递问题，从而解决 `/market/kline` 返回空集合的情况。

## DOM 推送为空的排查步骤

当仪表盘的 DOM 趋势与盘口表格都长时间不更新时，可按以下顺序检查：

1. **确认前端订阅状态**：行情面板右上角会显示当前模式（WebSocket 或 HTTP 轮询）。该提示来自 `MarketRealtimeClient`，如果鉴权失败或连接报错会自动回退到轮询模式【F:frontend/src/services/marketRealtime.ts†L132-L214】。若显示为 HTTP 轮询，请先排查访问令牌、网络或反向代理配置。
2. **查看浏览器控制台**：前端在解析 WebSocket 消息失败或轮询异常时会输出 `console.warn` 日志，可通过 `market.depth` 关键字筛选定位【F:frontend/src/services/marketRealtime.ts†L208-L264】。在排查阶段可以手动点击“刷新”按钮触发 `fetchMarketSnapshot`，验证是否能恢复。
3. **检查后端推送**：主服务会在启动时将 `market.depth`、`market.ticker` 加入事件转发列表【F:src/server/config.py†L176-L205】。使用 `docker compose logs market-data-service | grep market.depth` 或 `redis-cli monitor` 确认 Market Data 服务是否持续向通道推送深度快照。
4. **验证 IB 订阅链路**：若服务端日志显示未能成功订阅，可结合 DOM 相关的单元测试（例如 `tests/market_data/test_service.py::test_market_data_service_publishes_depth_and_price`）比对预期行为，进一步定位是数据源还是管道问题。

排查完成后刷新仪表盘，若 DOM 推送恢复，仪表盘会重新绘制趋势曲线并在“信号快照”中追加新事件。【F:frontend/src/features/dashboard/components/MarketMonitorPanel.tsx†L684-L779】
