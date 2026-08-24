# Topstep Adapter 与多 Prop Firm 模板、回测、仿真设计方案

> 状态：实施中；Phase 0–2 已完成并通过阶段验收；Phase 3–4 已完成代码与离线验收，等待真实 Topstep 账户运行验收
> 评估日期：2026-07-21
> 最近实施更新：2026-07-22
> 适用范围：Cloud Strategy Studio、本地 Risk / Exit Engine / Orders / Broker Runner / Simulation
> 规则基线：以文末官方资料为准；本文不是收益承诺或法律、税务建议

## 0. 实施进度与验证记录

| 阶段 | 状态 | 已实现范围 | 阶段验证 |
|---|---|---|---|
| Phase 0 | ✅ 完成 | 通用 Spec/Task/Fee 模板协议；Topstep 50K Risk/EE/Task/Fee；default 与 Alpaca task/fee；通用 Risk evaluator、账户路径 evaluator 与 shared Fee Engine | shared 模板/规则测试通过；同一 2 MNQ round-turn 在 Backtest、Simulation、ProjectX dry-run 均为 `$2.44`；未知 fee/product 明确拒绝 |
| Phase 1 | ✅ 完成 | Backtest/Simulation task template 原子 materialize；Risk replay；Prop Firm 定向结论；10,000-path 合规 MC；月度目标成功率优化；Studio UI 模板与报告展示 | Topstep MLL/DLL/consistency、CT session、DST、固定 seed、stress 分布测试通过；Cloud 后端相关测试通过；Studio 前端 lint、TypeScript 与生产构建通过 |
| Phase 2 | ✅ 完成 | `projectx_topstep` profile；独立 adapter identity；MNQ-only 本地订单/成交/账户；Topstep shared fee；实时 MLL/liquidation buffer、收盘保护；UTC 原子快照、恢复/reset；dry-run 报告和安全模式投影 | Broker Runner/API/profile/dry-run 测试 `47 passed`；跨运行器 fee 验收 `7 passed`；确认 dry-run provider Order/Account 调用次数为 0；主前端与 Studio 前端 check 均通过 |
| Phase 3 | 🟡 代码与离线验收完成，外部验收待执行 | ProjectX JWT/token renewal、REST account/order/position/trade snapshot、user/market SignalR、strict active MNQ resolver、重连前 reconciliation、只读报告、loopback-only 多日 soak/evidence 工具、可执行配置与验收 runbook | 纳入 ProjectX/Broker Runner/控制面完整回归 `136 passed`；其中 read-only soak 工具 `8 passed`（含本机 HTTP 端到端证据验证）；配置手册逐项对照当前 env parser、watchdog/控制面入口和官方 ProjectX URL；所有 order mutation 均返回 `read_only_mode` 且未调用 mutation API；仍需使用真实账户完成连续多交易日无未解释差异验收 |
| Phase 4 | 🟡 代码与离线验收完成，外部验收待执行 | provider_api 单账户/1 MNQ；bracket/cancel/modify/partial fill/flatten；exact manual arm、kill switch、MLL/收盘保护；dry-run/read-only UI mode switch；Redis/CAS/gate/restart/rollback/recovery；独立 provider mode opt-in operation；只读 preflight/显式真实限价 canary evidence 工具 | ProjectX、控制面与验收工具组合回归 `136 passed`；provider canary 独立 `6 passed`，覆盖默认零 mutation、精确 scope、远离盘口/时段/新鲜 quote、固定 mutation 顺序、脱敏证据和任意本地异常后的 kill switch；真实 provider mutation 尚未执行 |

三种运行边界已经固化：`dry_run` 不构造或调用 provider Order/Position/Account client；`read_only` 只读取 provider 并以稳定 `read_only_mode` 拒绝 mutation；`provider_api` 必须显式配置、经独立模式激活 operation、以 disarmed + kill switch 状态启动，并再次人工 exact-scope arm。本地状态损坏、身份不匹配、配置缺失或 provider 失败均不得降级到其他模式。

### 0.1 2026-07-22 验证快照

- 本地主程序相关后端与两套 ProjectX 验收工具组合回归：`136 passed`，覆盖模板/费用、Prop evaluator、ProjectX 三模式、profile、Broker Runner、mode control plane、gate/store、read-only soak 和 provider canary evidence；包括执行模式暂存后出现业务冲突时仍必须恢复上一模式的回归用例。
- ProjectX read-only 真实环境验收器：`8 passed`，覆盖 profile/mode/connection/MNQ/reconciliation/mutation-zero 失败闭合、初始快照新鲜度、重启代际与加盐指纹证据；本机随机端口 HTTP 端到端运行可生成 `evidence.jsonl` 和原子 `summary.json`，原始账户与合约标识不会进入证据。
- ProjectX provider canary 验收器：`6 passed`，覆盖只读 preflight 不调用 POST、scope file 权限与 exact confirmation、盘口/时段/quote 边界、arm/order/modify/cancel/kill-switch 固定序列、最终空仓无挂单、脱敏证据，以及非 provider 本地异常仍执行 kill-switch cleanup。
- ProjectX read-only 配置手册复核：`56 passed`，覆盖当前 profile env parser、registry、read-only adapter 与 soak；手册引用的 21 个 `BROKER_RUNNER_*` 字段均存在于当前 service env 模板/parser，健康、profile validate、report、market snapshot endpoint 与可执行 soak 脚本均已静态核对。REST/RTC/认证地址另与 2026-07-22 ProjectX/Topstep 官方文档核对。
- Cloud Strategy Studio 与 Shared SDK 的本需求定向回归：`258 passed`；另行隔离复核模板默认值、EE registry 与 account-risk intent 的 `3 passed`。
- 主前端：broker-runtime 专项测试通过，`./scripts/run/frontend.sh check`（lint + TypeScript + production build）通过。
- Cloud Studio 前端：`./scripts/run/frontend_studio.sh check`（lint + TypeScript + production build）通过。
- 扩大执行 Cloud Workflow 组合套件最终为 `346 passed / 27 failed`。本需求引入的 EE registry/runtime 缺口和模板断言已修复且定向套件全绿；其余失败集中在既有 Workflow fixture、历史缓存及 timeframe 行为，不作为 Phase 0–4 通过证据，也没有被静默忽略。
- 当前 `.env` 与 `config/broker_runner_service.env` 未发现 ProjectX credential 配置，因此没有执行真实 Topstep 登录、连续多日对账或 provider mutation；这两项外部验收保持未完成。

## 1. 结论

TopstepX / ProjectX adapter 技术可行性为 **高**。现有 Broker Runner 的 adapter plugin、manifest、capability、profile allowlist，以及 Risk/EE、Backtest、Simulation 和 Monte Carlo 基础都可以复用。

本方案的关键不是新增一套 `PropFirmSpec`，而是建立版本化模板系统：

```text
Prop Firm Template Bundle
  ├─ materialize → 通用 risk.v2
  ├─ materialize → 通用 ee.v2
  ├─ defaults    → Backtest / Simulation 创建任务
  ├─ defaults    → 通用 fee profile
  ├─ constraints → adapter / asset class / symbols
  └─ report      → firm 通过结论与 MC 概率
```

必须遵守以下原则：

1. Risk / EE 编辑弹窗可以显示 Topstep、FTMO 等模板，但模板应用后只产生通用 Risk / EE 设置项，禁止新增 `topstepMll`、`ftmoDailyLoss` 等专用字段。
2. 同一 firm 可以有多个版本、项目、账户规模和阶段模板。首个模板为 Topstep 50K Trading Combine。
3. Backtest / Simulation 增加统一任务模板；当前页面默认值固化为 `default` 模板。
4. Prop Firm 任务模板必须同时设置初始账户、Risk/EE、交易品种限制、费用、滑点、MC 和报告目标。
5. 报告必须回答：历史任务是否满足要求、未满足哪些规则、通过成功率、不同 MC 结果概率，以及如何提高每月目标成功率。
6. Prop adapter 增加通用 dry-run 开关。dry-run 在本地自行模拟订单、账户、成交和费用，不调用 Prop Firm Order API 或 Account API。
7. 费用模型按模板切换：Topstep 使用 Topstep 费用；Alpaca 使用 Alpaca 费用；不得隐式沿用 IBKR 默认值。

