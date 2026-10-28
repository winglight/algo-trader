# Risk 服务 API 与事件发布实现说明

## 1. 目标
- 暴露 Risk 服务的 REST API，包括规则治理、评估接口以及风险事件/绩效指标查询。
- 将 `RiskEngine` 产生的事件通过 Redis 发布到 `risk.alert` 与 `risk.metric` 通道，为主程序和前端推送提供数据源。
- 在服务内部累积告警、动作与收益指标统计，为风控绩效回溯与报表输出提供基础数据。

## 2. 应用结构
- `src/risk_service/application.py`：FastAPI 工厂，负责日志、Redis 连接、请求 ID 中间件与路由注册。【F:src/risk_service/application.py†L1-L78】
- `src/risk_service/config.py`：定义 `RiskServiceSettings`，支持 CORS、Redis 通道、事件历史长度与绩效指标聚合字段的环境化配置。【F:src/risk_service/config.py†L1-L76】
- `src/risk_service/resources.py`：声明资源容器，允许在测试或部署时注入自定义 `RiskEngine`、`RedisClientManager` 或发布器。【F:src/risk_service/resources.py†L1-L24】
- `src/risk_service/service.py`：封装风控规则 CRUD、评估流程、事件发布与绩效统计核心逻辑。【F:src/risk_service/service.py†L1-L214】
- `src/risk_service/schemas.py`：Pydantic Schema，将风控规则、评估请求/响应以及绩效摘要结构化输出。【F:src/risk_service/schemas.py†L1-L168】
- `src/risk_service/routes/`：按功能拆分 REST 路由，覆盖规则管理、评估、历史事件与健康检查接口。【F:src/risk_service/routes/__init__.py†L1-L18】【F:src/risk_service/routes/rules.py†L1-L59】【F:src/risk_service/routes/evaluation.py†L1-L40】【F:src/risk_service/routes/metrics.py†L1-L44】【F:src/risk_service/routes/system.py†L1-L30】

## 3. 主要能力
### 3.1 风控规则治理
- `/risk/rules`：支持列表、创建/更新（PUT/POST）及删除规则，使用 `RiskRulePayload` 与 `RiskRule` 数据类互转。
- 通过 `RiskService.upsert_rule()` 将规则写入 `RiskEngine`，并可随时查询单条规则详情。【F:src/risk_service/routes/rules.py†L19-L59】

### 3.2 评估接口
- `/risk/evaluate/order`：接收下单请求上下文，调用 `RiskService.evaluate_order()` 返回是否允许提交及触发的事件列表。【F:src/risk_service/routes/evaluation.py†L20-L32】
- `/risk/evaluate/position`：对持仓执行风控检查，返回触发的动作及指标。【F:src/risk_service/routes/evaluation.py†L34-L40】

### 3.3 事件发布与绩效统计
- `RiskService` 内部使用 `RiskPerformanceTracker` 维护事件历史（默认 200 条）与事件等级、动作类型的计数，同时聚合 `unrealized_pnl`、`realized_pnl` 等指标总和。【F:src/risk_service/service.py†L63-L146】
- 每次触发事件时：
  - 将事件序列化并发布到 `settings.alerts_channel`（默认 `risk.alert`）。
  - 若 `publish_metrics=True`，同步发布聚合快照至 `settings.metrics_channel`（默认 `risk.metric`）。
  - API `/risk/events` 与 `/risk/metrics` 可分别拉取最近事件与绩效摘要。【F:src/risk_service/service.py†L148-L206】【F:src/risk_service/routes/metrics.py†L19-L44】

