# 新闻驱动交易流程说明

本说明聚焦“新闻获取 → LLM 生成 → Redis Pub/Sub → 策略订阅 → 下单 → 执行结果记录”的闭环，并补充并行流程、开关策略、配置项、依赖关系与部署拓扑，方便在本地或双机环境落地。

## 端到端流程（新闻信号 → 交易执行）

> **目标链路**：新闻服务获取新闻并使用模型生成信号，通过 Redis 发布，策略服务订阅后下单，订单/风控服务执行并将结果写回数据库与状态通道。

1. **新闻获取**：`news` 服务根据数据源拉取新闻并缓存处理，完成基础清洗与去重（缓存/来源由 `NEWS_SERVICE_*` 配置控制）。【F:config/news_service.env.example†L14-L26】
2. **LLM 生成信号**：`news` 服务调用模型版本生成事件信号（模型路径与版本由 `NEWS_SERVICE_DEFAULT_MODEL_VERSION` / `NEWS_SERVICE_MODEL_REGISTRY_PATH` 指定）。【F:config/news_service.env.example†L11-L44】
3. **Redis Pub/Sub**：新闻信号通过 `NEWS_SERVICE_SIGNAL_CHANNEL` 发布到 Redis 通道；策略侧基于通道订阅并处理消息。【F:config/news_service.env.example†L19-L20】
4. **策略订阅**：策略服务加载策略包并监听 Redis 通道，将信号转化为可执行的交易意图；策略服务自身的事件/指标通道由 `STRATEGY_STATUS_CHANNEL`、`STRATEGY_METRICS_CHANNEL` 统一管理。【F:config/strategy_service.env.example†L25-L31】
5. **下单与执行**：策略服务通过 `STRATEGY_ORDERS_BASE_URL` 调用订单服务或服务发现名称，订单服务再串联风控与市场服务完成下单。【F:config/strategy_service.env.example†L64-L71】
6. **执行结果记录**：订单状态/成交通过 `orders.status` / `orders.fill` 通道回写（策略服务订阅并同步策略状态），同时落库至 MariaDB（数据库连接位于根 `.env` 或各服务 env 示例）。【F:config/strategy_service.env.example†L68-L101】【F:.env.example†L49-L55】

## 并行流程与开关策略

在实际运行中，**新闻驱动链路**与**行情驱动链路**往往并行运行：

- **新闻驱动流程（A）**：新闻 → LLM → Redis 通道 → 策略订阅 → 下单。
- **行情驱动流程（B）**：`market_data` 推送行情 → 策略订阅 → 下单。

建议的开关策略：

1. **服务级开关**：通过启停 `news` 服务或策略服务的订阅模块，实现对新闻驱动链路的全局开关。
2. **通道级开关**：利用 `NEWS_SERVICE_SIGNAL_CHANNEL` 做分流（例如切换不同信号通道或关闭发布），策略侧对应切换订阅频道。【F:config/news_service.env.example†L19-L20】
3. **策略级开关**：通过启动/停止具体策略实例（或在策略配置中实现“忽略新闻信号”的逻辑）来控制是否响应新闻事件。

> 实践建议：并行运行时，可在策略内部做“信号源过滤”（仅接收 news 或 market_data），避免重复下单。

## 关键配置项（news / strategy / front-end / remote-ip）

### news
- `NEWS_SERVICE_SIGNAL_CHANNEL`：新闻信号发布通道。【F:config/news_service.env.example†L19-L20】
- `NEWS_SERVICE_MARKET_DATA_URL`：新闻服务请求行情数据的基础地址。【F:config/news_service.env.example†L46-L47】
- `NEWS_SERVICE_REDIS_URL`：新闻服务 Redis 连接（未设置时支持自动配置）。【F:config/news_service.env.example†L56-L57】

### strategy
- `STRATEGY_MARKET_DATA_BASE_URL`：策略服务访问 `market_data` 的地址。【F:config/strategy_service.env.example†L39-L47】
- `STRATEGY_ORDERS_BASE_URL` / `STRATEGY_ORDERS_SERVICE_NAME`：订单服务地址或服务发现名称。【F:config/strategy_service.env.example†L64-L65】
- `STRATEGY_STATUS_CHANNEL` / `STRATEGY_METRICS_CHANNEL`：策略运行状态/指标通道。【F:config/strategy_service.env.example†L25-L31】

