# IB 基础封装：基于 `ib_async` 的连接策略

结合《开发需求文档》与《开发计划》，IB 基础模块已经全面迁移到 [`ib_async`](https://pypi.org/project/ib-async/) 提供的客户端实
现。在新架构下，我们不再维护自定义的连接状态机或租约池，而是围绕 `IBAsyncClient` 提供面向账户、订单与行情的一站式接口。本文档
用于梳理该封装的连接策略、配置约束以及与平台其他组件的协作方式，作为后续服务开发与运维的参考基线。

## 1. 目标概述

- **服务对象**：账户同步、订单执行、行情分发等微服务。所有调用方均通过 `IBAsyncClient` 暴露的异步接口完成与 IB Gateway/TWS 的交
互。
- **功能范围**：
  1. 会话生命周期管理（连接、断开、重连）。
  2. 账户概览与持仓查询。
  3. 股票与期货下单。
  4. 行情：DOM 深度、历史 K 线、实时价格流。
- **非目标**：不承担策略管理、风控等上层业务逻辑；不再提供自定义的连接池或多租约分配器。

## 2. 会话拓扑与运行模式

| 角色 | 描述 | 关键关注点 |
| --- | --- | --- |
| IB Gateway/TWS | 官方客户端，提供 API 接入。 | 主机端口配置、授权账号、每日维护窗口。 |
| `IBAsyncClient` | 本项目的统一封装。 | 自动重连、线程安全的异步接口封装、异常转换。 |
| 上层服务 | Account、Orders、Market Data、策略等。 | 依赖 `IBAsyncClient` 完成业务动作，通过配置注入连接参数。 |
| 监控与日志 | Prometheus、集中式日志。 | 捕获连接状态、订单提交统计、行情订阅健康度。 |

### 2.1 部署建议

- **生产环境**：IB Gateway 与业务服务部署在同一内网，使用环境变量或配置中心注入网关主机、端口、`client_id`、认证信息。
- **测试/回测环境**：可利用 `ib_async` 提供的模拟模式或项目内的 stub（`tests/ib/conftest.py`），在缺失真实 Gateway 时仍可执行单
元测试。
- **高可用**：若存在主备 Gateway，可通过配置传入候选主机列表，应用侧在重连失败时自行切换。`IBAsyncClient` 暂未内建主备切换，
但保留在调用层实现的扩展点。

## 3. 连接生命周期

`IBAsyncClient` 对 `ib_async.IB` 的同步 API 进行异步包装，核心流程如下：

1. **connect()**：
   - 创建 `IB()` 实例，应用 `IBGatewaySettings`（主机、端口、`client_id`、超时）。
   - 通过 `asyncio.to_thread` 调用同步的 `ib.connect()`，连接失败会转换为 `IBConnectionError`。
   - 初始化内部缓存（账户、仓位、行情订阅注册表）。
2. **ensure_connected()**：
   - 若连接断开，触发一次重连；支持指数退避，默认间隔 5s，最大 5min。
   - 提供指标钩子记录连续失败次数，便于触发外部告警。
3. **disconnect()**：
   - 取消所有行情订阅、释放线程资源，并通过 `ib.disconnect()` 关闭会话。
4. **重新订阅策略**：
   - 在重连成功后，调用方可根据业务需求重新发起 `stream_market_depth()`、`stream_real_time_price()` 等订阅。

## 4. 配置结构

`IBGatewaySettings` 位于 `src/ib/config.py`，采用 `dataclass` 定义，支持从环境变量或字典加载：

```yaml
ib:
  host: 127.0.0.1
  port: 7497
  client_id: 1001
  connect_timeout: 10
  read_timeout: 30
  account: DU1234567
  dom_depth: 5
  market_data_queue: 1000
  reconnect:
    max_attempts: 12
    backoff_initial: 5
    backoff_max: 300
```

关键约束：

- 必须显式指定 `client_id`，不同服务需避免冲突。
- 下单接口依赖 `account` 字段自动填充账户编号。
- `dom_depth` 与 `market_data_queue` 影响行情流的内存占用，需要结合业务评估。
- 所有敏感信息（账号、密码、代理配置）应由环境变量或密钥管理服务提供。

## 5. 功能能力矩阵

| 能力 | 接口 | 说明 |
| --- | --- | --- |
| 账户信息 | `get_account_summary()` | 返回净值、保证金、现金等字段，来源于 `ib.accountSummary()`。 |
| 仓位信息 | `get_positions()` | 对 `ib.positions()` 结果进行标准化转换。 |
| 股票下单 | `place_stock_order()` | 支持 `MKT`、`LMT`，必要时校验 `limit_price`，失败抛出 `IBOrderError`。 |
| 期货下单 | `place_future_order()` | 自动填充合约月份、交易所等属性，复用统一的返回结构。 |
| 历史行情 | `get_historical_data()` | 包装 `reqHistoricalData`，支持多种 bar size 与 duration。 |
| DOM 深度 | `stream_market_depth()` | 异步生成器，每次产出 `DOMSnapshot`，内部处理订阅/取消逻辑。 |
| 实时价格 | `stream_real_time_price()` | 异步生成器，推送最新买卖价、成交价。 |

## 6. 与平台其他模块的协作

| 模块 | 协作方式 | 要点 |
| --- | --- | --- |
| Account/Orders 服务 | 依赖注入 | 在启动时初始化 `IBAsyncClient`，统一通过其接口完成查询与下单。 |
| 行情分发服务 | 异步订阅 | 使用 `stream_market_depth()`、`stream_real_time_price()`，将数据转发至消息队列或 WebSocket。 |
| 风控服务 | 同步调用 | 通过账户/仓位接口获取最新风险指标，异常时抛出自定义错误供上游处理。 |
| 监控与日志 | 指标钩子 | 对接 Prometheus，记录连接状态、请求耗时、订阅数量；日志按 INFO/WARN/ERROR 分级输出。 |

## 7. 运维与监控建议

- **健康检查**：定时调用 `ensure_connected()` 或轻量级账户查询，验证会话有效性。
- **指标收集**：
  - 连接状态、重连次数、最后一次成功连接时间。
  - 下单成功率、订单平均响应时间。
  - 行情队列长度、订阅数量、最近一条数据时间戳。
- **告警阈值**：连续 3 次重连失败、行情队列超过 80% 容量、实时价格超过 30 秒未更新。
- **日志规范**：连接事件以 INFO 记录；重连与轻微超时使用 WARN；下单失败、订阅异常使用 ERROR 并附带上下文。

## 8. 后续规划

- 与通知系统集成，在重连失败或行情中断时主动推送告警。
- 扩展期权、债券等合约类型的下单能力。
- 引入更完善的回测/仿真环境，结合 `ib_async` 的 sandbox 或第三方模拟器，实现自动化的恢复测试。

