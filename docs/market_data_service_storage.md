# Market Data 服务本地索引与补数协作实现说明

## 1. 目标
- 将订阅侧采集到的 1 秒 K 线与指标快照按 `data/market_data/<data_type>/symbol=<symbol>` 目录规范持久化为 Parquet 文件。
- 提供本地文件索引能力，快速获知各数据类型、各标的的可用时间范围与磁盘占用，为补数与 API 查询提供依据。
- 基于索引信息识别缺失区间并投递补数任务，保持本地缓存与远端行情源之间的一致性。

## 2. 核心组件
### 2.1 `HistoricalDataProvider`
- 位于 `src/market_data/storage.py`，负责接收 `HistoricalBar` 列表，生成带时间范围命名的 Parquet 文件，例如 `20240521T093000-20240521T093059.parquet`。
- 默认按 `bar_1s` 数据类型写入，支持注入 `LocalDataIndexer`，在写入完成后自动失效对应目录索引。
- 提供 `fetch_bars` 与 `aggregate_bars` 接口，分别用于范围查询与基于 1 秒 K 线聚合更长周期（参数化 `timedelta`）。

### 2.2 `LocalDataIndexer`
- 扫描 `data/market_data`，将每个数据类型/标的的文件信息缓存为 `IndexedFile`，记录起止时间、文件大小与更新时间。
- 支持 `scan_directory`、`get_ranges`、`query_availability`，供服务或 API 查询磁盘覆盖范围；提供 `invalidate` 用于写入后主动刷新。

### 2.3 `BackfillScheduler`
- 结合 `LocalDataIndexer` 的索引信息识别缺失区间（`detect_missing`），并将补数任务（`BackfillRequest`）投递至注入的 `TaskQueue`。
- 任务载荷包含 `symbol`、`data_type`、缺失时间范围与元数据，方便独立 Worker 消费后触发 IB 历史数据请求或其他补数流程。

## 3. 目录规范与命名
- 数据根目录：`data/market_data/<data_type>/symbol=<symbol>/`。
- 文件命名：`<start>-<end>.parquet`，其中 `<start>`、`<end>` 使用 UTC，格式 `YYYYmmddTHHMMSS`。
- 所有时间字段统一存储为带时区（UTC）的 `timestamp[us]`，避免本地化转换误差。

## 4. 测试覆盖
- `tests/market_data/test_storage.py` 使用临时目录校验：
  - Parquet 写入与范围读取是否保持顺序与字段精度。
  - 不同聚合周期的 OHLC 聚合结果是否正确。
  - 本地索引的可用性统计是否准确。
  - 补数缺口识别与队列投递流程是否工作正常。
