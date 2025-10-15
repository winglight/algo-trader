# Dashboard 行情 WebSocket-only 改造方案

## 目标
- 完全移除 HTTP 轮询降级，Dashboard 市场行情仅通过 WebSocket 推送驱动。
- 确保页面刷新及断线重连流程只触发一次订阅，并能自动恢复推送。
- 交付过程中保持可回滚性，通过特性开关和监控确保切换可控。

## 现状要点
1. （M3 前）`MarketRealtimeClient` 曾保留 `http-polling` 降级；现已删除相关逻辑，仅保留 WebSocket 推送。
2. `DashboardPage` 在多个依赖变化时重新创建客户端，可能重复订阅。
3. UI 组件根据 Redux 中的 `fallbackMode` 展示“使用轮询”提示，当前逻辑与 HTTP 降级耦合。
4. 心跳检查、订阅 ACK 等流程一旦出现异常会直接触发 HTTP 兜底，缺少纯 WebSocket 的重连与重订阅路径。

## 改造阶段

### 阶段 A：前端订阅稳态化
- **单实例守卫**：为 `DashboardPage` 中的 `marketRealtimeRef` 添加“已连接/已订阅”标记，确保仅在首次加载、账号切换等硬条件下初始化客户端。
- **订阅节流**：在 `refreshSubscription` 中缓存上次请求参数，只有 symbol/timeframe 真正变更时才调用订阅。
- **快照加载顺序**：首次进入页面保留一次性的 `fetchMarketSnapshot`，在快照加载完毕后再等待 WebSocket 首帧，无需保留轮询定时器。

### 阶段 B：WebSocket 断线恢复能力
- **显式重连**：
  - `MarketRealtimeClient` 的心跳检测、`onClose`、`onError` 分支改为触发带回退等待时间的重连，并在成功后调用 `subscribeToTopics({ force: true })` 恢复订阅。
  - 引入 `reconnectBackoff` 配置（如指数退避 + 最大间隔）防止频繁重连。
- **订阅 ACK 校验**：
  - 若 ACK 缺失或订阅被拒绝，将状态标记为 `failed` 并提示 UI，而不是切换至轮询。
  - 在失败状态下保留手动刷新入口，可重新触发 `connect()`。
- **状态通知**：通过 `onStatusChange` 或 Redux action 记录当前连接状态（`connecting`、`connected`、`reconnecting`、`failed`），用于 UI 提示与监控。

### 阶段 C：移除 HTTP 相关代码
- **客户端精简**：删除 `fallbackMode`、`ensureHttpSubscription`、`startPolling` 等方法及相关字段。
- **Redux 清理**：从 `marketSlice` 中移除 `fallbackMode`、`pollingInfo` 等状态，仅保留与 WebSocket 相关的订阅与行情数据。
- **UI 调整**：
  - `MarketMonitorPanel`、`DepthPanel` 等组件取消“HTTP 轮询”提示，改为展示 WebSocket 连接状态。
  - 更新提示文案为“正在重连”“连接失败，请刷新”等 WebSocket-only 场景。
- **配置与文档**：移除与轮询相关的环境变量、配置项、FAQ，更新排障指引为 WebSocket-only。

### 阶段 D：测试与监控
- **单元测试**：
  - 为 `MarketRealtimeClient` 增加针对订阅节流、心跳重连、ACK 失败的测试用例。
  - Dashboard 组件测试覆盖“首次加载仅调用一次订阅”“断线后状态提示正确”等逻辑。
- **端到端验证**：在测试环境部署 WebSocket-only 版本，模拟断网/恢复，确认订阅自动恢复且 UI 按状态提示。
- **监控指标**：
  - 统计 WebSocket 连接数、重连次数、失败原因。
  - 新增前端日志埋点，记录订阅 ID、重连耗时、ACK 延迟等信息。

## 回滚策略
- WebSocket-only 功能通过特性开关控制上线，若出现稳定性问题，可回滚到上一版本（仍包含 HTTP 轮询代码）。
- 保留原有轮询实现的 Git 分支或 Tag，确保需要时可以快速恢复。

