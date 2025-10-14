| 序号 | 任务 | 状态 | 说明 |
| --- | --- | --- | --- |
| 1 | 前端页面改动定位 | ✅ 已完成 | 已梳理负责发起订阅与处理推送的组件和关键方法 |
| 2 | 后端 WebSocket 处理链路 | ✅ 已完成 | 已扩展订阅入口调用协调器并补充 ACK 元数据 |
| 3 | 与数据服务交互 | ✅ 已完成 | 补充协调器调用行情服务订阅/快照接口的全过程 |
| 4 | Redis 转发链路 | ✅ 已完成 | 详细描述 Redis → WebSocket 转发任务并补充覆盖测试 |

# WebSocket 行情改造责任梳理

## 1. 前端页面改动定位
- `frontend/src/pages/DashboardPage.tsx` 中 `useEffect` 挂载 `MarketRealtimeClient` 并在账号、行情数据加载完成后建立连接，控制订阅刷新时机（第118-159行、第188-193行）。需要在这里确保 symbol/timeframe 切换时调用 `refreshSubscription()`，并在 ACK 返回失败时触发 HTTP 轮询回退提示。
- `frontend/src/services/marketRealtime.ts` 的 `MarketRealtimeClient` 负责真正向后端发送订阅和处理回包：
  - `openSocket()` 在握手成功后调用 `subscribeToTopics()` 发送当前 symbol/timeframe 的订阅请求（第102-154行、第263-307行）。
  - `handleMessage()`/`handleEvent()`/`handleDepthUpdate()`/`handleTickerUpdate()`/`handleBarUpdate()` 解析 `market.dom`、`market.ticker`、`market.bar` 事件并更新 Redux（第176-257行）。计划在 `handleMessage()` 中新增 ACK 处理分支，记录 `subscription_id` 并将快照写入状态，失败时触发回退。
  - `handleSubscribeAck()` 会在 ACK 缺少 `subscription_id` 时自动回退到 `POST /market/subscription/start`，确保前端刷新后仍能显式触发主程序的订阅接口，并将返回的 DOM/Ticker/Bar 快照重新注入 Redux。
  - `startPolling()`/`pollOnce()` 维持 HTTP 轮询备份逻辑，订阅失败时需继续沿用（第132-174行）。
- 需要刷新 UI 的主要区域集中在 `frontend/src/features/dashboard/components/MarketMonitorPanel.tsx`：
  - 通过 props 接收 `bars`、`ticker`、`availability`、`domSeries` 并渲染蜡烛图、盘口、行情摘要等（第226-320行、第414-520行、第600-760行）。确保 Redux 中新增的订阅快照或错误状态能映射到这些 UI（例如显示当前订阅模式、错误提示）。

## 2. 后端主程序的 WebSocket 处理
- `src/server/routes/websocket.py` 的 `websocket_events()` 是 `/ws/events` 路由入口，负责鉴权、注册客户端并在订阅 ACK 生成后调用 `MarketSubscriptionCoordinator.subscribe()` 获取 `subscription_id`、能力与快照，再将这些元数据合并进响应；同一位置也在 `unsubscribe` 与连接断开时调用协调器做引用计数回收（第16-138行）。
- `src/server/websocket.py` 的 `WebSocketHub.route_message()` 解析来自前端的 `subscribe`/`unsubscribe` 指令（第210-233行），`WebSocketHub.broadcast()` 则按 topic 将 Redis 转发的事件推送给客户端（第163-180行）。协调器返回的订阅上下文由路由函数在 ACK 回发给客户端前注入。

## 3. 调用数据服务订阅接口的位置
- `src/server/market_subscriptions.py`：
  - `MarketSubscriptionCoordinator.ensure_templates_loaded()` 会在首次订阅前调用 `MarketDataServiceClient.list_subscriptions()`，从服务端同步默认合约元数据（第118-155行）。
  - `subscribe()` 组装 `MarketDataSubscriptionStartRequest`，在新建订阅时调用 `start_subscription()` 获取 `subscription_id` 及最新 DOM/Ticker/K 线快照；若已有订阅则通过同名接口升级能力并合并 metadata（第156-247行）。
  - `_fetch_missing_snapshots()` 按需触发 `fetch_latest_dom()`、`fetch_latest_ticker()`、`fetch_latest_bar()` 以补齐缺失快照，并由 `_update_record_snapshots()` 写回缓存（第348-412行）。
  - `unsubscribe()`、`release_client()` 聚合引用计数归零的订阅并通过 `_stop_subscriptions()` 调用 `MarketDataServiceClient.stop_subscription()`（第287-355行）。
- `src/server/market_data.py` 的 `MarketDataServiceClient` 则提供上述 REST 调用的具体实现：`start_subscription()`/`stop_subscription()`/`list_subscriptions()` 以及 `fetch_latest_dom()`、`fetch_latest_ticker()`、`fetch_latest_bar()` 等方法确保协调器始终复用统一的 HTTP 通道（第955-1054行）。

## 4. Redis 推送链路
- `src/server/websocket.py` 的 `forward_redis_events()` 负责订阅 Redis Pub/Sub，先按 `channel_prefix` 剥离前缀，再通过 `_resolve_event_targets()` 查找 `settings.websocket_channel_mappings` 里定义的重定向目标（兼容单目标或多目标），最后调用 `WebSocketHub.broadcast()` 将 `market.dom`、`market.ticker`、`market.bar` 等事件推送给订阅者（第304-371行、第402-424行）。
- `_resolve_event_targets()` 会同时兼容原始 channel 名称与去前缀后的名称，避免因 Redis 通道前缀导致映射失效，并支持把一条 Redis 事件 fan-out 到多个 WebSocket topic。
- 新增的 `tests/server/test_websocket_forwarding.py::test_forward_redis_events_maps_and_broadcasts` 使用假 Pub/Sub 客户端验证：当 Redis 推送 `stream.market.depth` 时，会在剥离 `stream.` 前缀并应用映射后，将事件广播到 WebSocket 的 `market.dom` topic。
- `src/server/application.py` 在应用生命周期中启动上述转发任务，并在退出时优雅关闭（第320-394行），确保协调器启用订阅后，这条链路可以稳定将行情推送到所有已订阅的客户端。
