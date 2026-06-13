# Risk 服务风控模型与引擎实现说明

## 1. 目标
- 在 `src/risk` 中交付可重用的风控引擎，覆盖仓位/损失限制、固定止盈止损与动态追踪止损能力。
- 为后续 API、事件推送与服务化提供基础数据结构与评估流程。
- 支持与 Account/Orders 服务解耦的上下文输入，便于单元测试与后续集成。

## 2. 核心组成
### 2.1 配置与模型
- `RiskEngineSettings`：控制追踪止损冷却时间、默认减仓比例与告警等级映射，支持 `load_risk_settings()` 从环境变量加载。
- `RiskRule`：声明式规则描述，字段包含：
  - `symbol` 匹配范围（`None` 表示全局）。
  - `PositionLimit`（`max_net`、`max_long`、`max_short`），约束仓位规模。
  - `LossLimit`（`max_unrealized`、`max_unrealized_pct`），控制浮亏阈值。
  - `stop_loss_offset`/`take_profit_offset`：固定价差止损/止盈（以持仓方向归一后的签名偏移，亏损为负、盈利为正）。
  - `max_time_span`：仓位最长持有时间（分钟），超时触发强制平仓事件。
  - `TrailingStopConfig`：动态追踪止损，支持价格差与百分比混合触发。
- `RiskEvent`/`RiskAction`：标准化风控事件与推荐动作，用于主程序和通知中心消费。

### 2.2 风控引擎
- `RiskEngine` 管理规则、运行时状态与评估流程：
  - `evaluate_order()` 根据 `OrderEvaluationContext` 预测仓位，命中限制时返回 `RiskDecision`，携带阻断动作。
  - `evaluate_position()` 在 `PositionRiskContext` 上执行仓位限制、浮亏限制、固定止盈止损、追踪止损，生成事件列表。
  - 追踪止损内部维护 `_RuleState`（高/低水位、冷却时间、仓位方向），在仓位归零或方向切换时自动重置。
- 事件生成统一通过 `_build_reduce_event()`、`_build_close_event()`、`_build_order_event()`，确保指标字段一致，便于后续统计。

## 3. 运行机制
1. **仓位限制**：按净仓/多头/空头阈值判断，超限时计算所需减仓数量并输出 `REDUCE_POSITION` 动作。
2. **浮亏限制**：优先使用上下文提供的 `unrealized_pnl`，否则根据 `market_price` 与成本价计算；支持绝对值与占用资金百分比双重限制。
3. **固定止盈止损**：按价差阈值触发，止盈事件默认使用 `warning` 等级，止损使用 `critical` 等级。
4. **动态追踪止损**：
   - 多头记录峰值，空头记录谷值。
   - 同时支持绝对价差与百分比，取阈值上限判断。
   - 触发后可按照配置冷却，避免重复告警。
5. **时间超限退出**：
   - 引擎在 `_RuleState` 中跟踪最近建仓或调仓时间戳。
   - 当 `max_time_span`（分钟）配置生效且当前持仓持续时间超过阈值时，生成 `CLOSE_POSITION` 风险事件，提醒策略及时离场。

### 3.1 Spec EE 运行时身份与退出单约定

- Spec deployment 的 Risk/EE owner 必须从 runtime record 的 `deploymentId` 派生，格式固定为 `spec-deployment:<deploymentId>`。
- `workflowId`、旧 `strategyId`、`specHash`、`decisionTraceId` 只用于链路追踪、版本定位和审计，不得作为 Risk/EE owner、订单 `strategy`、绩效 owner 或持仓归因 owner。
- 缺少 `deploymentId` 属于 Spec runtime 规格错误。Risk/EE 不得生成占位 owner，不得回退到 `workflowId` 或旧 `strategyId` 继续下单。
- Spec EE 生成的退出事件必须将 `origin_strategy_id` 与 `origin_metrics_owner_id` 同时设置为 canonical owner。
- Risk/EE 直接提交到 Orders 的保护止损、止盈、平仓、减仓订单必须满足：
  - `strategy == metrics_owner_id == spec-deployment:<deploymentId>`
  - metadata 包含 `close_position=true`
  - metadata 包含 `reduce_only=true`
  - metadata 包含 `metrics_owner_id` 与 `strategy_id`，且二者均为 canonical owner
- active exit order 检测必须识别上述 close/reduce metadata。只要同账户、同标的、同方向仍有 active exit order，Risk 服务不得因 close guard 超过短期窗口而重复提交同方向退出单。
- live runtime 路径不得夹带历史数据兼容或自动修复逻辑；历史订单身份修复只能通过独立、显式、可审计的维护任务完成。

## 4. 单元测试
- `tests/risk/test_engine.py` 覆盖仓位阻断、浮亏平仓、追踪止损与止盈等级等关键场景，并对同一套固定止损/止盈偏移在多空场景下的触发结果进行回归验证。
- Spec Risk/EE 相关测试必须覆盖 canonical owner、退出单 metadata、active exit order 去重以及缺少 `deploymentId` 时拒绝生成订单。

### 4.1 调试日志
- 通过在风险服务运行环境（如 `config/risk_service.env.example`）中设置 `LOG_LEVEL=DEBUG`，即可开启新增的调试日志。
- 观察 `risk_service.subscribers`、`risk_service.service` 与 `risk.engine` 命名空间下的 DEBUG 输出，可确认：
  - 行情订阅处理到了有效的价格快照，并显示仓位均价/精度信息。
  - 每次仓位评估所参与的规则 ID，以及是否产生了风险事件。
  - 固定止损/止盈、追踪止损与 ATR 触发条件的阈值比较结果，包括候选价格、比较符号和最终触发判定。
- 若日志中可见阈值、比较符号（`<=`、`>=` 等）与触发状态，则说明整条规则评估链路工作正常。

## 5. 后续工作
- 将 `RiskEngine` 注入独立 FastAPI 服务，暴露规则 CRUD 与评估接口。
- 将事件发布至 Redis/WebSocket，并补充绩效汇总逻辑。
- 与 Strategy 服务协同定义策略级风控配置的同步与复用流程。
