# `/market/kline` 无数据排查指南

当访问 `/market/kline`（例如：`/market/kline?symbol=MNQ&interval_seconds=300&duration_seconds=40000`）返回 `count: 0` 且 `items: []` 时，通常意味着聚合阶段在本地缓存中没有找到可用的 1 秒级别原始数据。可以按以下步骤排查：

## 1. 确认聚合依赖的时间范围
`src/market_data/routes/market.py` 中的接口会把 `interval_seconds`、`duration_seconds` 转换成 `timedelta` 并传递给 `MarketDataQueryService.aggregate()`【F:src/market_data/routes/market.py†L34-L75】。在服务端，`HistoricalDataProvider.aggregate_bars()` 会以 `duration_seconds` 决定回溯的时间窗口，默认以当前时间或显式传入的 `end` 为止向前取数据【F:src/market_data/storage.py†L123-L172】。

- 如果没有传 `end`，服务会以上次请求瞬间的 UTC 时间为窗口终点。
- 请确认你的数据文件覆盖了 `end - duration_seconds` 到 `end` 之间的时间段。

## 2. 检查是否存在原始 1 秒 K 线数据
聚合依赖 `HistoricalDataProvider.fetch_bars()` 从本地目录读取 `bar_1s` 数据【F:src/market_data/storage.py†L96-L122】。默认的时间框架是 `bar_1s`，定义在 `MarketDataQueryService` 和路由依赖中【F:src/market_data/query.py†L17-L76】【F:src/market_data/routes/market.py†L19-L33】。

- 检查 `data/market_data/bar_1s/symbol=<SYMBOL>` 目录下是否存在 `.parquet` 文件。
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