建议实施顺序：

```text
通用模板/费用协议
  → Topstep 50K Risk/EE/Task/Fee 模板
  → Prop 报告与 Monte Carlo
  → ProjectX adapter 本地 dry-run
  → ProjectX read-only 对账
  → Practice/Combine 受控实盘 API
```

## 2. 当前实现基线与缺口

### 2.1 可复用能力

- `risk.v2` / `ee.v2` 已存在，Studio 已有 Risk / EE 模板弹窗和后端模板 API。
- Risk 已支持 `market_close_protection`、订单/仓位/account scopes、统一 arbitration 和 decision trace。
- Backtest 已有 `StudioBacktestExecutionConfig`，包含 `initialCash`、`defaultQuantity`、`commissionModel`、slippage/fill model。
- Simulation 已有 template/stages、execution、parameter sweep、post-run MC。
- shared Monte Carlo 已能进行 trade bootstrap、drawdown、risk of ruin 和 execution stress。
- Broker Runner 已有 `sim`、`ibkr_paper`、`alpaca_paper` profile 结构，可以增加 `projectx_topstep`。

### 2.2 初始缺口（Phase 0–4 已按下列项目实施）

1. Simulation 的当前默认 `commissionModel` 是 `IBKR_DEFAULT`；Backtest UI 也只提供 IBKR/none。
2. Backtest request 当前没有通用 task `templateId`；且 `risk.enabled=true` 会被拒绝，无法执行 Prop Firm 账户规则回放。
3. Simulation template 当前主要选择执行阶段，不会原子地设置 Risk/EE、fee、symbols 和 report profile。
4. commission runner 只实际识别 `none`、`fixed:*` 和 IBKR；未知模型返回 0，存在严重低估费用风险。
5. 当前 MC 不按 firm session、trailing floor、consistency、payout cycle 或月度目标计算 first-passage 概率。
6. adapter profile settings 初始没有通用 `executionMode=dry_run` 和通用 instrument policy。
7. Alpaca adapter profile 已存在，但缺少与任务创建、费用和品种限制绑定的 Alpaca task template。

这些缺口都必须显式修复；不能把未知 fee model 当成 0，也不能把 Prop Firm task 回退到 IBKR/default。

## 3. Topstep 当前规则基线

### 3.1 50K Trading Combine

截至评估日期，Topstep 官方规则包括：

- 初始名义 balance：50,000 美元；
- Maximum Loss Limit 金额：2,000 美元；
- 初始 MLL floor：48,000 美元；
- MLL 根据**日终 balance**上移，永不下移，最高锁定在 50,000；
- 盘中用包含未实现 PnL 的实时 equity 监控，触碰或跌破 floor 即触发；
- profit target：3,000 美元；
- best trading day / total profit 必须不高于 50%，否则所需总利润上升；
- 最大仓位：5 mini equivalent；标准 micro:mini 为 10:1；
- 交易日：`17:00 CT → 次日 15:10 CT`；必须在 15:10 CT 前平仓；
- 50K 的可选 DLL：1,000 美元；触发 DLL 是当日锁定，不是永久账户失败。

重要修正：MLL 不是按盘中最高未实现盈利实时抬升；它以日终 balance 更新 floor，但盘中 breach 仍按实时 equity 判断。

### 3.2 规则语义不能混用

| classification | 例子 | 处理 | 报告指标 |
|---|---|---|---|
| `hard_breach` | MLL、FTMO Maximum Loss | 提前强平并 halt；触线记录 breach | `P(hard breach)` |
| `compliance_breach` | 超仓、禁用产品、时段违规 | 阻断/纠正并留待 provider review | `P(compliance breach)` |
| `session_lock` | Topstep DLL | 当日撤单、平仓、禁止新开仓 | `P(session lock)` |
| `objective` | profit target、consistency、最少交易日 | 只跟踪达成，不强制制造交易 | `P(objective met)` |
| `local_guard` | 用户自定月最大亏损/盈利、月最小盈利 | Algo Trader 内部保护 | `P(local guard hit)` |
| `advisory` | 难以自动判定的 prohibited behavior | 告警和人工复核 | exposure / review count |

Topstep 当前没有通用的“月最大盈利”或“月最小盈利”官方硬规则。系统仍要支持这些通用设置，但默认必须标为 disabled local rule，只有用户明确设置后才生效。

### 3.3 时间窗口

必须分别维护：

- `trading_session`：firm 定义的交易日；
- `calendar_month`：模板时区的自然月；
- `evaluation_phase`：挑战阶段；
- `payout_cycle`：激活或上次 payout 后的新窗口。

交易事件和状态持久化使用 UTC；Topstep session 计算使用 `America/Chicago`。

## 4. 通用 Risk / EE 模板设计

### 4.1 模板不是新的运行时 Spec

Risk / EE 编辑弹窗按如下层级展示：

```text
Risk templates
├─ General
│  ├─ Minimal Guardrails
│  └─ Position Loss Controls
└─ Prop Firm
   ├─ Topstep 50K Combine — 2026.07.21
   ├─ Topstep 50K XFA Standard — <future version>
   └─ Topstep 50K XFA Consistency — <future version>

EE templates
├─ General
└─ Prop Firm
   └─ Topstep 50K Execution Protection — 2026.07.21
```

选择 Topstep 模板时，后端返回完整 `risk.v2` / `ee.v2`；前端像现有模板一样填入编辑器。运行时不读取 firm 名称来决定语义。

### 4.2 通用模板引用

建议所有模板共用 provenance：

```json
{
  "templateId": "risk_template.topstep_50k_combine",
  "templateVersion": "2026.07.21",
  "templateHash": "sha256:..."
}
```

它不是 Prop Firm 专用设置。模板应用后保存 materialized spec；已保存的 workflow、任务和 deployment 固定使用该 hash，不因默认模板升级而自动变化。

在现有 schema 未增加通用 `templateRef` 字段前，可暂存于 `target.templateRef`；正式实现建议给 Risk/EE 增加所有模板通用的 `templateRef`。

### 4.3 通用 rule type

继续使用当前 `ruleId/type/enabled/params`：

```json
{
  "ruleId": "account.equity_floor",
  "type": "equity_floor",
  "enabled": true,
  "params": {
    "classification": "hard_breach",
    "metric": "realtime_equity_after_fees",
    "operator": "lte",
    "window": "account_lifetime",
    "thresholdMode": "trailing_eod_balance",
    "amount": 2000,
    "upperLock": 50000,
    "warningBufferAmount": 300,
    "liquidationBufferAmount": 150,
    "includeEstimatedExitCost": true
  }
}
```

需要补充或扩展的通用类型：

```text
equity_floor
period_loss_limit
period_profit_cap
period_profit_objective
best_period_ratio
minimum_active_periods
position_limit
market_close_protection（已有，扩展 session calendar）
event_exposure_limit
payout_cycle_gate
```

禁止使用：

```text
topstep_mll
topstep_consistency
topstep_position_limit
ftmo_daily_loss
```

Firm 差异完全由通用参数表达。

### 4.4 Topstep 50K materialized Risk template

