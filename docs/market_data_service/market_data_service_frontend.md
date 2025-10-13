# Market Data 服务前端集成与回退策略说明

## 1. 目标
- 将主程序前端仪表盘的行情区块接入 `/api/market/*` 接口，取代占位静态数据。
- 支持 `market.ticker`、`market.dom`、`market.bar` WebSocket 推送，并在推送不可用时自动回退至 HTTP 轮询。
- 为 K 线、盘口深度提供可视化信息展示，并暴露可用历史区间等元数据，方便用户判断数据覆盖范围。

## 2. 数据加载流程
1. **仪表盘初始化**：
   - `initializeDashboard` 在获取账户/持仓后会调用 `loadMarketSnapshot()`，一次性加载默认标的与周期的聚合 K 线、可用区间与 ticker。
   - Redux `marketSlice` 的初始状态会填充 `marketKline`、`marketAvailability`、`marketTicker` 字段，保留深度占位。
2. **标的/周期切换**：
   - `DashboardPage` 监听 `selectedSymbol`、`selectedTimeframe` 变化，触发 `fetchMarketSnapshot` thunk。
   - thunk 依旧复用 `loadMarketSnapshot()`，支持按需刷新 availability 索引并根据 `status` 字段展示缺失数据提示。
3. **回退策略**：
  - 当 WebSocket 连接不可用或 token 缺失时，`MarketRealtimeClient` 会进入 HTTP 轮询模式，每 20 秒调用 `loadMarketSnapshot()` 更新 K 线与 ticker；DOM 无法在轮询模式下保持相同频率，会沿用最近一次快照。
  - Redux `fallbackMode` 字段记录当前模式（`websocket` / `http-polling`），UI 会展示提示；实时价格查询则退化为调用 `/api/market/price`。

## 3. 实时推送处理
- `MarketRealtimeClient` 与账户推送共享 `/ws/events` 通道，订阅 `market.dom`、`market.ticker`、`market.bar`。
- 事件处理：
  - `market.dom` → `updateDepthSnapshot`，保留中间价、价差、更新时间，表格仅展示 TOP3 买卖盘。
  - `market.ticker` → `setTickerSnapshot`，实时刷新最新价、涨跌幅、买卖价及成交量。
  - `market.bar` → `upsertMarketBar`，增量合并最新 K 线并驱动图表刷新。
- WebSocket 断开时自动启动轮询，重连成功后停止轮询并将 `fallbackMode` 置为 `websocket`；断线期间通过 REST 获取的价格会统一走 `mapMarketPrice()` 正常化。

## 4. 前端组件改造
- `ChartArea`：
  - 展示最新价、涨跌幅、买卖价、价差/振幅、成交量等核心指标，同时支持通过 `/api/market/price` 回退获取最新价并显示来源状态。
  - 下方表格展示最近 6 根 K 线（时间、OHLC、成交量），底部附带数据覆盖区间与文件统计；该统计直接来自 `/market/availability` 接口，详见《[接口设计说明](./market_data_service_availability.md)》。
  - 当进入 HTTP 回退模式时展示黄底提示。
- `DepthPanel`：
  - 新增中间价、价差信息与最近更新时间。
  - DOM 回退时展示蓝色提示，提醒当前数据来自最近一次快照。
- 样式更新：
  - 调整表格、提示、卡片背景以适配暗色主题。

## 5. Redux 状态扩展
- `MarketState` 仍以 `MarketKlineSnapshot` 形式维护 K 线数组，同时新增 `upsertMarketBar` reducer 在接收到 `market.bar` 事件时增量合并单根 K 线；其余字段包括：
  - `kline: MarketKlineSnapshot | null`
  - `availability: MarketAvailability | null`
  - `ticker: MarketTickerSnapshot | null`
  - `fallbackMode: 'websocket' | 'http-polling' | null`
- 新增 action：`setMarketKlineSnapshot`、`setMarketAvailability`、`setTickerSnapshot`、`upsertMarketBar`、`setFallbackMode`。
- `fetchMarketSnapshot` thunk 负责更新上述字段并在异常时保留占位数据，实时推送则统一通过 `marketNormalization.ts` 中的 `normalizeDom`、`normalizeTicker`、`mapMarketBar` 等方法进行字段对齐。

## 6. 错误与异常处理
- `MarketApiError` 提供状态码与统一文案，`loadMarketSnapshot()` 会读取 availability 响应中的 `status` 字段：当值为 `missing` 时返回带提示信息的结果，而不再依赖 HTTP 404。
- WebSocket 消息解析失败或字段缺失时记录 `console.warn`，不会中断后续消息。
- 轮询失败时写入警告日志，但不影响后续重试；UI 仍保留最近一次快照。

## 7. 后续建议
- 接入真实图表库（如 `lightweight-charts`），利用 `marketKline` 与实时 ticker 更新绘制蜡烛图。
- 扩展 `/api/market/availability` 为多标的批量查询，以便构建下拉菜单提示覆盖范围。
- 若需要 DOM 历史或静态快照接口，可在 Market Data 服务新增 REST 查询供回退时调用。
