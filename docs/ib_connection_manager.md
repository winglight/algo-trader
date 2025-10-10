# IB 连接封装：连接工厂与会话管理实现

在《IB 连接封装：连接策略与配置梳理》中确定了连接拓扑、重连策略与配置清单。本轮实现完成了连接服务的核心代码，使主程序能够按照设计文档中的状态机自动维护与 IB Gateway/TWS 的会话。

## 1. 代码结构

```
src/ib/
├── __init__.py            # 对外导出设置、异常、管理器与工厂
├── config.py              # Gateway、账户、重连、调度等配置数据类
├── errors.py              # 连接失败与会话租约异常类型
├── factory.py             # 组合注册表与连接管理器的工厂封装
├── manager.py             # 异步连接状态机与重连循环
├── registry.py            # 会话租约与连接事件审计
├── states.py              # 状态枚举
└── types.py               # IB API Client 协议抽象
```

## 2. 关键组件

- **`IBConnectionManager`**：根据配置逐个尝试 Gateway 列表，成功后进入 READY 状态并监听断线事件。支持指数退避、最大重连次数、失败告警，以及在主备之间切换。`notify_disconnect()` 可由底层回调触发，以便在检测到心跳丢失或错误代码时立即进入重连流程。
- **`SessionRegistry`**：统一分配 `client_id`，避免子服务重复占用同一会话。内部维护一个小型审计日志，记录连接/失败/重连事件，便于对接监控与告警。
- **`IBConnectionFactory`**：为上层服务提供便捷入口，既能获取共享的 `SessionRegistry`，也能按需创建与之绑定的 `IBConnectionManager`。业务模块可先向工厂申请租约，再在连接就绪后发起订单或行情调用。
- **配置数据类**：`GatewaySettings`、`IBReconnectPolicy` 等数据类对 YAML/环境变量配置进行建模，方便在后续服务中直接载入并依赖注入。

## 3. 行为验证

测试用例位于 `tests/ib/`：

- `test_connection_manager.py` 使用假想网关客户端模拟成功连接、主备切换与最大重试次数耗尽等场景，确保状态机和事件记录符合预期。
- `test_registry.py` 验证会话租约的分配/释放、重复检测与事件历史。

执行 `pytest tests/ib` 即可验证连接层逻辑，保障后续封装订单/行情客户端时具备稳定的会话管理基线。
