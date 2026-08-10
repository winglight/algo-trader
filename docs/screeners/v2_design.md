# Screeners V2 — Alpaca 设计

状态：Architecture Design Only
实现状态：不在当前开发范围
前置条件：V1 共享 Definition/Capability/Compiler/UI contract 已稳定
目标 Adapter：Alpaca US Equities，优先支持免费 Basic market-data plan

本文只定义 V2 产品语义、能力边界和架构约束，不包含开发任务、排期、PR 批次、发布步骤或 V2 验收计划。当前唯一开发计划是 [V1 开发计划](./development_plan.md)。

## 1. V2 目标与硬边界

V2 在不增加第二套前端的前提下，让 Alpaca Adapter 成为 Screener 的另一种 Physical Provider：

```text
same Logical Definition / Wizard / Preview / Results / Logs
                            |
                            v
                  Screener Compiler
                            |
            +---------------+----------------+
            |                                |
       V1 IB Plan                     V2 Alpaca Plan
  native subscriptions          REST discovery + WS/state
```

冻结规则：

1. 一个 Screener 创建时绑定一个 Adapter，之后不可修改。
2. Alpaca Screener 不能读取 IB Discovery/Field/News/History，IB Screener 也不能读取 Alpaca 数据。
3. 不提供 IB/Alpaca 转换、兼容性分析、自动映射、suggested replacement 或跨 Adapter clone。
4. IB preset 和 Alpaca preset 独立。即使逻辑名称相似，也不宣称语义等价。
5. V2 只增加 Alpaca Capability Profile、Catalog mapping 和 Physical executor；不增加 `AlpacaScreenerPage/Form/Wizard`。
6. Adapter 差异必须显示在每一步，不能隐藏 Feed、覆盖范围、Plan、额度或 Premarket 限制。

## 2. 官方能力基线与动态探测

以下是 2026-08-10 核对的官方基线，不作为永远不变的硬编码：

| 能力 | Alpaca Basic 官方基线 | 设计处理 |
|---|---|---|
| 标的 | US Stocks & ETFs | V2 首期只暴露 US equities |
| 实时股票 Feed | IEX | Price/Volume/HOD/RVOL 标记 `IEX_ONLY` |
| WebSocket symbols | 30 | 全局共享 quota，不归单个 Screener 独占 |
| 历史范围 | Since 2016 | 仍受权限和最近数据限制 |
| 最近 SIP historical | 最近 15 分钟受限 | 不用 delayed SIP 冒充实时数据 |
| Historical REST | 200 requests/min | 全局 rate budget + 批量/cache/single-flight |
| Market Movers | SIP 排名，gainers/losers 各 Top 1–50 | REST Discovery Source |
| Most Active | SIP 排名，volume/trades Top 1–100 | REST Discovery Source |
| Stock Movers 盘前 | 正常开盘前仍是上一交易日结果 | Premarket blocking warning |

官方参考：

