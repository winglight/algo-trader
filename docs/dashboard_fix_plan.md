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
7. **DOM 数据不更新**：`normalizeDepthPayload`（`frontend/src/services/marketNormalization.ts` 第 45-90 行）严格比较 `payload.symbol === selectedSymbol`，当后台推送 `symbol='MNQ'` 而前端选中 `MNQM4` 时被丢弃。此外函数忽略了仅含 `best_bid/best_ask` 的推送，导致 `updateDepthSnapshot` 未触发，`monitorSlice` 的 `domSeries` 也不会增长。
8. **K 线不渲染**：
   - `MarketMonitorPanel` 只传 `bars={kline?.bars ?? []}`（第 887 行），但 `setMarketKlineSnapshot`（`marketSlice.ts` 第 70-118 行）初次订阅后未与 `historical_bars` 合并。
   - `normalizeBarEventPayload`（`marketNormalization.ts` 第 104-174 行）若收到 `{ bar: {...}, timeframe: null }` 会使用 `resolveAggregationWindow` 默认 `5m`，与实际订阅周期不一致，造成 `upsertMarketBar` 排序失败后 `bars` 空数组。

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
  - **第 617-636 行**：在 `handleDepthUpdate` 收到 snapshot 后，如 symbol 与当前选择不一致但根符号匹配，则仍 dispatch 更新。
  - **第 344-366 行**：`applyAckSnapshot` 记录一次 `console.warn` 当快照为空，方便排查后台是否未推送。

### 8. 蜡烛图渲染
- `frontend/src/services/marketRealtime.ts`
  - **第 688-732 行**：在处理 `historical_bars` 时与已有 `kline.bars` 合并去重，确保持久 200 条历史。
  - **第 705-726 行**：`handleHistoricalBarsSnapshot` 增加对 `payload.interval_seconds`、`duration_seconds` 的推断，避免 timeframe 为空导致落回默认 `5m`。
- `frontend/src/services/marketNormalization.ts`
  - **第 120-174 行**：`normalizeBarEventPayload` 若缺少 timeframe，则回退到 `context.timeframe` 而不是默认 `resolveAggregationWindow` 的 key，并修复排序逻辑。
- `frontend/src/store/slices/marketSlice.ts`
  - **第 86-128 行**：`upsertMarketBar` 写入时限制数组长度（例如 300），并在插入新 bar 后更新 `state.kline.bars` 引用，触发 React 重渲染。
- `frontend/src/features/dashboard/components/CandlestickChart.tsx`
  - **第 30-118 行**：增加 loading skeleton，当 `bars.length < 2` 时提示“等待首个行情推送”；确保 `viewBox` 随数据宽度自适应。

### 额外支撑工作
- `frontend/src/pages/DashboardPage.tsx`
  - **第 420-520 行**：在切换 symbol/timeframe 时，如果实时订阅未完成，调用 `marketRealtime.refreshSubscription()` 并显示“等待订阅”提示。
- `docs/troubleshooting/futures_subscription.md`
  - 更新一节说明 DOM/Bar 推送对 root symbol 的匹配策略，方便运营排障。

以上修改将覆盖所有 8 项缺陷，并在每个相关组件/服务中落实到具体行号，确保实现路径透明。
