# Cloud Strategy Studio 历史行情数据源设计

## 1. 文档目标

本文重新定义 Cloud Strategy Studio 用于回测、仿真和参数实验的历史行情数据来源。

目标是：

1. 初期只维护已经规划的 20 个 symbol。
2. 每个 symbol 只维护 `5m / 1h / 1d` 三个真实周期。
3. 首次上线前批量准备最近 5 年数据。
4. 上线后每天补齐前一交易日和近期发现的缺口。
5. Cloud 数据使用独立的 `cloud/data/studio-market-data` 根目录；保留七字段
   Parquet schema 和月度文件名，但不读取或迁移主程序旧数据。
6. symbol、timeframe 和数据源均可配置，不写死在 Studio 业务代码中。
7. 为 crypto、option 和新的 provider 预留扩展边界。
8. 使用单独的后端服务负责配置、采集、校验、缓存和任务状态，不把这些职责放入 Strategy Studio Service 或 Cloud Platform。
9. 在 Cloud Platform 管理后台提供统一的数据源与缓存管理页面。
10. 定时任务由 `service-watchdog` 触发，管理员可以在管理后台维护任务计划。
11. run、回测、模拟和其他任务统一通过有界数据查询接口获取数据，不再直接读取 Parquet。
12. 支持 Redis 热缓存、Redis key reference 和 Redis Stream 交付，减少 JSON 开销。
13. 第一阶段保持七字段 Parquet，但建立 schema registry 和属性 sidecar，为股票复权、corporate action、合约到期和更多资产类型预留正式扩展机制。

本文只设计 Cloud Studio 的研究型历史数据层，不替代本地实时行情、实盘订阅、DOM、订单和风控链路。

## 2. 结论

采用以下方案：

> **独立 Studio Market Data Service + Provider Adapter + Dataset Catalog + 共享 Parquet 缓存 + 覆盖率目录 + Watchdog 定时触发**

Cloud Studio 的回测请求只查询已经验证并发布的数据集，不在回测请求路径中临时调用交易所或第三方行情 API。Parquet 是第一阶段的持久化实现，但 run、回测、模拟和未来其他任务不得再直接读取 Parquet 文件，必须统一通过 `studio-market-data` 的数据查询接口或其返回的 Redis 数据引用读取。

行情获取由独立的 `studio-market-data` 后端服务完成：

```text
Cloud Platform Admin
    -> Cloud Gateway
    -> Studio Market Data Service
         -> Provider Adapter
         -> 标准化、校验、去重
         -> 月度 Parquet 缓存
         -> Dataset Catalog / Coverage
         -> Job / Schedule Control Plane
              ^
              |
        service-watchdog 定时触发

Cloud Studio Backtest / Simulation
    -> Studio Market Data Query API
    -> 有界 Query Session / Chunk Cursor
    -> Inline Payload 或 Redis Key Reference
    -> Studio Market Data Service 读取月度 Parquet
```

这样可以同时满足：

- 不再人工准备每个 symbol/timeframe 文件；
- 不要求提前覆盖全部市场；
- 回测不会受第三方接口限流或短时故障影响；
- 数据范围可以通过配置增加或删除；
- 保留当前 Parquet 目录和核心字段作为第一阶段持久化格式；
- 可以记录回测实际使用的数据版本，保证审计和复现。
- Provider 密钥、连接测试和同步任务不会进入 Strategy Studio 业务服务。
- 管理员可以在 Cloud Platform 管理后台完成维护，无需直接修改环境文件。
- 所有任务共享统一的数据访问、限流、coverage 和缓存语义。
- 大数据块可以通过 Redis 引用交付，避免 HTTP JSON 的重复序列化和反序列化。

不采用以下方式作为正式运行方案：

- 回测开始时直接从远端 provider 拉取数据；
- 前端请求缺什么，后端就临时下载什么；
- 只缓存一个基础周期，再由 Studio 隐式聚合其他周期；
- provider 失败时静默切换到不同数据口径的数据源；
- 继续依赖人工复制一批不带来源和覆盖率记录的 Parquet 文件。

## 3. 当前实现基线

### 3.1 Studio 当前读取方式

当前回测与仿真通过 `HistoricalDataProvider` 读取：

```text
data/market-data/
  bar_<timeframe>/
    <SYMBOL>/
      <parquet files>
```

例如：

```text
data/market-data/bar_5m/MNQ/202607_MNQ_5m.parquet
data/market-data/bar_1h/MNQ/202607_MNQ_1h.parquet
data/market-data/bar_1d/MNQ/202607_MNQ_1d.parquet
```

Studio 当前已经按 workflow 的实际订阅分别读取各 timeframe，不需要把 `5m` 映射为 `1m` 后再聚合。新方案必须继续保持这一约定。

上述路径是主程序现状，不再作为新 Cloud 数据服务的目标目录。主程序仍可在
自身生命周期内维持 `timeframe/symbol`；Cloud 数据服务使用独立 storage root，
采用 instrument/symbol-first 布局，避免两套服务对同一目录做不同结构的写入。

### 3.2 当前兼容 schema 与演进准备

Studio 实际依赖的 bar 字段为：

| 字段 | 类型 | 约束 |
| --- | --- | --- |
| `symbol` | string | 使用平台 canonical symbol |
| `timestamp` | timestamp(us, UTC) | bar 起始时间，必须有明确 UTC 语义 |
| `open` | float64 | 必须为有限数值 |
| `high` | float64 | `high >= max(open, close, low)` |
| `low` | float64 | `low <= min(open, close, high)` |
| `close` | float64 | 必须为有限数值 |
| `volume` | float64 | 不可用时写 `0.0`，但必须在数据集元数据中声明 |

第一阶段不修改上述七字段物理 schema，但从第一阶段开始必须建立可演进的逻辑 schema 和 metadata contract，不能把七字段 schema 当成永久上限。

数据契约拆分为三层：

```text
Core Bar Schema
    -> 当前七字段 OHLCV，第一阶段保持不变

Dataset/Instrument Metadata
    -> 对整个 dataset 或 instrument 有效的属性

Row/Segment Attributes
    -> 只对某些 bar、合约区间或 corporate action 生效的属性
```

Dataset/Instrument Metadata 至少预留：

```json
{
  "schemaVersion": "bars.v1",
  "logicalSchemaVersion": "market-bars.v2-ready",
  "assetClass": "equity",
  "priceAdjustment": "raw",
  "session": "regular",
  "currency": "USD",
  "exchange": "NASDAQ",
  "calendar": "US_EQUITIES",
  "priceScale": 100,
  "contract": null,
  "attributeSets": []
}
```

未来股票复权需要支持：

- `raw`；
- `split_adjusted`；
- `dividend_adjusted`；
- `total_return_adjusted`；
- adjustment factor；
- corporate action effective time；
- split ratio；
- cash dividend；
- adjustment source/version；
- 同一个原始 dataset 派生不同复权 view。

未来 futures/options 合约属性需要支持：

- canonical contract id；
- root symbol；
- local/provider symbol；
- expiration timestamp；
- last trade date；
- first notice date；
- multiplier；
- tick size；
- strike；
- option right；
- exercise style；
- underlying id；
- roll segment；
- continuous-contract source contract；
- roll adjustment factor。

第一阶段的扩展信息保存为：

```text
Dataset Catalog
Instrument Catalog
Dataset Version Manifest
Segment/Corporate Action Sidecar Dataset
```

示例：

```text
cloud/data/studio-market-data/catalog/manifests/<datasetVersion>.json
cloud/data/studio-market-data/attributes/<instrumentId>/corporate_actions/*.parquet
cloud/data/studio-market-data/attributes/<instrumentId>/contracts/*.parquet
cloud/data/studio-market-data/attributes/<instrumentId>/continuous_segments/*.parquet
```

sidecar 使用稳定的 `instrumentId / contractId / effectiveFrom / effectiveTo` 关联，不能依赖文件名猜测。

统一查询接口负责把核心 bar 与所需属性投影成逻辑响应。调用方通过 `fields`、`includeAttributes` 和 `adjustmentView` 显式请求；未请求时仍返回当前七字段，保持第一阶段兼容。

未来升级物理 Parquet schema 时遵循：

1. 新增 nullable 字段，不原地改变已有字段语义。
2. Dataset Catalog 保存 physical/logical schema version。
3. Query Service 做 schema projection，调用方不直接适配不同文件版本。
4. 复权价格不得覆盖 raw dataset；使用派生 dataset/view 和新的 dataset version。
5. 合约到期等 instrument 属性不得只塞入自由格式 `metadata` JSON 后由任务自行解释。
6. schema registry 必须能返回字段类型、单位、nullable、适用 asset class 和版本。

### 3.3 需要修正的现状

主程序旧目录中同时存在：

- 月度文件：`YYYYMM_SYMBOL_timeframe.parquet`
- 旧时间范围文件：`start-end.parquet`
- 实时 persistence 产生的日分区文件

这些数据可能存在 schema、provider、复权和 futures 拼接口径差异，因此不作为
Cloud 数据源。正式 Cloud Studio 数据集从 provider 重新执行五年 bootstrap，
统一发布为月度文件：

```text
YYYYMM_<SYMBOL>_<timeframe>.parquet
```

`studio-market-data` 不扫描、不导入、不迁移 `data/market-data`。旧目录继续由
主程序自行管理；Cloud 数据服务没有 legacy reader，也没有旧目录 fallback。

### 3.4 独立后端服务边界

该功能必须由单独的云端后端服务实现，建议服务名：

```text
studio-market-data
```

建议代码和部署位置：

```text
cloud/backend/src/cloud_market_data/
cloud/docker/docker-compose.cloud-platform.yml
cloud/.env
cloud/scripts/run/market_data.sh
```

建议内部端口：

```text
8116
```

容器宿主机调试端口可使用 `8216`。该端口只用于健康检查和人工排查，浏览器及外部系统必须统一通过 Cloud Gateway 访问，不能直接访问 `8116/8216`。

服务职责：

- instrument、symbol 和 timeframe 配置；
- asset class 到 provider 的路由配置；
- provider 连接配置和连接测试；
- provider adapter registry；
- bootstrap、incremental、reconcile 和 repair job 编排；
- 数据标准化、校验、去重和 Parquet 发布；
- dataset catalog、coverage、gap 和 version 管理；
- 缓存扫描、日历状态和容量统计；
- 统一 historical data query、query session、cursor 和 chunk 限流；
- Redis 热缓存、数据块引用、lease 和清理；
- logical schema projection、复权 view 和附加属性查询；
- 定时任务定义和 watchdog 发布状态管理；
- 管理操作审计和后端主动进度推送；
- 向 Strategy Studio 和其他云端任务提供统一的数据查询接口。

服务不承担：

- Strategy Studio workflow、回测或仿真执行；
- Cloud Platform 用户、套餐和支付管理；
- 本地主程序实时行情订阅；
- 实盘合约选择、Risk 或 Orders；
- 使用 Docker API 或 docker CLI 控制自身或其他业务容器。

服务依赖边界：

```text
Cloud Platform
    -> 只保存管理入口、权限和导航

Studio Market Data Service
    -> MariaDB：配置、coverage、job、gap、schedule、audit projection
    -> Shared storage/object storage：Parquet 和 manifest
    -> Redis：query chunk cache、Redis reference、lease、query state
    -> Provider APIs：历史数据获取
    -> service-watchdog：任务触发控制面

Strategy Studio Service
    -> Studio Market Data Service catalog/coverage/query API
    -> Inline chunk 或 Redis reference
```

Cloud Platform 不应自行实现 provider adapter 或扫描 Parquet。现有
`refresh_studio_run_constraints_from_market_cache()` 文件扫描逻辑应逐步替换为调用
`studio-market-data` 的只读 catalog summary。

### 3.5 服务注册、鉴权与可用性

`studio-market-data` 注册到 Cloud 服务发现：

```text
registry name: studio-market-data
registry key: cloud:services:registry
```

对外管理接口：

```text
Browser
  -> Cloud Gateway
  -> Cloud Platform admin authorization
  -> /cloud/admin/studio-market-data/*
  -> studio-market-data internal API
```

内部任务接口由可信 service secret 保护：

```text
service-watchdog
  -> /internal/ingestion/jobs/{jobType}/trigger
  -> x-cloud-service-secret
```

普通 Studio 用户只允许读取可以选择的数据集摘要，不允许读取：

- provider 密钥；
- provider 原始连接字符串；
- 内部存储路径；
- 管理任务日志中的敏感请求内容；
- disabled/blocked dataset 的内部诊断。

服务健康检查至少包括：

```text
GET /healthz
GET /readyz
```

`readyz` 应分别报告 MariaDB、共享存储、Redis 和 catalog 是否可用。单个 provider 暂时不可达不应让已有历史数据查询能力整体失效，但必须显示 provider degraded 状态，且相关 ingestion job 不得被标记成功。Redis 不可用时：

- `inline` 查询仍可在服务容量允许时工作；
- `redis_ref/redis_stream_ref` 明确返回 unavailable；
- 不允许把调用方要求的 Redis 交付静默改成 JSON；
- readiness/metrics 必须显示 Redis degraded。

## 4. 初期数据范围

### 4.1 20 个资产

初始集合沿用 Cloud Platform 当前规划：

| 资产类别 | Symbol |
| --- | --- |
| Futures | `MNQ`, `MES`, `MGC`, `MCL`, `NQ`, `ES` |
| ETF | `SPY`, `QQQ`, `IWM`, `DIA` |
| US Equity | `AAPL`, `MSFT`, `NVDA`, `TSLA`, `AMD`, `META`, `AMZN`, `GOOGL`, `NFLX`, `COIN` |

这里的 `COIN` 是 Coinbase 股票，不代表 crypto spot。

该列表只作为初始配置，不作为代码常量。增加或删除 symbol 后，由 reconciliation job 根据新配置创建或停用目标数据集。

