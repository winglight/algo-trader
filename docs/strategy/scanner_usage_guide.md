# Scanner 策略使用指南（Generic Scanner 版）

本文档面向需要落地 IB 扫描父策略的研发与运营团队，按照最新的通用模板、元数据驱动过滤器以及每 Symbol 子策略执行流整理完整操作流程。

## 步骤一：准备运行环境
1. **加载统一配置**：复制根目录 `.env.example` 为 `.env`，并根据部署环境补齐 Redis、数据库、消息队列等基础依赖。扫描相关默认值（最大子策略数、调度频率、缓存路径等）位于 `config/strategy_service.env.example`，可通过 `STRATEGY_SCANNER_*` 环境变量覆盖。【F:.env.example†L1-L80】【F:config/strategy_service.env.example†L1-L74】
2. **确认服务设置**：`StrategyServiceSettings` 在启动时会解析 `scanner_defaults`、`scanner_metadata_cache_path` 等字段，决定 `GenericScannerStrategy` 的初始行为及元数据快照位置。若希望在离线模式下使用固定枚举，可提前准备 `config/scanner_metadata.xml`，服务会自动读取作为 fallback。【F:src/strategy_service/config.py†L63-L134】【F:src/strategy/scanner/metadata_fallback.py†L18-L335】
3. **初始化共享资源**：运行 `uvicorn src.strategy_service.application:create_app --factory` 时，`StrategyServiceResources.initialise()` 会构建 `ib_scanner_client`、`scanner_scheduler`、`child_controller` 与 `strategy_hierarchy`，并通过 `shared_dependencies` 注入给策略实例与 REST API。如缺少任一依赖，Scanner 策略将无法注册调度或同步子实例。【F:src/strategy/resources.py†L2093-L2338】【F:src/strategy/scanner/scheduler.py†L56-L215】
4. **预热扫描元数据**：服务启动后会调用 `IBScannerClient.fetch_scanner_metadata()` 生成本地缓存，前端或脚本可通过 `GET /strategy/scanner/metadata` 获取完整枚举。如果网关暂不可用，API 会自动回退到磁盘快照，保障 UI 不中断。【F:src/strategy/scanner/engine.py†L173-L483】【F:src/strategy/routes.py†L300-L360】

## 步骤二：编写扫描策略模板
1. **继承通用模板**：在 `src/strategies/` 下创建新文件，继承 `GenericScannerStrategy` 并覆写默认属性或 `default_*` 方法，即可快速搭建新的扫描策略。模板注册依旧由 `StrategyRegistry` 自动完成，无需额外显式声明。【F:src/strategies/scanner_strategy.py†L43-L154】【F:src/strategy/registry.py†L50-L220】
2. **示例模板**：
   ```python
   from dataclasses import dataclass, field
   from typing import Any

   from src.strategy.scanner.models import ScannerScheduleConfig, ScannerSubscriptionSpec
   from src.strategies.scanner_strategy import GenericScannerStrategy

   @dataclass(slots=True, kw_only=True)
   class MomentumScannerStrategy(GenericScannerStrategy):
       strategy_type: str = "momentum_scanner"
       name: str = "US Momentum Scanner"
       description: str = "每日筛选动量领先标的并批量启动子策略"

       scanner_spec: ScannerSubscriptionSpec = field(
           default_factory=lambda: ScannerSubscriptionSpec(
               instrument="STK",
               location_code="STK.US.MAJOR",
               scan_code="TOP_PERC_GAIN",
               number_of_rows=40,
               filters={
                   "marketCapAbove": 5_000_000_000,
                   "volumeAbove": 2_000_000,
                   "percentChangeAbove": 2.0,
               },
           )
       )

       schedule: ScannerScheduleConfig = field(
           default_factory=lambda: ScannerScheduleConfig(
               frequency="daily",
               time_of_day="13:35:00",
               timezone="America/New_York",
               weekdays=(0, 1, 2, 3, 4),
           )
       )

       child_strategy_type: str = "dom_momentum_child"
       child_parameters: dict[str, Any] = field(
           default_factory=lambda: {
               "risk_limit": 7_500,
               "take_profit_bps": 120,
               "cooldown_seconds": 10,
           }
       )

       max_children: int = 4
       selection_limit: int = 3
       run_on_start: bool = True
   ```
   - `GenericScannerStrategy.__post_init__` 会确保 `selection_limit <= max_children`，并将过滤器同步到 `scanner_tag_filters`，方便 UI 直接显示当前标签。【F:src/strategies/scanner_strategy.py†L100-L138】
   - 若需要提供额外的摘要说明或默认标签，可覆写 `default_summary_points()` 或 `default_scanner_filters()`，无需重写调度/同步逻辑。【F:src/strategies/scanner_strategy.py†L360-L420】

