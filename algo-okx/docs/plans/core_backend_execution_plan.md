# 主程序后端实施方案与任务拆解

## 背景与目标
- 依据《主程序后端（FastAPI 网关）开发计划》及《OKX算法交易系统需求与架构设计》中的架构原则，完成 OKX 版核心后端迁移。
- 交付一个位于 `algo-okx/src/core` 的 FastAPI 网关，负责统一 REST/WebSocket 接入、服务编排、任务调度以及公共依赖初始化。

## 阶段划分
1. **P0 - 基础设施迁移**：完成配置、应用工厂和依赖初始化骨架，确保服务可启动并加载核心资源。
2. **P1 - 接口层与协议适配**：迁移并调整 REST/WebSocket 路由、鉴权、模式定义，保证与 OKX 服务契约一致。
3. **P2 - 服务编排与消息流**：构建服务发现、任务队列、事件总线与 Redis 推送，打通内部微服务代理链路。
4. **P3 - OKX 客户端与网关集成**：实现 OKX REST/WebSocket 封装，与账户、行情、订单等服务联调。
5. **P4 - 观测性与交付**：完善日志、监控、健康检查、测试与文档，交付部署与 CI 资产。

## 详细任务列表
### P0 - 基础设施迁移
- **配置体系迁移**
  - 在 `algo-okx/config/settings.py` 设计 Settings 类，加载 `_env_shared.py`、`.env`，补充 OKX 相关配置段（API、WebSocket、限频、沙盒标记）。
  - 生成 `algo-okx/config/core.env.example`，列出核心环境变量，并在 `README` 中引用。
- **应用骨架搭建**
  - 在 `algo-okx/src/core/__init__.py` 实现 `create_app()`，初始化 FastAPI 应用、依赖注入容器、路由注册。
  - 创建 `algo-okx/src/core/events.py` 处理 `startup`/`shutdown`，管理数据库、Redis、消息队列、服务注册、WebSocket 管理器等生命周期。
- **目录结构落地**
  - 初始化包结构：`api`, `dependencies`, `schemas`, `services`, `workers`, `clients`, `utils` 等空包与 `__init__.py` 占位。
  - 建立 `algo-okx/packages` 公共库引用路径，确保与原项目兼容。

### P1 - 接口层与协议适配
- **鉴权与中间件**
  - 迁移 JWT 校验、角色权限中间件到 `algo-okx/src/core/dependencies/auth.py`，复用 `packages/auth` 与 `packages/security`。
  - 设置统一异常处理与响应格式。
- **REST 路由**
  - 在 `algo-okx/src/core/api/v1` 按子域划分：`accounts`, `orders`, `market`, `strategy`, `risk`, `system`。
  - 结合 OKX API 字段调整 Pydantic Schema（下单参数、行情订阅、风控策略）。
  - 通过 service proxies 将请求转发至对应微服务或内部客户端。
- **WebSocket 网关**
  - 在 `algo-okx/src/core/api/ws.py` 搭建统一 WS 入口，支持订阅 `okx.account.*`, `okx.market.*`, `okx.orders.*`, `okx.strategy.*`, `okx.risk.*` 频道。
  - 设计订阅协议、心跳机制、限流策略，并与 WS 管理器交互。
- **OpenAPI 与文档**
  - 配置 `docs_url`、`openapi_url`，合并服务文档，生成 `algo-okx/docs/api/core_openapi.json`。

### P2 - 服务编排与消息流
- **服务发现**
  - 迁移 `packages/service_registry` 并在 `startup` 注册 Account、Market Data、Orders、Risk、Strategy 服务端点。
  - 实现健康检查与自动重试逻辑，确保代理路由的可用性。
- **任务队列集成**
  - 复制原项目队列配置（Celery/RQ）至 `algo-okx/packages/message_bus`，并在核心后端初始化。
  - 编写 `workers` 消费脚本和管理命令（如 `algo-okx/scripts/run_core_worker.py`）。
