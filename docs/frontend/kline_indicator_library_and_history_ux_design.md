# K 线 Indicator 资产库与历史数据无限滚动：前端布局及交互设计

> 状态：已确认并完成首版实现
> 更新日期：2026-08-20  
> 关联文档：[K 线实时 Bar 滚动与 PineScript Indicator 集成设计方案](./kline_live_bar_and_pinescript_indicator_design_plan.md)
> 发布与回退：[K 线历史滚动、实时 Bar 与 Pine Indicator 发布手册](./kline_indicator_release_runbook.md)

## 1. 本补充设计的目标

在主行情 K 线面板增加三项产品能力：

1. 通过粘贴 Pine 源码或上传 `.pine`/`.txt` 文件导入 indicator。
2. 通过 Indicator 资产库重复选择加载；提供完整的创建、查看、编辑和删除维护弹窗。
3. 删除 K 线右上方的时间范围 tags；进入图表或切换 timeframe 时自动计算并加载合适数量的首批 bars。
4. 图表向左滚动接近最早边界时，自动加载更早的 bars，并在数据 prepend 后保持用户当前观察位置不跳动。

本设计延续主方案中的约束：第一版 runtime 使用 Resin；Indicator 定义是本地研究/显示资产，不进入策略执行和 broker 下单链路。

明确排除：不提供 TradingView Indicator URL 导入或自动抓取，不依赖 Studio crawler；用户必须自行粘贴或上传其有权使用的 Pine 源码。

## 2. 信息架构

```text
Dashboard
└── Market Monitor / Kline Card
    ├── Chart Toolbar
    │   ├── Symbol / Timeframe
    │   ├── Indicators button + active count
    │   └── Refresh / Realtime status
    ├── Active Indicator Legend
    │   └── visibility / settings / remove
    ├── Kline + Indicator panes
    └── Historical loading state

Indicators button
├── Quick Picker
│   ├── Search saved indicators
│   ├── Recent / all results
│   ├── Add to chart
│   ├── Import new
│   └── Manage library
├── Import Indicator dialog
│   └── Pine source editor / file upload
└── Indicator Library dialog
    ├── List/search/filter
    ├── View/edit detail
    ├── Validate
    └── Delete confirmation
```

## 3. 主行情面板布局

### 3.1 Desktop

```text
┌──────────────────────────────────────────────────────────────────────────┐
│ MNQ  [5m⌄]        [Indicators 2]                  Live ●   [Refresh]    │
├──────────────────────────────────────────────────────────────────────────┤
│ EMA 20  ●  [eye] [settings] [×]    RSI 14  ●  [eye] [settings] [×]     │
├──────────────────────────────────────────────────────────────────────────┤
│  ← drag / scroll      loading older bars…                               │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │                   Candles + overlay indicator                     │  │
│  ├────────────────────────────────────────────────────────────────────┤  │
│  │                   RSI / other sub-pane                            │  │
│  └────────────────────────────────────────────────────────────────────┘  │
├──────────────────────────────────────────────────────────────────────────┤
│ Coverage · Reference · H/L · Volume                                     │
└──────────────────────────────────────────────────────────────────────────┘
```

布局规则：

- `Indicators` 是图表局部工具，不放到应用全局导航。
- 删除 `1d / 1w / 1M / 1y` 时间范围 tags；覆盖区间只作为 footer 中的只读结果，不再是请求输入。
- 首次加载和 timeframe 切换由统一 bar-count policy 决定请求量，用户无需先选择时间窗口。
- 按钮显示 active count；无 active indicator 时仅显示文字，不显示 `0` badge。
- active legend 位于 chart 上方，保持与 TradingView 类似的可发现性，但不覆盖 OHLC tooltip。
- 每个 active item 显示颜色、名称、可见性、设置和移除；名称过长时截断并提供 tooltip。
- 最多 3 个 active indicator；资产库数量不限制。达到上限后 Quick Picker 的 Add 操作禁用并解释原因。
- 主图和副图共享同一时间轴；副图高度可拖动，最小 96 px。

