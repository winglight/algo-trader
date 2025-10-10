# IB 基础封装：`ib_async` 客户端与会话设计

结合《开发需求文档》与《开发计划》，本轮迭代重新落地了 IB 基础模块，完全基于 [`ib_async`](https://pypi.org/project/ib-async/) 实现连接、账户、订单与行情能力，替换了此前自研的连接状态机。新的封装聚焦“快速接入、易于扩展、易于测试”三大目标，为后续 Account、Orders、Market Data 等服务提供稳定基线。

## 1. 代码结构

```
src/ib/
├── __init__.py          # 对外导出封装入口、配置与数据结构
├── client.py            # 高层异步客户端：连接管理、账户、订单、行情
├── config.py            # 网关与行情相关配置数据类
├── exceptions.py        # 连接、下单、行情相关异常
├── market_data.py       # DOM、实时价格、历史数据的轻量数据类
└── orders.py            # 股票/期货下单请求与结果结构
```

与旧版 `IBConnectionManager`/`SessionRegistry` 相比，新实现不再维护自定义状态机或租约池，直接依托 `ib_async.IB` 提供的自动同步能力，并在上层包装线程安全的异步调用入口。

## 2. 核心组件概览

### 2.1 `IBGatewaySettings`

- 描述连接主机、端口、`client_id`、超时等基础参数，同时约束 DOM 深度与行情缓冲队列长度。
- 提供 `validate()` 与 `from_env()`，方便通过环境变量注入配置。

### 2.2 `IBAsyncClient`

- 负责 `ib_async.IB` 的生命周期管理，提供 `connect()`/`disconnect()`/`reconnect()` 与 `ensure_connected()`。
- 核心功能：
  - **账户与仓位**：`get_account_summary()`、`get_positions()` 返回标准化的数据类。
  - **订单执行**：`place_stock_order()`、`place_future_order()`，对 `StockOrderRequest`/`FutureOrderRequest` 进行校验并返回 `OrderResult`。
  - **行情服务**：
    - `get_historical_data()`：封装 `reqHistoricalData`，转换为 `HistoricalBar` 列表。
    - `stream_real_time_price()`：使用异步生成器推送 `RealTimePrice`。
    - `stream_market_depth()`：订阅 DOM，输出 `DOMSnapshot`。
- 内部通过 `asyncio.to_thread` 将 `ib_async` 的同步 API 包装为异步调用，并利用事件循环安全地推送行情队列。

### 2.3 市场数据与订单模型

- `market_data.py` 定义了 `DOMLevel`、`DOMSnapshot`、`HistoricalBar`、`RealTimePrice` 四个轻量级数据类，方便服务间传递。
- `orders.py` 提供 `StockOrderRequest`、`FutureOrderRequest` 与 `OrderResult`：
  - 支持 `MKT` 与 `LMT` 类型，自动填充 `tif`、账户等属性。
  - 缺失限价价格时会抛出 `IBOrderError`，确保输入合法性。

### 2.4 自定义异常

- `IBConnectionError`：封装连接失败或超时。
- `IBOrderError`：下单流程（包括请求构建）出现错误时抛出。
- `IBMarketDataError`：行情订阅失败或取消异常时抛出。

## 3. 典型使用方式

```python
from src.ib import (
    IBAsyncClient,
    IBGatewaySettings,
    StockOrderRequest,
    FutureOrderRequest,
)

settings = IBGatewaySettings.from_env()
client = IBAsyncClient(settings)

async def bootstrap():
    await client.connect()
    account_summary = await client.get_account_summary()

    stock_order = StockOrderRequest(symbol="AAPL", side="BUY", quantity=10, order_type="MKT")
    result = await client.place_stock_order(stock_order)
    print(result.order_id, result.status)

    async for tick in client.stream_real_time_price(stock_order.build()[0]):
        print(tick.symbol, tick.bid, tick.ask)
        break

    await client.disconnect()
```

> 生产环境必须安装 `ib_async`。测试环境下若缺失依赖，会通过 `tests/ib/conftest.py` 注入最小化 stub，确保单元测试可运行但运行时仍会提示缺少真实库。

## 4. 测试覆盖

- 新增 `tests/ib/test_client.py`：验证连接、账户/仓位查询、下单、历史数据转换与行情流的队列处理。
- 新增 `tests/ib/test_config.py`：覆盖配置解析与验证逻辑。
- 原有基于连接状态机的测试已移除，避免混淆。

执行 `pytest tests/ib` 可获得完整覆盖；若需运行整个测试套件，应提前安装 `httpx` 以满足 FastAPI TestClient 依赖。

## 5. 后续规划

- 在 Account/Orders 服务中直接注入 `IBAsyncClient`，结合 Redis/数据库完成业务流程。
- 扩展行情封装以支持 K 线实时更新、延迟行情模式切换等高级能力。
- 与通知/监控模块打通，将 `IBAsyncClient` 的连接状态与行情订阅情况纳入指标上报。
