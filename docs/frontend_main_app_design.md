# 主程序前端需求确认与原型设计

## 1. 背景与目标
- 目标：按照《开发需求文档》中对主程序前端的描述，梳理主界面所需的业务信息、交互能力与布局原型，为后续的框架搭建与组件开发提供清晰蓝图。
- 范围：涵盖登录后的单页应用（SPA）主界面、通知/日志弹窗、策略与风险规则管理面板、行情图表区域，以及与主程序后端、Redis/WebSocket 的交互方案。

## 2. 角色与关键场景
### 2.1 角色画像
1. **交易管理员（Admin）**：具备读写权限，负责策略上线、风险规则配置、监控账户与订单。
2. **风控人员**：关注风险规则状态、账户告警，需要快速浏览止损/止盈设置及历史日志。
3. **运维/开发**：需要查看系统状态、日志与通知，以判断服务运行情况。

### 2.2 核心使用场景
- 登录与认证：通过 NavBar 的登录弹窗输入凭据，获取 JWT 并持久化。
- 行情监控：在中部图表中查看实时 K 线、成交量与最新行情价，必要时叠加风险价格线或策略信号标记。
- 账户与持仓查看：在左侧面板查看账户余额、PnL 及当前持仓，并根据 WebSocket 推送实时刷新。
- 订单管理：浏览订单列表、撤单、批量撤单、手动下单。
- 风险规则管理：新增/编辑/启用/禁用/删除风险规则，查看规则细节。
- 策略控制：查看策略状态、启动/停止策略、修改策略参数。
- 通知与日志查看：通过导航栏入口打开弹窗查看最新通知、筛选日志。

## 3. 功能需求确认
| 模块 | 功能点 | 数据来源/接口 | 推送/刷新机制 |
| --- | --- | --- | --- |
| 导航栏 NavBar | 登录/登出、连接状态、通知入口、系统日志入口 | `/api/login`、WebSocket 状态频道 | 登录后刷新用户状态、心跳/状态推送 |
| 账户信息 | 显示账户净值、可用资金、浮动盈亏等摘要 | `/api/account`、`account_snapshot` 事件 | 初次加载 REST 获取，后续 WebSocket 增量 |
| 持仓面板 | 列出持仓合约、数量、成本、浮动盈亏 | `/api/positions`、`account_snapshot` | 同上 |
| 订单列表 | 展示历史与当前订单、撤单、批量撤单、下单入口 | `/api/orders`、`/api/orders/{id}`、`order_update` 事件 | REST 分页 + WebSocket 行级更新 |
| 风险规则 | 列出规则、增删改查、启用/停用、查看 ATR 等高级参数 | `/api/risk_rules`、`risk_rules` 广播 | 初次加载 REST，规则变更通过广播推送 |
| 策略列表 | 查看策略状态、启停、编辑参数、新增策略 | `/api/strategies`、`strategy_event` 事件 | 定时轮询 + 事件驱动刷新 |
| 行情图表 | TradingView 或等效图表，支持多周期、历史数据加载、实时更新 | `/api/historical_data`、`market.tick`/`market.bar` 事件 | 自定义 datafeed + WebSocket 更新 |
| 通知中心 | 列表展示通知、标记已读/清空 | `/api/notifications`、`notification` 推送 | REST 初始化 + WebSocket |
| 日志弹窗 | 筛选并展示日志、查看统计视图 | `/api/logs`、`/api/logs/stats` | REST 查询 |
| DOM 深度视图 | 辅助显示盘口深度 | `/api/market_depth`、`market.depth` | WebSocket 推送（可选） |