### 4.2 初始 timeframe

只准备：

- `5m`
- `1h`
- `1d`

每个 timeframe 都必须直接向 provider 请求该周期的数据。不得默认用 `5m` 聚合生成 `1h/1d`，也不得用更小周期作为隐式 fallback。

原因：

- 不同 provider 的 session、日线边界和成交量口径可能不同；
- 期货 `1d` bar 的交易日归属不能由 UTC 自然日简单聚合；
- Studio 当前约定策略按真实需要直接订阅 timeframe；
- 直接获取每个周期便于与 provider 原始结果核对。

如果未来某个 provider 明确不提供目标周期，是否允许派生数据必须作为新的 dataset policy 人工审核，派生数据必须使用不同 `datasetId` 和明确的 `derivation` 元数据，不能伪装成 provider 原生数据。

### 4.3 五年窗口

每个启用数据集的目标覆盖范围为：

```text
targetEnd   = 最近一个已完成的市场交易日或 UTC 日
targetStart = targetEnd 向前 5 年
```

窗口不是固定写死的历史起点，而是滚动 5 年窗口。日常任务补入新数据后，可按保留策略删除超过窗口的数据；第一阶段建议暂不自动删除旧数据，待容量和审计策略确定后再启用 retention。

## 5. 核心数据模型

### 5.1 Instrument Catalog

不能只用 `symbol` 判断如何取数。需要一个可配置的 instrument catalog：

```yaml
instruments:
  - symbol: MNQ
    assetClass: futures
    exchange: CME
    currency: USD
    timezone: America/New_York
    calendar: CME_INDEX_FUTURES
    datasetPolicy: continuous_front_adjusted
    enabled: true

  - symbol: SPY
    assetClass: equity
    exchange: ARCA
    currency: USD
    timezone: America/New_York
    calendar: US_EQUITIES
    session: regular
    adjustment: split_dividend
    enabled: true
```

至少保存：

- canonical `symbol`
- `assetClass`
- exchange / currency
- provider route 和 provider symbol
- market calendar
- session 口径
- adjustment 口径
- futures continuous-contract policy
- 是否启用
- 生效时间和配置版本

symbol 和 timeframe 采用多对多目标配置。管理员可以：

- 新增、编辑、停用或 retire symbol；
- 为单个 symbol 选择需要缓存的 timeframe；
- 批量为同一 asset class 启用 `5m/1h/1d`；
- 临时停用某个 timeframe，而不删除已有缓存；
- 修改 provider route 后创建新的 dataset version；
- 查看变更会影响的 dataset 和定时任务。

删除操作默认使用 `retire`。只有确认不再被历史 run 引用时，才允许单独执行物理缓存清理。

### 5.2 Dataset Catalog

一个 dataset 表示一个确定的数据口径，不只是一个目录：

```json
{
  "datasetId": "bars.us-equity.alpaca.sip.adjusted.SPY.5m.v1",
  "kind": "bars",
  "symbol": "SPY",
  "timeframe": "5m",
  "assetClass": "equity",
  "provider": "alpaca",
  "providerSymbol": "SPY",
  "feed": "sip",
  "adjustment": "all",
  "session": "regular",
  "calendar": "US_EQUITIES",
  "schemaVersion": "bars.v1",
  "adapterVersion": "git-or-image-version",
  "enabled": true
}
```

dataset identity 必须包含会影响结果的数据口径，例如：

- provider；
- provider market/feed；
- adjustment；
- regular/extended session；
- timezone/calendar；
- continuous futures roll/adjustment policy；
- adapter version；
- schema version。

仅使用 `symbol + timeframe` 作为缓存身份会导致切换 provider 或复权方式后读取旧数据，因此不允许。

Cloud 数据服务的物理路径改为 instrument/symbol-first：

```text
cloud/data/studio-market-data/bars/<instrumentId>/bar_<timeframe>/
```

初期 `instrumentId` 可以使用不冲突的 canonical symbol，例如
`MNQ`、`AAPL`；增加跨市场同名 symbol、crypto 和 option 后，使用包含
asset class/exchange 的稳定 instrument id，例如 `equity.us.AAPL`、
`crypto.binance.BTCUSDT`。目录名只是可读投影，正式身份仍以 Dataset Catalog
中的 `instrumentId/datasetId` 为准。

但同一环境中，一个 `symbol + timeframe` 只能有一个 `activeDatasetId`。切换数据口径必须先生成新版本、验证，再原子发布；不能把不同口径的数据混写到同一组月度文件。

### 5.3 Dataset Coverage

MariaDB 中维护数据覆盖率目录，建议至少包含：

```text
studio_market_datasets
studio_market_dataset_coverage
studio_market_ingest_runs
studio_market_ingest_gaps
studio_market_dataset_versions
```

这些表属于云平台运行数据，初始化 schema 必须写入
`cloud/data/cloud_platform.sql`，不得写入本地主程序的 `data/algo_trader.sql`
或已废弃的 `mariadb_init.sql`。

核心字段：

| 对象 | 关键字段 |
| --- | --- |
| dataset | `dataset_id`, symbol, timeframe, provider, policy, status |
| coverage | `min_timestamp`, `max_timestamp`, bar_count, last_complete_bar, checked_at |
| gap | `start_time`, `end_time`, reason, status, attempts |
| ingest run | mode, requested range, fetched count, written count, status, error |
| dataset version | manifest hash, file hashes, published_at, adapter version |

Cloud Platform 的 `allowedAssets`、`allowedTimeframes` 和 `dateRange` 不再只通过文件名推断，而应读取已发布 dataset 的 coverage。文件扫描只作为修复和审计工具。

### 5.4 Provider Connection

Provider 连接配置由 `studio-market-data` 服务管理，不放在 Strategy Studio 配置或普通 `.env` 返回值中。

建议对象：

```json
{
  "connectionId": "provider_conn_us_equity_primary",
  "providerType": "alpaca",
  "name": "US Equity Primary",
  "enabled": true,
  "baseUrl": "https://data.example.invalid",
  "credentialRef": "secret://studio-market-data/alpaca-primary",
  "settings": {
    "feed": "sip",
    "adjustment": "all",
    "requestTimeoutSeconds": 30,
    "maxConcurrency": 2
  },
  "lastTestStatus": "passed",
  "lastTestedAt": "2026-07-16T00:00:00Z"
}
```

约束：

- API key、secret、password 和 token 必须加密保存或引用外部 secret store；
- 列表和详情接口只返回 masked value 或 `credentialConfigured=true`；
- 更新凭证使用专用 write-only 字段，读取接口永不返回明文；
- base URL、feed、adjustment 等影响数据口径的字段变更必须产生配置版本；
- connection test 只验证认证、capability 和最小样本请求，不写入正式 dataset；
- 删除正在被 provider route 使用的连接必须被后端拒绝；
- 普通业务失败使用 warning/info toast，服务异常才使用 error toast。

建议状态：

```text
untested | testing | ready | degraded | authentication_failed | disabled
```

### 5.5 Asset Class Provider Route

管理员可以为不同资产类型指定 provider：

```json
{
  "routeId": "route_us_equity_default",
  "assetClass": "equity",
  "market": "US",
  "providerConnectionId": "provider_conn_us_equity_primary",
  "priority": 100,
  "enabled": true,
  "datasetPolicy": {
    "session": "regular",
    "adjustment": "all"
  }
}
```

路由匹配顺序建议为：

```text
symbol override
  -> assetClass + market
  -> assetClass default
  -> no route / validation error
```

这里没有运行时 silent fallback。可以配置多个候选 provider 供管理员比较或切换，但 active dataset 只能绑定一个明确的 provider connection 和 policy version。

### 5.6 Stock Corporate Action 与复权策略

#### 5.6.1 设计决策

股票数据采用：

> **Raw bars 作为唯一事实源，前复权作为默认分析视图，后复权作为可选研究视图，成交与账户始终使用 raw 价格。**

不直接把前复权价格写回或覆盖原始 Parquet。

权衡理由：

| 方案 | 优点 | 问题 | 决策 |
| --- | --- | --- | --- |
| 只保存前复权 | 当前价格直观、指标连续 | 每次新拆股或合股都会改变生效日前的全部历史；无法还原真实成交 | 不采用 |
| 只保存后复权 | 早期价格稳定，新事件较少改写旧历史 | 当前价格会被不断放大，不适合用户理解和订单价格 | 不采用 |
| Raw + 动态前/后复权视图 | 保留真实价格；支持不同用途；可版本化 | Query Service 需要 factor projection | 采用 |
| 同时物化 raw/qfq/hfq 三套 Parquet | 查询快 | 存储、发布、修订和一致性成本高 | 第一阶段不采用 |

前复权（QFQ）作为 Studio 默认分析视图，因为：

- 最新价格与市场当前价格一致；
- 图表、均线、波动率和用户输入的当前价格区间更直观；
- 五年窗口内按 factor 做列式乘法成本较低；
- Redis Arrow chunk 可缓存投影结果，避免每个任务重复计算；
- 新拆股或合股导致历史变化时，只发布新的 factor version，不重写 raw 月文件。

后复权（HFQ）保留为显式可选视图，适合以早期价格为固定基准的长期收益研究，但不作为默认图表、策略参数或成交价格。

#### 5.6.2 Corporate Action 数据模型

新增 `stock_corporate_actions` dataset kind，至少支持：

```text
split
reverse_split
stock_dividend
cash_dividend
merger_exchange
spinoff
symbol_change
delisting
```

事件字段建议：

```json
{
  "actionId": "ca_AAPL_20260801_split_01",
  "instrumentId": "equity.us.AAPL",
  "actionType": "split",
  "status": "confirmed",
  "announcedAt": "2026-06-01T12:00:00Z",
  "exDate": "2026-08-01",
  "effectiveAt": "2026-08-01T04:00:00Z",
  "newShares": 4,
  "oldShares": 1,
  "shareRatio": 4.0,
  "cashAmount": null,
  "currency": "USD",
  "source": "provider-id",
  "sourceEventId": "provider-event-id",
  "sourceRevision": "3",
  "observedAt": "2026-07-30T02:00:00Z",
  "version": 7
}
```

状态：

```text
announced -> confirmed -> effective
          \-> corrected
          \-> cancelled
```

只有 `confirmed/effective` 且已通过校验的事件可以进入正式复权 factor。预告事件可以展示，但不能提前改变生产查询结果。

#### 5.6.3 Split 复权公式

拆股和合股使用同一个 share ratio：

```text
r = newShares / oldShares
```

例如：

```text
2-for-1 split: r = 2
1-for-10 reverse split: r = 0.1
```

因此同一套公式天然覆盖：

- 拆股：`r > 1`，历史价格向下调整、历史 volume/share count 向上调整；
- 合股：`0 < r < 1`，历史价格向上调整、历史 volume/share count 向下调整；
- ratio 不变事件：`r = 1`，不产生价格复权。

文档和 API 中的 `qfq_split/hfq_split` 是“share-ratio adjustment”的兼容名称，语义同时包含 `split` 与 `reverse_split`，不能理解为只处理拆股。

前复权以查询锚点 `A` 为基准。对时间 `t` 的 bar：

```text
qfqPriceFactor(t, A) = product(1 / r_e), for t < effectiveAt_e <= A
qfqVolumeFactor(t, A) = product(r_e),     for t < effectiveAt_e <= A

adjustedOHLC = rawOHLC * qfqPriceFactor
adjustedVolume = rawVolume * qfqVolumeFactor
```

后复权以基准起点 `B` 为锚点：

```text
hfqPriceFactor(t, B) = product(r_e),     for B < effectiveAt_e <= t
hfqVolumeFactor(t, B) = product(1 / r_e), for B < effectiveAt_e <= t
```

所有价格字段必须使用同一 price factor：

- open/high/low/close；
- WAP/VWAP（未来加入时）；
- bid/ask 或其他价格型字段（对应 dataset 支持时）。

volume、share count 和 liquidity threshold 使用 inverse share factor。交易笔数 `count` 不复权。

#### 5.6.4 Adjustment View

Query API 支持：

```text
raw
qfq_split
hfq_split
qfq_total_return
point_in_time_raw
```

第一阶段正式支持：

- `raw`；
- `qfq_split`；
- `hfq_split`。

`qfq_total_return` 涉及现金分红再投资、税费和除息参考价，暂不与 split adjustment 混合实现。现金分红事件先完整保存，待 total-return policy 明确后再开放。

默认规则：

| 场景 | 默认视图 |
| --- | --- |
| Studio 图表和技术指标 | `qfq_split` |
| 筛选、训练和横截面研究 | 请求显式指定，默认 `qfq_split` |
| 模拟成交、订单价格、PnL | `raw` |
| 严格历史事件回放 | `point_in_time_raw` |
| 长期基准收益研究 | 显式 `hfq_split` 或未来 `qfq_total_return` |

#### 5.6.5 前复权锚点与避免未来信息

前复权必须声明锚点，不能使用含义不明的“当前最新复权”。

```json
{
  "adjustmentView": "qfq_split",
  "adjustmentAnchor": {
    "type": "query_end",
    "timestamp": "2026-07-01T00:00:00Z"
  }
}
```

支持：

```text
query_end
dataset_latest
explicit_timestamp
```

Studio 的 `qfq_split` 默认使用 `dataset_latest`：每次新拆股或合股生效后，
所有更早的历史价格都会按最新 share-ratio factor 重新投影。这符合平台
“统一前复权数据”的语义，也意味着相同历史区间在新的 corporate action
生效后会得到新的 `adjustmentVersion`。

要求历史时点不被后续拆股或合股改变的研究必须显式使用
`explicit_timestamp` 或 `point_in_time_raw`，不能借用默认 `qfq_split`。
`query_end` 仅作为显式的 point-in-time 复权锚点保留，不再是默认行为。