### 3.2 Narrow/mobile

- Toolbar 第一行保留 symbol/timeframe；`Indicators` 收进 `More` 或独立 icon button。
- active legend 横向滚动，不换成多行挤压图表。
- Indicator Library 使用全屏 sheet；Import dialog 使用全屏 step flow。
- 主行情面板统一使用 Lightweight Charts；移动端入口按可用宽度调整布局，不再分流到旧 SVG 图。

## 4. Quick Picker 交互

点击 `Indicators` 打开锚定在按钮下方的 picker：

```text
┌─────────────────────────────────────────┐
│ Search indicators…                      │
├─────────────────────────────────────────┤
│ Recent                                  │
│  EMA Trend       Pine v6   [Add]        │
│  RSI Signals     Pine v6   [Added ✓]    │
│                                         │
│ All indicators                          │
│  MACD Custom     Pine v5   [Add]        │
├─────────────────────────────────────────┤
│ [+ Import indicator]   [Manage library] │
└─────────────────────────────────────────┘
```

行为：

- 打开时搜索框自动聚焦；`Esc` 关闭，方向键移动结果，`Enter` 加载选中项。
- 默认按最近加载时间倒序；搜索按 name、tags 匹配。
- `Add` 创建新的 chart instance，使用 definition 默认 inputs。
- 已在图上的同一 definition 显示 `Added`。第一版不开放同一定义的多实例。
- 加载时 row 显示 spinner；compile/run 成功后关闭 picker 并在 legend 出现。
- 失败时 picker 保持打开，在 row 下显示简短错误，并提供 `View diagnostics`。
- `Import indicator` 打开导入弹窗；`Manage library` 打开维护弹窗。

## 5. 导入 Indicator 弹窗

### 5.1 共同框架

```text
┌──────────────────── Import indicator ────────────────────────┐
│ Pine source                                                   │
├───────────────────────────────────────────────────────────────┤
│ Name / Description / Pine editor / Upload / Tags             │
├───────────────────────────────────────────────────────────────┤
│ Validation / compatibility summary                            │
├───────────────────────────────────────────────────────────────┤
│                         [Cancel] [Save] [Save & add to chart]  │
└───────────────────────────────────────────────────────────────┘
```

共同规则：

- `Save` 必须在 Resin compile 成功后可用；unsupported render features 是 warning，不阻止保存。
- name 默认从 `indicator()`/`strategy()` title 提取，用户可修改。
- strategy 脚本允许保存为“仅显示”，但明确提示第一版不执行 strategy 回测/订单。
- source hash 与现有 definition 相同则提示重复项，允许打开已有项或“另存副本”。
- 关闭有未保存修改的弹窗时二次确认。

### 5.2 Pine source 表单

字段：

- Name（必填，自动推断）。
- Description（可选）。
- Code editor（支持粘贴）。
- `Upload .pine`；仅接受 `.pine`/`.txt`，默认最大 100 KB，读取后进入 editor 供用户检查。
- Tags（可选）。

交互流程：

```text
paste/upload -> local syntax precheck -> Resin worker compile
             -> compatibility preview -> Save / Save & add
```

上传文件不会直接保存；用户必须看到源码预览并主动确认。

## 6. Indicator 资产模型

```ts
interface IndicatorDefinition {
  id: string;
  revision: number;
  name: string;
  description: string | null;
  tags: string[];
  sourceCode: string;
  sourceHash: string;
  pineVersion: '5' | '6' | 'unknown';
  defaultInputs: Record<string, unknown>;
  runtimeId: 'resin';
  validationStatus: 'valid' | 'warning' | 'invalid' | 'pending';
  sourceMetadata: {
    fileName?: string;
    importedAt: string;
  };
  createdAt: string;
  updatedAt: string;
  lastLoadedAt: string | null;
}

interface ChartIndicatorInstance {
  instanceId: string;
  definitionId: string;
  definitionRevision: number;
  visible: boolean;
  inputs: Record<string, unknown>;
  styleOverrides: Record<string, unknown>;
}
```