```json
{
  "schemaVersion": "risk.v2",
  "riskSpecId": "risk.topstep_50k_combine.2026_07_21",
  "enabled": true,
  "mode": "strategy_first",
  "scope": "strategy",
  "target": {
    "symbols": ["MNQ"],
    "assetClass": "FUT",
    "templateRef": {
      "templateId": "risk_template.topstep_50k_combine",
      "templateVersion": "2026.07.21"
    }
  },
  "rules": {
    "preEntry": [
      {
        "ruleId": "session.market_close",
        "type": "market_close_protection",
        "enabled": true,
        "params": {
          "timezone": "America/Chicago",
          "marketCloseTime": "15:10",
          "marketReopenTime": "17:00",
          "noEntryBeforeCloseMinutes": 5,
          "forceCloseBeforeCloseMinutes": 2,
          "forceClosePosition": true
        }
      }
    ],
    "order": [
      {
        "ruleId": "account.max_position",
        "type": "position_limit",
        "enabled": true,
        "params": {
          "classification": "compliance_breach",
          "maxMiniEquivalent": 5,
          "microToMiniRatio": 10
        }
      }
    ],
    "position": [],
    "account": [
      {
        "ruleId": "account.maximum_loss_limit",
        "type": "equity_floor",
        "enabled": true,
        "params": {
          "classification": "hard_breach",
          "metric": "realtime_equity_after_fees",
          "thresholdMode": "trailing_eod_balance",
          "initialBalance": 50000,
          "amount": 2000,
          "upperLock": 50000,
          "operator": "lte",
          "warningBufferAmount": 300,
          "liquidationBufferAmount": 150,
          "includeEstimatedExitCost": true
        }
      },
      {
        "ruleId": "objective.profit_target",
        "type": "period_profit_objective",
        "enabled": true,
        "params": {
          "classification": "objective",
          "window": "evaluation_phase",
          "amount": 3000
        }
      },
      {
        "ruleId": "objective.best_day_ratio",
        "type": "best_period_ratio",
        "enabled": true,
        "params": {
          "classification": "objective",
          "numeratorPeriod": "trading_session",
          "denominator": "total_net_profit",
          "maxRatio": 0.5
        }
      },
      {
        "ruleId": "optional.daily_loss_limit",
        "type": "period_loss_limit",
        "enabled": false,
        "params": {
          "classification": "session_lock",
          "window": "trading_session",
          "amount": 1000,
          "action": "flatten_and_lock_session"
        }
      },
      {
        "ruleId": "local.monthly_min_profit",
        "type": "period_profit_objective",
        "enabled": false,
        "params": {"classification": "local_guard", "window": "calendar_month"}
      },
      {
        "ruleId": "local.monthly_max_loss",
        "type": "period_loss_limit",
        "enabled": false,
        "params": {"classification": "local_guard", "window": "calendar_month"}
      },
      {
        "ruleId": "local.monthly_max_profit",
        "type": "period_profit_cap",
        "enabled": false,
        "params": {"classification": "local_guard", "window": "calendar_month"}
      }
    ]
  },
  "arbitration": {"decisionPolicy": "most_restrictive", "blockOnCritical": true},
  "telemetry": {"emitDecisionTrace": true, "emitRuleBreakdown": true}
}
```

该首版模板把 target 限定为 MNQ，符合当前产品目标。未来要开放更多 Topstep 产品，必须发布新版本或由管理员显式修改通用 `target.symbols`，adapter 不得自动放宽。

### 4.5 Topstep 50K materialized EE template

Topstep 官方规则主要属于账户 Risk。任务模板默认强制应用 Topstep Risk，但保持工作流自己的 EE；只有用户显式选择模板 EE 时，才使用下述可独立执行的完整 EE。`2026.07.21` 模板使用通用 `hardStop=10 points`、`takeProfit=2R` 作为可编辑基线，并增加通用账户风险 emergency exit。前两项不是 Topstep 官方阈值；账户级 MLL、仓位和收盘限制仍只由 Risk Spec 定义。

```json
{
  "schemaVersion": "ee.v2",
  "eeSpecId": "ee.topstep_50k_combine.2026_07_21",
  "enabled": true,
  "mode": "strategy_first",
  "strategyEESpec": {
    "templateId": "ee_template.topstep_50k_combine.2026_07_21",
    "scope": "strategy_position",
    "target": {"symbols": ["MNQ"], "positionScope": "strategy_symbol_position"},
    "runtime": {
      "evaluationFrequency": "on_price_update",
      "timeframe": "1m",
      "priceSource": "last",
      "allowIntrabarRiskExit": true,
      "allowIntrabarProfitUpdate": false
    },
    "layers": {
      "risk": [
        {
          "ruleId": "rule-1",
          "layer": "risk",
          "type": "hardStop",
          "enabled": true,
          "params": {
            "mode": "fixed_points",
            "value": 10,
            "unit": "points",
            "orderType": "stop_market",
            "triggerMode": "realtime_price"
          }
        }
      ],
      "profit": [
        {
          "ruleId": "rule-2",
          "layer": "profit",
          "type": "takeProfit",
          "enabled": true,
          "params": {
            "mode": "risk_reward",
            "rr": 2,
            "action": "exit_position",
            "orderType": "limit",
            "triggerMode": "realtime_price"
          }
        }
      ],
      "state": [
        {
          "ruleId": "rule-3",
          "layer": "state",
          "type": "emergencyExit",
          "enabled": true,
          "params": {
            "trigger": "account_risk_exit_intent",
            "action": "exit_position",
            "reduceOnly": true
          }
        }
      ]
    },
    "arbitration": {"decisionPolicy": "highest_priority", "riskOverridesProfit": true}
  }
}
```

模板 EE 仅供显式 opt-in。用户应基于策略回测修改 hard stop / take profit，不能把模板基线误认为 Topstep 官方参数。所有三条规则仍是通用 EE rule，运行时不读取 provider 名称。

### 4.6 模板版本与校验

每个模板包含：

- `effectiveFrom/effectiveTo`；
- `verifiedAt/reviewDueAt`；
- 官方 `sourceRefs`；
- `templateHash` 和发布者；
- 变更 diff 和 migration policy。

模板升级创建新版本，不能覆盖旧版本。保存或创建任务前校验：

- materialized Risk / EE 能通过现有 schema；
- runtime、Backtest、Simulation、MC 均支持所有 rule type；
- 用户不能放宽 official hard rule；
- fee profile、instrument policy、report profile 均存在且版本固定；
- 缺少关键字段时拒绝，不回退到 default/IBKR。

## 5. Backtest / Simulation 任务模板

### 5.1 统一 TaskTemplate

Backtest 和 Simulation 共用模板注册表，不应分别硬编码默认值：

```json
{
  "templateId": "run_template.topstep_50k_combine",
  "templateVersion": "2026.07.21",
  "appliesTo": ["backtest", "simulation"],
  "riskTemplateRef": {},
  "eeTemplateRef": {},
  "executionDefaults": {},
  "feeProfileRef": {},
  "instrumentPolicy": {},
  "monteCarloDefaults": {},
  "reportProfileRef": {},
  "optimizationDefaults": {}
}
```

任务创建时将所有 defaults materialize 到 request 和 immutable snapshot。报告必须显示 template id/version/hash、fee profile 和用户覆盖项。

### 5.2 `default` 模板

现有页面默认值应保存为显式模板，而不是散落在 Pydantic 和 React：

```json
{
  "templateId": "run_template.default",
  "templateVersion": "1",
  "defaultsByRunType": {
    "backtest": {
      "execution": {
        "initialCash": 100000,
        "defaultQuantity": 1,
        "commissionModel": "IBKR_DEFAULT",
        "fillModel": "next_bar_open",
        "flattenAtEnd": true
      },
      "monteCarlo": {
        "enabled": true,
        "profile": "deployment_readiness",
        "iterationCount": 2000
      }
    },
    "simulation": {
      "execution": {
        "initialCash": 100000,
        "defaultQuantity": 1,
        "commissionModel": "IBKR_DEFAULT",
        "fillModel": "next_bar_open",
        "slippageTicks": [0, 1, 2]
      },
      "monteCarloStress": {
        "enabled": true,
        "profile": "execution_readiness",
        "iterationCount": 1000
      }
    }
  },
  "reportProfileRef": {"profileId": "report_profile.default.v1"}
}
```

