# 主程序前端加载接口耗时排查清单

日期：2026-06-01

范围：主程序前端页面加载阶段出现约 80 个后端 fetch 请求，截图中大量请求耗时超过 1 秒，最高约 17 秒。本文件只记录排查事实、原因判断和优化方案，确认前不改业务代码。

## 修复进度

| 状态 | 修复项 | 变更 | 验证 |
| --- | --- | --- | --- |
| 已验证 | `/risk/exit/summary` 不再同步补 ATR | 删除 `src/risk_service/service.py::exit_engine_summary` 中 ATR 缺失时同步 `seed_atr()` 的分支；新增 `tests/risk_service/test_atr_runtime_chain.py::test_exit_engine_summary_does_not_seed_missing_atr` 防止读接口触发历史行情 I/O。 | `conda activate py311 && pytest tests/risk_service/test_atr_runtime_chain.py tests/risk_service/test_exit_intent_flow.py -q`，28 passed。 |
| 已验证 | 首屏 GET in-flight 去重 | 在 `frontend/src/services/config.ts` 新增进行中 GET JSON 请求合并工具；`riskApi`、`specApi`、`simulationApi` 的 GET helper 接入同 token/同 URL 并发去重。只合并进行中的 GET，不缓存完成结果，POST/PUT/DELETE 不受影响。 | `./scripts/run/frontend.sh check` 通过。 |
| 已验证 | 降低 Exit Engine 历史订单首屏大包 | `frontend/src/pages/ExitEnginePage.tsx` 将历史 exit order 补充请求从 `page_size=300` 调整为命名常量 `HISTORICAL_EXIT_ORDER_PAGE_SIZE = 120`，保留原有前端筛选逻辑，降低 `/orders` 首屏响应体积。 | `./scripts/run/frontend.sh check` 通过；运行时复测 `page_size=120` 约 363,752B，`page_size=300` 约 913,018B。 |
| 已验证 | `/exit-engine` 渲染冒烟 | 重启 `algo-trader-frontend` 后使用 Browser 打开 `http://127.0.0.1:5173/exit-engine`，登录 `admin/admin` 后页面正常渲染到 Exit & Simulation Workspace。 | 无 error 级前端日志；存在既有 react-redux selector warning。 |
| 已验证 | Risk overview 聚合接口 | 新增网关接口 `GET /risk/overview?limit=30`，并发聚合 rules、metrics、events；`initializeDashboard` 和 `loadRiskOverview` 改为一次请求，替代首屏三次 `/risk/rules`、`/risk/metrics`、`/risk/events` 往返。 | 后端相关测试通过；`./scripts/run/frontend.sh check` 通过；运行时复测 `/risk/overview?limit=30` 约 1.15s/8.9KB，替代原三请求；重启 backend/frontend 后 `/exit-engine` Browser 冒烟通过。 |
| 已验证 | Market latest GET 去重 | `frontend/src/services/marketApi.ts` 接入同一套 in-flight GET JSON 去重，覆盖 `/market/ticker/latest?symbol=...`、latest bar、行情 range 等 GET 请求；用于减少仿真工作台同 symbol 首屏重复探测。 | `./scripts/run/frontend.sh check` 通过；重启前端后 `/exit-engine` Browser 冒烟通过。 |
| 已验证 | Orders/Account/OrderFlow/Watchlist GET 去重 | `ordersApi`、`accountApi`、`orderFlowConfigApi`、`watchlistApi` 接入同一套 in-flight GET JSON 去重，覆盖截图中的重复 `/orders?...`、`/account/*`、`/config/order-flow*`、`/strategies/watchlist` 同时请求；不缓存已完成结果，不合并 POST/PUT/PATCH/DELETE。 | `./scripts/run/frontend.sh check` 通过；重启 `algo-trader-frontend` 后 HTTP 冒烟 `/exit-engine` 返回 Vite 入口 HTML，容器日志无新增启动错误；Browser 插件被本地实例锁阻塞，未完成交互冒烟。 |
| 已验证 | Auth current user GET 去重 | `frontend/src/services/authApi.ts` 将同 token 的并发 `GET /api/auth/me` 合并为一次请求；登录 POST 不变。截图中 `me` 自身实测不慢，但重复并发会被首屏队列放大。 | `./scripts/run/frontend.sh check` 通过。 |
| 已验证 | Overview 首屏移出 Audit Analytics | `ExitSimulationWorkspacePage` 的 `overview` 初始加载不再等待 `/sim/analytics/audit?limit=20`；页面主数据渲染完成后再异步补齐 Audit 摘要。该接口单次实测约 0.49s，属于附属概览数字，不应阻塞首屏。 | `./scripts/run/frontend.sh check` 通过。 |
| 已验证 | `/orders` 列表响应体字段瘦身 | 当前实现确认不是“仅返回展示字段”：orders 微服务列表查询 `SELECT * FROM orders`，列表响应直接 `_record_payload(record)`，会带出完整 `raw_payload`/metadata 等大字段。已将列表响应改为 `_record_list_payload()`，只保留前端列表、Exit Engine 筛选、SPEC 关联需要的字段，默认不再返回 `raw_payload`；复测后发现 `notes` 中嵌入完整 `exit_config` 仍偏大，已移除列表 notes 中的 `exit_config` 段并截断到 240 字符；网关 `/orders` 增加 `response_model_exclude_none=True`，避免 Pydantic 把缺失字段重新扩成大量 `null`；orders repository 新增 `list_for_api()`，列表查询只 select 列表字段，不再从数据库读取/解析 `raw_payload`。 | `pytest tests/orders/test_list_orders_command_id_filter.py tests/orders/test_repository_resilience.py tests/test_account_service_refresh_budget.py tests/test_server_orders_snapshot_bootstrap.py -q` 通过；重启 orders/backend 后顺序复测：`page_size=120` 111,247B/0.952s，`page_size=300` 279,367B/0.892s；响应中无 `raw_payload`/`exit_config`。 |
| 已验证 | `/account/subscribe` 去同步刷新 | 根因确认：`AccountDataService.subscribe()` 返回前同步执行 `_refresh_with_timeout()`，随后还同步 `_publish(account, positions)`，把 IB 快照刷新/发布耗时压到首屏 POST 上。已改为订阅快速登记并返回，账户刷新和首包发布通过后台任务执行。 | `pytest tests/orders/test_list_orders_command_id_filter.py tests/orders/test_repository_resilience.py tests/test_account_service_refresh_budget.py tests/test_server_orders_snapshot_bootstrap.py -q` 通过；重启 account/backend 后复测 0.28s、0.36s，响应 `subscribed`。 |

