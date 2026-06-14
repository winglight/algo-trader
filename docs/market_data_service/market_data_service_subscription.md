# Market Data 服务订阅与数据处理实现说明

## 1. 目标
- 将 Demo 中的 DOM/行情处理逻辑服务化，提供统一的订阅生命周期管理。
- 支持多品种细粒度配置（深度行数、推送频道、节流参数），并与 Redis 推送规范对齐。
- 提供可复用的异步接口，后续可在独立服务或主程序中集成。

## 2. 核心组件
### 2.1 `MarketDataService`
- 位于 `src/market_data/service.py`，负责：
  - 基于 `MarketDataSubscription` 创建或更新订阅，封装 K 线、DOM 与实时价格流的异步任务。
  - 统一 Redis 发布渠道，支持频道前缀、K 线/DOM/Ticker 分离的推送通道，同时将最新快照聚合为统一的 `snapshots` 缓存，供 REST 查询或健康检查直接读取。
  - 在订阅启动阶段先拉取历史 K 线/DOM 快照，触发一次性落盘与首批 Redis 推送，再开启持续监听。
  - 内建节流与自动重连控制，防止高频事件淹没消息通道，并在订阅被动停止时自动按照策略重试。
- 与 `IBAsyncClient` 解耦，通过 `ib_client_factory`/`contract_resolver` 参数完成依赖注入，便于测试；同时通过注入的 `ParquetPersistenceWorker` 将流式数据写入本地目录。

### 2.2 `MarketDataSubscription`
- 位于 `src/market_data/config.py`，描述单个标的的订阅需求：
  - 支持设置深度行数、是否启用 DOM/Ticker、频道名称、节流与重启策略。
  - `metadata` 字段允许在推送中附带额外上下文（如交易所、策略标签）。
  - `subscription_id` 与订阅的 `symbol` 保持一致，便于各模块直接按品种引用订阅。
  - 若已知 IB 合约 ID，可在请求中填写 `contract` 描述或在 `metadata` 内提供 `con_id`（`conId` 同样支持），服务将直接使用该合约跳过资格确认流程。

### 2.3 Redis 推送结构
- DOM 推送包含：`bids`/`asks` 级别列表、最佳价、价差、累计量、交易所元数据、时间戳、元数据等字段，并带上由 `IB.reqMktDepthExchanges()` 获取的交易所附加信息。
- Ticker 推送包含：买/卖价及对应委托量、最新价、最新成交量、收盘价、当日开高低、总成交量、价差与中间价等字段；所有字段均来自 `pendingTickersEvent` 聚合后的最新值，保持与实时订阅一致。
- K 线推送包含：`open/high/low/close/volume/count/wap` 等字段，并附加订阅的 `timeframe` 和来自历史批次的首个时间戳。
- 三类推送均附带 `subscription_id` 与订阅元数据，便于前端或下游服务进行匹配与持久化。

### 2.4 `ParquetPersistenceWorker`
- 位于 `src/market_data/persistence.py`，在服务启动时作为后台任务运行：
  - `enqueue_bars()`/`enqueue_dom()` 接收实时或历史批次的数据，并根据 `symbol` 与日历分区写入 `<symbol>/<YYYY>/<MM>/<DD>` 目录，根路径默认为 `data/market-data/<timeframe>` 与 `data/market-data/dom`。
  - 内部使用可配置的批量大小与 flush 周期（默认 200 条、5 秒）聚合写入，避免在订阅协程内阻塞。
  - 写入失败时记录日志并自动跳过当前批次，确保订阅推送不会被中断；服务关闭时会 flush 并关闭底层 Parquet Writer。

### 2.5 配置注入
- `MarketDataServiceSettings.persistence` 控制是否启用落盘、目录位置、批量/队列大小等参数，可通过环境变量 `MARKET_DATA_PERSISTENCE_*` 配置。
- 在 FastAPI 生命周期（`src/market_data/resources.py`）中实例化 `ParquetPersistenceWorker` 并传入 `MarketDataService`，服务关闭时自动调用 `shutdown()` 确保数据 flush 完成。