3. **复用子策略模板**：`ChildStrategyController` 会基于 `child_strategy_type` 和扫描结果中的 Symbol 构造 `parent::SYMBOL` 标识并启动子策略；确保目标模板已在 `StrategyRegistry` 中注册，否则会记录警告并跳过该 Symbol。【F:src/strategy/scanner/controller.py†L146-L215】

## 步骤三：通过 API 注册与配置策略
1. **列出模板**：`GET /strategies/templates` 可验证新的 `strategy_type` 是否就绪。返回数据会包含摘要、默认参数和所属文件路径。
2. **创建实例**：向 `POST /strategies` 提交如下载荷：
   ```json
   {
     "strategy_id": "momentum-scanner-001",
     "strategy_type": "momentum_scanner",
     "title": "US Momentum Scanner",
     "description": "每日扫描涨幅领先标的并启动 DOM 子策略",
     "enabled": true,
     "parameters": {
       "selection_limit": 3,
       "max_children": 4,
       "run_on_start": true
     },
     "auto_start": false
   }
   ```
   创建成功后，策略会出现在列表中，并保留模板定义的扫描订阅与调度配置。【F:src/strategy/routes.py†L278-L360】
3. **更新扫描配置**：
   - `PATCH /strategies/{id}/scanner/profile` 支持直接提交由 UI 构建的元数据 payload；服务端会通过 `ScannerSubscriptionSpec.from_mapping()` 归一化，并写回运行快照。
   - `PATCH /strategies/{id}/scanner/schedule` 用于调整频率、时间或偏移，不会触发策略重建。
4. **手动覆盖候选**：`POST /strategies/{id}/children` 可带上排序后的 Symbol 列表（以及可选备注），立即同步子策略实例。`ChildStrategyController` 会自动关闭超额实例并更新 `StrategyHierarchy` 映射。【F:src/strategy/routes.py†L1899-L2065】【F:src/strategy/scanner/controller.py†L206-L419】
5. **即时触发扫描**：在策略运行状态下调用 `POST /strategies/{id}/run-scan`（或内部直接调用 `ScannerScheduler.run_now`）可立即执行一次扫描并刷新运行快照，无需等待下一个调度周期。【F:src/strategy/scanner/scheduler.py†L118-L205】

## 步骤四：启动、运行与排障
1. **启动策略**：`POST /strategies/{id}/start` 将注册调度并在 `run_on_start=True` 时立即执行首次扫描；运行快照会通过 `StrategyPerformanceService` 推送给前端与监控系统。【F:src/strategy/scanner/strategy.py†L133-L206】
2. **监控依赖**：若日志出现 `scanner_scheduler dependency is not configured` 或 `ib_scanner_client dependency is not configured`，表示资源未正确注入，需重新检查配置或服务状态。【F:src/strategy/scanner/strategy.py†L70-L159】
3. **查看运行快照**：`GET /strategies/{id}/scanner/summary` 返回最近一次扫描时间、候选列表、错误信息、子策略快照以及过滤器定义，便于前端或外部系统渲染。【F:src/strategy/routes.py†L1965-L2105】
4. **错误排查**：`ChildStrategyController` 会在日志中记录被跳过的占位符 Symbol、实例注册失败或运行器异常，可结合 `StrategyHierarchy.children_of()` 校验父子映射。【F:src/strategy/scanner/controller.py†L90-L215】

