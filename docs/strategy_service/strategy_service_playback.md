# Strategy 服务集成测试与模拟回放实现说明

## 1. 目标
- 构建可复用的策略模拟回放引擎，串联策略管理器、运行器与绩效服务，便于在内存环境中验证策略行为。
- 为策略服务提供默认的订单落地处理逻辑，在回放与实时运行中自动记录成交并更新绩效指标。
- 编写集成级测试用例，验证策略模板在模拟行情驱动下生成订单，并通过指标调度器刷新实时指标。

## 2. 核心能力
### 2.1 默认订单处理
- `StrategyServiceResources` 在初始化时为 `StrategyRunner` 注册默认订单处理器，将策略信号转换为 `FillEvent` 并写入绩效服务，用于回放与实时统计复用。【F:src/strategy/resources.py†L7-L69】
- 处理器自动提取数量、方向、价格、PNL 等字段，并保留其它元数据，确保指标聚合可扩展。【F:src/strategy/resources.py†L46-L68】

### 2.2 模拟回放引擎
- 新增 `StrategyPlaybackEngine`，接受策略管理器、运行器与绩效服务，将预录行情事件按顺序推送到运行器并收集生成的订单。【F:src/strategy/playback.py†L1-L85】
- 支持自定义派发节奏、回放结束后的缓冲时间以及自动启停策略，为后续接入真实行情回放或回测流程提供基础。【F:src/strategy/playback.py†L31-L77】

### 2.3 集成测试
- `tests/strategy/test_playback.py` 通过 `StrategyServiceResources`、`StrategyPlaybackEngine` 串联完整链路，模拟均值回归策略在极端价格波动下的建仓/平仓流程，断言订单数量与绩效指标均随回放更新。【F:tests/strategy/test_playback.py†L1-L70】

## 3. 使用建议
- 在策略服务部署时可直接复用默认订单处理器，也可根据业务需要自定义 `runner_factory`，例如接入风控或真实成交回写。
- `StrategyPlaybackEngine` 适合作为集成测试与回测的基线，可结合 Market Data 服务导出的历史行情构建更完整的模拟流程。
- 集成测试用例可扩展更多策略模板或调参场景，保证新模板上线前通过同样的回放验证。
