| 项目 | 状态 | 负责人 | 备注 |
| --- | --- | --- | --- |
| 后端架构与配置扩展 | 进行中 | TBD | 包含资源初始化、配置项落地 |
| Scanner 调度与执行模块 | 进行中 | TBD | 完成调度器、IB 接口封装与测试 |
| 子策略编排与指标归集 | 进行中 | TBD | 实现父子映射、指标归属逻辑 |
| 前端子策略监控标签页 | 进行中 | TBD | 展示子策略状态与 Scanner 结果 |
| 前端 Summary 标签页调整 | 进行中 | TBD | 差异化 K 线、DOM、Scanner 参数表单 |

# Scanner Strategy Architecture & UI Design

## 1. 概述
Scanner 策略被设计为一种编排型父策略，通过独立的调度器周期性触发 IB 异步扫描，筛选出 1–3 个符号并为其启动同模板的子策略实例。父策略本身不直接下单，而是统一维护配置、指标与风控归属。本文档给出后端模块划分、运行流程、接口契约以及配套的前端页面改造，开发人员可按此实现与验证。

## 2. 后端架构
### 2.1 配置与资源初始化
- **`src/strategy/config/settings.py`**
  - `StrategyServiceSettings` 保留 `scanner_defaults: ScannerDefaults`（包含 `max_children`, `scan_code`, `location_code`, `instrument`, `selection_limit` 等）等运行参数，并通过共享环境变量解析 Market Data 相关配置。
  - `.env.example` 与 `config/strategy_service.yaml` 仅保留 `STRATEGY_SCANNER_MAX_CHILDREN` 等 Scanner 字段，IB 连接参数由根目录 `.env` 中的共享 `IB_GATEWAY_*` 配置统一管理。

- **`src/strategy/services/resources.py`**
  - `StrategyServiceResources.initialise()` 创建并注入：
    - `ib_scanner_client: IBScannerClient`（若检测到共享 IB 配置与 Market Data 辅助组件）
    - `scanner_scheduler: ScannerScheduler`
    - `child_controller: ChildStrategyController`
    - `strategy_hierarchy: StrategyHierarchy`
  - 生命周期钩子在 `application.create_app()` 中启动 / 关闭调度器与可用的扫描器客户端。

- **共享依赖注入**：`StrategyServiceResources.shared_dependencies` 增加 `scanner_scheduler`, `ib_scanner_client`, `child_controller`, `strategy_hierarchy`，以便 `ScannerStrategy` 与其他组件访问。

### 2.2 模型与调度模块（`src/strategy/scanner/`）
- `models.py`
  - `ScannerScheduleConfig`: 周期类型（`hourly` / `daily` / `weekly` / `monthly`）、触发时间、时区、偏移策略（小时/日频有效）。
  - `ScannerSubscriptionSpec`: 对应 IB `ScannerSubscription` 字段以及扩展过滤（例如最小成交量、合约类型）。
  - `ScannerSelection`: 记录符号、排名、附加指标（涨幅、成交量、合约 ID 等）。

- `scheduler.py`
  - `ScannerScheduler`（基于 `asyncio`）：
    - `register(strategy_id: str, schedule: ScannerScheduleConfig, *, metadata)`
    - `unregister(strategy_id: str)`
    - `run_now(strategy_id: str)`（立即触发一次扫描）
  - 内部维护 `Dict[str, asyncio.Task]`，到点后通过事件总线 `event_dispatcher.send('scanner.tick', strategy_id=...)` 触发父策略。

- `engine.py`
  - `IBScannerClient`：封装 `ib_async.IB`。
    - `async fetch_once(spec: ScannerSubscriptionSpec) -> list[ScannerSelection]`
      - 调用 `reqScannerParameters`/`reqScannerData` 并转换为域模型。
    - `async stream(spec, handler)`：支持 60 秒 streaming，回调 `handler(selections: list[ScannerSelection])`。
  - 内部处理连接异常、重试与 IB 限速。