## 3. 配置与环境变量
- `MarketDataServiceSettings` 提供默认通道名、节流参数、重启策略与落盘配置等基础项。
- 支持以下环境变量（位于 `load_market_data_settings`）：
  - `MARKET_DATA_REDIS_DOM_CHANNEL`
  - `MARKET_DATA_REDIS_TICKER_CHANNEL`
  - `MARKET_DATA_REDIS_BAR_CHANNEL`
  - `MARKET_DATA_REDIS_CHANNEL_PREFIX`
  - `MARKET_DATA_DEFAULT_DEPTH_ROWS`
  - `MARKET_DATA_DOM_THROTTLE_SECONDS`
  - `MARKET_DATA_PRICE_THROTTLE_SECONDS`
  - `MARKET_DATA_BAR_THROTTLE_SECONDS`
  - `MARKET_DATA_AUTO_RESTART`
  - `MARKET_DATA_RESTART_DELAY_SECONDS`
  - `MARKET_DATA_DEFAULT_BAR_SIZE`
  - `MARKET_DATA_DEFAULT_BAR_DURATION`
  - `MARKET_DATA_DEFAULT_BAR_WHAT_TO_SHOW`
  - `MARKET_DATA_DEFAULT_BAR_USE_RTH`
  - `MARKET_DATA_PERSISTENCE_ENABLED`
  - `MARKET_DATA_PERSISTENCE_BASE_PATH`
  - `MARKET_DATA_PERSISTENCE_BARS_SUBDIR`
  - `MARKET_DATA_PERSISTENCE_DOM_SUBDIR`
  - `MARKET_DATA_PERSISTENCE_FLUSH_INTERVAL_SECONDS`
  - `MARKET_DATA_PERSISTENCE_MAX_BATCH_SIZE`
  - `MARKET_DATA_PERSISTENCE_MAX_QUEUE_SIZE`

## 4. REST 接口请求与响应示例

### `POST /market/subscription/start`

`bars` 订阅必须显式提供 `bar_timeframe`。兼容旧调用时，接口会先把 `bar_interval`
归一为 `bar_timeframe`；归一后仍缺失 timeframe 的请求必须返回 422，不能创建订阅。
`metadata.timeframe` 只用于订阅者诊断和旧状态只读修复，不能作为新建 bars 订阅的兜底输入。

**请求体示例**

```json
{
  "subscription_id": "MNQ|bar_1s",
  "owner_id": "dashboard",
  "symbol": "MNQ",
  "sec_type": "FUT",
  "exchange": "CME",
  "currency": "USD",
  "local_symbol": "MNQH4",
  "enable_dom": true,
  "enable_ticker": true,
  "enable_bars": true,
  "bar_timeframe": "bar_1s",
  "dom_throttle_seconds": 0.1,
  "ticker_throttle_seconds": 0.25,
  "bar_throttle_seconds": 1.0,
  "metadata": {
    "timeframe": "bar_1s"
  }
}
```

**响应体示例**

```json
{
  "subscription_id": "MNQ",
  "status": "created",
  "stop_allowed": true,
  "symbol_state": {
    "symbol": "MNQ",
    "sec_type": "FUT",
    "exchange": "CME",
    "currency": "USD",
    "local_symbol": "MNQH4",
    "simplified": "MNQH4"
  },
  "snapshots": {
    "ticker": {
      "stream": "ticker",
      "status": "ok",
      "subscription_id": "MNQ",
      "symbol": "MNQ",
      "timestamp": "2024-03-01T00:00:02Z",
      "payload": {
        "last": 17504.0,
        "bid": 17503.5,
        "ask": 17504.5,
        "mid_price": 17504.0,
        "spread": 1.0,
        "volume": 8.0
      },
      "features": {
        "price_scale": 0.5
      }
    },
    "dom": {
      "stream": "dom",
      "status": "ok",
      "subscription_id": "MNQ",
      "symbol": "MNQ",
      "timestamp": "2024-03-01T00:00:02Z",
      "payload": {
        "depth": 10,
        "bids": [
          {"price": 17503.5, "size": 3.0, "market_maker": "MM1", "position": 0}
        ],
        "asks": [
          {"price": 17504.5, "size": 2.0, "market_maker": "MM2", "position": 0}
        ]
      }
    },
    "bars": {
      "stream": "bars",
      "status": "ok",
      "subscription_id": "MNQ",
      "symbol": "MNQ",
      "timestamp": "2024-03-01T00:00:02Z",
      "payload": {
        "open": 17502.0,
        "high": 17506.0,
        "low": 17500.5,
        "close": 17504.0,
        "volume": 8.0
      }
    },
    "historical": {
      "stream": "historical",
      "bars": [
        {
          "timestamp": "2024-03-01T00:00:00Z",
          "open": 17500.0,
          "high": 17505.0,
          "low": 17495.0,
          "close": 17502.5,
          "volume": 12.0
        }
      ],
      "metadata": {
        "duration": "30m"
      }
    },
    "metadata": {
      "bootstrap_completed": true
    }
  },
  "subscribers": [
    {
      "stream": "ticker",
      "owner_id": "dashboard",
      "source": "frontend",
      "reference_count": 1,
      "metadata": {
        "timeframe": "bar_1s"
      }
    },
    {
      "stream": "dom",
      "owner_id": "dashboard",
      "source": "frontend",
      "reference_count": 1
    },
    {
      "stream": "bars",
      "owner_id": "dashboard",
      "source": "frontend",
      "reference_count": 1
    }
  ],
  "features": {
    "dom": {
      "enabled": true,
      "depth_rows": 10,
      "throttle_seconds": 0.1
    },
    "ticker": {
      "enabled": true,
      "throttle_seconds": 0.25
    },
    "bars": {
      "enabled": true,
      "throttle_seconds": 1.0,
      "bar_size": "1 sec",
      "duration": "30 m"
    }
  }
}
```

