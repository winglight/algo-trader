# 基于 winglight/algo-trader 的 DOM 策略自动化增强方案

> Deprecated with Broker Runner V1: Broker Runner V1 does not support DOM market depth.
> DOM-based strategies are incompatible with the broker runner path and must not
> rely on simulated DOM, placeholder DOM snapshots, or background retry loops.
> Keep this document only as legacy design/reference material until a future
> broker runner version explicitly restores DOM capability.

> 实施进度、默认配置、操作步骤与人工验证流程请见：`docs/strategy/dom_upgrade_execution_guide.md`。

## 执行摘要

本报告基于你提供的约束（DOM 策略无 K 线，仅有 ticker / L2；目标是“交易全自动化”）与对仓库中策略服务、DOM 策略、订单与风控链路的代码阅读，提出一套**适用于所有 DOM 策略**的、**可配置 / 可分阶段落地**的增强方案，将你之前提出的 A-H（FSM、时段/波动准入、手动平仓冷却、信号重置、tick-vol 自适应 SL/TP、分批止盈、进展检查、data_quality 健康度、意图层命令）融入现有策略服务代码，形成可开关的“工具包”。

关键结论与落地路径如下：

- 现有仓库已具备：DOM 订阅与健康检查（DOMSubscriptionStrategy）、策略运行循环（StrategyRunner）、策略下单执行器与退出冷却（StrategyOrderExecutor）、风控管理器（StrategyRiskManager）、DOM 策略内置的 exit 触发（dom_momentum / dom_structure 的 `_check_and_execute_exit_dom`），以及较完善的 telemetry 记录框架（DOM runtime telemetry）。这些为 A-H 提供了明确的“插拔点”。
- 你观察到的三个问题，本质分别对应：
  - **低波动时段入场质量差** → 需要“入场准入（时段 + 波动 + 深度/价差 + data_quality）”并能统一应用到所有 DOM 策略；
  - **手动平仓导致反向快速开仓** → 需要“外部意图/人工干预”成为系统的一等公民：识别 manual fills → FSM 进入冷却/锁定 → 信号重置与去抖；
  - **持仓太久触发风控退出** → 需要在策略层面加入“进展检查（progress check）+ 自适应退出（tick-vol SL/TP、可选分批止盈）”，让退出更符合交易逻辑而不是被动触发风险阈值。
- 分阶段建议：
  - **MVP（优先级 P0）**：FSM + 入场准入 + 手动平仓冷却 + 信号重置 + data_quality 打分/熔断（只阻止新开仓，保留退出）；并完善审计/日志/回放数据结构。
  - **阶段二（P0/P1）**：tick-vol 自适应 SL/TP + 进展检查 + 可选分批止盈（以 reduce-only 订单实现，或与 exit rule 同步）。
  - **阶段三（P1）**：意图层 API/命令体系（替代手动下单），完整回放“交易生命周期 + 人工意图回放”，并可热切换 feature flags。

关于 microstructure 依据：高频价格变动在短时间尺度常与订单簿事件相关，**OFI（Order Flow Imbalance）**在文献中被定义为最优买卖价档的供需不平衡，并呈现与价格变动的线性关系且与深度相关，这支持“用 L2 / DOM 特征建立入场与波动门控、并用深度归一化特征降低跨时段漂移”的设计。citeturn0search2turn0search1 同时，学术研究普遍观察到日内波动存在明显的时段结构（开盘/收盘附近更高），这支持“按时段做准入/策略模式切换”。citeturn0search9

## 代码现状与将要修改或扩展的文件清单

下面先给出**需要改动/扩展的具体文件路径清单**（按职责分组），并标注建议修改的类/函数（满足你要求的“文件名 + 函数/接口级别定位”；行号因本次读取方式无法可靠固定，建议以函数名为准在 IDE 中定位）。

### 策略运行与订单执行链路

- `src/strategy/runner.py`
  - 重点对象：`StrategyRunner`
  - 插拔点：`handle_market_event()`、`_process_market_event()`、`_evaluate_exit_targets()`、`set_order_handler()`
  - 建议改动：在 runner 侧引入 “Guardrails / FSM supervisor”，对 **market event → StrategySignal → order batch** 做统一过滤、状态推进与审计记录（而不是分别修改每个 DOM 策略）。

- `src/strategy/orders_client.py`
  - 重点对象：`StrategyOrderExecutor.handle_orders()`、`StrategyOrderExecutor._passes_risk()`、`OrdersEventBridge._handle_fill()`、`OrdersEventBridge._handle_status()`
  - 已有能力（可复用）：exit 冷却与 flat-position guard（`EXIT_COOLDOWN_*`、`EXIT_FLAT_POSITION_*`），并且支持 Redis 去重 key（`_acquire_exit_cooldown`）。
  - 建议改动：
    - 在 `handle_orders()` 提交前插入“Guardrails 决策”（允许/拒绝/延迟/转为 reduce-only）；
    - 在 `OrdersEventBridge._handle_fill()` 增强：识别“非策略来源（manual）”的成交/仓位变化 → 生成 `intent.manual_flatten_detected` 审计事件 → 推进 FSM 进入“手动冷却/锁定”并触发 signal reset；
    - 在 `_handle_status()` 补采集订单来源字段（若下游事件 payload 有 `order_source`/`invoker_type` 等），为回放与审计提供数据。

### 风控管理器与保护性退出

- `src/risk/strategy_manager.py`
  - 重点对象：`StrategyRiskManager.assess_order()`、`StrategyRiskManager.record_execution()`
  - 已有能力：按策略配置的 `max_unrealized_loss`、`stop_timeout`（超长亏损时间）、`schedule` 等触发 stop handler；并提供 `current_state()` 供策略/runner 查询。
  - 建议改动（MVP 尽量少动）：不改变现有风控语义，只新增“与 FSM/Guardrails 的接口点”（例如：当 progress check 触发主动退出时，记录 reason 并避免风险 stop 重复触发）。

