# IB 连接封装：模拟测试用例编写

在完成连接管理器、服务客户端模板等核心组件后，本阶段聚焦于通过更贴近真实运行环境的模拟测试，验证多租约并发、断线重连与主备切换等关键场景。测试均基于 `pytest` 与异步事件循环执行，可在不依赖实际 IB Gateway 的情况下提供高可信度的回归保障。

## 1. 测试目标

- **并发租约验证**：模拟订单服务在多个会话范围内同时申请租约，确认 `SessionRegistry` 能够正确分配/释放 client id，并确保连接历史记录正常写入。
- **断线重连验证**：模拟主 Gateway 在运行过程中断线，触发 `IBConnectionManager.notify_disconnect()`，验证状态机从 `READY` 进入重连流程并恢复稳定。
- **主备故障切换**：在断线后让主 Gateway 持续不可用，确认管理器能够自动连接至备节点，后续会话均复用新的连接。

## 2. 用例概览

| 用例 | 场景 | 期望结果 |
| --- | --- | --- |
| `test_simulated_concurrent_sessions` | 6 个任务并发申请独立 scope 的租约，并在短暂延迟后释放 | 所有任务得到唯一 `client_id`，租约释放后无残留，占用历史包含 READY 事件 |
| `test_simulated_failover_between_hosts` | 初次连接主 Gateway，随后模拟主节点宕机、强制重连 | 管理器切换至备节点，历史记录含主节点 FAILED、备节点 READY 与重连事件，后续调用均指向备节点 |

## 3. 执行方式

在项目根目录运行：

```bash
pytest tests/ib/test_simulation_runtime.py -q
```

若需一次性验证全部 IB 模块测试，可执行：

```bash
pytest tests/ib -q
```

## 4. 后续计划

- 引入更精细的模拟器，覆盖行情订阅、订单下发等具体 API 行为，验证服务客户端的节流与异常处理。
- 在 CI 中加入定时执行的 stress 测试，确保在连接策略或租约逻辑调整后仍保持稳定。
- 结合真实 IB API Stub 进行集成测试，比较模拟数据与实际响应差异，进一步提升可信度。
