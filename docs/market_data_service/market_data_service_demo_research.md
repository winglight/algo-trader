# Market Data 服务 Demo 代码调研

## 1. 基线与目标
- 《项目开发规范与基线说明》明确 Market Data 服务需负责行情订阅、DOM 深度与实时价格推送，并对外提供历史 K 线查询接口，是后续策略、风控等服务的行情来源。【F:docs/specification.md†L1-L96】
- 开发计划将本任务列为 Market Data 服务阶段的首要里程碑，为后续订阅实现、补数与 API 开发提供依据。【F:docs/开发计划.md†L47-L53】

## 2. Demo 代码结构梳理
### 2.1 DOM 深度订阅组件
- `DepthSubscriber` 直接基于 IBKR 连接管理器启动/停止 DOM 订阅，支持并发回调、订阅行数限制与重启逻辑；订阅成功后会以回调形式推送 bids/asks 快照并封装线程池异步执行。【F:demo/dom/depth_subscriber.py†L3-L252】
- 组件内部通过 `_resolve_ibkr_client()` 兼容旧版全局 `IBKRClient`，在订阅/取消时都走连接线程串行化，避免线程安全问题。【F:demo/dom/depth_subscriber.py†L256-L347】

### 2.2 DOM 服务封装
- `DOMService` 聚合 DOM 处理、信号跟踪、缓存与事件通知，初始化时注入 `DomCacheManager`、`DomStatsAggregator`、`SignalOutcomeTracker` 等组件并维护活跃订阅状态、自动启动配置及线程锁控制。【F:demo/dom/dom_service.py†L1-L188】
- `_on_depth_update` 等内部回调会整理快照、指标并通过内部监听器广播，同时记录最后一次行情，用于外部监控和告警逻辑。【F:demo/dom/dom_service.py†L189-L240】

### 2.3 缓存与指标管理
- `DomCacheManager` 将 DOM 快照与指标以本地 pickle 文件持久化，支持基于环境变量配置保留时长、定期清理历史数据并按标的拆分存储。【F:demo/dom/dom_cache.py†L1-L160】
- `DOMProcessor` 提供指标计算、事件标记与环形缓冲区封装，是 DOMService 生成信号与统计的核心算法依赖（详见 Demo 目录）。【F:demo/dom/dom_processor.py†L1-L120】

### 2.4 IB 接入封装
- `IBGatewaySettings` 支持从环境变量加载连接参数，并内置市场深度行数、队列容量等与行情有关的配置项，为服务化提供标准化入口。【F:src/ib/config.py†L1-L66】
- `IBAsyncClient` 暴露 `stream_market_depth` 与 `stream_real_time_price` 等协程，使用 `ib_async` 的 `reqMktDepth`/`reqMktData` 注册回调并统一通过异步队列输出，便于后续服务直接消费。【F:src/ib/client.py†L284-L345】

### 2.5 主程序中的市场数据编排
- 现有 FastAPI 主程序已提供 `MarketDataCatalog` 与 `BackfillManager`，负责本地行情目录扫描、范围索引及补数任务调度，可直接复用到独立 Market Data 服务的历史数据管理中。【F:src/server/market_data.py†L1-L167】

## 3. 现有能力评估
- **实时订阅链路**：Demo 已覆盖 DOM 订阅与多回调派发，但仍依赖旧版 `connection_manager`、`data_layer`，后续需要提炼出可复用的异步接口并替换 loguru/logging 及资源管理方式。【F:demo/dom/depth_subscriber.py†L35-L347】【F:demo/dom/dom_service.py†L18-L188】
- **指标与缓存**：DOM 处理器与缓存机制完整，可为服务化提供指标计算与本地快照持久化基线，但需梳理配置注入与目录规范以符合当前 `data/market-data` 结构。【F:demo/dom/dom_service.py†L93-L188】【F:demo/dom/dom_cache.py†L1-L160】【F:src/server/market_data.py†L55-L167】
- **IB 接口统一性**：`IBAsyncClient` 已具备行情流式 API，可替换 Demo 中直接操作 `ib.reqMktDepth` 的逻辑，构建更清晰的订阅生命周期管理。【F:demo/dom/depth_subscriber.py†L169-L241】【F:src/ib/client.py†L284-L345】

## 4. 后续工作建议
1. 基于 `IBAsyncClient` 封装新的订阅管理器，将 Demo 的线程池/回调模式改为标准异步队列输出，并对接统一日志与异常体系。
2. 梳理 DOM 指标和缓存模块的配置项，改造为依赖 `Market Data` 服务配置文件与 `data/market-data` 目录结构。
3. 结合主程序 `MarketDataCatalog`、`BackfillManager`，设计服务端 REST/队列接口，规划如何触发补数及同步目录索引。
4. 在完成异步订阅与缓存改造后，规划 Redis 推送与 WebSocket 转发策略，满足规范中关于实时行情与 DOM 频道的要求。
