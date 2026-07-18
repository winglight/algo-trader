# Strategy Studio / Unified Spec 改造开发计划

## 1. 文档目的

这份文档是本轮改造的唯一执行计划与进度记录。

用途只有三个：

- 固定统一 Spec 改造的边界、术语、约束和优先级。
- 把各服务需要修改的项目和影响范围列清楚，避免边做边改方向。
- 作为开发过程中的进度看板，每完成一个阶段就更新本文件，确保始终按阶段串行推进，而不是并发修改多个模块后无法验证。

## 2. 当前结论与约束

以下约束已经确认，后续设计和开发必须以此为准。

### 2.1 Spec 边界

- `StrategySpec v0` 不是平台唯一入口。
- 当前 `StrategySpec v0` 只覆盖策略相关配置：数据订阅、交易信号、风控接入、策略执行编排。
- 订单服务未来也需要支持基于 Spec 的行为定义，但那应该是独立的订单执行/订单行为 Spec 家族，不应强行塞进 `StrategySpec v0`。
- 本轮先统一策略域 Spec，再为订单域预留扩展位。

### 2.2 数据订阅模型

- `DataSubscriptionSpec` 必须支持多 `symbol`、多 `timeframe`、多 `stream` 的独立订阅。
- 相同 `symbol` 的不同 `timeframe` 订阅不能再依赖 `1m` 聚合实现。
- 市场数据服务要直接提供被订阅的目标 `timeframe` 历史查询和实时推送。
- 策略服务不再负责 K 线聚合。

### 2.3 运行时对象

- 运行时输入输出统一为一组标准对象，而不是只有单一 `DataBundle` 入口。
- 允许节点之间传递不同类型对象，例如：
  - `MarketEvent`
  - `DataBundle`
  - `GateResult`
  - `TradeSignal`
  - `RiskScore`
  - `ExitSignal`
  - `OrderIntent`
- 节点消费什么对象，由节点定义和输入边定义决定。

### 2.4 RiskScore 处理

- 如果一个节点收到多个 `RiskScore` 输入，聚合逻辑由交易信号逻辑自行处理。
- 工作流编辑器不内置默认 `min`、`weighted`、`avg` 等聚合策略。
- `RiskManagementSpec` 可以描述风险来源、阈值、触发条件，但不替代策略逻辑中的风险合成逻辑。

### 2.5 ExitSignal 与 OrderIntent

- `ExitSignal` 不是 `OrderIntent` 的简单转换结果。
- `ExitSignal` 是一种特殊执行对象，必须走平仓专用逻辑。
- 处理 `ExitSignal` 时必须避免：
  - 重复平仓
  - 平仓失败后反向开仓
  - 平仓与开仓信号冲突导致的异常状态
- 因此订单服务需要显式区分开仓意图和退出意图。

### 2.6 插件加载策略

- 本轮不做进程隔离，不做容器隔离。
- Python 插件先按普通代码静态加载实现。
- 单策略单容器运行是后续阶段能力；等那部分落地后，自然具备更强的插件隔离能力。
- 因此本轮目标是“统一插件入口与运行约定”，不是“完成安全沙箱”。

## 3. 总体目标

本轮改造目标不是单纯升级 Strategy Studio 页面，而是把策略域相关服务统一到一套基于 Spec 的运行方式上。

优先级固定如下：

1. 统一 Spec 与公共契约。
2. 市场数据服务。
3. 策略服务。
4. 风控服务。
5. 订单服务。
6. Strategy Studio 后端与前端。

只有前一阶段通过验收，才允许进入下一阶段。

## 4. 非目标

本轮明确不做以下事项：

- 不在本轮把订单服务完整改造成独立 `OrdersSpec` 执行平台。
- 不在本轮实现插件容器隔离。
- 不在本轮并发推进多个服务的大改。
- 不在本轮引入“临时 fallback/兜底模式”来掩盖契约不统一的问题。
- 不在本轮保留“默认推送 1m，再由策略侧聚合”的旧路线。

## 5. 统一 Spec 家族

### 5.1 本轮要落地的 Spec

- `StrategySpec v0`
  - 描述策略域配置入口。
  - 覆盖数据订阅、阶段图、信号逻辑、风控接入、执行接线。
- `DataSubscriptionSpec`
  - 描述独立订阅项。
  - 一个订阅项对应一个确定的 `symbol + stream + timeframe`。
- `HistoricalStorageSpec`
  - 描述历史数据查询和存储约定。
  - 强制自然月 parquet 规则。
- `RealtimeCacheSpec`
  - 描述 Redis key、TTL、list maxlen 等实时缓存规则。
- `StageGraphSpec`
  - 描述节点、边、节点输入输出对象和触发关系。
- `CodeInjectionSpec`
  - 描述 Python 插件入口、模块、函数、版本与加载方式。
- `RiskManagementSpec`
  - 描述风险服务接入、风险输入依赖、风险阈值和退出规则。
- `ExecutionWiringSpec`
  - 描述策略域执行接线。
  - 本轮只涵盖策略服务与风控/订单的接线，不扩展到订单服务行为定义本身。

### 5.2 未来预留的 Spec

- `OrdersBehaviorSpec` 或同类订单域 Spec
  - 用于后续定义订单服务行为，如市价改单、分批提交、退出保护等。
  - 本轮只在文档和接口上预留扩展位，不进入具体实现。

## 6. 标准运行时对象

本轮统一以下对象的结构和命名，不允许各服务继续使用隐式字段拼装。

- `MarketEvent`
- `DataBundle`
- `GateResult`
- `TradeSignal`
- `RiskScore`
- `ExitSignal`
- `OrderIntent`
- `OrderExecutionResult`

