# IB 连接封装：连接策略与配置梳理

## 1. 目标概述

交互式经纪商（Interactive Brokers，IB）连接封装负责为整个量化交易平台提供与 IB Gateway / TWS 的稳定通信能力。该模块需要在交易时段内保持低延迟、可恢复的会话，同时提供统一的配置入口和运维监控指标，供主程序及各服务共享。

- **使用场景**：账户资金与仓位同步、订单执行、行情订阅、策略回调等。
- **实现边界**：仅覆盖连接建立、鉴权与基础会话生命周期管理，不包含订单路由、策略模板等上层业务逻辑。
- **交付物**：配置清单、连接策略、会话状态机、监控与告警建议、与其他服务的交互关系。

## 2. 会话拓扑与运行模式

| 角色 | 描述 | 关键关注点 |
| --- | --- | --- |
| IB Gateway/TWS | 官方客户端，提供 API 接入。 | 端口配置、自动重连、每日重启窗口。 |
| IB Connection Service | 本项目封装组件，作为统一会话管理入口。 | 会话生命周期、心跳维护、连接池化。 |
| 上层业务服务 | 订单、账户、行情、策略等微服务。 | 通过 gRPC/消息总线请求连接服务执行具体动作。 |
| 监控与日志模块 | 采集连接状态、错误与性能指标。 | 对接 Prometheus/日志中心并提供告警。 |

### 2.1 部署模式

- **生产环境**：推荐独立容器/进程部署 IB Gateway，IB Connection Service 运行在同一内网，使用防火墙限制访问。配置自动重启脚本处理每日维护窗口。
- **测试环境**：可使用 TWS + 纸面交易账号，通过 `.ini` 配置文件指定模拟模式。
- **高可用性**：支持主备 Gateway，Connection Service 通过优先级列表选择可用节点，并在主节点不可用时自动切换。

## 3. 连接策略

### 3.1 初始化流程

1. 读取配置（账号、主机、端口、API 客户端 ID、重连策略）。
2. 校验 Gateway 进程可用性（TCP 探测、健康检查接口）。
3. 建立与 Gateway 的 socket 连接，完成 API 版本与鉴权握手。
4. 注册回调监听器，初始化会话上下文（订单、行情、错误处理器）。
5. 启动心跳与保活任务，记录连接时间戳及会话 ID。

### 3.2 重连策略

- **主动重连**：当心跳超时、错误代码表明连接断开时，触发指数退避重连（首个间隔 5s，最大 5min）。
- **计划重启**：支持在每日停盘窗口前触发温和断开与重连，避免延时累积。
- **主备切换**：在连续 N 次（默认 3 次）重连失败后，切换到备份 Gateway；同时向通知中心发送告警。

### 3.3 会话限流与资源管理

- 限制并发请求数，遵循 IB API 节流规则（默认 50 req/s）。
- 维护订单与行情订阅的引用计数，确保重复订阅合并，取消时仅在引用归零后执行。
- 对策略服务暴露 `acquire_session(scope)` 接口，明确使用场景（订单/行情）并记录审计日志。

## 4. 配置清单

### 4.1 核心配置结构

```yaml
ib:
  environment: "paper"           # paper / live
  gateway:
    hosts:
      - host: 10.0.0.5
        port: 7497
        priority: 1
      - host: 10.0.0.6
        port: 7497
        priority: 2
    client_id_base: 1001          # 每个子服务会根据 base + offset 生成独立客户端 ID
    connect_timeout: null          # 默认不超时，等待 Gateway 完成登录
    read_timeout: 30s
  account:
    username: "paper_user"
    password: "${IB_PASSWORD}"
    region: "US"
  reconnect:
    enabled: true
    max_attempts: 12
    backoff_initial: 5s
    backoff_max: 300s
  scheduling:
    trading_sessions:
      - days: ["MON", "TUE", "WED", "THU", "FRI"]
        start: "08:00"
        end: "17:30"
    maintenance_window:
      start: "17:45"
      end: "18:30"
  throttling:
    max_requests_per_second: 40
    max_subscriptions: 100
  logging:
    level: INFO
    log_dir: logs/ib_connection
  metrics:
    enable_prometheus: true
    scrape_port: 9315
```

