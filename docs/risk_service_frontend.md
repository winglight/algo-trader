# Risk 服务前端改造与回退策略说明

## 1. 目标
- 在 React 前端中直接消费主程序聚合的 `/api/risk/*` 接口，替换原有静态占位数据。
- 提供风险指标、规则列表与事件流的可视化面板，并统一接入告警通知体系。
- 当 WebSocket 订阅不可用时自动降级为基于 HTTP 的轮询回退，保证风险数据可恢复。

## 2. 数据获取
- `initializeDashboard` 在登录成功后并行请求风控规则、指标与事件列表，失败时会记录日志并回退至内置样例数据，同时重置风控状态存储。【F:frontend/src/store/thunks/initializeDashboard.ts†L5-L102】
- 新增 `loadRiskOverview` 异步 Action，在风险页面进入时主动刷新规则、指标与最近事件，使用全量覆盖避免重复或缺失。【F:frontend/src/store/thunks/loadRiskOverview.ts†L1-L35】
- `riskApi.ts` 统一封装 REST 调用与响应映射，输出 `mapRiskRules`、`mapRiskMetrics`、`mapRiskEvents` 等帮助方法，前端组件只依赖领域化后的结构。【F:frontend/src/services/riskApi.ts†L1-L196】

## 3. 状态管理
- `riskSlice` 扩展为维护规则列表、指标快照、事件队列与回退模式，支持规则增量更新、事件去重和指标同步；同时复用 `initializeDashboard`、`loadRiskOverview` 的状态流，保证面板与仪表盘一致。【F:frontend/src/store/slices/riskSlice.ts†L1-L128】
- 仪表盘初始化时会把远端指标应用到规则条目上，风险页面再次刷新时同样会套用最新指标，确保两个视图中看到的规则状态一致。

## 4. 实时订阅与回退
- `RiskRealtimeClient` 复用 `/ws/events` 渠道订阅 `risk.alert`、`risk.metric`，接收到告警后推入风险事件队列并同步写入通知中心；指标推送则实时覆盖到风控状态中。【F:frontend/src/services/riskRealtime.ts†L1-L213】
- 当缺少 Token 或 WebSocket 断开时，客户端会切换到 `http-polling` 模式，按 20 秒轮询 `/api/risk/metrics` 与 `/api/risk/events`，并在状态切换时对外展示当前回退模式。

## 5. 页面与组件
- 仪表盘上的 `RiskRulesPanel` 现以真实数据渲染，新增仓位限制、止损/止盈偏移、跟踪参数与最近事件等列，以便快速审查规则健康度。【F:frontend/src/features/dashboard/components/RiskRulesPanel.tsx†L1-L116】
- 新增 `RiskMetricsPanel`、`RiskEventsPanel` 组件分别展示累计事件、执行动作、最后告警时间以及事件明细列表，风险页面整合后形成“指标 + 规则 + 告警”的三列布局。【F:frontend/src/features/risk/components/RiskMetricsPanel.tsx†L1-L48】【F:frontend/src/features/risk/components/RiskEventsPanel.tsx†L1-L47】【F:frontend/src/pages/RiskRulesPage.tsx†L1-L67】
- 风险页面在加载中与异常状态下提供统一的 `LoadingIndicator`/`RouteError` 反馈，避免空白页面。

## 6. 与通知体系的衔接
- 所有 `risk.alert` 推送都会同步转换成通知中心条目（severity 根据 level 自动映射），从而在仪表盘通知栏与风险页同时可见。【F:frontend/src/services/riskRealtime.ts†L93-L151】

## 7. 后续建议
- 根据后端能力补充规则 CRUD 与启停操作，在 `RiskRulesPanel` 操作列中注入交互。
- 结合风险事件中的 `metrics` 字段扩展更多图表展示（如最大回撤、逐笔盈亏曲线），丰富风险分析能力。
