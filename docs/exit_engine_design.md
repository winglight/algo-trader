# DOM 与 Candle 策略退出逻辑重构研究报告

## 执行摘要

本报告基于已启用连接器 **entity["organization","GitHub","code hosting platform"]** 对指定仓库代码进行结构化梳理与方案设计，并结合高质量外部资料提出“统一由 risk 服务内 Exit Engine 负责所有策略退出”的重构路径。仓库现状显示：  
一方面，DOM 侧的 guardrails 目前不仅做开仓门槛，还会在“没有退出单”时**合成止盈/止损/分批止盈/时间止损**并直接下发退出单，这与“guardrail 仅作为开仓限制而非主动平仓”的目标冲突。fileciteturn62file0L1-L1  
另一方面，candle 策略基类内也存在“base exit（基线止盈止损）”在策略进程中直接触发并发单的路径，需要统一迁移到 risk 服务中的 Exit Engine。fileciteturn60file18L1-L1  

推荐总体改造方向为：

- **策略只产出“交易意图/信号”**（含与持仓相反信号），**不直接发起任何平仓/减仓**；所有 exit（固定止损、ATR 动态止盈分批、追踪止损、最大浮亏/时长风控等）统一在 risk 服务 Exit Engine 内评估并下单。  
- **guardrail 只做开仓门槛**（时间窗、点差、深度、数据质量、手动锁定/冷却），严格禁止其生成退出订单或主动触发平仓。fileciteturn62file0L1-L1  
- 为“多策略同一资产同向/反向信号并存”提供三种可选处理机制，并借鉴开源/商用平台在“多 Alpha / 多信号聚合”为目标持仓、以及券商/终端的 bracket/OCO 出场机制上的成熟做法。citeturn3search1turn3search8turn5search5turn5search1  

在工程落地上，给出三阶段实施计划（含回退/灰度），逐文件/接口变更清单（后端、前端、数据库/配置、消息流、测试迁移），以及回测/仿真验证方案（含对照组、指标、统计表模板与可视化建议）。

---

## 现状代码梳理与调用关系

### 关键结论

- **DOM guardrails 当前会生成退出订单**：`StrategyGuardrails.filter_orders()` 在“没有 exit-like order”的情况下调用 `_build_position_management_orders()`，可触发自适应止损/止盈、分批止盈、进展不足/最大持仓时长退出，并直接返回退出订单列表；这等价于“guardrail 主动平仓”。fileciteturn62file0L1-L1  
- **DOM 策略自身也存在直接平仓路径与“反向信号抑制”逻辑**：以 `DomMomentumStrategy` 为例，既有 `_check_and_execute_exit_dom()` 的直接 exit 触发路径，也有“当存在持仓且出现反向信号时，如果 exit_mode 启用则抑制信号”的逻辑，这与“反向信号必须交给 Exit Engine 处理”相冲突。fileciteturn63file0L1-L1  
- **candle 策略基类存在 base-exit**：`src/strategies/candle.py` 属于 Kline 订阅策略基类，常见模式是策略进程内计算止盈止损并触发退出。要满足“统一退出交给 risk 服务 Exit Engine”，需要将这一路径改为仅同步 exit plan/intent 到 risk。fileciteturn60file18L1-L1  
- 仓库已经具备 **risk 服务与 risk engine** 的基础能力（规则、事件、订阅、下单、去重/冷却、ATR 参数等），可在其上扩展 Exit Engine。fileciteturn65file0L1-L1 fileciteturn65file4L1-L1 fileciteturn60file1L1-L1  

### 文件/函数/类清单与调用关系表

> 说明：表中“职责/现状问题”尽量对应到重构目标；“调用关系”用于帮助确定迁移边界与接口插入点。

