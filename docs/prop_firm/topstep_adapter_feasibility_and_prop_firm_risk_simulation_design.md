# Topstep Adapter 可行性与多 Prop Firm 风控/蒙特卡罗设计方案

> 状态：评估与设计，不包含开发实施  
> 评估日期：2026-07-19  
> 适用仓库：`algo-trader` 主程序、本地 Risk / Exit Engine / Simulation，以及 Cloud Strategy Studio 设计态  
> 规则基线：以文末列出的 Prop firm 官方页面为准；本文不是法律、税务或收益承诺

## 1. 执行摘要

### 1.1 总体结论

接入 TopstepX / ProjectX 的技术可行性为 **高**，但生产可用性取决于先完成 prop firm 规则引擎和账户级保护，而不是先完成“能下单”的 adapter。

现有系统已经具备较好的基础：

- Broker Runner 已采用动态 adapter、manifest、capability 和 profile allowlist；
- Orders 已持久化 `adapter_id`、`adapter_order_id`、`client_order_id` 和 adapter metadata；
- Risk / EE 已有 `risk.v2`、`ee.v2`、策略级运行时和审计链；
- Simulation Runner 已能做策略历史回放；
- 通用 Monte Carlo 已能做交易序列 bootstrap、回撤和执行压力测试。

但还缺少四项关键能力：

1. **Prop firm 规则的版本化领域模型**：当前 `daily_max_loss` / `max_drawdown` 不能准确表达日终 trailing MLL、payout cycle、best-day consistency、动态 scaling plan 等规则。
2. **账户级实时状态机**：现有 Risk 主要以策略/订单/持仓为中心；prop firm 规则必须以 `provider + account + program phase` 为主键，统一观察所有策略和人工交易。
3. **盘中净值路径模拟**：只随机重排已平仓 trade PnL 会漏掉未实现 PnL 触碰 MLL/DLL 的 first-passage breach。
4. **本地设备执行边界**：Topstep 当前禁止 VPS、VPN 和远程服务器发起交易；下单 adapter 必须运行在个人本地设备，Cloud Studio 只能设计、发布和观察，不能直接发单。

因此建议按以下顺序推进：

```text
规则模板与 PropFirmPolicySpec
        ↓ compile
RiskManagementSpecV2 + ExitEngineSpecV2 + Simulation constraints
        ↓
历史回放 + 月度 Monte Carlo 合规评估
        ↓
ProjectX Practice Account 只读/影子验证
        ↓
单账户、单 MNQ、最小仓位受控执行
```

### 1.2 对三个目标的回答

| 目标 | 可行性 | 推荐实现 |
|---|---:|---|
| 基于不同 firm 规则生成 Risk / EE spec | 高 | 新增版本化 `PropFirmPolicySpec` 作为唯一规则源，再编译为现有 `risk.v2` / `ee.v2`；不在 adapter 中重复业务规则 |
| 蒙特卡罗计算每月违规概率 | 高，但需扩展 | 以“交易日块 bootstrap + 盘中权益路径 + 规则状态机”模拟每条月度路径；输出按规则的 first-passage 概率和置信区间 |
| 多 firm 配置和默认模板 | 高 | 后端模板注册表 + 数据库发布版本；Topstep/FTMO 官方模板和用户 overlay 分层；模板必须带来源、核验时间和有效期 |

## 2. 重要规则澄清

### 2.1 “违反规则”和“没有完成目标”必须分开

Prop firm 的约束至少有五种不同语义，不能都叫 `violation`：

| 类型 | 例子 | 运行时处理 | 模拟结果 |
|---|---|---|---|
| `hard_breach` | Topstep MLL、FTMO Maximum Loss | 提前 buffer 强平并锁定账户；触线即记录 breach | `P(hard breach)` |
| `compliance_breach` | 超仓、禁用行为、交易时段违规 | 阻断或纠正；记录待 provider review 的违规事实 | `P(compliance breach)` |
| `session_lock` | Topstep 可选 DLL | 当日撤单、平仓、禁止新开仓；次交易日重置 | `P(session lock)`，不等同账户失败 |
| `eligibility_objective` | Profit Target、最少交易日、最小盈利日 | 不应强制制造交易；只做进度和到期评估 | `P(objective met)` / `P(not met)` |
| `consistency_objective` | Topstep best-day ratio | 接近阈值时停止盈利方向的新风险；通常不是立刻销户 | `P(consistency miss)` |
| `local_guard` | 用户自定月最大盈利、月最小盈利 | 仅为 Algo Trader 内部策略，不得冒充 firm 官方规则 | `P(local guard hit)` |

用户提出的“每日/月最大亏损、每日/月最大盈利、每月最小盈利”都应支持，但默认模板必须忠实反映 firm：

- Topstep 当前有 MLL、可选 DLL、profit target / consistency / payout objectives；
- Topstep 当前没有通用的“月最大盈利”或“月最小盈利”硬规则；
- “每日最大盈利”可作为保护 consistency 的内部 guard，但必须标记为 `local_guard`；
- 月度最小盈利更适合做 `objective` / pace 指标，不能为了达标在月末强制开仓。

### 2.2 Topstep MLL 的当前语义

截至本评估日期，Topstep 官方说明为：