### DOM 订阅与 data_quality 基座

- `src/strategies/dom.py`
  - 重点对象：`DOMSubscriptionStrategy._run_listener()`、`DomStreamHealthMixin._verify_dom_stream_health()`、`_build_dom_event()`
  - 已有能力：DOM 订阅健康检查、no_data 刷新、listener inactivity watchdog。
  - 建议改动：
    - 在 `_build_dom_event()` 或 listener 内部新增 data_quality 计算器并附加到 event（例如：`event["data_quality"]`、`event["stream_lag_ms"]`、`event["dom_rate_hz"]`）；
    - 扩展 `recover_streams()`：当 data_quality 降为 RED 时，可配置触发自动恢复流程（重启 listener / 刷新订阅），并把恢复动作写入审计流。

- `src/strategy/dom_service.py`
  - 重点对象：`RedisDomService.listen()`、`register_listener()`、`unregister_listener()`
  - 建议改动：补充“DOM 服务侧的观测字段”（最后消息时间、消息速率、订阅/反序列化错误计数），为 data_quality 与回放提供更干净的来源指标（尤其当策略通过 service listener 接收 DOM，而非 Redis pubsub）。

### DOM 策略实现（最小侵入式适配）

- `src/strategies/dom_momentum_strategy.py`
  - 重点对象：`on_market_event()`、`generate_orders()`、`_check_and_execute_exit_dom()`
  - 已有能力：基于 mid-price 的自适应阈值（`AdaptiveThresholdState`）、策略内 exit dispatch（当 `use_risk_service_exit=False`）、以及“对手仓位时的 close_position 逻辑”。
  - 建议改动：把“入场准入 / 冷却 / 信号重置 / progress check / adaptive SLTP”等统一逻辑迁移到 Guardrails（或通过策略基类 hook 接入），减少策略内重复与差异。

- `src/strategies/dom_structure_strategy.py`
  - 重点对象：`_on_dom_snapshot()`、`generate_orders()`、`_check_and_execute_exit_dom()`、`record_trade_result()`
  - 已有能力：结构窗口、OFI/OBI/stacking 等指标、可选阈值模型、节流与信号频率控制、loss streak breaker。
  - 建议改动：保留策略特有的“结构信号生成”，但把“交易生命周期管理（FSM）与通用退出管理”从策略中抽离，统一由工具包处理。

### 配置、指令、日志审计、回放模块（策略服务侧）

- `src/strategy_service/application.py`
  - 建议改动：在 StrategyServiceResources 构建阶段注入 Guardrails/FSM supervisor；增加事件发布（audit channel）；统一把 feature flags 注入到 runner / executor。

- `src/common/service_channels.py`
  - 建议改动：新增 intent/audit/replay 所需 channel（例如 `strategy.intent`、`strategy.audit`、`strategy.lifecycle`），保持与现有 `market.dom`、`strategy.status`、`risk.alert` 的命名风格一致。

- `src/strategy_service/strategy_command_service.py`（仓库中已有该文件）
  - 建议改动：扩展为“意图层命令处理器”（pause/resume/flatten/lockout/reset 等），命令落 Redis + 审计，并可在 playback 中回放。

- 回放模块（仓库中已有 `src/strategy_service/playback_orchestrator.py` 及文档 `docs/strategy_service/strategy_service_playback.md`）
  - 建议改动：把 intent 与 FSM 事件纳入可回放流；为 DOM-only 策略记录足够的 “ticker/L2 摘要 + 决策输出”。

> 说明：本次重点阅读了 DOM 基类、runner、orders_client、risk manager、两类 DOM 策略。其它路由/回放/配置文件虽在仓库中存在，但未逐行展开；下面设计会明确接口与数据契约，使工程师可在对应模块实现落地。

## 统一工具包设计

这一部分给出按功能聚合的设计：FSM 维护、开仓准入、平仓/冷却、进展检查与自动止损、data_quality、意图层 API/命令。每项包含：目标、接口、数据结构、伪代码/算法、配置项、回退策略、测试要点。设计强调“DOM-only（无 K 线）”。

### FSM 维护

**目标**

- 为每个 DOM 策略实例（建议维度：`strategy_id + symbol + account`）维护一个可序列化的状态机，解决：
  - “退出后暂停/冷却”与“手动平仓后反向迅速开仓”的一致性；
  - 把“策略信号”和“交易生命周期”解耦，使策略仅负责产生信号候选，FSM 负责是否允许执行；
  - 让 replay 可以复原“当时为什么被阻止/为什么退出”。

**接口定义（建议新增模块）**

新增：`src/strategy/guardrails/`（或 `src/strategy/dom_guardrails/`）：

```python
# 仅示意接口（不要求与现有风格完全一致）
@dataclass
class GuardrailsDecision:
    permitted: bool
    action: str  # ALLOW | BLOCK | DEFER | CONVERT_TO_REDUCE_ONLY
    reason_code: str
    reason: str
    details: dict

class StrategyLifecycleFSM:
    def on_market_event(self, event: Mapping[str, Any]) -> None: ...
    def on_intent(self, intent: Mapping[str, Any]) -> None: ...
    def on_order_submitted(self, order: Mapping[str, Any], response: Mapping[str, Any]) -> None: ...
    def on_fill(self, fill: Mapping[str, Any]) -> None: ...
    def evaluate_entry(self, candidate_order: Mapping[str, Any], *, now: datetime) -> GuardrailsDecision: ...
    def evaluate_exit(self, *, now: datetime) -> GuardrailsDecision: ...
```