列表 API 不返回 `sourceCode`，避免 Dashboard 初始化携带全部脚本。源码只在打开详情、编辑或运行时按 id/revision 获取。脚本包含用户知识产权时，数据库字段应使用项目已有的本地敏感配置加密方案；日志和 telemetry 不记录源码。

## 7. Indicator CRUD API

```text
GET    /api/indicators?q=&status=&cursor=&limit=
POST   /api/indicators
GET    /api/indicators/{id}
PUT    /api/indicators/{id}             (If-Match revision)
DELETE /api/indicators/{id}
POST   /api/indicators/{id}/validate
```

规则：

- 创建/更新 name 重复不阻止；sourceHash 重复需要返回 existing item 提示。
- PUT 使用 revision/ETag 乐观锁；冲突时提示重新加载，不能覆盖另一个页面的修改。
- 删除前检查当前 chart instances。若正在使用，确认文案为“Remove from chart and delete”。
- 删除默认硬删除本地定义及 revisions；若未来 definition 被策略/报告引用，再升级为 archive/soft delete。
- validate 只编译和生成 compatibility report，不加载到图表。

## 8. Indicator Library 维护弹窗

### 8.1 布局

Desktop 使用大尺寸 dialog，列表 + detail 双栏：

```text
┌──────────────────────── Indicator library ─────────────────────────────┐
│ Search…  [All status⌄]                           [+ Import]          │
├──────────────────────────────┬─────────────────────────────────────────┤
│ Name       Source  Status    │ EMA Trend                               │
│ EMA Trend  Pine    Valid   > │ Pine v6 · Resin · updated 2h ago       │
│ RSI Signal Pine    Warning   │                                         │
│ MACD       Pine    Invalid   │ Description / inputs / diagnostics      │
│                              │ Source metadata / code preview          │
│                              │                                         │
│                              │ [Add to chart] [Edit] [Delete]          │
└──────────────────────────────┴─────────────────────────────────────────┘
```

表格列：Name、Pine version、Validation、Updated、row menu。不要在列表直接显示完整源码。

### 8.2 CRUD 交互

- Create：复用 Import dialog。
- Read：选择 row 后右侧显示 metadata、默认 inputs、compatibility、最近验证结果和只读 source preview。
- Update：进入 edit mode；修改源码后先 validate，再保存为新 revision。
- Delete：二次确认，显示是否已加载；确认后卸载相关 instance 并删除。
- 行为成功使用轻量 toast；validation/import 错误留在 dialog 内，不能只给瞬时 toast。

## 9. 历史 Bars 自动加载

### 9.1 当前能力差距

- `CandlestickChart` 已有 `onLoadEarlier`、`loadingMore` 和左边界 `<= 80px` 的触发代码。
- `MarketMonitorPanel` 当前没有把任何 `onLoadEarlier` 传给图表，所以主行情图仍是一次性 snapshot。
- `fetchMarketHistorical` 已支持 inclusive `start/end` 范围查询，但 `fetchMarketSnapshot` 每次围绕 now 重建窗口，并不适合 prepend pagination。
- `DashboardPage` 当前维护 `chartDuration`，`MarketMonitorPanel` 渲染 `1d/1w/1M/1y` tags，snapshot cache key 也包含 duration；这些都需要从主行情图链路删除。
- `marketSlice.resolveKlineLimit` 当前按 `durationSeconds / intervalSeconds` 截断 bars；若不移除，prepend 的旧 bars 会被立即裁掉，左滚分页无法成立。
- 新的 Lightweight Charts 路径需要用 visible logical range subscription 实现同一语义。

### 9.2 前端分页状态

在 market slice 中按当前 subscription generation 保存：

