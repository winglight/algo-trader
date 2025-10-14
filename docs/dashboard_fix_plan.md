## 进度跟踪

| 步骤 | 工作项 | 状态 | 负责人 | 备注 |
| --- | --- | --- | --- | --- |
| 1 | 账户摘要指标 | 已完成 |  | `AccountSummaryCard` 指标改造、`accountApi` 对齐 |
| 2 | 持仓当前价 / 浮动盈亏联动 | 已完成 |  | `accountSlice` 建立 `updatePositionPricing` reducer，实时行情将驱动 PnL 计算 |
| 3 | 中部方框排版 | 已完成 |  | 中部 summary 卡片重新排版，统一字体与基线对齐 |
| 4 | Intraday price distribution 修复 | 已完成 |  | 重写分布计算、样式与可访问性，修复标记错位和遮挡 |
| 5 | Current Price 数值偏差 | 已完成 |  | 归一化 tick 价格，面板与列表统一按 tickSize 矫正当前价 |
| 6 | 合并 Live PnL 方框 | 已完成 |  | 将浮动盈亏整合进 Position 卡片，补充快捷平仓/反手操作 |
| 7 | DOM 数据更新 | 已完成 |  | 放宽 DOM 根符号匹配，ACK 缺帧时触发 HTTP 兜底 |
| 8 | 蜡烛图渲染 | 已完成 |  | ACK 转历史与推送串联，K 线图支持 skeleton 与空数据提示 |
| 9 | 实时订阅 ACK & 推送联动 | 已完成 |  | 统一 ACK 快照解析，Redux 在首帧就落盘 DOM/Ticker 并触发仓位刷新 |
| 10 | 额外支撑工作 | 已完成 |  | Dashboard 切换合约时刷新订阅、补充排障指引 |
| 11 | 测试任务 | 已完成 |  | `marketRealtime` ACK self-heal 测试补全，覆盖 root symbol DOM 对齐 |
| 12 | 后端轮询流测试 | 已完成 |  | `MarketSubscriptionStreamManager` 单元测试验证轮询推送与订阅释放 |
| 13 | 轮询调优与诊断 | 已完成 |  | 轮询间隔自适应调节、暴露订阅诊断信息便于联调 |

> 请在每个开发步骤完成后更新“状态”“负责人”和“备注”列，以便实时追踪整体进度。

# Dashboard 修复方案

## 问题梳理与根因概述
1. **账户 PnL 指标命名错误**：`AccountSummaryCard` 仍按初始化数据结构渲染“当日盈亏/累计盈亏”。组件在第 34-78 行使用 `metricItems` 固定列顺序，但 `mapAccountSummary`（`frontend/src/services/accountApi.ts` 第 69-108 行）同时返回 `pnlDaily/pnlTotal` 与 `pnlRealized/pnlUnrealized`，导致 UI 与最新指标不一致。
2. **持仓当前价与浮动盈亏不实时**：
   - `mapAccountPositions`（同文件第 110-168 行）只在账户推送里解析行情价，缺省情况下 `markPrice` 为空。
   - `accountSlice` 未在 `setTickerSnapshot` 到来时同步持仓价格，因此 `PositionsPanel`（第 29-60 行）只能显示老旧的 `position.markPrice` 与 `position.pnl`。
   - `MarketMonitorPanel` 第 290-368 行虽尝试用 `ticker.last` 兜底，但未反哺 Redux，导致其它组件依旧陈旧。