## 排查状态

| 状态 | 接口/现象 | 当前结论 | 下一步 |
| --- | --- | --- | --- |
| 已确认 | `/risk/exit/summary?limit=80`、`/risk/exit/summary?limit=120` | 这是目前最严重的后端慢接口。带 token 通过 `8000` 网关首次顺序实测分别约 61.97s、56.06s，响应体只有约 10.7KB，慢点不是传输体积，而是服务端处理路径。按 symbol 拆分后：M2K 约 6.49s、MES 约 1.10s、MNQ 约 1.79s、SPY 约 1.86s；随后再次全量请求降到约 0.325s。结论：GET summary 首次会同步补 ATR/历史行情或相关缓存，缓存命中后才快。 | 优先改为 summary 只读已有缓存；ATR/history seed 放到后台任务或启动/订阅流程，不在首屏 GET 中同步执行。 |
| 已确认 | 多个 `/orders?page_size=300` 重复请求 | 单次带 token 通过 `8000` 网关实测约 0.41s，响应体约 886KB；截图中 9-17s 更像被页面并发、慢接口和浏览器/网关队列拖慢。前端至少在 `ExitEnginePage` 加载历史平仓订单时请求 300 条。 | 继续定位其它重复触发点，确认是否同一页面多个组件各自请求 300 条订单；评估后端增加轻量字段投影/专用 exit-orders 接口。 |
| 已确认 | `/risk/exit/templates` | 单次约 0.26s，响应体约 2KB；接口本身不慢，但截图中多次重复。 | 查清由 `ExitEnginePage`、`ExitEngineCompactPanel`、`ExitSimulationWorkspacePage` 等组件重复加载造成的数量问题。 |
| 已确认 | `/risk/exit/migration` | 单次约 0.34s，响应体很小；接口本身不慢，但在多个页面/面板初始化中重复请求。 | 合并到 Exit Engine 初始化聚合数据或前端共享缓存。 |
| 已确认 | `/risk/sim-settings` | 单次约 0.11s，响应体很小；接口本身不慢。 | 检查是否被不同 Tab 初始化重复加载；优先做请求去重/按 Tab 懒加载。 |
| 已确认 | `/sim/templates` | 单次约 0.62s；可接受但有重复加载现象。 | 检查 `ExitSimulationWorkspacePage` 的 Tab 初始化逻辑，避免非当前 Tab 预加载。 |
| 已确认 | `/sim/analytics/audit?limit=20` | 单次约 0.49s；接口本身不属于最高慢点。截图里的 `audit?limit=20` 高概率就是该路径在 Network 名称列里的尾部显示。 | 与其它 simulation analytics 接口合并或按 Tab 懒加载。 |
| 已确认 | `/specs/deployments` | 单次约 0.31s，响应体约 37.8KB；接口本身不慢，但截图中重复且响应体偏大。 | 检查 Dashboard 的 `SpecStrategiesPanel` 与 Spec Runtime/Studio 页面是否重复拉取；评估摘要字段裁剪。 |
| 已确认 | `/specs/packages` | 单次约 0.17s，响应体约 3.4KB；接口本身不慢。 | 和 deployments 一起做面板级共享缓存或聚合接口。 |
| 已确认 | `/market/ticker/latest?symbol=MNQ` | 单次约 0.66s；截图中重复出现，可能来自仿真工作台 market probe 和手动/初始化刷新。 | 查明触发条件，避免同一 symbol 首屏重复 probe；优先使用 WebSocket 推送后的本地行情快照。 |
| 已确认 | `/auth/me` | 带 token 单次约 0.21s，响应体约 79B；截图中 13-14s 基本可以判断是首屏整体并发/队列拖慢，不是鉴权接口自身慢。 | 仍需确认 `/current` 的完整路径和触发源。 |
| 已确认 | `/risk/metrics` | 带 token 单次约 2.43s，响应体约 624B；接口自身存在中等慢路径。 | 查 `risk_service` metrics 汇总路径，确认是否同步读取规则/状态/事件。 |
| 已确认 | `/risk/events?limit=30` | 带 token 单次约 2.35s，响应体约 2KB；接口自身存在中等慢路径。 | 查事件读取是否走数据库/Redis 扫描，评估 summary 页面是否必须首屏加载。 |
| 已确认 | `/strategies/watchlist` | 带 token 单次约 0.58s，响应体约 742B；接口本身不属于主要慢点。 | 若截图中超过 6s，多半受整体队列影响；仍可做共享缓存。 |
| 待确认 | `/current` | 截图中耗时明显，但还需确认具体完整路径和页面触发源。`fetchCurrentUser()` 实际请求为 `/api/auth/me`，已证实不慢；截图中的 `current` 可能是 license/eula/model current 等其它接口。 | 通过浏览器 Network 完整 URL 或源码进一步定位。 |