- [Alpaca Market Data plans](https://docs.alpaca.markets/us/v1.1/docs/about-market-data-api)
- [IEX 与 SIP Feed 说明](https://docs.alpaca.markets/us/docs/market-data-faq)
- [Top Market Movers](https://docs.alpaca.markets/us/v1.4.2/reference/movers-1)
- [Most Active Stocks](https://docs.alpaca.markets/us/reference/mostactives-1)
- [Stock Snapshot](https://docs.alpaca.markets/us/reference/stocksnapshotsingle)

Broker Runner 启动连接后必须执行 entitlement/capability probe，并将实际 Feed、limits、endpoint access、rate headers 和 probe time 投影到 Profile。官方文档值只作为保守 fallback；403/429、账户套餐或服务器 header 与文档不同，以实际 probe 和较小限制为准。

## 3. Alpaca Capability Profile

V2 仍返回共享 `ScreenerCapabilityProfile`：

```json
{
  "profileId": "alpaca-paper:basic:probe-...",
  "adapter": {
    "id": "alpaca_paper",
    "provider": "alpaca",
    "displayName": "Alpaca",
    "environment": "PAPER",
    "plan": "BASIC"
  },
  "supported": true,
  "steps": {
    "basics": {"supported": true},
    "discovery": {
      "supported": true,
      "catalogKind": "discovery_source",
      "multiple": true,
      "combination": ["ALL"],
      "executionModes": ["INTERVAL"],
      "maxSources": 4
    },
    "fields": {"supported": true, "catalog": true},
    "customFields": {"supported": true, "expressionVersion": "formula_feature_expression.v1"},
    "filters": {"supported": true, "combination": ["ALL"]},
    "detector": {"supported": true, "types": ["NEW_HIGH_OF_DAY"]},
    "runtime": {"supported": true, "scheduleModes": ["SESSION", "INTERVAL", "SUBSCRIPTION"]},
    "actions": {"supported": true}
  },
  "coverage": {
    "realtimeFeed": "IEX",
    "realtimeConsolidation": "SINGLE_EXCHANGE",
    "discoveryRankingFeed": "SIP",
    "historicalRealtimeWindow": "IEX"
  },
  "limits": {
    "marketDataRequestsPerMinute": {"value": 200, "scope": "OWNER", "source": "PROBE_OR_DOCUMENTED_FALLBACK"},
    "realtimeSymbols": {"value": 30, "scope": "OWNER", "source": "PROBE_OR_DOCUMENTED_FALLBACK"},
    "discoveryRefreshMinSeconds": {"value": 15, "scope": "ATI_SAFETY_POLICY"}
  },
  "semanticNotices": [
    {
      "code": "alpaca.basic.iex_only",
      "steps": ["basics", "fields", "customFields", "detector", "review"],
      "severity": "WARNING",
      "titleKey": "screeners.notices.alpacaIex.title",
      "messageKey": "screeners.notices.alpacaIex.message"
    },
    {
      "code": "alpaca.movers.previous_day_before_open",
      "steps": ["discovery", "runtime", "review"],
      "severity": "BLOCKING",
      "appliesWhen": {"source": "MARKET_MOVERS_GAINERS", "sessionIncludesPremarket": true}
    }
  ],
  "probedAt": "..."
}
```

数字不写进 React 常量。Profile 需要同时返回 `documentedLimit/observedLimit/effectiveLimit`，Compiler 始终使用最小有效值。

## 4. 统一 Wizard 下的 V2 语义

九步、组件和 API 与 V1 完全相同。下面只描述 Profile/Catalog 如何改变同一页面的内容。

### 4.1 Basics

统一 Adapter card 显示：

```text
Adapter          Alpaca (locked after create)
Plan             Basic
Asset            US Stocks & ETFs
Realtime Feed    IEX only
Realtime Quota   observed / 30 owner-wide
REST Budget      observed / 200 per minute owner-wide
```

页面必须说明 IEX 是单一交易所，实时 Price/Volume/HOD/RVOL 可能显著不同于全美 consolidated SIP。Basic 不显示一个无法选择的 IEX/SIP Feed switch。

### 4.2 Discovery Sources

共享 `kind=discovery_source` Catalog 映射：

| Canonical key | Alpaca physical endpoint/parameter | 限制 |
|---|---|---|
| `MARKET_MOVERS_GAINERS` | movers.gainers | Top 1–50；盘前是上一交易日 |
| `MARKET_MOVERS_LOSERS` | movers.losers | Top 1–50；盘前是上一交易日 |
| `MOST_ACTIVE_VOLUME` | most-actives `by=volume` | Top 1–100 |
| `MOST_ACTIVE_TRADES` | most-actives `by=trades` | Top 1–100 |

页面仍然固定 `All sources must match (AND)`。它必须提示 Movers 与 Most Active 的交集可能漏掉只进入一个 Top-N 榜单的股票，不能把两个 REST 榜单描述成与 IB Scan Code 等价。

当 Runtime 包含 04:00–09:30 ET 且选择 stock Movers 时，显示 blocking notice：开盘前是上一交易日 movers，不适合当前盘前 gainers discovery。用户必须删除该 Source 或把 session 调整到正常开盘后；不能只点“忽略”。

Preview 响应仍是 normalized source/count/symbols/timestamp/coverage。前端不知道实际 REST path。

### 4.3 Fields

Basic 可用 canonical field 只来自 Alpaca Adapter 当前 probe，例如 latest trade/quote、minute bar、daily bar、previous daily bar 和 IEX stream 能产生的字段。每个 item 显示：

```text
Price
Source: Alpaca Market Data
Coverage: IEX only
Mode: WebSocket / Snapshot
```

`float_shares` 若 Alpaca Adapter 没有精确来源，显示 disabled + `Unavailable from Alpaca Basic`，不能从 IB 或第三方 Adapter 补齐，也不能替换成 shares outstanding。完整 IB Small Cap preset 因此不可用于 Alpaca。

News 是 capability-probed optional field。当前账户返回 403 或未声明 news 时，`has_recent_news` 不可选择；不能回退到 IB News。

### 4.4 Custom Fields

Expression editor、函数和验证器完全复用 V1。差异体现在 base field semantic profile：

```text
relative_volume = session_cum_volume /
                  mean_by_session_time(session_cum_volume, 20)
```

在 Basic 下，当前和历史 input 必须使用兼容的 IEX/session 口径，并将输出标记 `IEX_ONLY`。若历史只能取得 delayed SIP 而当前是 IEX，Compiler 不允许混算；不得产生一个无 provenance 的 RVOL。

### 4.5 Filters

页面仍固定 AND。多数条件由 ATI 本地计算；Hint 显示 Alpaca Screener REST 只有有限 native 参数，不能暗示 Price/Float/RVOL 已由服务器筛选。不可用 Field 不进入 Combobox。

### 4.6 Event Detector

同一个 `NEW_HIGH_OF_DAY` detector 使用 Alpaca IEX trade/bar state，页面和事件 payload 必须显示：

```text
Coverage: IEX only
This HOD may differ from consolidated US-market HOD.
```

历史 seed 与实时 update 必须同 Feed/Session。不能用 delayed SIP seed + IEX realtime 生成 HOD。

### 4.7 Runtime

同一 Runtime 页面显示：Discovery REST refresh interval、共享 REST budget、全局 realtime symbol capacity 和当前分配。达到 30-symbol owner-wide quota 后不随机淘汰：

```text
QUALIFIED -> WATCHING
          -> WAITING_FOR_STREAM_SLOT
```

按 Definition 明确的排序和 `maxWatchingSymbols` 保留前 N；释放 slot 后按稳定次序晋升。Screener、Strategy、Chart、Deployment 的 Alpaca stream 都计入同一 Broker Runner quota projection。

### 4.8 Actions 与 Review

通知/Deployment UI 不变。Review 必须汇总：不可变 Adapter、Basic plan、IEX/SIP provenance、Premarket warning、REST/WS quota、unavailable fields 和预计 Physical tasks。任何 BLOCKING notice 都禁止 Start。

## 5. V2 Physical Execution Plan

Alpaca 不模拟 IB subscription。Compiler 输出：

```text
DISCOVERY_REST_REFRESH (Movers / Most Active)
  -> normalized full source snapshots
  -> source intersection
  -> SNAPSHOT_BATCH / HISTORY_QUERY
  -> MARKET_STREAM for bounded Watch Set
  -> shared Feature Engine
  -> Filters
  -> HOD Detector
  -> Actions
```

Discovery snapshot 必须带 `replace=true`、source key、ranking Feed=`SIP`、source timestamp 和 request evidence。Market field update 带 Feed=`IEX`。Symbol State 不抹平这两种覆盖；每个 field/event 保留 provenance。

## 6. REST 频率和全局配额

Broker Runner 是 Alpaca credential、REST budget 和 WebSocket quota 的唯一 owner。Screeners 不能直接调用 Alpaca，也不能为自己维护独立的 200 RPM 计数。

### 6.1 REST Budget

- 连接 probe 读取 plan 和 rate-limit headers；缺失时 Basic 使用 200 RPM documented fallback；
- ATI 默认 safety fraction 为 80%，即全系统可调度预算不超过 160 RPM，其余留给恢复/用户操作；实际 observed limit 更低时同步降低；
- budget 按 owner/account scope 在 Discovery、Snapshot、History、Strategy、Chart 之间统一仲裁；
- Discovery 每个 source 默认不快于 15 秒；两个 source 正常刷新约 8 calls/min；
- Preview 若存在 freshness 小于 15 秒的共享 snapshot，复用缓存；否则进入同一 scheduler，不能绕过预算立即请求；
- Snapshot 使用 multi-symbol/batch endpoint；History 使用 batch、cache、single-flight 和有界并发，禁止 per-symbol request storm；
- 429 遵守 Alpaca rate headers/Retry-After，full-jitter exponential backoff，并将 runtime 置 `RATE_LIMITED/DEGRADED`；
- 401/403 不重试风暴，立即刷新 capability/entitlement 状态；
- UI 手动 Refresh 只是 mutation 请求，不保证立即访问 Alpaca，也不能连续点击突破预算。

### 6.2 WebSocket Quota

- Basic documented fallback 为 owner-wide 30 symbols；实际连接 ack/probe 更小时使用较小值；
- 同一 symbol/feed 使用 ref-counted shared subscription；
- quota allocation 可审计，显示 consumer、priority、allocatedAt；
- Stop/exit/disconnect 精确 release；重连重新仲裁，不能重复占 slot；
- 付费 plan 即使声明 unlimited，也保留本地 safety ceiling，防止错误 Definition 全市场订阅。

## 7. Alpaca Catalog

Alpaca 没有 IB `reqScannerParameters()` 式动态大目录。V2 使用 Adapter 版本化 Catalog manifest：

```text
Alpaca adapter package manifest
  -> discovery source definitions
  -> parameter schemas
  -> canonical field mappings
  -> coverage/semantic notices
  -> capability probe overlays availability/limits
  -> Screeners atomic Catalog version
```

Catalog item 仍使用 `key/name/description/parameterSchema/executionMode/coverage`，同一个 ≥3 字符 Combobox。官方 endpoint 发生变化时通过 Adapter/Catalog 版本升级，不由前端写死。管理员 override 不能虚构 Alpaca 不支持的 endpoint 或 Field。

## 8. Basic 与付费计划扩展

V2 先以 Basic 为默认最小能力。未来付费 market-data plan 仍使用同一个 `provider=alpaca` 和同一套页面，只由 probe 产生不同 Profile，例如：

| 能力 | Basic | 付费扩展 |
|---|---|---|
| Realtime Feed | IEX | SIP / all US exchanges（以 probe 为准） |
| WebSocket symbols | documented 30 | documented unlimited，但 ATI 仍设 safety ceiling |
| Historical RPM | documented 200 | documented 10,000（以 probe/header 为准） |
| 最近 SIP historical | 受限 | capability 允许时解除 |

套餐升级/降级不是 Adapter conversion，`adapterBinding` 不变。Profile 变化触发重新 compile：

- 升级：用户可显式选择新 Feed/能力；系统不自动改变现有 Definition 的数据语义；
- 降级：引用不可用 SIP/额度的 Definition 进入 `CAPABILITY_CHANGED/BLOCKED`，不静默切到 IEX；
- price、plan name 和官方数字不写死在 UI，全部来自 probe/profile；
- `float_shares` 等非套餐能力不会因为付费自动假定可用。

## 9. V2 错误与状态语义

V2 在共享错误结构中增加设计 code：

```text
alpaca_plan_capability_unavailable
alpaca_iex_only_semantics
alpaca_movers_previous_day_before_open
alpaca_rest_budget_exhausted
alpaca_realtime_symbol_limit
alpaca_recent_sip_not_entitled
alpaca_feed_mismatch
alpaca_discovery_forbidden
```

这些 code 驱动统一 Hint/Trace/状态，不选择不同页面。`WAITING_FOR_STREAM_SLOT`、`RATE_LIMITED`、`CAPABILITY_CHANGED` 必须出现在 normalized runtime status 中。

## 10. V2 非目标

- 不把 Alpaca Basic 宣传为 consolidated full-market realtime scanner；
- 不使用 `*` 全市场 WebSocket 绕过 Basic 30-symbol限制；
- 不用轮询 UI 驱动 REST Discovery；
- 不用 delayed SIP 冒充实时 SIP；
- 不提供 IB preset 到 Alpaca preset 的转换；
- 不从其他 Adapter 补 Float、News 或行情；
- 不因付费计划增加第二套前端；
- 本文不授权或安排任何 V2 开发工作。