### 2.3 策略实现（`src/strategy/scanner/strategy.py`）
- `ScannerStrategy(BaseStrategy)` 参数：
  - `scanner_spec: ScannerSubscriptionSpec`
  - `schedule: ScannerScheduleConfig`
  - `child_strategy_type: str`
  - `child_parameters: dict[str, Any]`
  - `max_children: int`
  - `selection_limit: int`
  - `run_on_start: bool`
- 生命周期：
  - `on_start` 注册调度任务，`run_on_start` 为真时立刻扫描。
  - `on_stop` 取消调度并托管子策略回收。
  - `on_market_event` 处理：
    - `scanner.tick` → 调用 `run_scan()`。
    - `child.metrics` / `child.error` → 更新快照。
  - `run_scan()`：
    1. 调用 `IBScannerClient.fetch_once`。
    2. 选取前 `selection_limit` 个符号。
    3. `child_controller.sync_children(...)` 同步子策略运行。
    4. 通过 `StrategyPerformanceService.publish_runtime_snapshot()` 写入父策略快照（包括候选列表、上次扫描时间、触发原因）。
  - `generate_orders()` 返回空列表，保持父策略不直接报单。

### 2.4 子策略控制与指标归属
- `controller.py`
  - `ChildStrategyController`：
    - `sync_children(parent: StrategyReference, selections: list[ScannerSelection])`
    - 根据符号生成 `runner_id = f"{parent.identifier}::{symbol}"`。
    - 若实例存在则调用 `StrategyRunner.update_parameters(...)`；否则：
      1. `StrategyRegistry.create_instance(child_strategy_type, overrides)`。
      2. `StrategyManager.register_instance(...)`。
      3. `StrategyRunner.start_strategy(..., ignore_schedule=True)`。
    - 超出 `max_children` 的旧实例通过 `StrategyRunner.stop_strategy(child_id, reason='scanner-rebalance')` 关闭。

- `hierarchy.py`
  - `StrategyHierarchy`：维护父子映射、标的元数据，提供：
    - `register_parent(parent_id, *, metrics_owner_id)`
    - `map_child(parent_id, child_id, symbol, metadata)`
    - `resolve_owner(strategy_id) -> StrategyOwnerContext`
    - `remove_child(child_id)` / `remove_parent(parent_id)`

- 指标归属与风控：
  - `StrategyOrderExecutor._build_submission()` 增加 `metrics_owner_id`（父策略 ID）。
  - `orders/events.py` 中 `OrdersEventBridge` 根据 `metrics_owner_id` 将成交、PnL 写入父策略。
  - `StrategyRiskManager` 在注册子策略时读取父策略风控继承策略（可选：同步父策略阈值或保持独立）。

### 2.5 数据持久化与 API
- **数据模型**
  - `StrategyConfigModel` 扩展字段：
    - `scanner_profile: ScannerSubscriptionSpec`
    - `scanner_schedule: ScannerScheduleConfig`
    - `child_strategy_type: str`
    - `child_parameters: dict`
    - `max_children: int`
    - `selection_limit: int`
  - `StrategyRuntimeSnapshot` 增加 `scanner: ScannerRuntimeState`：`last_run`, `last_error`, `selections: list[ScannerSelection]`, `active_children: list[ChildRuntimeLite]`。

- **REST API（`src/strategy/api/routes.py`）**
  - `GET /strategies/{id}/children`: 返回当前子策略列表、状态、PnL 摘要。
  - `POST /strategies/{id}/children`: 允许手动指定子策略符号列表（覆盖扫描结果）。
  - `GET /strategies/{id}/scanner/summary`: 返回 scanner 配置、最近 10 次扫描结果、运行时统计。
  - `PATCH /strategies/{id}/scanner/profile`: 更新扫描参数与调度。
  - 现有 `GET /strategies/{id}` 响应中嵌入 `scanner` 快照便于前端显示。