- 50K / 100K / 150K 的 MLL 金额分别为 2,000 / 3,000 / 4,500 美元；
- MLL 依据**日终余额**上移，永不下移，并在起始余额处锁定；
- 盘中用包含未实现 PnL 的实时净值监控，触碰或跌破阈值即触发；
- XFA 从 0 余额开始，50K XFA 的初始 MLL 为 -2,000，余额达到 2,000 后 MLL 锁定在 0；首次 payout 后 MLL 设为 0。

这意味着对话背景中“MLL 随盘中未实现盈利实时上移”的描述已经不适合作为当前实现依据。模拟器必须分别维护：

```text
intraday_equity(t)       // 实时 breach 判定
end_of_day_balance(d)    // 次日 trailing floor 更新依据
locked_floor             // 达到起始余额/0 后的永久 floor
```

### 2.3 Topstep 交易日不是自然日

Topstep 交易日当前为 `17:00 CT → 次日 15:10 CT`，工作日必须在 15:10 CT 前平仓，官方提示 15:08 CT 后避免新开仓。所有状态聚合必须用 `America/Chicago` 和 firm session calendar，持久化仍使用 UTC。

“日”、“月”和 “payout cycle”必须是三个独立窗口：

- `trading_session`：firm 定义的交易日；
- `calendar_month`：模板指定时区的自然月；
- `payout_cycle`：从激活/上次 payout 后的下一有效交易日起计算，并按 firm 规则重置。

## 3. Topstep Adapter 可行性评估

### 3.1 官方 API 能力与现有系统的映射

ProjectX 当前提供 JWT/API key 登录、REST 下单/改单/撤单、账户/合约/订单/持仓/成交查询、历史 bars，以及 SignalR user/market hubs。实时 user hub 可推送账户余额、订单、持仓和成交；market hub 可推送 quote、trade 和 DOM。

| Algo Trader 需求 | ProjectX 能力 | 结论 |
|---|---|---|
| 身份认证 | API key + username 换 JWT；token 有有效期 | 可实现，需要自动续期和密钥隔离 |
| 合约发现 | contract search / available / by-id，含 tick size/value | 可实现，必须处理 MNQ front-month roll |
| 下单 | Market、Limit、Stop、Trailing、Join Bid/Ask；支持 bracket 字段 | 可覆盖当前 futures 主路径 |
| 撤单/改单 | REST cancel / modify | 可覆盖 |
| 持仓与账户余额 | REST snapshot + user hub 推送 | 可覆盖 reconciliation 和实时 risk state |
| 成交与费用 | trade search + user hub trade event | 可覆盖 PnL/fee 对账 |
| 实时行情 | SignalR quote/trade/DOM | 可作为 Topstep 账户的权威实时行情 |
| 历史行情 | History retrieveBars | 可用于 practice 验证；长期研究仍需明确数据授权和完整性 |
| Sandbox | Topstep 官方明确当前没有 API sandbox | 是主要交付风险；只能先用 Practice Account 并限制权限/仓位 |

### 3.2 与 Broker Runner 的适配方式

建议新增独立 profile：

```text
profile_id: projectx_topstep
entrypoint: src.broker_adapters.projectx_topstep:create_adapter
environment: SIMULATED_PROP / LIVE_PROP
```

不要修改 `ibkr_paper` adapter。新 adapter 实现现有 Broker SDK contract，并增加 capability extensions：

```json
{
  "provider": "topstep",
  "transport": ["rest", "signalr"],
  "supportsBracketOnEntry": true,
  "supportsAccountBalanceStream": true,
  "supportsProviderRiskSnapshot": false,
  "requiresLocalPersonalDevice": true,
  "hasOfficialSandbox": false
}
```

第一阶段只允许一个 Topstep account 被选为 active execution account。虽然 API 可暴露多个账户，但多账户 copier、跨账户仓位净额和 prohibited conduct 会显著放大合规风险，不应和首版一起开放。

### 3.3 Adapter 的职责边界

Adapter 负责：

- API 认证、token 更新、连接/重连；
- provider DTO 与 Broker SDK DTO 映射；
- 订单、成交、持仓、余额和行情事件推送；
- 幂等 tag、provider order id、错误码和原始 metadata；
- snapshot + stream reconciliation；
- `cancel_all`、`flatten` 等受控原语。

Adapter 不负责：

- 判断 MLL / consistency / payout eligibility；
- 计算月度目标；
- 自动选择更宽松的 firm 模板；
- 连接失败时改用 IB 行情或 IB 账户下单；
- 在 Cloud Studio 或 VPS 代替本地主程序提交订单。

业务规则必须由 Risk Service 的 prop policy runtime 单点拥有，避免 adapter、Risk、Simulation 三套逻辑漂移。

### 3.4 必须解决的技术风险