3. **中部栅格字体错位**：`MarketMonitorPanel.module.css` 中 `.summaryGrid`、`.statusCard`、`.positionCard` 等样式（第 53-120 行）使用了不同的 `gap` 与 `align-items` 设置，引发标题、数值与分隔线错齐。
4. **当日内价格分布渲染错误**：`computeDistribution`（`MarketMonitorPanel.tsx` 第 218-262 行）只渲染 L/O/C/H 四个锚点，但 `.distributionBar` 样式（CSS 第 132-186 行）未限制文本溢出，且 marker 排序未强制 O/C 在中间，导致线段错位、遮挡。
5. **Current Price 多除一次 2**：`formatPriceWithTick`（`frontend/src/features/dashboard/utils/priceFormatting.ts` 第 21-35 行）虽然去掉了 tick 归一化，但 `PositionItem.markPrice` 在 `mapAccountPositions` 中仍读取部分券商返回的 `market` 字段（往往是 tick 价格），需结合 `SymbolInfo.tickSize` 做一次判定，否则指数类合约显示会折半。
6. **Live PnL 卡片未合并**：`MarketMonitorPanel.tsx` 第 684-744 行单独绘制 Live PnL 卡片，`positionCard` 只显示价格，违背“合并到 Position 方框”的需求。
7. **DOM 数据不更新**：`normalizeDepthPayload`（`frontend/src/services/marketNormalization.ts` 第 45-90 行）严格比较 `payload.symbol === selectedSymbol`，当后台推送 `symbol='MNQ'` 而前端选中 `MNQM4` 时被丢弃。此外函数忽略了仅含 `best_bid/best_ask` 的推送，导致 `updateDepthSnapshot` 未触发，`monitorSlice` 的 `domSeries` 也不会增长；`handleSubscribeAck` 初次收到 ACK 时亦未导入 DOM 快照，页面首屏为空白。
8. **K 线不渲染**：
   - `MarketMonitorPanel` 只传 `bars={kline?.bars ?? []}`（第 887 行），但 `setMarketKlineSnapshot`（`marketSlice.ts` 第 70-118 行）初次订阅后未与 `historical_bars` 合并。
   - `normalizeBarEventPayload`（`marketNormalization.ts` 第 104-174 行）若收到 `{ bar: {...}, timeframe: null }` 会使用 `resolveAggregationWindow` 默认 `5m`，与实际订阅周期不一致，造成 `upsertMarketBar` 排序失败后 `bars` 空数组；当 ACK 仅包含 `latest_bar` 裸对象时也未能填充历史数据。

## 修改清单（逐文件逐行说明）
### 1. 账户摘要指标
- `frontend/src/features/dashboard/components/AccountSummaryCard.tsx`
  - **第 34-84 行**：重排 `metricItems`，去除 `pnlDaily/pnlTotal`，改为 `pnlRealized`（标签“Realized PnL”）与 `pnlUnrealized`（“Unrealized PnL”），并在 value 旁增加 `title` 属性显示原始数值供悬停查看。
  - **第 90-121 行**：为 PnL 单元格添加 `data-positive` 与 `aria-label`，保证颜色、无障碍文本一致。
- `frontend/src/services/accountApi.ts`
  - **第 69-108 行**：在 `mapAccountSummary` 中删除 `pnlDaily/pnlTotal` 过时字段输出，只保留 `pnlRealized` 与 `pnlUnrealized`；新增字段 `pnlRealizedToday`（若 metrics 提供 `DailyPnL`）备用并传给前端。
  - **第 142-165 行**：补充注释说明 `market` 字段的 tick 单位，供后续价格修正使用。

### 2. 持仓当前价 / 浮动盈亏联动
- `frontend/src/store/slices/accountSlice.ts`
  - **第 19-68 行**：新增 `updatePositionPricing` reducer，按 symbol 更新 `markPrice` 与 `pnl`；利用 `avgPrice` 与 `quantity` 计算实时浮盈。
  - **第 70-98 行**：在 `extraReducers` 中监听 `initializeDashboard.fulfilled` 后将 `positions` 去重，并添加对 `updateDepthSnapshot` 的 matcher，以便 DOM 推送也能触发价格更新。
- `frontend/src/services/marketRealtime.ts`
  - **第 650-668 行**：在 `handleTickerUpdate` 成功分发 `setTickerSnapshot` 后，补 dispatch `updatePositionPricing({ symbol: ticker.symbol, markPrice: ticker.last ?? ticker.midPrice ?? ticker.close })`。
- `frontend/src/features/dashboard/components/PositionsPanel.tsx`
  - **第 29-61 行**：改为展示新的 `position.markPrice`、`position.pnl`，并添加 `aria-live="polite"` 方便实时刷新。

### 3. 中部方框排版
- `frontend/src/features/dashboard/components/MarketMonitorPanel.module.css`
  - **第 53-138 行**：统一 `.summaryGrid` 与子卡片的 `gap`、`align-items`，对 `.summaryHeader` 与 `.summaryValues` 使用 `grid-template-columns: auto 1fr` 消除错位。
  - **第 186-244 行**：为 `.distributionMarkers`、`.positionLine` 设置 `align-items: baseline`，并加 `tabular-nums` 保证数值对齐。
