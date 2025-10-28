# Risk 服务 Demo 代码调研

## 1. 基线与目标
- 《项目开发规范与基线说明》明确 Risk 服务需执行仓位限制、止损/止盈策略，并将风险事件通知主程序，是交易闭环中的关键守门人。【F:docs/specification.md†L1-L96】
- 《开发计划》将“Risk 服务 | Demo 代码调研”列为 Risk 阶段的首要任务，为后续风控模型实现与 API 发布提供依据。【F:docs/开发计划.md†L47-L60】

## 2. Demo 代码结构梳理
### 2.1 核心管理器初始化与配置
- `RiskManager` 依赖通知、数据库与 ATR 服务组件，初始化时构建风险规则缓存、自动订单表、警告历史等运行时状态，并预置损失阈值、杠杆映射、ATR 配置开关等参数。【F:demo/risk_manager.py†L19-L205】
- 构造函数会尝试从数据库同步风险配置与仓位限制，对信号分级、执行约束、断路器参数和点值映射进行归一化，确保运行时计算与持仓管理保持一致。【F:demo/risk_manager.py†L405-L522】

### 2.2 风控规则与限仓管理
- 模块提供增删改查接口，将内存中的 `RiskRule` 同步到数据库模型 `DatabaseRiskRule`，同时根据规则类型维护 ATR 订阅状态；删除或禁用规则时会回收订阅资源。【F:demo/risk_manager.py†L728-L880】
- 额外支持基于配置表的仓位限制（S 规则），读取默认阈值和品种级上限，供后续风控校验使用。【F:demo/risk_manager.py†L467-L522】

### 2.3 持仓监控与订单处理流程
- 通过调度器串行执行 `_monitor_positions`，结合 IBKR 客户端实时拉取持仓与账户信息，对每个持仓执行风险检查、止损/止盈判定，并在触发时入队自动订单或直接下达市价单。【F:demo/risk_manager.py†L886-L1334】
- 对于异步下单队列，`process_pending_orders` 与 `_execute_order` 负责消费请求、判断持仓方向、调用 IBKR 下单，并在成功后记录订单来源、触发通知、更新本地/数据库状态。【F:demo/risk_manager.py†L1567-L1704】

### 2.4 自动下单与外部集成
- 模块维护 `auto_orders` 与 `pending_orders` 缓存，控制止盈止损同时触发时的优先级，并在下单后把记录持久化到数据库，必要时同步到订单管理器、触发佣金回填与 WebSocket 推送。【F:demo/risk_manager.py†L1080-L1704】
- 定时任务 `_auto_sync_market_orders` 会遍历活跃订单，查询 IBKR 订单状态并按优先级推进，防止状态倒退并补全成交价信息。【F:demo/risk_manager.py†L1482-L1556】

### 2.5 风险预算、仓位规模与断路器
- `update_equity_state`、`_compute_scale_*` 与 `get_position_sizing` 组合提供风险预算与仓位缩放能力，依据实时权益、波动率、信号评级、执行质量等因素计算合约张数并输出解释文本。【F:demo/risk_manager.py†L2027-L2267】
- 断路器逻辑会在亏损比/连败达到阈值时清空队列、记录原因并通知外部模块，同时支持手动复位与交易结果回写，保障风险兜底流程。【F:demo/risk_manager.py†L2269-L2368】

### 2.6 策略级风险控制模块
- `StrategyRiskManager` 负责策略维度的风控配置，支持数据库持久化、参数归一化、下单前评估与浮亏计时关单逻辑，触发时可通过 `NotificationManager` 发送告警，与主 Risk 管理器形成互补。【F:demo/strategy_risk.py†L1-L383】
- 最新实现会在下单评估阶段即刻记录浮亏超限时间点，并按 `stop_timeout`（若配置）调度保护性止损处理；即便还未收到新的成交回报，也会触发止损处理器，确保止损请求不会因持仓快照缺失而延迟。

## 3. 现有能力评估
- **规则治理体系完整**：已覆盖规则 CRUD、ATR 订阅同步与限仓配置，为服务化提供数据与状态管理基础。【F:demo/risk_manager.py†L467-L880】
- **自动化监控链路成型**：包含持仓巡检、队列下单、订单状态同步、佣金回填等闭环能力，并通过通知管理器对外推送事件。【F:demo/risk_manager.py†L886-L1704】
- **风险预算工具丰富**：内置权益追踪、仓位缩放、断路器机制，可直接转化为 API/事件输出以支撑指标与告警场景。【F:demo/risk_manager.py†L2027-L2368】
- **策略侧配套存在**：Demo 中的策略风控管理器提供 per-strategy 限制与浮亏监控，可与服务化设计耦合，保持策略与服务风控一致性。【F:demo/strategy_risk.py†L1-L383】

## 4. 后续工作建议
1. 提炼 `RiskManager` 依赖的数据库、通知、订单管理接口，替换 Demo 中直接引用的本地模块（如 `.database`、`.notification_manager`），并改用项目统一的日志与依赖注入体系。【F:demo/risk_manager.py†L19-L205】
2. 将仓位监控、断路器与仓位规模计算抽象为独立服务组件或协程，规划对外 REST/消息接口并对接主程序的 Redis 通道与 WebSocket。【F:demo/risk_manager.py†L886-L2368】
3. 将 `StrategyRiskManager` 的策略配置与通知流程纳入服务化设计，统一持久化 schema、API 形态与主程序对接方式，避免策略与服务配置分裂。【F:demo/strategy_risk.py†L1-L383】
