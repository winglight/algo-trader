# Scanner 策略使用指南

本文档说明如何在算法交易平台中创建、配置并运行基于 Interactive Brokers 扫描器的父子策略。内容涵盖后端环境准备、策略模板编写、接口调用以及前端控制面板的操作流程。

## 步骤一：准备运行环境

1. **复制环境变量模版并确认共享配置。** 在项目根目录下复制 `.env.example` 为 `.env`，并按照部署要求调整 Redis、数据库与（如仍需）`IB_GATEWAY_*` 字段。Scanner 默认参数（最大子策略数量、扫描代码、市场范围与激活阈值）依旧在 `config/strategy_service.env.example` 中提供，可在部署时覆盖 `STRATEGY_SCANNER_*` 相关字段以匹配运行需求。【F:.env.example†L27-L34】【F:config/strategy_service.env.example†L1-L72】

2. **确认策略服务配置项。** `StrategyServiceSettings` 定义了 `scanner_defaults`、`scanner_children_channel`、`scanner_results_channel` 等运行所需字段，服务启动时会加载这些默认值。若需要修改默认扫描参数或事件频道，可在 `.env` 中覆盖对应环境变量，或通过 `config/strategy_service.yml` 提供自定义值。【F:src/strategy_service/config.py†L73-L134】【F:docs/strategy/scanner_design.md†L14-L32】

   自 2024 年 4 月起，`StrategyServiceSettings` 额外暴露 `scanner_metadata_cache_path`。该文件路径用于持久化 IB 扫描器的枚举元数据，当 Gateway 暂不可用或服务重启时，前端仍可依赖缓存中完整的过滤条件列表（如 `percentChangeAbove`、`floatSharesBelow` 等）。默认值指向 `~/.cache/algo-trader/scanner_metadata.json`，可通过 `STRATEGY_SCANNER_METADATA_CACHE_PATH` 覆盖。【F:src/strategy_service/config.py†L73-L102】【F:config/strategy_service.env.example†L63-L74】

   如果无法直接连接 IB Gateway，也可以将离线抓取的 `reqScannerParameters()` XML 复制到 `config/scanner_metadata.xml`。服务会在加载 fallback 元数据时自动解析该文件并暴露全部过滤字段，无需手工维护 JSON。保存后重启服务即可生效。【F:src/strategy/scanner/metadata_fallback.py†L18-L120】

3. **初始化共享依赖。** 当调用 `StrategyServiceResources.initialise()` 时，框架会根据上一步的配置实例化 `IBScannerClient`（若检测到共享 `IB_GATEWAY_*` 变量与市场数据协同组件）、`ScannerScheduler`、`ChildStrategyController` 与 `StrategyHierarchy`，并把它们注入到 `shared_dependencies` 中，供运行时策略与 API 访问。若缺少这些组件，Scanner 策略无法注册调度任务或同步子策略。【F:src/strategy/resources.py†L1045-L1151】【F:docs/strategy/scanner_design.md†L22-L31】

4. **启动 FastAPI 服务。** 通过 `uvicorn` 工厂模式运行 `create_app`，即可加载上文配置并完成资源初始化：
   ```bash
   uvicorn src.strategy_service.application:create_app --factory --reload
   ```
   `create_app` 会在生命周期回调中完成数据库、Redis、服务发现、调度器和扫描器客户端的启动，并将运行状态写入应用状态。请确保 Redis、数据库与 Market Data 服务均已就绪（如仍依赖 IB Gateway，也需保证其在线），否则初始化会提前失败。【F:src/strategy_service/application.py†L295-L420】

## 步骤二：编写 Scanner 策略模板

1. **继承 `ScannerStrategy`。** 在 `src/strategies/` 下创建新的模板文件（例如 `momentum_scanner.py`），定义继承自 `ScannerStrategy` 的数据类，并为扫描配置、调度频率、子策略模板和风控阈值设定默认值。该模板会被策略发现器自动注册，只要 `strategy_type` 字段非空。【F:src/strategy/discovery.py†L16-L61】【F:src/strategy/scanner/strategy.py†L77-L140】