现有 Backtest schema 的默认 `commissionModel=none`、前端默认 `IBKR_DEFAULT`、Simulation schema 默认 `IBKR_DEFAULT` 存在漂移；实现时必须由后端 template response 单点提供默认值。

### 5.3 Topstep 50K task template

```json
{
  "templateId": "run_template.topstep_50k_combine",
  "templateVersion": "2026.07.21",
  "appliesTo": ["backtest", "simulation"],
  "riskTemplateRef": {
    "templateId": "risk_template.topstep_50k_combine",
    "templateVersion": "2026.07.21"
  },
  "eeTemplateRef": {
    "templateId": "ee_template.topstep_50k_combine",
    "templateVersion": "2026.07.21"
  },
  "executionDefaults": {
    "initialCash": 50000,
    "defaultQuantity": 1,
    "currency": "USD",
    "feeProfileId": "fee_profile.topstepx.2026_07_20",
    "fillModel": "next_bar_open",
    "slippageTicks": [0, 1, 2, 4],
    "flattenAtEnd": true
  },
  "instrumentPolicy": {
    "assetClasses": ["FUT"],
    "allowedRoots": ["MNQ"],
    "activeContractsOnly": true,
    "allowOptions": false,
    "allowStocks": false
  },
  "monteCarloDefaults": {
    "enabled": true,
    "profile": "prop_firm_compliance",
    "iterationCount": 10000,
    "horizonMonths": 12,
    "methods": ["observed_replay", "day_block_bootstrap", "execution_stress"]
  },
  "reportProfileRef": {"profileId": "report_profile.prop_firm_evaluation.v1"},
  "optimizationDefaults": {
    "objective": "maximize_prop_monthly_target_success_probability"
  }
}
```

选择模板时的覆盖顺序：

```text
backend task template defaults
  < workflow current Risk/EE（仅用户选择 use-current 时）
  < 用户在任务弹窗中的显式覆盖
```

若用户选择 Prop Firm 模板，不能继续保留之前 IBKR fee 或不兼容 symbols；切换模板必须原子替换所有由旧模板管理的字段，并在提交前展示 diff。

### 5.4 Backtest 的特殊改造

当前 Backtest 强制 `risk.enabled=false`，只回放 EE。Prop Firm 模板需要新增标准模式，例如：

```text
risk.mode = disabled | strategy_spec | task_template
```

当 `task_template` 为 Topstep 时：

- Risk 使用模板 materialized `risk.v2`；
- 账户状态从 50,000 开始；
- intraday bar mark-to-market 用于 MLL first-passage；
- report 记录被 block、flatten、breach 和 objective 状态；
- 不允许仅在日末用 closed PnL 判断 MLL。

### 5.5 Simulation 的特殊改造

现有 Simulation template 主要决定 stages。建议拆分两个概念：

- `analysisTemplateIds`：deployment readiness / signal diagnostics / execution readiness；
- `taskTemplateId`：default / Topstep 50K / Alpaca paper 等运行环境默认值。

这样 Topstep task 可以继续选择多个分析阶段，但不会把 firm 模板和 stage 模板混为一谈。

## 6. 通用费用模型与默认费用模板

### 6.1 FeeProfile schema

费用必须是通用 execution 模型，不新增 `topstepFee` 或 `alpacaFee` 字段：

```json
{
  "feeProfileId": "fee_profile.topstepx.2026_07_20",
  "version": "2026.07.20",
  "currency": "USD",
  "effectiveFrom": "2026-07-20T00:00:00Z",
  "components": [
    {
      "type": "product_round_turn",
      "chargeTiming": "per_side_fill",
      "productRates": {"MNQ": 1.22}
    }
  ],
  "rounding": {"mode": "currency_minor_unit", "per": "fill_or_provider_rule"},
  "sourceRefs": [],
  "unknownProductPolicy": "reject_task"
}
```

通用 component types 至少支持：

```text
fixed_per_order
per_contract_per_side
product_round_turn
per_share
notional_rate
sell_only_per_share
sell_only_notional_rate
minimum_per_order
maximum_per_order
monthly_fixed_cost（只进入 economics，不进入单笔 fill）
profit_split（只进入 payout economics）
```

净 PnL、MLL、daily/monthly target 和 MC 必须使用同一 Fee Engine。未知 profile 或未知 product 必须拒绝任务，禁止返回 0。

### 6.2 Topstep fee profile

TopstepX 官方 2026-07-21 页面列出的 MNQ round-turn 总成本是 **$1.22/contract**，包含交易所费、NFA regulatory fee 和 commission。模板应存整张经审核产品费率表；首版 MNQ 模板至少包含：

当前 runner 的 `IBKR_DEFAULT` 对 micro futures 使用 `$0.62/side`，即 MNQ `$1.24 round-turn`。虽然只差 `$0.02`，仍不得复用：费用来源、版本、生效范围和其他产品费率都不同，而且高换手任务会累计放大误差。

```json
{
  "feeProfileId": "fee_profile.topstepx.2026_07_20",
  "components": [
    {
      "type": "product_round_turn",
      "productRates": {"MNQ": 1.22},
      "application": "quantity_times_rate",
      "allocateToSides": "half_each_side"
    }
  ],
  "economics": {
    "apiSubscriptionMonthly": 14.50,
    "includeSubscriptionInTradingPnl": false,
    "includeSubscriptionInNetEconomics": true
  }
}
```

说明：

- `$1.22` 用于 fill/trade PnL；
- API 月费、challenge 月费、activation/reset 等不进入账户盘中 equity，但进入最终净经济收益；
- LFA 的 professional market data 等费用应使用另一个 phase-specific fee profile；
- Topstep 更新费率时发布新 profile version，不覆盖旧报告。

### 6.3 Alpaca paper task / fee template

补充首版 Alpaca 模板：

```json
{
  "templateId": "run_template.alpaca_us_equity_paper",
  "templateVersion": "2026.06",
  "adapterProfileId": "alpaca_paper",
  "executionDefaults": {
    "initialCash": 100000,
    "defaultQuantity": 1,
    "currency": "USD",
    "feeProfileId": "fee_profile.alpaca_us_equity_paper.2026_06",
    "fillModel": "next_bar_open",
    "slippageTicks": [0, 1, 2]
  },
  "instrumentPolicy": {
    "assetClasses": ["STK"],
    "allowedSymbolsSource": "cloud_run_constraints_intersection",
    "allowFutures": false,
    "allowOptions": false
  },
  "reportProfileRef": {"profileId": "report_profile.default.v1"}
}
```

Alpaca paper fee profile用于模拟美国股票的直接 Alpaca retail/paper 场景：

```json
{
  "feeProfileId": "fee_profile.alpaca_us_equity_paper.2026_06",
  "components": [
    {"type": "fixed_per_order", "amount": 0, "label": "base commission"},
    {
      "type": "sell_only_notional_rate",
      "rate": 0.00002060,
      "label": "SEC fee",
      "roundUpToCurrencyMinorUnit": true
    },
    {
      "type": "sell_only_per_share",
      "rate": 0.000195,
      "maxPerTrade": 9.79,
      "label": "FINRA TAF",
      "roundUpToCurrencyMinorUnit": true
    }
  ],
  "unknownAssetPolicy": "reject_task"
}
```

Alpaca 官方 fee schedule 可因账户协议、合作方或监管费率变化而不同，因此模板必须标明适用范围并版本化；真实 adapter 账户若配置了不同 commission schedule，必须选择对应 fee profile，不能强制套用零 base commission。

### 6.4 UI 和 runner

任务 UI 不再提供仅有 `IBKR Default / None` 的硬编码 select，而是调用后端 fee profile registry：

```text
IBKR Default
TopstepX — effective 2026-07-20
Alpaca US Equity Paper — effective 2026-06-01
None（仅 research，Prop Firm 模板禁用）
```

