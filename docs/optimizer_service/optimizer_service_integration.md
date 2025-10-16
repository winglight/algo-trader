# Optimizer 服务主程序聚合与推送对接说明

## 1. 目标
- 在主程序内聚合 Optimizer 服务的任务提交、列表、详情与结果查询，使前端与外部系统统一访问 `/api/optimizer/*` 即可下发与跟踪寻优任务。
- 应用启动时根据配置自动加载 Optimizer 服务 OpenAPI，并在 WebSocket 网关注册 `optimizer.progress`、`optimizer.result` 频道，保证进度/结果推送与 Redis 事件保持一致。
- 通过集成测试验证代理路由的鉴权、请求体透传、响应解析与配置注册流程，为后续前端改造与任务追踪提供稳定基线。

## 2. 客户端与数据模型
- `src/server/optimizer.py` 定义 `OptimizerServiceClient` 及配套 Pydantic 模型，封装 `/optimizer/tasks` 系列接口，统一以 `OptimizerServiceResponseError`、`OptimizerServiceUnavailable` 表达下游异常，便于路由层转换 HTTP 状态。【F:src/server/optimizer.py†L1-L165】
- `OptimizerJobPayload`、`OptimizerJobResultPayload` 等模型在反序列化时会保留参数空间、指标、进度等字段，同时忽略未知字段以兼容服务端扩展，实现主程序 OpenAPI 与独立服务 schema 对齐。【F:src/server/optimizer.py†L21-L82】

## 3. 应用初始化
- `AppSettings` 新增 `optimizer_service_url`、`optimizer_request_timeout`，自动聚合 Optimizer OpenAPI 并将 `optimizer.progress`、`optimizer.result` 注册到 WebSocket 网关，默认映射名保持与 Redis 通道一致。【F:src/server/config.py†L38-L117】
- `create_app()` 会在启动时创建或复用 `OptimizerServiceClient`，并在 FastAPI 生命周期结束时自动关闭客户端，确保测试与生产环境资源释放一致。【F:src/server/application.py†L19-L122】【F:src/server/application.py†L139-L193】

## 4. 路由聚合
- 新增 `src/server/routes/optimizer.py` 将 `/api/optimizer/tasks`、`/api/optimizer/tasks/{job_id}`、`/api/optimizer/tasks/{job_id}/result` 代理到下游服务，复用主程序鉴权逻辑，并将下游异常映射为相应的 HTTP 状态码。【F:src/server/routes/optimizer.py†L1-L134】
- 新增 `/optimizer/dom/coverage` 代理，透传 `symbol`、`limit` 查询参数并返回 DOM 覆盖快照列表，失败时保持下游状态码用于排查。【F:src/server/routes/optimizer.py†L1-L183】
- `include_routes()` 已注册 Optimizer 路由，使其自动出现在主程序 OpenAPI 文档中。【F:src/server/routes/__init__.py†L6-L39】

## 5. 测试覆盖
- `tests/server/test_routes.py` 通过 `httpx.MockTransport` 模拟 Optimizer 服务，验证任务提交流程、列表/详情/结果查询、DOM 覆盖查询、Bearer Token 校验以及参数空间透传；测试同时断言应用设置自动注册 OpenAPI 与 WebSocket 频道。【F:tests/server/test_routes.py†L930-L1560】
- 前端补充 `loadOptimizerDomCoverage` thunk 与 `OptimizerJobList` 组件测试，覆盖 DOM 覆盖加载成功/失败分支，确保新卡片在不同状态下提示一致。【F:frontend/src/store/thunks/optimizer.domCoverage.test.ts†L1-L92】【F:frontend/src/features/optimizer/components/OptimizerJobList.test.tsx†L1-L63】

## 6. 配置与计划联动
- 《项目开发计划》已将“Optimizer | 主程序聚合与推送对接”标记为完成，记录代理、推送注册与测试补充情况。【F:docs/开发计划.md†L72-L75】
- 《项目开发规范与基线说明》同步登记 `OPTIMIZER_SERVICE_URL`、`OPTIMIZER_SERVICE_TIMEOUT` 变量及推送频道说明，便于部署环境统一配置。【F:docs/specification.md†L1-L78】

## 7. 前端改造要点
- 主程序前端新增 “策略优化中心” 页面 `frontend/src/pages/OptimizerPage.tsx`，整合任务提交表单、任务列表与详情面板，通过 `OptimizerRealtimeClient` 优先消费 WebSocket 推送并在断开时回退 `loadOptimizerJobs` 轮询。【F:frontend/src/pages/OptimizerPage.tsx†L1-L130】【F:frontend/src/services/optimizerRealtime.ts†L1-L288】
- 列表组件新增 DOM 覆盖信息卡，展示状态、时间范围与样本数，并支持一键刷新；详情面板同步显示覆盖摘要，便于跳转分析。【F:frontend/src/features/optimizer/components/OptimizerJobList.tsx†L1-L196】【F:frontend/src/features/optimizer/components/OptimizerJobDetail.tsx†L1-L228】
- 任务表单支持 JSON 参数空间与元数据输入，提交后自动触发列表刷新并提示回退信息，便于与后端 `/api/optimizer/tasks` 流程对齐。【F:frontend/src/features/optimizer/components/OptimizerJobForm.tsx†L1-L217】
