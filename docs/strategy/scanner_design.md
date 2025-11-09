# Scanner Strategy Architecture & UI Design（2024 Q4 更新）

## 1. 概述
Scanner 策略在最新迭代中采用“可配置父策略 + 元数据驱动扫描 + 每 Symbol 子实例”三段式架构：

1. `GenericScannerStrategy` 作为统一模板，所有扫描型策略都继承该基类或其派生类完成个性化参数覆盖。【F:src/strategies/scanner_strategy.py†L43-L154】
2. `IBScannerClient` 支持异步拉取并缓存 IB 官方扫描元数据，前端通过 `/strategy/scanner/metadata` 接口构建动态过滤器表单，彻底摆脱硬编码枚举。【F:src/strategy/scanner/engine.py†L68-L211】【F:src/strategy/routes.py†L300-L360】
3. `ChildStrategyController` 以 Symbol 为单位维护子实例生命周期，并通过 `StrategyHierarchy`、`metrics_owner_id` 将所有成交指标回写到父策略，实现真正的父子策略编排。【F:src/strategy/scanner/controller.py†L52-L195】【F:src/strategy/scanner/hierarchy.py†L40-L142】

下文分别说明后端模块、数据契约、UI 表单与操作流程，帮助研发和运营团队理解新的基线能力。

## 2. 后端架构
### 2.1 配置与资源初始化
- **统一配置入口**：`StrategyServiceSettings` 在 `src/strategy_service/config.py` 中暴露 `scanner_defaults`、`scanner_metadata_cache_path` 等字段，结合根目录 `.env`/`config/strategy_service.env.example` 中的 `STRATEGY_SCANNER_*` 环境变量完成默认值加载。【F:src/strategy_service/config.py†L63-L134】【F:config/strategy_service.env.example†L1-L74】
- **资源注入**：`StrategyServiceResources.initialise()` 会创建 `ib_scanner_client`、`scanner_scheduler`、`child_controller`、`strategy_hierarchy` 等依赖，并在 FastAPI 生命周期钩子内启动/销毁，所有组件通过 `shared_dependencies` 暴露给运行中的策略与 API。【F:src/strategy/resources.py†L2093-L2338】
- **扫描元数据缓存**：当无法实时访问 IB Gateway 时，服务会优先读取磁盘快照或 `config/scanner_metadata.xml` 后备文件，保证前端依旧能获得完整枚举列表。【F:src/strategy/scanner/engine.py†L211-L485】【F:src/strategy/scanner/metadata_fallback.py†L18-L335】

### 2.2 通用模板：GenericScannerStrategy
`GenericScannerStrategy` 将 Scanner 策略的配置拆分为三类：
- **扫描订阅**：支持直接传入 `ScannerSubscriptionSpec` 或任意映射，内部通过 `ScannerSubscriptionSpec.from_mapping()` 归一化后写入 `scanner_profile` 与 `scanner_tag_filters`，同时同步过滤器元数据供 UI 使用。【F:src/strategy/scanner/models.py†L25-L211】【F:src/strategies/scanner_strategy.py†L69-L138】
- **执行调度**：`ScannerScheduleConfig` 同样支持映射入参，`describe()` 结果会保存在 `scanner_schedule` 字段，供运行时与前端渲染。【F:src/strategy/scanner/models.py†L214-L356】【F:src/strategies/scanner_strategy.py†L86-L138】
- **子策略控制**：`child_strategy_type`、`child_parameters`、`max_children`、`selection_limit` 等参数在 `__post_init__` 中统一校验，若 `selection_limit` 超过 `max_children` 会被自动截断，避免出现悬挂实例。【F:src/strategies/scanner_strategy.py†L100-L138】

策略模板可通过覆写 `default_*` 方法提供自定义默认值或摘要说明；派生类（如 `HighDemandLowSupplyScannerStrategy`）无需关心底层同步逻辑即可快速上线新扫描策略。【F:src/strategies/scanner_strategy.py†L360-L420】