**数据结构变更（建议）**

- 新增 `TradeEpisode`（可持久化到 Redis/DB，MVP 可只 Redis）：
  - `episode_id`（UUID）
  - `strategy_id`/`strategy_name`/`symbol`/`account`
  - `state`（FSM 当前状态）
  - `entry_time`/`entry_price`/`direction`/`qty`
  - `stop_ticks`/`tp_ticks`/`rr`（若启用 adaptive SLTP）
  - `mfe_ticks`/`mae_ticks`/`last_price`/`last_event_ts`
  - `last_intent`（用于解释行为）
  - `cooldown_until`、`manual_lock_until`
  - `data_quality_snapshot`

**核心状态机（建议）**

- `IDLE`：无仓位、可等待信号  
- `ENTRY_BLOCKED`：因准入条件不满足（时段/波动/data_quality）阻止入场  
- `ENTERING`：已提交入场订单，等待成交确认  
- `IN_POSITION`：持仓中（由 fills/risk_state 驱动确认）  
- `EXITING`：已触发退出（策略退出/进展检查/风险 stop）  
- `COOLDOWN`：退出后冷却期（避免立即反向或频繁交易）  
- `MANUAL_LOCKOUT`：检测到外部手动干预（manual flatten / 非策略成交），进入更强的锁定与信号重置  
- `SUSPENDED`：data_quality 长期 RED 或风控要求暂停，只允许退出与恢复命令  

**状态机图（mermaid）**

```mermaid
stateDiagram-v2
  [*] --> IDLE
  IDLE --> ENTRY_BLOCKED: gate_fail (time/vol/quality)
  ENTRY_BLOCKED --> IDLE: gate_ok
  IDLE --> ENTERING: order_submit(entry)
  ENTERING --> IN_POSITION: fill_open
  ENTERING --> IDLE: rejected/cancelled
  IN_POSITION --> EXITING: exit_trigger(tp/sl/progress/risk/intent_flatten)
  EXITING --> COOLDOWN: fill_flat
  COOLDOWN --> IDLE: cooldown_expired
  IN_POSITION --> MANUAL_LOCKOUT: manual_fill_detected
  IDLE --> MANUAL_LOCKOUT: manual_fill_detected
  MANUAL_LOCKOUT --> COOLDOWN: lockout_expired
  IDLE --> SUSPENDED: quality_red_long / intent_pause
  IN_POSITION --> SUSPENDED: quality_red_long (configurable)
  SUSPENDED --> IDLE: intent_resume / quality_recovered
```

**回退策略**

- MVP：FSM 仅做“准入/冷却/锁定”的控制，不改变策略内部信号逻辑；关闭 feature flag 时完全回到现状。
- FSM 状态存储失败时：降级到内存 FSM（last resort），并记录 `fsm.storage_degraded` 审计事件。

**测试要点**

- 单测：FSM 状态转移表覆盖（每个事件对每个状态的转换）。
- 集成：模拟 fill 流（strategy fill / manual fill）验证进入 MANUAL_LOCKOUT 与 cooldown。
- 回放：同一段 DOM 流在启用/关闭 FSM 时的行为一致性（除预期 gating 差异）。

### 开仓风控与准入（时段/波动/深度/data_quality）

**目标**

解决你第 1 条发现：开盘前（尤其美东 7 点前）波动小，固定 RR 的止盈难达成，最终亏损退出。核心是把“是否允许开仓”从策略信号中剥离出来，成为通用准入层。

**依据与启发**

- 订单簿事件研究表明，短时间尺度价格变化与订单流不平衡（OFI）关系显著，并且该关系与市场深度有关（深度越小，同样 OFI 的价格冲击越大）。这支持“准入时同时考虑波动与深度，并对指标做深度归一化”。citeturn0search2turn0search1
- 日内波动呈现明显时段结构（开盘与收盘附近更高），支持做时段准入或按时段切换参数。citeturn0search9

**接口定义**

- `EntryAdmissionGate.evaluate(event, features, now) -> (pass/fail, reason, details)`
- Guardrails 在“策略产出订单候选”后调用 gate（不要求策略实现）。

**算法与伪代码（DOM-only）**

- 输入：`event`（DOM/ticker）、`features`（rolling vol、spread、depth、data_quality）、当前时间 `now`。
- 输出：允许/拒绝 + reason_code。

伪代码：

```text
if intent.pause_entry: BLOCK(intent_pause)
if fsm.state in {COOLDOWN, MANUAL_LOCKOUT, EXITING, ENTERING, SUSPENDED}: BLOCK(state_guard)

# 时段准入：按 exchange_tz 的 allowed_windows 判断
if now not in allowed_time_windows: BLOCK(time_window)

# data_quality 门控：如果 RED -> BLOCK 或 SUSPEND（可配置）
if dq.status == RED: BLOCK(data_quality_red)

# 波动门控：用 mid_price rolling std (ticks) 或 volatility_scale
if vol_ticks < min_entry_vol_ticks: BLOCK(low_volatility)

# 深度/价差门控（可选）
if spread_ticks > max_spread_ticks: BLOCK(wide_spread)
if total_depth < min_total_depth: BLOCK(thin_depth)

ALLOW
```

**配置项（默认值/范围）**