对于绝对价格阈值高度敏感、不能接受任何后见复权的策略，使用 `point_in_time_raw`：Query Service 返回 raw bars 和 corporate action event，runner 在事件生效时调整状态。

#### 5.6.6 分析价格与执行价格分离

回测/模拟需要同时保留：

```text
analysis series = qfq_split（默认）
execution series = raw
corporate action events
adjustment factor segments
```

每个 chunk 返回或关联：

```json
{
  "priceView": "qfq_split",
  "executionPriceView": "raw",
  "adjustmentVersion": "adjv_01...",
  "factorSegments": [
    {
      "effectiveFrom": "2021-01-01T00:00:00Z",
      "effectiveTo": "2024-06-10T04:00:00Z",
      "priceFactor": 0.25,
      "volumeFactor": 4.0
    }
  ]
}
```

策略产生的价格型输出必须标记 price view：

```json
{
  "stopPrice": 42.5,
  "priceView": "qfq_split"
}
```

执行模拟前通过对应 timestamp 的 factor 转换为 raw：

```text
rawPrice = adjustedPrice / priceFactor
```

不得把前复权 stop/target 直接与 raw bar 比较。

拆股或合股生效时，模拟账户先按统一 ratio 执行：

```text
newQuantity = oldQuantity * r
newAverageCost = oldAverageCost / r
cash unchanged
position market value continuous, subject to market movement
```

未成交的股数型订单、止损价、目标价也必须按 share ratio 调整，并记录 corporate-action audit event。

合股还需要处理零碎股。建议模拟和回测默认使用与实际经纪商更接近的
`cash_in_lieu` policy：

```text
exactNewQuantity = oldQuantity * r
wholeQuantity = floor(exactNewQuantity / lotSize) * lotSize
fractionalQuantity = exactNewQuantity - wholeQuantity
cashInLieu = fractionalQuantity * firstEligibleRawPrice
```

其中：

- 支持零碎股的账户可以使用 `preserve_fractional`；
- 不支持零碎股的账户使用 `cash_in_lieu`；
- `firstEligibleRawPrice` 的定义必须由执行模型配置，例如生效日首个可成交 raw open；
- 不允许直接四舍五入股数导致资产凭空增加或减少；
- cash-in-lieu、股数变化和成本变化都写入独立 corporate-action ledger；
- short position、未成交订单和 position limit 同样按新股数单位重算。

#### 5.6.7 拆股与合股更新流程

每日增量任务同时同步 corporate action：

1. 获取过去 30 天至未来 90 天的事件窗口。
2. 按 provider event id 和 instrument id 幂等合并。
3. 比较 announced/confirmed/corrected/cancelled 状态。
4. 对 confirmed 事件执行 ratio、日期和价格连续性校验。
5. 发布新的 `corporateActionVersion`。
6. 重新生成受影响 symbol 的 factor segment sidecar。
7. 发布新的 `adjustmentVersion` 和 logical dataset view version。
8. 通过版本化 cache key 让旧 Redis adjusted chunk 自然失效。
9. 标记依赖旧 adjustment version 的新查询不可再创建；已运行 query 继续使用冻结版本。
10. 推送更新结果和受影响 dataset/run 范围到管理后台。

拆股或合股发生后，前复权影响范围：

```text
所有 timestamp < corporate action effectiveAt 的历史 bar
```

后复权影响范围：

```text
所有 timestamp >= corporate action effectiveAt 的 bar
```

第一阶段不重写 raw Parquet，也不批量删除 Redis key。Redis key identity 包含 `adjustmentVersion`，旧 key 等待 TTL 清理；新 query 只使用新版本。

如未来为了性能物化 adjusted Parquet：

- 写入独立 immutable dataset version；
- QFQ 只重建 effectiveAt 之前的月份；
- HFQ 只重建 effectiveAt 及之后的月份；
- 完成校验后原子切换 view pointer；
- raw dataset 永不被替换。

#### 5.6.8 校验规则

拆股/合股更新至少检查：

- ratio 为正且在允许范围；
- effectiveAt 对应正确交易日边界；
- provider 多来源事件是否冲突；
- 拆股/合股前后 raw close 的比例是否与 ratio 大致一致；
- QFQ 前后价格连续性；
- volume inverse factor 是否正确；
- 日线和 intraday 使用相同 action version；
- factor segment 无重叠、无缺口；
- 合股后价格精度没有异常截断；
- 合股后的零碎股 policy、lot size 和 cash-in-lieu 定价规则已冻结；
- corrected/cancelled 事件会产生新版本，不原地静默修改。

自动连续性校验只能作为异常检测，不能因为市场波动导致比值不精确就拒绝合法事件。超出容差时进入人工审核，不允许自动猜测 ratio。

## 6. Provider Adapter 设计

### 6.1 接口

参考多数据源路由思路，在云端定义自有的 provider adapter 协议。Pinestack 可以作为实现参考，但不应成为 Studio 数据契约本身。

```python
class HistoricalBarsAdapter(Protocol):
    provider_id: str

    async def capabilities(self) -> ProviderCapabilities: ...

    async def fetch_bars(
        self,
        instrument: InstrumentSpec,
        timeframe: str,
        start: datetime,
        end: datetime,
        cursor: str | None = None,
    ) -> BarsPage: ...
```

`BarsPage` 至少返回：

```json
{
  "bars": [],
  "nextCursor": null,
  "sourceRange": {
    "start": "2021-07-15T00:00:00Z",
    "end": "2021-08-15T00:00:00Z"
  },
  "providerRequestId": "optional",
  "isPartial": false
}
```

adapter 负责：

- provider 鉴权；
- provider symbol 转换；
- timeframe 转换；
- 分页；
- 限流与退避；
- 请求超时；
- 原始字段转为标准 bar；
- 丢弃未闭合 bar；
- 返回明确的 partial/error 状态。

adapter 不负责：

- 决定哪些 symbol 需要同步；
- 写 Parquet；
- 静默切换其他 provider；
- 忽略缺口后把任务标记为成功。

### 6.2 Provider Router

通过 catalog 路由，不在业务代码中使用 `if symbol in ...`：

```yaml
providerRoutes:
  equity:
    primary: provider_conn_us_equity_primary
  futures:
    primary: provider_conn_futures_primary
  crypto_spot:
    primary: provider_conn_binance
  crypto_perpetual:
    primary: provider_conn_okx
```

首期至少需要：

- 一个能覆盖 5 年美股/ETF `5m/1h/1d` 的 provider；
- 一个能提供期货历史数据和明确连续合约规则的 provider。

已有 IB 行情链路可以作为候选 adapter，但 Cloud Studio 是否使用 IB，必须依据云端部署、数据许可、并发限制和连续合约质量单独确定。不能因为本地已接入 IB，就默认云端可无条件复用。

### 6.3 严格失败语义

正式 ingestion 使用严格模式：

- provider 返回 partial：任务为 `partial`，生成 gap；
- 分页达到安全上限：任务失败或 partial，不得假装完整；
- 发现 schema 或 OHLC 异常：拒绝发布目标月文件；
- provider 不支持 timeframe：配置校验失败；
- 主 provider 不可用：本轮任务失败，等待重试；
- 只有人工配置新的 dataset/provider version 后才能切换数据源。

## 7. Parquet 存储设计

### 7.1 目录与文件

Cloud 管理数据使用独立根目录并采用 symbol-first：

```text
cloud/data/studio-market-data/
  bars/
    MNQ/
      bar_5m/
        202107_MNQ_5m.parquet
        ...
        202607_MNQ_5m.parquet
      bar_1h/
        202107_MNQ_1h.parquet
      bar_1d/
        202107_MNQ_1d.parquet
    AAPL/
      bar_5m/
      202107_MNQ_5m.parquet
```

上例中 AAPL 的文件名应为 `202107_AAPL_5m.parquet`；保留月度文件命名和
七字段 schema，不保留旧目录顺序。

选择 symbol-first 的理由：

- 管理、增加、停用和修复的基本单元是 instrument；
- 管理后台先选择 symbol，再查看 `5m/1h/1d`，与目录天然一致；
- 股票 corporate action、复权因子可以与该 instrument 的 bars 统一定位；
- futures contract/continuous segment 可以从 root instrument 向下组织；
- 删除或归档一个 symbol 时不必跨所有 timeframe 顶层目录搜索；
- 新增 timeframe 只在目标 instrument 下增加一个子目录；
- 未来对象存储可按 instrument prefix 做权限、生命周期和容量统计。

timeframe-first 只在“经常一次扫描整个市场同一周期且没有 catalog/index”的
场景更方便。本方案的批处理和查询均由 Dataset Catalog 定位精确 dataset，
不依赖目录枚举，因此该优势不成立。

sidecar 放在独立属性根目录：

```text
cloud/data/studio-market-data/catalog/datasets/<datasetId>.json
cloud/data/studio-market-data/catalog/manifests/<datasetVersion>.json
cloud/data/studio-market-data/attributes/<instrumentId>/corporate_actions/*.parquet
cloud/data/studio-market-data/attributes/<instrumentId>/contracts/*.parquet
cloud/data/studio-market-data/attributes/<instrumentId>/continuous_segments/*.parquet
```

不要把 JSON sidecar 放进 `bars/<instrumentId>/bar_<timeframe>` 内，避免
PyArrow dataset 扫描行为变化。

Cloud 初始数据全部由 provider bootstrap 生成。正式 Query Service 只允许读取
Catalog 已登记且已发布的 `cloud/data/studio-market-data` dataset；任何指向
`data/market-data` 的路径都应在配置校验阶段被拒绝。

### 7.2 月度写入

写入规则：

1. 以 UTC 时间选择所属月文件。
2. 加载该月已有记录。
3. 按 `timestamp` 合并，新拉取的同时间 bar 覆盖旧记录。
4. 按时间升序排列。
5. 去除完全重复记录。
6. 执行 schema 和数据质量校验。
7. 写入临时文件。
8. fsync/close 后原子替换目标文件。
9. 更新文件 hash、coverage 和 dataset version。

活跃月份会被每日增量任务重写。已经结束的月份只有在 gap repair 或 provider correction 时才重写。

如果对象存储不能提供 POSIX 原子替换，则采用：

```text
临时对象 -> 校验 -> 新 version prefix -> 更新 active manifest pointer
```

Studio worker 必须只读取 active manifest 指向的已发布版本。

### 7.3 数据质量校验

每批写入至少检查：

- 时间为 UTC；
- 时间戳符合 timeframe 边界；
- 时间严格递增；
- 同一 dataset 内 timestamp 唯一；
- OHLC 合法；
- 价格非 NaN/Infinity；
- volume 非负；
- 不包含未闭合 bar；
- bar 间隔与市场日历一致；
- 请求区间首尾覆盖符合预期；
- provider 声称完整但实际分页中断时拒绝发布。

“缺少 bar”不能只按固定秒数判断：

- 美股需使用交易日历和 session；
- 期货需使用对应交易时段、每日维护窗口和节假日；
- crypto 为 24x7；
- `1d` 需按 dataset 定义的交易日边界校验。

## 8. 统一数据查询接口

### 8.1 访问原则

实施新服务后，以下组件不再自行创建 `HistoricalDataProvider` 或读取共享 Parquet 路径：

- Strategy Studio backtest runner；
- Strategy Studio simulation runner；
- batch/parameter experiment worker；
- Monte Carlo 前置数据加载；
- Agents 研究任务；
- 未来筛选、训练和报表任务。

所有消费者统一使用：

```text
Catalog API
Coverage API
Data Query API
Redis Reference Protocol
```

Parquet 路径、月文件、row group、物理 schema 和对象存储版本只由
`studio-market-data` 服务理解。

### 8.2 参考当前虚拟分片机制

当前回测 runner 已有内部虚拟分片：

- 根据主 timeframe 和最大 bar 数计算时间窗口；
- 一个长回测仍是一个逻辑 run，不创建子 run；
- 多 timeframe 请求按最大 timeframe 边界对齐；
- 分片之间保留 replay session、持仓、cash、EE 和指标状态；
- 每个分片分别发布进度；
- 最终使用实际处理 bar 数修正预估总数。

当前 simulation runner 的 `historical_data_load` 仍会把各订阅窗口一次加载到
`bars_by_key/bars_by_node`。新方案不保留这一行为；simulation 必须和 backtest
一样改为 chunk consumer，并把跨 chunk 的实验、指标和风险评估状态保存在
simulation replay session 中。

新查询接口保留这些语义，但把分片规划和数据读取统一下沉到
`studio-market-data`：

```text
一个逻辑 Run
    -> 一个 Data Query Session
    -> 多个有界 Chunk
    -> 一个连续 Replay Session
```

回测和模拟不再按时间窗口直接读文件，而是持续消费 `nextCursor`，直到
`hasMore=false`。

### 8.3 创建 Query Session

内部接口：

```text
POST /internal/data-queries
```

请求示例：

```json
{
  "consumer": {
    "service": "strategy-studio",
    "taskType": "backtest",
    "taskId": "sbt_01..."
  },
  "series": [
    {
      "seriesId": "primary",
      "symbol": "MNQ",
      "timeframe": "5m",
      "role": "primary",
      "fields": ["timestamp", "open", "high", "low", "close", "volume"]
    },
    {
      "seriesId": "trend_1h",
      "symbol": "MNQ",
      "timeframe": "1h",
      "role": "context",
      "fields": ["timestamp", "open", "high", "low", "close", "volume"]
    },
    {
      "seriesId": "trend_1d",
      "symbol": "MNQ",
      "timeframe": "1d",
      "role": "context",
      "fields": ["timestamp", "open", "high", "low", "close", "volume"],
      "includeAttributes": ["contract"]
    }
  ],
  "range": {
    "start": "2021-07-01T00:00:00Z",
    "end": "2026-07-01T00:00:00Z"
  },
  "warmup": {
    "barsBySeries": {
      "primary": 200,
      "trend_1h": 100,
      "trend_1d": 50
    }
  },
  "adjustmentView": "raw",
  "coveragePolicy": "strict",
  "chunkPolicy": {
    "maxPrimaryRows": 5000,
    "maxTotalRows": 12000,
    "maxUncompressedBytes": 8388608,
    "alignToLargestTimeframe": true
  },
  "delivery": {
    "mode": "auto",
    "formats": ["arrow_ipc", "msgpack", "json"],
    "redisReferenceAllowed": true
  }
}
```