### 3.4 实时行情与仓位订阅
- `RiskDataMonitor` 在 FastAPI 生命周期内启动，基于 `MARKET_DATA_REDIS_*` 与 `ACCOUNT_REDIS_POSITIONS_CHANNEL` 订阅行情与仓位更新，持续写入 `RiskStateStore`。【F:src/risk_service/subscribers.py†L1-L154】【F:src/risk_service/state.py†L1-L166】
- `RiskStateStore` 暴露 `get_price()`、`get_position()` 等方法，`RiskService.evaluate_order()` / `evaluate_position()` 在调用时若请求未携带最新行情或仓位，会自动回落到缓存数据，确保固定/拖尾止损与仓位限制依赖实时信息。【F:src/risk_service/service.py†L1-L214】【F:src/risk_service/routes/evaluation.py†L20-L56】
- 新增的集成测试验证 Redis 推送驱动的缓存更新、风控评估流程以及订阅断开后的重连逻辑，确保服务在长时间运行中能够持续消费行情事件。【F:tests/risk/test_risk_monitor.py†L1-L132】【F:tests/risk/test_state_store.py†L1-L111】

### 3.5 手动解除全局停牌

`POST /risk/global-halt/clear` 在同一 Redis 事务中清除目标账户的停牌、触发快照和通知去重标记，并保存解除时的风险基线。权益高点、真实盈亏、连亏记录、历史通知和账户规则不变。带 `reset_request_id` 的重复请求只读取原回执，不能再次解除后续的新停牌。

后台评估使用该账户持久化的解除基线，避免重复消费相同风险证据：

- 连亏规则比较实际亏损成交序列及笔数；相同历史成交在刷新、进程重启或跨日后不再重新停牌。新增亏损或另一组达到阈值的亏损成交仍可触发。
- 回撤和每日亏损比较同一交易日解除时的指标；未恶化的已确认指标不再触发，进一步恶化或进入新交易日后按规则重新判断。
- 对应规则阈值变化后重新判断；缺失或无效配置不作为解除前置，之后恢复有效配置时重新评估。

诊断接口继续展示真实指标和原始阈值命中情况，停牌状态以 `daily_halt` 和 `halt_until` 为准，不能仅凭旧通知或原始指标推断仍处于停牌。

## 4. 环境变量
| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `RISK_APP_NAME` / `RISK_APP_VERSION` / `RISK_APP_DEBUG` | FastAPI 应用元数据 | `Risk Service` / `0.1.0` / `false` |
| `RISK_DOCS_URL` / `RISK_REDOC_URL` / `RISK_OPENAPI_URL` | 文档端点路径 | `/docs` / `/docs` / `/openapi.json` |
| `RISK_CORS_ENABLED` / `RISK_CORS_ALLOW_ORIGINS` / `RISK_CORS_ALLOW_METHODS` / `RISK_CORS_ALLOW_HEADERS` | CORS 控制 | 关闭 / `*` |
| `RISK_REQUEST_ID_HEADER` | 请求 ID 头部名称 | `X-Request-ID` |
| `RISK_ALERTS_CHANNEL` | 风险事件 Redis 通道 | `risk.alert` |
| `RISK_METRICS_CHANNEL` | 绩效快照 Redis 通道 | `risk.metric` |
| `RISK_PUBLISH_METRICS` | 是否同步发布绩效快照 | `true` |
| `RISK_EVENT_HISTORY_LIMIT` | 内存中保留的事件条数 | `200` |
| `RISK_PERFORMANCE_METRICS` | 需累积的指标字段（逗号分隔） | `unrealized_pnl,realized_pnl` |

## 5. 接口与通道对接建议
- 主程序聚合 `/risk/rules`、`/risk/evaluate/*`、`/risk/events`、`/risk/metrics` 至 `/docs`，并在 WebSocket 网关注册 `risk.alert`、`risk.metric` 两个推送频道（详见《Risk 服务主程序聚合与推送对接说明》）。【F:docs/risk_service_integration.md†L1-L33】
- 前端加载规则与绩效时可通过 REST 初始化数据，并订阅 `risk.alert` 获取实时告警；指标推送中断时可调用 `/risk/metrics` 回补统计数据。

## 6. 测试覆盖
- `tests/risk/test_service_api.py`：验证服务层 CRUD、事件发布、API 全流程及 Redis 发布次数，确保通道和统计正确。【F:tests/risk/test_service_api.py†L1-L116】
- `tests/risk/test_service_integration.py`：模拟账户持仓与订单联动，验证风控事件发布、指标累积与规则重启后的状态恢复能力。【F:tests/risk/test_service_integration.py†L1-L93】