### 2.3 元数据驱动的过滤器
- **后端元数据来源**：`IBScannerClient.fetch_scanner_metadata()` 先尝试使用内存/磁盘缓存，再调用 IB 接口；若失败则回退至本地 XML/JSON。返回 payload 包含 `instruments`、`locations`、`scanCodes` 与结构化 `filterDefinitions`，并附带 `tag` 标记以便 UI 映射。【F:src/strategy/scanner/engine.py†L173-L483】
- **API 暴露**：`GET /strategy/scanner/metadata` 会将缓存与实时数据合并输出，并在缺失过滤器定义时自动补齐 fallback。前端与自动化脚本均应通过该接口获取合法枚举，而非手工维护列表。【F:src/strategy/routes.py†L300-L360】
- **运行期回写**：`ScannerStrategy` 每次 `run_scan()` 都会把 `ScannerSubscriptionSpec.filters` 与筛选结果写入运行快照，形成 `scanner_tag_filters` → `StrategyRuntimeSnapshot.scanner.selections` 的完整链路，方便 UI 标签组件直接消费。【F:src/strategy/scanner/strategy.py†L70-L159】

### 2.4 每 Symbol 子策略执行流
`ChildStrategyController` 在拿到扫描结果后，会在互斥锁保护下完成以下步骤：
1. 规范化 Symbol 并执行去重/限额，忽略无效或占位符结果。【F:src/strategy/scanner/controller.py†L90-L144】
2. 通过 `parent_id::SYMBOL` 生成子策略标识，计算差异并关闭多余实例；新实例会携带 `scanner_selection` 元数据启动，以便后续排障。【F:src/strategy/scanner/controller.py†L146-L215】
3. 调用 `StrategyHierarchy.map_child()` 记录父子映射，并把来源标签写入层级上下文，从而让 `StrategyOrderExecutor` 与 `StrategyRiskManager` 能够正确继承父策略指标与风控参数。【F:src/strategy/scanner/controller.py†L206-L419】【F:src/strategy/scanner/hierarchy.py†L40-L194】

`ScannerStrategy.run_scan()` 会在完成子策略同步后，通过事件桥接模块广播更新并刷新运行快照，使得前端能即时看到活跃实例与最新候选列表。【F:src/strategy/scanner/strategy.py†L133-L206】

### 2.5 数据持久化与接口
- **配置模型**：`StrategyConfigModel` 保存 `scanner_profile`、`scanner_schedule` 与子策略参数，供重启后恢复；运行时快照中的 `scanner` 字段记录最近扫描状态、候选、错误信息以及活跃子策略摘要。【F:src/strategy/models.py†L412-L612】
- **REST 接口**：
  - `GET /strategies/{id}/scanner/summary`：返回父策略配置、过滤器定义、最近运行结果与候选清单。
  - `PATCH /strategies/{id}/scanner/profile` 与 `PATCH /strategies/{id}/scanner/schedule`：在不重建实例的情况下更新扫描参数与调度节奏。
  - `POST /strategies/{id}/children`：以 Symbol 列表覆盖自动选择，触发即时子策略同步。
  - `POST /strategies/{id}/run-scan`（策略运行中可选）：复用调度事件立即执行一次扫描。
 这些端点均在 `src/strategy/routes.py` 中定义，并透传至 `ScannerStrategy` 及控制器层。【F:src/strategy/routes.py†L1800-L2105】

### 2.6 执行时序
1. 服务启动 → `StrategyServiceResources` 初始化扫描相关依赖并预热元数据缓存。
2. 策略启用 → `ScannerStrategy.on_start()` 注册调度任务，若 `run_on_start=True` 则立即触发一次扫描。
3. 调度触发 → `ScannerScheduler` 发布 `scanner.tick` 事件，父策略执行 `run_scan()`，同步子策略并刷新快照。
4. 子策略运行 → 通过 `metrics_owner_id` 将成交、PnL、告警写回父策略，WebSocket 频道同步 `scanner_children`、`scanner_results` 事件。
5. 策略停用 → 取消调度、回收子实例，移除层级关系，确保无孤儿进程。【F:src/strategy/scanner/scheduler.py†L56-L215】【F:src/strategy/scanner/strategy.py†L133-L206】

## 3. 前端交互设计
### 3.1 Summary 标签页：调度、过滤器与标签
`ScannerSummarySection` 使用 `loadScannerMetadata()` thunk 拉取后端元数据，并将其与运行快照内的 `scannerFilterDefinitions` 合并，动态生成下拉选项与结构化过滤器行。所有输入都映射到 `ScannerProfileUpdatePayload` 与 `ScannerScheduleUpdatePayload`，提交后由 Redux Thunk 调用对应的 PATCH 接口。【F:frontend/src/features/strategies/components/scanner/ScannerSummarySection.tsx†L1-L220】【F:frontend/src/store/thunks/strategies.ts†L235-L516】