服务端限制覆盖调用方请求。调用方不能通过传入极大
`maxPrimaryRows/maxUncompressedBytes` 绕过平台上限。

响应：

```json
{
  "queryId": "mdq_01...",
  "queryFingerprint": "sha256:...",
  "datasetBindings": {
    "primary": {
      "datasetId": "bars.futures.vendor.continuous.MNQ.5m.v1",
      "datasetVersion": "mdv_01..."
    }
  },
  "schema": {
    "logicalVersion": "market-bars.v2-ready",
    "series": {}
  },
  "coverage": {},
  "estimatedPrimaryRows": 285000,
  "cursor": "opaque-signed-cursor",
  "expiresAt": "2026-07-16T12:00:00Z"
}
```

创建 session 时冻结：

- dataset id/version；
- physical/logical schema version；
- adjustment view；
- contract/attribute version；
- start/end；
- series 和字段；
- chunk policy；
- consumer/task identity。

同一个 query session 中不得因为管理员发布新数据版本而切换 dataset。

### 8.4 获取下一个 Chunk

接口：

```text
POST /internal/data-queries/{queryId}/chunks:next
```

请求：

```json
{
  "cursor": "opaque-signed-cursor",
  "deliveryMode": "auto"
}
```

inline 响应示例：

```json
{
  "queryId": "mdq_01...",
  "chunkIndex": 4,
  "window": {
    "start": "2022-01-03T14:30:00Z",
    "end": "2022-01-20T20:55:00Z"
  },
  "series": {
    "primary": {
      "delivery": "inline",
      "format": "json",
      "rowCount": 5000,
      "rows": []
    },
    "trend_1h": {
      "delivery": "inline",
      "format": "json",
      "rowCount": 290,
      "rows": []
    }
  },
  "nextCursor": "opaque-signed-cursor",
  "hasMore": true,
  "checksum": "sha256:..."
}
```

约束：

- 单个响应受 row count 和 uncompressed byte 双重限制；
- `nextCursor` 是签名的不透明 token，调用方不得拼装 offset；
- cursor 绑定 query fingerprint、chunk index 和 dataset version；
- 每个 chunk 的主序列时间范围不重叠；
- context series 只返回该 chunk 执行需要的数据；
- 最后一个 chunk 返回 `hasMore=false`；
- 请求重试同一 cursor 必须幂等返回同一 chunk identity；
- cursor 过期返回明确的 `query_expired`，不能静默创建新版本 query。

### 8.5 多周期上下文

为了适配当前 `5m + 1h + 1d` replay：

- 第一个 chunk 返回每个 series 所需 warmup；
- 后续 chunk 返回当前窗口新增的 context bars；
- 服务端按最大 timeframe 边界对齐 chunk end；
- 返回 `contextWatermark`，表示每个 series 已交付到哪个闭合 bar；
- runner 保留指标和 replay session，不重复加载从回测起点到当前时间的全部高周期历史；
- 如 workflow 节点需要 stateless full-window evaluation，必须显式声明
  `contextMode=window_with_lookback` 和有界 lookback，不允许无限历史。

响应示例：

```json
{
  "contextWatermark": {
    "primary": "2022-01-20T20:55:00Z",
    "trend_1h": "2022-01-20T20:00:00Z",
    "trend_1d": "2022-01-19T05:00:00Z"
  },
  "warmupIncluded": false
}
```

### 8.6 查询计划、取消和续租

附加接口：

```text
GET    /internal/data-queries/{queryId}
POST   /internal/data-queries/{queryId}/lease:renew
DELETE /internal/data-queries/{queryId}
```

用途：

- 查询冻结的数据版本和当前进度；
- 长任务续租 query/Redis key；
- run 取消或完成后提前释放 Redis 数据块；
- 服务端清理过期 query state。

Query Service 不承诺无限保留 cursor。run worker 必须在 lease 到期前续租，或在
chunk 被消费后及时推进。

### 8.7 面向更多资产类型的逻辑响应

Data Query API 使用 `datasetKind + logicalSchemaVersion`，不写死只有 OHLCV：

```text
market_bars
corporate_actions
futures_contracts
continuous_contract_segments
option_contract_bars
options_chain
options_greeks
funding_rates
open_interest
```

不同 kind 可以使用相同 query session/cursor/delivery 协议，但拥有独立 schema。

例如股票复权：

```json
{
  "adjustmentView": "split_adjusted",
  "includeAttributes": ["corporate_actions", "adjustment_factors"]
}
```

例如 options：

```json
{
  "datasetKind": "options_chain",
  "underlying": "SPY",
  "asOfRange": {},
  "filters": {
    "expirationFrom": "2026-07-01",
    "expirationTo": "2026-08-31"
  }
}
```

调用方不感知底层是单个 Parquet、多个 sidecar、对象存储还是未来数据库。

## 9. Redis 数据缓存与引用交付

### 9.1 目标

Redis 层用于：

- 缓存重复查询的标准化数据块；
- 在同机房服务之间传递数据引用；
- 避免大块 bar 数据经过 HTTP JSON；
- 避免多个任务重复读取和解压同一 Parquet row group；
- 保存短期 query/cursor/lease 状态。

Redis 不是历史数据的 source of truth。Parquet/object storage 和 dataset manifest 仍是持久化真相。

### 9.2 Delivery Mode

查询请求支持：

```text
inline
redis_ref
redis_stream_ref
auto
```

规则：

- 小结果或不具备 Redis 权限的 consumer 使用 `inline`；
- 大结果且 consumer 与服务共享受控 Redis 时使用 `redis_ref`；
- 希望后续 chunk 完全绕开 HTTP 时使用 `redis_stream_ref`；
- `auto` 由服务根据 byte size、consumer capability 和 Redis 健康状态决定；
- 不能因为 Redis 不可用而静默绕过调用方声明的 `redis_ref_required`；
- 浏览器和外部客户端永不获得可直接访问内部 Redis 的 key。

### 9.3 Redis Reference 响应

```json
{
  "queryId": "mdq_01...",
  "chunkIndex": 4,
  "series": {
    "primary": {
      "delivery": "redis_ref",
      "redis": {
        "key": "studio:market-data:chunk:v1:mdq_01:4:primary",
        "format": "arrow_ipc",
        "compression": "zstd",
        "rowCount": 5000,
        "uncompressedBytes": 720000,
        "checksum": "sha256:...",
        "expiresAt": "2026-07-16T12:00:00Z",
        "deleteAfterRead": false
      }
    }
  },
  "nextCursor": "opaque-signed-cursor",
  "hasMore": true
}
```

Consumer 流程：

```text
Query API 返回 Redis key
    -> Consumer 使用自己的 service Redis credential GET key
    -> 校验 checksum/format/schema
    -> 解压并构造 Arrow table/record batch
    -> 处理 chunk
    -> 可选 ACK/释放 lease
```

对于长期运行、希望避免“每个 chunk 调一次 HTTP 接口”的内部任务，支持
`redis_stream_ref`：

Query Session 创建响应直接返回：

```json
{
  "delivery": "redis_stream_ref",
  "redisHandoff": {
    "descriptorStreamKey": "studio:market-data:handoff:v1:mdq_01",
    "consumerGroup": "strategy-studio",
    "statusKey": "studio:market-data:query-status:v1:mdq_01",
    "leaseKey": "studio:market-data:lease:v1:mdq_01:worker_07",
    "expiresAt": "2026-07-16T12:00:00Z"
  }
}
```

此后：

```text
Studio Market Data producer
    -> 有界读取一个 Parquet chunk
    -> 写 Arrow value key
    -> XADD descriptorStreamKey {chunkKey, index, checksum, window, hasMore}

Consumer worker
    -> XREADGROUP descriptorStreamKey
    -> GET chunkKey
    -> 处理
    -> XACK
```

这样数据块本身和 chunk descriptor 都不经过 HTTP JSON。

约束：

- query 创建、鉴权、数据版本冻结仍必须经过服务 API；
- Redis Stream 只用于已授权内部 consumer 的数据交付；
- producer 设置最大 outstanding chunk 数，依据未 ACK 数量实施 backpressure；
- 不允许一次预生成五年全部 Redis chunk；
- consumer crash 后可通过 pending entries 恢复；
- query 取消后 producer 停止生成新 chunk，并在 lease 到期后清理；
- stream descriptor 只包含引用和小型元数据，不包含完整 bars；
- `redis_stream_ref` 不适用于浏览器或不共享 Redis ACL 的外部服务。

### 9.4 二进制格式

Redis 中默认不保存 JSON：

优先级建议：

1. Arrow IPC stream/file；
2. MessagePack；
3. JSON 仅用于小结果和调试。

Arrow IPC 的优点：

- 列式；
- 保留 timestamp、nullable 和数值类型；
- Python/Node/未来其他语言可读取；
- 避免 JSON 数字和时间字符串转换；
- 可以按需要选择列；
- 适合未来扩展复权因子、contract id 等 nullable 字段。

Redis value 必须包含或关联：

- magic/version；
- logical schema id；
- series id；
- dataset id/version；
- row count；
- min/max timestamp；
- encoding/compression；
- checksum。

### 9.5 Key 设计

建议：

```text
studio:market-data:chunk:v1:<queryId>:<chunkIndex>:<seriesId>
studio:market-data:shared:v1:<datasetVersion>:<queryHash>:<chunkBoundary>:<projectionHash>
studio:market-data:query:v1:<queryId>
studio:market-data:lease:v1:<queryId>:<consumerId>
```

两级缓存：

- query chunk key：属于一个 query session，便于幂等重试；
- shared chunk key：相同 dataset version、范围、字段和 adjustment view 可跨任务复用。

cache identity 必须包含：

- dataset version；
- dataset kind；
- symbol/instrument id；
- timeframe；
- start/end；
- fields/projection；
- adjustment view；
- attribute version；
- session/calendar policy；
- logical schema version；
- encoding/compression version。

### 9.6 TTL、Lease 和清理

建议默认：

- query state TTL：30 分钟；
- chunk TTL：10-30 分钟；
- 正在运行的任务可以续租；
- shared hot chunk 可按命中率延长，但必须有容量上限；
- run 完成/取消后主动释放 query lease；
- TTL 到期由 Redis 自动清理；
- 服务维护 key count、bytes、hit/miss、eviction 指标。

不能使用永久 key，也不能要求 worker 手动删除才能避免泄漏。

### 9.7 Redis 安全边界

- 只允许云端内部服务网络访问；
- consumer 使用独立 Redis ACL 用户；
- ACL 只允许读取 `studio:market-data:chunk:*`、授权的
  `studio:market-data:handoff:*` 和必要 query/lease key；
- 管理后台和浏览器不能直接读取 Redis；
- key 不包含 provider credential、tenant secret 或用户输入原文；
- queryId/key 必须不可预测或绑定内部授权；
- API 返回 key 前验证 consumer service identity；
- 多租户敏感 dataset 必须在 key 和 ACL 中包含 tenant scope；
- 日志只记录 key hash/短 id，避免大量 key 泄露。

如果现有统一 Redis 无法提供所需 ACL、容量或淘汰隔离，应为该服务配置独立 Redis database/instance，不与 session、service registry 或关键运行状态竞争内存。

### 9.8 Cache Stampede 与并发

同一 shared chunk 未命中时：

- 使用短期 distributed lock/single-flight；
- 一个请求读取 Parquet 并生成 Arrow；
- 其他请求等待同一 future/key；
- 失败后释放锁并返回明确错误；
- 不允许多个任务同时重复构建相同大数据块。

Redis 达到容量水位时优先淘汰 shared hot chunks，不得删除 query state、service registry 或其他业务关键 key。

## 10. 首次五年批处理

### 10.1 任务展开

初始目标数量：

```text
20 symbols × 3 timeframes = 60 datasets
```

bootstrap job 根据 catalog 自动展开，不维护 60 条手工命令。

任务状态：

```text
planned -> fetching -> validating -> publishing -> completed
                                  \-> partial / failed
```

### 10.2 分片策略

请求分片由 adapter capability 决定，不统一假设 provider 能一次返回五年：

- `5m`：建议按月或 provider 允许的更小窗口；
- `1h`：建议按季度或按月；
- `1d`：建议按年或 provider 允许窗口。

所有分片最终仍合并为月度 Parquet 文件。

任务必须支持：

- 幂等重跑；
- cursor/page 断点；
- provider 级并发限制；
- symbol 级互斥写；
- 失败重试和退避；
- 任务取消；
- 已完成分片跳过；
- 仅重新抓取 failed/partial range。

### 10.3 发布门槛

单个 dataset 只有满足以下条件才进入 `ready`：

1. 目标五年范围已获取，或 catalog 中记录了 provider 可用历史起点；
2. 没有未解释的 gap；
3. 月文件全部通过 schema 检查；
4. coverage 与文件内容重新扫描一致；
5. manifest 和文件 hash 已生成；
6. 对应 symbol/timeframe 的 smoke backtest 能成功读取。

不要求等待全部 60 个 dataset 完成才开放 Studio。平台可以按 dataset 逐个发布，但 UI 和 API 只能展示状态为 `ready` 的组合。

## 11. 每日增量与缺口修复

### 11.1 调度职责

调度执行由 `service-watchdog` 统一托管。`studio-market-data` 保存任务定义、校验配置并把已发布计划同步到 watchdog；服务自身不得运行第二套常驻 cron scheduler。