- `dom_guardrails.entry.enabled`: 默认 `false`（MVP 建议灰度开启）
- `dom_guardrails.entry.timezone`: 默认 `"America/New_York"`（未指定，建议默认值）
- `dom_guardrails.entry.allowed_windows`: 默认 `["07:00-16:00"]`（未指定，建议默认值；应支持多窗口与跨日）
- `dom_guardrails.entry.vol_window_seconds`: 默认 `30`（与部分策略的 volatility_window_seconds 对齐）
- `dom_guardrails.entry.min_entry_vol_ticks`: 默认 `0.8`（未指定，建议默认值；范围 0.0–10.0）
- `dom_guardrails.entry.max_spread_ticks`: 默认 `2.0`（未指定，建议默认值）
- `dom_guardrails.entry.min_total_depth`: 默认 `0.0`（与 dom_momentum 中的 `min_total_depth` 对齐）

**回退策略**

- 若缺少 mid_price：退化为不做 vol 门控，仅做时段/data_quality 门控，并记录 `entry_gate.vol_missing`。
- 若 timezone 配置缺失：用 UTC 计算但强烈告警（避免误挡）。

**测试要点**

- 单测：时间窗解析（跨日、多窗口）、timezone 转换。
- 回放：用 historical DOM 片段验证“7:00 ET 前不再开仓”。
- 端到端：模拟 data_quality=RED 时是否只阻止入场但不影响退出。

### 平仓条件、手动平仓冷却与信号重置

**目标**

解决你第 2 条发现：策略自动退出后会暂停，但手动平仓会导致策略快速反向开仓。要点是：把“手动”变成系统可识别的事件，并驱动 FSM/重置策略信号。

**关键插拔点（现有代码）**

- DOM 策略信号以 `StrategySignal` 队列形式缓存，`generate_orders()` 将其转为订单 payload（两类 DOM 策略均如此）。
- `StrategyOrderExecutor` 负责最终提交订单，并能通过 Redis 做 exit 冷却去重。
- `OrdersEventBridge` 能持续接收 fills 与 status，并更新 risk_manager 的仓位快照。

**设计：manual close 冷却（C）+ signal reset（D）**

- 在 `OrdersEventBridge._handle_fill()` 中识别“非策略来源成交”（manual fills）：
  - 如果 fill 的来源字段显示非 strategy（例如下游事件包含 `order_source != STRATEGY` 或 `invoker_type == user/ui`，或缺失 `strategy_id` 但影响了该策略监控的 symbol 仓位），则发出 `intent.manual_intervention`；
  - intent 被 Guardrails 接收后：FSM → `MANUAL_LOCKOUT`，设置 `manual_lock_until = now + manual_cooldown_seconds`；
  - 同时触发“信号重置”：调用策略提供的可选 hook（例如 `reset_signals()`），并重置 Guardrails 内部 persistence、last_trigger、exit_dispatched 等。

**信号重置的落地方式（最小侵入）**

- 方案 A（推荐）：在 `BaseStrategy` 增加可选方法 `reset_signals(reason: str)`，DOM 策略覆盖它：
  - `dom_momentum`: 清空 `_signals`，`_trigger_start_time=None`，`_exit_dispatched=False`，`_last_signal_time` 视情况保留（避免立刻重进）。
  - `dom_structure`: 清空 `_signals`，重置 `_cooldown_until`（延长），`_exit_dispatched=False`。
- 方案 B：Guardrails 直接访问策略内部字段（不推荐，耦合太高）。

**配置项**

- `dom_guardrails.manual.enabled`: 默认 `true`
- `dom_guardrails.manual.cooldown_seconds`: 默认 `300`（未指定，建议默认值；范围 0–3600）
- `dom_guardrails.cooldown.post_exit_seconds`: 默认 `30`（未指定，建议默认值；范围 0–600）
- `dom_guardrails.signal_reset.enabled`: 默认 `true`
- `dom_guardrails.signal_reset.reset_on`: 默认 `["exit", "manual_intervention", "risk_stop"]`

**回退策略**

- 若无法可靠识别 manual fills：仅对“仓位被动变为 0 且最近无策略 exit 订单提交记录”的情况推断为 manual（保守），并记录 `manual_detect.inferred=true`，避免误判。
- 若策略未实现 reset hook：仅重置 FSM 侧去抖缓存（仍可缓解反向快速开仓，但不彻底）。

**测试要点**

- 模拟：策略开仓 → 手动平仓 fill → 5 秒内出现同方向/反方向信号 → 应被 lockout 阻止。
- 冷却到期后：允许重新入场。
- 回放：manual intent 与后续阻止行为可重放一致。

### tick-vol 自适应 SL/TP、分批止盈与进展检查

**目标**

解决你第 3 条发现“持仓久了触发风控退出”，以及第 1 条“低波动导致难止盈”。核心是让退出逻辑更贴合 DOM/ticker 的现实波动结构，而不是固定 RR 在所有时段都一样。

#### tick-vol 自适应 SL/TP（E）

**做法**

- 用 DOM mid_price（或 ticker last/mid）计算 rolling 波动（ticks）：
  - `vol_ticks = std( Δmid_price / tick_size )`（窗口如 30 秒）
- 入场时根据 `vol_ticks` 决定止损距离：
  - `sl_ticks = clamp(k_sl * vol_ticks, min_sl_ticks, max_sl_ticks)`
  - `tp_ticks = rr * sl_ticks`（rr 默认 2.0，与现状一致）
- 在低波动时段：`vol_ticks` 小 → `sl_ticks` 触发下限 `min_sl_ticks`；同时 EntryGate 会因为 `vol_ticks < min_entry_vol_ticks` 阻止入场，从源头降低“止盈达不到”的交易。

**与现有 exit 机制的兼容**

两条路径（建议阶段二先做路径 1，路径 2 放阶段三）：