```ts
interface KlineHistoryPagingState {
  requestKey: string; // symbol|timeframe|generation
  initialStatus: 'idle' | 'measuring' | 'loading' | 'ready' | 'failed';
  earlierStatus: 'idle' | 'loading' | 'failed' | 'exhausted';
  initialTargetBars: number;
  oldestTimestamp: string | null;
  availabilityStart: string | null;
  hasEarlier: boolean;
  error: string | null;
  consecutiveEmptyWindows: number;
}
```

新增/调整 thunk：

```ts
fetchInitialMarketBars({
  symbol,
  timeframe,
  intervalSeconds,
  chartWidth,
  generation
})

fetchEarlierMarketBars({
  symbol,
  timeframe,
  intervalSeconds,
  before,
  targetBars: 500,
  generation
})
```

`fetchInitialMarketBars` 负责 availability、初始历史 bars 和首次定位到最新 bar；ticker/实时订阅保持现有链路。`fetchEarlierMarketBars` 只取更早区间并 prepend，不改 ticker、availability 或实时订阅。其他页面仍可继续使用旧 `fetchMarketSnapshot(durationSeconds)`，但 Dashboard 主行情图不再传入用户 duration。

### 9.3 首次加载数量策略

先测量图表实际内容宽度，再结合 timeframe 计算目标数量。策略放在纯函数 `resolveInitialBarLoadPlan` 中，不散落在组件：

```ts
visibleBars = ceil(max(chartWidth, 320) / 8) // 默认 candle spacing 8px

baselineBars = {
  '1m': 600, '5m': 600,
  '15m': 500, '30m': 500,
  '1h': 400, '4h': 400,
  '1d': 300
}[timeframe] ?? 400

targetBars = clamp(max(visibleBars * 2, baselineBars), 300, 800)
```

设计目的：首屏至少有约两屏缓存，并为常见长周期 indicator 提供 warm-up 数据；短 timeframe 多取 bars、长 timeframe 少取 bars，避免用相同自然时间范围导致 1m 数据过少或 1d 数据过多。

使用现有 range API 时：

```text
end = now
sessionGapFactor = intraday ? 3 : 2
windowSpan = intervalSeconds * targetBars * sessionGapFactor
start = end - windowSpan
```

返回后去重、排序并保留距离 end 最近的 `targetBars`。若少于 `visibleBars * 1.25` 且 availability 表明仍有更早数据，则向前扩展窗口，最多 3 次。首批数据成功后定位到最新 bar；这也是唯一允许自动跳到最新位置的加载阶段。

timeframe 或 symbol 切换时递增 generation、清空当前 bars/paging、重新测量并执行初始加载；resize 不自动重新请求，只影响下一次 symbol/timeframe 初始加载，避免拖动窗口造成请求风暴。

首批加载数量属于性能 policy，不进入用户设置。埋点记录 timeframe、宽度 bucket、target/returned bar count，用真实耗时调优 baseline。

### 9.4 使用现有 range API 的左滚分页算法

当前 `/market/historical` 的 start/end 都是 inclusive。为避免重复：

```text
end = oldestTimestamp - 1 millisecond
windowSpan = intervalSeconds * targetBars * sessionGapFactor
start = end - windowSpan
```

建议初始 `sessionGapFactor=3`，用于覆盖夜间/周末间隙；返回后按 timestamp 去重、排序、截取距离 end 最近的最多 500 bars。如果窗口为空但 `availability.start < start`，向前移动窗口重试，单次用户触发最多 3 个窗口，避免无限请求。

长期推荐给 market-data API 增加稳定 cursor/limit：

```http
GET /market/historical/page?symbol=MNQ&timeframe=bar_5m&before=...&limit=500

{
  "items": [...],
  "nextBefore": "...",
  "hasMore": true
}
```

cursor API 能直接跨越非交易时段，应在数据量变大后替代前端猜测时间窗口。

### 9.5 触发与并发控制