Backtest Runner、Simulation Runner、local dry-run broker 必须调用同一个 shared `calculate_fees(profile, fill)`。删除“未知 model → 0”语义。

## 7. Prop Firm 报告与 Monte Carlo

### 7.1 报告必须给出针对性结论

Deterministic Backtest / Simulation 报告新增：

```json
{
  "propFirmEvaluation": {
    "templateId": "run_template.topstep_50k_combine",
    "templateVersion": "2026.07.21",
    "status": "passed | failed | incomplete | blocked",
    "requirements": [
      {"ruleId": "account.maximum_loss_limit", "status": "met", "observed": 487.5, "limit": 2000},
      {"ruleId": "objective.profit_target", "status": "met", "observed": 3240, "target": 3000},
      {"ruleId": "objective.best_day_ratio", "status": "failed", "observed": 0.54, "limit": 0.50}
    ],
    "fees": {
      "feeProfileId": "fee_profile.topstepx.2026_07_20",
      "grossPnl": 3710,
      "transactionFees": 470,
      "netPnl": 3240
    }
  }
}
```

结论必须区分：

- `failed`：发生 hard/compliance breach；
- `incomplete`：没有 breach，但 profit/minimum-day/consistency objective 未完成；
- `passed`：在模拟窗口内满足全部 pass requirements；
- `blocked`：缺少 intraday equity、fee profile、完整 bars 或规则输入，无法判断。

禁止把“总 PnL 为正”写成“满足 Topstep 要求”。

### 7.2 Monte Carlo 模拟目标

对每个 `strategy + task template + fee profile + quantity policy` 输出：

- 每月任一 hard breach 概率；
- 每月 compliance breach / DLL lock 概率；
- 每月完成用户 monthly min profit 的概率；
- 每月不超过 monthly max loss/profit 的概率；
- evaluation pass probability；
- consistency met / miss 概率；
- profit target reached / not reached 概率；
- 首次 payout 概率和时间分布；
- fees/slippage/disconnect 导致结果变化的条件概率；
- 失败原因互斥分组和多规则同时触发概率。

### 7.3 必须使用盘中路径

只 shuffle closed trade PnL 无法回答盘中 equity 是否触碰 MLL。最低输入包括：

- 交易日内的 bar/quote 时间序列；
- 订单、成交、持仓变化；
- 未实现 PnL / MAE 路径；
- fee/slippage/fill failure；
- session boundary、EOD balance；
- payout/reset/account lifecycle。

缺少 intraday path 时返回：

```text
blocked: missing_intraday_equity_path
```

不得用日末 PnL 近似后仍输出 MLL breach probability。

### 7.4 采样方法

默认采用按交易日 moving-block bootstrap：

1. 从 Simulation Runner 生成完整 `TradingDayBlock`；
2. block 内保留事件顺序、MAE/MFE、费用和盘中 equity；
3. 以 3–10 个交易日 block 重采样，保留 streak 和波动聚类；
4. 按 ATR/VIX/regime 分层；
5. 多 symbol/strategy 共享账户时联合采样；
6. 叠加 slippage、latency、fill failure、disconnect stress。

### 7.5 单路径规则状态机

```text
for month in simulated_horizon:
  reset calendar-month counters
  for trading_session in sampled_sessions:
    apply session-open reset
    for event in intraday stream:
      apply fill/slippage/fee
      mark all positions
      calculate realtime equity
      evaluate generic Risk rules
      if internal liquidation threshold hit:
        simulate cancel/flatten latency and exit fee
      if firm threshold touched:
        record first-passage breach
    lock daily net PnL
    update best-day/trading-day counters
    update trailing floor from EOD balance
  evaluate monthly objectives
  evaluate evaluation/payout-cycle objectives
```

Topstep 50K MLL：

```text
floor(d) = min(
  50,000,
  max(floor(d-1), end_of_day_balance(d-1) - 2,000)
)

breach(t) = realtime_equity_after_fees(t) <= floor(current_session)
```

### 7.6 MC 输出示例

```json
{
  "analysisId": "mc_prop_001",
  "taskTemplateId": "run_template.topstep_50k_combine",
  "iterationCount": 10000,
  "horizonMonths": 12,
  "monthlyOutcomes": {
    "targetSuccessProbability": 0.41,
    "hardBreachProbability": 0.084,
    "sessionLockProbability": 0.173,
    "profitTargetNotReachedProbability": 0.291,
    "consistencyMissProbability": 0.118,
    "monthlyLocalTargetMissProbability": 0.36,
    "confidenceInterval95": [0.398, 0.422]
  },
  "evaluation": {
    "passProbability": 0.356,
    "medianTradingDaysToPass": 18,
    "p90TradingDaysToPass": 37
  },
  "stressComparison": [
    {"scenario": "baseline", "passProbability": 0.356},
    {"scenario": "slippage_p95", "passProbability": 0.311},
    {"scenario": "disconnect_and_exit_delay", "passProbability": 0.284}
  ],
  "economics": {
    "medianGrossPnl": 1840,
    "medianTransactionFees": 420,
    "medianProgramCosts": 95,
    "medianNetPayout": 0
  }
}
```

### 7.7 优化方向

新增 optimization objective：

```text
maximize_prop_monthly_target_success_probability
```

候选方案比较的第一目标为：

```text
maximize P(monthly target success)
subject to
  P(hard breach) <= configured maximum
  P(compliance breach) <= configured maximum
  expected net economics > configured minimum
```

报告建议必须来自已运行 candidate 的对比，不能凭空声称某参数会提高成功率。建议可覆盖：

- 降低 quantity；
- 收紧日内亏损 stop；
- 限制高费用交易频率；
- 为 consistency 设置 daily profit cap；
- 调整 hard stop / trailing / session cutoff；
- 避开高波动事件窗口；
- 增加账户 buffer；
- 选择更低交易成本的受允许产品。

每项建议显示 baseline/candidate 的月度成功率、hard breach 概率、费用和净收益差异。

### 7.8 统计质量

- 开发测试最低 100 iterations；正式报告默认 10,000，允许 2,000–20,000；
- 至少 60 个完整交易日和 200 笔已完成交易才标记 `usable`；
- 固定 seed、task template hash、Risk/EE hash、fee profile hash、input hash 和 algorithm version；
- 输出 Wilson/bootstrap 95% CI；
- 同时报 observed replay、bootstrap、stress；
- 低频事件不能写概率为 0，应报告统计上界和样本不足。

## 8. Prop adapter 品种限制与 dry-run

### 8.1 通用 adapter settings

adapter 设置项新增通用字段，不使用 Topstep 专用开关名：

```json
{
  "profileId": "projectx_topstep",
  "executionMode": "dry_run",
  "dryRun": {
    "initialCash": 50000,
    "accountModel": "template",
    "feeProfileId": "fee_profile.topstepx.2026_07_20",
    "fillModel": "bar_or_quote",
    "slippageModel": "template",
    "seed": 20260721,
    "persistState": true,
    "resetPolicy": "manual"
  },
  "instrumentPolicy": {
    "assetClasses": ["FUT"],
    "allowedRoots": ["MNQ"],
    "activeContractsOnly": true
  }
}
```

`executionMode` 可选：

- `dry_run`：本地模拟 order/account/fill；
- `provider_api`：调用真实 provider API；
- `read_only`：只读 provider 状态，拒绝下单。

UI 用开关展示 Dry-run，但后端保存枚举，避免两个 boolean 组合出非法状态。

已实现 UI 语义为：开启=`dry_run`，关闭=`read_only`。开关提交后由主 API 完成空仓/挂单/策略 preflight、目标探测、Redis CAS、side-effect gate、watchdog restart、manifest mode verification 和依赖刷新；不能直接改浏览器本地状态。`provider_api` 不出现在该开关的可达状态中。

### 8.2 dry-run 的严格边界