1. **无正式 sandbox**：所有订单 API 错误均由用户承担。验收必须使用 Practice Account、最小数量、硬编码 live gate 和人工解锁。
2. **SignalR 状态恢复**：重连后不能只续订事件，必须先抓账户/订单/持仓/trades snapshot，再以事件序列恢复。
3. **事件乱序和重复**：使用 `(adapter_id, account_id, provider_event_type, provider_id, update_timestamp)` 去重；本地 `client_order_id` 映射到 ProjectX `customTag`。
4. **账户净值来源**：provider account event 暴露 balance，但 MLL breach 还需要未实现 PnL；必须用 provider quote + provider position 重建实时 equity，并和平台 UI/账户事件做差异告警。
5. **前月合约切换**：Topstep 要求交易指定 front month；contract resolver 必须以 provider `activeContract` 和 firm 规则为准，禁止仅凭本地月份算法兜底。
6. **本地执行限制**：下单链仅运行在个人设备；Cloud Gateway / Studio 只能传递已审核 spec/deployment，不保存 API key，不调用 ProjectX order endpoint。
7. **行情一致性**：Topstep adapter 激活时，Risk 的实时阈值和执行保护必须订阅 ProjectX 行情；不允许静默使用 IB 或缓存旧价。
8. **极端行情滑点**：内部 liquidation threshold 必须早于 firm floor，并把预估平仓滑点、未完成 bracket 和 pending order 风险纳入 buffer。

### 3.5 可行性评级

| 维度 | 评级 | 说明 |
|---|---:|---|
| API 覆盖 | 高 | 核心订单、状态、行情均有正式接口 |
| 现有架构适配 | 高 | Broker Runner 插件化与 Orders adapter 字段可复用 |
| 风控准确性 | 中 | 需新增账户级状态机、firm calendar 和 provider equity reconciliation |
| 测试可控性 | 中低 | 无正式 API sandbox；Practice 不能替代全部 funded 行为 |
| 运维适配 | 中 | 必须本地运行，不能沿用云 VPS 执行模式 |
| 综合结论 | **可行，建议实施** | 先规则/模拟，后 adapter；首版限定 TopstepX + 单账户 + MNQ |

## 4. 建议的领域模型

### 4.1 新增 `PropFirmPolicySpec`

不建议把 firm 规则直接散落到 `riskManagementSpec.rules.account[]`。建议在 StrategySpec 中新增正式字段：

```text
StrategySpecDocument
├─ riskManagementSpec
├─ exitEngineSpec
├─ orderSpec
├─ simulationSpec
└─ propFirmPolicySpec   // 新增：版本化规则事实源
```

`PropFirmPolicySpec` 经后端 compiler 生成或校验：

- `riskManagementSpec`：pre-entry / order / position / account gates；
- `exitEngineSpec`：持仓级 hard stop、强制 flatten、emergency exit；
- `orderSpec`：允许订单类型、bracket、reduce-only、滑点保护；
- `simulationSpec`：session calendar、路径状态、breach/objective metrics。

当前 `RiskManagementSpec` 和 `ExitEngineSpec` 对未知顶层字段会忽略，因此不能未经 schema 修改就把 `programRules` 塞进去，否则序列化后可能丢失。新增字段必须同步主 SDK 与 `cloud/packages/ati-shared-sdk`，并更新 `docs/specification.md`。

### 4.2 顶层结构建议

```json
{
  "schemaVersion": "prop-policy.v1",
  "policyId": "topstep.combine.50k.2026-07",
  "provider": "topstep",
  "program": "trading_combine",
  "phase": "evaluation",
  "accountPlan": "50k",
  "currency": "USD",
  "templateVersion": 1,
  "effectiveFrom": "2026-07-01T00:00:00Z",
  "effectiveTo": null,
  "verifiedAt": "2026-07-19T00:00:00Z",
  "sourceRefs": [],
  "calendar": {},
  "equityModel": {},
  "rules": [],
  "objectives": [],
  "localGuards": [],
  "enforcement": {},
  "simulation": {}
}
```

### 4.3 统一 Rule schema

```json
{
  "ruleId": "maximum_loss_limit",
  "kind": "equity_floor",
  "classification": "hard_breach",
  "scope": "account",
  "window": "account_lifetime",
  "enabled": true,
  "metric": "realtime_equity_after_fees",
  "operator": "lte",
  "threshold": {
    "mode": "trailing_eod_balance",
    "amount": 2000,
    "upperLock": 50000
  },
  "resetPolicy": "never",
  "actions": {
    "warning": "freeze_new_entries",
    "critical": "cancel_all_and_flatten",
    "breach": "halt_account"
  },
  "buffers": {
    "warningAmount": 300,
    "liquidationAmount": 150,
    "includeEstimatedExitCost": true
  }
}
```

### 4.4 必须支持的规则族

| Rule kind | 用途 | Risk / EE 归属 |
|---|---|---|
| `equity_floor` | 静态或 trailing 最大亏损，包含未实现 PnL | Risk account；触发时委派 EE/Orders 全平 |
| `period_loss_limit` | 日/周/月最大亏损 | Risk account / strategy，按窗口重置 |
| `period_profit_cap` | 日/月最大盈利或 consistency 保护 | Risk pre-entry + account lock；通常为 local guard |
| `period_profit_objective` | 月最小盈利、profit target | Objective tracker，不主动扩大风险 |
| `best_period_ratio` | 最佳日 / 总利润一致性 | Risk pre-entry + objective tracker |
| `minimum_active_periods` | 最少交易日、盈利日 | Objective tracker |
| `position_limit` | 最大合约数、动态 scaling tiers、micro 权重 | Risk order / position |
| `session_flatten` | 禁止隔夜、收盘前撤单平仓 | Risk pre-entry + EE emergency state |
| `news_exposure_limit` | 重大新闻时禁止最大仓位等 | Risk pre-entry / position |
| `order_rate_limit` | 每日/每周 trades、平台消息限制 | Risk order |
| `payout_cycle` | payout 后重置 consistency、MLL floor 等 | Account lifecycle state machine |
| `provider_prohibited_behavior` | stacking、异常成交、unfair technology | 可观测指标 + 人工审核；不能承诺完全自动判定 |

