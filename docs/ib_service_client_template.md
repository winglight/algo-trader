# IB 基础封装：服务侧使用指引

随着 `ib_async` 封装完成，服务无需再关注复杂的连接状态机或租约管理。本文给出微服务在账户、订单、行情等场景下复用 `IBAsyncClient` 的方法，并说明与其他基础设施（日志、队列、Redis）集成时的注意事项。

## 1. 设计目标回顾

- **快速接入**：提供统一的 `IBAsyncClient`，内部负责连接、重连与异常包装。
- **业务友好**：订单与行情 API 通过数据类描述，减少与底层 IB 对象的耦合。
- **易于测试**：所有同步调用均通过注入式 `call_runner` 包装，可在测试中替换为本地执行或 Fake IB 客户端。

## 2. 推荐依赖注入方式

```python
from src.ib import IBAsyncClient, IBGatewaySettings

settings = IBGatewaySettings.from_env()
ib_client = IBAsyncClient(settings)

async def startup():
    await ib_client.connect()

async def shutdown():
    await ib_client.disconnect()
```

- 在 FastAPI/Lifespan、队列 worker 或调度器启动时调用 `startup()`，确保连接建立。
- 如果服务具备自定义事件循环（如策略引擎），可通过 `IBAsyncClient(call_runner=...)` 注入自定义执行器，将 `ib_async` 调用委托给线程池或序列化器。

## 3. 常用业务片段

### 3.1 账户与仓位查询

```python
summary = await ib_client.get_account_summary()
positions = await ib_client.get_positions()
```

返回类型分别为 `AccountSummaryItem` 与 `PositionItem`，可直接序列化后写入 Redis 或 MariaDB。

### 3.2 下单

```python
from src.ib import StockOrderRequest

order = StockOrderRequest(
    symbol="AAPL",
    side="BUY",
    quantity=50,
    order_type="LMT",
    limit_price=190.5,
    account="DU123456",
)
result = await ib_client.place_stock_order(order)
```

- 若缺少限价或参数非法，会抛出 `IBOrderError`。
- 返回的 `OrderResult` 包含 `order_id`、`status`、成交信息及关键信息的字典快照，可用于后续追踪。

### 3.3 行情

```python
from src.ib.orders import StockOrderRequest

stock_contract, _ = StockOrderRequest(symbol="AAPL", side="BUY", quantity=1, order_type="MKT").build()
async for tick in ib_client.stream_real_time_price(stock_contract):
    process_tick(tick)
```

- DOM 行情使用 `stream_market_depth(contract, depth=10)`。
- 历史数据使用 `get_historical_data(contract, duration="30 D", bar_size="1 hour")`。

确保在退出时取消订阅：使用 `async for` 结合 `break` 或 `return`，触发最终的 `finally` 块自动调用 `cancelMktData`/`cancelMktDepth`。

## 4. 测试策略

- 通过依赖注入将 `ib_factory` 设置为 `FakeIB`，可模拟订单、行情、账户返回值。
- `tests/ib/conftest.py` 会在缺失 `ib_async` 时注入最小化 stub，配合 `call_runner=instant_runner` 即可在本地 CI 环境运行。
- 推荐在服务层编写薄包装，依赖 `IBAsyncClient` 并将结果写入内部 DTO，方便打桩。

## 5. 与其他模块的协作

- **日志**：捕获 `IBConnectionError`/`IBOrderError`/`IBMarketDataError`，结合统一的日志配置进行分类记录。
- **队列/任务**：`stream_real_time_price` 与 `stream_market_depth` 返回的异步迭代器可在后台任务中消费，再通过 Redis Pub/Sub 或内存队列转发。
- **监控**：可将连接状态、订阅数量等指标推送至监控模块，为重连与容量预警提供依据。

## 6. 后续拓展

- 在 Account/Orders 服务中整合风险校验与仓位同步。
- 实现多合约批量行情订阅与节流策略。
- 与策略服务协作，提供统一的下单与行情回调接口。