当 `executionMode=dry_run`：

- 不调用 ProjectX `Order/*`；
- 不调用 ProjectX `Position/*`；
- 不调用 ProjectX `Account/*`；
- 本地生成模拟 account/order/fill/position IDs；
- 用模板 initial cash、Risk/EE、fee profile 和 session calendar 更新账户；
- 订单仍经过 Strategy → Risk → Orders → Broker Runner 标准链路；
- Orders 记录 `adapter_id=projectx_topstep`、`execution_mode=dry_run` 和本地 adapter order id；
- provider order id 保持空；
- dry-run 与真实模式使用相同的通用 rule evaluator 和 Fee Engine。

市场数据有两个显式模式：

```text
marketDataMode = local | provider_read_only
```

默认 `local`，完全不依赖 Prop Firm API。`provider_read_only` 仅在用户配置认证并接受只读外部调用时使用；不得静默切换。

### 8.3 为什么不能直接切换到现有 `sim` adapter

选择 `projectx_topstep + dry_run` 而不是普通 `sim` profile，目的是保留：

- Topstep instrument policy；
- Topstep fee profile；
- Topstep account/session/risk defaults；
- 将来 dry-run 与 provider_api 的同 profile 对比；
- 报告中的目标 adapter identity。

内部可以复用 SimBrokerAdapter 的纯 fill/account engine，但必须通过组合/共享模块复用，不能让 profile identity 漂移。

### 8.4 品种限制

下单前计算允许集合：

```text
effective_allowed_instruments
  = adapter capabilities
  ∩ task template instrumentPolicy
  ∩ Risk target symbols
  ∩ Cloud run constraints
  ∩ provider current permitted/front-month state（provider_api 模式）
```

任一来源未知时拒绝新开仓。减仓/平仓保留受控通道。

Topstep 首版：

```text
assetClass = FUT
root       = MNQ
contract   = confirmed active front month
quantity   = integer, default 1 micro
```

Alpaca 首版：

```text
assetClass = STK
symbols    = Cloud allowedAssets 与 adapter 可交易资产交集
futures    = forbidden
options    = forbidden（首版模板）
```

### 8.5 dry-run 对账与升级

dry-run 报告应包含：

- simulated fills、fees、positions 和 equity；
- Risk/EE trigger trace；
- firm requirement result；
- 与同策略 Backtest/Simulation 的差异；
- 数据源、fill model、fee profile 和 seed。

从 dry-run 切换到 `provider_api` 必须是受控 operation：

1. 校验模板未过期；
2. 校验 API key、local personal device 和 capabilities；
3. 校验当前本地 dry-run account flat；
4. 清除/归档 dry-run working orders；
5. 只读抓取 provider snapshot；
6. 人工确认 provider account / phase / symbol；
7. 默认以 1 MNQ 启用。

对应实现入口：

```text
POST /runtime/broker-adapters/projectx_topstep/execution-mode
     # dry_run/read_only only
POST /runtime/broker-adapters/projectx_topstep/provider-api/activate
POST /runtime/broker-provider/arm
POST /runtime/broker-provider/kill-switch
POST /runtime/broker-adapters/projectx_topstep/provider-api/deactivate
POST /runtime/broker-execution-mode-changes/{operation_id}/recover
```

进入 `provider_api` 只完成模式迁移并启动一个 disarmed adapter；它不会隐式 arm。退出前必须先 disarm 且保持 kill switch engaged。模式变更回滚失败时 gate 保持生效，必须通过 recovery operation 恢复并验证 previous mode 后才解锁。

dry-run 状态绝不能上传为 provider account balance，也不能在切换后继续影响真实账户 Risk state。

## 9. Topstep Adapter 可行性与职责

### 9.1 API 映射

ProjectX 提供 API key/JWT、REST order/account/contract/position/trade/history，以及 SignalR user/market hubs。

| 需求 | ProjectX | 结论 |
|---|---|---|
| 认证 | username + API key → JWT | 可实现，需要续期和密钥隔离 |
| 合约 | search/available/by-id，含 tick size/value | 可实现；必须 front-month 校验 |
| 下单 | Market/Limit/Stop/Trailing/brackets | 可覆盖 futures 主路径 |
| 状态 | Account/Order/Position/Trade REST + user hub | 可实现 snapshot + stream reconciliation |
| 行情 | quote/trade/DOM market hub | 可作为 provider_api 权威行情 |
| Sandbox | Topstep 当前无正式 API sandbox | dry-run 是必需能力，不是可选增强 |

### 9.2 Adapter 职责

Adapter 负责：

- 认证、token、REST/SignalR 连接；
- provider DTO ↔ Broker SDK DTO；
- provider_api 模式的订单和状态；
- dry-run 模式委派本地 execution engine；
- idempotent tag、事件去重、snapshot reconciliation；
- instrument policy enforcement 的最后一道 gate。

Adapter 不负责：

- 定义 firm 风控公式；
- 生成月度目标；
- 决定 Backtest/Simulation 报告是否通过；
- 在失败时切换到 IBKR fee、IB 行情或其他 broker；
- 从 Cloud/VPS 代替本地个人设备下单。

### 9.3 技术风险

1. 无正式 sandbox，因此 provider_api 前必须长期 dry-run 和 read-only。
2. SignalR 重连后必须 REST snapshot，再恢复订阅；不能只等待增量事件。
3. provider_api 下实时 equity 需要 balance、positions、provider quote、fees 一致对账。
4. contract resolver 必须使用确认的 active front month；不能只用本地月份算法。
5. 本地执行遵守 Topstep 禁止 VPS/VPN/remote server 的当前要求。
6. 极端行情 liquidation buffer 必须包括 exit slippage、pending order risk 和 fees。

综合评级：API 覆盖高、现有架构适配高、测试可控性因无 sandbox 为中低；加入本地 dry-run 后总体仍建议实施。

## 10. 数据、API 与 UI

### 10.1 注册表与持久化

建议新增通用实体：

| 实体 | 关键字段 | 用途 |
|---|---|---|
| `spec_template_bundles` | id/version/category/effective/source/hash/status | Risk/EE/task bundle |
| `execution_fee_profiles` | id/version/components/source/hash | 通用费用模型 |
| `broker_profile_bindings` | adapter/execution_mode/template/instrument policy | adapter 配置 |
| `risk_account_state` | account/equity/floors/window counters/as-of | 实时账户投影 |
| `risk_policy_events` | rule/transition/action/before/after/trace | 审计与重放 |
| `monte_carlo_reports` | input/spec/fee/template/algorithm hashes | MC 报告 |

本地主程序表更新 `data/algo_trader.sql`；Cloud Studio 表更新 `cloud/data/cloud_platform.sql`。不要创建或引用废弃的 `mariadb_init.sql`。

### 10.2 模板 API

建议统一：

```text
GET /strategy-studio/runtime-contracts/spec-templates?kind=risk&category=prop_firm
GET /strategy-studio/runtime-contracts/spec-templates?kind=ee&category=prop_firm
GET /strategy-studio/run-templates?runType=backtest
GET /strategy-studio/run-templates?runType=simulation
GET /strategy-studio/fee-profiles
POST /strategy-studio/run-templates/{id}/materialize
POST /strategy-studio/run-templates/{id}/validate-overrides
```

业务逻辑全部在后端；前端只展示模板、diff、普通字段和 validation issues。

### 10.3 UI 行为

- Risk/EE 弹窗显示 template version、source、effective date 和官方/本地规则标签。
- Backtest/Simulation 创建弹窗顶部先选 Task Template。
- 选择模板后一次性更新 initial cash、Risk/EE、symbols、fee、MC、report/optimization defaults。
- 用户修改模板字段后显示 `Customized`，但仍保留来源 template hash。
- 切换模板前展示将被替换的字段；确认后原子更新。
- 短暂保存/校验结果使用右上角 5 秒 toast。
- 规则不满足、模板冲突属于 warning/info；5xx、runner 崩溃、状态损坏属于 error。
- 报告由后端推送更新；前端不得轮询或自行计算成功率。