### front-end
- `VITE_API_BASE_URL` / `VITE_WS_URL`：前端访问后端 API/WS 的地址配置（未设置时默认同源）。【F:frontend/README.md†L13-L21】

### remote-ip
- `SERVICE_REMOTE_IP` / `REMOTE_IP`：服务注册或部署时的对外 IP，适配跨机访问与服务发现。【F:.env.example†L39-L40】
- `NEWS_SERVICE_SERVICE_REGISTRY_REMOTE_IP`：新闻服务注册的远端 IP（双机部署常用）。【F:config/news_service.env.example†L28-L33】

## 依赖关系

- **news 服务**：依赖 Redis（发布信号）、可能依赖 market_data（行情联动）、依赖模型文件目录。【F:config/news_service.env.example†L19-L47】
- **market_data 服务**：对策略服务提供行情接口或推送（策略端 `STRATEGY_MARKET_DATA_BASE_URL` 配置）。【F:config/strategy_service.env.example†L39-L47】
- **策略服务**：依赖 Redis（订阅信号）、orders 服务（下单）、数据库（策略状态/结果记录）。【F:config/strategy_service.env.example†L25-L101】
- **Redis**：Pub/Sub 通道（news → strategy、orders → strategy）。【F:config/news_service.env.example†L19-L20】【F:config/strategy_service.env.example†L68-L69】
- **数据库（MariaDB）**：订单/策略/风险等服务记录执行结果与状态。【F:.env.example†L49-L55】

## 常见问题排查

1. **Redis channel 无消息**
   - 确认 `NEWS_SERVICE_SIGNAL_CHANNEL` 与策略订阅的通道一致。【F:config/news_service.env.example†L19-L20】
   - 检查 Redis 连接配置 `NEWS_SERVICE_REDIS_URL` 是否正确。【F:config/news_service.env.example†L56-L57】
2. **服务注册失败**
   - 校验 `.env` 里的 `SERVICE_REMOTE_IP` / `REMOTE_IP`，以及新闻服务的 `NEWS_SERVICE_SERVICE_REGISTRY_REMOTE_IP` 设置。【F:.env.example†L39-L40】【F:config/news_service.env.example†L28-L33】
3. **market_data 调用异常**
   - 确认 `STRATEGY_MARKET_DATA_BASE_URL` 与 `NEWS_SERVICE_MARKET_DATA_URL` 是否指向可达地址。【F:config/strategy_service.env.example†L39-L47】【F:config/news_service.env.example†L46-L47】
4. **日志查看**
   - 服务日志统一输出至 `logs` 目录，可通过日志检查订阅、下单、执行回写等状态。【F:.env.example†L16-L19】

## 部署拓扑图

### 单机部署（全部服务同机）

```mermaid
graph LR
  subgraph Host
    Redis[(Redis)]
    DB[(MariaDB)]
    News[news service]
    Market[market_data]
    Strategy[strategy]
    Orders[orders]
    Risk[risk]
    Frontend[frontend]
  end

  News -->|signals| Redis
  Strategy -->|subscribe| Redis
  Strategy -->|orders api| Orders
  Orders --> Risk
  Market --> Strategy
  Orders --> DB
  Strategy --> DB
  Frontend -->|API/WS| Strategy
```

### 双机部署（行情/交易与新闻拆分）

```mermaid
graph LR
  subgraph Host_A[Host A: 交易侧]
    RedisA[(Redis)]
    DBA[(MariaDB)]
    StrategyA[strategy]
    MarketA[market_data]
    OrdersA[orders]
    RiskA[risk]
    FrontendA[frontend]
  end

  subgraph Host_B[Host B: 新闻侧]
    NewsB[news service]
  end

  NewsB -->|signals (Redis)| RedisA
  StrategyA -->|subscribe| RedisA
  StrategyA -->|orders api| OrdersA
  OrdersA --> RiskA
  MarketA --> StrategyA
  OrdersA --> DBA
  StrategyA --> DBA
  FrontendA -->|API/WS| StrategyA
```

> 双机部署时，确保 `SERVICE_REMOTE_IP` / `NEWS_SERVICE_SERVICE_REGISTRY_REMOTE_IP` 配置为对方可访问的地址，并开放 Redis 与服务端口。