- 其他尚未迁移的 SVG 图表不纳入本功能；主行情面板统一由 Lightweight Charts logical range 触发加载。
- Lightweight Charts：订阅 visible logical range；`barsBefore < 30` 时触发，不要求用户碰到绝对 0。
- 只在 `initialStatus === ready && hasEarlier && earlierStatus !== loading` 时触发。
- 同一个 requestKey 同时只允许一个 earlier request；连续 scroll event 复用 in-flight Promise。
- symbol/timeframe 切换递增 generation；旧请求返回时丢弃。
- 失败后不自动紧密重试。图表左上显示 `Retry`，用户向右再向左也可重新触发。

### 9.6 Prepend 后保持视口

这是验收重点。加载前记录 anchor：

```text
anchorTimestamp = 当前最左侧可见 bar timestamp
anchorOffset = anchor 在 viewport 中的逻辑/像素位置
```

prepend 和 `series.setData` 后：

- Lightweight Charts：找到 anchor 的新 logical index，恢复同一 visible logical range/offset。
- SVG：记录 `oldScrollWidth` 和 `oldScrollLeft`，数据渲染后设置：

```ts
newScrollLeft = oldScrollLeft + (newScrollWidth - oldScrollWidth)
```

结果是新 bars 出现在左侧，而用户正在看的 candle 不移动。禁止 prepend 后调用 `fitContent()` 或自动跳回最新 bar。

### 9.7 Loading、结束和错误状态

- 加载中：图表左边缘显示 inline spinner/skeleton，不使用覆盖全图的 loading mask。
- 首次加载中：图表中心显示轻量 skeleton；加载完成后一次性定位最新 bar。
- 成功且有数据：提示自动消失。
- 已到数据起点：短暂显示 `Beginning of available history`，随后保持低干扰边界标记；不继续请求。
- 失败：左边缘显示 `Failed to load earlier bars · Retry`，当前图表仍可使用。
- 后端 404 `window_empty` 不立即视为 exhausted；结合 availability 和空窗口重试判断。
- `dataset_missing`/availability start 已到达时设置 exhausted。

### 9.8 与实时 bars、Indicators 的关系

- prepend 只影响数组头部；ticker provisional 和最后一根 bar 不得被替换或回退。
- dedupe 的相同 timestamp 仍遵循 `history/bar > ticker provisional`。
- 加载更早 bars 后，所有 active indicators 需要扩大计算历史。300 ms 合并多个 prepend 更新，只发起一次 Resin 重算。
- Worker request 使用 `dataRevision`；旧计算结果丢弃，chart candles 可先显示，indicator pane 显示局部 loading。
- 如果超过 indicator 最大计算 bars（默认 2,000），图表仍可继续加载更多 candles，但 indicator 仅计算最近 2,000，并显示 `Calculated on latest 2,000 bars`。
- 删除 duration-based trim；candles 使用独立安全上限 `maxCachedBars=20,000`。达到上限后停止自动 prepend 并显示 `Maximum cached history reached`，不能静默丢掉用户正在查看的 anchor bars。

## 10. 前端组件与状态拆分

建议新增：

```text
frontend/src/features/indicators/components/IndicatorQuickPicker.tsx
frontend/src/features/indicators/components/IndicatorImportDialog.tsx
frontend/src/features/indicators/components/IndicatorLibraryDialog.tsx
frontend/src/features/indicators/components/IndicatorDetailPanel.tsx
frontend/src/features/indicators/components/ActiveIndicatorLegend.tsx
frontend/src/features/indicators/services/indicatorApi.ts
frontend/src/features/indicators/store/indicatorDefinitionsSlice.ts
frontend/src/features/indicators/store/chartIndicatorsSlice.ts
frontend/src/features/market/history/fetchEarlierMarketBars.ts
frontend/src/features/market/history/fetchInitialMarketBars.ts
frontend/src/features/market/history/initialBarLoadPolicy.ts
frontend/src/features/market/history/historyViewportAnchor.ts
```

后端建议新增：

