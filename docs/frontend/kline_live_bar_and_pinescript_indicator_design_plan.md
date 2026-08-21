# K 线实时 Bar 滚动与 PineScript Indicator 集成设计方案

> 状态：已确认并完成首版实现
> 更新日期：2026-08-20  
> 适用范围：`algo-trader/frontend` 的主行情 K 线面板  
> 关联目标：实时价格跨周期后持续创建 bar；第一版接入 Resin；第二版增加可切换的中间层
> 发布与回退：[K 线历史滚动、实时 Bar 与 Pine Indicator 发布手册](./kline_indicator_release_runbook.md)

> 实现说明（2026-08-21）：实时 bar rollover、历史 bars 左滚加载、Indicator 资产库、Runtime Registry、Indicator Orchestrator、IndicatorRenderSpec v1 与 Lightweight Charts renderer 均已落地。当前已注册 PineTS `0.9.31` 与 Resin `0.2.2` adapter，默认切换为 PineTS；下文“第一版 Resin 直连”保留为历史设计记录。PineTS 的 AGPL-3.0-only/商业许可要求仍是生产发布门禁。

## 1. 结论与推荐方案

建议将需求拆为两个相互解耦、按顺序交付的工作流：

1. **先修复实时 bar 生命周期**：把 ticker 合成开放 bar 的逻辑从 React 临时渲染层下沉到 Redux 行情状态。每次有效价格事件都按 timeframe 对齐到 bucket；同 bucket 更新 OHLC，进入新 bucket 时持久追加新 bar。后续真实 bar 或历史快照到达时，以服务端数据覆盖 ticker 合成数据。
2. **第一版 Pine 指标采用 Resin 直连方案**：主行情面板新增真实 Lightweight Charts v5 图表路径，在 Web Worker 中运行固定版本的 Resin，在主线程使用 `resin-lightweight-charts` 将 Resin 原生结果直接绘制到图表。第一版不建立通用多引擎 IR，但保留稳定 Worker 消息边界，作为第二版的抽取缝隙。
3. **第二版引入 ATI 中间层**：增加 `PineRuntimeAdapter`、`IndicatorRenderSpec`、`ChartIndicatorRenderer` 和 runtime registry。Resin 变为其中一个 adapter，后续可在 Resin、PineTS、Piner 或其他实现之间切换，而不改编辑器和图表业务层。
4. **Indicator 采用本地资产库管理**：支持粘贴 Pine 源码和上传 `.pine`/`.txt` 文件；导入过的定义可搜索、加载、编辑和删除。具体页面布局、交互、CRUD API 和历史 bars 无限滚动设计见 [前端页面布局与交互设计](./kline_indicator_library_and_history_ux_design.md)。
5. **K 线取消时间范围选择**：右上方 `1d/1w/1M/1y` tags 删除。主行情图根据 timeframe、图表宽度和统一 bar-count policy 自动加载 300–800 根初始 bars；左滚后再按批次加载更早数据。

不建议第一版直接改造现有自研 SVG `CandlestickChart` 来完整承载 Resin 输出。Resin 官方适配器面向 Lightweight Charts；在 SVG 图表中自行实现主图/副图、动态颜色、marker 和 pane，会重复实现现成适配能力，也会增加第二版抽象前的临时代码。

## 2. 当前代码基线与问题定位

### 2.1 当前数据链路

```text
WebSocket ticker/bar/ACK snapshot
        |
        v
marketRealtime.ts
  - ticker: setTickerSnapshot
  - bar: upsertMarketBar / setMarketKlineSnapshot
        |
        v
marketSlice.ts (Redux)
        |
        v
MarketMonitorPanel.tsx
  - buildRenderableBars(bars, ticker price, updatedAt, interval)
        |
        v
CandlestickChart.tsx (自研 SVG)
```

关键现状：

- `marketRealtime.ts` 对 ticker 和 bar 分别以 500 ms 节流派发。
- `marketSlice.ts/upsertMarketBar` 只持久化 bar stream；`setTickerSnapshot` 明确不修改 K 线。
- `MarketMonitorPanel.tsx/buildRenderableBars` 会使用 ticker 临时更新最后一根 bar，或临时追加当前 bucket。
- `CandlestickChart.tsx` 是自研 SVG 图表，并非 Lightweight Charts。
- `package.json` 未声明 `lightweight-charts`；Vite 和 TypeScript 当前把它 alias 到 `src/stubs/lightweight-charts.ts`，因此仓库中出现的类型并不代表生产环境已接入真实图表库。

### 2.2 无法持续创建 bars 的根因

`buildRenderableBars` 是纯渲染派生函数，不会把临时 bar 写回 Redux。例如基础数据最后一根为 14:25：