1) **本地退出监控（策略服务侧）**：沿用现有 DOM 策略的 `_check_and_execute_exit_dom()` 模式，但把 stop/tp 计算移到 Guardrails，并统一触发 `close_position + reduce_only` 订单（两种 DOM 策略当前都支持 close_position 转为 reduce-only MARKET）。
2) **风险服务 exit rule 同步**：如果你们现有部署依赖 risk service 执行止损止盈，则把 Guardrails 计算出的 `evaluated_stop_loss / take_profit` 写入订单 metadata，并由策略服务的“exit rule sync”在开仓后一次性创建规则；仅在波动 regime 变化显著时更新规则，避免频繁改写。

#### 分批止盈（F）

**做法（reduce-only 拆单）**

- 目标：在达到 1R 时先落袋一部分（如 50%），2R 全平；降低“久拖不决触发风控”的概率。
- 实现方式（不依赖 K 线）：
  - Guardrails 在 `IN_POSITION` 状态跟踪当前价格相对 entry 的 ticks；
  - 达到目标后生成 reduce-only 订单，数量按 `qty * fraction` 取整（期货合约需整数，剩余留到最后一笔）。

#### 进展检查（G）

**做法**

- `progress_grace_seconds` 内给市场“启动时间”；超过后若 MFE（最大有利变动）仍不足阈值，则主动退出。
- 同时支持最大持仓时间 `max_hold_seconds`，到期强制退出（比风险 stop 更可控）。

伪代码：

```text
if state != IN_POSITION: return

age = now - entry_time
mfe = max(mfe, (best_price - entry_price)*dir / tick_size)
mae = min(mae, (worst_price - entry_price)*dir / tick_size)

if age > max_hold_seconds: trigger_exit("time_stop")
elif age > progress_grace_seconds and mfe < min_progress_ticks:
     trigger_exit("no_progress")
elif trail_enabled and mfe >= trail_start_R and (mfe - current_profit_ticks) > trail_drawdown_ticks:
     trigger_exit("trailing_stop")
```

**配置项（默认值/范围）**

- `dom_guardrails.exit.adaptive_sltp.enabled`: 默认 `false`
- `dom_guardrails.exit.adaptive_sltp.k_sl`: 默认 `2.0`（范围 0.5–10）
- `dom_guardrails.exit.adaptive_sltp.min_sl_ticks`: 默认 `4`（未指定，建议默认值；范围 1–100）
- `dom_guardrails.exit.adaptive_sltp.max_sl_ticks`: 默认 `40`（未指定，建议默认值）
- `dom_guardrails.exit.rr`: 默认 `2.0`
- `dom_guardrails.exit.partial_tp.enabled`: 默认 `false`
- `dom_guardrails.exit.partial_tp.levels_R`: 默认 `[1.0, 2.0]`
- `dom_guardrails.exit.partial_tp.fractions`: 默认 `[0.5, 0.5]`
- `dom_guardrails.progress.enabled`: 默认 `false`
- `dom_guardrails.progress.grace_seconds`: 默认 `30`
- `dom_guardrails.progress.min_progress_ticks`: 默认 `2`
- `dom_guardrails.progress.max_hold_seconds`: 默认 `300`

**回退策略**

- 若 tick_size 缺失：以 price 绝对值阈值替代，并强提示配置 instrument->tick_size 映射（dom_structure 已内置 `_TICK_SIZES` 可复用）。
- 若价格缺失：放弃 progress check，仅保留风险 stop。

**测试要点**

- 造价序列：模拟低波动横盘 → 应触发 no_progress exit。
- 造价序列：快速冲到 1R → 部分止盈；再到 2R → 清仓。
- 与 risk_manager 并行：确保不会重复发 exit 订单（可利用现有 exit cooldown 机制）。

### data_quality 健康度（H）

**目标**

在 DOM-only 场景，数据质量直接决定信号质量。你们 `DOMSubscriptionStrategy` 已经有“订阅健康检查/刷新/重启 listener”，但缺少一个能用于“交易准入与熔断”的统一量化指标（例如 0–100 分）。

**设计**

- 新增 `DataQualityTracker`（挂在 DOMSubscriptionStrategy 或 Guardrails）：
  - 输入：每条 DOM snapshot / ticker update 的时间戳、status（如 no_data）、解析是否成功、best_bid/ask/mid 是否存在。
  - 输出：`dq_score`、`dq_status`（GREEN/YELLOW/RED）、`features`（rate、lag、stale_seconds、missing_fields_count、no_data_rate）。

示例评分（可配置权重）：

- `rate_hz < min_rate_hz` → 扣分
- `stale_seconds > stale_threshold` → RED
- `no_data` 占比持续高 → YELLOW/RED
- bid/ask 缺失、spread 异常尖峰 → 扣分

**与准入/退出的关系**

- MVP：dq=RED 只阻止新开仓，允许退出管理继续运行；
- 可选：dq=RED 且持仓中时触发“安全退出”（`exit_on_quality_red=true`），并记录审计原因。

**与文献的一致性**

订单簿驱动的特征在微观时间尺度变化快，数据丢失会导致对供需压力的误判；将 dq 作为准入前置条件是合理的工程化约束。citeturn0search2turn0search1

## 分阶段实现方案与工时估算

下面按 MVP、阶段二、阶段三给出可执行实施方案，并标注优先级与粗略工时（单人开发口径；若多人并行可缩短日历时间）。

### MVP

**范围（P0）**

- FSM 框架（per strategy + symbol），支持 IDLE/ENTERING/IN_POSITION/EXITING/COOLDOWN/MANUAL_LOCKOUT/SUSPENDED。
- EntryAdmissionGate：时段准入 + 波动准入 + data_quality 准入（先不做深度/价差门控，避免过度屏蔽）。
- Manual intervention 检测：从 fills/status 推断 manual flatten，进入 MANUAL_LOCKOUT。
- Signal reset hook：统一接口，DOM 策略实现。
- 审计事件与关键日志字段（供 UI/OP/回放）。
- Feature flags + 配置热切换（最小可用：重载配置后新决策生效，不重启服务）。