## 4. 信息架构与布局原型
### 4.1 页面结构
```
+--------------------------------------------------------------------------------+
| Top NavBar: Logo | Symbol Selector | Connection Status | Notifications | Logs |
+-------------------------+--------------------------------------+----------------+
| Left Sidebar            |              Main Chart Area         | Right Sidebar  |
|-------------------------+--------------------------------------+----------------|
| Account Summary Card    | [TradingView Candlestick Chart]      | Risk Rules     |
| Positions Table         | - Symbol Tabs                        | Strategies     |
| Orders Table            | - Timeframe Switcher                 | Optional Depth |
| Order Actions (Modal)   | - Overlay Indicators & Lines         |                |
+-------------------------+--------------------------------------+----------------+
| Footer (optional): status tips, last update timestamps                        |
+--------------------------------------------------------------------------------+
```
- 左侧侧边栏采用卡片/表格垂直排列，可滚动；中部图表区域自适应剩余空间，右侧侧栏用于配置型面板。
- 图表区域上方提供工具栏：标的切换、时间周期、订阅控制、下单快捷按钮。
- 弹窗统一使用中心弹窗，遮罩背景。

### 4.2 关键界面原型说明
1. **登录弹窗**：包含用户名、密码输入框、记住我选项。成功登录后关闭弹窗、更新全局状态。
2. **订单列表**：表格列包含订单 ID、合约、方向、数量、类型、价格、状态、来源、更新时间、操作（撤单）。顶部包含筛选条件（时间范围、状态）。
3. **风险规则面板**：表格列包含合约、规则类型（固定/追踪）、止损价、止盈价、ATR 参数、启用状态、最近修改时间、操作按钮（编辑/启用/禁用/删除）。
4. **策略面板**：展示策略名称、标的、状态、运行模式、最近信号/绩效摘要，操作按钮包括详情（弹窗显示参数与日志）、启停、删除。
5. **通知与日志弹窗**：采用标签式布局，通知列表按严重度着色；日志弹窗提供过滤表单（模块、级别、起止时间）、结果区域支持分页。

## 5. 组件与状态管理设计
### 5.1 组件划分
- `AppShell`：负责整体布局与路由（若后续扩展多页面）。
- `NavBar`、`LoginModal`、`NotificationDrawer`、`LogsModal`。
- `AccountPanel`、`PositionsPanel`、`OrdersPanel`、`OrderFormModal`。
- `RiskRulesPanel`、`RiskRuleForm`。
- `StrategiesPanel`、`StrategyDetailModal`、`StrategyForm`。
- `ChartArea`、`SymbolToolbar`、`DepthPanel`。
- 公共组件：`StatusBadge`、`DataTable`、`ConfirmDialog`、`PaginationControls`。

### 5.2 状态管理
- 使用 Redux Toolkit 配合 RTK Query：
  - `authSlice`：管理 JWT、用户信息、登录状态。
  - `accountSlice`：账户与持仓快照，处理 `account_snapshot` 推送。
  - `ordersApi`、`riskRulesApi`、`strategiesApi`：REST 查询 + 变更操作的缓存。
  - `realtimeSlice`：封装 WebSocket 连接状态、订阅列表。
  - `notificationsSlice`：未读通知、已读历史。
- 使用 WebSocket 中央服务监听推送，分发到各 Slice；提供自动重连与指数退避策略。

### 5.3 数据流
1. 登录成功 -> 保存 JWT -> 配置 axios/RTK Query header -> 刷新所有首屏数据。
2. 组件挂载时发起初始化 REST 请求；同时注册 WebSocket 订阅。
3. 收到推送时通过 Redux dispatch 更新对应 store，从而驱动 UI。
4. 表单提交成功后触发刷新逻辑（例如新增风险规则后重新拉取列表）。