### 4.5 Rule classification 与 action 必须正交

同一个数值阈值在不同 firm 的含义可能不同。例如 Topstep DLL 是 session lock，不是永久失败；FTMO Maximum Daily Loss 是交易目标违规。Rule schema 不能根据名称猜动作，必须显式配置：

```text
classification = hard_breach | compliance_breach | session_lock | objective | local_guard | advisory
action         = warn | block_entry | cancel_orders | reduce | flatten | lock_session | halt_account
```

## 5. Risk / EE 编译设计

### 5.1 Compiler 输出

`PropFirmPolicyCompiler` 输入 policy + account binding + strategy spec，输出不可变 deployment bundle：

```text
CompiledPropDeployment
├─ propPolicyHash
├─ riskManagementSpec
├─ exitEngineSpec
├─ orderSpec
├─ simulationRuleSet
├─ requiredCapabilities
└─ validationReport
```

发布前校验：

- provider/profile 是否匹配；
- 账户 phase 和模板 phase 是否一致；
- 所有时区、窗口、reset policy 是否完整；
- 公式输入能否从 adapter/runtime 获得；
- firm hard rule 是否被用户 override 放宽；
- adapter 是否支持要求的 order/stream capability；
- 模板是否过期或未核验；
- `warning buffer > liquidation buffer > 0`；
- 策略级规则不得覆盖账户级 firm hard rule。

任何关键字段缺失必须 `reject_spec`，不得回退到通用 risk 模板。

### 5.2 RiskManagementSpec 扩展规则

建议新增以下 runtime rule type：

```text
prop_equity_floor
prop_period_loss_limit
prop_period_profit_cap
prop_best_period_ratio
prop_minimum_active_periods
prop_position_limit
prop_session_gate
prop_news_exposure_limit
prop_payout_state_gate
```

arbitration 固定遵守：

```text
provider hard rule
> provider session lock
> user stricter local guard
> strategy/account ordinary risk
> strategy signal
```

用户只允许把内部 buffer 调得更保守，不能把 firm floor、position max、close deadline 调得更宽松。

### 5.3 EE 的边界

账户 MLL 是账户级 Risk，不应伪装成单一策略 EE rule。推荐链路：

```text
Account Prop Risk State
  ├─ warning       → freeze all new entries
  ├─ liquidation   → create account_exit_intent
  └─ breach        → halt account + immutable audit

account_exit_intent
  → enumerate all provider positions
  → cancel all working entry orders
  → emit per-position reduce-only exit intents
  → EE arbitration assigns highest priority
  → Orders executes and reconciles until flat
```

EE 新增两个 state rule 即可：

- `firm_session_flatten`：在内部 deadline 到达时退出；
- `firm_account_emergency_exit`：接收账户级风险意图，优先级高于 profit/strategy exit。

平仓失败时禁止 fallback 为“继续交易”。应冻结新开仓、持续 reconcile，并产生系统异常告警。

### 5.4 账户级状态快照

```json
{
  "provider": "topstep",
  "accountId": "12345",
  "policyId": "topstep.combine.50k.2026-07",
  "asOf": "2026-07-19T14:00:00Z",
  "balance": 50750.0,
  "unrealizedPnl": -120.0,
  "estimatedExitCost": 8.5,
  "realtimeEquity": 50621.5,
  "mllFloor": 48750.0,
  "distanceToFirmFloor": 1871.5,
  "distanceToInternalLiquidation": 1721.5,
  "sessionPnl": 210.0,
  "calendarMonthPnl": 1450.0,
  "bestDayPnl": 700.0,
  "consistencyRatio": 0.4828,
  "tradingDays": 4,
  "state": "allowed"
}
```

状态必须由后端推送到前端；前端不得轮询计算或自行排序/聚合规则状态。

## 6. 默认模板设计

### 6.1 模板分层

```text
Official Template      // 官方规则，用户不可放宽
  + Account Binding    // 账户、phase、选定 DLL/path、provider 状态
  + Local Guard Overlay// 用户可配置，必须更保守
  = Effective Policy
```

每个模板必须包含：

- `effectiveFrom` / `effectiveTo`；
- `verifiedAt` 和 `reviewDueAt`；
- 每条规则的官方 source URL；
- `official`、`derived` 或 `local` 来源标签；
- 模板 hash 和签名/发布者；
- 变更 diff 和 migration policy。

禁止把官网抓取作为交易路径的实时依赖。规则更新应由管理员审核后发布新模板版本，旧 deployment 不自动切换；若旧版本超过 review due date，则禁止新部署并告警现有 deployment。

