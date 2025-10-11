# Strategy 服务前端集成与回退策略说明

## 1. 目标
- 将主程序前端策略页面接入 `/api/strategy/*` 列表、指标与绩效接口，替换原占位视图。
- 在启用 WebSocket `strategy.status`、`strategy.metric` 推送的同时，提供 HTTP 轮询回退保障指标刷新。
- 支持策略启停操作、详情查看、参数与调度信息展示，并汇总实时指标与近期成交。

## 2. 数据加载流程
1. **列表初始化**：
   - `StrategiesPage` 首次挂载后，当认证令牌就绪会触发 `loadStrategies` thunk，调用主程序代理 `/api/strategy` 获取策略列表。
   - Redux `strategies` slice 维护 `items`、`selectedId`、`metrics`、`performance` 等字段，并在初次加载时自动选中第一条策略。
2. **详情加载**：
   - 选中策略发生变化时，页面会并行调用 `loadStrategyPerformance` 与 `loadStrategyMetrics`，分别获取绩效摘要与最新指标。
   - 绩效接口返回的 `realtime` 字段会同步映射到指标快照，以便在回退模式下保持展示一致。
3. **刷新操作**：
   - 页头提供“刷新列表”“重新加载指标”按钮，可手动触发上述流程，支持在实时推送异常时强制拉取。

## 3. 实时推送与回退
- 新增 `StrategyRealtimeClient` 订阅 `/ws/events` 的 `strategy.status`、`strategy.metric` 事件。
  - `strategy.status`：合并状态、描述、调度窗口与指标字段，更新 Redux 中对应的策略条目。
  - `strategy.metric`：仅刷新指标快照，保持与推送时间戳一致。
- 当 WebSocket 不可用或认证缺失时，客户端切换到 HTTP 轮询：
  - 每 20 秒调用列表接口同步策略集合，并批量刷新指标；当前选中策略额外拉取绩效摘要。
  - Redux 中的 `fallbackMode` 会被置为 `http-polling`，页面在详情卡片顶部展示提示。
- 重连成功后自动恢复 WebSocket 模式，并停止轮询定时器。

## 4. 前端组件改造
- **StrategyListCard**：
  - 使用面板式布局展示策略名称、状态、标的、最新信号与年化收益。
  - 支持行内启停按钮，操作状态通过 Redux `operations` 字段反馈，防止重复提交。
- **StrategyDetailPanel**：
  - 显示基本信息、调度窗口、参数配置以及实时指标、绩效摘要和最近成交。
  - 根据 `fallbackMode` 提示当前刷新模式，指标与绩效区域支持更新时间戳展示。
- 页面布局调整为左右双列：左侧列表、右侧详情，保持与仪表盘一致的视觉风格。

## 5. Redux 与 API 扩展
- `strategiesSlice`：
  - 状态结构扩展为 `items`、`metrics`、`performance`、`selectedId`、`operations`、`fallbackMode`。
  - 新增 `setStrategies`、`setStrategyMetrics`、`setStrategyPerformance` 等 action，配合实时推送与轮询。
- 新增 `loadStrategies`、`loadStrategyPerformance`、`loadStrategyMetrics`、`startStrategy`、`stopStrategy` 等 thunk。
- `strategyApi` 提供列表、绩效、指标以及启停调用的封装与映射函数，统一处理空响应与字段差异。

## 6. 后续建议
- 补充策略参数编辑、调度修改与删除操作入口，并串联二次确认流程。
- 根据实际指标字段定义进一步美化指标展示（如拆分收益、回撤、风险比等维度）。
- 如需查看更多历史订单，可扩展分页请求与表格交互（筛选、排序等）。