**改动点摘要**

- StrategyRunner：引入 GuardrailsSupervisor，过滤 orders，记录 FSM transition。
- OrdersEventBridge：补 manual fill 识别 → intent event。
- DOMSubscriptionStrategy：补 data_quality tracker，附加到 event。

**粗略工时（建议）**

| 任务 | 优先级 | 估算工时 |
|---|---:|---:|
| Guardrails/FSM 核心模块（状态、存储、事件接口） | P0 | 16h |
| EntryAdmissionGate（时段/波动/data_quality） | P0 | 12h |
| OrdersEventBridge manual 识别 + intent 事件发布 | P0 | 12h |
| 策略 reset hook 适配（dom_momentum/dom_structure） | P0 | 6h |
| data_quality tracker（DOM-only） | P0 | 10h |
| 配置与 feature flags（YAML/Env/DB 统一读取 + 热切换） | P0 | 12h |
| 单元测试（FSM、gate、dq、manual） | P0 | 16h |
| 集成测试（模拟 DOM→signal→order→fill 链路） | P0 | 16h |
| 合计 |  | **100h（约 2.5 周）** |

### 阶段二

**范围（P0/P1）**

- tick-vol 自适应 SL/TP（入场时计算并固化到 episode；退出由 Guardrails 触发 reduce-only）。
- progress check：no_progress / time_stop / trailing_stop（可选）。
- 分批止盈（reduce-only 拆单）。
- 回放增强：在 playback 中复原 episode 轨迹（至少：state、entry/exit、dq、gate 决策、orders/fills）。

**粗略工时**

| 任务 | 优先级 | 估算工时 |
|---|---:|---:|
| tick-vol 计算与 entry-time 固化的 SL/TP 生成 | P0 | 16h |
| progress check 引擎（IN_POSITION 定时/事件驱动评估） | P0 | 14h |
| 分批止盈执行（reduce-only 拆单 + fill 对齐） | P1 | 18h |
| exit 与 risk_manager 协同（避免重复退出） | P0 | 8h |
| 回放数据结构扩展 + playback 校验 | P1 | 16h |
| 测试（策略回放/随机价格路径） | P0 | 20h |
| 合计 |  | **92h（约 2–2.5 周）** |

### 阶段三

**范围（P1）**

- 意图层 API/命令（替代“手动下单”）：pause/resume/flatten/lock_direction/set_cooldown/reset。
- UI 控制与权限：只允许授权用户发 intent；所有 intent 写审计并可回放。
- 自动恢复与告警闭环：dq=RED → 自动 recover_streams → 若失败升级告警 → 可选自动降级为 SUSPENDED。
- 完整交易生命周期回放：market snapshots 摘要 + intents + FSM + orders/fills。

**粗略工时**

| 任务 | 优先级 | 估算工时 |
|---|---:|---:|
| intent API/命令处理（service + redis channel） | P1 | 20h |
| 权限与审计（最小 RBAC + 不可抵赖事件） | P1 | 16h |
| 自动恢复流程编排 + 告警阈值/抑制策略 | P1 | 16h |
| 回放：意图回放 + 生命周期可视化所需数据 | P1 | 20h |
| 合计 |  | **72h（约 2 周）** |

## 前端与运维需求

本节给出日志字段、审计事件、回放数据、监控指标、告警阈值、自动恢复流程、UI 开关与权限的具体建议（含示例 JSON）。目标是支持“可回放交易生命周期 + 人工意图回放”。

### 日志字段与事件规范

建议所有 Guardrails / FSM / Intent 产生的结构化日志，统一包含：

- `event`：事件名（字符串）
- `strategy_id` / `strategy_name`
- `symbol` / `account`
- `episode_id`
- `fsm_state` / `fsm_prev_state`
- `reason_code` / `reason`
- `data_quality`（score/status/lag/rate）
- `market`（mid_price/spread/total_depth/vol_ticks）
- `order`（side/qty/type/reduce_only/limit_price/stop_price）
- `timestamps`（utc ISO）

**示例：FSM 转移事件**

```json
{
  "event": "strategy.fsm.transition",
  "created_at": "2026-02-14T15:02:11.123Z",
  "strategy_id": "123",
  "strategy_name": "dom_structure_ES",
  "symbol": "ES",
  "account": "DU123456",
  "episode_id": "a7c9b8a0-9a7a-4d33-9f7a-9d2c8c2c4b10",
  "prev_state": "IN_POSITION",
  "state": "EXITING",
  "trigger": "progress.no_progress",
  "reason_code": "no_progress",
  "reason": "MFE<2 ticks after 30s; exiting",
  "market": {"mid_price": 5050.25, "vol_ticks": 0.6, "spread_ticks": 1},
  "data_quality": {"score": 92, "status": "GREEN", "lag_ms": 80, "rate_hz": 15}
}
```

**示例：准入阻止事件**

```json
{
  "event": "strategy.guardrail.block",
  "created_at": "2026-02-14T11:55:02.002Z",
  "strategy_id": "123",
  "strategy_name": "dom_momentum_ES",
  "symbol": "ES",
  "fsm_state": "ENTRY_BLOCKED",
  "reason_code": "low_volatility",
  "reason": "vol_ticks(0.3) < min_entry_vol_ticks(0.8)",
  "gate": {"time_window": "07:00-16:00 America/New_York", "vol_window_seconds": 30},
  "market": {"mid_price": 5020.00, "vol_ticks": 0.3},
  "data_quality": {"score": 88, "status": "GREEN"}
}
```

