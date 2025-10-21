# Market Data 服务本地索引、持久化与补数协作实现说明

## 1. 目标
- 将订阅侧采集到的 1 秒 K 线、盘口深度等快照按 `data/market-data/<timeframe>/<symbol>/<YYYY>/<MM>/<DD>`（K 线）与 `data/market-data/dom/<symbol>/<YYYY>/<MM>/<DD>` 目录规范持久化为 Parquet 文件。
- 提供本地文件索引能力，快速获知各数据类型、各标的的可用时间范围与磁盘占用，为补数与 API 查询提供依据。
- 基于索引信息识别缺失区间并投递补数任务，保持本地缓存与远端行情源之间的一致性。

## 2. 核心组件
### 2.1 `HistoricalDataProvider`
- 位于 `src/market_data/storage.py`，负责接收 `HistoricalBar` 列表，生成带时间范围命名的 Parquet 文件，例如 `20240521T093000-20240521T093059.parquet`。
- 默认按 `bar_1s` 数据类型写入，支持注入 `LocalDataIndexer`，在写入完成后自动失效对应目录索引。
- 提供 `fetch_bars` 与 `aggregate_bars` 接口，分别用于范围查询与基于 1 秒 K 线聚合更长周期（参数化 `timedelta`）。
- 实时订阅场景下，`ParquetPersistenceWorker.enqueue_bars()` 会按订阅的 `timeframe` 将流式 K 线追加到 `data/market-data/<timeframe>`，保持目录结构一致。

  ### 2.2 `LocalDataIndexer`
  - 扫描 `data/market-data`，将每个数据类型/标的的文件信息缓存为 `IndexedFile`，记录起止时间、文件大小与更新时间。
- 支持 `scan_directory`、`get_ranges`、`query_availability`，供服务或 API 查询磁盘覆盖范围；提供 `invalidate` 用于写入后主动刷新。

### 2.3 `ParquetPersistenceWorker`
- 位于 `src/market_data/persistence.py`，负责将实时订阅产生的 K 线写入 `data/market-data/<timeframe>`，并将 DOM 快照写入 `data/market-data/dom`。写入前会根据订阅信息构造分区键（`symbol`、`date` 等），并以异步队列批量落盘。
- DOM 快照会序列化 `bids` / `asks` 队列与交易所元数据，便于后续回放或策略训练；默认按 `symbol` + `YYYY/MM/DD` 分区，文件名包含时间段。
- 写入成功后调用 `LocalDataIndexer.invalidate()` 触发索引刷新，使补数与历史查询能够立即看到最新文件。

### 2.4 `BackfillScheduler`
- 结合 `LocalDataIndexer` 的索引信息识别缺失区间（`detect_missing`），并将补数任务（`BackfillRequest`）投递至注入的 `TaskQueue`。
- 任务载荷包含 `symbol`、`data_type`、缺失时间范围与元数据，方便独立 Worker 消费后触发 IB 历史数据请求或其他补数流程。
- 主程序的 `MarketDataBackfillWorker` 会订阅同名队列，根据 `.env` 中的 `BACKFILL_QUEUE_NAME` 将任务交给 Market Data 服务执行并将结果写入
  `data/market-data`，随后刷新目录索引。

- 实时订阅写入：K 线存于 `data/market-data/<timeframe>/<symbol>/<YYYY>/<MM>/<DD>/`，盘口数据存于 `data/market-data/dom/<symbol>/<YYYY>/<MM>/<DD>/`。
- 文件命名：`<start>-<end>.parquet`，其中 `<start>`、`<end>` 使用 UTC，格式 `YYYYmmddTHHMMSS`。
- 所有时间字段统一存储为带时区（UTC）的 `timestamp[us]`，避免本地化转换误差。

## 4. 测试覆盖
- `tests/market_data/test_storage.py` 使用临时目录校验：
  - Parquet 写入与范围读取是否保持顺序与字段精度。
  - 不同聚合周期的 OHLC 聚合结果是否正确。
  - 本地索引的可用性统计是否准确。
  - 补数缺口识别与队列投递流程是否工作正常。
- `tests/market_data/test_persistence_worker.py`、`tests/market_data/test_service_persistence.py` 验证实时订阅落盘的目录结构、批量写入策略与服务关闭时的 flush 行为。
