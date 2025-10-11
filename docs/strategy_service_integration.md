# Strategy 服务主程序聚合与推送对接说明

## 1. 目标
- 在主程序内聚合 Strategy 服务的模板查询、生命周期管理、参数/调度更新、绩效与实时指标接口，前端与外部系统仅需调用 `/api/strategy/*` 即可完成策略运维。
- 启动阶段根据配置自动注册 Strategy 服务 OpenAPI，并将 `strategy.status`、`strategy.metric` 频道加入 WebSocket 网关以转发运行状态与实时指标。
- 通过集成测试验证代理路由的鉴权、参数透传与响应结构，确保与独立 Strategy 服务保持一致。

## 2. 客户端与数据模型
- `src/server/strategy.py` 新增 `StrategyServiceClient`，封装模板/策略列表、创建、启停、删除、参数与调度更新、绩效与实时指标等调用，统一以 `StrategyServiceResponseError`、`StrategyServiceUnavailable` 表达下游异常，便于路由层转换为 HTTP 状态码。【F:src/server/strategy.py†L30-L347】
- 同文件提供 `StrategyTemplatePayload`、`StrategyRecordPayload`、`StrategyPerformancePayload` 等 Pydantic 模型，既校验请求/响应结构，又允许忽略未知字段以兼容后续扩展。【F:src/server/strategy.py†L30-L159】

## 3. 应用初始化
- `AppSettings` 引入 `strategy_service_url`、`strategy_request_timeout`，在实例化时自动聚合 Strategy OpenAPI，并向 WebSocket hub 注册 `strategy.status`、`strategy.metric` 频道与默认映射。【F:src/server/config.py†L36-L155】
- `create_app()` 根据设置或注入的 `AppResources` 初始化 `StrategyServiceClient`，并在应用生命周期结束时负责关闭 HTTP 客户端，保持资源释放对称。【F:src/server/application.py†L22-L209】

## 4. 路由聚合
- 新建 `src/server/routes/strategy.py` 将 `/api/strategy/templates`、`/api/strategy`、`/api/strategy/{strategy_id}/*` 等接口代理到下游服务，所有路由沿用主程序的认证逻辑，并对错误进行统一转换。【F:src/server/routes/strategy.py†L11-L360】
- `include_routes()` 已注册 Strategy 路由，使其自动出现在主程序 OpenAPI 与文档聚合页面中。【F:src/server/routes/__init__.py†L7-L40】

## 5. 测试覆盖
- `tests/server/test_routes.py` 使用 `httpx.MockTransport` 模拟 Strategy 服务，验证模板/策略列表、创建、启停、参数与调度更新、绩效与指标查询等代理流程，同时断言查询参数与请求体正确透传，且访问需要 Bearer Token。【F:tests/server/test_routes.py†L320-L629】

## 6. 配置与计划联动
- 《项目开发计划》已将“Strategy 服务 | 主程序聚合与推送对接”标记为完成，记录聚合代理、WebSocket 注册与测试补充情况。【F:docs/开发计划.md†L61-L65】
- 《项目开发规范与基线说明》同步登记 `STRATEGY_SERVICE_URL`、`STRATEGY_SERVICE_TIMEOUT` 环境变量及对应的 WebSocket 频道说明，方便部署环境统一配置。【F:docs/specification.md†L27-L73】
