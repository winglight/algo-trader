# 主程序前端（React SPA）开发计划

## 目标范围
- 在 `algo-okx/frontend` 中复制现有 `frontend` 目录结构（`src`, `public`, `config-overrides.js`, `package.json` 等），适配 OKX 数据结构。
- 保持仪表盘、手动下单、策略管理、风险监控、行情展示、通知与日志模块的布局、路由与权限控制。
- 替换所有 API/WebSocket 数据源为新的 `algo-okx/src/core` 网关提供的接口，并匹配新的频道命名与消息格式。

## 核心任务
1. **项目初始化**
   - 复制 `frontend/package.json` 至 `algo-okx/frontend/package.json`，调整项目名称、OKX 专用依赖（如 OKX 合约枚举）。
   - 在 `algo-okx/frontend/.env.example` 中定义核心环境变量（API_BASE_URL、WS_URL、AUTH_ENDPOINT、OKX_PRODUCT_TYPES）。
   - 同步 `frontend/config`、`frontend/scripts` 中的构建脚本，更新路径与输出目录。
2. **状态管理与数据层**
   - 在 `algo-okx/frontend/src/store` 复制 Redux/RTK（或 Zustand）实现，更新 slices 以适配 OKX 字段（如 `instType`, `lever`, `posSide`）。
   - 统一封装 `algo-okx/frontend/src/services/apiClient.ts`、`wsClient.ts`，实现自动重连、心跳与鉴权。
   - 添加 Mock 服务与 fixtures 以支持前后端联调前的本地开发。
3. **页面与组件迁移**
   - 仪表盘页（Dashboard）：重建账户、持仓、订单、策略、风控、行情的卡片组件，并更新表格列映射。
   - 交易终端（Trading Terminal）：调整手动下单面板以支持现货/永续下单参数（杠杆、保证金模式、触发条件）。
   - 策略中心、风险控制、行情订阅、日志/通知等页面同步迁移，更新国际化文案和表单校验。
4. **实时推送与图表**
   - 在 `algo-okx/frontend/src/hooks` 创建新 hooks 订阅 WebSocket 渠道（`okx.account`, `okx.orders`, `okx.market.*`）。
   - 更新行情图表组件（基于 ECharts/Recharts）以支持 OKX K 线、深度、成交数据。
5. **权限与会话管理**
   - 迁移登录/权限模块，复用 JWT 签发流程；支持多角色（Trader, Analyst, Admin）。
   - 集成 MFA/设备绑定（如原项目提供），并更新路由守卫。
6. **构建与部署**
   - 在 `algo-okx/docker/frontend.Dockerfile`、`algo-okx/scripts/deploy_frontend.sh` 编写构建与部署脚本。
   - 更新 `algo-okx/pipelines/frontend.yaml`（如使用 CI/CD）以自动执行 lint、测试、构建与发布。
7. **测试与验收**
   - 迁移组件测试（Jest/RTL）、端到端测试（Playwright/Cypress）到 `algo-okx/frontend/tests`，覆盖关键交互。
   - 编写联调手册 `algo-okx/docs/manuals/frontend_integration.md`，列出频道、API 对应关系。

## 交付清单
- 完整的 `algo-okx/frontend` 代码与依赖配置。
- 构建与部署脚本、Dockerfile、CI 工作流。
- Mock/Fixture 数据、联调文档。

## 验收标准
- 前端可在开发模式连接 OKX 模拟服务并展示实时数据。
- 手动交易、策略管理、风险监控、行情查看等主要功能无报错，交互与原项目一致。
- 构建产物可通过 Nginx/静态服务器部署，并与新后端实现端到端联通。
- 自动化测试全部通过，关键指标（首屏、可用性）满足原项目基线。