## 11. 故障策略

项目禁止隐式 fallback：

| 故障 | 行为 |
|---|---|
| fee profile 缺失/产品无费率 | 拒绝任务或新开仓；不得按 0 费用 |
| Risk/EE template 过期 | 禁止新任务/部署；旧任务按 snapshot 可重放 |
| task template 与 adapter 不匹配 | 拒绝提交 |
| symbol 不在 effective allowlist | 拒绝新开仓 |
| provider stream stale | provider_api 模式阻断新开仓并 reconciliation |
| dry-run 本地 state 损坏 | halt dry-run；不得切到 provider_api |
| 无法计算 realtime equity | 阻断新开仓 |
| MC 缺 intraday path | 报告 blocked，不输出 MLL 概率 |
| Cloud 不可用 | 本地已部署 spec 继续；Cloud 不接管下单 |
| provider API 不可用 | 不自动改用 dry-run 继续“同一账户”；明确停止 provider execution |

## 12. 实施阶段和验收门槛

### Phase 0：模板与共享协议

**实施状态：已完成（2026-07-21）。**

- 通用 `SpecTemplateBundle`、`TaskTemplate`、`FeeProfile`；
- `run_template.default`；
- Topstep 50K Risk/EE/task/fee；
- Alpaca task/fee；
- 通用 rule evaluator 和 shared Fee Engine。

验收：同一 fee fill 在 Backtest、Simulation、dry-run 得到相同结果；未知 fee 不会变成 0。

### Phase 1：Backtest / Simulation 与报告

**实施状态：已完成（2026-07-21）。**

- Backtest 支持 task template Risk replay；
- Simulation 分离 task template 和 analysis templates；
- Prop Firm deterministic report；
- prop compliance MC；
- monthly target success optimization。

验收：Topstep 官方边界、时区、DST、MLL、DLL、consistency 测试通过；固定 seed 可重复。

### Phase 2：ProjectX dry-run

**实施状态：已完成（2026-07-21）。**

- `projectx_topstep` profile；
- local order/account/fill engine；
- MNQ allowlist、Topstep fee、Risk/EE；
- 状态持久化、reset、报告。

验收：确认不调用 Order/Account API；订单、成交、费用、equity、MLL 与离线 Simulation 一致。

### Phase 3：ProjectX read-only

**实施状态：代码与离线协议验收完成；真实 Topstep 账户连续运行验收待执行。**

- 认证、account/contract/order/trade/position snapshots；
- SignalR streams；
- front-month resolver；
- 本地 state 与 TopstepX UI 对账。

验收：连续多个交易日无未解释差异；断网/重启后可恢复。

已增加 fail-closed 验收入口 `scripts/validation/projectx_read_only_soak.py`。它只允许访问 `127.0.0.1/localhost` Broker Runner，不接收 ProjectX credential，不调用 mutation endpoint，并持续验证：

- active profile 必须为 `projectx_topstep` 且 mode 必须为 `read_only`；
- `/readyz` 必须为连接状态，adapter identity 必须一致；
- active contract 必须是 active MNQ，tick size/value 必须为 `0.25 / 0.5`；
- 初始 REST reconciliation 必须新鲜，sequence 不得无解释倒退，history 的 `unexplainedDifferenceCount` 必须始终为 0；
- `localSimulatedOrderCount`、`order_mutation`、`position_mutation` 必须始终为 0；
- evidence 只记录账户/合约加盐指纹、数量和统计值，不保存 credential 或原始账户/合约标识。

真实账户切到 read-only 并确认 Broker Runner ready 后，连续多日验收命令为：

```bash
scripts/validation/projectx_read_only_soak.py \
  --run-id topstep-ro-YYYYMMDD \
  --duration-seconds 172800 \
  --poll-interval-seconds 30
```

若需要把“重启后恢复”纳入同一次验收，应通过 service-watchdog 人工执行一次 Broker Runner 重启，并显式启用有限窗口：

```bash
scripts/validation/projectx_read_only_soak.py \
  --run-id topstep-ro-restart-YYYYMMDD \
  --duration-seconds 3600 \
  --poll-interval-seconds 5 \
  --restart-grace-seconds 120 \
  --require-restart
```

工具只有观察到新的 adapter `connected_since`（或 reconciliation sequence 代际重置）且随后完成更新时间更晚的 REST reconciliation，才把重启计为恢复成功。普通断线默认零容忍；开启宽限也不能跳过身份、模式、mutation-zero 或 reconciliation 检查。证据输出位于 `logs/projectx-read-only/<run-id>/`。TopstepX UI 的余额、持仓、挂单和成交仍需由操作者在同一验收窗口进行独立截图/导出对照；工具不会把 ProjectX REST 自身误当成 UI 独立证据。

完整的凭据获取、service env、inactive probe、受控 adapter 激活、市场流检查、多日 soak、watchdog 重启、UI/Export 对账、失败诊断与回滚步骤见 [ProjectX / Topstep read-only 配置与连续运行验收手册](projectx_topstep_read_only_configuration_runbook.md)。手册中的 REST/RTC 地址已于 2026-07-22 对照 ProjectX 官方 Connection URLs、API-key authentication 与 Topstep API Access 文档核验；实际凭据只能写入 gitignored 且权限为 `0600` 的 `config/broker_runner_service.env`。

### Phase 4：provider_api opt-in

**实施状态：代码与离线协议验收完成（2026-07-22）；真实账户 mutation 验收待执行。**

- 单账户、MNQ、1 micro；
- bracket/cancel/modify/partial fill/flatten；
- kill switch 和人工 activation；
- 仅本地个人设备运行。

已落地的安全控制：

- `provider_api` 需要显式 activation flag、local-device attestation、`REMOTE_EXECUTION=false`、confirmed account/active contract、当前 Topstep template hash 与 equity floor；
- adapter 启动时验证并归档 flat dry-run state，读取 provider snapshot 后保持 disarmed + kill switch engaged；
- 管理员模式迁移是独立 operation；普通 UI Dry-run 开关只能执行 `dry_run ↔ read_only`；
- mode operation 使用 Redis CAS、broker switch lock、side-effect gate、watchdog restart、manifest mode verification、dependent refresh 和失败回滚；回滚失败保留 gate，并支持按 operation ID 恢复；
- 人工 arm 要求 account、contract、template hash、quantity=1、local device id 完全匹配，且 provider 无持仓/挂单并有当前 quote；
- 订单仅允许 confirmed active MNQ、DAY、quantity=1；按 `customTag/client_order_id` 先对账，mutation 恰好发送一次，不确定结果禁止自动重发；
- 已知 provider rejection 与网络不确定结果分离；bracket/cancel/modify/partial fill/flatten 均有协议测试；
- stale quote、15:05 CT 后新增风险、MLL `$150` buffer、hard breach 和 15:08 CT 强平均 fail closed 或自动 engage kill switch。

离线验收：重复订单为 0；断线不确定结果、已知拒单、部分成交、临近收盘、风险阈值和 kill switch 演练通过。真实账户验收仍需在本地个人设备使用授权账户执行最小数量测试，并和 TopstepX UI 对账。

已增加 `scripts/validation/projectx_provider_canary.py`，将真实验收分为两个边界清晰的命令：

1. `preflight` 只执行本机 GET，确认 provider mode 已 disarmed、kill switch engaged、账户空仓无挂单、scope 完整且 MNQ quote 新鲜；它不接收 scope file，也不会调用 POST：

   ```bash
   scripts/validation/projectx_provider_canary.py preflight \
     --run-id topstep-provider-preflight-YYYYMMDD
   ```