- **WebSocket / 事件桥接**
  - 在策略运行态广播频道中加入 `scanner_children` 和 `scanner_results` 事件，实时推送子策略增删与筛选列表。

### 2.6 运行流程
1. 服务启动 → `StrategyServiceResources` 初始化调度器、（可选的）IB 客户端与控制器。
2. 启动 Scanner 策略 → `on_start` 注册周期任务。
3. 调度到期 → 事件 `scanner.tick` → `ScannerStrategy.run_scan()`：
   - 拉取 IB Scanner 数据 → 选取前 N 个符号 → 同步子策略运行。
   - 更新父策略运行快照与事件日志。
4. 子策略下单 → `StrategyOrderExecutor` 附加 `metrics_owner_id` → `OrdersEventBridge` 将成交写入父策略统计。
5. 停止 Scanner → 调度器取消任务 + 控制器回收所有子策略。

## 3. 前端设计
### 3.1 策略详情弹窗：子策略监控标签页
目标：在现有 `StrategyDetailPanel` 弹窗中新增“子策略”页签，展示父策略扫描结果与子策略运行状态，并支持手动指定子策略列表。

**组件调整**
- **`frontend/src/features/strategies/components/StrategyDetailPanel.tsx`**
  - `DetailTab` 枚举增加 `'children'`。
  - 在 Tab 导航中插入“子策略”选项，仅当 `strategy?.strategyType === 'scanner'` 时显示。
  - 通过新 hook `useScannerChildren(strategyId)` 拉取数据（详见下文 store 设计）。
  - 渲染 `ScannerChildrenTab` 子组件。

- **新组件** `frontend/src/features/strategies/components/scanner/ScannerChildrenTab.tsx`
  - 接收属性：`children: ScannerChildViewModel[]`, `selections: ScannerSelectionViewModel[]`, `loading`, `error`, `onSubmitOverrides(list: string[])`。
  - UI 分区：
    1. **运行概览**：上次扫描时间、调度周期、父策略标识。
    2. **筛选结果（前 10 名）**：表格列包含排名、Symbol、涨跌幅、成交量、额外指标。
    3. **活跃子策略**：表格列包含子策略名称、源码文件（`originFile`）、Symbol、状态、实时 PnL、Trades 次数、启动时间。
    4. **手动指定面板**：多选输入（`TagInput` 或 `Select`）用于提交覆盖符号列表。
  - 支持 loading skeleton 与空状态。

- **样式文件** `frontend/src/features/strategies/components/scanner/ScannerChildrenTab.module.css`：布局（两列表格 + 控制面板）、响应式处理。

**Store 与类型**
- **类型** (`frontend/src/features/dashboard/types.ts` & `frontend/src/types/strategies.ts`)
  - 新增 `ScannerChildRuntime`, `ScannerRuntimeSnapshot`, `ScannerSelectionLite`。
- **Slice** (`frontend/src/store/slices/strategiesSlice.ts`)
  - 状态：
    ```ts
    scannerChildren: Record<string, ScannerChildrenState>;
    scannerSelections: Record<string, ScannerSelectionState>;
    ```
  - 处理 `loadScannerChildren.fulfilled` / `loadScannerSelections.fulfilled`。
- **Thunks** (`frontend/src/store/thunks/strategies.ts`)
  - `loadScannerChildren(strategyId)` → 调用 `GET /strategies/{id}/children`。
  - `loadScannerSelections(strategyId)` → 调用 `GET /strategies/{id}/scanner/summary`。
  - `submitScannerOverrides({ strategyId, symbols })` → `POST /strategies/{id}/children`。
- **Hooks**
  - `frontend/src/features/strategies/hooks/useScannerChildren.ts`：封装加载、轮询（可复用 `useEffect` + `setInterval` 每 15s 刷新）。