2. **示例模板：**
   ```python
   from dataclasses import dataclass, field
   from typing import Any

   from src.strategy.scanner.models import ScannerScheduleConfig, ScannerSubscriptionSpec
   from src.strategy.scanner.strategy import ScannerStrategy

   @dataclass(slots=True, kw_only=True)
   class MomentumScannerStrategy(ScannerStrategy):
       strategy_type: str = "momentum_scanner"
       name: str = "US Momentum Scanner"
       description: str = "按日筛选美股涨幅领先标的，并自动启动动量子策略。"
       scanner_spec: ScannerSubscriptionSpec = field(
           default_factory=lambda: ScannerSubscriptionSpec(
               instrument="STK",
               location_code="STK.US.MAJOR",
               scan_code="TOP_PERC_GAIN",
               number_of_rows=25,
               filters={"marketCapAbove": 5_000_000_000, "priceAbove": 10},
           )
       )
       schedule: ScannerScheduleConfig = field(
           default_factory=lambda: ScannerScheduleConfig(
               frequency="daily",
               time_of_day="13:35:00",
               timezone="America/New_York",
               weekdays=[0, 1, 2, 3, 4],
           )
       )
       child_strategy_type: str = "momentum_child"
       child_parameters: dict[str, Any] = field(
           default_factory=lambda: {"risk_limit": 5000, "take_profit_bps": 120}
       )
       max_children: int = 3
       selection_limit: int = 3
       run_on_start: bool = True

       def __post_init__(self) -> None:
           super().__post_init__()
           self.set_parameter_definitions(
               {
                   "selection_limit": {"type": "int", "min": 1, "max": 10, "label": "启用子策略数"},
                   "max_children": {"type": "int", "min": 1, "max": 10, "label": "最大子策略数"},
                   "run_on_start": {"type": "bool", "label": "启动时立即扫描"},
               }
           )
   ```
   - `scanner_spec` 和 `schedule` 会在父类 `__post_init__` 中被强制转换为模型实例，若字段缺失会抛出 `StrategyError`，请确保默认值合法。【F:src/strategy/scanner/strategy.py†L106-L132】
   - `selection_limit` 必须不超过 `max_children`，超出时父类会自动截断并写入警告日志。【F:src/strategy/scanner/strategy.py†L122-L132】
   - `set_parameter_definitions` 允许前端在“编辑策略”弹窗中修改关键阈值；未注册的参数在 `apply_parameter_updates` 时会被拒绝。【F:src/strategy/base.py†L155-L204】

3. **准备子策略模板。** `child_strategy_type` 应对应已存在的策略模板，否则 `ChildStrategyController.sync_children` 在创建子实例时会抛出“模板不存在”错误。该控制器会复用 `StrategyRegistry` 生成子策略、调用 `StrategyRunner` 启动，并在超出 `max_children` 时自动回收旧实例。【F:src/strategy/scanner/controller.py†L34-L118】【F:docs/strategy/scanner_design.md†L74-L85】

4. **记录模板元数据。** 若需要在 UI 中展示文件路径或描述，可在模板类上设置 `file_path`、`summary_points` 等属性，`StrategyEditorModal` 会读取策略文件元信息并填充表单。【F:frontend/src/components/modals/StrategyEditorModal.tsx†L200-L280】

## 步骤三：通过 API 注册与配置策略

1. **列出可用模板。** 启动服务后，调用 `GET /strategies/templates` 可验证新模板是否被发现（返回的 `id` 即 `strategy_type`）。

2. **创建策略实例。** 向 `POST /strategies` 发送如下 payload（字段定义见 `StrategyCreatePayload`）：
   ```json
   {
     "strategy_id": "momentum-scanner-001",
     "strategy_type": "momentum_scanner",
     "title": "US Momentum Scanner",
     "description": "每日扫描涨幅领先标的，自动派生动量子策略",
     "symbol": "SPY",
     "enabled": true,
     "parameters": {
       "selection_limit": 3,
       "max_children": 3,
       "run_on_start": true
     },
     "auto_start": false
   }
   ```
   创建接口会实例化模板、注册到运行器并持久化配置；策略参数会调用 `apply_parameter_updates` 校验后写回实例。【F:src/strategy/routes.py†L278-L360】【F:src/strategy/routes.py†L1490-L1540】