**示例：意图命令事件（人工意图回放核心）**

```json
{
  "event": "strategy.intent.command",
  "created_at": "2026-02-14T15:10:00.000Z",
  "command_id": "cmd-20260214-001",
  "actor": {"type": "user", "id": "alice", "role": "trader"},
  "strategy_id": "123",
  "symbol": "ES",
  "intent": "FLATTEN",
  "params": {"reason": "manual_takeover", "cooldown_seconds": 300},
  "episode_id": "a7c9b8a0-9a7a-4d33-9f7a-9d2c8c2c4b10",
  "expected_effect": "submit reduce-only market order; enter MANUAL_LOCKOUT"
}
```

### 审计事件（建议事件名集合）

- `strategy.fsm.transition`
- `strategy.guardrail.block`
- `strategy.guardrail.allow`
- `strategy.guardrail.defer`
- `strategy.intent.command`
- `strategy.intent.manual_intervention_detected`
- `strategy.exit.triggered`（tp/sl/progress/risk/intent）
- `strategy.data_quality.update`
- `strategy.recovery.started` / `strategy.recovery.succeeded` / `strategy.recovery.failed`
- `strategy.config.changed`（热切换记录）

### 回放所需数据

为了“可回放交易生命周期”，建议最少记录：

- **market stream 摘要**（不是全量 order book）：每条 decision 点包含
  - `timestamp`
  - `mid_price`, `best_bid`, `best_ask`, `spread`, `total_bid_size`, `total_ask_size`
  - `vol_ticks`、`volatility_scale`（若有）
  - `dq_score/status/lag`
- **strategy outputs**：StrategySignal → order candidate（含 metadata）
- **guardrails decisions**：allow/block/exit trigger
- **orders/fills/status**：订单提交请求、回执、成交明细
- **intents**：所有人工意图命令（包括系统推断的 manual intervention）

这使得在播放时可以复原：当时 DOM 快照如何 → 策略为何发信号 → guardrails 为什么挡/放 → 为什么退出/冷却。

### 监控指标与告警阈值（示例）

- 指标（metrics）
  - `dom_guardrails_blocks_total{reason_code,strategy}`：准入阻止计数
  - `dom_data_quality_score{strategy,symbol}`：dq 分
  - `dom_stream_lag_ms_p95{strategy}`：lag 分位
  - `strategy_fsm_state{strategy}`：当前状态（可用 0/1 标签）
  - `manual_intervention_total{strategy}`：检测到外部干预次数
  - `risk_stop_total{reason}`：risk_manager stop 触发次数
  - `order_submit_failed_total{strategy}`：订单提交失败次数

- 告警建议
  - dq=RED 持续 > 60s：告警（并触发自动恢复）
  - `order_submit_failed_total` 5 分钟内 > 3：告警
  - `manual_intervention_total` 当天 > N（例如 3）：提示需要进一步自动化或 UI 误操作
  - `risk_stop_total` 连续触发：提示 progress/SLTP 参数需调整

### 自动恢复流程（建议）

```mermaid
flowchart TD
  A[data_quality RED] --> B{auto_recover enabled?}
  B -- no --> Z[set state=SUSPENDED; alert]
  B -- yes --> C[call recover_streams(dom)]
  C --> D{recovered?}
  D -- yes --> E[set state=IDLE or keep IN_POSITION; log recovery success]
  D -- no --> F[escalate: restart listener + refresh subscription]
  F --> G{still failing?}
  G -- yes --> Z
  G -- no --> E
```

### UI 控制开关与权限

- UI 开关（对应 feature flags）
  - `Enable DOM Guardrails`
  - `Enable Entry Gate`
  - `Enable Manual Lockout`
  - `Enable Adaptive SL/TP`
  - `Enable Partial TP`
  - `Enable Progress Check`
  - `Enable Auto Recovery`

- 权限建议
  - 仅 `trader_admin` 可发 `FLATTEN` 与 `LOCKOUT_OVERRIDE`
  - `trader` 可发 `PAUSE_ENTRY/RESUME`
  - 所有命令必须落审计（actor/role/ip/command_id），以支持事后追溯与回放

## 配置与 feature flags

本节给出“以配置驱动（YAML/DB/Env）开启/关闭每个功能，并兼容热切换”的建议，并列出所有配置键与默认值（未指定的阈值明确标注为“未指定，建议默认值”）。

### 配置载入与热切换机制

建议采用三层覆盖（从低到高优先级）：

1) **Env**：全局默认（适合紧急开关）
2) **YAML**：环境级（dev/staging/prod）默认
3) **DB（策略实例级）**：在 UI 上按策略覆盖（最细粒度）

热切换策略：

- Guardrails 侧持有 `ConfigSnapshot`，每 `N` 秒（默认 5s）刷新一次（或监听 `strategy.config.changed` channel 事件立即刷新）。
- FSM/ExitManager 在读取配置时不重启策略：新配置用于后续决策；对于已开仓 episode，可配置是否“只对下一笔生效”。

### 配置键与默认值对照表