职责划分：

```text
Cloud Admin Page
    -> 编辑 schedule 草稿
    -> Studio Market Data Service 校验并保存
    -> 管理员点击发布
    -> Studio Market Data Service 同步 watchdog job
    -> service-watchdog 按 cron 触发内部任务接口
    -> Studio Market Data Service 创建 ingest job
    -> WebSocket/SSE 主动推送执行状态
```

管理页面可设置：

- 名称和说明；
- `bootstrap / incremental / reconcile / repair` 任务类型；
- 是否启用；
- cron expression；
- timezone；
- 目标 asset class、symbol、timeframe 或 dataset filter；
- overlap window；
- timeout；
- run window；
- 最大并发；
- retry policy；
- 手动立即运行；
- 暂停和恢复；
- 下次执行时间预览。

schedule 配置保存在 MariaDB，不直接让浏览器编辑
`SERVICE_WATCHDOG_SCHEDULED_JOBS` 环境变量。`studio-market-data` 将固定结构的
HTTP job 发布到 Cloud Redis 的
`cloud:studio-md:watchdog:schedules`；`service-watchdog` 每个检查周期动态加载并
与静态 bootstrap jobs 合并，因此计划修改不要求重启 watchdog。
watchdog 成功加载后写入
`cloud:studio-md:watchdog:schedules:status`（短 TTL）；管理页面只有看到该
applied 状态才显示 `applied`，否则显示 `out_of_sync`。

```text
MariaDB desired schedule
    -> studio-market-data 校验并生成固定内部 URL
    -> Redis cloud:studio-md:watchdog:schedules
    -> service-watchdog 动态加载
    -> POST /internal/ingestion/jobs/<jobType>/trigger
```

动态 job 不能携带任意 URL 或 shell command；目标 URL 由后端根据 job type
生成，并使用 Cloud service secret。MariaDB 是 desired configuration 的持久
来源，Redis 是 watchdog applied configuration 的分发副本；watchdog 重启后
重新加载 Redis，环境变量中的 job 只作为 bootstrap 默认值。

页面显示两类状态：

- `desired configuration`：管理员在 `studio-market-data` 中保存并发布的配置；
- `watchdog applied state`：watchdog 实际接受的 cron、enabled、nextRunAt 和最近触发结果。

两者不一致时显示 `out_of_sync`，不能假装定时任务已经生效。

建议配置三个任务：

| 任务 | 建议时间 | 作用 |
| --- | --- | --- |
| `studio_market_daily_incremental` | 每日 03:30 `America/New_York` | 补齐美股和期货最近已完成交易日 |
| `studio_market_crypto_incremental` | 每日 00:20 UTC | 未来 crypto 数据集补齐前一 UTC 日 |
| `studio_market_weekly_reconcile` | 每周日 | 扫描滚动窗口内缺口并修复 |

具体时间需要根据 provider 数据最终化时间调整。任务不能假定本地自然日的“昨天”就是所有资产的完整交易日。

Watchdog 触发的请求必须是固定内部动作，不允许管理员在页面输入任意 shell command。任务配置只能形成结构化 HTTP action，例如：

```json
{
  "method": "POST",
  "url": "http://cloud-studio-market-data:8116/internal/ingestion/jobs/incremental/trigger",
  "body": {
    "scheduleId": "schedule_daily_us_market"
  }
}
```

这样可以避免管理页面成为任意命令执行入口。

### 11.2 每日增量窗口

每日任务不只请求一个精确自然日，而请求带重叠的修复窗口：

```text
requestEnd   = 当前最近已闭合 bar
requestStart = max(lastCompleteBar - overlap, 当前时间 - 14 个日历日)
```

建议默认：

- `5m`：重叠最近 3 个交易日；
- `1h`：重叠最近 7 个交易日；
- `1d`：重叠最近 14 个日历日。

重叠抓取用于吸收：

- provider 对最近 bar 的修订；
- 上一次任务中断；
- 节假日或半日市判断变化；
- 月末跨文件写入；
- 临时 API 缺失。

合并按 timestamp 幂等覆盖，不会产生重复 bar。

### 11.3 Gap Reconciliation

每日增量完成后执行 coverage reconciliation：

1. 根据 instrument calendar 生成期望 bar 区间。
2. 与实际 timestamp 比较。
3. 生成连续 missing ranges。
4. 小缺口立即排队修复。
5. 大缺口或多次失败进入告警和人工检查。

gap 状态：

```text
detected -> queued -> repairing -> resolved
                              \-> retryable_failed
                              \-> blocked
```

建议策略：

- 最近 14 天缺口：每日修复；
- 最近 90 天缺口：每周修复；
- 五年窗口全量检查：每周执行 coverage audit，但只请求实际缺少的 range；
- 同一 gap 连续失败达到阈值后停止高频重试并告警。

### 11.4 数据集状态

Dataset 对外状态：

| 状态 | Studio 行为 |
| --- | --- |
| `initializing` | 不允许使用 |
| `ready` | 允许在 coverage 内运行 |
| `stale` | 旧范围可运行；超出 `lastCompleteBar` 的请求拒绝 |
| `partial` | 仅在明确完整的子范围内允许运行 |
| `blocked` | 不允许新任务使用 |
| `retired` | 不出现在新建任务列表；历史 run 仍可解析版本 |

## 12. Studio 接入方式

### 12.1 回测请求路径

回测路径保持简单：

```text
Create Backtest
  -> Strategy Studio 调用 Data Query API
  -> Studio Market Data Service 校验 Coverage
  -> 创建 Query Session 并冻结 dataset version
  -> 分批返回 inline chunk 或 Redis reference
  -> Runner 维持一个连续 replay session 执行 workflow
  -> 消费 nextCursor 直到 hasMore=false
  -> 关闭 query/lease
  -> 保存 datasetVersion / manifestHash
```

创建任务时增加或派生：

```json
{
  "dataSource": {
    "type": "studio_market_data_service",
    "datasetId": "bars.futures.vendor.continuous.MNQ.5m.v1",
    "datasetVersion": "mdv_01...",
    "requireCompleteCoverage": true,
    "deliveryMode": "auto",
    "maxPrimaryRowsPerChunk": 5000
  }
}
```

普通前端不需要看到 provider 密钥和内部存储路径。

查询切换完成后删除 runner 中直接接收 `rootPath` 和自行构造
`HistoricalDataProvider` 的正式运行路径。`uploaded_dataset` 如需保留，也应先注册为临时 dataset，再通过同一 Query API 读取。

### 12.2 覆盖率校验

在创建 run 前检查：

- symbol 是否启用；
- timeframe 是否启用；
- dataset 是否 `ready/stale/partial`；
- 请求窗口是否完全落在已验证 coverage 中；
- workflow 所有多周期 bars 订阅是否都有对应 dataset；
- warmup 所需的额外历史是否有覆盖；
- dataset version 是否仍可读取。
- query chunk policy 是否符合服务端限制；
- consumer 是否具备 Redis reference capability。

不完整时返回结构化业务错误：

```json
{
  "code": "studio_market_data_incomplete",
  "symbol": "MNQ",
  "timeframe": "5m",
  "requestedRange": {},
  "availableRange": {},
  "missingRanges": [],
  "datasetStatus": "partial"
}
```

这是可解释的业务失败，前端应使用 warning/info toast，不作为系统异常展示调试操作。

### 12.3 可复现性

每个 backtest/simulation run 至少保存：

- `datasetId`
- `datasetVersion`
- `manifestHash`
- 每个依赖 timeframe 的实际 coverage
- provider id
- adapter version
- calendar/session/adjustment policy
- 数据加载起止时间
- query fingerprint
- logical schema version
- adjustment/attribute version
- chunk count 和 delivery format

月文件后续被 provider correction 更新时，旧 run 仍应能定位原 dataset version。云端对象存储应开启版本保留，或在 run artifact 中保存所用 manifest 对应的不可变文件版本。

## 13. Futures 特殊设计

初始 20 个资产中有 6 个 futures root symbol。`MNQ`、`ES` 这类名称不能仅当作普通现货 symbol 使用。

必须在 catalog 中明确：

- 使用具体到期合约，还是连续合约；
- roll 触发条件；
- roll 时间；
- back-adjusted、ratio-adjusted 或 unadjusted；
- volume 是否为原始合约 volume；
- 不同到期合约重叠区间如何处理；
- provider contract identifier。

### 13.1 历史回填的到期合约选择

Cloud 端 futures ingestion 必须与主程序
`scripts/data/run_backfill.py` 和
`packages/ati-shared-sdk/src/ati_shared_sdk/common/market_data/history_chunks.py` 的历史回填语义保持一致：

1. 先按 provider 限制、最大 bars 和最大时间跨度生成历史请求 chunk；
2. 对指数期货，再以季度到期边界切分，单个 chunk 不跨越季度到期日；
3. 以每个 chunk 的 `end`（UTC）作为 `referenceAt`；
4. 选择满足 `expiration >= referenceAt` 的最近到期合约；
5. 把选中的合约用于该 chunk 的请求，并把选择依据写入 manifest。

对当前主程序已识别的指数期货 root：

```text
ES, MES, NQ, MNQ, YM, MYM, RTY, M2K
```

沿用现有 backfill 算法：

- 合约月为 `3 / 6 / 9 / 12`；
- 理论到期日为相应月份的第三个周五；
- 从 `referenceAt` 所在年份开始，选择第一个
  `referenceAt <= thirdFriday(year, contractMonth)` 的季度合约；
- 请求 provider 时使用 `YYYYMM` 作为
  `lastTradeDateOrContractMonth`，随后以 provider qualification 返回的实际合约身份补全元数据。

伪代码：

```python
def resolve_index_future_contract(reference_at):
    for year in years_from(reference_at.year):
        for month in (3, 6, 9, 12):
            expiry = third_friday(year, month)
            if reference_at <= expiry:
                return ContractMonth(f"{year}{month:02d}")
```

这套规则是**历史回填合约定位规则**，不等同于实盘运行时可能采用的
“到期前若干天提前 rollover”规则。Cloud Studio 五年历史回填应以 chunk
结束时间选择最近到期合约，不应额外提前四天换月，否则会与现有 backfill
结果产生不可解释的差异。

到期边界必须定义为 UTC。若 provider 的真实 last trade time 使用交易所
时区，adapter 负责转换为 UTC；catalog 中同时保存交易所原始日期、时区和
归一化后的 `expirationAt`。

### 13.2 非指数期货

`MGC`、`MCL` 等金属、能源期货不能套用“季度月第三个周五”公式。它们仍遵循
“以 chunk.end 为参考，选择最近到期时间”的原则，但到期列表必须来自：

- provider contract details / contract chain；
- 或平台中经过审核、带版本号的 exchange contract calendar。

选择规则为：

```text
selectedContract =
  min(contracts where expirationAt >= chunk.end)
```

如果管理员为一次修复任务显式指定了 contract/expiry override，则该 override
优先，并记录操作者和原因。除此以外，provider 未返回可验证到期日、合约日历
缺失或所有合约均早于 chunk.end 时，ingestion job 必须进入 `blocked`，不得：

- 静默使用当前活跃合约；
- 静默套用季度指数期货公式；
- 使用无到期日的 root symbol 拉取并标记为已验证历史数据。

### 13.3 合约解析记录

每个 futures chunk 至少保存：

```yaml
rootSymbol: MNQ
referenceAt: 2025-02-28T23:59:59Z
resolutionPolicy: index_quarterly_nearest_expiry_v1
contractMonth: "202503"
expirationDate: 2025-03-21
expirationAt: 2025-03-21T00:00:00Z
providerContractId: "..."
providerLocalSymbol: "MNQH5"
providerTradingClass: "MNQ"
providerExchange: "CME"
calendarVersion: "..."
resolutionSource: calculated_and_provider_qualified
```

`expirationDate`、`expirationAt`、`providerContractId` 和 `resolutionPolicy`
属于合约属性，不要求第一阶段写入七字段 bar Parquet；它们写入 contract
sidecar、chunk manifest 和 catalog。以后扩展物理 schema 时，可通过 logical
schema projection 暴露给消费者。

同一个 chunk 只能绑定一个明确的 provider contract identity。写入前必须验证：

- provider qualification 的 root、exchange、currency 与 catalog route 一致；
- 返回 bars 的时间不超出已确认的合约有效区间；
- chunk 不跨越该 policy 的合约边界；
- 重试时解析结果与原 job manifest 相同，除非创建了新的修复版本。

### 13.4 连续合约数据集

建议 Cloud Studio 的长期研究数据使用独立的 continuous dataset policy，例如：

```yaml
datasetPolicy: continuous_front_adjusted
rollRule: volume_then_calendar
adjustment: backward_ratio
```

但具体规则必须在选择 futures provider 后通过 parity 测试确定。不能把不同到期合约直接拼接后仍仅标记为 `MNQ`，否则五年回测不可审计。

若策略需要交易真实合约，则研究数据的 continuous symbol 与运行时的 tradable contract identity 必须分离：

- Studio 历史研究使用 continuous dataset；
- 策略信号和订单仍必须携带明确的当前合约身份；
- Risk/Orders 不得从 `MNQ` 历史数据集反推可交易合约。

continuous dataset 的每个 segment 必须引用上述已经解析的真实合约，并保存：

- `segmentStart / segmentEnd`
- `sourceContractId`
- `sourceExpirationAt`
- `rollAt`
- `rollReason`
- `adjustmentMethod / adjustmentFactor`

因此，“最近到期合约选择”解决的是源合约历史数据获取问题；continuous
roll policy 解决的是研究序列如何切换和复权。两者必须分层，不能把 provider
根合约返回的数据直接当作可审计的连续合约结果。

## 14. Crypto 和 Options 扩展

### 14.1 Crypto

新增 crypto 时复用 bars adapter，不修改 Studio 回测执行器：