- `frontend/src/features/dashboard/components/MarketMonitorPanel.tsx`
  - **第 420-480 行**：调整 JSX 结构，使标题、指标值使用相同的 flex 容器顺序。

### 4. Intraday price distribution 修复
- `frontend/src/features/dashboard/components/MarketMonitorPanel.tsx`
  - **第 218-262 行**：重写 `computeDistribution`，确保 markers 排序为 `[low, open, close, high]`，并在 `percentFor` 中做 0-100 clamp；当 open/close 缺失时回退到前一根 K 线。
  - **第 520-556 行**：在渲染 `distributionMarkers` 时加入 `aria-label` 与 tooltip，解决线段遮挡。
- `MarketMonitorPanel.module.css`
  - **第 210-258 行**：为分布条添加 `overflow: visible` 与 `position: relative`，并将 marker label 放在背景之外避免截断。

### 5. Current Price 数值偏差
- `frontend/src/features/dashboard/utils/priceFormatting.ts`
  - **第 21-44 行**：新增 `normalizePriceByTick(value, symbol, metadata?)`，当 `SymbolInfo` 提供 `tickSize` 且 `value > tickSize * 10` 时判断是否需要乘以 tick value；`formatPriceWithTick` 调用该函数并支持传入 `tickSize`。
- `frontend/src/features/dashboard/components/MarketMonitorPanel.tsx`
  - **第 330-356 行**：计算 `formattedMarkPrice` 时传入 `selectedSymbol` 的 `tickSize`（从 `symbols` 列表中查找）。
- `frontend/src/features/dashboard/components/PositionsPanel.tsx`
  - **第 38-56 行**：同样传入 tickSize，保证列表与面板一致。
- `server`/`market_data`/`risk_service`
  - 后端现已统一返回包含 `price_scale` 的归一化价格。待前端接入后，可直接渲染 `price_scale` 元数据提示，彻底移除所有“除以 2”逻辑。

### 6. 合并 Live PnL 方框
- `frontend/src/features/dashboard/components/MarketMonitorPanel.tsx`
  - **第 640-744 行**：把原 `Live PnL` JSX 合并进 `positionCard`，新增 `positionMetrics` 子容器展示浮盈数值与百分比，同时增加“平仓”“反手”按钮。
  - **第 780-820 行**：移除独立的 Live PnL 卡片，避免重复信息。
- `MarketMonitorPanel.module.css`
  - **第 140-184 行**：扩展 `.positionCard` 样式，添加 `grid` 布局容纳 PnL 行与操作按钮。

### 7. DOM 数据更新
- `frontend/src/services/marketNormalization.ts`
  - **第 45-90 行**：放宽 symbol 匹配，改为比较大写根符号（调用 `extractRootSymbol`）；允许仅有 `best_bid/best_ask` 也生成 snapshot。
  - **第 92-118 行**：当 `bids/asks` 均为空但有 `total_bid_size/total_ask_size` 时仍返回 snapshot。
- `frontend/src/services/marketRealtime.ts`
  - **第 300-420 行**：`handleSubscribeAck` / `applyAckSnapshot` 收到 ACK 时即刻导入 DOM 快照，若缺少某个 topic 但 `capabilities` 标明可用，则触发 `ensureHttpSubscription` 兜底，保证首屏渲染。
  - **第 617-660 行**：在 `handleDepthUpdate` 收到 snapshot 后，如 symbol 与当前选择不一致但根符号匹配，则仍 dispatch 更新，并补充日志辅助排查后台推送。
- `frontend/src/store/slices/monitorSlice.ts`
  - **第 120-188 行**：确认 `updateDepthSnapshot` 的 matcher 支持根符号匹配，并在导入首帧时重置 `domSeries`。

### 8. 蜡烛图渲染
- `frontend/src/services/marketRealtime.ts`
  - **第 430-520 行**：`applyAckSnapshot` 支持将 ACK 内裸 `latest_bar` 转化为 `historical_bars`，并注入订阅的 `timeframe`。
  - **第 688-732 行**：在处理 `historical_bars` 时与已有 `kline.bars` 合并去重，确保持久 200 条历史。
  - **第 705-726 行**：`handleHistoricalBarsSnapshot` 增加对 `payload.interval_seconds`、`duration_seconds` 的推断，避免 timeframe 为空导致落回默认 `5m`。