### 6.2 Topstep 50K Trading Combine 默认模板

下面是设计示例，数值基于本评估日期的官方规则：

```json
{
  "policyId": "topstep.combine.50k.2026-07",
  "provider": "topstep",
  "program": "trading_combine",
  "phase": "evaluation",
  "accountPlan": "50k",
  "calendar": {
    "timezone": "America/Chicago",
    "sessionOpen": "17:00:00",
    "sessionClose": "15:10:00",
    "internalNoEntryTime": "15:05:00",
    "internalFlattenTime": "15:08:00",
    "positionsMustBeFlat": true
  },
  "equityModel": {
    "initialBalance": 50000,
    "currency": "USD",
    "includeUnrealizedPnl": true,
    "includeFees": true,
    "breachComparison": "lte"
  },
  "rules": [
    {
      "ruleId": "mll",
      "kind": "equity_floor",
      "classification": "hard_breach",
      "threshold": {
        "mode": "trailing_eod_balance",
        "amount": 2000,
        "upperLock": 50000,
        "movesDown": false
      }
    },
    {
      "ruleId": "max_position",
      "kind": "position_limit",
      "classification": "compliance_breach",
      "threshold": {
        "maxMiniEquivalent": 5,
        "microToMiniRatio": 10
      }
    },
    {
      "ruleId": "optional_dll",
      "kind": "period_loss_limit",
      "classification": "session_lock",
      "enabled": false,
      "threshold": {"amount": 1000},
      "window": "trading_session"
    }
  ],
  "objectives": [
    {
      "ruleId": "profit_target",
      "kind": "period_profit_objective",
      "threshold": {"amount": 3000},
      "window": "evaluation_phase"
    },
    {
      "ruleId": "consistency",
      "kind": "best_period_ratio",
      "threshold": {"maxRatio": 0.5, "period": "trading_session"},
      "effectOnMiss": "increase_required_total_profit"
    }
  ],
  "localGuards": [
    {"ruleId": "daily_profit_cap", "kind": "period_profit_cap", "enabled": false, "window": "trading_session"},
    {"ruleId": "monthly_loss_cap", "kind": "period_loss_limit", "enabled": false, "window": "calendar_month"},
    {"ruleId": "monthly_profit_cap", "kind": "period_profit_cap", "enabled": false, "window": "calendar_month"},
    {"ruleId": "monthly_min_profit", "kind": "period_profit_objective", "enabled": false, "window": "calendar_month"}
  ]
}
```

若用户启用 Daily Profit Cap 保护 consistency，默认值不应硬编码为任意金额，而应由公式生成：

```text
internal_daily_profit_cap
  = profit_target × best_day_ratio
  - configured_safety_buffer
  - estimated_exit_cost
```

### 6.3 Topstep 50K XFA Consistency 模板

与 Combine 的主要差异：

- 初始 balance 为 0，初始 MLL floor 为 -2,000；
- 日终 balance 上移 floor，balance 达 2,000 后 floor 锁定 0；
- 至少 3 个交易日，每天至少一笔交易；
- 最大单日净利润 / payout cycle 总净利润必须 `<= 40%`；
- payout 后 MLL 永久为 0，consistency 和 trading-day count 重置；
- position limit 由 XFA scaling plan 决定，且新 tier 次 session 才生效；
- 可选 DLL 的 classification 仍是 session lock。

Scaling Plan 的完整 tier 值当前官方帮助页以图表/平台状态呈现，首版模板不得凭记忆硬编码。建议在账户激活时要求管理员录入/确认 provider 显示的 tier 表，并将其作为有来源的 `Account Binding`；读取不到当前 tier 时必须阻断新开仓。

### 6.4 FTMO 100K 2-Step 示例模板

多 firm 能力可用 FTMO 2-Step 验证模型通用性：

```json
{
  "policyId": "ftmo.challenge.2step.100k.2026-07",
  "provider": "ftmo",
  "program": "challenge_2_step",
  "accountPlan": "100k",
  "calendar": {"timezone": "Europe/Prague", "dayBoundary": "00:00:00"},
  "rules": [
    {
      "ruleId": "maximum_daily_loss",
      "kind": "period_loss_limit",
      "classification": "hard_breach",
      "threshold": {"percentOfInitialCapital": 0.05},
      "metric": "equity_including_open_pnl_swaps_commissions",
      "window": "provider_day"
    },
    {
      "ruleId": "maximum_loss",
      "kind": "equity_floor",
      "classification": "hard_breach",
      "threshold": {"mode": "static", "percentOfInitialCapital": 0.10}
    }
  ],
  "objectives": [
    {"ruleId": "phase1_profit", "kind": "period_profit_objective", "threshold": {"percent": 0.10}},
    {"ruleId": "phase2_profit", "kind": "period_profit_objective", "threshold": {"percent": 0.05}},
    {"ruleId": "minimum_trading_days", "kind": "minimum_active_periods", "threshold": {"count": 4}}
  ]
}
```

该模板用于证明 schema 能表达静态 drawdown、provider midnight 重置和多阶段目标；它不代表现有 Algo Trader 已具备 MT5/cTrader execution adapter。

## 7. 月度 Monte Carlo 合规模拟

### 7.1 模拟目标