## 已收集证据

- 前端 fetch 统一经过 `frontend/src/services/fetchGuard.ts`，截图里的 `fetchGuard.ts:34` 是包装器位置，不是具体业务触发点。
- Vite 代理将 `/orders`、`/risk`、`/strategies`、`/market`、`/specs` 等转发到 `http://localhost:8000`。
- `frontend/src/pages/ExitEnginePage.tsx` 初始化会并行请求：
  - `/risk/exit/summary?limit=200`
  - `/risk/exit/templates`
  - `/orders?page_size=300`
  - `/risk/exit/migration`
- `frontend/src/features/dashboard/components/ExitEngineCompactPanel.tsx` 初始化会并行请求：
  - `/risk/exit/summary?limit=80`
  - `/risk/exit/migration`
  - `/risk/exit/templates`
- `frontend/src/pages/ExitSimulationWorkspacePage.tsx` 的不同 Tab 初始化会请求 Exit Summary、Exit Templates、Simulation Templates、Risk Sim Settings、Audit Analytics 等。
- `frontend/src/services/simulationApi.ts` 中 `fetchSimulationAuditAnalytics(token, 20)` 请求 `/sim/analytics/audit?limit=20`，对应截图中尾部显示的 `audit?limit=20`。
- `frontend/src/features/dashboard/components/SpecStrategiesPanel.tsx` 初始化会并行请求 `/specs/packages` 与 `/specs/deployments`。
- `frontend/src/services/authApi.ts::fetchCurrentUser()` 请求 `/api/auth/me`；截图中的 `me` 已单测为约 0.21s，不是自身慢点。
- `src/risk_service/service.py::exit_engine_summary` 当前按 symbol 串行执行 position/price/target/ATR 等读取；当规则使用 ATR 且本地 ATR 缺失时，会调用 `seed_atr()`，进而可能读取 market-data subscription cache 或请求历史行情。
- `/risk/exit/summary` 首次慢、缓存后快的实测链路与上述代码路径吻合：ATR 模式的 M2K/MES/MNQ 在首次请求中会补 `runtime.atr_value`，后续全量 summary 命中已补好的 ATR 后降到 0.325s。
- 修复后重启 risk 容器复测，`GET /risk/exit/summary?limit=80` 首次请求约 0.165s、响应体约 10KB，已不再同步触发历史行情补数。