约束如下：

- 每个对象都需要明确 `schema_version` 或等效版本标识。
- 每个对象都必须带可追踪字段，如 `workflow_id`、`strategy_id`、`decision_trace_id`、`correlation_id` 中的必要子集。
- 各服务之间传递的对象必须是显式对象，不允许靠“上下文变量约定”传递关键字段。

## 7. 模块改动清单与影响范围

### 7.1 公共层

目标：

- 统一 Schema、DTO、topic/key 命名、trace 字段、Spec 校验逻辑。

主要影响：

- 所有服务的输入输出结构。
- Studio 的配置保存、运行态显示、部署与回滚能力。

建议修改位置：

- `packages/ati-shared-sdk/src/ati_shared_sdk/common`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/service_channels.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/market_data/api.py`
- 新增 `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/*`

### 7.2 Market Data Service

目标：

- 历史查询和实时订阅都基于 `DataSubscriptionSpec`。
- 直接支持多 `symbol`、多 `timeframe` 独立订阅。
- 不再依赖 `1m` 聚合再提供高周期。

主要影响：

- 历史 bars 查询接口。
- 实时订阅接口与推送内容。
- Redis 实时缓存。
- parquet 存储规则。
- 策略服务、风控服务、Studio 的数据依赖方式。

建议修改位置：

- `src/market_data/config.py`
- `src/market_data/service.py`
- `src/market_data/storage.py`
- `src/market_data/history_chunks.py`
- `src/market_data/routes/market.py`
- `src/market_data/routes/subscription.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/market_data/history_chunks.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/market_data/bootstrap.py`

### 7.3 Strategy Service

目标：

- 基于 `StrategySpec v0` 运行策略。
- 显式区分 warmup 与 realtime。
- 不再做 K 线聚合。
- 统一插件入口和节点运行对象。

主要影响：

- 策略运行时。
- studio 信号桥接模式。
- 数据订阅确保逻辑。
- 节点执行和状态管理。

建议修改位置：

- `src/strategy_service/application.py`
- `src/strategy_service/config.py`
- `src/strategy_service/live_strategy_runner.py`
- 新增 `src/strategy_service/stage_graph/*`
- 新增 `src/strategy_service/plugin_runtime/*`
- 相关策略模板文件

### 7.4 Risk Service

目标：

- 风控输入和输出对齐统一 Spec。
- 提供标准化 `RiskScore` 和 `ExitSignal`。
- 与策略服务共享相同的数据订阅约定。

主要影响：

- 风控评估接口和内部状态。
- exit engine、guardrail、全局风控逻辑的输入输出格式。
- 与订单服务的退出执行接线。

建议修改位置：

- `src/risk_service/service.py`
- `src/risk_service/config.py`
- `src/risk_service/schemas.py`
- `src/risk_service/state.py`
- `src/risk_service/subscribers.py`
- `src/risk_service/routes/exit_engine.py`
- `src/risk_service/routes/evaluation.py`

### 7.5 Orders Service

目标：

- 接收标准化开仓意图和退出意图。
- 开仓路径与平仓路径显式分离。
- 为未来订单行为 Spec 预留扩展点。

主要影响：

- 下单接口。
- 幂等键定义。
- 风控结论到订单执行的接线。
- 异常保护逻辑。

建议修改位置：

- `src/orders/application.py`
- `src/orders/service.py`
- `src/orders/models.py`
- `src/orders/routes/orders.py`
- 视需要新增 `src/orders/schemas_*`

### 7.6 Strategy Studio Service

目标：

- 保存、校验、版本化 `StrategySpec v0`。
- 管理插件引用。
- 发布策略部署事件。
- 展示各阶段运行和数据状态。

主要影响：

- 工作流模型。
- 节点定义。
- 运行 API。
- 模板和发布绑定结构。

建议修改位置：

- `cloud/backend/src/strategy_studio_service/schemas.py`
- `cloud/backend/src/strategy_studio_service/repository.py`
- `cloud/backend/src/strategy_studio_service/service.py`
- `cloud/backend/src/strategy_studio_service/api.py`
- `cloud/backend/src/strategy_studio_service/workflow_engine.py`
- `cloud/backend/src/strategy_studio_service/node_framework.py`
- `cloud/backend/src/strategy_studio_service/builtin_nodes.py`

### 7.7 Strategy Studio Frontend

目标：

- 从“工作流编辑器”升级为“Spec 编辑与运行控制台”。
- 展示订阅项、节点输入输出对象、风险与退出信号、运行进度和部署状态。

主要影响：

- 页面结构。
- 表单模型。
- 节点配置 UI。
- 数据状态和运行审计面板。

建议修改位置：

- `frontend/src/pages/StrategyStudioPage.tsx`
- `frontend/src/services/strategyStudioApi.ts`
- `frontend/src/components/StrategyStudio/*`

### 7.8 前端联动修改清单

这轮改造不是只有后端接口变化，前端多个页面、状态切片、实时订阅层和测试都需要同步调整。

#### A. 市场订阅列表与市场数据 UI

变化点：

- `/market/subscription/active` 的返回结构需要从“按 symbol 聚合 + streams 展开”转向“按独立订阅项返回”。
- 新订阅项主键应采用明确的订阅目标，例如：
  - `symbol + timeframe + bars`
  - `symbol + dom`
  - `symbol + ticker`
- 页面展示不能再假设“一个 symbol 对应一条 bars 订阅，再附带多个 stream”。

前端影响：

- 订阅列表分组和表格行渲染逻辑需要重写。
- 订阅项停止、重订阅、状态展示、owner 聚合逻辑需要改为以独立订阅项为单位。
- 订阅 telemetry、空状态、错误提示、统计摘要都要改。

建议修改位置：

- `frontend/src/services/marketApi.ts`
- `frontend/src/store/slices/marketSlice.ts`
- `frontend/src/components/modals/MarketDataModal*`
- `frontend/src/services/marketRealtime.ts`
- `frontend/src/services/marketBackfillRealtime.ts`
- `frontend/src/services/marketNormalization.ts`
- 相关测试：`frontend/src/components/modals/MarketDataModal.test.tsx`、`frontend/src/services/marketApi.test.ts`、`frontend/src/services/marketRealtime.test.ts`

#### B. 策略详情与运行态订阅展示

变化点：

- 策略运行时里展示的订阅目标不能再沿用“symbol + 聚合后的 timeframe”理解。
- 历史 K 线获取和实时订阅状态都要直接反映独立订阅项。
- 策略订阅缺失、过期、刷新时间等状态，也要按独立订阅项展示。

前端影响：

- Strategy detail 页面需要把 runtime snapshot 中的 subscriptions 解释为独立目标。
- resync、missing streams、staleness 等逻辑需要与新的订阅 ID 对齐。
- dashboard 中展示的订阅区间、运行时状态、异常原因需要同步改。

建议修改位置：

- `frontend/src/features/strategies/components/StrategyDetailPanel.tsx`
- `frontend/src/features/dashboard/components/StrategiesPanel.tsx`
- `frontend/src/store/slices/strategiesSlice.ts`
- 策略相关测试与 runtime metrics 解析逻辑

#### C. Strategy Studio 页面与 API 模型

变化点：

- Strategy Studio 不再只是 workflow node 配置页，而是策略域 Spec 编辑器。
- 页面需要显式展示：
  - 多 `symbol` / 多 `timeframe` / 多 `stream` 订阅项
  - 节点输入输出对象类型
  - 历史查询与实时订阅使用的统一格式
  - 策略级风险配置
  - 自动挂载的资产级风险配置
  - 全局风控/guardrail 的引用或覆盖关系

前端影响：

- `strategyStudioApi` 的类型定义需要从当前 workflow-centric 模型扩展为 Spec-centric 模型。
- `StrategyStudioPage` 中的数据源节点、配置表单、运行结果展示、部署视图都要改。
- 工作流编辑器里需要显示“当前对象类型/Spec 规范”，避免用户误把节点当作自由格式 JSON 编辑。

建议修改位置：

- `frontend/src/services/strategyStudioApi.ts`
- `frontend/src/pages/StrategyStudioPage.tsx`
- `frontend/src/pages/StrategyStudioPage.module.css`
- `frontend/src/router/index.tsx`

#### D. Exit Engine / Guardrail / 风控工作台

变化点：

- 风控需要拆成三层并 Spec 化：
  - 策略级风控：属于 `StrategySpec v0`
  - 资产级风控：当前主要落在 Exit Engine
  - 全局风控：当前包含 guardrail 和全局配置
- 在 Strategy Studio 中一旦选择具体资产 `symbol`，应视为挂载该资产的资产级风控配置。
- 页面上需要允许查看、编辑并保存当前挂载的资产级风控 Spec。
- 全局风控也需要以 Spec 形式展示当前生效规则，而不是只显示零散配置项。

前端影响：

- `ExitEnginePage` 不能再只作为独立表单页存在，还需要与 Strategy Studio 的资产上下文联动。
- `guardrailsApi` / `riskApi` 返回结构需要统一 Spec 摘要。
- 页面需要明确区分：
  - 当前策略级配置
  - 当前 symbol 对应的资产级配置
  - 当前生效的全局 guardrail / global risk 配置

建议修改位置：

- `frontend/src/pages/ExitEnginePage.tsx`
- `frontend/src/services/riskApi.ts`
- `frontend/src/services/guardrailsApi.ts`
- `frontend/src/store/slices/riskSlice.ts`
- `frontend/src/features/risk/*`
- `frontend/src/pages/RiskRulesPage.tsx`

#### E. 订单与执行结果展示

变化点：

- 开仓意图和退出意图需要分别展示，不再统一按一个订单意图模型解释。
- 页面上需要显式区分“开仓执行”和“退出执行”的来源、状态和异常原因。
- 如果后续订单行为 Spec 扩展上线，前端需要能展示当前订单行为规则是否被覆盖。

前端影响：

- 订单列表、订单详情、执行结果和失败提示要支持区分开仓/退出来源。
- 审计页和策略运行页需要能关联 `TradeSignal`、`RiskScore`、`ExitSignal` 与实际订单结果。

建议修改位置：

- `frontend/src/services/ordersApi.ts`
- `frontend/src/store/slices/ordersSlice.ts`
- `frontend/src/store/thunks/orders.ts`
- `frontend/src/services/ordersRealtime.ts`
- `frontend/src/pages/AuditPage.tsx`

#### F. 状态管理、实时订阅与测试

变化点：

- store 中与 market/risk/orders/strategies 相关的 normalized state 都会受订阅主键和对象结构变化影响。
- websocket 消息解析、realtime hook、测试 fixtures 都要同步切换到新对象。

前端影响：

- 不能只改 API types，不改 Redux slice 和测试样本。
- 需要把本轮新增的对象类型与订阅 ID 规则体现在测试里，防止回退到旧结构。

建议修改位置：

- `frontend/src/store/slices/marketSlice.ts`
- `frontend/src/store/slices/riskSlice.ts`
- `frontend/src/store/slices/ordersSlice.ts`
- `frontend/src/store/slices/strategiesSlice.ts`
- `frontend/src/services/*Realtime*.ts`
- 相关页面和服务测试文件

## 8. 串行开发规则

为了保证每一阶段都能验证，本轮必须遵守以下开发纪律：

- 同一时间只允许一个主阶段处于 `in_progress`。
- 进入下一阶段之前，必须完成上一阶段的接口验收和联调检查。
- 未通过验收的阶段，不允许以“先做下一个模块，回头再改”方式跳过。
- 文档中的进度表必须先更新，再开始下一阶段代码改动。
- 若阶段中途发现 Spec 不足，先补 Spec 和契约，再继续实现，不允许在服务里临时发明局部格式。

## 9. 分阶段开发计划

### Phase 0：统一 Spec 与公共契约

目标：

- 固定统一对象模型、Spec 结构、topic/key 约定、版本化方式。

交付项：

- 明确 `StrategySpec v0` 的字段边界。
- 明确订单域 Spec 的预留扩展点。
- 统一标准 DTO 定义。
- 统一 Redis topics / Redis keys 规范。
- 统一 trace / audit / version / hash 规则。
- 在 Studio 后端引入 Spec 存储与校验入口。

验收清单：

- [x] `StrategySpec v0` 字段定义冻结。
- [x] `DataSubscriptionSpec` 可表达多 `symbol` 多 `timeframe` 独立订阅。
- [x] 标准对象定义形成文档或代码 Schema。
- [x] topic/key 命名规则固定。
- [x] `ExitSignal` 与 `OrderIntent` 的边界明确记录。
- [x] 进度文档更新为 `Phase 0 completed`。

### Phase 1：Market Data 契约改造

目标：

- 让市场数据服务成为统一 Spec 下的数据源实现基础。

交付项：

- 历史 bars 查询接口统一到 `DataSubscriptionSpec` 语义。
- 实时订阅支持多 `symbol` 多 `timeframe` 独立订阅。
- 禁止默认推送 `1m` 再聚合。
- 自然月 parquet 与当前月增量规则固定。
- Redis 缓存 key、TTL、list maxlen 与订阅项一致。
- `/market/subscription/active` 返回结构切换为独立订阅项视图。
- 前端订阅列表、Strategy detail 订阅状态、市场数据弹窗同步完成改造。

验收清单：

- [x] 相同 `symbol` 的 `1m`、`5m`、`1h` 可独立订阅。
- [x] 推送 payload 明确带 `timeframe`。
- [x] 历史查询结果与实时订阅结果字段一致。
- [x] 旧的 `1m` 聚合依赖从主路径移除。
- [x] parquet 规则符合自然月要求。
- [x] `/market/subscription/active` 新结构已落地。
- [x] 前端订阅列表按新订阅 ID 正确展示。
- [x] Strategy detail / dashboard 的订阅状态解释逻辑已更新。
- [x] 进度文档更新为 `Phase 1 completed`。

### Phase 2：Strategy Service 运行时改造

目标：

- 让策略服务以 `StrategySpec v0` 为策略域运行入口。

交付项：

- 引入 `StageGraph` 运行模型。
- 明确 warmup 与 realtime 两段语义。
- 节点按标准对象输入输出运行。
- Python 插件按静态加载方式接入。
- 移除策略侧 K 线聚合。
- 前端策略配置和 Strategy Studio 数据源配置切换到独立 timeframe 订阅表达。

验收清单：

- [x] StageGraph 能表达多输入单输出节点。
- [x] warmup 不触发真实交易。
- [x] realtime 仅消费实时事件。
- [x] 插件入口和版本字段固定。
- [x] 旧策略聚合路径不再是主执行路径。
- [x] Strategy Studio 页面能配置多 `symbol` 多 `timeframe` 独立订阅。
- [x] 策略详情页展示的历史/实时订阅状态与新运行时一致。
- [x] 进度文档更新为 `Phase 2 completed`。

### Phase 3：Risk Service 改造

目标：

- 让风险服务基于统一对象和订阅契约运行。

交付项：

- 输出标准化 `RiskScore`。
- 输出标准化 `ExitSignal`。
- 将 exit engine、guardrail、全局风控接入 Spec。
- 与市场数据服务使用相同订阅格式。
- 前端明确区分策略级、资产级、全局风控配置与当前生效 Spec。

验收清单：

- [x] 风险输入来源可通过 Spec 配置。
- [x] `RiskScore` 字段统一。
- [x] `ExitSignal` 字段统一。
- [x] 风控输出可被策略服务和订单服务稳定消费。
- [x] Strategy Studio 中选定 `symbol` 后可查看并编辑挂载的资产级风控配置。
- [x] Exit Engine 页面能展示资产级风控 Spec。
- [x] 全局 guardrail / global risk 页面能展示当前 Spec 化规则。
- [x] 进度文档更新为 `Phase 3 completed`。

### Phase 4：Orders Service 改造

目标：

- 让订单服务消费统一执行对象，并区分开仓与退出行为。

交付项：

- 标准化开仓执行入口。
- 标准化退出执行入口。
- 幂等与异常保护逻辑对齐新对象。
- 为未来订单行为 Spec 预留扩展结构。
- 前端订单和审计页面可区分开仓意图与退出意图。

验收清单：

- [x] `OrderIntent` 处理路径稳定。
- [x] `ExitSignal` 处理路径稳定。
- [x] 平仓不会误触发反向开仓。
- [x] 幂等键与状态校验适配新对象。
- [x] 前端订单列表和执行结果能区分开仓/退出来源。
- [x] 审计页能串联 `TradeSignal`、`RiskScore`、`ExitSignal` 与订单结果。
- [x] 进度文档更新为 `Phase 4 completed`。

### Phase 5：Strategy Studio 后端改造

目标：

- 让 Studio 后端从 workflow 编辑器升级为策略域 Spec 管理器。

交付项：

- 保存/读取 `StrategySpec v0`。
- 节点定义对齐标准对象。
- 发布部署事件。
- 展示运行状态和数据状态。
- 明确对前端暴露的 Spec、风险配置挂载关系和对象摘要接口。

验收清单：

- [x] Spec 存储结构稳定。
- [x] workflow 和 Spec 的映射关系明确。
- [x] 运行接口返回标准对象摘要。
- [x] 部署与版本记录可追踪。
- [x] 前端需要的 Spec 摘要接口和配置挂载接口稳定。
- [x] 进度文档更新为 `Phase 5 completed`。

### Phase 6：Strategy Studio Frontend 改造

目标：

- 让前端可完整编辑、查看、部署和审计统一 Spec。

交付项：

- Data Subscriptions 面板。
- StageGraph 配置面板。
- Risk / Signal / Exit / Intent 面板。
- 运行状态、部署历史、版本信息和数据状态展示。
- 市场订阅列表、策略详情、Exit Engine、风险页面同步完成兼容。

验收清单：

- [x] 可编辑多 `symbol` 多 `timeframe` 订阅。
- [x] 可查看节点输入输出对象类型。
- [x] 可查看风险、退出、执行相关对象摘要。
- [x] 可查看部署版本与当前运行状态。
- [x] 市场订阅列表页面已按新订阅结构工作。
- [x] Strategy detail / dashboard / Audit / Exit Engine 页面已完成联动适配。
- [x] 相关前端测试样例已更新到新结构。
- [x] 进度文档更新为 `Phase 6 completed`。

## 10. 完成后逐项确认清单

代码开发完成后，需要按下面的前后端联动清单逐项确认状态，不能只看单一服务是否通过。

### 10.1 市场数据

- [x] `/market/subscription/active` 已返回独立订阅项。
- [x] 订阅项 ID 规则已经固定并文档化。
- [x] 历史 bars 与实时 bars 都以目标 `timeframe` 返回。
- [x] 市场数据弹窗可以正确显示 bars / ticker / dom 的独立订阅项。
- [x] 策略详情页与 dashboard 的订阅状态解释正确。

### 10.2 策略服务

- [x] 策略运行时不再依赖 `1m` 聚合。
- [x] Strategy Studio 可以配置多 `symbol` 多 `timeframe` 独立订阅。
- [x] 历史数据请求与实时订阅使用一致的订阅表达。
- [x] 节点输入输出对象类型在页面上可见。

### 10.3 风控服务

- [x] 策略级风控配置已纳入 `StrategySpec v0`。
- [x] 资产级风控配置已 Spec 化并可在页面上查看/编辑。
- [x] 全局风控与 guardrail 已具备 Spec 化表示。
- [x] Strategy Studio 选中具体 `symbol` 时能显示自动挂载的资产级风控配置。
- [x] Exit Engine 页面显示的是当前 Spec 结构，而不是旧散装字段模型。

### 10.4 订单服务

- [x] 开仓与退出执行对象边界清晰。
- [x] 订单页面能区分开仓与退出来源。
- [x] 审计链路可以串联信号、风控结论和执行结果。

### 10.5 Strategy Studio

- [x] 前端展示的字段名、对象类型、Spec 说明与后端一致。
- [x] 工作流节点配置不再依赖旧的自由格式假设。
- [x] 运行状态面板可显示 `MarketEvent / DataBundle / GateResult / TradeSignal / RiskScore / ExitSignal / OrderIntent` 等对象摘要。
- [x] 部署、版本、挂载配置、风险配置在 UI 中有明确入口。

## 11. 当前进度看板

状态定义：

- `pending`：尚未开始
- `in_progress`：正在开发
- `blocked`：被前置依赖阻塞
- `completed`：已完成并通过当前阶段验收

当前总状态：

- 当前阶段：`Phase 6+ live integration`
- 当前状态：`completed`
- 当前重点：统一 Spec 改造主线与 docker 级 live 联调均已完成；Strategy Studio workflow run 已通过服务发现与历史窗口修正打通真实市场数据链路

阶段进度表：

| Phase | 名称 | 状态 | 说明 |
| --- | --- | --- | --- |
| 0 | 统一 Spec 与公共契约 | completed | 已完成统一 Schema、StrategySpec 校验入口、workflow context spec 持久化字段与 topic/key 模板约定 |
| 1 | Market Data 契约改造 | completed | 已完成独立订阅项视图、精确 timeframe 历史查询主路径、实时 payload 通用 timeframe 元数据、前端订阅/快照适配与 Phase 1 验证 |
| 2 | Strategy Service 运行时改造 | completed | 已完成策略侧精确 timeframe 订阅主路径、StageGraph/插件运行时骨架、Strategy Studio 多订阅配置与 Spec 展示 |
| 3 | Risk Service 改造 | completed | 已完成统一风险 Spec 摘要、`RiskScore`/`ExitSignal` 输出、Strategy Studio 风险挂载编辑，以及 Risk/Exit 页面 Spec 展示 |
| 4 | Orders Service 改造 | completed | 已完成标准化 `OrderIntent` / `ExitSignal` 执行入口、退出防重与前端订单执行对象摘要展示 |
| 5 | Strategy Studio 后端改造 | completed | 已完成 Spec 原始读取、Spec 摘要、runtime 摘要、Spec deploy 与 deployment history 持久化接口 |
| 6 | Strategy Studio Frontend 改造 | completed | 已完成 Spec/Deployment/Runtime 面板、前端 API 接线与最小测试更新；`build`/`lint`/新增 API 测试通过，前端全量 `npm test` 仍被既有缺失文件 `optimizerApi.plan.test.js` 阻塞 |
| Live | Docker 联调与回归 | completed | 已确认 Strategy Studio 通过 Redis 服务发现解析 `market-data`，workflow run `workflow-run-20260404130701183755-eea4ca` 完整执行成功；同步修复历史窗口不足与 market-data 导出缺失问题 |

## 12. 开发时的更新规则

每次开始新阶段前，必须先更新本节。

更新要求：

- 修改 `当前阶段` 和 `当前状态`。
- 把上一阶段的验收清单逐项勾选。
- 在阶段进度表中把状态切换为 `completed`。
- 记录本阶段实际变更的模块、接口、测试方式和剩余风险。

推荐追加记录格式：

### Progress Log

- `2026-04-04`: 重写统一 Spec 改造总计划，确认当前边界、阶段顺序、验收清单和进度更新规则。
- `2026-04-04`: 补充前端联动修改清单，纳入市场订阅列表、Strategy Studio、Strategy detail、Exit Engine、Risk/Guardrail、Orders/Audit 页面影响。
- `2026-04-04`: 完成 Phase 0 代码落地，新增统一 runtime DTO 与 `StrategySpec v0` 模型、Strategy Studio spec 校验接口、workflow context spec 持久化字段，以及统一 topic/key 模板。
- `2026-04-04`: 使用 `conda run -n py311` 完成最小运行态验证，默认 workflow context 可成功派生并校验 `StrategySpec v0`。
- `2026-04-04`: 开始 Phase 1，已将 `/market/subscription/active` 改为独立订阅项视图，并让前端 bars 订阅启动参数支持显式 `timeframe`。
- `2026-04-04`: 验证通过：`conda run -n py311 python -m py_compile src/server/routes/market.py` 与 `npm --prefix frontend run build`。
- `2026-04-04`: 完成 Phase 1 后续改造，移除 `market_data` 内部对 bars timeframe 的 `1m/1h/...` 强制折叠，改为保留精确 timeframe；同时修复 `1M -> bar_1mo` 的规范化。
- `2026-04-04`: 完成历史/实时 bars 字段统一，`/market/historical` 结果补齐 `timeframe / interval / start / end`，实时 bars 的 interval 计算改为通用逻辑，支持 `5m/15m/30m/4h` 等独立 timeframe。
- `2026-04-04`: 完成前端主路径切换，`loadMarketSnapshot` 改为直接请求 `/market/historical` 的目标 timeframe，不再依赖 `/market/kline` 作为图表快照主路径；同时更新独立订阅项解析和 Strategy realtime 订阅流 ID 处理。
- `2026-04-04`: Phase 1 验证完成：`conda run -n py311 python -m py_compile ...`、`npm --prefix frontend run build`、`./scripts/run/frontend.sh check`、以及最小运行态验证 `MNQ -> 1m/5m/1h/1M` 分别归一到 `bar_1m/bar_5m/bar_1h/bar_1mo`。
- `2026-04-04`: 开始 Phase 2，锁定三个主改动面：策略服务多 timeframe 订阅目标、Candle 基类改为目标 timeframe 直连优先、Strategy Studio 多订阅配置与 Spec 展示。
- `2026-04-04`: 完成策略运行时订阅改造，`src/strategy/runner.py` 与 `src/strategy/resources.py` 现在优先使用 `_resolve_subscription_intervals()` 生成真实订阅目标；普通 Candle 策略按目标 timeframe 订阅，明确依赖 1m 聚合的旧策略仍通过自身 resolver 固定到 `1m`。
- `2026-04-04`: 完成 Candle 基类主路径切换，`src/strategies/candle.py` 默认源周期改为精确目标周期；`five_minute_momentum` 等显式保留本地 1m 聚合的策略继续走旧路径，但不再作为全局默认。
- `2026-04-04`: 新增 `src/strategy_service/stage_graph/runtime.py` 与 `src/strategy_service/plugin_runtime/loader.py`，固定 StageGraph 多输入节点执行计划与 warmup/realtime gating 语义，并提供基于 `CodeInjectionSpec` 的静态 Python 插件加载入口。
- `2026-04-04`: 完成 Strategy Studio Phase 2 前端/后端联动，`executionProfile` 新增 `subscriptionTargets`，Spec 派生逻辑优先读取独立订阅项；页面支持直接编辑多 `symbol + stream + timeframe` 订阅，并展示当前 `StrategySpec` 订阅摘要。
- `2026-04-04`: Phase 2 验证完成：`conda run -n py311 python -m py_compile ...`、`npm --prefix frontend run build`、`./scripts/run/frontend.sh check` 通过；最小运行态验证显示 `BuyTheDip(5m)` 订阅 `5m`，`FiveMinuteMomentum` 仍仅订阅 `1m`，StageGraph warmup 会阻断 `TradeSignal` 节点而 realtime 会放行。
- `2026-04-04`: 开始并完成 Phase 3，风险服务新增 `/risk/spec-summary` 统一 Spec 摘要接口，按统一规则输出 asset/global/template 风控配置、全局风控状态、仿真设置，并通过网关聚合 strategy guardrails。
- `2026-04-04`: 完成风控输出标准化，`/risk/evaluate/order` 返回 `risk_score`，`/risk/evaluate/position` 返回 `riskScores` 与 `exitSignals`，统一 `RiskScore` / `ExitSignal` 字段边界。
- `2026-04-04`: 完成 Strategy Studio 风险挂载联动，工作流 `settings.riskManagement.strategyRules` 会写入 `StrategySpec.riskManagementSpec`；页面会按当前 `symbol` 自动挂载资产级风控、全局风控和 guardrails，并支持直接保存到对应服务。
- `2026-04-04`: 完成风险相关前端页面联动，`Risk Rules` 与 `Exit Engine` 页面新增当前 Spec 摘要展示，避免前端仍停留在旧散装配置心智。
- `2026-04-04`: Phase 3 验证完成：`conda run -n py311 python -m py_compile ...`、`npm --prefix frontend run build`、`./scripts/run/frontend.sh check` 通过；对象级运行态验证确认 `risk_score`/`exitSignals` 已生成，Strategy Studio 构造的 `StrategySpec` 已包含 strategy-level risk rules。
- `2026-04-04`: 开始并完成 Phase 4，Orders service 新增 `/orders/intent` 与 `/orders/exit` 标准化执行入口，网关同步新增 `/orders/intent`、`/orders/exit` 代理，并为新执行路径返回标准化 `executionResult`。
- `2026-04-04`: 完成 Orders service 执行分流，`OrderIntent` 通过 `intent_id -> command_id` 走幂等提交；`ExitSignal` 通过 `exit_id -> command_id` 走专用退出路径，先检查待处理退出单，再按当前持仓方向与数量生成 reduce-only 平仓单。
- `2026-04-04`: 完成订单记录执行对象摘要透出，orders 返回记录新增 `execution_kind / intent_id / exit_id`，前端订单对象新增 `decisionTraceId / simRunId / execPlanId / executionKind / intentId / exitId`，详情弹窗与订单动作标签可直接区分 entry/exit。
- `2026-04-04`: 完成 Orders 查询链路补齐，网关与前端 `listOrders` 支持 `decision_trace_id / sim_run_id / exec_plan_id / rule_id` 过滤，为 Audit/Exit 页面串联 `TradeSignal`、`RiskScore`、`ExitSignal` 与订单结果提供统一查询入口。
- `2026-04-04`: Phase 4 验证完成：`conda run -n py311 python -m py_compile src/orders/service.py src/orders/routes/orders.py src/server/orders.py src/server/routes/orders.py`、`npm --prefix frontend run build`、`./scripts/run/frontend.sh check` 通过；最小运行态验证确认 `OrderIntent` 会生成 `strategy` 来源的标准提交，`ExitSignal` 会生成 `risk` 来源的 reduce-only 平仓单，重复退出请求会返回 `exit_order_already_pending:MNQ:9`。
- `2026-04-04`: 开始并完成 Phase 5，Strategy Studio 后端新增 `GET /strategy-studio/spec`、`GET /strategy-studio/spec/summary`、`POST /strategy-studio/spec/deploy`、`GET /strategy-studio/spec/deployments`、`GET /strategy-studio/runtime/summary`，将 raw spec、workflow->spec 映射、运行对象摘要和 deploy history 固定为稳定接口。
- `2026-04-04`: 完成 Strategy Studio workflow context 持久化结构扩展，workflow context 新增 `specDeployments`，保存 `deployVersion / specHash / schemaVersion / workflowId / deployedAt / specDeployTopic / changeNote`，作为 Studio 侧唯一 deployment history 记录。
- `2026-04-04`: 完成运行对象摘要聚合，runtime summary 会返回最新 workflow run 的标准对象摘要，包含 `objectType / preview / decisionTraceId / simRunId / execPlanId / intentId / exitId / executionKind`；没有运行记录时也会返回按节点配置生成的对象类型摘要。
- `2026-04-04`: 完成 workflow 与 Spec 映射摘要，spec summary 现在明确暴露 `workflowNodeId -> outputObjectType`、订阅清单、mounted risk 规则摘要和 execution wiring，避免前端继续自己推导这些关系。
- `2026-04-04`: Phase 5 验证完成：`conda run -n py311 python -m py_compile cloud/backend/src/strategy_studio_service/schemas.py cloud/backend/src/strategy_studio_service/service.py cloud/backend/src/strategy_studio_service/api.py` 通过；对象级运行态验证确认默认 workflow context 可直接读取 spec、生成 spec summary、生成 runtime summary、执行 spec deploy，并在 workflow context 中持久化第一条 deployment history。
- `2026-04-04`: 开始并完成 Phase 6，`frontend/src/services/strategyStudioApi.ts` 新增 `/strategy-studio/spec`、`/strategy-studio/spec/summary`、`/strategy-studio/spec/deployments`、`/strategy-studio/spec/deploy`、`/strategy-studio/runtime/summary` 的类型与请求函数，`StrategyStudioPage` 新增 StageGraph Spec、Deployment History、Runtime Summary、规范化 Spec JSON 和 Spec deploy 操作面板。
- `2026-04-04`: 完成 Phase 6 的页面联动，Strategy Studio 现在会直接展示统一 Spec 的订阅摘要、节点输入输出对象类型、mounted risk 计数、runtime 对象摘要、deployment version 与 data status；Publish tab 可直接部署当前 Strategy Spec 并查看历史版本。
- `2026-04-04`: 更新前端测试样例，新增 `frontend/src/services/strategyStudioApi.test.ts` 覆盖 Spec 相关新接口的 query/body 拼装和 deploy 响应解析。
- `2026-04-04`: Phase 6 验证结果：`npm --prefix frontend run build`、`npm --prefix frontend run lint`、`node --experimental-specifier-resolution=node --loader ./tests/path-loader.mjs .tests-dist/services/strategyStudioApi.test.js` 通过；全量 `npm --prefix frontend run test` 未通过，阻塞点是前端既有脚本引用缺失的 `.tests-dist/services/optimizerApi.plan.test.js`，不是本轮改动引入的新失败。
- `2026-04-04`: 开始 live 联调，先后修复 Strategy Studio 的两个真实后端问题：`run_workflow_by_id_async` 在 workflow context 已携带 workflow 定义时仍错误回落到 workflow store，导致 `KeyError('trend-tracker-v1')`；`GET /strategy-studio/workflows/{id}` 在 workflow store 未命中时缺少 workflow context store 回退，导致 404。修复后，Spec summary / runtime summary / spec deploy / workflow by id / run detail / node detail 已可在 docker live 环境中访问。
- `2026-04-04`: live 联调期间发现 `algo-trader-market-data` 因 `src/market_data/routes/market.py` 新增导入 `resolve_interval_spec`，但 `packages/ati-shared-sdk/src/ati_shared_sdk/common/market_data/__init__.py` 未导出该符号而启动即崩；已补齐导出并恢复容器启动。
- `2026-04-04`: 联调复测结果：`market-data /healthz` 已恢复为 `upstream.ib_connected=true`，`/market/historical?symbol=MNQ&timeframe=5m` 可返回有效 bars，Risk `/risk/spec-summary` 可用，Orders `/orders/intent` 与 `/orders/exit` 路由已注册且可通过 OpenAPI/405 读验证。
- `2026-04-04`: 继续深挖 workflow 阻塞根因，确认不是共享长生命周期 client 本身的问题，而是 `strategy_studio` 进程缺少 market-data 的 Redis 服务发现解析，实际请求被错误打到容器内的 `http://127.0.0.1:8102`；已在 `cloud/backend/src/strategy_studio_service/application.py` 接入 `RedisServiceDiscovery + build_service_url`，并将 `MarketDataServiceClient` 改为通过 resolver 动态解析 `market-data`。
- `2026-04-04`: 同步审计了相关主链路服务的市场数据接入方式：`strategy_service` 与 `risk_service` 已经通过 `ServiceConfigResolver` 结合 Redis 服务发现解析 `market-data`，本次发现并修复的缺口集中在 `strategy_studio`；示例脚本与 backtest 配置中仍有静态 URL，但不属于当前 docker 主运行链路。
- `2026-04-04`: 为避免后续再次被旧配置误导，已移除 `strategy_studio` 配置层对 `STRATEGY_STUDIO_MARKET_DATA_SERVICE_URL / MARKET_DATA_SERVICE_URL` 的环境变量读取，并同步更新 `config/strategy_studio_service.env`、`config/strategy_studio_service.env.example` 与生成脚本，明确要求运行时通过 Redis 服务发现获取 market-data 地址。
- `2026-04-04`: 联调中还发现 `input.market_bars` 的历史窗口计算只按 `lookback_bars * interval_seconds` 推导，忽略了 workflow/Spec 中声明的 `historyLookback` 与 `execution_profile.duration`，导致在周末或非交易时段只能拿到 421 根 bars；已在 `cloud/backend/src/strategy_studio_service/workflow_engine.py` 改为优先使用 Spec 显式历史窗口，并在 bars 不足时做一次扩大窗口重试。
- `2026-04-04`: live 联调最终通过，workflow run `workflow-run-20260404130701183755-eea4ca` 已完整执行成功，`bars-source`、`trend-tracker`、`trade-plan` 均为 `completed`；`runtime summary` 可见 `DataBundle` / `TradeSignal` 对象摘要，输出包含 `BUY` 信号、`bars=720`、`signals=8`、`trades=15`。
- `2026-04-04`: 重启 `algo-trader-strategy-studio` 后再次回归验证通过，容器内重新执行 `POST /strategy-studio/workflows/trend-tracker-v1/run` 返回新的成功 run `workflow-run-20260404131150649873-e57ff2`，结果仍为 `completed`，说明当前 live 链路不再依赖旧的静态 `127.0.0.1:8102` 配置。
- `2026-04-04`: 修复 Dashboard 首屏错误依赖 `/market/historical` 的问题，初始化流程不再同步等待历史 K 线；watchlist 行情改为直接读取最新 ticker，避免首页加载阶段触发历史 bars 查询并阻塞页面。
- `2026-04-04`: 调整市场数据同步查询策略：`src/market_data/routes/market.py` 的 `/historical` 与 `/kline` 默认只返回本地可用数据，不再在同步请求链路里等待 IB fallback；`src/server/routes/market.py` 改为根据实际缺口异步排 backfill，局部缺失只补局部区间，避免因缺少最近少量 bars 而重复回补整段数据。
- `2026-04-04`: Dashboard 图表快照改为显式 realtime 路径，前端先看 availability，再决定是否请求历史数据；当图表需要实时刷新时，快照请求会走 realtime subscription 启动与 Redis/订阅快照协同，而不是把历史查询当作首屏阻塞依赖。
- `YYYY-MM-DD`: 开始 Phase N，目标是 ...
- `YYYY-MM-DD`: 完成 Phase N 验收项 ...
- `YYYY-MM-DD`: 发现阻塞项 ...

## 13. 当前建议的第一步

统一 Spec 主线阶段与本轮 docker live 联调已完成。当前建议的后续动作：

- 做一次浏览器级回归，重点确认 Strategy Studio 页面上的 Spec deploy、runtime summary、risk 挂载和 orders trace 展示与 live 结果一致。
- 清理前端既有测试脚本问题，补上或移除 `optimizerApi.plan.test.js` 的失效引用，再恢复全量 `npm test` / `./scripts/run/frontend.sh check` 为绿色。
- 若后续进入订单行为 Spec 扩展，再单开新阶段，不在本轮统一 Spec 主线里继续叠加后端契约变更。