关键交互：
1. **调度卡片**：允许选择频率、触发时间、时区、偏移或工作日，表单校验逻辑封装在 `ScannerSummaryFormUtils` 中，确保不同频率下仅显示合法字段。【F:frontend/src/features/strategies/components/scanner/ScannerSummaryFormUtils.ts†L1-L210】
2. **扫描过滤器卡片**：元数据定义带有 `tag` 信息，UI 会在选择器旁展示标签列表，并把已选条件回写到 `scanner_tag_filters` 中，方便运营快速识别策略标签。
3. **子策略模板卡片**：`buildChildParametersFromTemplate()` 可读取模板默认参数，帮助运营在 UI 上完成参数覆写与最大子策略数配置。【F:frontend/src/features/strategies/components/scanner/ScannerSummarySection.tsx†L200-L360】

### 3.2 子策略标签页：候选、实例与手动覆盖
`ScannerChildrenTab` 展示最近扫描结果、活跃子策略清单以及手动覆盖表单：
- 运行区块会显示批量运行按钮与状态徽章，勾选候选 Symbol 后可直接触发 `onRunChildStrategies`。
- 子策略表格结合运行时快照与 WebSocket 事件渲染实时指标，失败订阅会提供一键重试按钮。【F:frontend/src/features/strategies/components/scanner/ScannerChildrenTab.tsx†L1-L520】
- 手动覆盖面板支持逗号/空格分隔的 Symbol 列表，提交后展示标签式回显，所有输入最终落地到 `POST /strategies/{id}/children`。

### 3.3 标签与扫描流程操作指引
下图汇总了 UI 中配置标签、运行扫描与启动子策略的关键步骤，可直接嵌入到培训或 Runbook 中：

![Scanner 标签配置与运行流程](images/scanner_tag_configuration.svg)

操作步骤：
1. **配置标签与调度**：在 Summary 标签页打开“扫描调度”卡片，选择频率/时区并点击“编辑标签”弹窗，勾选对应的策略标签（如动量、价值），保存后后端会在 `scanner_tag_filters` 中同步记录。【F:src/strategies/scanner_strategy.py†L129-L138】
2. **选择过滤器并保存配置**：利用元数据下拉框选择 `instrument`/`location`/`scanCode`，在过滤器表单中添加结构化条件（涨跌幅、成交量等），确认后点击“保存扫描配置”，触发 `onSaveProfile` thunk 并刷新运行快照。【F:frontend/src/features/strategies/components/scanner/ScannerSummarySection.tsx†L220-L420】
3. **运行扫描与批量启动子策略**：切换到“子策略”页签，点击“运行扫描”或勾选候选后使用“批量启动子策略”，前端会调用 `ScannerScheduler.run_now` 对应的 API，并在成功后更新候选表与活跃实例。所有新实例都会带着来源标签在 `StrategyHierarchy` 中注册，方便后续追踪。【F:src/strategy/scanner/strategy.py†L133-L206】【F:src/strategy/scanner/controller.py†L206-L419】

## 4. 测试与监控建议
- **单元测试**：`tests/strategy/scanner/test_scanner_strategy_template.py` 覆盖模板参数归一化；`test_controller.py`/`test_scheduler.py` 验证子策略同步与调度节奏。【F:tests/strategy/scanner/test_scanner_strategy_template.py†L1-L134】
- **前端测试**：`ScannerSummarySection.test.tsx` 确保元数据合并与按钮交互正确；`ScannerChildrenTab.test.tsx` 验证覆盖提交流程与状态提示。【F:frontend/src/features/strategies/components/scanner/ScannerSummarySection.test.tsx†L593-L1310】【F:frontend/src/features/strategies/components/scanner/ScannerChildrenTab.tsx†L1-L520】
- **运行监控**：建议跟踪 `scanner.tick` 成功率、`run_scan` 耗时、`ChildStrategyController` 增删实例次数以及 WebSocket 推送失败率，必要时结合 `StrategyPerformanceService` 的运行快照进行告警。

---
本设计文档自 2024 Q4 起覆盖通用模板、元数据驱动表单与子策略执行流，后续扩展（如多数据源扫描、标签自动化）可继续在该架构上演进。