### 3.2 K 线策略 Summary 表单差异化
当前 K 线策略沿用 DOM Summary 字段，需根据 K 线策略参数（如时间框、K 线周期）定制：
- **`StrategyDetailPanel.tsx`**
  - 基于 `detail?.strategyType` 判定 `dom` / `kline` / `scanner`：
    - 对于 `kline`：
      - Summary 面板使用 `KlineSummarySection` 子组件，字段包括 `primarySymbol`, `interval`, `lookback`, `data_source`。
      - 移除 DOM 特有字段（如 `dom_depth`, `dom_endpoint`）。
  - 新增 `KlineSummarySection` 组件文件 `frontend/src/features/strategies/components/kline/KlineSummarySection.tsx` 与样式。
- **Store**
  - `strategiesSlice` 的 Summary 状态拆分 `domSummary`, `klineSummary`，结构化保存 K 线专属字段。
  - `loadStrategyDetail` thunk 根据 `strategyType` 解析不同字段。

### 3.3 Scanner Summary 标签页
Scanner 策略的 Summary 与 DOM/K 线不同：
- `DetailTab` 中保留 `summary`，但在渲染时若 `strategyType === 'scanner'`，调用新组件 `ScannerSummarySection`。
- **`frontend/src/features/strategies/components/scanner/ScannerSummarySection.tsx`**
  - 展示：
    - Scanner 调度（周期、触发时间、时区）。
    - IB 订阅参数（`instrument`, `locationCode`, `scanCode`, 自定义过滤器）。
    - 子策略模板与最大数量。
    - 最近三次扫描的概览（最优 symbol、触发状态、备注）。
    - 运行控制：`Run Scan` 按钮、`Toggle streaming`。
  - 通过 props 获取 `strategy`, `scannerConfig`, `runtimeSnapshot`。
- **API 数据**：复用 `GET /strategies/{id}/scanner/summary`。
- **样式文件**：`ScannerSummarySection.module.css`。

### 3.4 交互与校验
- 子策略覆盖提交后展示 Toast，前端更新本地状态并等待轮询刷新。
- Summary 表单编辑遵循父策略周期条件：仅当父策略状态为 `stopped` 或 `paused` 时允许修改；否则输入框禁用。
- 针对 Streaming 模式在 UI 中提示：开启后 60s 自动停止（与后端 `ib.cancelScannerSubscription` 对齐）。

## 4. 测试与验证
### 4.1 后端
- **单元测试**
  - `tests/strategy/scanner/test_scheduler.py`: 验证 `ScannerScheduler` 计算下一次运行时间与事件派发。
  - `tests/strategy/scanner/test_engine.py`: 使用 `FakeIB` 模拟 `reqScannerData`/`reqScannerSubscription`。
  - `tests/strategy/scanner/test_controller.py`: 覆盖子策略增删、超额淘汰、父子映射。
- **集成测试**
  - `tests/strategy/scanner/test_runtime_flow.py`: 搭建父策略 → 执行扫描 → 子策略下单 → 指标归属。

### 4.2 前端
- **组件测试**
  - `frontend/src/features/strategies/components/scanner/ScannerChildrenTab.test.tsx`：覆盖加载、空状态、手动提交。
  - `frontend/src/features/strategies/components/scanner/ScannerSummarySection.test.tsx`：确保渲染与按钮交互。
  - `frontend/src/features/strategies/components/kline/KlineSummarySection.test.tsx`：验证 K 线字段映射。
- **集成测试**
  - 更新 `StrategyDetailPanel.integration.test.tsx` 覆盖新 Tab 切换与数据加载。
- **E2E**（Playwright）
  - 新增场景：启动 Scanner 策略 → 查看子策略页签 → 手动指定符号 → 验证提示与刷新。

## 5. 部署与运维建议
- 在部署配置中确保 IB 网关凭据安全存储并可热更新。
- 监控新增的 `scanner` 指标：调度成功率、API 延迟、子策略回收耗时。
- 若启用 streaming 模式，应在日志与告警中记录订阅持续时间与取消原因。

---
该设计覆盖后端模块、数据契约与前端页面改造，可指导完整实现与测试工作。
