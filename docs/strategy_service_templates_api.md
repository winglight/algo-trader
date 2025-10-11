# Strategy 服务策略模板与 API 实现说明

## 1. 目标
- 基于策略基座扩展 DOM 动量与均值回归两个模板策略，提供可调整参数、信号生成与订单输出能力。
- 构建 `StrategyRegistry`、`StrategyRunner`、`StrategyMetricsScheduler`、`StrategyPerformanceService` 等核心组件，串联策略生命周期与实时指标刷新。
- 暴露 `/strategies` REST API，支持策略的创建、启停、参数与日程更新，以及绩效与实时指标查询。
- 配套单元测试验证模板策略信号、运行器调度、指标汇总与 API CRUD 流程。

## 2. 核心模块
### 2.1 策略模板
- `DomMomentumStrategy` 根据买卖盘压力差生成买入/卖出信号，提供阈值、下单数量、冷却时间等参数并缓存信号待执行。【F:src/strategy/templates.py†L58-L122】
- `MeanReversionStrategy` 维护滚动价格窗口计算 Z-Score，当偏离均值达到阈值时开仓，在回归阈值内时平仓，订单通过异步队列产出。【F:src/strategy/templates.py†L125-L210】

### 2.2 注册与运行
- `StrategyRegistry` 注册模板并基于 `StrategyConfigModel` 实例化策略，统一落地调度窗口与参数更新逻辑。【F:src/strategy/registry.py†L8-L104】
- `StrategyRunner` 在事件循环内启动策略任务、派发行情事件、收集订单并安全停机，支持任务清理与配置登记。【F:src/strategy/runner.py†L12-L118】

### 2.3 指标与绩效
- `StrategyPerformanceService` 聚合 `FillEvent` 计算交易次数、胜率、Profit Factor 等指标，并提供订单分页查询与实时指标发布接口。【F:src/strategy/metrics.py†L26-L175】
- `StrategyMetricsScheduler` 周期性刷新日内摘要并写入指标存储，支持优雅关闭，默认使用内存存储实现。【F:src/strategy/metrics.py†L178-L231】

### 2.4 FastAPI 路由
- `/strategies/templates` 列出模板，`POST /strategies` 创建策略并可选择立即启动，`/{id}/start|stop|parameters|schedule` 管理生命周期与配置，`/{id}/performance` 输出绩效与实时指标。【F:src/strategy/routes.py†L15-L214】
- `StrategyServiceResources` 集中初始化管理器、模板注册、指标服务与运行器工厂，便于在应用工厂中注入依赖。【F:src/strategy/resources.py†L5-L42】

## 3. 单元测试
- `tests/strategy/test_templates.py` 验证模板策略的信号与退出逻辑。【F:tests/strategy/test_templates.py†L1-L32】
- `tests/strategy/test_runner.py` 覆盖运行器启动、行情派发与订单回调流程，确保任务停止后无残留。【F:tests/strategy/test_runner.py†L1-L36】
- `tests/strategy/test_metrics.py` 检验绩效聚合、分页以及实时调度刷新结果。【F:tests/strategy/test_metrics.py†L1-L63】
- `tests/strategy/test_api.py` 通过 FastAPI TestClient 执行模板查询、创建、参数更新、绩效获取与删除流程验证路由集成。【F:tests/strategy/test_api.py†L1-L74】

## 4. 后续建议
- 与 Orders、Risk 服务对接，在 `StrategyRunner` 的订单回调中串联风控校验与真实下单。
- 将 `StrategyMetricsScheduler` 接入 Redis 或时序数据库，以便主程序与前端读取一致的实时指标。
- 扩展策略模板基线（如 Buy-the-dip、DOM 共振）并通过配置驱动注册，便于未来模板库扩展。