对于每个 `strategy + policy template + account plan + quantity policy`，计算：

- 每月发生任一 firm hard breach 的概率；
- 每月按 rule type 的 breach / session lock 概率；
- 首次触线时间分布；
- 月末达到 profit/minimum-days/consistency objective 的概率；
- 通过 evaluation 的概率和所需交易日分布；
- 首次 payout 的概率、时间和净 payout 分布；
- 内部 buffer 先触发但 firm floor 未触发的概率；
- 交易成本、滑点、断线和退出失败对违规概率的增量；
- 不同仓位、模板和 local guard 的对比。

### 7.2 为什么不能只 shuffle trade PnL

当前通用 Monte Carlo 的 trade bootstrap 可用于收益分布和普通 drawdown，但 prop firm 需要判断：

```text
在一个持仓仍未平仓时，盘中 equity 是否曾经触碰 firm floor？
```

因此最低输入粒度应为：

- 每个交易日的时间序列；
- 订单/成交/持仓变化；
- mark-to-market quote 或至少可重建 intraday MAE 的 bars；
- commission、fee、slippage；
- session boundary 和 EOD balance；
- payout/reset/account lifecycle events。

只有日 PnL 而没有 intraday path 时，不允许输出“MLL breach probability”。应返回 `blocked: missing_intraday_equity_path`，而不是假设 MLL 只在日末计算。

### 7.3 推荐采样方法

默认使用 **按交易日的 moving-block bootstrap**：

1. 从历史 Simulation Runner 输出构造完整 `TradingDayBlock`；
2. block 内保留事件顺序、MAE/MFE、持仓重叠、费用和盘中 equity；
3. 按 3–10 个交易日的 block 重采样，保留盈利/亏损 streak 和波动聚类；
4. 按 VIX/ATR/趋势 regime 分层采样，避免平静期样本淹没高波动尾部；
5. 多 symbol 时以同一 timestamp 的联合 day block 采样，保留相关性；
6. 对 slippage、latency、fill failure、disconnect 叠加独立且可审计的 stress scenario。

不建议默认使用 IID trade shuffle，因为它会破坏：

- 日内多笔交易相关性；
- 连续亏损日；
- 波动 regime；
- session close flatten；
- best-day consistency；
- 多策略共享账户的净敞口。

### 7.4 单路径状态机

每个 Monte Carlo path 必须从干净的 `PropAccountPathState` 开始：

```text
for month in simulated_horizon:
  reset calendar-month counters
  for trading_session in sampled_sessions:
    apply session-open resets and scaling tier effective state
    for event in intraday event stream:
      apply order/fill/slippage/fee
      mark all positions with provider price
      calculate realtime equity
      evaluate rules in strict priority
      if internal liquidation threshold hit:
        simulate cancel/flatten latency and fill cost
      if firm threshold touched:
        record first-passage breach and terminal state
    calculate locked daily PnL
    update best-day/consistency/winning-day counters
    update trailing MLL from EOD balance
    apply session close and holiday calendar
  evaluate monthly local objectives
  evaluate evaluation/payout-cycle objectives independently
```

Topstep 50K Combine MLL 的核心公式示例：

```text
initial_floor = 50,000 - 2,000

floor(d) = min(
  50,000,
  max(floor(d-1), end_of_day_balance(d-1) - 2,000)
)

breach(t) = realtime_equity(t) <= floor(current_session)
```

内部清算线：

```text
internal_liquidation_floor(t)
  = firm_floor
  + configured_liquidation_buffer
  + estimated_market_exit_cost(t)
  + pending_order_risk_reserve(t)
```

### 7.5 与现有 Monte Carlo 的集成

不另建完全独立服务。建议扩展现有 shared MC：

```text
MonteCarloSourceType += "prop_firm_replay"

MonteCarloInputSet +=
  propPolicySnapshot
  tradingDayBlocks
  accountLifecycle
  providerExecutionProfile

MonteCarloAnalysisConfig +=
  horizonMonths
  blockLengthDays
  regimeSampling
  propStress
```

现有 `run_monte_carlo()` 增加 `_run_prop_firm_compliance()` 分支；规则计算调用与 runtime 相同的纯函数 `evaluate_prop_policy_transition()`，禁止在 MC 内复制公式。

### 7.6 输出 contract

```json
{
  "analysisId": "mc_prop_001",
  "policyId": "topstep.combine.50k.2026-07",
  "policyHash": "sha256:...",
  "iterationCount": 10000,
  "horizonMonths": 12,
  "monthlyCompliance": {
    "anyHardBreachProbability": 0.084,
    "sessionLockProbability": 0.173,
    "objectiveMissProbability": 0.291,
    "confidenceInterval95": [0.078, 0.090]
  },
  "byRule": [
    {
      "ruleId": "mll",
      "probability": 0.084,
      "medianFirstPassageTradingDay": 11,
      "contributionUnderStress": {"slippage": 0.012, "disconnect": 0.004}
    }
  ],
  "objectives": {
    "evaluationPassProbability": 0.356,
    "medianTradingDaysToPass": 18,
    "firstPayoutProbabilityWithin60Days": 0.214
  },
  "economics": {
    "medianGrossPnl": 1840,
    "medianFees": 420,
    "medianNetPayout": 0
  },
  "sampleQuality": {
    "status": "usable",
    "tradingDays": 180,
    "completedTrades": 620,
    "highVolatilityDays": 22
  }
}
```