- **事件与 Redis Pub/Sub**
  - 实现 `algo-okx/src/core/services/ws_manager.py` 负责连接管理、订阅映射、消息广播。
  - 构建 `algo-okx/src/core/services/event_bridge.py`，将 Redis Pub/Sub 消息转发到 WS 客户端及任务队列。
  - 定义统一事件命名规范与 payload schema。

### P3 - OKX 客户端与网关集成
- **OKX 客户端封装**
  - 在 `algo-okx/src/core/clients/okx` 建立 REST、WS 客户端：鉴权签名、时间同步、断线重连、限频控制。
  - 提供账户、交易、行情、风控配置接口，供微服务或代理使用。
- **服务代理实现**
  - 在 `services` 层实现对 Account、Orders、Market、Risk、Strategy 微服务的 HTTP/WS 调用包装，并处理重试、熔断。
  - 建立策略命令透传流程：策略指令 → 网关校验 → 队列 → Orders 服务 → 结果回推。
- **数据契约对齐**
  - 编写 schema 映射层，将 OKX 原始字段转换成内部统一格式，记录映射文档 `algo-okx/docs/manuals/core_field_mapping.md`。
  - 覆盖多资产（现货/永续）场景，支持子账户标识。

### P4 - 观测性与交付
- **日志与监控**
  - 迁移 `logging.yaml`，添加 OKX service tag、WS/REST 指标。
  - 集成 Prometheus 指标暴露 `/metrics`，并在 `docs/monitoring` 添加仪表盘模板。
- **健康检查与运维**
  - 实现 `/health`, `/readiness`, `/metrics` 路由，覆盖依赖状态检测。
  - 在 `docker/core.Dockerfile`、`scripts/start_core.sh` 编写容器及启动脚本。
- **测试与 CI**
  - 编写 `tests/integration/test_core_gateway.py`：登录、下单、策略透传、WS 推送。
  - 配置 `pipelines/core.yml` CI 流程：lint、pytest、镜像构建。
  - 准备 Mock/沙盒依赖，更新 `requirements/core.txt`。
- **文档交付**
  - 输出 `docs/manuals/core_api_usage.md`（API/WS 指南）、`docs/manuals/core_deployment.md`（部署步骤）。
  - 在 `docs/plans/progress.md` 记录阶段完成情况。

## 资源与依赖
- 依赖公共包迁移：`packages/auth`, `packages/security`, `packages/service_registry`, `packages/message_bus`, `packages/notifier`, `packages/okx_client`。
- 运行依赖：Redis、PostgreSQL/Mongo、消息队列（Celery Broker/Backend）、Prometheus。
- 外部接口：OKX REST/WebSocket（模拟盘与实盘），内部微服务 HTTP/WS。

## 风险与缓解措施
- **OKX 限速**：在客户端封装层实现限频队列与退避重试，提供可配置参数。
- **微服务未完成**：通过 Mock 或占位服务进行联调测试，确保网关提前可用。
- **事件风暴/内存压力**：WS 管理器引入订阅限制、批量推送、超时清理策略。
- **配置复杂度**：提供示例 `.env` 和 `scripts/setup_env.sh` 自动化生成。

## 里程碑验收标准
- P0 完成：`create_app` 可启动，基础路由 `/health` 返回 200，核心依赖成功初始化。
- P1 完成：REST/WS 接口可转发 Mock 服务，OpenAPI 文档生成。
- P2 完成：Redis Pub/Sub → WS 广播链路打通，任务队列消费成功。
- P3 完成：OKX 沙盒下单成功、策略指令透传验证通过。
- P4 完成：集成测试与 CI 全绿，Docker 镜像构建并可运行。

## 交付节奏与报告
- 每阶段结束输出：阶段总结、问题清单、下一阶段计划。
- 在 `docs/plans/progress.md` 维护进度表，标注日期与负责人。
- 与前端、微服务团队保持周会同步，收集需求变更并更新本方案。