```text
src/server/routes/indicators.py
src/indicator_library/models.py
src/indicator_library/repository.py
src/indicator_library/service.py
```

第一版也可把 definition 存在浏览器 IndexedDB，但不推荐：无法可靠做多页面并发、加密、revision 和未来迁移。ATI 本地服务资产库与现有登录用户绑定更稳妥。

## 11. 可访问性与键盘交互

- Dialog 使用 focus trap，关闭后焦点回到触发按钮。
- Picker 支持 combobox/listbox ARIA pattern。
- visibility、settings、remove 都有明确 aria-label，不只依赖 icon。
- validation status 同时使用文字和图标，不能只用红/绿颜色。
- 图表加载更多状态通过非打断式 `aria-live=polite` 报告。
- 删除和 source update 使用明确 action 文案，不用模糊的 Yes/No。

## 12. 埋点与审计

新增低基数事件：

```text
indicator.library.opened
indicator.definition.created|updated|deleted
indicator.import.started|completed|failed
indicator.chart.added|removed
market.history.earlier.requested|loaded|empty|failed|exhausted
market.history.initial.requested|loaded|expanded|failed
```

不记录 Pine 源码、价格数据或用户凭据。后端审计保留 definition id/revision、actor、时间和结果 reason code。

## 13. 测试与验收

### 13.1 Indicator library

- Pine paste、`.pine` upload、超大/错误文件。
- duplicate hash、同名不同源、revision conflict。
- CRUD、删除 active definition、修改源码后生成 revision。
- picker 键盘操作和 dialog focus restore。
- 最多 3 个 active indicator。

### 13.2 Infinite history

- 左边界只触发一个 in-flight 请求。
- K 线工具栏不再出现 `1d/1w/1M/1y` 时间范围 tags。
- 各 timeframe 的初始 target 符合 policy；320/736/1440px 宽度下首屏有足够 bars 且不超过 800。
- 首次加载不足 1.25 屏时能向前扩展，最多 3 次；成功后定位最新 bar。
- prepend 500 bars 后 anchor candle 像素位置不变（允许 <= 1 px 误差）。
- inclusive range 不产生重复 timestamp。
- 周末/休市空窗口正确向前探索且最多 3 次。
- exhausted 后不再请求。
- 请求失败可重试且图表不清空。
- symbol/timeframe 切换时丢弃旧响应。
- timeframe 切换重新执行 initial load；resize 不触发历史请求风暴。
- prepend 后不会被旧 duration-based limit 截断；达到 20,000 bars 时明确停止并提示。
- 加载过程中实时 ticker/new bar 继续工作。
- prepend 后 Resin 只接受最新 dataRevision，旧结果不覆盖。

## 14. 调整后的开发计划

在主设计 11–18 人日估算上增加：

| 工作包 | 估算 |
|---|---:|
| Indicator library 数据模型、CRUD API、前端维护弹窗 | 4–6 人日 |
| 自动首批加载、移除 duration 状态、历史分页与视口锚定 | 3–5 人日 |
| 新增交互/E2E/可访问性回归 | 2–3 人日 |

部分 UI 工作可与原 Resin MVP 合并，去重后第一版整体建议调整为 **16–25 人日**。

推荐执行顺序：

```text
0. Resin/CSP spike
1. ticker bar lifecycle
2. history pagination + viewport anchor
3. Lightweight Charts parity
4. Indicator definition CRUD + picker/import UI
5. Resin chart integration
6. E2E / accessibility / rollout
```

## 15. 需要确认的产品决策

1. Indicator definition 是否保存到 ATI 本地后端资产库，而不是仅保存在当前浏览器。
2. 单张图第一版最多同时启用 3 个 indicator 是否合适。
3. 历史分页第一版是否先复用 start/end range API，并把 cursor/limit endpoint 作为后续优化。
4. 图表可继续加载更早 candles，但 Resin 默认只计算最近 2,000 bars，是否接受此性能边界。