## 步骤五：前端操作与标签配置
1. **打开 Summary 标签页**：选中目标策略后进入详情弹窗，`ScannerSummarySection` 会自动请求元数据并渲染三个卡片（调度、扫描配置、子策略模板）。表单校验逻辑由 `ScannerSummaryFormUtils` 执行，确保频率、时区和过滤器输入合法。【F:frontend/src/features/strategies/components/scanner/ScannerSummarySection.tsx†L1-L360】【F:frontend/src/features/strategies/components/scanner/ScannerSummaryFormUtils.ts†L1-L210】
2. **配置标签与过滤器**：点击“编辑标签”或直接调整过滤器组合框，UI 会根据 `/strategy/scanner/metadata` 返回的 `filterDefinitions` 提供候选项。保存成功后，Redux Store 会更新 `scannerMetadata` 状态并在 Summary 卡片上显示最新标签。【F:frontend/src/store/thunks/strategies.ts†L235-L516】
3. **运行扫描与批量启动子策略**：切换到“子策略”页签，`ScannerChildrenTab` 会展示最新候选、活跃实例和手动覆盖面板。可先点击“运行扫描”刷新候选，再勾选若干 Symbol 使用“批量启动子策略”。子策略表格中的状态提示来自运行时快照与 WebSocket 推送。【F:frontend/src/features/strategies/components/scanner/ScannerChildrenTab.tsx†L1-L520】
4. **参考操作截图**：

   ![UI 中配置标签、运行扫描与启动子策略的流程示意](images/scanner_tag_configuration.svg)

   - **步骤 A**：在 Summary 标签页设置频率、时区并勾选标签，保存后等待后端将 `scanner_tag_filters` 写入运行快照。【F:src/strategies/scanner_strategy.py†L129-L138】
   - **步骤 B**：调整过滤器参数并点击“保存扫描配置”，触发 `onSaveProfile` thunk。若后端校验成功，新的过滤器列表会立即更新到 UI。【F:frontend/src/features/strategies/components/scanner/ScannerSummarySection.tsx†L220-L420】
   - **步骤 C**：转到子策略页签执行“运行扫描”与“批量启动子策略”，新实例会附带来源标签通过 `StrategyHierarchy.map_child()` 追踪，便于后续排查。【F:src/strategy/scanner/controller.py†L206-L419】

## 常见问题排查
| 症状 | 可能原因 | 解决方案 |
| --- | --- | --- |
| `GET /strategy/scanner/metadata` 返回 503 | `ib_scanner_client` 未初始化或 IB Gateway 离线 | 检查环境变量与 Gateway 状态，必要时提供离线 XML/JSON 作为 fallback。【F:src/strategy/scanner/engine.py†L173-L483】 |
| 子策略没有继承父策略指标 | 未正确注册 `StrategyHierarchy` 或缺少 `metrics_owner_id` | 确认 `StrategyServiceResources` 注入完成并检查运行日志中的层级注册信息。【F:src/strategy/scanner/controller.py†L206-L419】 |
| UI 不显示过滤器枚举 | 元数据缓存为空或浏览器请求失败 | 查看前端 `loadScannerMetadata` thunk 日志；如后端缺少枚举，请确认缓存文件或 IB Gateway 是否可访问。【F:frontend/src/store/thunks/strategies.ts†L235-L516】 |

按照以上步骤，即可完成 Scanner 策略从模板定义、配置下发到前端操作的完整闭环，并利用标签与元数据驱动的表单提供更灵活的筛选体验。
