# `/market/availability` 接口设计说明

## 1. 使用场景概览
- **行情覆盖提示**：前端仪表盘在展示 K 线及成交明细前，需要明确当前标的、周期在本地目录的历史数据覆盖范围。若数据缺失，界面会提示用户触发补数或更换标的。
- **数据回补自动化**：服务端在调度回补任务前，会先查询可用区间，确认是否需要刷新索引或补齐缺口，以避免重复下载。
- **运维巡检**：运营人员可通过该接口快速查看磁盘占用、文件数量与更新时间，定位存储损坏或采集中断问题。

## 2. 返回字段
`GET /market/availability` 返回 `MarketDataAvailability` 模型，字段如下：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `symbol` | `str` | 标的代码，例如 `MNQ` |
| `data_type` | `str` | 实际索引的数据类型（如 `bar_1s`、`bar_5m`） |
| `start` | `datetime` | 覆盖数据的起始时间（UTC） |
| `end` | `datetime` | 覆盖数据的结束时间（UTC） |
| `file_count` | `int` | 本地缓存的分片文件数量 |
| `total_size` | `int` | 缓存占用字节数 |
| `status` | `str` | 可用性状态：`ready`、`missing` 或 `unknown` |
| `suggested_start` | `datetime` | 状态为 `missing` 时建议的回补起点 |
| `suggested_end` | `datetime` | 状态为 `missing` 时建议的回补终点 |
| `pending_backfill` | `bool` | 服务端是否已经自动提交回补任务 |
| `backfill_job_id` | `str` | 自动提交的回补任务 ID（存在时返回） |
| `refreshed_at` | `datetime` | 最近一次索引刷新时间（由上游服务追加） |

若目标不存在，接口仍返回 `200`，状态字段会标记为 `missing` 并附带建议的回补区间。

> 📌 **关于 `suggested_start` / `suggested_end` 与回补任务时间窗**
>
> - 当检测到数据缺口且配置允许自动回补时，主程序会直接使用推荐的 `suggested_start` 与 `suggested_end` 作为回补任务的 `start`、`end` 字段，因此在 `/data/market/backfill/{job_id}` 的响应里会看到与建议时间完全一致的区间。这表示“需要补齐的时间段”，而不是“任务已经完成”。
> - `start`、`end` 都是 **UTC 时区** 的 `datetime` 字符串，`end` 通常大于 `start`；若两个时间完全相同，意味着只需补齐一个时间点（例如 1 个 `tick` 或单根 K 线）。
> - 回补任务初始状态为 `pending`，只有当 `MarketDataBackfillWorker`（或手动调用 `/data/market/backfill/{job_id}/run`）实际写入文件后，状态才会更新为 `running`/`completed` 并刷新索引。
> - 如发现状态长时间停留在 `pending`，请确认队列配置 `BACKFILL_QUEUE_NAME` 是否启用、回补 Worker 是否启动，并检查 `logs/market_data/*.log` 里的消费记录。

## 3. 参数说明
- `symbol` *(必填)*：标的代码。
- `timeframe` *(选填)*：指定周期，不填则为默认周期。
- `refresh` *(布尔)*：当设置为 `true` 时，先强制刷新本地索引再返回结果，用于补数后立即获取最新覆盖范围。

## 4. 与前后端的关系
- 后端 `MarketDataServiceClient.fetch_availability()` 透传以上参数，并统一处理异常。
- 主程序路由 `/market/availability` 需要用户登录，保持与其他行情接口一致的鉴权逻辑；当检测到 `status=missing` 且 `refresh=true` 时，会使用推荐区间自动调用 `/data/market/backfill`，并在响应中标记 `pending_backfill` 与 `backfill_job_id`。若 `.env` 启用了 `BACKFILL_QUEUE_NAME`，后台的 `MarketDataBackfillWorker` 会自动从队列消费该任务并将补数结果写入本地目录。
- 前端 `loadMarketSnapshot()` 在拉取 K 线后同步请求可用性，Redux 中的 `marketAvailability` 字段驱动覆盖范围提示；当状态为 `missing` 时 UI 会展示自动/手动回补提示。

## 5. 典型调用流程
```mermaid
graph TD
    A[DashboardPage 初始化] --> B[fetchMarketSnapshot thunk]
    B --> C[调用 loadMarketSnapshot]
    C --> D[请求 /market/kline]
    C --> E[请求 /market/availability]
    D --> F[更新 Redux.kline]
    E --> G[更新 Redux.availability]
    F --> H[ChartArea 渲染]
    G --> H
```

## 6. 依赖与测试
- 下游依赖 `MarketDataQueryService.availability()`，从本地索引读取覆盖范围并统计文件信息。
- `tests/market_data/test_api.py::test_get_availability` 覆盖正常返回与自动生成的缺失结果场景。
- `tests/server/test_routes.py::test_market_data_availability_proxy` 验证主程序会携带鉴权头并正确转发 `refresh` 参数。

通过以上设计，`/market/availability` 为整个行情链路提供了可靠的元数据查询能力，是仪表盘与自动回补流程的关键依赖，不能随意下线。
