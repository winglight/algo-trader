# Risk 服务主程序聚合与推送对接说明

## 1. 目标
- 在主程序内复用 HTTP 客户端代理 Risk 服务的规则治理、评估与指标接口，保证前端与外部系统只需访问统一入口。
- 启动时自动聚合 Risk 服务的 OpenAPI，并在 WebSocket 网关注册 `risk.alert`、`risk.metric` 频道供通知中心与前端订阅。
- 通过集成测试验证 `/api/risk/*` 代理流程，确保鉴权、参数转发与响应结构与独立 Risk 服务保持一致。

## 2. 客户端与数据模型
- `src/server/risk.py` 定义 `RiskServiceClient`，封装规则 CRUD、评估、事件与指标查询，遇到错误会抛出统一的 `RiskServiceResponseError`/`RiskServiceUnavailable` 异常，便于路由层转换为 HTTP 状态码。【F:src/server/risk.py†L1-L215】
- 同文件内提供 `RiskRulePayload`、`OrderEvaluationRequest`、`RiskPerformanceSummary` 等 Pydantic 模型，保证主程序 OpenAPI 与独立服务 schema 保持一致，并在转换时允许忽略未知字段以兼容未来扩展。【F:src/server/risk.py†L17-L140】【F:src/server/risk.py†L155-L203】

## 3. 应用初始化
- `AppSettings` 新增 `risk_service_url`、`risk_request_timeout`，自动聚合 Risk OpenAPI 并注册 `risk.alert`、`risk.metric` 频道，同时允许外部自定义 Redis 频道映射。【F:src/server/config.py†L44-L107】【F:src/server/config.py†L109-L149】【F:src/server/config.py†L175-L216】
- `create_app()` 根据配置或注入的资源创建 `RiskServiceClient`，在应用生命周期结束时自动关闭连接，保证测试与生产环境资源释放一致。【F:src/server/application.py†L24-L118】【F:src/server/application.py†L148-L187】

## 4. 路由聚合
- 新增 `src/server/routes/risk.py` 将 `/api/risk/rules`、`/api/risk/evaluate/*`、`/api/risk/events`、`/api/risk/metrics` 代理到 Risk 服务，对下游异常转换为相应的 HTTP 错误，并复用主程序的鉴权逻辑。【F:src/server/routes/risk.py†L1-L177】
- `include_routes()` 注册 Risk 路由，确保文档聚合与鉴权、日志中间件自动生效。【F:src/server/routes/__init__.py†L1-L41】

## 5. 测试覆盖
- `tests/server/test_routes.py` 通过 `httpx.MockTransport` 模拟 Risk 服务，验证规则 CRUD、评估、事件与指标代理过程，并检查查询参数/请求体是否正确转发且需要 Bearer Token 才能访问。【F:tests/server/test_routes.py†L1-L239】

## 6. 配置与计划联动
- 《项目开发计划》已将“Risk 服务 | 主程序聚合与推送对接”标记为完成，记录聚合代理、WebSocket 注册与测试补充情况，作为进度基线。【F:docs/开发计划.md†L49-L53】
- 《项目开发规范与基线说明》同步登记 `RISK_SERVICE_URL`、`RISK_SERVICE_TIMEOUT` 环境变量，并说明主程序会自动聚合 Risk OpenAPI 及推送频道，便于部署配置统一管理。【F:docs/specification.md†L20-L27】
