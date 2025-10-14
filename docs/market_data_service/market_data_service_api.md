# Market Data 服务 API 与历史查询实现说明

## 1. 目标
- 为独立的 Market Data 服务提供聚合与范围查询 API，支持主程序或下游组件通过 REST 获取历史行情。
- 封装 `HistoricalDataProvider` 与 `LocalDataIndexer`，在 API 层面提供统一的时间范围、聚合粒度与可用性查询能力。
- 为后续主程序聚合与前端页面改造提供稳定的接口基线。

## 2. 应用架构
- `src/market_data/application.py` 提供 `create_app`，封装 FastAPI 生命周期：
  - 自动初始化 `LocalDataIndexer` 与 `HistoricalDataProvider`，按需加载 `data/market-data` 目录。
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

### 时间粒度(`timeframe`)的合法取值

- API 会在 `MarketDataQueryService` 内部调用 `_normalise_timeframe` 进行标准化处理，仅接受以 `数字 + 单位` 的组合形式（可选前缀 `bar_`），单位需为 `s`、`m`、`h`、`d`、`w` 之一。
- 合法示例：`"bar_1s"`、`"1m"`、`"15m"`、`"4h"`、`"1d"`；非法示例：`"5 mins"`、`"hour"`、`"1 minute"` 等。
- 传入非法值时，服务会直接返回 **HTTP 400**，并在 `detail` 中附带：
  ```json
  {
    "message": "Unsupported timeframe '5 mins'. Use compact tokens such as '1s', '5m', '1h', or include the 'bar_' prefix (e.g. 'bar_1m').",
    "reason": "invalid_timeframe"
  }
  ```
- 因此，当接口返回 400 且 `reason=invalid_timeframe` 时，请首先修正调用参数，再进行后续排查。

### 空数据响应的排查步骤

历史行情查询无法命中数据时，服务会以 **HTTP 404** 返回，并在 `detail` 字段说明具体原因与排查提示：

| `reason`           | 触发场景 | 处理建议 |
|--------------------|----------|----------|
| `dataset_missing`  | `data/market-data/<timeframe>/symbol=<symbol>` 目录不存在 | 确认行情回填/订阅进程是否运行，或手动执行一次回填任务。 |
| `dataset_empty`    | 目录存在但没有任意 parquet 文件 | 检查数据落盘任务日志，确认是否出现写入失败；必要时重新运行回填。 |
| `index_out_of_date`| 目录内已有 parquet 文件，但索引尚未刷新 | 调用 `GET /market/availability?refresh=true` 或重启 Market Data 服务以触发重新扫描。 |
| `window_empty`     | 有可用文件，但不覆盖请求的 `start`/`end` | 先调用 `GET /market/availability` 查看可用时间范围，再调整查询窗口。 |

典型的现场排查流程如下：

1. **确认参数合法**：确保 `timeframe` 为 `1m`、`bar_5m` 这类紧凑格式；若返回 400，可直接根据响应中的 `message` 修正参数。
2. **查看可用性索引**：调用 `GET /market/availability?symbol=MNQ&timeframe=1m`，结合响应中的 `status`、`start`、`end` 判断是否存在数据窗。
3. **检查本地目录**：登陆服务宿主机，确认 `data/market-data/<timeframe>/symbol=<symbol>` 是否含有 parquet 文件；目录为空意味着落盘任务未运行。
4. **运行/排查回填任务**：根据部署情况，启动实时行情采集进程或触发回填队列（参见部署脚本中的 `BACKFILL_QUEUE_NAME=backfill` 设置），并关注 `logs/market_data/*.log` 是否有写入异常。
5. **再次查询**：当目录已有文件且索引刷新后，再次调用历史/聚合接口，应能正常返回 `count>0` 的数据。

## 4. 配置项
- `MarketDataApiSettings` 支持以下环境变量覆盖：
  - `MARKET_DATA_APP_NAME`、`MARKET_DATA_APP_VERSION`、`MARKET_DATA_APP_DEBUG`
  - `MARKET_DATA_DOCS_URL`、`MARKET_DATA_REDOC_URL`、`MARKET_DATA_OPENAPI_URL`
  - `MARKET_DATA_REQUEST_ID_HEADER`
  - `MARKET_DATA_DEFAULT_TIMEFRAME`
  - `MARKET_DATA_CORS_ENABLED`、`MARKET_DATA_CORS_ALLOW_ORIGINS`、`MARKET_DATA_CORS_ALLOW_METHODS`、`MARKET_DATA_CORS_ALLOW_HEADERS`
- 默认数据目录为 `data/market-data`，可通过 `MarketDataApiResources.base_path` 覆盖。

## 5. 测试
- `tests/market_data/test_api.py` 通过 `TestClient` 启动应用并验证：
  - 秒级范围查询返回正确数量与时间戳。
  - 聚合接口按秒数聚合并保留 OHLC 精度。
  - 可用性接口能返回存在标的的范围，并对缺失标的返回 404。

运行 `pytest` 会自动跳过未安装 `pyarrow` 的环境，保持与存储模块一致的依赖策略。