### 7.7 统计质量与验收标准

建议默认：

- 至少 100 个 Monte Carlo iterations 仅用于开发测试；
- 评估报告默认 10,000，允许 2,000–20,000；
- 至少 60 个完整交易日和 200 笔已完成交易才标记 `usable`；
- 尾部结论最好有 120+ 交易日和足够高波动样本；
- 对概率报告 Wilson 或 bootstrap 95% CI；
- 固定 seed、policy hash、input hash、algorithm version，保证可复现；
- 同一策略必须同时报告 observed replay、bootstrap 和 stress 三类结果；
- 当 breach event 少于可辨识下限时，报告上界/不确定性，不写“概率为 0”。

## 8. 配置、模板和安全边界

### 8.1 存储模型

建议新增后端实体：

| 实体 | 关键字段 | 用途 |
|---|---|---|
| `prop_firm_policy_templates` | provider/program/phase/version/effective/source/hash/status | 官方模板注册表 |
| `prop_firm_account_bindings` | local account/provider account/policy/path/DLL/scaling state | 账户绑定，不保存明文 API key |
| `prop_firm_policy_deployments` | policy hash/spec hash/deployment/status | 运行时不可变快照 |
| `prop_firm_account_state` | balance/equity/floor/window counters/as-of | 实时状态投影 |
| `prop_firm_policy_events` | transition/rule/action/before/after/trace id | 审计和重放 |
| `prop_firm_mc_reports` | input/policy/algorithm hashes/report | MC 报告 |

表结构属于本地主程序，应更新 `data/algo_trader.sql`，不要写入废弃的 `mariadb_init.sql`。Cloud Studio 只保存设计态模板引用和安全摘要；普通 UI/API 不传完整 workflow 明文。

### 8.2 API key

- 只存本地 `.env` 或安全 secret store；
- Cloud 不接收、不展示、不代理；
- 日志、audit、adapter metadata 必须脱敏；
- token 仅驻留 adapter 进程内存；
- 支持 key rotation 和立即 revoke；
- Practice 与 funded/live 使用不同 profile 和显式 activation gate。

### 8.3 UI

Studio / 本地主程序 UI 只展示后端安全投影：

- 当前 provider、program、phase、template version；
- firm floor、internal floor、distance、session/month/cycle counters；
- 哪些是 official / local；
- 模板过期和 capability validation；
- MC 违规概率、置信区间和主要贡献规则。

保存、校验、运行 MC 等短操作使用右上角 5 秒 toast。Firm 规则校验失败属于可解释业务失败，使用 warning/info toast；adapter 崩溃、5xx、状态不可重建才使用 error toast。

## 9. 运行时故障策略

项目约定禁止隐式 fallback，因此：

| 故障 | 必须行为 |
|---|---|
| ProjectX market stream stale | 阻断新开仓；已有仓位按明确 emergency policy 处理 |
| user stream 断开 | 阻断新开仓，REST snapshot reconciliation 后才恢复 |
| 无法计算 realtime equity | 阻断新开仓；不得用旧余额假装安全 |
| Risk Service 不可用 | Orders 拒绝 prop account 的新开仓；保留受控 flatten 通道 |
| template 过期 | 禁止新部署；现有 deployment 告警并要求人工复核 |
| scaling tier 未知 | 阻断增加仓位；只允许减仓/平仓 |
| contract mapping 未确认 | 拒绝下单；不得自动映射到本地猜测合约 |
| MC 缺少 intraday path | 报告 blocked，不输出 MLL breach 概率 |
| Cloud 不可用 | 本地已激活 spec 继续执行；Cloud 不能接管下单 |

## 10. 建议实施阶段与验收门槛

本文不实施代码，但建议未来按以下阶段拆分。

### Phase 0：规则与纯函数

- 完成 `prop-policy.v1` schema、模板 registry 和 compiler；
- 实现 Topstep Combine 50K、XFA Standard、XFA Consistency，及 FTMO 2-Step 示例模板；
- 用官方示例验证 MLL、DLL、consistency、payout reset；
- 同一纯 transition evaluator 同时被 runtime 和 simulation 使用。

退出门槛：所有 boundary（等于阈值也算触发）、时区、DST、session/month/cycle reset 测试通过。

### Phase 1：历史回放与 Monte Carlo

- Simulation Runner 产出 TradingDayBlock 和 intraday equity；
- shared MC 增加 prop compliance 分支；
- 提供模板、仓位、buffer 对比；
- 报告 hard breach、session lock、objective miss 和 economics。

退出门槛：固定 seed 可重复；MC 路径与确定性 replay 对同一输入得到相同单路径结果；缺输入时明确 blocked。

### Phase 2：ProjectX 只读 adapter

- 认证、account/contract/order/trade/position snapshots；
- SignalR user/market stream；
- 事件持久化、重连 reconciliation、front-month resolver；
- 对比 TopstepX UI 的 balance、positions、daily PnL 和本地 equity。

退出门槛：连续多个交易日无未解释状态差异；断网/重启后能恢复；无轮询式前端刷新。