### 4.2 安全策略

- 密码/Token 均通过环境变量或密钥管理服务注入。
- 生产环境启用专线/VPN，限制访问 IP；同时配置 Gateway 白名单。
- 对所有敏感操作记录审计日志（执行人、时间、目的账户）。

## 5. 会话状态机与模块职责

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Connecting: start()
    Connecting --> Authenticating: TCP connected
    Authenticating --> Ready: handshake success
    Authenticating --> Reconnecting: handshake failure
    Ready --> Ready: heartbeat
    Ready --> Reconnecting: heartbeat timeout / error
    Ready --> GracefulShutdown: maintenance window
    Reconnecting --> Connecting: backoff expires
    GracefulShutdown --> Idle: disconnect complete
    Reconnecting --> Failed: attempts exceeded
    Failed --> Idle: manual reset
```

### 5.1 核心组件

| 组件 | 主要职责 | 备注 |
| --- | --- | --- |
| `IBConnectionManager` | 管理会话状态机、连接/断开、事件分发。 | 提供异步接口，封装底层 API 回调。 |
| `SessionRegistry` | 记录各子服务的会话占用，协调 client_id 分配。 | 支持持久化最近的连接历史。 |
| `GatewayWatcher` | 通过 TCP 探测与日志分析监测 Gateway 状态。 | 发布状态到 Redis 通道供前端展示。 |
| `ThrottleController` | 控制请求速率与订阅数量，触发排队或拒绝。 | 与队列管理模块协作。 |
| `ConfigProvider` | 解析 YAML/环境变量配置，支持热加载。 | 触发动态更新，如调整限流阈值。 |
| `MetricsReporter` | 采集延迟、失败次数、重连次数等指标。 | 推送到 Prometheus/日志。 |

## 6. 与其他模块的交互

| 模块 | 交互方式 | 说明 |
| --- | --- | --- |
| 主程序后台 | gRPC/REST API | 提供连接状态查询、强制重连、会话分配接口。 |
| 通知中心 | Redis Pub/Sub | 推送重连失败、会话切换等告警事件。 |
| 订单服务 | gRPC | 发起下单、撤单请求，获取执行回报。 |
| 行情服务 | 消息队列 | 订阅实时行情并转发至 WebSocket/数据库。 |
| 风控服务 | gRPC/Redis | 查询账户权益、保证金占用，执行风控拦截。 |
| 日志模块 | Logging API | 输出操作日志与诊断信息。 |

## 7. 运维与监控建议

- **指标采集**：连接时延、活跃订阅数、订单请求数、失败/超时次数、当前 Gateway ID。
- **日志分级**：INFO 记录连接与心跳、WARN 记录短暂超时、ERROR 记录重连失败或鉴权异常。
- **告警策略**：
  - 5 分钟内连续 3 次重连失败 => 高优先级告警。
  - 会话在交易时段内处于 `Idle` 状态超过 1 分钟 => 立即通知运维。
  - 请求速率达到阈值 80% => 提醒关注。
- **演练建议**：每月进行一次主备切换演练，校验恢复时间 < 2 分钟。

## 8. 后续工作排期

| 阶段 | 目标 | 依赖 |
| --- | --- | --- |
| 连接工厂与会话管理实现 | 编写 `IBConnectionManager`、`SessionRegistry` 具体实现，并提供单元测试。 | 本文档配置与策略确定。 |
| 服务客户端模板封装 | 为订单、行情、账户服务编写 SDK 封装，复用连接管理能力。 | 连接工厂就绪。 |
| 模拟测试用例编写 | 构建模拟 Gateway/TWS 行为的测试夹具，覆盖重连与限流。 | 客户端模板。 |

## 9. 交付记录

- 2024-05-03：完成 IB 连接封装的需求确认与配置方案梳理，输出本设计文档。