`snapshots` 将实时快照与历史片段统一放入一个对象中：`ticker`、`dom`、`bars` 均返回 `MarketDataSnapshotEntry`，`payload` 字段携带底层业务数据，`features` 可补充节流、倍数等附加信息，`historical.bars` 则承载初始化阶段拉取的历史区间。`symbol_state` 仍包含交易所、货币、`local_symbol`，同时通过 `simplified` 提供去空格的大写别名，方便在前端或风控聚合多种符号写法。`subscribers` 为统一 schema 的数组，描述每个流的 `stream`、`owner_id`、`source`、`reference_count` 与可选元数据，兼容主程序和协调器的订阅面板。

### `POST /market/subscription/stop`

**请求体示例**

```json
{
  "symbol": "MNQ",
  "owner_id": "dashboard",
  "enable_dom": false,
  "enable_ticker": true,
  "enable_bars": true
}
```

**响应体示例**

```json
{
  "subscription_id": "MNQ",
  "symbol": "MNQ",
  "status": "accepted",
  "enable_dom": false,
  "enable_ticker": true,
  "enable_bars": true,
  "features": {
    "dom": {
      "enabled": false
    },
    "ticker": {
      "enabled": true
    },
    "bars": {
      "enabled": true
    }
  }
}
```

`subscription_id` 与 `symbol` 在停用请求中互斥，必须且只能提供一个标识；协调器将基于该标识定位订阅记录。布尔切换字段（`enable_dom`、`enable_ticker`、`enable_bars`）用于声明希望保留或停用的流，未提供的值沿用当前状态。服务会根据 `stop_allowed` 标志判断是否接受完全停止请求，并通过响应中的 `features` 回显最终启用情况。

### `GET /market/subscription`

**响应体示例（数组中的单个元素）**

```json
{
  "subscription_id": "MNQ",
  "symbol": "MNQ",
  "sec_type": "FUT",
  "exchange": "CME",
  "enable_dom": true,
  "enable_ticker": true,
  "enable_bars": true,
  "stop_allowed": true,
  "symbol_state": {
    "symbol": "MNQ",
    "local_symbol": "MNQH4",
    "simplified": "MNQH4"
  },
  "subscribers": [
    {
      "stream": "dom",
      "owner_id": "dashboard",
      "source": "frontend",
      "reference_count": 1,
      "metadata": {
        "timeframe": "bar_1s"
      }
    },
    {
      "stream": "ticker",
      "owner_id": "strategy-service",
      "source": "strategy",
      "reference_count": 2
    }
  ],
  "streams": {
    "dom": {
      "enabled": true,
      "owner_count": 1,
      "total_references": 1
    },
    "ticker": {
      "enabled": true,
      "owner_count": 2,
      "total_references": 3
    },
    "bars": {
      "enabled": true,
      "owner_count": 1,
      "total_references": 1
    }
  }
}
```

`subscribers` 数组统一描述所有流的订阅者，使用 `stream` 指示所属流，避免再分别维护 `dom_subscribers`、`ticker_subscribers` 等冗余字段。`streams` 字段（如存在）会使用标准化的 `dom`/`ticker`/`bars` 键返回下游特性摘要，取代旧版非标准名称。`stop_allowed` 统一指示当前订阅是否允许完全停止，协调器会在存在其他引用时返回 `false`。

## 5. 测试
- `tests/market_data/test_service.py` 使用伪 IB 客户端与发布器覆盖：
  - DOM、Ticker、K 线三类订阅的推送正确性。
  - 节流参数对高频快照的影响及最新快照缓存。
- `tests/market_data/test_service_persistence.py`、`tests/market_data/test_persistence_worker.py` 验证 `ParquetPersistenceWorker` 的落盘路径、批量写入与服务关闭 flush 行为。
- 通过 `pytest`+`anyio` 异步测试框架执行，保障后续扩展时的行为稳定。

## 5. 后续工作
- 与 Redis Pub/Sub 实例对接，验证在真实环境下的吞吐表现。
- 扩展 `contract_resolver`，统一从合约工厂或合约缓存获取 IB 合约实例。
- 集成本地缓存（参考 Demo 中的 `DomCacheManager`）与指标计算 pipeline，完善数据持久化与补数能力。

## 6. 订阅频率建议与配置方法

### 6.1 消费端需求与推荐频率