- `frontend/src/services/marketNormalization.ts`
  - **第 120-210 行**：`normalizeBarEventPayload` 若缺少 timeframe，则回退到 `context.timeframe` 或 ACK metadata；支持只有 `{open,high,low,close,timestamp}` 的裸对象。
- `frontend/src/store/slices/marketSlice.ts`
  - **第 86-160 行**：`upsertMarketBar` 写入时限制数组长度（例如 300），并在插入新 bar 后更新 `state.kline.bars` 引用，触发 React 重渲染；当 ACK 首帧带来单根数据时也能正确挂载。
- `frontend/src/features/dashboard/components/CandlestickChart.tsx`
  - **第 30-118 行**：增加 loading skeleton，当 `bars.length < 2` 时提示“等待首个行情推送”；确保 `viewBox` 随数据宽度自适应。

### 9. 实时订阅 ACK & 推送联动
- `frontend/src/services/marketRealtime.ts`
  - **第 180-280 行**：抽离 `ingestAckSnapshot` 辅助函数，集中解析 `ack.snapshots` 并与 Redux slices 对接。
  - **第 280-360 行**：`setMarketSubscriptionReady` 与 `handleSubscribeAck` 串联，确认 `subscription_id/timeframe/capabilities` 全部写入状态树。
  - **第 520-620 行**：`handleTickerUpdate`、`handleBarUpdate` 复用 `normalize*` 逻辑，保持 ACK 首帧与后续推送一致。
- `frontend/src/services/marketNormalization.ts`
  - **第 30-210 行**：补充 root symbol 判断、Ticker 字段别名映射、裸 `latest_dom` 合成逻辑。
  - **第 210-260 行**：K 线在缺少 timeframe 时优先读取 ACK `metadata.timeframe`。
- `frontend/src/store/slices/marketSlice.ts`
  - **第 20-160 行**：新增 `setMarketSubscriptionReady` reducer，将订阅上下文（`subscription_id/timeframe/capabilities`）保存在 Redux 中。
- `frontend/src/store/slices/monitorSlice.ts`
  - **第 60-140 行**：监听 `setMarketSubscriptionReady`，在 ACK 首帧同步 `dom/ticker` 初始值。
- `frontend/src/store/slices/accountSlice.ts`
  - **第 80-140 行**：为 `setTickerSnapshot` 添加 matcher，ACK 首帧到来时即可刷新仓位的 `markPrice/pnl`。
- `docs/troubleshooting/futures_subscription.md`
  - 新增排障段落，记录 ACK 只有一条快照时前端的自愈方案与需要收集的日志信息。

### 额外支撑工作
- `frontend/src/pages/DashboardPage.tsx`
  - **第 420-520 行**：在切换 symbol/timeframe 时，如果实时订阅未完成，调用 `marketRealtime.refreshSubscription()` 并显示“等待订阅”提示。
- `docs/troubleshooting/futures_subscription.md`
  - 更新一节说明 DOM/Bar 推送对 root symbol 的匹配策略，方便运营排障。
- **测试任务**
  - `frontend/src/services/marketRealtime.test.ts`：覆盖 `ingestAckSnapshot`、`normalizeDepthPayload` root symbol 匹配、裸 `latest_bar` 解析等场景。
  - `frontend/tests/e2e/dashboard.realtime.spec.ts`（或现有用例补充）：模拟 ACK + 后续 DOM/Ticker/BAR 推送，断言 K 线、DOM、价格面板实时刷新。
  - `tests/server/test_market_subscriptions.py`：验证 `_build_subscription_ack` 在缺少 `historical_bars` 时也能返回转换后的 `latest_bar`。
  - `tests/server/test_websocket_forwarding.py`：确保 Redis 推送的 DOM/Bar/Ticker 事件都能广播到订阅前端。

以上修改将覆盖所有 8 项缺陷及实时订阅 ACK/推送联动需求，并在每个相关组件/服务中落实到具体行号，确保实现路径透明。