### Phase 3：Practice Account 受控下单

- 单账户、MNQ、1 micro；
- bracket、cancel/modify、partial fill、flatten；
- risk gate、session flatten、duplicate guard；
- kill switch 和人工 activation。

退出门槛：重复订单为 0；断线、拒单、部分成交、临近收盘和阈值退出演练通过。

### Phase 4：Funded opt-in

- 仅在 MC 达到人工批准阈值后启用；
- 本地个人设备运行；
- 每次模板升级重新审核；
- 默认禁止多账户 copier 和自动扩大仓位。

## 11. 建议的首版范围

建议首版明确限定：

```text
Provider       = TopstepX / ProjectX
Account        = 1 个 50K Trading Combine 或 Practice 映射账户
Instrument     = MNQ front month
Quantity       = 1 micro
Execution host = 本地个人设备
Market source  = ProjectX
Firm template  = version-pinned
Simulation     = 至少 10,000 paths + intraday MLL
```

首版不做：

- 多 prop firm execution adapters；
- 多 Topstep 账户 copier；
- 自动 payout 请求；
- Cloud 直接下单；
- 自动抓官网并立即覆盖生产规则；
- 无 intraday equity 数据的 MLL 概率估算；
- 对“unfair technology / real market behavior”做虚假的完全自动合规承诺。

## 12. 最终建议

Topstep adapter 值得接入，因为官方 API 与现有 Broker Runner 的插件化边界匹配，MNQ 也是现有系统的主要交易品种。但 adapter 本身不是项目中最难或风险最高的部分；真正决定是否可用的是：

1. 规则是否按 provider、program phase、版本和交易日历精确表达；
2. 账户总净值是否由所有策略/人工交易共同驱动并实时重建；
3. Monte Carlo 是否模拟盘中 first-passage，而不是只看日末/平仓 PnL；
4. buffer、强平和断线策略是否在 firm 阈值之前生效；
5. 规则变化时是否 fail closed，而不是静默沿用过期模板。

推荐正式立项方向为：

```text
PropFirmPolicySpec + versioned templates
+ account-level Prop Risk runtime
+ prop compliance Monte Carlo
+ ProjectX local adapter
```

而不是只开发 `projectx_execution_adapter`。只有前三者先通过确定性 replay 和 Monte Carlo 验证后，adapter 才应进入 funded opt-in。

## 13. 仓库基线参考

- `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_ee_spec.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo/engine.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo/schemas.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/strategy_spec.py`
- `src/risk_service/spec_runtime.py`
- `src/sim_service/schemas.py`
- `src/broker_runner/plugin_loader.py`
- `src/broker_runner/profile_registry.py`
- `src/broker_adapters/ibkr_paper/adapter.py`
- `docs/strategy_studio/spec_v2_risk_ee_design_plan.md`
- `docs/strategy_studio/simulation_runner_design.md`

## 14. 官方资料与核验链接

### Topstep / ProjectX

- [Topstep Trading Combine Parameters](https://help.topstep.com/en/articles/8284197-trading-combine-parameters)
- [Topstep Maximum Loss Limit](https://help.topstep.com/en/articles/8284204-what-is-the-maximum-loss-limit)
- [Topstep Daily Loss Limit](https://help.topstep.com/en/articles/10490293-daily-loss-limit-in-the-trading-combine-and-express-funded-account)
- [Topstep Consistency](https://help.topstep.com/en/articles/8284208-consistency-at-topstep)
- [Topstep Express Funded Account Parameters](https://help.topstep.com/en/articles/8284215-express-funded-account-parameters)
- [Topstep Scaling Plan](https://help.topstep.com/en/articles/8284223-what-is-the-scaling-plan)
- [Topstep Payout Policy](https://help.topstep.com/en/articles/8284233-topstep-payout-policy)
- [Topstep Permitted Products and Trading Hours](https://help.topstep.com/en/articles/8284206-when-and-what-products-can-i-trade)
- [Topstep Prohibited Trading Strategies](https://help.topstep.com/en/articles/10305426-prohibited-trading-strategies-at-topstep)
- [TopstepX API Access](https://help.topstep.com/en/articles/11187768-topstepx-api-access)
- [ProjectX Authentication](https://gateway.docs.projectx.com/docs/getting-started/authenticate/authenticate-api-key/)
- [ProjectX Connection URLs](https://gateway.docs.projectx.com/docs/getting-started/connection-urls/)
- [ProjectX Place Order](https://gateway.docs.projectx.com/docs/api-reference/order/order-place/)
- [ProjectX Real-time Data](https://gateway.docs.projectx.com/docs/realtime/)
- [ProjectX Search Trades](https://gateway.docs.projectx.com/docs/api-reference/trade/trade-search/)

### FTMO（用于多 firm schema 验证）

- [FTMO Trading Objectives](https://ftmo.com/en/trading-objectives/)
- [FTMO Algorithmic Trading / EA Policy](https://ftmo.com/en/faq/which-instruments-can-i-trade-and-what-strategies-am-i-allowed-to-use/)
- [FTMO Supported Platforms](https://ftmo.com/en/faq/which-platforms-can-i-use-for-trading/)
