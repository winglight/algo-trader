# IB 连接封装：服务客户端模板封装

本轮迭代在既有的连接管理与会话注册表基础上，为上层微服务提供了可复用的客户端模板。通过该模板，订单、行情、风控等模块能够在不关心底层连接细节的情况下获取稳定的 IB API 会话，并在任务执行完成后自动释放资源。

## 1. 设计目标

- **连接即用**：自动启动并等待 `IBConnectionManager` 达到 READY 状态，不需要重复编写连接轮询代码。
- **租约封装**：统一通过 `SessionRegistry` 申请/归还 `client_id`，避免重复占用或泄漏。
- **上下文友好**：提供 `async with` 语法糖和 `execute(handler)` 辅助方法，包装会话生命周期，降低出错概率。
- **元数据透传**：支持在租约上附加服务/策略等上下文信息，用于审计和监控。

## 2. 代码结构

```
src/ib/
├── service.py            # 新增：服务客户端模板与会话上下文定义
└── manager.py            # 扩展：暴露 registry 属性并支持 wait_until_ready()
```

核心类型说明：

| 类型 | 职责 | 说明 |
| --- | --- | --- |
| `IBServiceClient` | 组合连接管理器与租约，提供 `acquire()`、`execute()` 等高阶接口。 | 初始化时指定 `owner`、默认 `scope` 与元数据。 |
| `IBServiceSession` | `dataclass` 包装体，包含激活的 `IBClient` 与 `SessionLease`。 | 在 handler 内部访问 `client_id`、元数据等信息。 |

`IBConnectionManager` 新增的 `wait_until_ready()` 方法可供模板阻塞等待 READY 状态，若状态进入 FAILED/STOPPED，会抛出 `GatewayUnavailableError` 以便上层处理。

## 3. 使用方式

```python
from ib import (
    GatewayEndpoint,
    IBReconnectPolicy,
    IBServiceClient,
    IBSettings,
    SessionRegistry,
)
from ib.factory import IBConnectionFactory

settings = ...  # 复用既有配置加载逻辑
factory = IBConnectionFactory(settings=settings, client_factory=create_native_ib_client)
manager = factory.create_manager()
service_client = IBServiceClient(
    manager,
    owner="orders",
    default_scope="execution",
    default_metadata={"service": "orders"},
)

async def place_order(order_request):
    async def handler(session):
        client = session.client
        lease = session.lease
        # 通过 client 发送订单，lease.client_id 供审计使用
        await client.placeOrder(order_request)
        return lease.client_id

    return await service_client.execute(handler, metadata={"strategy": order_request.strategy_id})
```

`execute()` 会确保：

1. 启动连接管理器并等待 READY；
2. 申请会话租约（scope 默认为初始化时的 `default_scope`，可在调用时覆盖）；
3. 将 `IBServiceSession` 传入 handler；
4. handler 完成（无论成功或抛出异常）后自动归还租约。

若需要更细粒度控制，也可以使用 `async with service_client.acquire()`：

```python
async with service_client.acquire(scope="market-data", metadata={"symbol": "AAPL"}) as session:
    client = session.client
    await client.reqMktData(session.lease.client_id, contract, "", False, False, [])
```

## 4. 测试覆盖

新增 `tests/ib/test_service_client.py`，验证：

- 上下文获取后租约自动释放；
- `execute()` 正确透传 handler 返回值并合并默认/临时元数据；
- Gateway 一直不可用时会抛出 `GatewayUnavailableError`。

同时将原有连接管理测试中使用的假客户端/配置提取至 `tests/ib/helpers.py`，供多处测试复用。

## 5. 后续工作

- 结合真实 IB API 适配器实现具体的订单/行情服务客户端，并在 handler 中补充节流控制。
- 在监控层面记录 `IBServiceClient` 的租约申请频次与失败原因，为容量规划提供数据。
- 在后续“模拟测试用例编写”阶段，引入更加逼真的 Gateway 模拟器以验证多租约并发与异常场景。

## 6. 交付记录

- 2024-05-05：完成服务客户端模板封装，实现连接等待、租约上下文与测试覆盖，并更新设计文档。
