# 主程序后端（FastAPI 网关）开发计划

## 目标范围
- 在 `algo-okx/src/core`（新建）中复刻现有 `src` 下 FastAPI 网关的模块划分，包括 `api`, `dependencies`, `schemas`, `services`, `events`, `workers` 等子包。
- 保留集中式 `create_app` 应用工厂、启动/关闭事件、任务队列消费、WebSocket 中枢以及 Redis、Mongo、PostgreSQL、InfluxDB 等公共依赖初始化。
- 提供统一 REST + WebSocket 接入层，对 Account、Market Data、Orders、Risk、Strategy 微服务的代理路由与消息桥接进行 OKX 版适配。

## 核心任务
1. **项目骨架迁移**
   - 在 `algo-okx/src/core/__init__.py` 中创建应用工厂，复制原项目 `src/__init__.py` 的结构与依赖注入流程。
   - 迁移 `config` 读取逻辑到 `algo-okx/config/settings.py`，统一加载 `.env`、`_env_shared.py`，并暴露 OKX 相关配置段。
   - 在 `algo-okx/src/core/events.py` 处理启动/关闭事件，挂载 Redis、任务队列、WebSocket 管理器、服务注册客户端。
2. **API 网关与路由**
   - 将现有 `src/api` 下的路由复制到 `algo-okx/src/core/api`，根据 OKX 账户/订单字段调整请求/响应模型。
   - 在 `algo-okx/src/core/api/v1` 中定义账户、订单、行情、策略、风控子路由，代理对应服务的 REST/WS 调用。
   - 维护 OpenAPI 文档聚合与 JWT 鉴权，复用现有 `packages/auth` 与 `packages/security` 模块。
3. **WebSocket 中枢与推送**
   - 在 `algo-okx/src/core/services/ws_manager.py` 中迁移会话管理、频道订阅、断线重连、心跳检测逻辑。
   - 将行情、订单、账户、策略、风控事件通过 Redis pub/sub 转发到 WebSocket 客户端，统一命名空间 `okx.*`。
4. **服务发现与任务队列**
   - 迁移当前项目 `packages/service_registry`、`packages/message_bus` 到 `algo-okx/packages`，并在后端初始化时注册各微服务端点。
   - 适配 Celery/RQ（依原项目使用的队列）连接配置，确保批量任务、定时任务可共享运行环境。
5. **OKX 客户端适配**
   - 在 `algo-okx/src/core/clients/okx` 中实现 REST/WebSocket 客户端封装，支持现货与永续交易。
   - 提供签名、时间同步、限频保护等工具模块，供订单与行情服务共用。
6. **日志与监控**
   - 在 `algo-okx/config/logging.yaml` 复制原日志配置，增加 OKX tag。
   - 保持 Prometheus/StatsD 指标导出，迁移健康检查端点 `/health`、`/readiness`。
7. **测试与验收**
   - 在 `algo-okx/tests/integration/test_core_gateway.py` 新建端到端测试，覆盖登录、手动下单、策略指令透传。
   - 复用现有 `tests/utils` 工具，适配 OKX mock 服务器。

## 交付清单
- `algo-okx/src/core` 后端源代码及依赖包。
- `algo-okx/config` 下的环境模板（`core.env.example`）、日志配置、队列配置。
- Docker 入口（`algo-okx/docker/core.Dockerfile`）与启动脚本（`algo-okx/scripts/start_core.sh`）。
- 测试脚本与 CI 配置更新（`algo-okx/.github/workflows/core.yml`）。

## 验收标准
- 主程序后端在开发、测试、生产环境可启动并通过健康检查。
- 账户、订单、行情、风险、策略 API 能正常代理对应微服务，响应时间与原项目一致。
- WebSocket 推送覆盖账户、订单、行情、策略、风险事件，并通过前端联调。
- 集成测试通过，且能在 OKX 模拟盘完成手动下单与策略触发。