```yaml
symbol: BTCUSDT
assetClass: crypto_spot
provider: binance
calendar: CRYPTO_24X7
session: all
```

需要额外处理：

- spot 与 perpetual 是不同 instrument；
- base/quote asset；
- mark/index/trade price 口径；
- funding rate 不是普通 OHLCV 字段；
- 24x7 gap 校验；
- UTC 日线边界；
- provider symbol 和平台 canonical symbol 映射。

如果策略需要 funding、mark price 或 open interest，应增加新的 dataset kind，不能塞入 `bars.v1` 的 `metadata` 字符串后让业务逻辑猜测。

### 14.2 Options

Options 分为三类数据，不能混为一个缓存：

1. underlying bars：继续使用现有 `bars.v1`；
2. option contract bars：可使用 bar adapter，但 symbol 必须是稳定的 canonical option contract id；
3. option chain/Greeks snapshot：使用新的 dataset kind 和 schema。

建议预留：

```text
options_chain.v1
options_greeks.v1
options_contract_bars.v1
```

期权链目录示例：

```text
cloud/data/studio-market-data/options_chain/option.us.SPY/2026/07/15/*.parquet
```

Options Catalog 还需记录：

- underlying；
- expiration；
- strike；
- right；
- multiplier；
- exercise style；
- OCC/local symbol；
- quote/trade/Greeks 来源；
- snapshot timestamp。

现有 Studio bar reader 不读取这些新目录。等 options workflow 需要历史链回放时，通过新的 `OptionsHistoryProvider` 接入，避免破坏当前 bars cache。

## 15. Cloud Platform 管理后台

### 15.1 页面位置

前端页面放在 `cloud/frontend` 的 Cloud Platform 管理后台，不放在
`frontend-studio`，也不放在本地主程序 `frontend`。

建议路由：

```text
/admin/operations/market-data
```

建议导航：

```text
Admin
  -> Operations
     -> Market Data
```

页面仅对 `platform_admin` 和 `platform_super_admin` 开放。写操作可进一步限制为
`platform_super_admin` 或带有 `market_data_admin` 权限的管理员。

### 15.2 页面整体布局

页面参考主程序 LTB 弹窗“缓存管理”标签页的布局和交互，但扩展为完整管理页面：

```text
┌──────────────────────────────────────────────────────────────┐
│ Market Data        服务状态  最近同步  存储容量   [刷新]      │
├──────────────────────────────────────────────────────────────┤
│ Symbols | Provider Routes | Connections | Cache | Schedules │
├──────────────────────────────────────────────────────────────┤
│ 当前标签页内容                                               │
└──────────────────────────────────────────────────────────────┘
```

页面顶部显示：

- `studio-market-data` 服务状态；
- MariaDB、共享存储、catalog 状态；
- provider ready/degraded 数量；
- ready/partial/blocked dataset 数量；
- 最近成功同步时间；
- 下一个定时任务；
- 总文件数、bar 数和缓存容量；
- Redis chunk key 数、内存占用、hit rate 和 eviction；
- 正在运行的 job 数量。

数据刷新规则：

- 首次打开时请求当前快照；
- 手动点击刷新可重新扫描；
- job、coverage、provider test 和 schedule 状态由后端 WebSocket/SSE 主动推送；
- 前端不得通过定时轮询刷新。

### 15.3 Symbols 标签页

用于维护 instrument、symbol 和 timeframe。

列表字段：

| 字段 | 说明 |
| --- | --- |
| Symbol | canonical symbol |
| Asset Class | futures/equity/ETF/crypto/options |
| Market/Exchange | US/CME/crypto exchange 等 |
| Timeframes | 当前启用的 timeframe chips |
| Provider Route | 实际匹配的 route |
| Dataset Status | ready/partial/stale/blocked |
| Coverage | 最早和最新完整时间 |
| Enabled | 是否允许创建新 dataset/run |

操作：

- 新增 symbol；
- 编辑 instrument metadata；
- 勾选 `5m/1h/1d` 或未来新增周期；
- 批量启用/停用 timeframe；
- 设置 symbol 级 provider override；
- retire symbol；
- 查看受影响 dataset；
- 对选中项执行 bootstrap、incremental、reconcile；
- 只清理物理缓存，不删除 catalog 和历史版本引用。

保存前由后端返回变更预览：

```json
{
  "datasetsToCreate": [],
  "datasetsToRetire": [],
  "schedulesAffected": [],
  "backfillRequired": true
}
```

### 15.4 Provider Routes 标签页

用于维护不同类型资产使用哪个 provider。

页面按路由优先级展示：

```text
Symbol Override
Asset Class + Market
Asset Class Default
```

可编辑：

- asset class；
- market/exchange；
- 可选 symbol override；
- provider connection；
- feed；
- session；
- adjustment；
- futures continuous-contract policy；
- priority；
- enabled；
- 生效时间。

保存时必须检查：

- provider capability 是否支持目标资产和 timeframe；
- connection 是否 ready；
- 是否会改变 dataset identity；
- 是否需要创建新 dataset version；
- 是否有正在运行的 ingestion job；
- 是否会使已启用 symbol 失去 provider route。

Provider route 更新不直接覆盖旧 Parquet。管理员需要创建、验证并发布新 dataset version 后才能切换 active pointer。

### 15.5 Connections 标签页

用于维护不同 provider 的连接配置。

页面结构：

```text
左侧 Provider Connection 列表
右侧 Connection 详情与 Capability
```

支持：

- 新建 connection；
- 选择 provider adapter type；
- base URL；
- key/secret/token write-only 输入；
- provider 特有配置；
- request timeout；
- concurrency/rate limit；
- enabled；
- 测试连接；
- 查看 capability；
- 查看最近测试时间和错误；
- 查看哪些 provider route 正在使用；
- 禁用未使用连接；
- rotate credential。

凭证展示：

```text
API Key: configured ••••8F2A
Secret: configured
```

前端永不获得完整 secret。测试连接的短暂结果使用右上角 toast；可持续查看的 capability、诊断和历史测试记录显示在详情面板中。

### 15.6 Cache 标签页

布局直接参考主程序 `MarketDataModal` 的 LTB 缓存管理标签页：

```text
左侧：Symbol 列表
右上：Timeframe tabs
右侧：年度日历覆盖图
右边缘或顶部：年份选择
底部：完整 / 不完整 / 无数据图例
```

日历状态扩展为：

| 状态 | 显示 |
| --- | --- |
| complete | 完整色块 |
| partial | 不完整色块 |
| missing | 无数据 |
| ingesting | 动画/处理中 |
| failed | 错误标记 |
| not_expected | 非交易日或非目标日期 |

选中 symbol/timeframe/year 后显示：

- dataset id/version；
- provider 和 policy；
- min/max timestamp；
- last complete bar；
- file count；
- bar count；
- size；
- gap count；
- 最近校验时间；
- 最近 ingestion run；
- manifest hash。
- Redis hot-cache 状态、命中次数和当前 key TTL。

操作按钮沿用 LTB 风格：

- `刷新缓存`：重新扫描选中范围；
- `Backfill`：对选中范围创建 bootstrap/repair job；
- `补齐最近数据`：运行 incremental；
- `检查缺口`：运行 reconcile；
- `重试失败`；
- `阻止新回测` / `恢复使用`；
- `删除选中缓存`：必须二次确认，默认只删除物理缓存并将 dataset 标记为 initializing/partial；
- `查看任务日志`。
- `清理 Redis 热缓存`：只清理选中 dataset 的可重建 shared chunk，不影响 query state。

Backfill 弹窗允许选择：

- symbol；
- timeframe；
- start/end；
- provider connection；
- job mode；
- concurrency；
- 是否发布；
- dry-run/preview。

执行前展示预计 dataset、目标月份和已有缓存覆盖，不允许由前端自行判断缺口。

### 15.7 Schedules 标签页

用于维护 watchdog 触发的定时任务。

列表字段：

| 字段 | 说明 |
| --- | --- |
| Name | schedule 名称 |
| Type | incremental/reconcile/repair/bootstrap |
| Cron | cron expression |
| Timezone | 调度时区 |
| Targets | dataset filter 摘要 |
| Desired | 管理服务中的 enabled/version |
| Watchdog | applied/out_of_sync/error |
| Next Run | watchdog 返回的下次运行时间 |
| Last Run | 最近触发和执行结果 |

支持：

- 新增和编辑；
- 启用/停用；
- cron 校验和下五次执行时间预览；
- 选择 asset class/symbol/timeframe；
- 设置 overlap、timeout、concurrency、retry；
- 保存草稿；
- 发布到 watchdog；
- 重新同步；
- 立即运行；
- 查看触发历史和关联 ingestion job；
- 删除未被系统保护的 schedule。

页面不得允许输入任意 URL 或 shell command。前端只提交结构化 schedule，后端根据 job type 生成固定的内部 watchdog action。

### 15.8 状态提示与权限

按钮点击、保存、测试连接、发布 schedule、创建 backfill 等短暂结果使用右上角 toast，默认 5 秒。

区分：

- provider 不支持 timeframe、coverage 不完整、route 冲突、cron 无效：warning/info toast；
- 网络异常、5xx、未捕获异常、服务代码错误：error toast，可提供调试信息和 issue 操作。

删除缓存、retire dataset、切换 active dataset version、删除 provider connection 等高影响操作必须二次确认，并展示影响范围。

## 16. 管理与内部接口

### 16.1 Cloud Admin API

Cloud Gateway/Platform 管理接口建议为：

```text
GET    /cloud/admin/studio-market-data/summary
GET    /cloud/admin/studio-market-data/instruments
POST   /cloud/admin/studio-market-data/instruments
PATCH  /cloud/admin/studio-market-data/instruments/{symbol}
POST   /cloud/admin/studio-market-data/instruments/batch-preview
POST   /cloud/admin/studio-market-data/instruments/batch-apply

GET    /cloud/admin/studio-market-data/provider-connections
POST   /cloud/admin/studio-market-data/provider-connections
PATCH  /cloud/admin/studio-market-data/provider-connections/{connectionId}
POST   /cloud/admin/studio-market-data/provider-connections/{connectionId}/test
POST   /cloud/admin/studio-market-data/provider-connections/{connectionId}/rotate-credential

GET    /cloud/admin/studio-market-data/provider-routes
POST   /cloud/admin/studio-market-data/provider-routes
PATCH  /cloud/admin/studio-market-data/provider-routes/{routeId}

GET    /cloud/admin/studio-market-data/datasets
GET    /cloud/admin/studio-market-data/datasets/{datasetId}
GET    /cloud/admin/studio-market-data/datasets/{datasetId}/coverage
POST   /cloud/admin/studio-market-data/datasets/{datasetId}/scan
POST   /cloud/admin/studio-market-data/datasets/{datasetId}/publish
POST   /cloud/admin/studio-market-data/datasets/{datasetId}/block
POST   /cloud/admin/studio-market-data/datasets/{datasetId}/retire
DELETE /cloud/admin/studio-market-data/datasets/{datasetId}/cache

POST   /cloud/admin/studio-market-data/jobs
GET    /cloud/admin/studio-market-data/jobs
GET    /cloud/admin/studio-market-data/jobs/{jobId}
POST   /cloud/admin/studio-market-data/jobs/{jobId}/cancel
POST   /cloud/admin/studio-market-data/gaps/{gapId}/retry

GET    /cloud/admin/studio-market-data/schedules
POST   /cloud/admin/studio-market-data/schedules
PATCH  /cloud/admin/studio-market-data/schedules/{scheduleId}
POST   /cloud/admin/studio-market-data/schedules/{scheduleId}/publish
POST   /cloud/admin/studio-market-data/schedules/{scheduleId}/trigger
DELETE /cloud/admin/studio-market-data/schedules/{scheduleId}
```

### 16.2 服务内部接口

Watchdog 和 Strategy Studio 使用独立的内部边界：

```text
POST /internal/ingestion/jobs/bootstrap/trigger
POST /internal/ingestion/jobs/incremental/trigger
POST /internal/ingestion/jobs/reconcile/trigger
POST /internal/ingestion/jobs/repair/trigger

GET  /internal/catalog/datasets
GET  /internal/catalog/datasets/{datasetId}/coverage
GET  /internal/catalog/run-constraints

POST   /internal/data-queries
GET    /internal/data-queries/{queryId}
POST   /internal/data-queries/{queryId}/chunks:next
POST   /internal/data-queries/{queryId}/lease:renew
DELETE /internal/data-queries/{queryId}

GET  /internal/schemas
GET  /internal/schemas/{logicalSchemaVersion}
```

所有接口：

- 管理接口只允许平台管理员；
- 内部接口只允许可信 service secret；
- 不向普通 Studio UI 返回 provider 凭证；
- 记录 audit event；
- 长任务返回 job id，由后端推送状态；
- 前端不得轮询任务状态。

建议事件：

```text
studio.market_dataset.bootstrap.started
studio.market_dataset.ingest.completed
studio.market_dataset.ingest.partial
studio.market_dataset.gap.detected
studio.market_dataset.gap.resolved
studio.market_dataset.published
studio.market_dataset.blocked
studio.market_provider.connection.tested
studio.market_provider.route.updated
studio.market_schedule.published
studio.market_schedule.out_of_sync
```

## 17. 配置建议

正式业务配置保存在 `studio-market-data` 所属 MariaDB 表中，并通过 Cloud Platform 管理后台维护：

- instruments/symbols；
- timeframes；
- provider connections；
- provider routes；
- dataset policies；
- schedules；
- retention 和 job policy。

可以提供只用于首次安装的 seed 文件：

```text
config/studio_market_data_catalog.seed.yaml
```

seed 只在数据库为空时导入，后续不作为实际配置来源，避免页面修改与文件配置相互覆盖。

环境变量只保存服务启动所需的部署级信息：