| 配置键 | 默认值 | 可调范围/说明 |
|---|---:|---|
| `dom_guardrails.enabled` | `false` | 总开关（建议灰度） |
| `dom_guardrails.fsm.storage` | `redis` | `redis`/`memory` |
| `dom_guardrails.fsm.state_ttl_seconds` | `86400` | 状态保留时长 |
| `dom_guardrails.entry.enabled` | `false` | 入场准入开关 |
| `dom_guardrails.entry.timezone` | `"America/New_York"` | 未指定，建议默认值 |
| `dom_guardrails.entry.allowed_windows` | `["07:00-16:00"]` | 未指定，建议默认值；多窗口 |
| `dom_guardrails.entry.vol_window_seconds` | `30` | 1–600 |
| `dom_guardrails.entry.min_entry_vol_ticks` | `0.8` | 未指定，建议默认值 |
| `dom_guardrails.entry.max_spread_ticks` | `2.0` | 未指定，建议默认值 |
| `dom_guardrails.entry.min_total_depth` | `0.0` | 可与策略参数对齐 |
| `dom_guardrails.manual.enabled` | `true` | 识别外部干预 |
| `dom_guardrails.manual.cooldown_seconds` | `300` | 未指定，建议默认值 |
| `dom_guardrails.cooldown.post_exit_seconds` | `30` | 未指定，建议默认值 |
| `dom_guardrails.signal_reset.enabled` | `true` | 退出/干预后清信号 |
| `dom_guardrails.exit.adaptive_sltp.enabled` | `false` | 阶段二开启 |
| `dom_guardrails.exit.adaptive_sltp.k_sl` | `2.0` | 0.5–10 |
| `dom_guardrails.exit.adaptive_sltp.min_sl_ticks` | `4` | 未指定，建议默认值 |
| `dom_guardrails.exit.adaptive_sltp.max_sl_ticks` | `40` | 未指定，建议默认值 |
| `dom_guardrails.exit.rr` | `2.0` | RR 比例 |
| `dom_guardrails.exit.partial_tp.enabled` | `false` | 阶段二开启 |
| `dom_guardrails.exit.partial_tp.levels_R` | `[1.0,2.0]` | 多级 |
| `dom_guardrails.exit.partial_tp.fractions` | `[0.5,0.5]` | 总和≈1 |
| `dom_guardrails.progress.enabled` | `false` | 阶段二开启 |
| `dom_guardrails.progress.grace_seconds` | `30` | 0–600 |
| `dom_guardrails.progress.min_progress_ticks` | `2` | 未指定，建议默认值 |
| `dom_guardrails.progress.max_hold_seconds` | `300` | 未指定，建议默认值 |
| `dom_guardrails.data_quality.enabled` | `true` | dq 总开关 |
| `dom_guardrails.data_quality.min_rate_hz` | `2.0` | 未指定，建议默认值 |
| `dom_guardrails.data_quality.stale_seconds` | `5.0` | 未指定，建议默认值 |
| `dom_guardrails.data_quality.exit_on_red` | `false` | MVP 建议 false |
| `dom_guardrails.recovery.auto_recover_enabled` | `true` | dq 触发自动恢复 |
| `dom_guardrails.intent.enabled` | `false` | 阶段三开启（替代手工下单） |

> 说明：上表以“全局默认”形式列出；策略实例级可通过 DB 覆盖（例如对 ES 与 NQ 使用不同 tick_size、不同 allowed_windows）。

## 兼容性与迁移方案

目标是在不影响现有 live 运行的前提下逐步部署（灰度、回滚、回放验证）。

### 灰度策略

- 默认 `dom_guardrails.enabled=false`：上线不改变行为。
- 先在 **仿真/回放环境** 复跑前一交易日 DOM 流，验证：
  - 7:00 ET 前的 entry 被阻止；
  - 手动平仓事件（若存在）能触发 lockout；
  - 不引入重复 exit 或漏 exit。
- live 灰度：
  - 先挑一个 DOM 策略实例（或一个 symbol）开 `entry gate + manual lockout + signal reset + dq`；
  - 观测 1–2 个交易日后扩大范围。

### 回滚策略

- 任意异常（例如大量误挡、订单积压、状态卡死）：
  - 立即通过 Env 开关把 `dom_guardrails.enabled=false`；
  - FSM 状态仍保留（可供排障），但不再参与决策；
  - 若 exit 管理由 Guardrails 接管（阶段二），回滚时需确保 risk_service 或策略内 exit 仍能工作：建议阶段二开始时保留“双轨”一段时间（Guardrails 只建议 exit，不直接发单；或只对新开仓生效）。

### 回放验证要点

- 以 episode 为单位对比：
  - 关键时间点：entry、exit、risk_stop、manual_intervention
  - 指标：平均持仓时长、被 risk_stop 强制退出占比、止盈达成率、开仓时段分布
- 验证“可解释性”：
  - 每次 BLOCK 都有 reason_code 与当时的 market/dq 特征快照
- 验证“幂等性”：
  - exit 冷却去重：同一 episode 的 exit 不会重复提交（可复用现有 exit cooldown 机制）

## 结语：为什么这套方案能直接对准你提出的三个现象

- 对“美东 7 点前低波动导致固定 RR 难止盈”：通过 EntryGate（时段 + vol + dq）减少低质量交易；并在阶段二用 tick-vol 自适应 SL/TP，让 RR 的“距离尺度”随波动变化，而不是固定在价格尺度上。citeturn0search9turn0search2  
- 对“手动平仓后反向快速开仓”：通过 OrdersEventBridge 识别 manual intervention → FSM 进入 MANUAL_LOCKOUT + 冷却 → signal reset，保证策略内部状态与账户仓位一致，且所有行为可审计可回放。
- 对“持仓久了触发风控退出”：通过 progress check / time stop / partial TP 把“不动/拖延”的仓位在更合理的交易逻辑点退出，减少被动触发 `stop_timeout` 或最大亏损阈值的概率，同时仍保留现有风控作为最后一道保险。

上述设计在工程上充分利用了仓库已有的运行与风控框架（runner、order executor、risk manager、DOM stream health），并通过配置化与 feature flags 保证可灰度、可回滚、可回放，从而在不破坏现有 live 系统的前提下，逐步实现你要的“全自动化”。