| 接收者 | 数据类型 | 用途概述 | 推荐推送频率 | 说明 |
| --- | --- | --- | --- | --- |
| 页面 | DOM | WebSocket 页面实时盘口渲染 | 5–10 Hz（100–200 ms） | 兼顾流畅刷新与浏览器渲染压力，已通过 `dom_throttle_seconds` 验证稳定。 |
| 页面 | K 线 | 实时 K 线图更新 | 1 Hz（1 s） | 默认 `bar_1s` 足以驱动图表刷新，更高频率收益有限。 |
| 页面 | Tick | 最新价/估值展示、缺口补价 | 2–4 Hz（250–500 ms） | 支撑 UI 实时性，同时避免对终端造成过高负载。 |
| Risk 服务 | DOM | 未使用 | 不订阅 | 风控事件依赖逐笔价与仓位，无需盘口。 |
| Risk 服务 | K 线 | 未使用 | 不订阅 | 止损/止盈只需要最新价。 |
| Risk 服务 | Tick | 止损/止盈、头寸限额检查 | ≥4 Hz（≤250 ms） | 高频推送可降低价格风控触发延迟。 |
| 策略服务 | DOM | DOM 策略直接消费盘口快照 | 10–20 Hz（50–100 ms） | 盘口策略对微观流动性敏感，需要较高刷新率。 |
| 策略服务 | K 线 | 统一数据层下的闭合蜡烛 | 1 Hz（1 s） | 与实时秒线需求一致。 |
| 策略服务 | Tick | 构建当前蜡烛、驱动均值策略 | ≤50 ms 节流（≥20 Hz） | 逐笔价用于秒线内滚动更新，节流过大会丢失关键信号。 |

> Tick 行情在 Risk 与烛线策略中不可或缺；策略服务通过逐笔数据滚动生成当前秒线，同时使用闭合的 bar 补齐历史与确认收盘价。

### 6.2 配置方法

1. **订阅级节流参数**：`MarketDataSubscription`（`src/market_data/config.py`）提供 `dom_throttle_seconds`、`ticker_throttle_seconds`、`bar_throttle_seconds` 字段。下游在创建订阅对象时按上述频率传入即可，例如：
   ```python
   MarketDataSubscription(
       symbol="MNQM4",
       enable_dom=True,
       dom_throttle_seconds=0.1,   # DOM 10 Hz
       enable_ticker=True,
       ticker_throttle_seconds=0.25,  # Tick 4 Hz
       enable_bar=True,
       bar_throttle_seconds=1.0,   # 秒线
   )
   ```
   未显式设置的字段会回退至服务默认值。

2. **默认频率**：通过 `MarketDataServiceSettings`（`src/market_data/settings.py`）集中管理默认节流秒数，可在部署环境设置：
   ```bash
   export MARKET_DATA_DOM_THROTTLE_SECONDS=0.2
   export MARKET_DATA_PRICE_THROTTLE_SECONDS=0.25
   export MARKET_DATA_BAR_THROTTLE_SECONDS=1
   ```
   适合于前端或 API 默认订阅场景。

3. **调用方自定义**：
   - Web/API 层的 `SubscriptionRequest` 已公开上述节流参数，页面可以在发起订阅请求时直接传值。

## 7. Streaming 模式日志与告警
- `_SubscriptionHandle` 在启动与停止时会输出结构化日志事件：
  - `market.subscription.started`：记录订阅 ID、标的、启用的特性（bars/dom/ticker），用于确认流式模式已经建立；
  - `market.subscription.stopped`：除了订阅元数据外，还会包含 `duration_seconds` 与 `reason` 字段，分别表示本次订阅持续时长及取消原因（例如 `owner_release:<owner>`、`replaced_subscription`、`service_shutdown`）。
- 结合新的日志字段可以在告警平台中建立以下监控：
  - 某订阅在 5 分钟内重复出现 `reason=owner_release` 与 `duration_seconds < 10`，提示上游快速启停或异常重试；
  - `reason=replaced_subscription`、`features` 中包含 `dom`/`ticker` 时可触发变更通知，确保运维确认升级行为；
  - `duration_seconds` 持续超过 24 小时可触发健康检查，提醒确认 IB 会话是否仍然稳定。
- 建议同时订阅 `market.subscription.stopped` 日志中的 `reason=service_shutdown`，确保计划内重启期间不会误触报警。
   - 内部服务若通过 `MarketSubscriptionCoordinator` 聚合请求，可在 `metadata` 中标注消费者类型并据此下发不同节流值，实现多消费者共用单一 IB 订阅。

4. **节流验证**：`MarketDataService` 在推送前会根据订阅节流配置检查距离上次推送的时间差，符合需求的更新才会发布到 Redis/WebSocket，可通过调整对应参数来达到目标频率。

按照上述方式，无需修改核心代码即可为页面、Risk 与策略等不同接收端配置合适的行情推送频率，并维持单一的 IB 市场数据订阅链路。