3. **更新扫描订阅。** 若需要覆盖模板中的扫描参数，可调用 `PATCH /strategies/{id}/scanner/profile`，示例：
   ```bash
   curl -X PATCH "http://localhost:8104/strategies/42/scanner/profile" \
        -H "Authorization: Bearer <token>" \
        -H "Content-Type: application/json" \
        -d '{
              "instrument": "STK",
              "location_code": "SMART",
              "scan_code": "TOP_PERC_GAIN",
              "number_of_rows": 30,
              "filters": {"marketCapAbove": 10000000000, "volumeAbove": 2000000}
            }'
   ```
   后端会把补丁合并到现有配置，重新构造 `ScannerSubscriptionSpec` 并更新数据库记录；若策略已在内存中运行，也会立即替换 `scanner_spec`。【F:src/strategy/routes.py†L2000-L2079】

4. **手动同步子策略或覆盖符号。** 调用 `POST /strategies/{id}/children`，传入按优先级排序的候选列表即可覆盖当前自动挑选的结果：
   ```json
   {
     "selections": [
       {"symbol": "TSLA", "rank": 1},
       {"symbol": "NVDA", "rank": 2},
       {"symbol": "AAPL", "rank": 3}
     ],
     "metadata": {"note": "盘前手动干预"}
   }
   ```
   控制器会调用 `ChildStrategyController.sync_children`，对比现有实例并执行增删改；返回值包含当前活跃子策略及继承的元数据。【F:src/strategy/routes.py†L1899-L1962】【F:src/strategy/scanner/controller.py†L34-L118】

5. **查询运行结果。** 使用 `GET /strategies/{id}/scanner/summary` 或 `GET /strategies/{id}/runtime` 获取最新扫描快照，其中包含状态、触发原因、候选列表和错误信息，方便在 UI 或监控系统中展示。【F:src/strategy/routes.py†L1965-L2099】

6. **触发调度。** Scanner 策略在 `on_start` 内注册调度任务，调度器会按照 `ScannerScheduleConfig` 计算下一次执行时间并发布 `scanner.tick` 事件。若需要即时执行，可直接在后端调用 `ScannerScheduler.run_now(strategy_id)`，该接口会复用相同的事件流。【F:src/strategy/scanner/strategy.py†L142-L218】【F:src/strategy/scanner/scheduler.py†L56-L155】【F:docs/strategy/scanner_design.md†L118-L125】

## 步骤四：启动并监控策略

1. **手动启动。** 创建完成后，通过 `POST /strategies/{id}/start` 进入运行状态。`ScannerStrategy` 会在启动时把运行快照标记为 `running`，并在每次扫描后向 `StrategyPerformanceService` 推送更新，用于前端轮询或 WebSocket 推送。【F:src/strategy/scanner/strategy.py†L142-L314】

2. **诊断依赖缺失。** 如果日志出现 `scanner_scheduler dependency is not configured` 或 `ib_scanner_client dependency is not configured`，表示 `StrategyServiceResources` 未成功注入依赖。请确认环境变量、Market Data 服务（以及可选的 IB Gateway）状态是否正确，然后重启服务。【F:src/strategy/scanner/strategy.py†L142-L254】【F:src/strategy/resources.py†L1045-L1151】

3. **运行期错误与重试。** 扫描失败或子策略同步异常会记录在运行快照的 `last_error` 字段，并保留触发原因、时间戳及成功的候选数量，便于后续分析。【F:src/strategy/scanner/strategy.py†L256-L314】

## 步骤五：前端操作流程

1. **新建策略。** 在“策略管理”页面点击“新建策略”，`StrategyEditorModal` 会加载模板与源文件元数据：
   - 选择 `momentum_scanner` 模板后，表单会自动填充描述、默认参数和调度窗口；
   - 若模板定义了可编辑参数（例如 `selection_limit`、`run_on_start`），这些字段会出现在“参数”列表中；
   - 保存后，前端调用 `createStrategy` thunk，将输入转换成 `POST /strategies` 请求。【F:frontend/src/pages/StrategiesPage.tsx†L1-L144】【F:frontend/src/components/modals/StrategyEditorModal.tsx†L1-L200】【F:frontend/src/store/thunks/strategies.ts†L481-L515】