| 领域 | 文件 | 关键类/函数（代表性） | 现状职责 | 与目标冲突点/迁移要点 | 关键调用关系（简化） |
|---|---|---|---|---|---|
| DOM guardrail | `src/strategy/guardrails.py` fileciteturn62file0L1-L1 | `StrategyGuardrails.filter_orders()`、`_build_position_management_orders()`、`_build_exit_order()`、`_build_partial_tp_orders()` | 过滤订单 + 合成退出（自适应 SL/TP、分批 TP、时间止损） | **必须移除/禁用所有“合成退出订单”能力**；仅保留开仓门槛/冷却/手动锁定 | Runner/策略循环 → guardrails.filter_orders →（现状可能合成 exit orders）→ OrdersClient |
| DOM 策略 | `src/strategies/dom_momentum_strategy.py` fileciteturn63file0L1-L1 | `_check_and_execute_exit_dom()`、`on_market_event()`（反向信号抑制/close_position 标记）、`generate_orders()`（close_position 下单） | 生成 signal 与（可选）策略侧 exit | **反向信号不可被抑制**；反向/退出必须 emit “intent”，由 Exit Engine 决策与下单 | DOM 市场事件 → strategy.on_market_event → signals队列 → generate_orders → OrdersClient |
| DOM 订阅基类 | `src/strategies/dom.py` fileciteturn60file?L1-L1 | `DOMSubscriptionStrategy`（订阅、数据质量、dispatch） | 提供 DOM 数据流与事件派发 | 保持；但 Exit Engine 需要独立订阅 DOM（risk 服务侧） | DOM 服务/Redis → DOMSubscriptionStrategy → on_market_event |
| Candle 策略基类 | `src/strategies/candle.py` fileciteturn60file18L1-L1 | （基类存在 base exit 触发点与下单路径） | 订阅 bar/kline 与策略内退出 | **base-exit 应迁移**：策略只同步 exit plan，退出下单由 risk 服务 | Kline → CandleStrategy →（现状）策略内 exit 判断 → OrdersClient |
| 策略 runner | `src/strategy/runner.py` fileciteturn62file1L1-L1 | `StrategyRunner`（策略生命周期/循环/事件） | 驱动策略生成订单并执行 | 需要插入“信号→ExitEngine”通路（特别是反向信号/退出意图） | Runner → strategy.generate_orders → executor.handle_orders |
| 策略资源/同步 | `src/strategy/resources.py` fileciteturn62file2L1-L1 | （存在与风控/退出规则同步相关逻辑、测试也覆盖） | 管理策略资源、与风险规则联动 | 扩展为：同步“统一 Exit Plan（含分批 TP、ATR、风控阈值）”到 risk 服务 | Runner/服务层 → resources → risk service API |
| 下单执行器 | `src/strategy/orders_client.py` fileciteturn52file0L1-L1 | `StrategyOrderExecutor._is_exit_intent()`、`handle_orders()` | 将策略订单转换为 orders service 请求；含 exit 冷却与“反向即 exit”的识别 | **要改为：反向信号不在策略侧直接提交退出单**，而是发给 risk Exit Engine；executor 仅处理 entry/加仓（或未来也交给 risk） | strategy orders → executor → orders service |
| 风险引擎模型 | `src/risk/models.py` fileciteturn60file1L1-L1 | `RiskRule`、`TrailingStopConfig`、`AtrTrailingConfig`、`RiskActionType` | 风控/退出规则数据结构 | 扩展字段以表达“分批止盈计划、止损全仓固定、ATR 动态 TP/SL”等 | risk_service 读取规则 → risk.engine 评估 |
| 风险引擎逻辑 | `src/risk/engine.py` fileciteturn60file10L1-L1 | `RiskEngine.evaluate_position()`、产出 `RiskEvent`/`RiskAction` | 持仓级风险评估、触发 close/reduce | 可复用为 Exit Engine 的“动作执行层”；需要引入“分批 TP 状态机”与“策略反向信号退出” | risk_service → RiskEngine → events/actions |
| risk 服务主体 | `src/risk_service/service.py` fileciteturn65file4L1-L1 | `RiskService`（规则 CRUD、评估、下单、去重） | 规则管理 + 评估 + 下单 | 新增 ExitEngine：订阅策略 intent、处理反向信号、管理退出状态 | subscribers → service.evaluate_position → orders_client |
| risk 服务订阅 | `src/risk_service/subscribers.py` fileciteturn65file5L1-L1 | `RiskDataMonitor`（订阅 ticker、positions） | 从 Redis/数据源更新价格与仓位，并触发评估 | ExitEngine 需扩展订阅 DOM/bar，并支持独立 ATR 计算与微型 bar | Market data → RiskDataMonitor → RiskService |
| risk 服务 schema/API | `src/risk_service/schemas.py` fileciteturn65file9L1-L1 、`docs/risk_service/risk_service_api.md` fileciteturn65file2L1-L1 | Pydantic schema、API 文档 | 对外暴露 /api/risk/* | 新增 /api/risk/exit/*（计划/状态/审计）与 /api/risk/intents/*（策略意图） | 前端 riskApi → 后端聚合路由 → risk service |
| 前端 risk 面板 | `docs/risk_service/risk_service_frontend.md` fileciteturn58file4L1-L1 | 风控面板、WS 订阅、降级方案说明 | 前端已接入 risk 规则/事件/指标 | 扩展：展示 ExitEngine 状态机字段、分批 TP 执行与反向信号处理日志 | riskRealtime → riskSlice → 组件渲染 |

> 注：DOMSubscriptionStrategy 的 filecite 在当前检索结果中以“dom.py”路径出现于其他列表；此处以取样 fetch 内容为准，若需要在工程 PR 中做逐行引用，建议在代码评审材料里附带行号截图或在仓库内补充 doc 引用格式。

---

## 总体理论说明：为何改动、预期效果与风险权衡

### 为何必须把“退出”从策略与 guardrail 中抽离

1) **退出逻辑天然是“跨策略/跨信号”的共享能力**  
退出不仅依赖策略信号，还依赖全局风控（最大持仓/最大浮亏/浮亏持续时间）、执行去重、订单冷却、市场数据质量与滑点环境等。把退出散落在策略与 guardrail（尤其 DOM guardrails 的“合成退出”）中，会导致：同一资产在多策略共用时退出规则冲突、重复下单、难以审计与回测一致性差。fileciteturn62file0L1-L1

2) **guardrail 的职责应该是“开仓门槛”，不是“交易管理”**  
以 ATR/波动控制去“限制追高开仓”是一类典型 guardrail 用法；但用 guardrail 主动平仓，会把“策略 alpha（退出时机）”与“风控保护”混在一起，且会让 DOM 与 candle 策略在退出方式上不一致，难以统一度量与调参。TradingView 官方材料对 ATR 的定位之一就是“波动度量工具，不指示方向”，常用于止损/盈利目标等管理。citeturn4search9turn4search38

3) **“反向信号”本质上是一种退出/翻转意图，应由统一引擎处理**  
对于 order-driven 系统，反向信号可能意味着“平仓后反手”或“仅平仓不反手”；其动作应与当前实际仓位、撮合状态、已有退出计划（分批 TP 进行到第几段）共同决定。将该决策放在 Exit Engine，有利于实现一致的“优先级/去重/并发”规则与日志审计。citeturn3search1turn3search8

### 预期效果

- **退出一致性**：DOM/candle/其他策略不再各写各的退出，所有退出策略与风控规则有统一入口、统一审计字段、统一回测参数配置。fileciteturn65file4L1-L1  
- **减少误平仓与重复平仓**：通过 risk 服务侧统一冷却、幂等 key、OCO/bracket 语义（或模拟实现）降低“多点触发”带来的重复退出。券商/交易终端普遍用 bracket/OCO 组合实现“止盈/止损互斥”，其思想可迁移到 Exit Engine 的动作编排中。citeturn5search5turn5search1turn5search2  
- **更强可观测性**：Exit Engine 可维护 `tp1_done、mfe、mae、last_atr、last_exit_sent_at` 等状态字段，为复盘与策略改进提供直接证据链（“为什么这笔只止盈了一半？”“为什么反向信号没立刻反手？”）。  
- **多策略可控**：提供明确且可配置的“信号聚合及持仓归因”策略，避免隐式的“最后一个写入者获胜”。citeturn3search1turn3search16  

### 风险与权衡

- **单点复杂度上升**：Exit Engine 集中处理将显著增加 risk 服务复杂度，需要更严格的单元测试/仿真与灰度。fileciteturn65file0L1-L1  
- **数据依赖更强**：Exit Engine 独立订阅 DOM/bar 并计算 ATR，必须保证数据流延迟、缺失、断连时的降级策略（例如 fallback 到 ticker 或冻结 ATR）。fileciteturn65file5L1-L1  
- **多策略归因可能需要“虚拟仓位”模型**：若真实账户只有净仓位而无法区分来源，则要在系统层做归因与冲突处理（后文给出三种方案）。citeturn3search1  

---

## Exit Engine 架构与接口设计

### 架构目标与边界

- **策略侧（strategy service/runner）只做两件事**：  
  1) 产生“意图/信号”（包含反向信号）；  
  2) 产生/更新 exit plan（止损/止盈/分批/ATR 参数/风控阈值），同步给 risk 服务。fileciteturn62file2L1-L1  

- **risk 服务 Exit Engine 负责“何时、以多少量、用什么订单形态”退出**：  
  - 自身订阅市场数据（DOM + bar/kline + ticker）与账户仓位；fileciteturn65file5L1-L1  
  - 维护 ATR 与 bar 聚合；  
  - 维护退出状态机与风控（max position、max floating loss、loss duration）；  
  - 产出动作（close/reduce/flip）并通过 orders service 下单；fileciteturn65file4L1-L1  

### 数据订阅与 ATR 维护

#### ATR 定义与计算要求

ATR（Average True Range）由 **entity["people","J. Welles Wilder Jr.","technical analyst"]** 提出，用于衡量波动率；TR 取三者最大值：`high-low`、`|high-prev_close|`、`|low-prev_close|`；ATR 为 TR 的 N 周期平滑均值（常见 14）。citeturn4search9turn4search38turn3search0

#### Exit Engine 的 ATR 设计（满足“bar 粒度与窗口”）

- **bar 粒度**（可配置，默认建议）：  
  - candle 策略：使用策略的 kline timeframe（例如 1m/5m），由 risk 服务订阅相同 bar 流；  
  - DOM 策略：若无 bar，构建“微型 bar”（micro-bar），默认 `bar_seconds=5` 或 `bar_seconds=10`，用 mid_price 聚合 OHLC。  
- **窗口与平滑**：`atr_period=14`（可配），平滑方法默认采用 Wilder 的 RMA/SMMA 风格（等价于 α=1/n）。citeturn3search11turn4search41  

> DOM 微型 bar 的关键是“以统一频率输出 OHLC”，避免 tick 频率变化导致 ATR 偏差；当 DOM 数据断流时应冻结 ATR，并记录 `atr_stale_seconds` 供风控降级判断。fileciteturn60file18L1-L1 fileciteturn65file5L1-L1  

### 持仓归属：策略维度 vs 账户维度

Exit Engine 至少需要同时维护两种视图：

- **账户净持仓视图（Account Position View）**：来自账户/positions 通道，是最终能“实际下单调整”的对象。fileciteturn65file5L1-L1  
- **策略意图/归属视图（Strategy Intent / Attribution View）**：从策略侧提交的 intent 与 exit plan（按策略维度），用于确定当多策略冲突时目标净持仓、退出优先级与审计归因。citeturn3search1turn3search16  

本报告推荐默认采用“**净目标持仓聚合法**”（见下一节多策略方案 A），将多策略意图聚合为一个净目标，由 Exit Engine 负责从当前净仓位过渡到目标净仓位。

### Exit Engine 核心规则：优先级、去重与并发

#### 规则优先级（建议默认）

1) **硬风控（Hard Risk）**：最大浮亏金额、最大浮亏持续时间、最大净持仓数/净敞口 → 立即 close/reduce。  
2) **止损（SL）**：固定价/固定 offset（全仓）优先于任何止盈/反向信号。  
3) **反向信号（Reverse Intent）**：若策略聚合后的目标方向与当前净持仓方向相反：  
   - 若允许反手：先 close（或 reduce 到 0）确认后再按目标开仓；  
   - 若不允许反手：仅 close 到 0。  
4) **止盈分批（TP ladder）**：按 ATR 或固定 RR 触发，逐级减仓；部分止盈后，更新剩余仓位的止损/止盈（例如“止盈半仓后把止损上移到 entry±k·ATR”）。  
5) **追踪止损（Trailing）**：用于“剩余仓位让利润奔跑”。

#### 去重/并发平仓策略

- 对每个 `(account, symbol)` 维护 **幂等锁与冷却**：`exit_lock_key` + `exit_cooldown_seconds`；risk 服务现有下单链路也已经具备“重复退出去重/冷却”的实现基础，应复用并扩展到 Exit Engine 动作层。fileciteturn65file4L1-L1  
- 同一评估周期内最多发出一个“主动作”（例如 close 或 reduce），避免同时发送“reduce + close”导致超卖；多动作需要明确顺序（例如先 reduce 后更新 bracket）。  

### 审计/日志字段与 runtime state 字段设计

建议新增（或在现有 risk event/metrics 中扩展）以下字段，用于前端展示与回测对齐（字段名示例）：

- **审计字段（每次评估/下单）**  
  - `engine_version`、`policy_id`（exit plan id）、`symbol`、`account`、`position_qty_before/after`  
  - `reason_code`（如 `hard_loss_stop`, `tp1_hit`, `reverse_intent`, `sl_hit`）  
  - `trigger_price`, `reference_price`（bid/ask/mid/last），`sl_price`, `tp_price`  
  - `atr_period`, `atr_bar_seconds`, `last_atr`, `atr_stale_seconds`  
  - `mfe`, `mae`, `mfe_atr`, `mae_atr`  
  - `intent_snapshot`（聚合前后的策略意图摘要）  

- **runtime state（每个 symbol 持续维护）**  
  - `tp_steps_done` 或 `tp1_done`  
  - `mfe`, `mae`, `last_atr`, `last_bar_close_ts`  
  - `last_exit_sent_at`, `last_exit_action_type`, `exit_cooldown_until`  
  - `active_bracket_id`/`oca_group_id`（若实现 OCO/bracket 模拟）  

前端风险页已具备消费 `/api/risk/*` 与 WS `risk.alert/risk.metric` 的机制，可将上述字段纳入 `risk.metric` 或新增 `exit.metric`，并沿用其“WS 不可用→HTTP 轮询”的回退策略。fileciteturn58file4L1-L1  

### 信号与退出流程图（目标态）

```mermaid
flowchart TB
  subgraph StrategyService["策略服务（Runner/Strategies）"]
    S1["DOM策略 / Candle策略\n生成 signal/intent（含反向）"]
    S2["同步 ExitPlan（参数/风控阈值）"]
    G["Entry Guardrails\n仅做开仓门槛/冷却/手动锁"]
  end

  subgraph RiskService["Risk 服务（Exit Engine）"]
    E1["订阅：positions + ticker + DOM + bar"]
    E2["Exit Engine\n状态机/ATR/分批TP/风控"]
    E3["动作编排：reduce/close/flip\n去重/并发控制"]
  end

  subgraph Orders["Orders 服务/执行"]
    O1["下单/回报/成交"]
  end

  S1 --> G --> S2 --> E2
  E1 --> E2 --> E3 --> O1
  O1 --> RiskService
  O1 --> StrategyService
```

---

## 多策略同资产开仓与相反信号的处理方案

> 目标场景：同一资产 A 上，同时存在多个策略（DOM、candle 等）可能在不同时间点同向开仓；也可能出现某个策略发出与现有净持仓相反信号；或多个策略彼此相反、信号先后到达。

### 方案 A：净目标持仓聚合（推荐）

**核心思想**：每个策略对某 symbol 输出 `target_position`（或 `target_delta`），Exit Engine 汇总为净目标；任何反向信号都只是“目标变化”，由 Exit Engine 统一出入口与退出。该思想与 **entity["company","QuantConnect","algorithmic trading platform"]** 的多 Alpha/Insight→Portfolio Construction→Target 的框架一致：多个 Alpha 的 Insight 汇总后交由组合构建模型决定目标仓位。citeturn3search1turn3search8turn3search16  

- **优点**：  
  - 与真实账户“只有净持仓”的事实最匹配；  
  - 冲突处理清晰：相反信号相互抵消，最终仅执行净变化；  
  - 出场逻辑天然集中到 Exit Engine，便于统一止盈/止损/风控。  
- **缺点**：  
  - 绩效归因需要额外设计（按策略 target 权重、或按成交分配）；  
  - 若策略需要“按各自 entry 价设置独立 bracket”，较难完全精确。

**适用**：当前仓库已具备 risk 服务统一评估与下单能力，且多策略归因需求可通过“订单标签 + 指标归因”渐进增强，更适合先落地。fileciteturn65file4L1-L1  

### 方案 B：按成交/lot 归属的“虚拟子仓位”（FIFO / LIFO / per-strategy lot）

**核心思想**：每次 entry fill 都形成一个 `lot(strategy_id, qty, entry_price, exit_plan_id)`，Exit Engine 维护 lots 列表；退出时按 FIFO/LIFO 或按策略归属来减仓；止盈/止损也按 lot 级别进行（更接近“每笔 entry 拥有独立 bracket”的终端体验）。Topstep 的 Auto-OCO Brackets 强调“每个 entry 各自生成 TP/SL，数量与 entry 匹配”，就是类似思想。citeturn5search2  

- **优点**：  
  - 绩效归因天然精确；  
  - 多策略同向开仓互不干扰，能各自管理退出计划。  
- **缺点**：  
  - 系统复杂度显著提高：需要稳定的 fill 流、lot 状态持久化与重放；  
  - 当多个 lot 同时触发 exit 时并发/去重更难；  
  - 若真实账户不支持对冲（净结算），lot 在执行层仍会互相影响。

### 方案 C：策略优先级/锁定（Single-owner with override）

**核心思想**：为每个 symbol 设定 owner 策略（或优先级）；只有 owner 的信号能改变净持仓；其他策略信号只记录不执行（或只能减仓不能反手）。反向信号处理：若非 owner 发出反向信号，仅产生“建议退出事件”，由 owner/人工决策。

- **优点**：实现最简单、风险最小；可有效避免“策略互相打架”。  
- **缺点**：并不真正支持“多策略同时参与同一资产”；研究/对比多策略效果受限。

### 推荐方案与理由

**推荐默认采用方案 A（净目标聚合）**，并为未来演进预留向方案 B 过渡的接口（例如 Exit Engine 内部支持可选 `lot_mode`）。推荐原因：

- 与多 Alpha/组合构建的成熟实践一致（QuantConnect 文档明确支持多个 Alpha outputs 的目标组合构建）。citeturn3search1turn3search8turn3search16  
- 与 risk 服务“以账户净持仓为执行对象”的特点一致，落地成本与风险最小。fileciteturn65file5L1-L1  
- 绩效归因可以先用策略订单/信号标签近似，再逐步引入 lot 分解，不阻塞“退出统一”这个主目标。

---

## 分阶段开发计划与逐文件修改清单

> 说明：时间估算为“工程日（天）”，假设 1–2 名后端 + 1 名前端并行；若只有 1 人则按比例上调。每阶段都包含灰度开关与回退路径，确保在实盘风险可控。

### 阶段一：禁止 guardrail 主动平仓 + 策略退出路径收口

**目标**：确保“guardrail 仅作为开仓门槛/限制”，并初步保证 DOM/candle 策略不再在策略进程内主动触发 exit 下单；退出统一交给 risk 服务（先用现有 rule 能力兜底）。fileciteturn62file0L1-L1 fileciteturn65file4L1-L1  

**可交付物**：  
- guardrails 不再生成任何退出订单；  
- 策略侧“close_position/exit order”路径关闭（保留信号输出）；  
- risk 服务规则同步仍能实现基础止损/止盈（固定 offset/price、已有 trailing/ATR 参数先保持）。fileciteturn60file1L1-L1  

**灰度/回退**：  
- Feature flag：`EXIT_ENGINE_ENABLED=false` 时允许旧行为；  
- 关键开关：`GUARDRAILS_EXIT_DISABLED=true`（默认 true）；回退时恢复旧 guardrails position management（仅用于紧急）。  

**时间估计**：3–5 天。

| 子系统 | 文件 | 修改类型 | 变更内容摘要 | API/消息流影响 | 测试迁移 |
|---|---|---|---|---|---|
| 后端-策略 | `src/strategy/guardrails.py` fileciteturn62file0L1-L1 | 逻辑重构 | 删除/禁用 `_build_position_management_orders()` 及其入口；`filter_orders()` 只过滤 entry，不再合成 exit；保留手动锁/冷却/数据质量/时间窗/点差/深度门槛 | 无新增；减少策略→orders 的 exit 单流量 | 更新/新增单测 `tests/test_strategy_guardrails.py` fileciteturn62file3L1-L1：断言不会生成退出单 |
| 后端-策略 | `src/strategies/dom_momentum_strategy.py` fileciteturn63file0L1-L1 | 行为收口 | 移除 `_check_and_execute_exit_dom()` 的下单路径；删除“exit_mode 下抑制反向信号”的 return；反向信号改为 emit intent 给 Exit Engine（先落地为事件发布） | 新增 `strategy.intent`（或现有 channel 扩展）消息 | 新增测试：反向信号出现时不会直接生成 close order |
| 后端-策略 | `src/strategies/candle.py` fileciteturn60file18L1-L1 | 行为收口 | 默认 `use_risk_service_exit=True`；策略侧 base-exit 逻辑开关关闭（或改为仅同步 exit plan） | 无或仅同步消息 | 新增测试：candle 策略不会直接触发 exit 下单 |
| 后端-执行 | `src/strategy/orders_client.py` fileciteturn52file0L1-L1 | 规则调整 | 将 `_is_exit_intent()` 检出的“反向信号”不直接走订单执行通道（阶段一可仅记录并发布 intent），避免策略侧退出 | 发布 `strategy.intent` 事件 | 单测覆盖：exit intent 被拦截并发布 |
| 后端-risk | `src/risk_service/service.py` fileciteturn65file4L1-L1 | 最小增强 | 增加接收/记录 strategy intents 的入口（可先内存），用于后续 Exit Engine 评估；仍由现有 RiskEngine handling 基础退出规则 | 新增 `/api/risk/intents`（可选，阶段一可先 WS/Redis） | 新增测试：intent 入库/缓存 |

### 阶段二：Exit Engine MVP（反向信号退出 + 分批止盈/止损分离）

**目标**：在 risk 服务内实现 Exit Engine MVP：  
- Exit Engine 独立订阅市场数据（至少 ticker + positions；逐步加 DOM/bar）；fileciteturn65file5L1-L1  
- 支持“策略反向信号→Exit Engine 决策退出/反手”；  
- 支持止损/止盈分离配置；  
- 支持按比例分批退出（例如止损全仓固定价，止盈以 ATR 浮动分两段：先出 50%，再更新剩余仓位 SL/TP）。  

**可交付物**：  
- 新 `ExitPlan` 数据结构（JSON schema）；  
- risk 服务可对每个 `(account, symbol)` 维护 `ExitRuntimeState` 并执行分批；  
- 前端 risk 页面可展示 Exit Engine 状态与最近退出动作。fileciteturn58file4L1-L1  

**灰度/回退**：  
- `EXIT_ENGINE_ENABLED` 开关：仅对指定 symbol/策略启用；  
- 若 Exit Engine 异常，fallback 到现有 RiskRule 的固定 stop/tp（不启用分批）。  

**时间估计**：5–8 天。

| 子系统 | 文件 | 修改类型 | 变更内容摘要 | DB/配置变更 | API/消息流影响 |
|---|---|---|---|---|---|
| 后端-risk | `src/risk/models.py` fileciteturn60file1L1-L1 | schema 扩展 | 为 `RiskRule` 增加可选 `exit_plan`（JSON）或新增 `ExitPlan` 模型；表达：SL 全仓、TP 分批、ATR 参数、反向信号处理策略 | 需要 DB 增加 `risk_rules.exit_plan_json` 或新增表 `exit_plans` | risk_service API 支持读写 |
| 后端-risk | `src/risk_service/service.py` fileciteturn65file4L1-L1 | 新模块/逻辑 | 新增 `ExitEngine`：接收 intents + positions + market data；评估并发出 close/reduce/flip；实现幂等锁与 cooldown；产出审计事件 | 新增 `exit_engine_state`（Redis 或 DB） | 新增 `/api/risk/exit/plans`、`/api/risk/exit/state`；WS 增加 `exit.alert/exit.metric` 或复用 `risk.*` |
| 后端-risk | `src/risk_service/subscribers.py` fileciteturn65file5L1-L1 | 订阅增强 | 增加 DOM/bar 订阅（按 symbol 动态）并把数据喂给 ExitEngine；缺失时降级用 ticker | 配置：bar timeframe、DOM channel | 新增 `market.dom`/`market.bar` 订阅 |
| 后端-策略 | `src/strategy/resources.py` fileciteturn62file2L1-L1 | 同步增强 | 同步 ExitPlan（含 ATR 参数、分批 TP 规则、风控阈值）到 risk service；策略不再携带 guardrails partial TP 配置 | 增加策略配置项：exit_plan | strategy→risk API 调用 |
| 前端 | `frontend/src/services/riskApi.ts` 等（由 doc 指引）fileciteturn58file4L1-L1 | UI 扩展 | 新增 ExitPlan/ExitState 的 API 映射、面板展示、事件列表筛选 | 无 | 影响 `/api/risk/*` 的响应结构与页面展示 |

### 阶段三：完整统一与多策略冲突处理（净目标聚合 + ATR 自建 + 回测工具链）

**目标**：  
- Exit Engine 完整接管所有策略退出；  
- 多策略冲突处理落地（默认方案 A），并可选启用其他方案；citeturn3search1turn3search16  
- ATR 计算严格统一（candle：用 bar；DOM：micro-bar）；  
- 完善回测/仿真：对照组、统计模板、可视化、稳定性与延迟指标；  
- 风险规则（最大持仓/浮亏时长/最大浮亏金额）从策略侧逐步迁移到 risk 服务 Exit Engine（或在策略侧仅保留“安全阻拦”，以 risk 为准）。fileciteturn54file1L1-L1  

**可交付物**：  
- 多策略 target 聚合与归因日志；  
- 完整回测/仿真脚本与报表模板；fileciteturn60file15L1-L1  
- 文档：Exit Engine 参数说明、调参建议、故障应急手册。  

**灰度/回退**：  
- 逐 symbol、逐策略启用；  
- 支持“仅退出接管、开仓仍由策略下单”与“开仓也走 risk（可选）”两种模式切换。

**时间估计**：6–10 天。

| 子系统 | 文件/模块 | 修改类型 | 变更内容摘要 | 测试/回归重点 |
|---|---|---|---|---|
| 多策略聚合 | risk_service 新增 `intent_store`/`aggregator` | 新功能 | 为每个 `(symbol, account)` 聚合多个策略 intent → `net_target_position`；支持策略权重/置信度/过期（TTL） | 并发一致性、过期策略处理、净仓位对齐 |
| ATR/Bar | risk_service 新增 `bar_builder` | 新功能 | DOM micro-bar（秒级聚合）+ candle bar 订阅统一 ATR；暴露 `last_atr` 与 `atr_stale` | 数据缺失、断线、时间对齐 |
| Orders 编排 | risk_service 下单层 | 强化 | 支持“分批 TP + remainder trailing”与 bracket/OCO 模拟（必要时） | 重复下单、滑点、部分成交处理 |
| 前端可观测性 | risk 页面组件 | 强化 | 展示 Exit state：tp1_done、mfe/mae、last_atr、last_exit_sent_at；事件可按 symbol/策略过滤 | WS/HTTP 回退一致性fileciteturn58file4L1-L1 |
| 测试与仿真 | `scripts/run/simulate_strategies.py` fileciteturn60file15L1-L1 | 强化 | 新增对照组运行参数、输出指标、图表建议导出 | 指标一致性、回测速度、可重复性 |

---

## 关键逻辑示例：Exit Engine 评估循环、分批下单、ATR 与 micro-bar

> 以下为示意性 Python 伪码/片段（与仓库真实类名可在落地时对齐），重点展示核心结构与并发控制思路。

### Exit Engine 核心评估循环（事件驱动 + 幂等）

```python
class ExitEngine:
    def __init__(self, state_store, orders_client, market_store, intent_store, lock):
        self.state_store = state_store          # runtime state (tp1_done, mfe, mae...)
        self.orders = orders_client
        self.market = market_store              # ticker/dom/bar
        self.intents = intent_store             # per-strategy intents (target positions)
        self.lock = lock                        # distributed lock (redis)

    async def on_market_or_position_update(self, account: str, symbol: str):
        # 1) Load current net position
        pos = self.state_store.get_position(account, symbol)  # qty, avg_entry, pnl...
        if abs(pos.qty) < 1e-9:
            self.state_store.clear_exit_state(account, symbol)
            return

        # 2) Compute latest ATR + reference price (bid/ask/mid)
        px = self.market.get_best_price(symbol)  # prefer bid/ask; fallback mid/last
        atr = self.market.get_atr(symbol)        # computed from bar or micro-bar
        plan = self.state_store.get_exit_plan(account, symbol)  # merged plan/config
        intent = self.intents.get_aggregated_target(account, symbol)  # net target

        # 3) Build evaluation context + update MFE/MAE
        st = self.state_store.get_runtime_state(account, symbol)
        st.update_mfe_mae(px, atr)

        # 4) Determine action by priority
        action = self._decide_action(pos, px, atr, plan, intent, st)

        if action is None:
            self.state_store.save_runtime_state(account, symbol, st)
            return

        # 5) Acquire lock to avoid concurrent exits
        lock_key = f"exit:{account}:{symbol}"
        if not await self.lock.try_acquire(lock_key, ttl_seconds=5):
            return

        try:
            # 6) Dedup/cooldown
            if st.last_exit_sent_at and (now() - st.last_exit_sent_at).seconds < plan.cooldown_seconds:
                return

            # 7) Submit market reduce/close order (reduce_only)
            await self.orders.submit(action.to_order_request())
            st.last_exit_sent_at = now()
            st.last_exit_action = action.code

            # 8) If partial TP executed, mutate plan for remainder (new TP/SL)
            if action.code == "tp1_partial":
                st.tp1_done = True
                self._mutate_remainder_plan(plan, pos, px, atr, st)
                self.state_store.save_exit_plan(account, symbol, plan)

            self.state_store.save_runtime_state(account, symbol, st)
        finally:
            await self.lock.release(lock_key)
```

### 分批止盈 + 止损全仓固定价（示例决策）

```python
def decide_tp_sl(pos, px, atr, plan, st):
    direction = 1 if pos.qty > 0 else -1
    sl_price = plan.stop_loss.fixed_price  # full close
    if sl_price is not None:
        if direction > 0 and px <= sl_price:
            return Action.close_all("sl_hit")
        if direction < 0 and px >= sl_price:
            return Action.close_all("sl_hit")

    # Take-profit ladder by ATR
    # Example: TP1 at entry + 1.2*ATR => exit 50%
    if not st.tp1_done:
        tp1 = pos.entry + direction * plan.tp1.atr_mult * atr
        if (direction > 0 and px >= tp1) or (direction < 0 and px <= tp1):
            return Action.reduce("tp1_partial", fraction=0.5)

    # Remainder trailing stop uses ATR
    trail = st.mfe_price - direction * plan.trailing.atr_mult * atr
    if direction > 0 and px <= trail:
        return Action.close_all("trail_hit")
    if direction < 0 and px >= trail:
        return Action.close_all("trail_hit")

    return None
```

### ATR 计算与 bar 聚合：DOM micro-bar

```python
class MicroBarBuilder:
    def __init__(self, bar_seconds: int):
        self.bar_seconds = bar_seconds
        self.current = None  # {start_ts, open, high, low, close}
        self.prev_close = None

    def on_tick(self, ts: float, mid_price: float) -> tuple[dict, float] | None:
        bucket = int(ts // self.bar_seconds) * self.bar_seconds
        if self.current is None or self.current["start_ts"] != bucket:
            finished = self.current
            self.current = {"start_ts": bucket, "open": mid_price, "high": mid_price,
                            "low": mid_price, "close": mid_price}
            if finished is not None:
                return finished  # emit finished bar
            return None

        self.current["high"] = max(self.current["high"], mid_price)
        self.current["low"] = min(self.current["low"], mid_price)
        self.current["close"] = mid_price
        return None


class WilderATR:
    def __init__(self, period: int):
        self.n = period
        self.atr = None
        self.prev_close = None

    def on_bar(self, high: float, low: float, close: float) -> float | None:
        if self.prev_close is None:
            self.prev_close = close
            return None

        tr = max(high - low, abs(high - self.prev_close), abs(low - self.prev_close))
        if self.atr is None:
            # warm-up: could use SMA of first n TRs; simplified here
            self.atr = tr
        else:
            self.atr = (self.atr * (self.n - 1) + tr) / self.n

        self.prev_close = close
        return self.atr
```

---

## 回测与仿真验证设计

### 验证目标与对照组设计

1) **验证 guardrail 仅作为开仓限制**  
- **实验组**：`GUARDRAILS_EXIT_DISABLED=true`，guardrails 仅过滤 entry，不生成任何退出订单；fileciteturn62file0L1-L1  
- **对照组**：旧 guardrails 行为（会生成 adaptive SL/TP、partial TP、time stop）。  
- **验证手段**：统计 orders service 中“来源/notes/metadata”是否出现 `Guardrails-Exit` 或 `dom_guardrails_*` reason；实验组应为 0。  

2) **验证 Exit Engine 分批止盈 + ATR 动态止损的效果**  
- **对照组 A**：固定止盈止损（例如固定 RR 或固定 offset），不分批；  
- **实验组 B**：止损全仓固定（或 ATR*X），止盈分两段（TP1 50%，剩余 trailing 或二段 TP），TP/SL 分离；  
- **实验组 C（可选）**：加入“反向信号优先平仓”，比较 flip/不 flip 对回吐率与胜率影响。  

3) **多策略冲突验证**（同资产两个策略：DOM + candle）  
- 对实现“净目标聚合”的 Exit Engine：构造相同时间窗下两个策略的 intent 冲突（一个 long，一个 short），期望净目标 = 0 或按权重净出；并验证不会出现重复反复平仓（churn）。参考 QuantConnect 多 Alpha 框架对 active insights 的聚合思路。citeturn3search1turn3search16  

### 回测样本与区间建议

用户未指定样本，建议采用“跨波动期”的常见组合以减少过拟合：

- **近 3 年**（约 2023–2026，覆盖不同宏观环境与波动制度）  
- **近 5 年**（约 2021–2026，包含极端波动与平稳期）  
- 每个区间再切分：高波动子区间 / 低波动子区间（以 ATR 分位数或 VIX/标的波动率替代）  
ATR 的周期与意义可参考 TradingView 的官方说明（ATR 衡量波动而非方向）。citeturn4search9  

### 性能与风控指标建议（统一口径）

核心建议指标（建议都按“全量交易 + 分策略/分标的”分组统计）：

- 收益：累计收益、年化（CAGR）、收益/风险比（Sharpe/Sortino）  
- 风控：最大回撤（MDD）、Calmar、尾部损失分布（p5/p1）  
- 交易质量：胜率、盈亏比、期望（expectancy）、平均持仓时长、交易次数  
- Exit 质量（本次重构重点）：  
  - **MFE/MAE 分布**（以 ATR 归一化：`MFE_ATR = MFE / ATR_entry`）  
  - **回吐率**：`(MFE - Realized) / MFE`（越低越好）  
  - 分批 TP 命中率：TP1 命中比例、TP2 命中比例、TP1 后止损被触发比例  
  - 反向信号处理：反向信号到达→退出动作延迟（ms/秒）、是否发生 churn（短时间反复开平）  

### 统计对比表格模板（可直接用于报告/Notebook）

| 实验 | 区间 | 标的 | 策略组合 | 交易数 | 胜率 | 盈亏比 | CAGR | Sharpe | MDD | Avg Hold | MFE_ATR(均值/中位) | MAE_ATR(均值/中位) | 回吐率(均值) | TP1命中率 | TP2命中率 | churn次数 |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---:|---:|---:|---:|
| Baseline 固定RR | 2021–2026 | ES/MNQ… | DOM+candle | | | | | | | | | | | | | |
| ExitEngine 分批TP+ATR | 2021–2026 | ES/MNQ… | DOM+candle | | | | | | | | | | | | | |

### 可视化建议（用于快速判断改动是否有效）

- **收益曲线（含对照组叠图）**：累计收益 + 回撤曲线  
- **Trade duration 分布**：分批 TP 是否让“好交易更久、坏交易更短”  
- **MFE/MAE 散点图**：横轴 MFE_ATR，纵轴 Realized_ATR；观察回吐是否下降  
- **Exit 触发瀑布图**：按 reason_code 统计退出来源（SL/TP1/Trail/HardRisk/Reverse）  
- **churn 检测图**：同 symbol 在短窗口（如 5min）内的开平次数时间序列  

---

## 参考资料与优先检索来源

### 仓库内优先检索（建议按此顺序）

1) guardrails / runner / resources（确定“退出在哪里发生、如何拦截”）  
- `src/strategy/guardrails.py` fileciteturn62file0L1-L1  
- `src/strategy/runner.py` fileciteturn62file1L1-L1  
- `src/strategy/resources.py` fileciteturn62file2L1-L1  

2) strategies（DOM/candle 的信号产生与退出路径）  
- `src/strategies/dom_momentum_strategy.py` fileciteturn63file0L1-L1  
- `src/strategies/candle.py` fileciteturn60file18L1-L1  

3) risk service / risk engine（Exit Engine 落点）  
- `docs/risk_service/risk_service_engine.md` fileciteturn65file0L1-L1  
- `src/risk_service/service.py` fileciteturn65file4L1-L1  
- `src/risk/models.py` fileciteturn60file1L1-L1  
- `src/risk/engine.py` fileciteturn60file10L1-L1  

4) 前端 risk 面板与 WS/HTTP 回退机制（Exit 状态展示）  
- `docs/risk_service/risk_service_frontend.md` fileciteturn58file4L1-L1  

### 外部高质量资料（优先官方/原始/中文）

- ATR 定义与计算：TradingView 官方中文支持文档（含历史与计算方式）citeturn4search9；维基百科对 ATR/Wilder 的引用citeturn4search38turn4search41；NinjaTrader 对 ATR 的指标说明（含 Wilder 平滑）citeturn3search11  
- 多策略/多信号聚合为目标持仓（Multi-Alpha/Portfolio Construction）：QuantConnect 官方文档（多 Alpha、组合构建模型与权重/置信度聚合）citeturn3search1turn3search8turn3search16  
- bracket/OCO/退出策略工具（用于理解“止盈/止损互斥、分批退出”在交易终端的常见实现）：  
  - Interactive Brokers 的 exit strategy / attached orders / bracket 说明citeturn5search1turn5search5turn5search9  
  - NinjaTrader 的 ATM/多目标/自动追踪止损机制说明citeturn5search0turn5search12  
  - Topstep Auto-OCO brackets 的“每次 entry 独立 bracket”说明（为方案 B 提供参照）citeturn5search2  
  - 开源交易库 Lumibot 对 OCO/OTO/Bracket 的接口描述（实现层参照）citeturn5search11