## 6. 服务接口映射
| 前端动作 | HTTP API | WebSocket 事件 |
| --- | --- | --- |
| 登录 | `POST /api/login` | `connection_status` |
| 获取账户摘要 | `GET /api/account` | `account_snapshot` |
| 获取持仓 | `GET /api/positions` | `account_snapshot` |
| 查询订单 | `GET /api/orders`（分页） | `order_update`, `order_filled` |
| 下单 | `POST /api/orders` | `order_ack` |
| 撤单 | `DELETE /api/orders/{id}` | `order_cancelled` |
| 批量撤单 | `POST /api/cancel_all_orders` | `order_cancelled` |
| 获取风险规则 | `GET /api/risk_rules` | `risk_rules` |
| 新增/更新风险规则 | `POST /api/risk_rules`、`PUT /api/risk_rules/{id}` | `risk_rules` |
| 启用/禁用风险规则 | `PATCH /api/risk_rules/{id}/toggle` | `risk_rules` |
| 删除风险规则 | `DELETE /api/risk_rules/{id}` | `risk_rules` |
| 获取策略列表 | `GET /api/strategies` | `strategy_event` |
| 启动/停止策略 | `POST /api/strategies/{id}/start`、`/stop` | `strategy_event` |
| 通知列表 | `GET /api/notifications` | `notification` |
| 日志查询 | `GET /api/logs`、`GET /api/logs/stats` | N/A |
| 行情历史 | `GET /api/historical_data` | `market.tick`, `market.bar` |
| DOM 深度 | `GET /api/market_depth`（可选） | `market.depth` |

## 7. 交互细节与状态逻辑
- **连接状态指示**：NavBar 显示当前 WebSocket 是否连接、最后心跳时间；断线时弹出提醒，可手动重试。
- **加载与错误处理**：所有表格在加载时显示骨架屏，失败时展示错误提示并可重试。表单提交失败时显示后端返回的错误信息。
- **权限控制**：基于 JWT 中的角色（Admin/Viewer）控制按钮可用性，例如访客禁用下单与策略修改。
- **数据刷新策略**：表格数据支持手动刷新按钮；当 WebSocket 恢复连接时自动触发一次全量刷新防止数据漂移。
- **多窗口协同**：同一账号多窗口登录时，通过 WebSocket 推送保持状态一致，例如 risk_rules 更新后所有窗口同步刷新。

## 8. 非功能性需求
- **性能**：WebSocket 消息需做节流（例如账户快照 500ms 合并一次），避免前端渲染抖动；图表更新需避免整体重绘。
- **可用性**：布局在 1440x900 桌面分辨率下保持完整展示，侧边栏在宽度不足时可折叠。
- **可维护性**：组件采用 Storybook 或文档模式补充演示（后续可选），样式基于 Bootstrap 5 + 自定义主题。
- **国际化预留**：文案集中在配置文件，便于未来中英文切换。
- **安全**：JWT 存储于内存/受保护的 storage，避免 XSS；敏感操作需二次确认弹窗。

## 9. 实施里程碑
1. **前端框架与路由搭建**：创建 React + Vite 项目、集成 Bootstrap、配置 Redux Toolkit 与 RTK Query、实现基础路由与布局组件。
2. **核心组件开发**：依次实现账户/持仓/订单面板、风险规则与策略面板、图表模块及其数据适配层。
3. **状态管理与数据流**：实现 WebSocket 客户端、事件分发机制、状态同步逻辑。
4. **自动化运行脚本与容器化**：提供 `npm scripts`、Dockerfile 与 compose 服务定义，支持一键启动前端。

## 10. 风险与待定事项
- TradingView 商用许可与集成复杂度：如受限则需评估使用 `lightweight-charts` 或 `echarts` 替代方案。
- DOM 深度可视化：需要确认后端是否提供统一数据结构，可能在首版中以表格形式实现。
- 通知与日志数据量：需确认分页与查询限制，防止加载过慢。
- 多语言与主题切换暂未纳入首版，需要后续评估。

## 11. 后续协作需求
- 与后端团队确认各 API 的参数格式、分页约定、错误码规范。
- 明确 WebSocket 消息类型、字段定义，并提供示例 payload。
- 收集真实账户/订单/风险规则样例数据，便于前端设计验证。
- 确定设计稿交付方式，如需进一步的视觉设计可由 UI 设计师补充高保真稿。