2. **查看 Scanner Summary。** 在策略详情面板的 `summary` 标签页，若检测到 `strategyType === 'scanner'`，会渲染 `ScannerSummarySection`：
   - “Scanner 调度”区域展示执行频率、时间、时区与工作日；频率下拉提供“每小时/每天/每周/每月”四个选项，对应后端的 `hourly`/`daily`/`weekly`/`monthly`，并会根据选择自动隐藏不适用字段（偏移仅对小时/日频开放，周频显示工作日勾选，月频要求填写月度日）。时区列表使用 `UTC±HH:00` 标签映射合法 IANA 标识，偏移字段仅接受整数值；
   - “扫描订阅参数”显示订阅配置与附加过滤条件；
   - “子策略模板”列出模板标识、最大子策略数与阈值；
   - “最新扫描”提供状态、触发原因、候选数量，并包含 “Run Scan” 与 “Start/Stop Streaming” 控制按钮。点击 `Run Scan` 会请求最新运行快照，Streaming 开启后会显示提示，60 秒后自动结束。【F:frontend/src/features/strategies/components/scanner/ScannerSummarySection.tsx†L10-L424】【F:docs/strategy/scanner_design.md†L178-L189】

3. **管理子策略。** 切换到“子策略”页签后，`ScannerChildrenTab` 会展示：
   - 最新扫描结果（前端从 `GET /strategies/{id}/scanner/summary` 获取，按排名排序）；
   - 活跃子策略列表，包含策略名、Symbol、状态、实时 PnL、交易次数与更新时间；
   - “手动覆盖子策略”表单，可输入逗号或空格分隔的符号列表并提交，前端会调用 `submitScannerOverrides`，最终触发 `POST /strategies/{id}/children`。【F:frontend/src/features/strategies/components/scanner/ScannerChildrenTab.tsx†L260-L329】【F:frontend/src/store/thunks/strategies.ts†L235-L316】【F:docs/strategy/scanner_design.md†L127-L163】

4. **轮询与提示。** 前端 thunk 会在缺少 Token 时抛出本地错误，避免发送未授权请求；提交成功后展示 Toast，并等待下一次轮询刷新。Streaming 状态和手动覆盖列表均保存在 Redux store 的 `scannerSelections`、`scannerChildren` 切片中。【F:frontend/src/store/thunks/strategies.ts†L235-L315】【F:frontend/src/store/slices/strategiesSlice.ts†L557-L708】

## 常见问题排查

| 症状 | 可能原因 | 解决方案 |
| --- | --- | --- |
| `ScannerScheduler` 未触发扫描 | 调度器未注册或未注入事件分发器 | 检查 `StrategyServiceResources.create_runner()` 是否调用 `_configure_scheduler_dispatcher`，确认 Runner 已设置为共享依赖。【F:src/strategy/resources.py†L1045-L1107】 |
| `POST /strategies/{id}/children` 返回 400 | 目标策略未继承 `ScannerStrategy` 或 payload 缺少 `symbol` | 核对策略模板的 `strategy_type`，并确保覆盖列表提供合法的 symbol 与 rank。【F:src/strategy/routes.py†L1899-L1956】 |
| 前端 “Run Scan” 按钮灰显 | 策略未处于 `running` 状态或尚未选择策略 | 通过启动 API 启动策略，或在列表中选中目标策略后重试。【F:frontend/src/features/strategies/components/StrategyDetailPanel.tsx†L2940-L2996】 |
| 子策略未继承父策略指标 | 未注册 `StrategyHierarchy` 或 `metrics_owner_id` | 确认资源初始化时已创建层级结构，必要时检查 `StrategyOrderExecutor` 是否附带父策略 ID。【F:docs/strategy/scanner_design.md†L74-L96】 |

通过以上步骤，即可完整地搭建并运行 Scanner 策略：从环境准备、模板定义，到接口调试与前端监控，形成闭环的父子策略执行流程。
