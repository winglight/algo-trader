# Dashboard 行情 WebSocket-only 上线 Runbook

## 1. 概览
- **发布范围**：前端 Dashboard 行情区域，仅依赖 WebSocket 推送的客户端（`MarketRealtimeClient`）与 UI。
- **目标**：上线阶段 D 交付内容，启用实时指标埋点与新增的自动化测试覆盖，确保 HTTP fallback 已停用。
- **参与角色**：前端、实时服务、运维、QA。

## 2. 发布前检查
1. **代码状态**
   - CI 构建通过，包含 `frontend/src/services/marketRealtime.test.ts` 与 `MarketMonitorPanel.test.tsx` 的最新测试产物。
   - 确认 `frontend/package.json` 测试脚本已包含 `MarketMonitorPanel.test.js`。
2. **配置确认**
   - `DashboardPage` 默认启用 WebSocket-only 模式，HTTP fallback 配置项已移除。
   - 浏览器端 `window.__APP_MARKET_METRICS__` 若需要接入监控，应由运维在部署时注入。未注入时，前端自带事件监听器仍会本地保留日志。
   - 后端默认依赖 Redis 转发行情事件；仅当 Redis 不可用或需要临时回退到轮询模式时，才在服务端设置 `MARKET_DATA_POLL_ENABLED=1` 以启用 `MarketSubscriptionStreamManager` 轮询任务。部署脚本需同时确认相关实例的 Redis 连接是否稳定。
3. **监控准备**
   - 在日志或监控系统中创建新的事件采集通道，消费 `market.realtime.*` 事件。
   - 更新看板，增加以下指标：
     - `market.realtime.subscribe.requested`
     - `market.realtime.subscribe.ack`（关注 `latencyMs`）
     - `market.realtime.reconnect_scheduled`
     - `market.realtime.subscribe.failed`
     - `market.realtime.heartbeat_timeout`

## 3. 发布步骤
1. **灰度环境部署**
   - 发布包含 `marketTelemetry` 模块的前端构建包。
   - 设置 `window.__APP_MARKET_METRICS__ = { track: (event) => queueEvent(event) }`，确保事件被上报到监控管道。
   - 切换真实行情账号，验证 Dashboard 自动连线并仅出现一次订阅请求。
2. **功能验证**
   - 切断网络或通过开发者工具关闭 WebSocket，观察 UI 是否显示“连接中断，正在尝试重新连接…”。
   - 手动点击“重试连接”按钮确认可以重新建立连接。
   - 校验订阅 ACK 日志包含 `latencyMs` 字段，且延迟在预期范围内（通常 <1s）。
3. **推广到生产**
   - 在灰度 1~2 小时无异常后推广至全部实例。
   - 持续关注 `subscribe.failed` 与 `reconnect_scheduled` 事件，确保失败率 < 0.5%。

## 4. 监控与报警
- **核心指标**
  - `market.realtime.subscribe.requested`：一分钟内请求次数超过 10 次需报警，提示可能存在重复订阅。
  - `market.realtime.reconnect_scheduled`：连续 5 次 backoff 触发需报警，记录 `reason` 与 `delayMs`。
  - `market.realtime.subscribe.failed`：一小时内累计 >3 次需触发告警，携带 `error` 详情。
  - `market.realtime.heartbeat_timeout`：用于检测推送中断，关注 `inactivityMs` 是否逐步增长。
- **UI 观测**
  - Dashboard 顶部应显示“实时模式：WebSocket 推送”，无“HTTP 轮询”相关提示。
  - 失败态应展示按钮“重试连接”，并且不会出现 `fallbackMode` 字段。

## 5. 回滚策略
1. **快速回滚**
   - 前端：回滚至上一版本构建包（仍保留 HTTP fallback 代码）。
   - 配置：若存在 `window.__APP_MARKET_METRICS__` 自定义逻辑，可保留但需兼容旧事件（不会影响 fallback 版本）。
   - 后端：如 Redis 转发持续异常，可通过 `MARKET_DATA_POLL_ENABLED=1` 临时启用轮询，待问题解决后务必恢复为默认关闭以避免重复推送。
2. **数据验证**
   - 回滚后确认 Dashboard 可以正常回落到旧逻辑，并在监控中确认 `market.realtime.*` 事件减少。

## 6. 附录
- **事件接口**：详见 `frontend/src/services/marketTelemetry.ts`，所有事件均通过 `emitMarketRealtimeMetric` 发送。
- **手动测试脚本**：参阅 `frontend/src/services/marketRealtime.test.ts` 与 `frontend/src/features/dashboard/components/MarketMonitorPanel.test.tsx` 中的示例断言。
- **联系人**：
  - 前端负责人：@dashboard-fe
  - 实时服务：@market-stream
  - 运维：@devops