2. `execute-limit-canary` 会产生真实 provider mutation，只能在 read-only 多日验收完成且操作者另行明确授权之后执行。scope 必须放在权限为 `0400` 或 `0600` 的非 symlink JSON 文件中，字段必须完整且不能增加未知字段：

   ```json
   {
     "account": "<exact-confirmed-account>",
     "contractId": "<exact-active-MNQ-contract-id>",
     "templateHash": "<installed-topstep-template-hash>",
     "localDeviceId": "<attested-local-device-id>",
     "quantity": 1,
     "side": "BUY",
     "limitPrice": 0.0,
     "clientOrderId": "topstep-canary-YYYYMMDD-01",
     "stopLossTicks": 40,
     "takeProfitTicks": 80,
     "executeProviderMutations": true,
     "confirmRealOrderRisk": "I_ACCEPT_REAL_MNQ_ORDER_RISK"
   }
   ```

   `limitPrice` 不能直接照抄示例；执行时必须与实时 MNQ tick 对齐，并位于 BUY bid 下方或 SELL ask 上方 `20–99 ticks`。工具只允许在 `09:30–14:29 America/Chicago`、quote age 不超过 5 秒时运行：

   ```bash
   scripts/validation/projectx_provider_canary.py execute-limit-canary \
     --run-id topstep-provider-canary-YYYYMMDD \
     --scope-file /absolute/private/path/provider-canary-scope.json
   ```

真实 canary 的固定流程为 exact arm → 单次 1 MNQ DAY limit（含 stop/take-profit bracket）→ 向远离盘口方向改单 1 tick → 撤单 → 检查未意外成交 → finally kill switch → REST 空仓/无挂单复核。mutation 不自动重发；即使本地证据写入等非 provider 异常发生，`finally` 仍会请求 kill switch。证据位于 `logs/projectx-provider-canary/<run-id>/`，只记录 scope/order 加盐指纹和安全统计，不保存原始 account、contract、device 或 client order ID。限价单仍存在被成交并产生费用或亏损的可能，因此代码与离线测试完成不等于真实 canary 已获授权或已通过。

## 13. Topstep adapter 本地代码条件验收（2026-08-24）

进入任何真实 provider mutation 验收前，以下六项本地条件已实现：

1. **可重复的测试基线**：ProjectX client、profile、dry-run、read-only 与 provider API 使用 fake transport / fake realtime connection 离线验收，不依赖 Topstep 服务。
2. **混合 dry-run**：`execution_mode=dry_run + market_data_mode=provider_read_only` 使用 ProjectX Contract/History/market hub，OMS、account、fill、fees 与 risk 全部留在本地；代码边界不选择 provider account，也不构造 Account/Order/Position/Trade API 调用。
3. **持续对账**：read-only/provider 默认每 60 秒对账 position/order/trade，每 900 秒连同 account 与 active MNQ contract 完整对账；报告记录完整 payload fingerprint 的差异字段、分类和修复来源。
4. **实时 bars 与断线补洞**：market hub quote/trade 聚合为完成 bar；重连后从最后完成 bar 的下一时间桶使用 History API 补洞，避免把断线区间静默当成无交易。
5. **MLL/EOD floor 重启持久化**：provider risk state 原子写盘，恢复时 floor 只允许取配置值与持久值中的较高者，并严格验证 account、contract 与 template hash；损坏或 identity 漂移失败关闭。
6. **订单意图账本与并发互斥**：provider mutation 由单一 async mutex 串行化；调用 Order API 前原子记录 intent。网络异常且 REST 无法确认结果时保存 `uncertain`、自动 disarm/engage kill switch，并跨重启禁止 arm 和新订单，直到对账找到对应 `customTag`。

这些条件只说明本地实现边界完成，不代表真实 Topstep 账户 canary 已通过。真实订单仍需单独授权，并执行文档中的 1 MNQ 限价 canary、撤单、kill switch 和 UI/REST 双向对账。

## 14. 首版范围

```text
Task template   = Topstep 50K Combine 2026.07.21
Risk / EE       = 通用 risk.v2 / ee.v2
Adapter         = projectx_topstep
Execution       = dry_run（默认）
Instrument      = MNQ active front month
Quantity        = 1 micro
Fee profile     = TopstepX 2026-07-20, MNQ $1.22 RT
MC              = 10,000 paths + intraday first-passage
Optimization    = monthly target success probability
```

首版不做：

- 多 Topstep 账户 copier；
- 自动 payout；
- Cloud/VPS 下单；
- 自动抓官网立即更新生产模板；
- 缺 intraday path 的 MLL 概率；
- 未发布的 XFA scaling tier；
- 对 prohibited behavior 做虚假的完全自动合规承诺。

## 15. 仓库改造落点

- Shared schema / templates：`packages/ati-shared-sdk/src/ati_shared_sdk/common/`
- Cloud 同步 SDK：`cloud/packages/ati-shared-sdk/src/ati_shared_sdk/common/`
- Risk template materialization：`cloud/backend/src/strategy_studio_service/service.py`
- Risk runtime：`packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`
- EE runtime：`packages/ati-shared-sdk/src/ati_shared_sdk/common/ee_engine.py`
- Backtest schema/runner：`cloud/backend/src/strategy_studio_service/backtest_schemas.py`、`backtest_runner.py`
- Simulation schema/runner：`cloud/backend/src/strategy_studio_service/simulation_schemas.py`、`simulation_runner.py`
- MC：`packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo/`
- Adapter registry/settings：`src/broker_runner/profile_registry.py`、`profile_settings.py`
- ProjectX adapter：`src/broker_adapters/projectx_topstep/`
- Local dry-run execution core：`src/broker_adapters/projectx_topstep/adapter.py` 复用 Sim fill/account engine，但强制独立 adapter identity、Topstep fee/risk/session/state contract
- Studio Risk/EE UI：`cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx`
- Backtest UI：`cloud/frontend-studio/src/pages/StudioBacktestsPage.tsx`
- Simulation UI：`cloud/frontend-studio/src/pages/StudioSimulationsPage.tsx`
- 跨模块规格：`docs/specification.md`

## 16. 官方资料

### Topstep / ProjectX

- [Topstep Trading Combine Parameters](https://help.topstep.com/en/articles/8284197-trading-combine-parameters)
- [Topstep Maximum Loss Limit](https://help.topstep.com/en/articles/8284204-what-is-the-maximum-loss-limit)
- [Topstep Daily Loss Limit](https://help.topstep.com/en/articles/10490293-daily-loss-limit-in-the-trading-combine-and-express-funded-account)
- [Topstep Consistency](https://help.topstep.com/en/articles/8284208-consistency-at-topstep)
- [Topstep Trading Hours and Products](https://help.topstep.com/en/articles/8284206-when-and-what-products-can-i-trade)
- [Topstep Front Month Contract](https://help.topstep.com/en/articles/8284108-how-to-identify-the-futures-front-month-contract)
- [TopstepX Commissions and Fees](https://help.topstep.com/en/articles/8284213-topstepx-commissions-and-fees)
- [TopstepX API Access](https://help.topstep.com/en/articles/11187768-topstepx-api-access)
- [Topstep Prohibited Trading Strategies](https://help.topstep.com/en/articles/10305426-prohibited-trading-strategies-at-topstep)
- [ProjectX Authentication](https://gateway.docs.projectx.com/docs/getting-started/authenticate/authenticate-api-key/)
- [ProjectX Place Order](https://gateway.docs.projectx.com/docs/api-reference/order/order-place/)
- [ProjectX Real-time Data](https://gateway.docs.projectx.com/docs/realtime/)

### Alpaca

- [Alpaca Brokerage Fee Schedule](https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf)

### FTMO（用于验证通用 rule type）

- [FTMO Trading Objectives](https://ftmo.com/en/trading-objectives/)
- [FTMO Algorithmic Trading / EA Policy](https://ftmo.com/en/faq/which-instruments-can-i-trade-and-what-strategies-am-i-allowed-to-use/)