```text
STUDIO_MARKET_DATA_SERVICE_PORT
STUDIO_MARKET_DATA_BASE_PATH
STUDIO_MARKET_DATA_REDIS_URL
STUDIO_MARKET_DATA_REDIS_CHUNK_PREFIX
STUDIO_MARKET_DATA_REDIS_CHUNK_TTL_SECONDS
STUDIO_MARKET_DATA_REDIS_QUERY_TTL_SECONDS
STUDIO_MARKET_DATA_REDIS_MAX_CHUNK_BYTES
STUDIO_MARKET_DATA_QUERY_MAX_PRIMARY_ROWS
STUDIO_MARKET_DATA_QUERY_MAX_TOTAL_ROWS
STUDIO_MARKET_DATA_QUERY_MAX_UNCOMPRESSED_BYTES
STUDIO_MARKET_DATA_MARIADB_URL
STUDIO_MARKET_DATA_CREDENTIAL_ENCRYPTION_KEY
STUDIO_MARKET_DATA_SECRET_STORE_URL
STUDIO_MARKET_DATA_WATCHDOG_URL
STUDIO_MARKET_DATA_CLOUD_SERVICE_SHARED_SECRET
STUDIO_MARKET_DATA_BOOTSTRAP_CONCURRENCY
STUDIO_MARKET_DATA_GAP_RETRY_LIMIT
```

Provider credential 可以由管理员页面写入加密字段或 secret store。不得要求管理员为每个 provider 手工增加新的环境变量并重启服务。

## 18. 与当前 Cloud Platform 约束的关系

当前 Cloud Platform 默认允许 20 个资产和多个 timeframe。实施本方案后：

- `assetLimit` 可继续保留为产品限制；
- `allowedAssets` 来自 catalog 中启用且至少有一个 ready dataset 的 symbol；
- `allowedTimeframes` 初期只返回 `5m / 1h / 1d`；
- `dateRange` 不再使用所有文件的全局最小/最大日期冒充每个组合都可用；
- 前端应按 `symbol + timeframe` 查询实际 coverage；
- 每日 `refresh_studio_run_constraints` 应改为读取 Dataset Catalog，而不是只扫描文件名。

全局 date range 仅适合 UI 默认值，不能代替 run 创建时的精确 coverage 校验。

## 19. Cloud Studio 修改计划

本节描述对当前仓库的具体修改范围。新数据服务负责市场数据业务，
Cloud Platform 负责管理员入口和网关边界，Strategy Studio 只作为数据消费者。
三者禁止通过代码目录互相直接依赖，跨服务只使用版本化协议。

### 19.1 新增 Studio Market Data 服务

新增独立目录：

```text
cloud/backend/src/cloud_market_data/
├── application.py
├── config.py
├── schemas.py
├── repository.py
├── admin_api.py
├── internal_api.py
├── query_api.py
├── catalog/
├── providers/
├── ingestion/
├── storage/
├── query/
├── redis_delivery/
├── corporate_actions/
├── futures_contracts/
└── events/
```

主要职责：

- `catalog`：instrument、timeframe、dataset、provider route 和版本管理；
- `providers`：统一 adapter interface、连接测试、限流和 provider 错误分类；
- `ingestion`：五年 bootstrap、每日增量、gap repair 和发布工作流；
- `storage`：兼容当前月度 Parquet、manifest、sidecar 和对象存储提交；
- `query`：coverage、query session、cursor、chunk projection 和有界读取；
- `redis_delivery`：Arrow/MessagePack 编码、Redis key/stream、lease 和清理；
- `corporate_actions`：拆股、合股、现金股息、factor set 和复权 view；
- `futures_contracts`：合约日历、最近到期合约解析、连续合约 segment；
- `events`：向 Cloud Gateway/管理页面主动推送 job、coverage 和 cache 状态变化。

服务初始端口建议使用 `8116`，并完成：

- `cloud/scripts/run/market_data.sh` 的 dev/check 启动；
- `cloud/.env.example` 中的服务配置；
- `cloud/docker/docker-compose.cloud-platform.yml` 服务定义；
- Cloud Gateway 内部服务发现和健康检查；
- watchdog 可调用的固定 internal action allowlist。

服务代码不得直接依赖 `cloud/backend/src/strategy_studio_service` 或 Cloud Platform 实现。
共享 DTO、签名 cursor、Redis envelope 和 Arrow schema 放在 `packages/ati-shared-sdk/src/ati_shared_sdk/common` 的
独立协议模块中。

### 19.2 Cloud 数据库修改

在云平台唯一初始化 schema
`cloud/data/cloud_platform.sql` 中增加 Studio Market Data 所属表，至少包括：

```text
studio_md_instruments
studio_md_timeframes
studio_md_provider_connections
studio_md_provider_routes
studio_md_datasets
studio_md_dataset_versions
studio_md_dataset_files
studio_md_dataset_coverage
studio_md_ingestion_jobs
studio_md_ingestion_chunks
studio_md_gaps
studio_md_schedules
studio_md_schedule_revisions
studio_md_corporate_actions
studio_md_adjustment_factor_sets
studio_md_future_contracts
studio_md_future_segments
studio_md_audit_events
```

其中：

- provider secret 只保存 encrypted reference/secret-store reference；
- dataset identity 包含 provider、feed、session、adjustment、calendar 和
  futures policy；
- futures contract 表保存 root、真实合约、expiration、provider identity 和
  calendar version；
- ingestion chunk 保存 `referenceAt` 和解析出的最近到期合约；
- corporate action 与 factor set 分离，复权重算创建新 version；
- schedule 使用 revision + published revision，支持审核和回滚；
- 删除 symbol/dataset 使用 `retired_at`，不物理删除旧 run 依赖记录。

该变更不写入已废弃的 MariaDB 初始化文件，也不写入本地主程序
`data/algo_trader.sql`。

### 19.3 Cloud Platform 与 Gateway 修改

当前 Cloud Platform 中扫描 `data/market-data` Parquet 文件推导 Studio
约束的逻辑需要移除。修改计划：

- 将 `cloud/backend/src/cloud_platform/state.py` 中基于目录和文件名扫描的
  Studio asset/dateRange 计算改为调用 Dataset Catalog 摘要接口；
- `allowedAssets` 只包含至少一个 ready dataset 的启用 instrument；
- run 创建时仍由 Strategy Studio 对每个 `symbol + timeframe + range`
  执行精确 coverage 校验，不能只相信全局摘要；
- 在 Cloud Gateway 增加 `/cloud/admin/studio-market-data/*` 管理代理；
- 在 Cloud Gateway 增加 Strategy Studio 到 Data Query API 的内部路由；
- 管理接口校验 `platform_admin/platform_super_admin`；
- 内部 query、watchdog action 和事件订阅使用 service identity，不暴露
  `8116` 给浏览器或外部系统；
- provider 凭证、完整连接参数和内部 Redis key 不进入普通业务 API。

管理动作必须写审计日志，并携带 `correlation_id`、操作者、变更前后摘要和
目标资源版本。

### 19.4 Cloud 管理前端修改

管理页面位于 `cloud/frontend`，新增路由：

```text
/admin/operations/market-data
```

新增页面、API client 和以下标签页组件：

- Symbols
- Provider Routes
- Connections
- Cache
- Schedules

Cache 标签页参考主程序 LTB 弹窗缓存管理标签页的布局和交互，但不得直接复制
其本地文件业务逻辑。页面只展示后端返回的 catalog、coverage、gap、Redis
和 job projection。

前端职责限制为展示、表单收集和轻量格式化：

- symbol/timeframe 增删、provider route 和复权/合约 policy 的业务校验由后端完成；
- 表格排序参数传给后端，由后端在全量结果上排序后分页；
- job 和 cache 状态由后端 WebSocket/SSE 主动推送，不使用轮询；
- 保存、测试连接、触发任务、发布计划等短操作使用右上角 5 秒 toast；
- 可解释的 validation issue 使用 warning/info toast；
- 网络、5xx 或程序异常才使用 error toast；
- secret 编辑使用只写字段，页面永不回显明文。

### 19.5 Strategy Studio 后端修改

Strategy Studio 当前在
`cloud/backend/src/strategy_studio_service/backtest_runner.py` 和
`cloud/backend/src/strategy_studio_service/simulation_runner.py` 中直接创建
`HistoricalDataProvider` 读取 Parquet。改造后：

1. 新增内部 `StudioMarketDataClient`；
2. run 创建时先解析 dataset dependency 并验证 coverage；
3. 创建 Data Query Session；
4. 逐 chunk 消费 `inline`、`redis_ref` 或 `redis_stream_ref`；
5. 每次只把执行当前窗口、warmup 和跨 chunk 状态所需数据放入内存；
6. 消费完成后 ack/release Redis lease；
7. run artifact 固化 dataset version、manifest hash、query fingerprint、
   contract/factor version 和实际 coverage。

具体修改点：

- `backtest_schemas.py`：将 `rootPath` 从正式执行协议中移除，新增
  dataset/query/delivery 相关字段；
- `backtest_runner.py`：替换 `HistoricalDataProvider`，保留一个逻辑 run、
  一个连续 replay state 和多个数据 chunk；
- `simulation_runner.py`：替换直接文件读取，模拟任务也按相同 query session
  分批消费，不一次载入完整区间；
- `application.py/config.py`：增加数据服务 URL、service credential、
  Redis consumer 限制、chunk rows/bytes 和 timeout；
- backtest/simulation repository：保存数据版本、复权 policy、futures
  contract resolution summary 和 query diagnostics；
- 错误映射：coverage 不足、dataset blocked、Redis lease 过期和 schema
  不兼容返回明确业务错误，不允许自动退回本地 Parquet。

不保留 legacy reader。生产和测试的正式 run 路径都不得在 Data Query API
失败后自行读取 `data/market-data`。

### 19.6 Futures 接入修改

新增 futures contract resolver，并把主程序 backfill 规则提取为可复用、
有单元测试的公共 domain helper，避免 Cloud 端复制后逐渐漂移：

- 指数期货：季度月第三个周五，按 `chunk.end` 选择最近到期合约；
- `iter_future_chunk_ranges`：到期边界切分语义保持一致；
- 非指数期货：从 provider/exchange contract calendar 选择最近真实到期日；
- explicit expiry override：仅管理员修复任务可用，必须审计；
- provider qualification：把 `YYYYMM` 解析为实际 contract id/local symbol；
- contract sidecar：记录 expiration 和每个 chunk 的 source contract；
- continuous builder：在已解析真实合约之上生成 roll segment 和调整因子。

需要覆盖的关键测试：

- 第三个周五之前、当天和之后；
- 12 月到下一年 3 月；
- chunk 正好结束在到期边界；
- 一个请求区间跨多个季度到期日；
- explicit override；
- provider qualification 与 catalog route 不一致；
- `MGC/MCL` 使用 provider 合约日历且不走指数公式；
- 找不到可验证到期合约时 job 进入 `blocked`。

### 19.7 Watchdog 修改

`service-watchdog` 增加动态 schedule store 和 reconciliation API，但职责保持为
“按已发布计划触发固定 HTTP action”：

- schedule create/update/pause/publish/trigger；
- revision、时区、next fire time、last fire time 和结果状态；
- 服务重启后从持久化 state 恢复；
- 防重复触发的 execution id 和 idempotency key；
- 只允许调用预注册的 `studio-market-data` internal endpoints；
- 不接受页面提交 shell command、容器名或任意 URL；
- watchdog 不执行 provider 拉取和 Parquet 写入业务逻辑。

数据服务接到触发后创建 ingestion job 并立即返回；实际进度通过事件推送更新
管理页面。watchdog 只记录触发是否成功，不等待五年 backfill 完成。

### 19.8 Redis 与共享协议修改

在 `packages/ati-shared-sdk/src/ati_shared_sdk/common` 新增版本化协议：

```text
market_data_query/
├── models.py
├── cursor.py
├── envelope.py
├── arrow_schema.py
└── redis_keys.py
```

协议必须覆盖：

- query request/session/chunk/cursor；
- dataset/factor/contract version；
- `inline / redis_ref / redis_stream_ref`；
- content type、compression、row count、byte size 和 checksum；
- lease、ack、expiresAt 和 consumer scope；
- bars、corporate action attributes、futures contract attributes 和未来
  option dataset kind。

Strategy Studio 和 Studio Market Data 分别依赖共享协议，不互相导入业务代码。

### 19.9 测试与上线顺序

建议按以下顺序实施：

| 步骤 | 修改 | 上线门槛 |
|---|---|---|
| 1 | 新服务、catalog、schema、兼容 Parquet writer | 现有 60 个 dataset 可登记并校验 |
| 2 | futures resolver、stock action/factor 和 sidecar | 到期/拆股/合股专项测试通过 |
| 3 | Query API、Redis delivery、共享 consumer | 有界内存、checksum、lease 测试通过 |
| 4 | Strategy Studio backtest 迁移 | 同一 bars 的交易结果 parity 通过 |
| 5 | Strategy Studio simulation 迁移 | 连续 replay、跨 chunk 状态 parity 通过 |
| 6 | Cloud Gateway、管理后台、事件推送 | 权限、分页排序、toast、无轮询验收通过 |
| 7 | Watchdog 动态计划 | 重启恢复、幂等触发和审计通过 |
| 8 | 五年 bootstrap 和每日增量 | 60 个 dataset ready，gap 阈值达标 |
| 9 | 禁用生产 direct-Parquet 路径 | 监控期内无 fallback 依赖 |

测试范围至少包括：

- repository/schema migration；
- provider adapter contract；
- 时间边界、market calendar 和 UTC；
- chunk rows/bytes 双限额；
- Redis inline/ref/stream、TTL、lease、并发和 checksum；
- 五年数据下 worker 峰值内存；
- stock split/reverse split 的 qfq/hfq 重算；
- futures 最近到期合约与 continuous segment；
- provider correction 后的不可变版本和复现；
- Cloud 管理权限、secret 不回显、后端排序分页和主动推送；
- watchdog 重复触发、错过触发和服务重启恢复。

