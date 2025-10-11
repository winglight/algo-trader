# Strategy 服务 Demo 代码调研

## 1. 基线与目标
- 《项目开发规范与基线说明》将 Strategy 服务定位为运行策略实例、负责行情订阅、触发下单并对接风控的独立微服务，同时要求运行配置必须支持时间窗口与跳过周末的调度能力，为后续服务化实现提供约束。【F:docs/specification.md†L63-L73】
- 《开发计划》把“Strategy 服务 | Demo 代码调研”列为当前阶段的首个任务节点，完成调研后才能指导策略基座、模板与测试等后续里程碑。【F:docs/开发计划.md†L78-L94】

## 2. Demo 代码结构梳理
### 2.1 策略基座与参数管理
- `BaseStrategy` 提供统一的生命周期管理与依赖注入入口（策略管理器、订单/队列、风控、通知等），并封装参数定义、类型校验与运行时更新逻辑，是服务化时构建策略注册中心的基础骨架。【F:demo/strategies/base.py†L10-L187】

### 2.2 统一行情订阅策略基类
- `CandleSubscriptionStrategy` 继承 `BaseStrategy` 后聚合统一数据层，负责按符号/周期补拉历史 K 线并订阅事件总线，内建 IBKR 连接检测与重试线程，确保策略在连接恢复后自动续订。【F:demo/strategies/candle_base.py†L28-L200】

### 2.3 DOM 共振策略实现
- `DOMStrategy` 基于 DOM 服务回调驱动，启动时自动确保盘口流打开，运行过程中跟踪指标间隔、冷却时间与断路器状态，并在信号满足最少确认条件后通过队列调度下单，同时同步风控、通知依赖。【F:demo/strategies/dom_strategy.py†L31-L419】
- 策略内部细化盘口共振判定，包括结构区间解析、买卖盘堆叠、订单流 z-score、扫单/吸收以及近期极值稳定性等检查，满足最少条件才输出方向，支撑后续指标服务化与可配置化需求。【F:demo/strategies/dom_strategy.py†L489-L612】

### 2.4 K 线动量策略实现
- `BuyTheDipStrategy` 复用统一 K 线订阅，结合 RSI、均线乖离、累积成交量差的 z-score 过滤噪音，并按照冷却时间、默认仓位及风控断路器控制下单频率和风险参数，最终仍通过任务队列触发执行。【F:demo/strategies/buy_the_dip_strategy.py†L28-L328】

### 2.5 策略侧风控协作
- Demo 中的 `StrategyRiskManager` 维护每个策略的持仓、浮亏时长与加仓限制，可在队列下单前做断路器校验并调度定时任务监控，是服务化后策略服务与风险服务协同的关键参考实现。【F:demo/strategy_risk.py†L1-L199】

### 2.6 调度配置基线
- `StrategySchedule` 与 `StrategyRuntimeConfig` 为策略运行配置提供时间窗口、跳过周末等能力，可直接映射到规范要求的运行时调度选项，并支持序列化描述供前端或 API 使用。【F:src/strategy/schedule.py†L1-L136】

## 3. 现有能力评估
- **策略运行骨架清晰**：`BaseStrategy` 已梳理启动/停用、参数管理与依赖注入流程，便于在服务化时接入统一的注册、状态与配置接口。【F:demo/strategies/base.py†L10-L187】
- **行情与信号链路具备复用价值**：`CandleSubscriptionStrategy` 与 `DOMStrategy` 已分别覆盖 K 线与盘口两类订阅、信号评估与队列下单流程，可作为服务内策略运行器与指标管道的直接模板。【F:demo/strategies/candle_base.py†L28-L200】【F:demo/strategies/dom_strategy.py†L31-L419】
- **风控耦合点明确**：策略在触发下单前都会调用风险管理器断路器校验并透传通知，有助于后续在服务边界上统一风控接口和事件发布约定。【F:demo/strategies/dom_strategy.py†L343-L418】【F:demo/strategies/buy_the_dip_strategy.py†L239-L288】
- **调度模型与规范对齐**：现有 `StrategySchedule` 已覆盖规范要求的时间窗口与跳过周末设置，可直接迁移到服务配置模型，减少重复设计工作量。【F:docs/specification.md†L63-L73】【F:src/strategy/schedule.py†L31-L136】

## 4. 后续工作建议
1. 基于 `BaseStrategy` 抽象构建策略注册/管理服务，统一实例生命周期、参数 CRUD 与运行状态上报，结合 `StrategyRuntimeConfig` 支持远程调度配置。【F:demo/strategies/base.py†L10-L187】【F:src/strategy/schedule.py†L31-L136】
2. 将 `CandleSubscriptionStrategy`、`DOMStrategy` 拆分为可注入的行情适配器与信号管道，替换 Demo 中的直接依赖（如数据层、Loguru）以符合项目通用日志与数据访问规范。【F:demo/strategies/candle_base.py†L28-L200】【F:demo/strategies/dom_strategy.py†L31-L419】
3. 明确策略与风险服务的接口契约：保留断路器检查、成交结果回写等协作点，并将 `StrategyRiskManager` 的监控任务迁移到独立服务或共享模块，统一通知与数据库 schema。【F:demo/strategies/dom_strategy.py†L343-L418】【F:demo/strategy_risk.py†L50-L199】
4. 规范化队列与订单交互：梳理 `queue_manager.add_task("strategy_order", ...)` 的消息格式，与 Orders 服务的消费逻辑对齐，并补充失败重试/幂等策略的测试基线。【F:demo/strategies/dom_strategy.py†L400-L419】【F:demo/strategies/buy_the_dip_strategy.py†L239-L288】