```text
14:30 ticker -> bars + [14:30 provisional]
14:35 ticker -> 原始 bars 仍止于 14:25 -> bars + [14:35 provisional]
                                         14:30 provisional 丢失
```

现有测试还明确规定：当历史数据落后多个 interval 时，只追加“当前”临时 bucket，而不补留之前的临时 bucket。这正是“只能显示一根临时 bar，不能持续增长”的直接原因。

### 2.3 Indicator 集成与既有讨论的差异

关联讨论推荐了 `Resin + resin-lightweight-charts + Lightweight Charts`。当前仓库的主图却是自研 SVG，因此 Resin 官方图表适配器不能直接挂载到现有 `CandlestickChart`。

截至本方案编写时核验到的上游版本为：

- `@nullarch/resin`：`0.2.2`，Apache-2.0；支持 Pine v5/v6，`run()` 返回 plots 和 `viz`。
- `@nullarch/resin-lightweight-charts`：`0.1.0`，Apache-2.0；peer dependency 为 Lightweight Charts `^5.0.0`。
- Resin 通过 `new Function("$", "rt", code)` 执行编译结果。这会影响 CSP，并意味着 Web Worker 是性能/故障隔离边界，不是恶意代码的完整安全边界。

上游参考：

- [Resin 仓库与公开 API](https://github.com/nullarch/resin)
- [resin-lightweight-charts 能力与限制](https://github.com/nullarch/resin-lightweight-charts)
- [Lightweight Charts](https://github.com/tradingview/lightweight-charts)

## 3. 范围

### 3.1 本次设计覆盖

- 固定秒数 intraday timeframe 的 ticker 驱动开放 bar 更新与跨 bucket 追加。
- ticker 合成 bar 与真实 bar、历史快照的确定性对账。
- 主行情面板的 Pine 源码输入、编译、运行、错误展示、加载/移除。
- Pine 源码粘贴与 `.pine`/`.txt` 文件上传。
- Indicator 资产库的搜索、选择加载和增删改查维护弹窗。
- 图表左滚至边界时自动分段加载更早的历史 bars，并保持当前视口锚点。
- 删除主行情图时间范围 tags、`chartDuration` UI 状态和 duration-based bars 裁剪；首次加载数量由 timeframe + viewport policy 自动决定。
- 第一版 Resin 直接输出到 Lightweight Charts。
- 第二版支持多 runtime 切换的中间层设计。
- 单元、组件、集成和 E2E 验收计划。
- 性能、CSP、安全限制、灰度与回退方案。

### 3.2 第一版明确不覆盖

- “100% TradingView 兼容”的承诺。
- Pine v4 及更早版本。
- Pine strategy 回测、订单模拟和 broker 执行。
- 外部 symbol 的数据自动获取与完整 `request.security` 数据编排。
- `bgcolor`、`fill`、`label`、`line`、`box`、`table` 的完整像素级渲染；上游适配器目前也未完整支持。
- 移动端 K 线、下单弹窗、策略详情图表的同步迁移。
- 日线/周线按交易所 session 的客户端合成。第一版日线及更高周期继续以服务端 bar timestamp 为准。
- TradingView Indicator URL 导入、自动抓取及 Studio crawler 集成；用户只通过粘贴或上传提供 Pine 源码。

## 4. 实时 Bar 生命周期设计

### 4.1 核心原则

1. **Redux 中的 `kline.bars` 是图表和指标的唯一 OHLCV 输入**。React 组件不再另行合成一套 K 线。
2. **bar stream/history 是权威源，ticker 是补充源**。真实 bar 到达后覆盖相同 timestamp 的 ticker provisional bar。
3. **只在收到有效价格事件时创建 bucket**。跨过多个没有价格事件的 interval 时不制造零成交空 bar；保留已经创建的旧 provisional bars，再追加当前 bucket。
4. **时间戳统一表示 bucket start，使用 UTC ISO 字符串存储**。
5. **价格事件使用自己的 `updatedAt`，不使用浏览器到达时间**，避免网络延迟把价格写入错误 bucket。

### 4.2 Bucket 计算

对第一版支持的固定秒数 timeframe：

```ts
bucketStartMs = Math.floor(eventTimestampMs / intervalMs) * intervalMs;
bucketTimestamp = new Date(bucketStartMs).toISOString();
```

因此 5m 周期中，事件时间恰好为 `14:30:00.000Z` 时必须落入 `14:30` 新 bucket，而不是继续更新 `14:25`。

限制：上述 epoch floor 不足以表达交易所日线 session、DST、非自然日和期货交易日。`intervalSeconds >= 86400` 时，第一版不从 ticker 新建 bar，仅接受服务端 bar；后续应由统一的 exchange calendar/bucket policy 提供 session-aware 边界。

### 4.3 新增 action

建议新增独立 action，避免把 ticker 和 bar stream 的语义混在 `upsertMarketBar`：

```ts
interface ApplyMarketPriceToKlinePayload {
  symbol: string;
  price: number;
  observedAt: string;
  timeframe: string;
  intervalSeconds: number;
}

applyMarketPriceToKline(payload)
```

调用点放在 `MarketRealtimeClient.flushTickerSnapshot()`：派发 `setTickerSnapshot` 后，如果 ticker symbol 与当前订阅一致、`updatedAt` 有效且能取得 bar price，则再派发 `applyMarketPriceToKline`。

K 线价格选择应与 UI 展示价格分开：

```text
bar price: last trade > midPrice > bid/ask midpoint > close
UI best price: 可继续使用现有展示优先级
```

使用非 last trade 价格时，应给 provisional bar 标记为 indicative，便于诊断；它仍会被权威 bar 覆盖。

### 4.4 状态元数据

在不改变服务端 DTO 的前提下，为前端 `MarketBar` 增加可选元数据：

```ts
interface MarketBar {
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume?: number | null;
  lifecycle?: 'provisional' | 'confirmed';
  source?: 'ticker' | 'bar' | 'history';
  priceKind?: 'trade' | 'indicative';
}
```

这些字段仅属于前端状态，不发送给现有后端 API。若团队不希望扩展公共 `MarketBar`，可改为 `MarketKlineSnapshot.barMetaByTimestamp`；第一版优先采用可选字段，改动和查找成本更低。

### 4.5 状态转换

#### A. 当前 bucket 尚不存在

新建 provisional bar：

```ts
{
  timestamp: bucketStart,
  open: price,
  high: price,
  low: price,
  close: price,
  volume: 0,
  lifecycle: 'provisional',
  source: 'ticker'
}
```

`open` 采用该 bucket 观察到的第一笔有效价格，而不是上一根 close。这样能正确表示隔夜或停牌后的 gap；真实 bar 到达后仍会覆盖。

#### B. 当前 bucket 已有 ticker provisional bar

```text
open   保持不变
high   max(existing.high, price)
low    min(existing.low, price)
close  price
volume 保持不变（ticker lastSize 不是可靠累计成交量）
```

#### C. 当前 bucket 已有权威 bar

- 同 timestamp ticker 不覆盖权威 OHLCV，避免 ticker 节流顺序造成 bar 回退。
- UI 最新价继续由 ticker 卡片/price line 展示。
- 后续 bar stream 更新通过 `upsertMarketBar` 替换该 bar。

#### D. 新 bucket 到达

- 把之前已经存在的 provisional bar保留在数组中。
- 追加新 bucket；排序、去重、trim 与现有 K 线窗口规则保持一致。
- 不生成中间缺失 bucket。

#### E. 权威 bar 或历史快照到达

合并优先级：

```text
history/bar payload > ticker provisional
```

- 相同 timestamp：权威数据整体替换 provisional，包括 volume。
- 尚未被服务端覆盖的较新 provisional bars 保留。
- symbol/timeframe 切换时清空旧序列和 provisional 元数据，禁止跨订阅合并。
- 比当前最后 bucket 更旧的迟到 ticker 默认忽略；迟到权威 bar允许按 timestamp 回填。

### 4.6 去除双重合成

修复上线后，`MarketMonitorPanel.buildRenderableBars` 不再负责追加 bar。迁移方式：

1. 第一小步保留函数，但只允许同 bucket 的纯视觉 close/price line 更新，作为兼容保护。
2. 状态链路稳定后删除该函数，`MarketMonitorPanel` 直接使用 Redux bars。
3. 原有“历史落后多个 interval 时只追加当前临时 bar”的测试改写为 reducer 的连续 bucket 测试。

推荐直接完成第 2 步，避免两个状态机并存。

## 5. 第一版：Resin 直连实现

### 5.1 架构

```text
PineIndicatorEditor (lazy loaded)
        |
        | source + inputs + bars + timeframe + requestId
        v
resin.worker.ts
  transpile() + run()
  timeout 由主线程 terminate worker
        |
        | Resin RunResult/viz（结构化克隆）
        v
PineEnabledMarketChart.tsx
  Lightweight Charts v5 main candle series
  + applyResinViz(..., { mainSeries: false })
        |
        v
主图 / 副图 / plots / markers / hlines
```

第一版是“Resin 直连”：UI 和 renderer 认识 Resin 的 `RunResult/viz` 结构，不定义通用多引擎 IR。为了给第二版留出可控改造点，主线程与 Worker 之间仍使用 ATI 自己定义并带版本号的 request/response envelope。

### 5.2 图表迁移边界

只替换 `MarketMonitorPanel` 的主行情图表路径：

- 新增 `PineEnabledMarketChart.tsx`，使用真实 Lightweight Charts。
- 保留现有 `CandlestickChart.tsx`，继续服务 Mobile Monitor、Order Entry、Strategy Detail 等场景。
- 主行情图固定使用 Lightweight Charts；Indicator 固定经过 runtime 中间层，不再维护旧 SVG/Resin 直连的运行时分支。

新图表在启用 Pine 前必须达到以下现有能力基线：

- candlestick + volume；
- 自动跟随最新 bar、缩放和拖动；
- locale/timezone 格式；
- SL/TP/reference price line；
- order trade markers 与 warning 文案；
- earlier/later history 边界回调；
- resize 和组件卸载清理；
- 不因 bar 更新重建整个 chart 实例。

### 5.3 依赖与固定版本

技术验证通过后，再把以下依赖以**精确版本**写入 `frontend/package.json` 和 lockfile：

```text
@nullarch/resin                 0.2.2
@nullarch/resin-lightweight-charts 0.1.0
lightweight-charts              5.x（验证后固定精确 patch）
```

同时删除：

- `vite.config.ts` 中 `lightweight-charts -> src/stubs/lightweight-charts.ts` alias；
- `tsconfig.paths.json` 中同名 path alias；
- 确认没有其他模块依赖 stub 后删除 stub 文件。

不在设计阶段直接锁定 Lightweight Charts 的最新 patch；应以 Resin adapter fixture、现有浏览器矩阵和构建结果确定最终版本。

### 5.4 数据转换

新增纯函数 `toResinOhlcvData(bars)`：

```ts
{
  time: bars.map(bar => Date.parse(bar.timestamp) / 1000),
  open: bars.map(bar => bar.open),
  high: bars.map(bar => bar.high),
  low: bars.map(bar => bar.low),
  close: bars.map(bar => bar.close),
  volume: bars.map(bar => bar.volume ?? 0)
}
```

转换前必须验证：

- timestamp 有效、严格递增且去重；
- OHLC 为有限数值且 `high >= max(open, close)`、`low <= min(open, close)`；
- 数组长度完全一致；
- bars 与当前 symbol/timeframe/request revision 对应；
- provisional bar 允许参与计算，但 UI 显示“实时未确认”状态。

### 5.5 编辑器和用户流程

主行情面板增加 Indicators 入口：

1. 打开 drawer/modal。
2. 输入 Pine v5/v6 indicator 源码。
3. 点击 Run 后编译；成功则显示指标，失败则显示行列号和 Resin 原始诊断。
4. 支持启用/停用、重新运行、移除。
5. 第一版允许单张图最多 3 个 active indicator；达到上限时先移除一个再添加，所有实例共享全局 bars 上限和 Worker 调度预算。
6. Indicator 定义保存到 ATI 本地服务的资产库；列表接口不返回源码，详情/编辑时再读取。运行中的 inputs 和样式属于 chart instance，不覆盖定义默认值，除非用户明确选择“保存为默认”。
7. 已保存的 Indicator 可通过图表工具栏选择器再次加载；资产库维护弹窗提供创建、查看、编辑、删除和编译校验。
8. 第一版允许资产库保存任意数量定义，单张图最多同时启用 3 个 indicator，超限时要求先移除一个，避免全量重算造成不可控 CPU 占用。

编辑器建议 lazy-load Monaco，避免主 Dashboard 首屏增加大体积 bundle。若 Monaco 的引入显著拖慢交付，可在第一版验收前使用等宽 textarea，功能不变；此选择不影响 runtime 架构。

### 5.6 实时重算策略

第一版优先正确性，不实现复杂的 Pine 开放 bar rollback/commit：

- 首次 Run：对当前全部可见/缓存 bars 执行一次完整计算。
- 同 bucket OHLC 更新：300 ms debounce 后全量重算。
- 新 bucket：立即取消旧请求并全量重算。
- source/inputs/symbol/timeframe 变化：生成新的 `requestId`，旧结果即使晚到也丢弃。
- 默认最多 2,000 bars；允许配置到 5,000，超过时截取尾部并给出 warning。
- 单次执行默认超时 2 秒；超时则 terminate 并重建 Worker。

这避免在未验证 Resin `Context` 状态回滚语义前产生错误指标。第二版再评估增量 append 和开放 bar rollback。

### 5.7 第一版可见能力

按当前 `resin-lightweight-charts` 上游能力，第一版目标：

- `plot`：line、stepline、histogram、columns、area；
- `plotshape`、`plotchar`、`plotarrow`（部分近似）；
- `plotcandle`、`plotbar`；
- `hline`；
- `indicator(overlay=...)` 主图与副图。

第一版限制：

- `bgcolor`、`fill`、`label/line/box/table` 暂不渲染；
- `barcolor` 在 ATI 自己持有 main candle series、并使用 `mainSeries:false` 时需单独验证。若无法无侵入映射，第一版报告 unsupported，不为此放弃主图控制权；
- 部分 Pine shapes 会近似映射到 Lightweight Charts 的有限 marker shapes；
- `polyline`、`linefill`、`alert`、`alertcondition` 不作为第一版能力。

UI 必须展示 Compatibility/Diagnostics，而不是静默忽略。

### 5.8 安全与 CSP

Resin 当前通过 `new Function` 执行编译产物，必须在 Phase 0 做独立门禁验证：

- 检查生产 CSP 是否允许 Worker 内的动态代码执行；不得为了功能盲目对整个页面开放宽泛的 `unsafe-eval`。
- Worker 独立文件加载，禁止把运行放在 React 主线程。
- 限制源码长度（建议 100 KB）、bars 数（默认 2,000）、plots/drawings 数量和执行时间。
- 每个运行请求使用 monotonic request id；超时或切换脚本时 terminate。
- Worker 不接收 token、账号、订单、持仓或 broker client。
- 用户输入的脚本和错误日志不得自动上传。
- 明确声明：Web Worker 可隔离卡死和主线程性能，但不是恶意脚本的强安全沙箱。若未来允许加载第三方不可信脚本，应改为独立进程/容器执行服务。

如果生产 CSP 无法接受 Resin 的执行方式，第一版停止在技术验证门禁，不进入业务开发；备选是本地 Node 隔离服务，而不是降低整个前端 CSP。

## 6. 第二版：可切换中间层

### 6.1 目标架构

```text
Pine Editor / Saved Indicator
            |
            v
IndicatorOrchestrator
            |
            v
PineRuntimeRegistry
  - resin
  - pinets (license gate)
  - piner / other future runtime
            |
            v
IndicatorRenderSpec v1
            |
            v
ChartIndicatorRenderer
  - LightweightChartsIndicatorRenderer
  - future renderer
```

### 6.2 Runtime contract

```ts
interface PineRuntimeAdapter {
  readonly id: string;
  readonly version: string;
  capabilities(): PineRuntimeCapabilities;
  compile(request: CompileIndicatorRequest): Promise<CompileIndicatorResult>;
  run(request: RunIndicatorRequest): Promise<IndicatorRenderSpec>;
  dispose(): void;
}
```

`RunIndicatorRequest` 至少包含：

```text
source, inputs, bars, symbol, timeframe,
sessionPolicy, dataRevision, maxBars, requestId
```

runtime 选择优先级：

```text
indicator instance override
  > user preference
  > deployment setting (`VITE_INDICATOR_RUNTIME_ID`)
  > default runtime (pinets)
```

切换 runtime 只影响新一次 compile/run，不允许把 A 引擎的 compiled artifact 交给 B 引擎。

### 6.3 IndicatorRenderSpec v1

```ts
interface IndicatorRenderSpec {
  schemaVersion: 1;
  indicatorId: string;
  runtime: { id: string; version: string };
  title: string;
  overlay: boolean;
  dataRevision: string;
  panes: IndicatorPaneSpec[];
  plots: IndicatorPlotSpec[];
  horizontalLines: HorizontalLineSpec[];
  markers: IndicatorMarkerSpec[];
  barColors: Array<string | null>;
  diagnostics: IndicatorDiagnostics;
}
```

数组值必须显式使用 `null` 表示 Pine `na`；禁止让 `NaN` 直接穿过 JSON/structured clone 边界而产生不一致。每个 plot 值通过 timestamp 或相同长度索引与输入 bars 对齐，contract 测试必须验证 offset、缺失值和颜色数组。

### 6.4 Capability 与兼容性报告

每个 adapter 返回：

```text
language versions
plot styles
markers/drawings
request.security support
streaming/open-bar semantics
strategy support
known limitations
license/availability gate
```

同一脚本切换 runtime 后，UI 展示 engine/version 和兼容性差异。PineTS 当前许可证为 AGPL-3.0/商业许可候选，未完成法律和商业许可确认前不得加入生产 bundle。

### 6.5 Resin 迁移方式

第二版不重写 Resin 运行逻辑：

1. 把第一版 Worker 中 `transpile/run` 包装为 `ResinRuntimeAdapter`。
2. 把 Resin `viz` 到 ATI IR 的转换放入 `resinToIndicatorRenderSpec` 纯函数。
3. 替换主线程 `applyResinViz` 直连调用，改由 `LightweightChartsIndicatorRenderer` 消费 IR。
4. 使用第一版保存的 golden fixtures 对比迁移前后像素/series 数据，确保没有行为回归。

## 7. 预计文件改动

### 7.1 实时 bars

```text
frontend/src/features/dashboard/types.ts
frontend/src/store/slices/marketSlice.ts
frontend/src/store/slices/marketSlice.test.ts
frontend/src/services/marketRealtime.ts
frontend/src/services/marketRealtime.test.ts
frontend/src/features/dashboard/components/MarketMonitorPanel.tsx
frontend/src/features/dashboard/components/MarketMonitorPanel.test.tsx
```

建议新增：

```text
frontend/src/features/market/bars/barLifecycle.ts
frontend/src/features/market/bars/barLifecycle.test.ts
```

将 bucket、价格应用和 reconciliation 写成纯函数，再由 reducer 调用，避免 reducer 测试承担全部边界组合。

### 7.2 首次加载与历史分页

```text
frontend/src/pages/DashboardPage.tsx
frontend/src/features/dashboard/components/MarketMonitorPanel.tsx
frontend/src/features/dashboard/components/MarketMonitorPanel.test.tsx
frontend/src/features/dashboard/components/CandlestickChart.tsx
frontend/src/store/slices/monitorSlice.ts
frontend/src/store/slices/marketSlice.ts
frontend/src/store/slices/marketSlice.test.ts
frontend/src/store/thunks/fetchMarketSnapshot.ts
frontend/src/services/marketApi.ts
frontend/src/services/marketApi.test.ts
frontend/src/i18n/locales/en.json
frontend/src/i18n/locales/zh.json
```

建议新增 `initialBarLoadPolicy.ts`、`fetchInitialMarketBars.ts`、`fetchEarlierMarketBars.ts` 和 `historyViewportAnchor.ts`。移除 `MarketMonitorPanel` 的 `selectedDuration/onDurationChange` props、duration options 和 Dashboard 的 `chartDuration` state/ref；`monitorSlice.duration` 在确认无其他消费者后删除。`durationSeconds` 可继续作为底层 market API 的内部 range 参数，但不再由主行情图 UI 或用户偏好提供。

### 7.3 第一版 Resin

```text
frontend/package.json
frontend/package-lock.json
frontend/vite.config.ts
frontend/tsconfig.paths.json
frontend/src/stubs/lightweight-charts.ts (验证无引用后删除)
frontend/src/features/dashboard/components/MarketMonitorPanel.tsx
```

建议新增：

```text
frontend/src/features/indicators/types.ts
frontend/src/features/indicators/resin/resin.worker.ts
frontend/src/features/indicators/resin/resinWorkerClient.ts
frontend/src/features/indicators/resin/toResinOhlcvData.ts
frontend/src/features/indicators/components/PineIndicatorEditor.tsx
frontend/src/features/indicators/components/IndicatorDiagnostics.tsx
frontend/src/features/indicators/storage/indicatorStorage.ts
frontend/src/features/dashboard/components/PineEnabledMarketChart.tsx
frontend/src/features/dashboard/components/PineEnabledMarketChart.module.css
```

### 7.4 第二版中间层

```text
frontend/src/features/indicators/runtime/PineRuntimeAdapter.ts
frontend/src/features/indicators/runtime/PineRuntimeRegistry.ts
frontend/src/features/indicators/runtime/IndicatorOrchestrator.ts
frontend/src/features/indicators/render-spec/types.ts
frontend/src/features/indicators/render-spec/schema.ts
frontend/src/features/indicators/adapters/resin/ResinRuntimeAdapter.ts
frontend/src/features/indicators/adapters/resin/resinToIndicatorRenderSpec.ts
frontend/src/features/indicators/renderers/lightweight/LightweightChartsIndicatorRenderer.ts
```

注意：`frontend` 是独立 Git 工作树/嵌套仓库，开发时应分别提交 frontend 变更和父仓库 docs/submodule pointer 变更，避免提交遗漏。

## 8. 开发计划与验收门禁

估算以 1 名熟悉当前前端的工程师为基准，不含产品视觉反复和第三方许可证审批。

### Phase 0：依赖与安全技术验证（1–2 人日）

任务：

- 在隔离分支安装精确版本 Resin、adapter、Lightweight Charts。
- 验证 Vite build、Web Worker bundling、TypeScript、CSP 和浏览器兼容性。
- 使用 SMA overlay、RSI sub-pane、MACD histogram 三个脚本跑通历史 bars。
- 验证 `applyResinViz(mainSeries:false)`、remove/重跑、pane 清理和内存释放。
- 记录 upstream version/commit 和已知限制。

门禁：

- 无需全页面开放宽泛 CSP 即可运行，或团队明确接受经过评审的 CSP 变更。
- build/typecheck/test 可通过。
- Worker 超时可被可靠终止，主线程无明显卡顿。

若门禁失败，暂停 Resin UI 集成，评估本地隔离服务方案。

### Phase 1：实时 Bar 生命周期修复（2–3 人日）

任务：

- 提取 `barLifecycle` 纯函数和测试。
- 新增 `applyMarketPriceToKline` reducer/action。
- 从 ticker flush 派发价格到 K 线状态。
- 实现权威 bar/history reconciliation。
- 删除 `buildRenderableBars` 的跨 bucket 临时合成。
- 加入 symbol/timeframe/revision 防串流保护。

验收：

- 5m 中 14:29:59 更新旧 bar，14:30:00 创建 14:30 bar。
- 14:30、14:35、14:40 连续事件后数组持续增加，不丢前一根 provisional bar。
- 同 bucket 多次更新保持 open，正确扩展 high/low，close 取最新值。
- 跨多个无事件 bucket 时不补空 bar，但既有 provisional 不丢失。
- 真实 bar 到达后完整覆盖同 timestamp provisional bar。
- 切换 symbol/timeframe 后旧 ticker 不能污染新图。

### Phase 2：主行情图迁移到 Lightweight Charts（3–5 人日）

任务：

- 删除主行情图 `1d/1w/1M/1y` tags、`chartDuration` 状态/props 和 duration-based reducer trim。
- 实现 timeframe + chart width 的 `resolveInitialBarLoadPlan`，自动加载 300–800 根首批 bars。
- 实现左滚分页、并发去重、generation 防串流和 prepend 视口锚定。
- 新增并固定使用 `PineEnabledMarketChart`。
- 实现 candle、volume、markers、price lines、resize、locale、auto-follow。
- 对接历史边界加载与清理生命周期。
- 主行情面板完成 Lightweight Charts 迁移；其他仍使用 SVG 的消费者不在本次范围内。

门禁：

- 与现有主行情面板核心交互能力等价。
- 切换 symbol/timeframe 后自动加载合适 bars 并定位最新 bar；resize 不触发请求风暴。
- 左滚加载后 anchor 不跳动，旧 duration limit 不会裁掉 prepend bars。
- 高频 bar 更新时不重建 chart，不出现 series 泄漏。
- flag 关闭可立即回退旧图。

### Phase 3：Resin Indicator MVP（3–5 人日）

任务：

- Worker client、request versioning、超时/取消。
- Pine editor、inputs 基础 UI、diagnostics。
- OHLCV 转换与 Resin 执行。
- `applyResinViz` 接入、加载/移除/重跑。
- ATI Indicator 资产库持久化、已保存 definition 选择加载和 feature flag。
- i18n 文案。

门禁：

- SMA/EMA 主图、RSI 副图、MACD 柱状图可正确显示。
- 编译错误、runtime error、timeout、unsupported feature 都有可理解反馈。
- 新 bar 创建和开放 bar 更新时指标同步刷新，不显示旧 request 结果。
- 切 symbol/timeframe/source/inputs 后无残留 series。

### Phase 4：回归、灰度与文档（2–3 人日）

任务：

- 完整 frontend test/typecheck/build。
- Playwright 实时边界 E2E。
- 性能 profiling、Worker 内存/CPU 观察。
- feature flag 默认关闭，小范围开启。
- 更新用户说明、兼容性清单、回退 runbook。

原始核心范围（bar lifecycle、Lightweight Charts、Resin MVP、回归）约 **11–18 人日**；加入 Indicator Library、自动首批加载和历史 bars 分页后的整体验证估算为 **16–25 人日**，以 [前端页面布局与交互设计](./kline_indicator_library_and_history_ux_design.md#14-调整后的开发计划) 为准。

### Phase 5：第二版中间层（5–8 人日）

任务：

- 定义并冻结 `IndicatorRenderSpec v1` JSON schema。
- Resin adapter 与 `resinToIndicatorRenderSpec`。
- Lightweight Charts 通用 renderer。
- runtime registry、选择 UI 和 capability report。
- 使用 golden fixtures 保证第一版迁移无回归。
- 对第二引擎做 license + compatibility spike；未通过审批时只保留开发环境 adapter。

## 9. 测试矩阵

### 9.1 Bar 单元测试

| 场景 | 预期 |
|---|---|
| 同 bucket 多 tick | 更新同一 bar 的 H/L/C，不追加 |
| 恰好在边界 | 创建新 bucket |
| 连续三个边界 | 保留并追加三根 provisional |
| 跨多个无 tick bucket | 只追加有事件的当前 bucket |
| 迟到 ticker | 不覆盖较新/权威 bar |
| 迟到权威 bar | 可按 timestamp 回填并覆盖 provisional |
| bar stream 与 ticker 同时 flush | 结果不依赖派发顺序，权威 bar 获胜 |
| history refresh | 已确认数据覆盖 provisional，更新更晚 provisional 保留 |
| symbol/timeframe 切换 | 序列隔离 |
| 无效时间/价格/interval | 忽略并记录诊断 |
| 达到 limit | 正确 trim 最旧 bars |
| 日线 ticker | 不做 epoch-floor 合成 |

### 9.2 Indicator contract 测试

- timestamp/values/colors 数组对齐。
- Pine `na`、`NaN`、Infinity 的边界编码。
- overlay 与 sub-pane。
- line/histogram/marker/hline。
- compile error 行列号映射。
- timeout/terminate/recreate。
- stale request 丢弃。
- source/inputs/dataRevision cache key。
- remove 后 series/pane/event listener 全部释放。

### 9.3 E2E 核心场景

使用可控 WebSocket fixture：

1. 验证工具栏仅保留 timeframe，不存在时间范围 tags。
2. 以 736px、5m 初始化，验证 policy 请求 600 根目标 bars 并定位最新 bar。
3. 左滚触发 500 根 earlier bars，验证 anchor 像素位置不变。
4. 历史最后 bar = 14:25。
5. 推送 14:29:59 ticker，验证 14:25 更新。
6. 推送 14:30:00 ticker，验证出现 14:30。
7. 推送 14:35:00 ticker，验证 14:30 保留且出现 14:35。
8. 推送真实 14:30 bar，验证 provisional 被权威 OHLCV 替换。
9. 加载 EMA Pine，继续推送 ticker，验证 indicator 最后一值随开放 bar 更新。
10. 切换 timeframe，验证重新执行自动初始加载，旧 bar 和旧 indicator result 不回流。

## 10. 可观测性

在现有 `marketTelemetry` 基础上增加低基数事件：

```text
market.kline.provisional.created
market.kline.provisional.updated
market.kline.provisional.reconciled
market.kline.price_event.dropped
indicator.compile.completed
indicator.run.completed
indicator.run.timeout
indicator.result.stale_dropped
indicator.render.unsupported
```

字段限制为 runtime/version、timeframe、bar count、duration bucket、reason code；不记录 Pine 源码、价格序列、token 或账号数据。

## 11. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| ticker 不是真实成交 | provisional OHLC 与权威 bar 不同 | last trade 优先、标记 indicative、权威 bar 覆盖 |
| bar/ticker 派发竞态 | OHLC 回退 | source priority 和 reducer contract 测试 |
| Resin/adapter 很新 | API 漂移、缺陷 | 精确 pin、记录 commit、fixtures、feature flag |
| `new Function` 与 CSP | 生产不可运行或安全面扩大 | Phase 0 门禁；Worker；失败则隔离服务，不盲目放宽全局 CSP |
| 全量重算开销 | 高频行情 CPU 占用 | debounce、max bars、取消旧任务、Worker；第二版再增量化 |
| LWC 迁移导致图表回归 | markers/overlay/滚动能力损失 | 仅主面板、能力基线、视觉 E2E、应用版本回滚 |
| Pine 与 TradingView 结果不同 | 用户误解 | compatibility report、数据/session 说明、代表性脚本逐值对照 |
| 第二引擎许可证 | 商业发布风险 | runtime registry 不等于自动可发布；每个 adapter 有 license gate |

## 12. 发布与回退

运行时配置：

```text
VITE_INDICATOR_RUNTIME_ID=pinets
```

Indicator 不设置功能开关或中间层开关。`VITE_KLINE_TICKER_BAR_ROLLOVER_ENABLED` 是行情 bar 生命周期的独立安全开关，不参与解析库选择。

发布顺序：

1. 先验证 bar rollover，观察 provisional 创建/对账指标。
2. 在预发布环境验证 Lightweight Charts、Indicator UI 和 RenderSpec 渲染链路。
3. 默认 runtime 为 `pinets`；许可证门禁未通过或兼容性异常时，通过 `VITE_INDICATOR_RUNTIME_ID=resin` 回退。

解析库异常时把 runtime 设置切回 `resin`；Resin 本身异常时回滚应用版本。关闭 rollover flag 可恢复仅服务端 bar，但会重新出现无法持续创建 provisional bars 的旧行为。任何回退均不修改后端行情数据和订单状态。

## 13. 确认项

开发前需要确认以下产品/技术决策：

1. 第一版是否接受仅在主行情面板引入 Lightweight Charts，其他 K 线场景暂不迁移。
2. 第一版是否允许资产库保存任意数量 definition，并将单张图 active indicator 上限定为 3 个。
3. 是否接受第一版对每次开放 bar 变更进行 debounce 后全量重算，以正确性优先。
4. 是否接受固定秒数 intraday 才由 ticker 建 bar，日线及更高周期继续依赖服务端。
5. Phase 0 若发现 CSP 不兼容，是否同意暂停浏览器 Resin 路线并单独设计本地隔离运行服务。
6. 第二引擎候选是否优先 PineTS；若是，必须先完成 AGPL/商业许可评估。

确认后建议按 `Phase 0 -> Phase 1 -> Phase 2 -> Phase 3 -> Phase 4` 开发；第二版中间层在第一版验收并收集真实脚本兼容性数据后启动。