## 20. 实施阶段

### Phase 1：Catalog 和新目录写入

- 新增独立 `cloud/backend/src/cloud_market_data` 服务、Cloud 环境配置、
  启动脚本和 cloud compose service。
- 通过 Cloud Gateway 注册服务，增加管理员和内部 service-secret 边界。
- 建立 instrument/dataset catalog。
- 固定初始 20 symbols 和 `5m/1h/1d`。
- 实现 provider adapter 协议。
- 实现标准 bar 校验和月度 Parquet writer。
- 建立 logical schema registry、manifest 和 attribute sidecar contract。
- 第一阶段保持七字段 Parquet 物理 schema 不变。
- 建立 dataset coverage 和 ingest run 表。

### Phase 2：统一查询与 Redis 交付

- 实现 catalog、coverage 和 Data Query API。
- 实现 query session、签名 cursor、chunk 双重上限和 lease。
- 实现多 timeframe chunk 对齐、warmup 和 context watermark。
- 实现 Arrow IPC/MessagePack 编码。
- 实现 Redis query/shared chunk cache、TTL、ACL 和 single-flight。
- backtest runner 改为消费 Query API，不再直接读取 Parquet。
- simulation runner 改为分批消费 Query API，不再一次加载整个窗口。
- 保持一个逻辑 run 和连续 replay session。

### Phase 3：Cloud Admin 页面

- 在 `cloud/frontend` 新增 `/admin/operations/market-data`。
- 实现 Symbols、Provider Routes、Connections、Cache、Schedules 标签页。
- Cache 标签页复用 LTB 的 symbol/timeframe/year/calendar 交互。
- 展示 Redis hot-cache 状态、命中率、容量和清理动作。
- 实现连接测试、变更预览、backfill 弹窗和右上角 toast。
- 接入 WebSocket/SSE 任务进度，禁止轮询。

### Phase 4：五年初始化

- 为 60 个 dataset 生成 bootstrap jobs。
- 分批拉取并发布 ready dataset。
- 对 futures continuous policy 做专项验证。
- 对每个 dataset 执行读取 smoke test。
- Studio UI 只开放已 ready 的组合。

### Phase 5：Watchdog 定时任务

- 为 watchdog 增加受保护的动态 scheduled-job 配置/reconciliation 接口。
- 管理页面可以保存、发布、暂停、立即运行和检查同步状态。
- watchdog 只触发固定的 `studio-market-data` 内部 HTTP action。
- 实现 overlap merge。
- 实现最近 14 天 gap reconciliation。
- 增加 stale/partial/blocked 状态和告警。
- Cloud Platform 约束改为读取 catalog。

### Phase 6：可复现版本

- 建立 manifest 和文件 hash。
- backtest/simulation 保存 dataset version、query fingerprint、schema/attribute version。
- 对象存储启用 version retention 或 immutable prefix。
- 支持 provider correction 后重跑对比。

### Phase 7：扩展资产

- 接入 crypto adapter 和 24x7 calendar。
- 按需求增加 symbol/timeframe，不要求全市场同步。
- 设计并实现 options chain/Greeks 专用 schema 和 provider。
- 增加 stock adjustment view、corporate action 和 contract attribute projection。

## 21. 验收标准

### 21.1 服务边界

- 存在独立 `studio-market-data` 后端服务；
- Strategy Studio Service 和 Cloud Platform 不实现 provider adapter、采集或 Parquet 写入；
- run/backtest/simulation 不直接访问 Parquet 或共享存储路径；
- 服务通过 Cloud Gateway 和 Cloud 服务发现接入；
- 管理接口、内部 watchdog 接口和 Studio 只读接口权限隔离；
- provider 不可达时已有缓存仍可读取，但 ingestion 状态明确 degraded/failed。

### 21.2 管理后台

- 页面位于 `cloud/frontend` 的 `/admin/operations/market-data`；
- 支持 symbol 和 timeframe 的新增、编辑、停用和 retire；
- 支持 asset class/symbol 到 provider connection 的路由维护；
- 支持 provider connection、凭证写入、连接测试和 capability 查看；
- Cache 页面具有 LTB 风格的 symbol 列表、timeframe tabs、年度日历和状态图例；
- 支持刷新、Backfill、增量、缺口检查、重试、阻止使用和缓存删除；
- 支持 schedule 保存、发布、暂停、立即运行和 watchdog 同步状态查看；
- 运行状态由后端主动推送，前端没有轮询。

### 21.3 数据范围

- catalog 中存在 20 个初始 symbol；
- 每个启用 symbol 有 `5m/1h/1d` 三个 dataset；
- ready dataset 覆盖目标五年范围或明确记录 provider 可用起点；
- Studio 不展示未 ready 的组合。

### 21.4 格式兼容

- Cloud 文件位于
  `cloud/data/studio-market-data/bars/<instrumentId>/bar_<timeframe>`；
- `data/market-data` 不导入、不迁移，也不作为生产或测试正式查询 fallback；
- 文件名为月度命名；
- 第一阶段七字段 physical schema 保持兼容；
- logical schema registry 已建立；
- corporate action、adjustment、contract expiry 等属性有明确 sidecar/schema 扩展位置；
- raw 与 adjusted 数据不会相互覆盖；
- 拆股和合股使用同一 share-ratio factor 模型，并分别通过 `r > 1`、`0 < r < 1` 验证；
- 多 timeframe workflow 能分别加载 `5m/1h/1d`。

### 21.5 统一查询与分批

- backtest 和 simulation 通过 Data Query API 获取数据；
- 单个 query 冻结 dataset/schema/attribute version；
- 每个 chunk 同时受 row count 和 byte size 限制；
- cursor 不透明、签名、幂等且有 TTL；
- 多周期 chunk 按最大 timeframe 边界对齐；
- 第一个 chunk 提供 warmup，后续提供增量 context；
- 一个逻辑 run 跨 chunk 保留 replay/position/indicator 状态；
- 五年数据不会在一次接口调用中全部返回或一次加载到 worker 内存。

### 21.6 Redis 缓存与引用

- 支持 `inline/redis_ref/auto` delivery mode；
- Redis 默认使用 Arrow IPC 或 MessagePack，不以 JSON 作为大块默认格式；
- Redis key identity 包含 dataset/schema/adjustment/attribute/projection version；
- key 有 TTL、lease、容量限制和清理机制；
- consumer 使用受限 ACL，浏览器不能访问 Redis；
- 相同 chunk 构建使用 single-flight，避免 cache stampede；
- Redis 不可用或数据校验失败时返回明确状态，不伪造成功；
- Redis 不是持久化 source of truth。

### 21.7 增量与 Watchdog

- 每日任务能补入最近完整交易日；
- 重跑同一窗口不产生重复 bar；
- 跨月时能正确更新两个目标月；
- provider correction 能覆盖同 timestamp 的旧值；
- 近期缺口会生成 gap 并自动修复；
- partial 数据不会被发布为 complete。
- 定时任务实际由 watchdog 触发；
- 管理页面配置与 watchdog applied state 可对比；
- watchdog 不同步时显示 `out_of_sync`；
- schedule 只能生成固定内部 HTTP action，不能执行管理员输入的命令。

### 21.8 审计与复现

- 每个 run 能查询其 dataset id/version；
- manifest 能定位当时使用的文件及 hash；
- provider、feed、adjustment、session、calendar、adapter version 可追踪；
- provider 切换不会污染原 dataset；
- 旧 run 在 retention 周期内可重新读取相同数据版本。
- query fingerprint、logical schema、adjustment 和 attribute version 可追踪。
- 合股产生的零碎股、cash-in-lieu、订单调整和成本调整有独立 ledger/audit 记录。

### 21.9 扩展性

- 新增 symbol 只修改 catalog 并运行 bootstrap；
- 删除 symbol 使用 retire，不破坏旧 run；
- 新增 timeframe 不修改 Studio runner 核心逻辑；
- 新增 provider 通过 adapter 注册；
- crypto 和 options 使用明确的 asset class/dataset kind，不与现有 bars 数据混写。

### 21.10 Futures 合约到期

- 指数期货历史 chunk 以 `chunk.end` 为参考选择不早于该时间的最近季度合约；
- 第三个周五之前、当天、之后及跨年用例与主程序 backfill 结果一致；
- 历史回填不混用实盘“到期前提前 rollover”语义；
- `MGC/MCL` 等非指数期货从 provider/exchange contract calendar 选择最近真实到期日；
- 单个 chunk 不跨越适用的合约到期边界；
- 每个 chunk manifest 可定位 `referenceAt`、contract month、实际 expiration 和 provider contract id；
- 无法解析或验证合约时 dataset/job 为 `blocked`，不会静默使用当前合约或错误公式；
- continuous dataset 的每个 segment 可追溯到明确的源合约、rollAt 和 adjustment factor。

## 22. 最终决策摘要

1. 使用独立的 `studio-market-data` 后端服务实现全部配置、采集、校验、缓存和任务管理。
2. 管理页面位于 Cloud Platform 管理后台，不放在 Strategy Studio 前端。
3. 页面提供 Symbols、Provider Routes、Connections、Cache、Schedules 五个标签页。
4. Cache 标签页复用主程序 LTB 缓存管理的 symbol/timeframe/year/calendar 布局与交互。
5. 管理员可以维护 symbol、timeframe、asset class provider route 和 provider 连接配置。
6. Provider 凭证加密或存入 secret store，读取接口永不返回明文。
7. 定时任务配置在页面维护，实际触发统一由 `service-watchdog` 执行。
8. Watchdog 只执行固定内部 HTTP action，不接受页面输入的 shell command。
9. Parquet 继续作为第一阶段持久化格式，但不再由 run/backtest/simulation 直接读取。
10. 所有任务统一通过 Data Query API 和有界 Query Session/Chunk 获取数据。
11. 分批语义参考当前回测虚拟分片：一个逻辑 run、多个对齐 chunk、一个连续 replay session。
12. 单个接口响应受 row count 和 byte size 双重限制，五年数据不会一次返回或一次加载进 worker 内存。
13. 大数据块支持返回 Redis key reference，默认使用 Arrow IPC/MessagePack，减少 JSON 开销。
14. Redis 只作为可重建热缓存和内部数据交换层，具有 TTL、lease、ACL、容量限制和 single-flight。
15. 月度文件名和七字段 physical schema 第一阶段保持兼容；Cloud 管理存储
    使用独立的 `instrumentId/timeframe` 目录，不延续主程序的
    `timeframe/symbol` 顺序；旧数据不迁移、不导入。
16. 同时建立 logical schema registry、attribute sidecar 和 query projection，为股票拆股、合股、其他 corporate action、合约过期及连续合约 segment 做准备。
17. raw 和 adjusted 数据使用不同 dataset/view/version，不允许覆盖或混写。
18. Parquet 不再依赖人工提前准备，而由独立服务的 ingestion jobs 自动生成和维护。
19. 初期只维护 20 个规划资产和 `5m/1h/1d`，共 60 个目标数据集。
20. 首次执行五年 bootstrap，之后每天执行带重叠窗口的增量同步。
21. 每日和每周任务基于市场日历检查缺口，不以简单自然日判断完整性。
22. provider、feed、复权、session、期货连续合约规则进入 dataset identity。
23. Studio 查询路径只读已发布数据，不直接访问外部 provider，也不做静默 fallback。
24. 每个 run 固化 dataset、manifest、query fingerprint、schema 和 attribute version。
25. Crypto、Options 和未来其他 dataset kind 复用 query session/cursor/delivery 协议。
26. 股票前/后复权统一覆盖拆股与合股；合股零碎股使用可审计的 `cash_in_lieu` 或 `preserve_fractional` policy。
27. 指数期货历史回填沿用主程序 backfill 语义：以每个 `chunk.end` 为参考，选择不早于该时间的最近季度到期合约。
28. 非指数期货使用 provider/exchange 合约日历选择最近真实到期日，禁止套用指数期货第三个周五公式。
29. Cloud Studio 按新数据服务、Cloud 数据库、Gateway、管理前端、Strategy Studio runner、watchdog 和共享 Redis/query 协议分阶段改造。

## 23. 实施落点

当前实现按本文边界落在以下位置：

```text
cloud/backend/src/cloud_market_data/       独立数据服务、provider、query、Redis、复权
cloud/frontend/src/components/
  MarketDataAdminPage.tsx                  Cloud 管理后台五标签页
cloud/backend/src/cloud_gateway/routes/
  proxy.py                                 管理入口经 Cloud Gateway 转发
cloud/data/cloud_platform.sql              Cloud Catalog/Job/Schedule/Action/Contract 表
cloud/docker/docker-compose.cloud-platform.yml
                                            Cloud 服务与 watchdog 部署
cloud/backend/src/strategy_studio_service/
  market_data_query_client.py              Arrow/Redis key 分批消费客户端
  workflow_engine.py                       Cloud Studio run 查询适配
  backtest_runner.py                       回测统一查询
  simulation_runner.py                     模拟统一查询
tools/service_watchdog.py                  Redis 动态 schedule 加载与 applied 状态
```

实施约束保持如下：

- 新服务只使用 `cloud/data/studio-market-data`；
- 不扫描、导入、迁移或回退到主程序 `data/market-data`；
- Parquet 目录固定为
  `bars/<instrumentId>/bar_<timeframe>`；
- raw OHLCV 月文件保持兼容字段，corporate action 和 futures contract
  segment 独立版本化；
- `qfq_split` 使用最新已生效拆股/合股事件，因此新事件会改变此前全部
  历史投影；raw 文件不重写；
- Query Session、page cache、content-addressed Arrow payload 和 lease
  使用 Cloud Redis，并允许消费者直接取得 Redis key；
- run/backtest/simulation 不再自行打开 Cloud Parquet 文件。