## 初步优化方案候选

1. 修复 `/risk/exit/summary` 慢路径
   - 不在 GET summary 中同步 seed ATR 或请求历史行情。
   - summary 只读取已有 state store/cache，缺失 ATR 时返回 `null` 和状态字段，由后台订阅/任务异步补齐。
   - 将逐 symbol 的 position/price/ATR 读取改为批量读取或预构建 map，避免 N 次 await 串行。

2. 首屏请求去重与共享缓存
   - 对 Exit Engine summary/templates/migration/sim-settings 等稳定数据做前端 request coalescing，同一 URL 同一 token 同一时间只发一个请求。
   - 页面级组件共用 Redux/query cache，不让 Dashboard 卡片、Exit Engine 页面、Simulation Workspace 各自独立拉同一批数据。

3. 减少首屏非必要请求
   - `ExitSimulationWorkspacePage` 按当前 Tab 懒加载，非当前 Tab 的 analytics/templates/runs 不在首屏请求。
   - Dashboard 页面仅加载可见卡片所需摘要，详情数据进入页面或展开后再加载。

4. 替换大体积订单请求
   - `/orders?page_size=300` 当前响应约 886KB，Exit Engine 只是筛选历史 exit/close orders。
   - 后端提供专用轻量接口，例如 `/risk/exit/orders?limit=250` 或 `/orders?source=risk&fields=...`，只返回页面需要字段。
   - 避免前端下载 300 条完整订单后再做业务筛选。

5. 后端聚合首屏接口
   - 对 Exit Engine 首屏提供一个聚合接口，一次返回 summary、templates、migration、sim-settings 的轻量摘要。
   - 聚合逻辑仍放后端，符合“业务逻辑后端实现”的约定。

6. 推送优先
   - 已有 WebSocket `risk.exit.summary` 推送时，前端首屏只做一次 bootstrap，后续不再通过 fetch 刷新 summary。
   - 对行情最新价优先使用后端推送/缓存，不通过重复 `latest?symbol=MNQ` 探测。

## 待补充验证

- 定位截图中 `current` 的完整路径。
- 如需要更精确的耗时分解，可再加临时 instrumentation 确认 `/risk/exit/summary` 在 `seed_atr()` 内部是卡在 subscription cache、market-data historical，还是 state store 写入。
- 统计首屏每个 URL 的重复次数和触发组件。
- 形成最终改造拆分：后端慢路径、前端请求去重、接口字段瘦身、懒加载。
