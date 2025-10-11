# Strategy 服务策略基座与管理器实现说明

## 1. 目标
- 交付符合规范的策略基座 `BaseStrategy`，统一运行状态、依赖注入与参数更新入口。
- 提供 `StrategyManager` 作为策略注册中心与生命周期调度器，复用 `StrategyRuntimeConfig` 的时间窗口控制。
- 支持远程更新策略参数、运行时间窗口与共享依赖注入，便于后续对接 API 与任务调度。

## 2. 核心组成
### 2.1 BaseStrategy
- 初始化时自动补全 `StrategyRuntimeConfig`，默认提供全天窗口并开启跳过周末的调度设置。【F:src/strategy/base.py†L31-L44】
- 暴露 `start()`/`stop()`/`enable()`/`disable()` 生命周期方法，内部通过标准日志记录状态变化，并在禁用时阻止重复启动。【F:src/strategy/base.py†L52-L87】
- 通过 `set_parameter_definitions()` 注册可调参数，`apply_parameter_updates()` 负责类型转换、范围/枚举校验并将成功更新的值返回调用方。【F:src/strategy/base.py†L93-L151】
- `set_dependencies()` 注入共享依赖并回写到实例属性，支持后续策略实现直接使用队列、订单或风控组件。【F:src/strategy/base.py†L47-L59】

### 2.2 StrategyManager
- 维护策略注册表并在注册时注入共享依赖、回调 `on_registered()`；重复注册或未注册访问将抛出 `StrategyRegistrationError`。【F:src/strategy/base.py†L175-L209】
- `start()` 默认遵循运行时间窗口，`ignore_schedule=True` 可用于人工强制启动；`synchronize()` 根据当前时间批量启动/停止策略并返回执行结果。【F:src/strategy/base.py†L211-L250】
- 提供 `apply_parameters()`、`update_schedule()`、`set_shared_dependencies()` 等辅助方法，统一参数更新、运行时调度与依赖广播。【F:src/strategy/base.py†L230-L262】

## 3. 运行机制
1. 注册时将 `StrategyManager` 与共享依赖注入策略，保证策略内部可以访问订单、队列等服务引用，并在 `auto_start=True` 时立刻尝试启动（遵循调度限制）。【F:src/strategy/base.py†L185-L207】
2. 周期性调用 `synchronize()` 可在 Scheduler/定时任务内运行：当策略启用且处于可交易时间段时启动，超出时间段或被禁用时自动停止。【F:src/strategy/base.py†L243-L250】
3. 参数更新通过 Manager 的 `apply_parameters()` 入口统一校验与落地，可避免直接修改实例属性造成的不一致；更新后的值便于写入配置存储或回显给前端。【F:src/strategy/base.py†L230-L237】

## 4. 单元测试
- `tests/strategy/test_manager.py` 覆盖策略注册、重复注册检测、调度同步、禁用后自动停止、参数校验与共享依赖注入等关键场景。【F:tests/strategy/test_manager.py†L1-L132】
- 与既有的 `tests/strategy/test_schedule.py` 共同构成策略运行时配置与生命周期的回归测试集，确保调度模型与策略管理器协同工作。【F:tests/strategy/test_schedule.py†L1-L58】

## 5. 后续工作
- 在 FastAPI 服务中封装 StrategyManager，暴露策略注册、启停、参数更新 API 并对接认证流程。
- 集成风控与订单服务接口，实现策略层下单前的风控校验与事件上报。
- 结合队列与调度器实现策略回放/模拟运行模式，复用现有的时间窗口配置和生命周期控制。
